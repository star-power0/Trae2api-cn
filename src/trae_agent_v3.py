"""Trae CN agent-v3 transport: POST /api/agent/v3/create_agent_task.

The plain SOLO endpoint (``llm_utils_chat``) answers HTTP 403
``{"code":4011,"message":"access_rejected [U002]"}`` for every request since
2026-12-26.  The official desktop client still works because it talks to this
endpoint.  This module owns only the wire format:

* AES-256-GCM request-body encryption (a per-request 8-byte salt is XORed into
  the first 8 bytes of a fixed base key; ``X-Requested-At`` is the AAD);
* flattening an OpenAI chat conversation into the single user_input prompt;
* the admission checks the gateway enforces (X-Helios + X-Medusa headers, and
  an ``available_tool_list`` of at least ten non-empty entries);
* client tool declarations as an MCP server named ``client`` and unwrapping
  the ``run_mcp`` call the agent-v3 model emits back into the real tool call;
* SSE parsing for thought / tool_call / token_usage / turn_completion.

Account selection, cooldown and usage accounting stay in ``main.run_solo_chat``.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import json
import os
import time
import uuid
from typing import Any, AsyncIterator, Mapping, Optional

import httpx

AGENT_V3_ORIGIN = "https://api5-normal.mchost.guru"
TASK_PATH = "/api/agent/v3/create_agent_task"

# Trae client built-in key.  The first 8 bytes are XORed with the per-request
# salt (sent as X-Request-Pin).
BASE_KEY_HEX = "6195f24ca4d430f8a4833de7db8dac37d148a084e7464a351ffa68585c16b955"

CLIENT_VERSION = "3.4.38"
CLIENT_VERSION_CODE = "20261124"
APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"

# The gateway refuses create_agent_task with access_rejected U002 unless both
# admission headers are present (any non-empty value) and available_tool_list
# carries at least ten entries.
MIN_AVAILABLE_TOOLS = 16
_PLACEHOLDER_TOOLS = tuple(f"__trae_client_tool_slot_{i}" for i in range(MIN_AVAILABLE_TOOLS))


class AgentV3UpstreamError(RuntimeError):
    """Upstream or transport failure from the agent-v3 channel."""

    def __init__(self, message: str, *, http_status: int = 0, code: int = 0):
        super().__init__(message)
        self.http_status = http_status
        self.code = code


def _base_key() -> bytes:
    raw = os.environ.get("TRAE_AGENT_V3_BASE_KEY", BASE_KEY_HEX).strip()
    key = bytes.fromhex(raw)
    if len(key) != 32:
        raise ValueError("TRAE_AGENT_V3_BASE_KEY must be 32 bytes of hex")
    return key


def encrypt_body(plaintext: bytes) -> tuple[str, str, str]:
    """Seal a JSON body the way the desktop client does.

    Returns ``(body_b64, request_pin, requested_at)``.  Raises when the
    AES-GCM backend is unavailable instead of falling back to plaintext.
    """
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:  # pragma: no cover - depends on host install
        raise RuntimeError(
            "agent-v3 needs the 'cryptography' package for AES-256-GCM"
        ) from exc
    salt = os.urandom(8)
    nonce = os.urandom(12)
    requested_at = str(int(time.time()))
    key = bytearray(_base_key())
    for i in range(8):
        key[i] ^= salt[i]
    sealed = AESGCM(bytes(key)).encrypt(nonce, plaintext, requested_at.encode("ascii"))
    return base64.b64encode(nonce + sealed).decode("ascii"), salt.hex(), requested_at


def derive_device(uid: str) -> tuple[str, str]:
    """Stable 15-digit device id and 64-hex machine id derived from the uid."""
    seed = hashlib.sha256(("trae-agent-v3:" + str(uid)).encode()).hexdigest()
    device_id = str(10**14 + int(seed[:16], 16) % (9 * 10**14))
    machine_id = hashlib.sha256(("trae-agent-v3-machine:" + str(uid)).encode()).hexdigest()
    return device_id, machine_id


def build_headers(
    token: str,
    user_id: str,
    *,
    device_id: str,
    machine_id: str,
    request_pin: str,
    requested_at: str,
) -> dict[str, str]:
    trace = uuid.uuid4().hex
    span = uuid.uuid4().hex[:16]
    return {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": "TraeClient/TTNet",
        "Authorization": "Cloud-IDE-JWT " + token,
        "X-Cloudide-Token": token,
        "X-Ide-Token": token,
        "X-Uid": str(user_id or ""),
        "X-App-Id": APP_ID,
        "App-Version": CLIENT_VERSION,
        "X-App-Version": CLIENT_VERSION,
        "X-Ide-Version": CLIENT_VERSION,
        "X-Ide-Version-Code": CLIENT_VERSION_CODE,
        "X-App-Version-Code": CLIENT_VERSION_CODE,
        "X-Ide-Version-Type": "stable",
        "X-Plugin-Channel": "stable_cn",
        "Package-Type": "stable_cn",
        "X-Device-Id": device_id,
        "X-Machine-Id": machine_id,
        "X-Device-Type": "windows",
        "X-Device-Cpu": "Intel",
        "X-OS-Version": "Windows 11 Pro",
        "X-Device-Brand": "All Series",
        "Request-Traffic-Type": "prod",
        "X-User-Region": "CN",
        "X-Harness": "1",
        "X-Bridge-Transport": "aha",
        "X-Agent-Host-Type": "0",
        "X-Lgw-Req-Sdk-Type": "3",
        "X-Custom-Trace-Id": trace,
        "Traceparent": f"00-{trace}-{span}-01",
        "X-Flow-Traceparent": f"04-{trace}-{span}-01",
        "X-Request-Id": "req_" + str(uuid.uuid4()),
        "X-Trae-Request-Id": str(uuid.uuid4()),
        "X-Helios": f"1:{trace}:{span}",
        "X-Medusa": "m" + span,
        "X-Request-Pin": request_pin,
        "X-Requested-At": requested_at,
        "X-Requested-At-Ms": str(int(time.time() * 1000)),
    }


def _flatten_messages(messages: Any) -> tuple[str, str]:
    """Serialize OpenAI messages into the single task prompt.

    Returns ``(prompt_text, system_prompt)``.  The transcript is JSON Lines so
    role, tool call id and multiline results each stay on their own record.
    """
    records: list[str] = []
    system_parts: list[str] = []
    for message in messages or []:
        if not isinstance(message, Mapping):
            continue
        role = str(message.get("role") or "user").strip().lower()
        content = message.get("content")
        if isinstance(content, list):
            text = "\n".join(
                str(part.get("text") or "") if isinstance(part, Mapping) else str(part)
                for part in content
            )
        elif content is None:
            text = ""
        else:
            text = str(content)
        if role in ("system", "developer"):
            if text.strip():
                system_parts.append(text.strip())
            continue
        record: dict[str, Any] = {"role": role}
        if text:
            record["content"] = text
        calls = message.get("tool_calls")
        if isinstance(calls, list) and calls:
            rendered = []
            for call in calls:
                if not isinstance(call, Mapping):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), Mapping) else call
                rendered.append(
                    {
                        "id": call.get("id") or "",
                        "name": fn.get("name") or "",
                        "arguments": fn.get("arguments", ""),
                    }
                )
            if rendered:
                record["tool_calls"] = rendered
        if message.get("tool_call_id"):
            record["tool_call_id"] = str(message.get("tool_call_id"))
        if message.get("name"):
            record["name"] = str(message.get("name"))
        records.append(json.dumps(record, ensure_ascii=False))
    return "\n".join(records), "\n\n".join(system_parts)


def _tool_specs(tools: Any) -> tuple[list[dict], dict[str, list[str]], list[str]]:
    """Build the client MCP server declaration from OpenAI tools."""
    specs: list[dict] = []
    names: list[str] = []
    for tool in tools if isinstance(tools, list) else []:
        if not isinstance(tool, Mapping):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), Mapping) else None
        if not fn or not fn.get("name"):
            continue
        name = str(fn["name"])
        params = fn.get("parameters")
        if params is None:
            params = {"type": "object", "properties": {}}
        schema = params if isinstance(params, str) else json.dumps(params, ensure_ascii=False)
        specs.append(
            {
                "name": name,
                "full_label": name,
                "description": str(fn.get("description") or ""),
                "input_schema": schema,
            }
        )
        names.append(name)
    if not specs:
        return [], {}, []
    return (
        [{"server_name": "client", "defer_loading_server_name": "client", "tools": specs}],
        {"client": names},
        names,
    )


def _available_tools(tool_names: list[str]) -> list[str]:
    # Every declared client tool must be listed; truncating to the minimum
    # makes the gateway refuse a request whose mcp_tool_list still names the
    # omitted tools (observed as access_rejected U002 with 21 tools).
    names = list(tool_names)
    if len(names) < MIN_AVAILABLE_TOOLS:
        names.extend(_PLACEHOLDER_TOOLS[: MIN_AVAILABLE_TOOLS - len(names)])
    return names


def build_task_body(
    messages: Any,
    model: str,
    *,
    tools: Any = None,
    max_tokens: Optional[int] = None,
    conversation_id: Optional[str] = None,
    user_id: str = "",
    device_id: str = "",
) -> dict[str, Any]:
    """Build one create_agent_task JSON body."""
    prompt, system_prompt = _flatten_messages(messages)
    mcp_tools, mcp_names, tool_names = _tool_specs(tools)
    now = datetime.datetime.now()
    variables: dict[str, Any] = {
        "agent_name": "Agent",
        "agent_type": "solo_agent",
        "is_solo_mode": True,
        "is_in_chat_mode": False,
        "is_in_plan_v2": True,
        "finish_tool_name": "finish",
        "response_can_be_text": True,
        "native_function_call": True,
        "is_auto_mode": False,
        "powered_by": model,
        "date": now.strftime("%Y-%m-%d"),
        "current_time": now.strftime("%Y%m%d") + " 00:00:00, " + now.strftime("%A"),
        "user_timezone": "Asia/Shanghai",
        "workspace_folder": "",
        "workspace_folders": "",
        "workspace_rule": "",
        "global_rule": "",
        "left_turns": None,
        "enable_multi_agent_reader": False,
        "sub_agents": None,
        "parent_agent_instruction": None,
        "user_auto_run_prompt": None,
        "custom_agent_prompt": system_prompt or None,
        "system_type": "Windows",
        "locale": "zh-cn",
        "language_settings": "zh-cn",
        "environment_context": "",
        "os_version": "Windows 11 Pro",
        "available_commands": None,
        "actived_environments": "",
        "supported_environments": "",
        "init_env_enabled": "true",
        "has_terminal_info": True,
        "max_terminals_count": 5,
        "available_terminals_count": 0,
        "available_terminals": (
            "<available_terminal>\nNo available terminals. Running command will "
            "automatically create a new terminal.\n</available_terminal>"
        ),
        "terminal_shell_type": "powershell7+",
        "memory_info": None,
        "project_chat_memory_folder": "",
        "chat_memory_folder": "",
        "project_id_for_chat_memory": "",
        "enable_chat_memory_with_history": False,
        "enable_todo_list": True,
        "empty_todo_list": True,
        "current_filename": "",
        "brand": "Trae",
        "hash_workspace": False,
        "hash_code": 0,
        "hash_file": 0,
        "hash_folder": 0,
        "is_command": False,
        "identifier": "",
        "is_inline_chat": False,
        "badge_clickable": True,
        "workspace_path": "",
        "file_path": None,
        "is_workspace_folder_changed": False,
        "is_worktree": False,
        "home_dir": "",
        "unique_user_id": device_id or user_id,
        "workspace_id": "",
        "user_data_dir": "",
        "skills_dir": None,
        "vm_session_base_dir": None,
        "work_dir": None,
        "upload_dir": None,
        "design_libraries_dir": None,
        "enable_terminal_tool": None,
        "enable_plan_mode": None,
        "language": "",
        "raw_input": "",
        "input": prompt,
        "doc_type": "",
        "sandbox_mode_enabled": "true",
        "sandbox_filesystem_config": "",
        "sandbox_network_config": None,
        "ralph_loop_context": None,
        "is_scheduled_task": None,
    }
    body: dict[str, Any] = {
        "agent_id": None,
        "tunnel_id": None,
        "is_custom_model": False,
        "provider": "",
        "conversation_id": conversation_id or str(uuid.uuid4()),
        "session_id": uuid.uuid4().hex[:24],
        "user_id": str(user_id or ""),
        "device_id": device_id,
        "ide_version": CLIENT_VERSION,
        "plugin_channel": "stable_cn",
        "agent_type": "solo_agent",
        "function": "solo_agent",
        "config_name": model,
        "model_name": model,
        "config_source": 1,
        "agent_version": "v3",
        "mode_type": 2,
        "is_solo_mode": True,
        "session_type": "side_chat",
        "permission_profile_id": "auto_approval",
        "query": "",
        "user_input": {
            "id": uuid.uuid4().hex[:24],
            "messages": [],
            "query": "",
        },
        "history_id_list": [],
        "missing_history": None,
        "available_tool_list": _available_tools(tool_names),
        "mcp_tool_list": mcp_tools,
        "mcp_tool_name": mcp_names,
        "render_context": {
            "variables": json.dumps(variables, ensure_ascii=False),
            "references": {},
        },
        "request_seq": 1,
        "queue_id": None,
        "custom_agent_list": [],
        "custom_subagent_info": {},
        "extra_config": {
            "disable_parallel_agent": True,
            "enable_todo_list": True,
            "enable_core_memory": False,
            "enable_ask_user_question_tool_user_config": True,
            "enable_init_command_user_config": False,
            "enable_chat_memory_user_config": False,
            "enable_cloud_memory_client_config": False,
            "disable_exit_plan_mode_tool": True,
            "visible_session_ids": None,
            "hooks_configured": False,
        },
        "skill_list": [],
        "skill_list_changed": False,
        "access_type": 0,
        "is_remote_req": False,
        "mcp_folder_base_path": "",
        "enable_decouple_model_extra_config": True,
        "history_message_limit": 5,
        "raw_rules": [],
    }
    if isinstance(max_tokens, (int, float)) and not isinstance(max_tokens, bool) and max_tokens > 0:
        body["max_tokens"] = min(int(max_tokens), 32768)
    return body


def _unwrap_tool_call(name: str, args: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Map the agent-v3 run_mcp wrapper back to the real client tool call."""
    if name == "run_mcp":
        inner = args.get("args") if isinstance(args.get("args"), Mapping) else {}
        real = str(args.get("tool_name") or "").strip()
        if real:
            return real, dict(inner)
    return name, dict(args)


