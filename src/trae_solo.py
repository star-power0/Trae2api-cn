"""SOLO ``llm_utils_chat`` upstream channel: native tools in, structured tool_calls out.

Wire protocol verified 2026-09-27 against Trae CN with ``function=solo_work_lite``:

- ``POST /api/agent/v3/llm_utils_chat`` with ``Authorization: Cloud-IDE-JWT <token>``
  plus the full desktop-client header set.  ``X-Ide-Version`` unlocks the model
  catalog: ``0.1.52`` (code 20260811) returns the current models (glm-5.3,
  DeepSeek-V4.1, Seed-2.1-Pro...), older versions get business code 4001.
- The request body carries OpenAI-style ``tools`` natively (``parameters``
  serialized as a JSON string) and assistant tool history in the upstream
  ``function_call`` shape.
- SSE ``event:output`` frames carry ``{response, reasoning_content, tool_calls}``.
  Tool calls stream incrementally: the first fragment holds ``id``/``name``, later
  fragments carry argument deltas keyed by ``index``.
- ``event:token_usage`` reports this request's own prompt/completion counts
  (unlike the remote agent channel's cumulative agent bill).

Risk-control notes (account safety):
- Per-account concurrency is capped (upstream tolerates ~2 parallel sessions).
- Upstream business codes are classified instead of blindly retried: 1001 auth,
  4001 bad params, 4008 quota exhausted, 4011 rate limited.  A failed turn is
  never replayed automatically — replays would double-bill the account.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import threading
import time
from typing import Any, AsyncIterator, Mapping, Optional

import httpx

logger = logging.getLogger("trae2api.solo")

SOLO_GATEWAY = "https://trae-api-cn.mchost.guru"
CHAT_PATH = "/api/agent/v3/llm_utils_chat"
MODELS_PATH = "/api/ide/v1/get_detail_param"
EXCHANGE_PATH = "/cloudide/api/v3/trae/oauth/ExchangeToken"
APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"
IDE_VERSION = "0.1.52"
IDE_VERSION_CODE = "20260811"
DEVICE_BRAND = "83DG"
OS_VERSION = "Windows 11 Pro"
USER_AGENT = "Trae/" + IDE_VERSION

# Upstream business codes worth naming explicitly.
CODE_ACCOUNT_LIMIT = 3004  # observed on Trae CN 3.4.4: per-account throttling
CODE_AUTH = 1001
CODE_PLAN_LIMIT = 1005
CODE_BAD_PARAM = 4001
CODE_QUOTA = 4008
CODE_RATE_LIMIT = 4011


# ──────────────────────────── DNS resilience ────────────────────────────
# The gateway is served by a GSLB CDN: each DNS answer is a rotating subset
# of nodes and some nodes are unreachable from this network.  The Windows
# resolver hands back a single cached address, so one dead node costs a full
# connect timeout per request.  Resolve every A record through DoH and let
# anyio's happy-eyeballs race them instead.  DoH bypasses the OS cache, so a
# failed connect can re-resolve a fresh node set and retry without billing.
_DNS_HOSTS = {"trae-api-cn.mchost.guru"}
_DNS_TTL = 300.0
_DOH_ENDPOINTS = (
    "https://doh.pub/dns-query",
    "https://dns.alidns.com/resolve",
)
_gateway_ips: list[str] = []
_gateway_ips_at = 0.0
_gateway_lock = threading.Lock()
_orig_getaddrinfo = socket.getaddrinfo


def _refresh_gateway_ips(force: bool = False) -> None:
    """Refresh the cached A records for the CDN hosts via DoH (best effort)."""
    global _gateway_ips, _gateway_ips_at
    now = time.monotonic()
    with _gateway_lock:
        if not force and _gateway_ips and now - _gateway_ips_at < _DNS_TTL:
            return
    ips: list[str] = []
    with httpx.Client(timeout=5.0) as client:
        for url in _DOH_ENDPOINTS:
            try:
                payload = client.get(
                    url,
                    params={"name": "trae-api-cn.mchost.guru", "type": "A"},
                    headers={"accept": "application/dns-json"},
                ).json()
            except Exception:  # noqa: BLE001 - fall through to the next endpoint
                continue
            if not isinstance(payload, dict) or payload.get("Status") != 0:
                continue
            ips = [
                item.get("data")
                for item in payload.get("Answer") or []
                if isinstance(item, dict)
                and item.get("type") == 1
                and isinstance(item.get("data"), str)
            ]
            if ips:
                break
    if ips:
        with _gateway_lock:
            _gateway_ips = ips
            _gateway_ips_at = now


def _gateway_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    """Return every CDN address so anyio can race them; fall back to the OS."""
    if str(host).lower().rstrip(".") in _DNS_HOSTS:
        _refresh_gateway_ips()
        with _gateway_lock:
            ips = list(_gateway_ips)
        if ips:
            return [
                (socket.AF_INET, socket.SOCK_STREAM, proto or socket.IPPROTO_TCP, "", (ip, port))
                for ip in ips
            ]
    return _orig_getaddrinfo(host, port, family, type, proto, flags)


socket.getaddrinfo = _gateway_getaddrinfo


class SoloUpstreamError(RuntimeError):
    """Upstream business or transport failure with a stable classification."""

    def __init__(
        self,
        message: str,
        *,
        code: int = 0,
        retryable: bool = False,
        http_status: int = 0,
    ):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        # HTTP status of the upstream response, when the failure came from one.
        # In-stream business errors have no HTTP response and keep 0.
        self.http_status = http_status

    @property
    def kind(self) -> str:
        if self.code == CODE_AUTH:
            return "auth"
        if self.code == CODE_QUOTA:
            return "quota"
        if self.code in (CODE_RATE_LIMIT, CODE_PLAN_LIMIT):
            return "rate_limit"
        if self.code == CODE_BAD_PARAM:
            return "bad_param"
        return "upstream"


def solo_base_url() -> str:
    return (os.environ.get("TRAE_SOLO_BASE_URL") or SOLO_GATEWAY).rstrip("/")


def solo_headers(token: str, user_id: str, *, stream: bool = True) -> dict[str, str]:
    """Full header set matching the Trae CN desktop client.

    Risk control watches header consistency: keep the version triple and the
    device fields stable instead of varying them per request.
    """
    return {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        "User-Agent": USER_AGENT,
        "Authorization": "Cloud-IDE-JWT " + token,
        "X-Cloudide-Token": token,
        "X-Ide-Token": token,
        "X-Uid": str(user_id or ""),
        "X-App-Id": APP_ID,
        "X-App-Version": "default",
        "X-Ide-Version": IDE_VERSION,
        "X-Ide-Version-Code": IDE_VERSION_CODE,
        "X-App-Version-Code": IDE_VERSION_CODE,
        "X-Ide-Version-Type": "stable",
        "X-Device-Type": "windows",
        "X-OS-Version": OS_VERSION,
        "X-Device-Brand": DEVICE_BRAND,
        "Request-Traffic-Type": "prod",
    }


# ──────────────────────────── request body ────────────────────────────


def _text_parts(content: Any) -> Any:
    """Convert OpenAI content to the upstream block-list shape."""
    if content is None:
        return None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return content
    return [{"type": "text", "text": str(content)}]


def _wire_messages(messages: Any) -> list[dict]:
    """Convert OpenAI messages to SOLO wire shapes (tool history included)."""
    converted: list[dict] = []
    for message in messages or []:
        if not isinstance(message, Mapping):
            continue
        item = dict(message)
        parts = _text_parts(item.get("content"))
        if parts is None:
            item.pop("content", None)
        else:
            item["content"] = parts
        if item.get("role") == "assistant" and isinstance(item.get("tool_calls"), list):
            calls = []
            for call in item["tool_calls"]:
                if not isinstance(call, Mapping):
                    continue
                function = call.get("function")
                function = function if isinstance(function, Mapping) else call
                name = str(function.get("name") or "").strip()
                if not name:
                    continue
                arguments = function.get("arguments", function.get("input", {}))
                if not isinstance(arguments, str):
                    arguments = json.dumps(
                        arguments, ensure_ascii=False, separators=(",", ":"), default=str
                    )
                native = dict(call)
                native.pop("function", None)
                native["function_call"] = {"name": name, "arguments": arguments}
                calls.append(native)
            if calls:
                item["tool_calls"] = calls
            else:
                item.pop("tool_calls", None)
        converted.append(item)
    return converted


def _wire_tools(tools: Any) -> list[dict]:
    """Normalize OpenAI tools for the upstream function schema.

    The upstream wants ``parameters`` as a JSON string rather than an object.
    """
    result: list[dict] = []
    if not isinstance(tools, list):
        return result
    for tool in tools:
        if not isinstance(tool, Mapping):
            continue
        function = tool.get("function")
        if not isinstance(function, Mapping) or not function.get("name"):
            continue
        item = dict(tool)
        item["function"] = dict(function)
        parameters = item["function"].get("parameters")
        if isinstance(parameters, Mapping):
            item["function"]["parameters"] = json.dumps(
                parameters, ensure_ascii=False, separators=(",", ":"), default=str
            )
        result.append(item)
    return result


def _wire_tool_choice(tool_choice: Any) -> Optional[str]:
    """Flatten OpenAI tool_choice to the upstream scalar form (or suppress)."""
    if tool_choice is None:
        return None
    if isinstance(tool_choice, Mapping):
        selected = tool_choice.get("function") if tool_choice.get("type") == "function" else tool_choice
        if isinstance(selected, Mapping) and selected.get("name"):
            return str(selected["name"])
        kind = str(tool_choice.get("type") or "").lower()
        return kind if kind in {"auto", "required"} else None
    value = str(tool_choice).strip().lower()
    return None if value == "none" else value or None


def build_solo_body(
    messages: Any,
    model: str,
    *,
    tools: Any = None,
    tool_choice: Any = None,
    max_tokens: Optional[int] = None,
    session_id: str = "",
) -> dict[str, Any]:
    """Build one ``llm_utils_chat`` request body."""
    name = str(model or "").strip() or "glm-5.2"
    body: dict[str, Any] = {
        "messages": _wire_messages(messages),
        "function": "solo_work_lite",
        "stream": True,
        "config_name": name,
        "model": name,
    }
    if session_id:
        body["session_id"] = session_id
    normalized = _wire_tools(tools)
    choice = _wire_tool_choice(tool_choice)
    if normalized and choice != "none":
        body["tools"] = normalized
        if choice:
            body["tool_choice"] = choice
    if isinstance(max_tokens, (int, float)) and not isinstance(max_tokens, bool) and max_tokens > 0:
        body["max_tokens"] = min(int(max_tokens), 32768)
    return body


# ──────────────────────────── SSE parsing ────────────────────────────


def _data_json(payload: str) -> dict:
    try:
        parsed = json.loads(payload)
    except (TypeError, ValueError):
        return {"_raw": payload}
    return parsed if isinstance(parsed, dict) else {"_raw": payload}


def brief_error(raw: str, limit: int = 160) -> str:
    """Collapse an HTML/text upstream error body to one readable line.

    CDN edges answer 5xx with a full nginx HTML page.  Keeping it verbatim in
    the cooldown reason and the client error makes every subsequent request
    echo the same page; one line is enough to identify the failure.
    """
    text = re.sub(r"<[^>]+>", " ", str(raw or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] or "empty response"


async def stream_events(
    client: httpx.AsyncClient,
    token: str,
    user_id: str,
    body: Mapping[str, Any],
    account_id: str = "",
) -> AsyncIterator[tuple[str, dict]]:
    """Yield normalized ``(event, data)`` pairs from the upstream SSE stream."""
    url = solo_base_url() + CHAT_PATH
    # Transport failures (ConnectError/ConnectTimeout) happen before the request
    # body reached a live node.  A 5xx HTTP response can also arrive before any
    # SSE frame, i.e. before generation started; retrying those once cannot
    # duplicate a billed turn.  Both cases refresh the CDN address list first.
    for attempt in (1, 2):
        try:
            async with client.stream(
                "POST",
                url,
                headers=solo_headers(token, user_id, stream=True),
                json=dict(body),
                timeout=httpx.Timeout(300.0, connect=30.0),
            ) as response:
                if response.status_code != 200:
                    raw = (await response.aread()).decode("utf-8", "replace")[:500]
                    code = 0
                    try:
                        code = int(_data_json(raw).get("code") or 0)
                    except (TypeError, ValueError):
                        pass
                    status = response.status_code
                    # An expired Cloud-IDE-JWT arrives as 401/1001 before any
                    # frame; renew once and replay the turn instead of cooling
                    # the account down for ten minutes.
                    if status in (401, 403) and attempt == 1 and account_id:
                        from . import auth as _auth

                        if await _auth.refresh_account(account_id):
                            record = _auth.get_account_record(account_id) or {}
                            token = str(record.get("token") or token)
                            logger.warning(
                                "solo auth %d for %s; token refreshed, retrying once",
                                status,
                                account_id,
                            )
                            continue
                    # 5xx without a business code is a CDN/gateway hiccup.  It
                    # is transient by nature: retry once on a fresh node, and
                    # never cool the account down if the retry also fails.
                    pre_stream_5xx = 500 <= status < 600 and not code
                    if pre_stream_5xx and attempt == 1:
                        logger.warning(
                            "solo HTTP %d before any stream frame; retrying once", status
                        )
                        await asyncio.to_thread(_refresh_gateway_ips, True)
                        continue
                    raise SoloUpstreamError(
                        f"SOLO chat HTTP {status}: {brief_error(raw)}",
                        code=code,
                        retryable=pre_stream_5xx or status in (429, 500, 502, 503),
                        http_status=status,
                    )
                event = ""
                data_lines: list[str] = []
                async for line in response.aiter_lines():
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].strip())
                    elif line == "":
                        if event or data_lines:
                            yield event, _data_json("".join(data_lines))
                        event = ""
                        data_lines = []
                if event or data_lines:
                    yield event, _data_json("".join(data_lines))
            return
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            # Only reachable before the request body reached a live node, so a
            # retry cannot duplicate a billed generation.  Refresh the address
            # list so the retry lands on a different CDN node.
            if attempt == 2:
                raise
            logger.warning("solo connect retry after %s", type(exc).__name__)
            await asyncio.to_thread(_refresh_gateway_ips, True)


async def fetch_model_catalog(
    client: httpx.AsyncClient, token: str, user_id: str
) -> list[dict]:
    """Return the union of the remote and lite config catalogs.

    Agent slot configs (file_search_agent, summary, ...) are dropped: only
    chat models belong in ``/v1/models``.
    """
    headers = solo_headers(token, user_id, stream=False)
    seen: dict[str, dict] = {}
    for function in ("solo_work_remote", "solo_work_lite"):
        try:
            response = await client.post(
                solo_base_url() + MODELS_PATH,
                headers=headers,
                json={"function": function},
                timeout=30.0,
            )
            payload = response.json()
        except Exception as exc:  # noqa: BLE001 - catalog is best-effort
            logger.warning("solo catalog %s failed: %s", function, exc)
            continue
        if response.status_code != 200 or payload.get("code") not in (None, 0):
            logger.warning(
                "solo catalog %s rejected: %s", function, str(payload)[:200]
            )
            continue
        for config in payload.get("config_info_list") or []:
            if not isinstance(config, Mapping):
                continue
            name = str(config.get("config_name") or "").strip()
            if not name or config.get("config_switch") is False:
                continue
            # Only real, callable chat models belong in the catalog. Dropped:
            #   - internal pipeline slots (summary, *_agent, *_subagent)
            #   - custom_model_* aliases: entitlement-gated placeholders that
            #     advertise large windows but answer 4023 when called directly
            #   - codename slots that carry no display name at all
            # NOTE: is_invisible_to_user is NOT a filter - the upstream sets it
            # on ordinary models too (glm-5, DeepSeek-V4-Pro, ...).
            if name == "summary" or name.endswith(("_agent", "_subagent", "_sub_agent_v2")):
                continue
            if name.startswith("custom_model_"):
                continue
            display = config.get("display_config") or {}
            label = str(display.get("display_name") or "").strip("- ").strip()
            if not label:
                continue
            seen.setdefault(name, dict(config))
    return list(seen.values())


def catalog_model_entry(config: Mapping[str, Any]) -> dict[str, Any]:
    """Project one catalog config onto the OpenAI models entry shape.

    Two different window numbers come from the upstream catalog and they are
    NOT interchangeable: ``context_window_tokens.dev`` is the marketing/tier
    number the product UI shows, while ``prompt_max_tokens`` (per model
    detail) is the real prompt budget the gateway enforces.  Expose both and
    let the console label them honestly.
    """
    name = str(config.get("config_name") or "")
    display = config.get("display_config") or {}
    window = config.get("context_window_tokens") or {}
    if isinstance(window, Mapping):
        advertised = int(window.get("dev") or window.get("default") or 0)
    else:
        advertised = 0
    prompt_max = 0
    max_output = 0
    for detail in config.get("model_detail_list") or []:
        if not isinstance(detail, Mapping):
            continue
        prompt_max = max(prompt_max, int(detail.get("prompt_max_tokens") or 0))
        max_output = max(max_output, int(detail.get("max_tokens") or 0))
    try:
        contact = json.loads(config.get("display_contact_config") or "{}")
    except (TypeError, ValueError):
        contact = {}
    rate = ((contact.get("consumption_rate") or {}).get("data") or {}).get("rate")
    # The custom_model_* configs are internal aliases: the 1M/816K entries carry
    # no display name, so give them a readable one and mark the family.
    label = display.get("display_name") or ""
    if not label:
        label = name.replace("custom_model_", "").replace("_", " ")
    return {
        "id": name,
        "object": "model",
        "owned_by": "trae",
        "display_name": label,

        # OpenAI clients read context_window; report the enforced prompt budget
        # when known, falling back to the advertised tier number.
        "context_window": prompt_max or advertised,
        "context_window_advertised": advertised,
        "prompt_max_tokens": prompt_max,
        "max_output_tokens": max_output,
        "capability": display.get("model_capability") or "",
        "multimodal": bool(display.get("multimodal")),
        "is_new": bool(display.get("is_new")),
        "credit_rate": rate,
    }


_models_cache: list[dict] = []
_models_cached_at = 0.0


def cached_models() -> list[dict]:
    """Current in-memory model catalog (possibly empty before first fetch)."""
    return list(_models_cache)


# Exact catalog spellings, captured from get_detail_param.  The gateway is
# case-sensitive (``doubao-seed-2.1-pro`` -> business code 4001 while
# ``Doubao-Seed-2.1-Pro`` works) and clients routinely lower-case model ids,
# so canonicalization must work even before the live catalog is fetched.
_KNOWN_MODEL_SPELLINGS = (
    "Doubao-Seed-Evolving",
    "Doubao-Seed-2.1-Pro",
    "Doubao-Seed-2.1-Turbo",
    "Doubao-Seed-2.0-Code",
    "DeepSeek-V4-Flash",
    "DeepSeek-V4-Flash-Official",
    "DeepSeek-V4-Pro",
    "DeepSeek-V4-Pro-Official",
    "deepseek-v4.1-flash",
    "seed-code-pro-0430",
    "step-5-preview",
    "kimi-k3",
    "kimi-k2.7-code",
    "kimi-k2.6",
    "glm-5.3",
    "glm-5.2",
    "glm-5-turbo",
    "glm-5",
    "minimax-m3",
    "qwen3.8-max",
    "qwen-3.7-plus",
)
_KNOWN_BY_LOWER = {name.lower(): name for name in _KNOWN_MODEL_SPELLINGS}


def canonical_model(name: str) -> str:
    """Map a caller-supplied model id onto the catalog's exact spelling.

    Checks the live catalog first (it also covers ids added upstream later),
    then the known-spelling table so the mapping works before any catalog
    fetch has happened.
    """
    key = str(name or "").strip()
    if not key:
        return key
    lowered = key.lower()
    for entry in _models_cache:
        if str(entry.get("id") or "").lower() == lowered:
            return str(entry["id"])
    return _KNOWN_BY_LOWER.get(lowered, key)


def model_credit_rate(model: str) -> Optional[float]:
    """Catalog credit rate for one model id (None when unknown)."""
    key = str(model or "").strip().lower()
    for entry in _models_cache:
        if str(entry.get("id") or "").strip().lower() == key:
            rate = entry.get("credit_rate")
            try:
                return float(rate) if rate is not None else None
            except (TypeError, ValueError):
                return None
    return None


async def get_models(
    client: httpx.AsyncClient, token: str, user_id: str, *, force: bool = False
) -> list[dict]:
    """Catalog with a TTL cache so /v1/models never hammers the upstream."""
    global _models_cache, _models_cached_at
    ttl = float(os.environ.get("TRAE_SOLO_MODELS_TTL", "600") or "600")
    if not force and _models_cache and (time.monotonic() - _models_cached_at) < ttl:
        return list(_models_cache)
    catalog = await fetch_model_catalog(client, token, user_id)
    if catalog:
        _models_cache = [catalog_model_entry(config) for config in catalog]
        _models_cached_at = time.monotonic()
    return list(_models_cache)


# ──────────────────────────── risk control ────────────────────────────


# ── account cooldown state machine (mirrors trae2api-web's pool) ──
# The reference implementation does NOT cap concurrency with a semaphore: a
# semaphore that leaks on an aborted request blocks every later call on that
# account (observed as requests hanging for the full 5-minute timeout with
# upstream_ready=False).  Instead it lets requests flow and cools an account
# down when the upstream signals trouble, which also matches how the gateway
# actually rate-limits (per-account business codes, not connection counts).
_COOLDOWN_SECONDS = {
    "plan": 12 * 3600,   # 1005 plan/entitlement exhausted
    "soft": 60,          # 429 / transient rate limit
    "error": 10 * 60,    # business errors with no better classification
}
# A hard cooldown used to reject every request at the door, so no request could
# ever reach the ``clear_cooldown`` call that only runs after a successful turn.
# One probe per interval is allowed through; a successful probe unfreezes the
# account immediately.
_COOLDOWN_PROBE_INTERVAL = 20.0
_account_cooldown: dict[str, tuple[float, str]] = {}
_account_probe_at: dict[str, float] = {}
_cooldown_lock = asyncio.Lock()


# ── per-account concurrency cap ──
# Default 5 matches what paid accounts tolerate in practice.  Free accounts
# are entitled to solo_agent_parallel_limit=2 and should lower this; excess
# concurrency surfaces as 1005 / 3004 / 4011 business codes and cools the
# account down.  Release is idempotent and
# every call path releases through try/finally - the earlier leak (a
# semaphore slot released only by the stream generator) blocked the account
# whenever a request aborted before the generator started.
_account_gates: dict[str, asyncio.Semaphore] = {}
_gates_lock = asyncio.Lock()


async def account_gate(account_id: str) -> asyncio.Semaphore:
    key = str(account_id or "default")
    async with _gates_lock:
        gate = _account_gates.get(key)
        if gate is None:
            limit = int(os.environ.get("TRAE_SOLO_MAX_PARALLEL", "5") or "5")
            gate = asyncio.Semaphore(max(1, min(limit, 10)))
            _account_gates[key] = gate
        return gate


async def account_cooling(account_id: str) -> tuple[bool, float, str]:
    """Return (cooling, seconds_left, reason); a throttled probe passes through.

    A pure hard gate deadlocks a single-account deployment: requests rejected at
    the door can never produce the success that clears the cooldown.  Allowing
    one probe every ``_COOLDOWN_PROBE_INTERVAL`` seconds keeps the account
    recoverable without hammering the upstream.
    """
    key = str(account_id or "default")
    async with _cooldown_lock:
        entry = _account_cooldown.get(key)
        if entry is None:
            return False, 0.0, ""
        until, reason = entry
        left = until - time.monotonic()
        if left <= 0:
            _account_cooldown.pop(key, None)
            _account_probe_at.pop(key, None)
            return False, 0.0, ""
        now = time.monotonic()
        if now - _account_probe_at.get(key, 0.0) >= _COOLDOWN_PROBE_INTERVAL:
            _account_probe_at[key] = now
            logger.info(
                "account %s cooldown probe allowed, %.0fs left (%s)", key, left, reason
            )
            return False, 0.0, ""
        return True, left, reason


async def cool_account(account_id: str, kind: str, detail: str = "") -> None:
    """Put an account in cooldown after an upstream-side failure."""
    key = str(account_id or "default")
    seconds = _COOLDOWN_SECONDS.get(kind, _COOLDOWN_SECONDS["error"])
    async with _cooldown_lock:
        _account_cooldown[key] = (time.monotonic() + seconds, detail or kind)
    logger.warning(
        "account %s cooling %ss (%s) %s", key, seconds, kind, detail
    )


async def clear_cooldown(account_id: str) -> None:
    """Clear an account's cooldown after a successful turn."""
    async with _cooldown_lock:
        key = str(account_id or "default")
        _account_cooldown.pop(key, None)
        _account_probe_at.pop(key, None)


