#!/usr/bin/env python3
"""Scriptable fake ACP agent for tests (stdlib only, speaks JSON-RPC over stdio).

Usage: ``python fake_acp_agent.py [mode]``
  mode ``hang``    never reads or answers (used to test close() and timeouts)
  mode ``nomodel`` session/new advertises no model config option
  mode ``noeffort`` session/new advertises no thought_level (effort) config option
  mode ``nosession`` initialize works, session/new never gets an answer

Tokens recognised inside a session/prompt text:
  ``READ <abs path>``    fs/read_text_file; reports ``READ:<content>`` or ``READERR:<code>:<msg>``
  ``WRITE <abs path>``   fs/write_text_file ("written-by-agent"); reports ``WRITEOK`` or ``WRITEERR:<code>:<msg>``
  ``PERM_READ``          session/request_permission with toolCall.kind=read; reports ``PERM_RESULT:<json>``
  ``PERM_EDIT``          same with toolCall.kind=edit
  ``SLOW``               after one chunk, waits for session/cancel and returns stopReason cancelled
"""
import json
import re
import sys
import time

MODE = sys.argv[1] if len(sys.argv) > 1 else "normal"
MODELS = ["m1", "m2"]
EFFORTS = ["low", "high", "max", "default"]
SESSIONS: dict[str, dict] = {}
CANCELLED: set[str] = set()
_request_counter = 1000


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def notify_update(session_id: str, update: dict) -> None:
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session_id, "update": update}})


def chunk(session_id: str, text: str) -> None:
    notify_update(session_id, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})


def reply(request_id, result=None, error=None) -> None:
    if error is not None:
        send({"jsonrpc": "2.0", "id": request_id, "error": error})
    else:
        send({"jsonrpc": "2.0", "id": request_id, "result": result})


def next_request_id() -> int:
    global _request_counter
    _request_counter += 1
    return _request_counter


def read_message():
    while True:
        line = sys.stdin.readline()
        if line == "":
            return None
        line = line.strip()
        if line:
            return json.loads(line)


def note_cancel(message: dict) -> None:
    if message.get("method") == "session/cancel":
        CANCELLED.add(message.get("params", {}).get("sessionId"))


def await_response(request_id: int) -> dict:
    while True:
        message = read_message()
        if message is None:
            sys.exit(0)
        note_cancel(message)
        if "id" in message and "method" not in message and message["id"] == request_id:
            return message


def await_cancel(session_id: str) -> None:
    while session_id not in CANCELLED:
        message = read_message()
        if message is None:
            sys.exit(0)
        note_cancel(message)


def config_options(session_id: str) -> list:
    if MODE == "nomodel":
        return []
    options = [
        {
            "id": "model",
            "name": "Model",
            "category": "model",
            "type": "select",
            "currentValue": SESSIONS[session_id]["model"],
            "options": [{"value": value} for value in MODELS],
        }
    ]
    if MODE != "noeffort":
        options.append(
            {
                "id": "effort",
                "name": "Effort",
                "category": "thought_level",
                "type": "select",
                "currentValue": SESSIONS[session_id].get("effort", "default"),
                "options": [{"value": value} for value in EFFORTS],
            }
        )
    return options


def ask_permission(session_id: str, kind: str) -> None:
    request_id = next_request_id()
    send(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "session/request_permission",
            "params": {
                "sessionId": session_id,
                "toolCall": {"toolCallId": "tc-1", "title": "demo tool", "kind": kind},
                "options": [
                    {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "reject-once", "name": "Reject once", "kind": "reject_once"},
                ],
            },
        }
    )
    response = await_response(request_id)
    payload = response.get("result") if "result" in response else {"error": response.get("error")}
    chunk(session_id, "PERM_RESULT:" + json.dumps(payload))


def client_fs(session_id: str, method: str, params: dict):
    request_id = next_request_id()
    send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params, sessionId=session_id)})
    return await_response(request_id)


def handle_prompt(request_id, params: dict) -> None:
    session_id = params.get("sessionId")
    text = "".join(block.get("text", "") for block in params.get("prompt", []) if block.get("type") == "text")
    chunk(session_id, "chunk-1 ")
    if "SLOW" in text:
        chunk(session_id, "slow-start")
        await_cancel(session_id)
        reply(request_id, {"stopReason": "cancelled"})
        return
    chunk(session_id, "chunk-2")
    notify_update(session_id, {"sessionUpdate": "usage_update", "used": 42, "size": 1000})
    notify_update(session_id, {"sessionUpdate": "subagent_update", "subagentId": "sa-1", "status": "completed"})
    read = re.search(r"(?<![A-Z_])READ (\S+)", text)
    if read:
        response = client_fs(session_id, "fs/read_text_file", {"path": read.group(1)})
        if "error" in response:
            chunk(session_id, f"READERR:{response['error'].get('code')}:{response['error'].get('message')}")
        else:
            chunk(session_id, "READ:" + response["result"]["content"])
    write = re.search(r"(?<![A-Z_])WRITE (\S+)", text)
    if write:
        response = client_fs(
            session_id, "fs/write_text_file", {"path": write.group(1), "content": "written-by-agent"}
        )
        if "error" in response:
            chunk(session_id, f"WRITEERR:{response['error'].get('code')}:{response['error'].get('message')}")
        else:
            chunk(session_id, "WRITEOK")
    if "PERM_READ" in text:
        ask_permission(session_id, "read")
    elif "PERM_EDIT" in text:
        ask_permission(session_id, "edit")
    reply(request_id, {"stopReason": "end_turn"})


def main() -> None:
    if MODE == "hang":
        while True:
            time.sleep(0.2)
    while True:
        message = read_message()
        if message is None:
            return
        if "id" not in message:
            note_cancel(message)
            continue
        method = message.get("method")
        request_id = message["id"]
        params = message.get("params") or {}
        if method == "initialize":
            reply(
                request_id,
                {
                    "protocolVersion": 1,
                    "agentCapabilities": {
                        "loadSession": True,
                        "promptCapabilities": {"image": False, "audio": False, "embeddedContext": False},
                    },
                    "authMethods": [],
                    "agentInfo": {"name": "fake-acp", "version": "0.0.0"},
                },
            )
        elif method == "session/new":
            if MODE == "nosession":
                continue  # never answer: simulates an agent stuck on session creation
            session_id = f"sess-{len(SESSIONS) + 1}"
            SESSIONS[session_id] = {"model": MODELS[0], "effort": "default", "cwd": params.get("cwd")}
            reply(request_id, {"sessionId": session_id, "configOptions": config_options(session_id)})
        elif method == "session/load":
            session_id = params.get("sessionId")
            SESSIONS.setdefault(session_id, {"model": MODELS[0], "cwd": params.get("cwd")})
            reply(request_id, {"configOptions": config_options(session_id)})
        elif method == "session/set_config_option":
            session_id = params.get("sessionId")
            config_id = params.get("configId")
            value = params.get("value")
            allowed = {"model": MODELS, "effort": EFFORTS if MODE != "noeffort" else []}
            if session_id not in SESSIONS or config_id not in allowed or value not in allowed[config_id]:
                reply(request_id, error={"code": -32602, "message": "invalid config option"})
            else:
                SESSIONS[session_id][config_id] = value
                reply(request_id, {"configOptions": config_options(session_id)})
        elif method == "session/set_mode":
            reply(request_id, {})
        elif method == "session/prompt":
            handle_prompt(request_id, params)
        else:
            reply(request_id, error={"code": -32601, "message": f"method not found: {method}"})


if __name__ == "__main__":
    main()