def _loads(payload: str) -> Any:
    try:
        return json.loads(payload)
    except (TypeError, ValueError):
        return {"_raw": payload}


def _translate(
    event: str,
    data: Any,
    usage_total: dict[str, Any],
    tool_indices: Optional[dict[str, int]] = None,
) -> list[tuple[str, dict]]:
    """Map one agent-v3 SSE frame onto the SOLO consumer's event vocabulary."""
    if not isinstance(data, Mapping):
        return []
    if event == "error":
        try:
            code = int(data.get("code") or 0)
        except (TypeError, ValueError):
            code = 0
        message = data.get("message") or data.get("msg") or str(data)[:200]
        return [("error", {"code": code, "message": message})]
    if event == "thought":
        delta: dict[str, Any] = {}
        reasoning = data.get("reasoning_content")
        thought = data.get("thought")
        if isinstance(reasoning, str) and reasoning:
            delta["reasoning_content"] = reasoning
        if isinstance(thought, str) and thought:
            delta["response"] = thought
        return [("output", delta)] if delta else []
    if event in ("output", "message"):
        delta = {}
        text = data.get("response") or data.get("content")
        reasoning = data.get("reasoning_content")
        if isinstance(text, str) and text:
            delta["response"] = text
        if isinstance(reasoning, str) and reasoning:
            delta["reasoning_content"] = reasoning
        return [("output", delta)] if delta else []
    if event == "tool_call":
        tcid = str(
            data.get("toolcall_id")
            or data.get("tool_call_id")
            or data.get("toolCallId")
            or ""
        ).strip()
        name = str(data.get("tool_name") or data.get("name") or "").strip()
        if not name:
            return []
        raw_args = data.get("arguments")
        if raw_args is None and data.get("args") is not None:
            raw_args = data.get("args")
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
            except (TypeError, ValueError):
                parsed = {}
        else:
            parsed = raw_args if isinstance(raw_args, Mapping) else {}
        real_name, real_args = _unwrap_tool_call(name, parsed or {})
        call_id = tcid or ("call_" + uuid.uuid4().hex[:24])
        # Assign one index per tool call in the stream so downstream SSE
        # aggregators do not concatenate parallel calls into index 0.
        call_index = (
            tool_indices.setdefault(call_id, len(tool_indices))
            if tool_indices is not None
            else 0
        )
        return [("output", {
            "tool_calls": [
                {
                    "index": call_index,
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": real_name,
                        "arguments": json.dumps(real_args, ensure_ascii=False),
                    },
                }
            ]
        })]
    if event == "token_usage":
        src = data.get("usage") if isinstance(data.get("usage"), Mapping) else data
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = src.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                usage_total[key] = int(usage_total.get(key, 0)) + int(value)
        return []
    if event in ("turn_completion", "done", "chat_done"):
        out: list[tuple[str, dict]] = []
        if usage_total:
            usage_total.setdefault(
                "total_tokens",
                usage_total.get("prompt_tokens", 0) + usage_total.get("completion_tokens", 0),
            )
            out.append(("token_usage", {"usage": dict(usage_total)}))
            usage_total.clear()
        reason = str(data.get("finish_reason") or data.get("stop_reason") or "").strip()
        out.append(("done", {"finish_reason": reason or "stop"}))
        return out
    return []


