# test_agent_v3.py - agent-v3 (create_agent_task) transport tests.
import asyncio
import json
import unittest

from src import trae_agent_v3 as av3


def _run(coro):
    return asyncio.run(coro)


class BuildBodyTests(unittest.TestCase):
    def test_tool_list_is_padded_to_the_admission_minimum(self):
        body = av3.build_task_body(
            [{"role": "user", "content": "hi"}],
            "kimi-k3.2-flash",
            user_id="u1",
        )
        self.assertGreaterEqual(len(body["available_tool_list"]), 10)
        self.assertTrue(body["available_tool_list"])
        self.assertEqual(body["mcp_tool_list"], [])
        self.assertTrue(body["agent_version"] == "v3")
        self.assertEqual(body["function"], "solo_agent")

    def test_all_tool_names_listed_when_more_than_minimum(self):
        tools = [{"type": "function", "function": {"name": f"t{i}", "parameters": {"type": "object", "properties": {}}}} for i in range(21)]
        body = av3.build_task_body([{"role": "user", "content": "hi"}], "m", tools=tools, user_id="u")
        self.assertEqual(body["available_tool_list"], [f"t{i}" for i in range(21)])
        self.assertEqual(len(body["mcp_tool_list"][0]["tools"]), 21)

    def test_client_tools_are_declared_as_the_client_mcp_server(self):
        tools = [{
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "weather",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
            },
        }]
        body = av3.build_task_body(
            [{"role": "user", "content": "weather?"}],
            "kimi-k3.2-flash",
            tools=tools,
            user_id="u1",
        )
        server = body["mcp_tool_list"][0]
        self.assertEqual(server["server_name"], "client")
        self.assertEqual(server["tools"][0]["name"], "get_weather")
        self.assertIn("get_weather", body["available_tool_list"])
        self.assertEqual(body["mcp_tool_name"], {"client": ["get_weather"]})

    def test_encrypt_body_round_trips_with_request_metadata(self):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        raw = b'{"hello":"world"}'
        sealed, pin, requested_at = av3.encrypt_body(raw)
        import base64
        blob = base64.b64decode(sealed)
        key = bytearray(av3._base_key())
        salt = bytes.fromhex(pin)
        for i in range(8):
            key[i] ^= salt[i]
        plain = AESGCM(bytes(key)).decrypt(blob[:12], blob[12:], requested_at.encode("ascii"))
        self.assertEqual(plain, raw)

    def test_unwrap_run_mcp_maps_back_to_client_tool(self):
        name, args = av3._unwrap_tool_call(
            "run_mcp",
            {"args": {"city": "Beijing"}, "server_name": "client", "tool_name": "get_weather"},
        )
        self.assertEqual(name, "get_weather")
        self.assertEqual(args, {"city": "Beijing"})


class TranslateTests(unittest.TestCase):
    def test_thought_events_map_to_reasoning_and_text(self):
        usage = {}
        out = av3._translate("thought", {"reasoning_content": "We", "thought": "ok"}, usage)
        self.assertEqual(out, [("output", {"reasoning_content": "We", "response": "ok"})])

    def test_tool_call_is_unwrapped(self):
        usage = {}
        out = av3._translate(
            "tool_call",
            {
                "toolcall_id": "call_1",
                "tool_name": "run_mcp",
                "arguments": json.dumps({"args": {"city": "Beijing"}, "tool_name": "get_weather"}),
            },
            usage,
        )
        call = out[0][1]["tool_calls"][0]
        self.assertEqual(call["function"]["name"], "get_weather")
        self.assertEqual(json.loads(call["function"]["arguments"]), {"city": "Beijing"})

    def test_usage_frames_accumulate_until_turn_completion(self):
        usage = {}
        av3._translate("token_usage", {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}, usage)
        av3._translate("token_usage", {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}, usage)
        out = av3._translate("turn_completion", {"finish_reason": "end_turn"}, usage)
        self.assertEqual(out[0], ("token_usage", {"usage": {"prompt_tokens": 15, "completion_tokens": 5, "total_tokens": 20}}))
        self.assertEqual(out[1], ("done", {"finish_reason": "end_turn"}))

    def test_parallel_tool_calls_get_distinct_indices(self):
        from src.sse import ToolCallAccumulator

        usage = {}
        tool_indices = {}
        acc = ToolCallAccumulator()
        frames = [
            {
                "toolcall_id": "call_a",
                "tool_name": "run_mcp",
                "arguments": json.dumps({"args": {"city": "Beijing"}, "tool_name": "get_weather"}),
            },
            {
                "toolcall_id": "call_b",
                "tool_name": "run_mcp",
                "arguments": json.dumps({"args": {"city": "Shanghai"}, "tool_name": "get_weather"}),
            },
            {
                "toolcall_id": "call_a",
                "tool_name": "run_mcp",
                "arguments": json.dumps({"args": {"city": "Beijing"}, "tool_name": "get_weather"}),
            },
        ]
        emitted = []
        for frame in frames:
            out = av3._translate("tool_call", frame, usage, tool_indices)
            raw_calls = out[0][1]["tool_calls"]
            emitted.extend(acc.add(raw_calls))
        calls = acc.calls()
        self.assertEqual([c["index"] for c in calls], [0, 1])
        self.assertEqual([c["id"] for c in calls], ["call_a", "call_b"])
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"city": "Beijing"})
        self.assertEqual(json.loads(calls[1]["function"]["arguments"]), {"city": "Shanghai"})
        self.assertEqual([d["index"] for d in emitted], [0, 1])

    def test_error_event_is_passed_through(self):
        out = av3._translate("error", {"code": 4011, "message": "access_rejected [U002]"}, {})
        self.assertEqual(out, [("error", {"code": 4011, "message": "access_rejected [U002]"})])


if __name__ == "__main__":
    unittest.main()
