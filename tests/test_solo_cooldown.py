# test_solo_cooldown.py - regression for the 504 -> 10-minute account lock.
import asyncio
import unittest
from unittest.mock import MagicMock, patch

from src import trae_solo


def _run(coro):
    return asyncio.run(coro)


def _reset():
    trae_solo._account_cooldown.clear()
    trae_solo._account_probe_at.clear()


class SoloErrorSummaryTests(unittest.TestCase):
    def test_brief_error_collapses_504_html_to_one_line(self):
        html = (
            '<!DOCTYPE HTML PUBLIC "-//IETF//DTD HTML 2.0//EN">\n<html>\n'
            '<head><title>504 Gateway Time-out</title></head>\n'
            '<body><h1>504 Gateway Time-out</h1>\n'
            '<p>The gateway did not receive a timely response</p></body></html>'
        )
        summary = trae_solo.brief_error(html)
        self.assertIn("504 Gateway Time-out", summary)
        self.assertNotIn("\n", summary)
        self.assertNotIn("<", summary)
        self.assertLessEqual(len(summary), 160)

    def test_brief_error_handles_json_body(self):
        self.assertIn("1001", trae_solo.brief_error('{"code":1001,"message":"auth failed"}'))


class SoloCooldownKindTests(unittest.TestCase):
    def test_gateway_504_without_business_code_does_not_cool(self):
        exc = trae_solo.SoloUpstreamError(
            "SOLO chat HTTP 504: 504 Gateway Time-out",
            code=0,
            retryable=True,
            http_status=504,
        )
        self.assertIsNone(trae_solo.cooldown_kind_for(exc))

    def test_business_error_1005_still_cools_as_plan(self):
        exc = trae_solo.SoloUpstreamError(
            "SOLO business code 1005", code=1005, http_status=200
        )
        self.assertEqual(trae_solo.cooldown_kind_for(exc), "plan")

    def test_rate_limit_still_cools_as_soft(self):
        exc = trae_solo.SoloUpstreamError(
            "SOLO business code 4011", code=4011, http_status=200
        )
        self.assertEqual(trae_solo.cooldown_kind_for(exc), "soft")

    def test_auth_error_still_cools(self):
        exc = trae_solo.SoloUpstreamError(
            'SOLO chat HTTP 401: {"code":1001}', code=1001, http_status=401
        )
        self.assertEqual(trae_solo.cooldown_kind_for(exc), "error")


class CooldownProbeTests(unittest.TestCase):
    def setUp(self):
        _reset()

    def tearDown(self):
        _reset()

    def test_probe_passes_through_and_success_clears_cooldown(self):
        _run(trae_solo.cool_account("acct", "error", "test"))
        cooling, _, _ = _run(trae_solo.account_cooling("acct"))
        self.assertFalse(cooling, "first cooldown check must allow one probe")

        cooling, left, _ = _run(trae_solo.account_cooling("acct"))
        self.assertTrue(cooling, "immediate follow-up must be rejected")
        self.assertGreater(left, 0)

        _run(trae_solo.clear_cooldown("acct"))
        cooling, _, _ = _run(trae_solo.account_cooling("acct"))
        self.assertFalse(cooling)
        self.assertEqual(_run(trae_solo.account_cooling("acct"))[1], 0.0)

    def test_probe_is_throttled_by_interval(self):
        _run(trae_solo.cool_account("acct", "error", "test"))
        now = 1000.0
        with patch.object(trae_solo.time, "monotonic", return_value=now):
            _run(trae_solo.account_cooling("acct"))
        # Move just past the interval: a second probe is allowed.
        with patch.object(trae_solo.time, "monotonic", return_value=now + 22.0):
            cooling, _, _ = _run(trae_solo.account_cooling("acct"))
        self.assertFalse(cooling)

    def test_status_snapshot(self):
        status = trae_solo.cooldown_status("acct")
        self.assertFalse(status["cooling"])
        _run(trae_solo.cool_account("acct", "soft", "throttle"))
        status = trae_solo.cooldown_status("acct")
        self.assertTrue(status["cooling"])
        self.assertGreater(status["seconds_left"], 0)
        self.assertEqual(status["reason"], "throttle")