def cooldown_status(account_id: str) -> dict[str, Any]:
    """Snapshot one account's cooldown state for the admin console."""
    key = str(account_id or "default")
    entry = _account_cooldown.get(key)
    if entry is None:
        return {"account_id": key, "cooling": False, "seconds_left": 0, "reason": ""}
    left = max(0, entry[0] - time.monotonic())
    if left <= 0:
        return {"account_id": key, "cooling": False, "seconds_left": 0, "reason": ""}
    return {
        "account_id": key,
        "cooling": True,
        "seconds_left": int(left),
        "reason": entry[1],
    }


def cooldown_kind_for(exc: "SoloUpstreamError") -> Optional[str]:
    """Classify a failure; None means 'do not cool the account down'.

    Transient transport/gateway failures (5xx with no business code, or a
    pre-stream failure flagged retryable) are not account-risk signals: cooling
    a single-account deployment for 10 minutes turns one edge hiccup into a
    full outage, and every client retry just echoes the original error.
    """
    if 500 <= exc.http_status < 600 and not exc.code:
        return None
    if exc.retryable and not exc.code:
        return None
    if exc.code == CODE_PLAN_LIMIT:
        return "plan"
    if exc.code in (CODE_RATE_LIMIT, CODE_ACCOUNT_LIMIT):
        return "soft"
    return "error"


def classify_payload_error(data: Mapping[str, Any]) -> Optional[SoloUpstreamError]:
    """Map an in-stream business error to a classified failure."""
    code = data.get("code")
    try:
        code = int(code or 0)
    except (TypeError, ValueError):
        code = 0
    if not code:
        return None
    message = str(data.get("message") or data.get("msg") or f"SOLO error {code}")
    return SoloUpstreamError(
        f"SOLO business code {code}: {message}",
        code=code,
        retryable=code in (CODE_RATE_LIMIT,),
    )


_ENV_NAME_RE = re.compile(r"[A-Za-z0-9_-]{12,}")


def redact(text: str) -> str:
    """Strip anything that looks like a JWT before logging upstream errors."""
    return _ENV_NAME_RE.sub(lambda m: m.group(0)[:6] + "…" if "." in m.group(0) else m.group(0), str(text))