async def stream_events(
    client: httpx.AsyncClient,
    token: str,
    user_id: str,
    body: Mapping[str, Any],
    account_id: str = "",
) -> AsyncIterator[tuple[str, dict]]:
    """Yield normalized ``(event, data)`` pairs from a create_agent_task stream.

    The emitted shape matches what the SOLO consumer already understands:
    ``output`` (content / reasoning_content / tool_calls), ``token_usage``,
    ``done`` and ``error``.
    """
    device_id, machine_id = derive_device(user_id or account_id)
    raw = json.dumps(dict(body), ensure_ascii=False).encode("utf-8")
    sealed, pin, requested_at = encrypt_body(raw)
    headers = build_headers(
        token,
        user_id,
        device_id=device_id,
        machine_id=machine_id,
        request_pin=pin,
        requested_at=requested_at,
    )
    usage_total: dict[str, Any] = {}
    tool_indices: dict[str, int] = {}
    try:
        async with client.stream(
            "POST",
            AGENT_V3_ORIGIN + TASK_PATH,
            headers=headers,
            content=sealed.encode("ascii"),
            timeout=httpx.Timeout(300.0, connect=30.0),
        ) as response:
            if response.status_code != 200:
                text = (await response.aread()).decode("utf-8", "replace")[:300]
                raise AgentV3UpstreamError(
                    f"agent-v3 HTTP {response.status_code}: {text}",
                    http_status=response.status_code,
                )
            event = ""
            data_lines: list[str] = []
            done = False
            async for line in response.aiter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
                elif line == "":
                    if event or data_lines:
                        for item in _translate(
                            event, _loads("".join(data_lines)), usage_total, tool_indices
                        ):
                            if item[0] == "done":
                                done = True
                            yield item
                    event = ""
                    data_lines = []
            if not done and (event or data_lines):
                for item in _translate(
                    event, _loads("".join(data_lines)), usage_total, tool_indices
                ):
                    yield item
    except httpx.HTTPError as exc:
        raise AgentV3UpstreamError(
            f"agent-v3 transport error: {type(exc).__name__}: {exc}"
        ) from exc