class StreamEventsHttpRetryTests(unittest.TestCase):
    """A pre-stream 5xx must be retried once, not raised immediately."""

    @staticmethod
    def _response(status, body):
        resp = MagicMock()
        resp.status_code = status
        resp.aread = _make_aread(body)
        return resp

    def test_504_retries_once_then_raises_with_short_summary(self):
        page = (
            '<html><head><title>504 Gateway Time-out</title></head>'
            '<body><h1>504 Gateway Time-out</h1></body></html>'
        )
        resp_504 = self._response(504, page)
        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.aiter_lines = _empty_lines

        client = MagicMock()
        attempts = []

        def stream(method, url, **kwargs):
            attempts.append(url)
            return _AsyncContextManager(resp_504 if len(attempts) == 1 else resp_200)

        client.stream = stream
        with patch.object(trae_solo, "_refresh_gateway_ips", return_value=None):
            events = _run(_collect(client))
        self.assertEqual(len(attempts), 2, "504 must trigger one retry")
        self.assertEqual(events, [])

    def test_504_twice_raises_transient_error(self):
        page = '<html><h1>504 Gateway Time-out</h1></html>'
        client = MagicMock()
        client.stream = lambda *a, **k: _AsyncContextManager(self._response(504, page))
        with patch.object(trae_solo, "_refresh_gateway_ips", return_value=None):
            with self.assertRaises(trae_solo.SoloUpstreamError) as ctx:
                _run(_collect(client))
        exc = ctx.exception
        self.assertEqual(exc.http_status, 504)
        self.assertIsNone(trae_solo.cooldown_kind_for(exc))
        self.assertIn("504", str(exc))
        self.assertNotIn("<html", str(exc))


    def test_401_refreshes_token_and_retries_once(self):
        body_401 = '{"code":1001,"message":"not able to authenticate"}'
        resp_401 = self._response(401, body_401)
        resp_200 = MagicMock()
        resp_200.status_code = 200
        resp_200.aiter_lines = _empty_lines

        client = MagicMock()
        attempts = []

        def stream(method, url, **kwargs):
            attempts.append(url)
            return _AsyncContextManager(resp_401 if len(attempts) == 1 else resp_200)

        client.stream = stream
        calls = []

        async def _refresh(account_id):
            calls.append(account_id)
            return True

        with (
            patch("src.auth.refresh_account", new=_refresh),
            patch("src.auth.get_account_record", return_value={"token": "fresh"}),
        ):
            events = _run(_collect(client, "acct-1"))
        self.assertEqual(len(attempts), 2, "401 must trigger one refresh retry")
        self.assertEqual(calls, ["acct-1"])
        self.assertEqual(events, [])

    def test_401_without_refresh_still_raises(self):
        body_401 = '{"code":1001,"message":"not able to authenticate"}'
        client = MagicMock()
        client.stream = lambda *a, **k: _AsyncContextManager(self._response(401, body_401))
        with patch("src.auth.refresh_account", new=_async_false):
            with self.assertRaises(trae_solo.SoloUpstreamError) as ctx:
                _run(_collect(client, "acct-1"))
        self.assertEqual(ctx.exception.code, 1001)
        self.assertEqual(trae_solo.cooldown_kind_for(ctx.exception), "error")


async def _async_false(*args, **kwargs):
    return False


def _make_aread(body):
    async def aread():
        return body.encode()
    return aread


def _empty_lines():
    async def gen():
        if False:
            yield ""
    return gen()


class _AsyncContextManager:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *args):
        return False


async def _collect(client, account_id=""):
    out = []
    async for event, data in trae_solo.stream_events(client, "token", "uid", {}, account_id):
        out.append((event, data))
    return out


if __name__ == "__main__":
    unittest.main()
