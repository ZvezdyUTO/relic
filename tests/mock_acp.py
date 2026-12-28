"""Deterministic ACP stdio peer for integration tests. All requests are recorded outside cwd."""

import json
import os
import sys
import shlex
from pathlib import Path


def entry(folder: Path, hid="a", mode="") -> dict:
    return {"id": hid, "enabled": True, "command": sys.executable,
            "args": shlex.join([str(Path(__file__).with_name("mock_acp.py").resolve()), str(folder / hid), mode])}


def send(**msg):
    print(json.dumps(dict(jsonrpc="2.0", **msg)), flush=True)


def update(event_kind, **data):
    send(method="session/update", params={"sessionId": sid, "update": {"sessionUpdate": event_kind, **data}})


if __name__ == "__main__":
    options = [
        {"id": "agent-model", "category": "model", "currentValue": "m1",
         "options": [{"value": "m1", "name": "Main"}, {"value": "m2", "name": "Fast"}]},
        {"id": "depth", "category": "thought_level", "currentValue": "low",
         "options": [{"value": "low", "name": "Low"}, {"value": "high", "name": "High"}]},
    ]
    sessions = {}
    pending = {}
    mode = sys.argv[2] if len(sys.argv) > 2 else ""
    for line in sys.stdin:
        assert not os.listdir()
        if mode == "noisy":
            print("\nstarting agent...\nnull", flush=True)
        msg = json.loads(line)
        assert msg["jsonrpc"] == "2.0"
        with open(sys.argv[1], "a", encoding="utf-8") as log:
            print(json.dumps(msg), file=log)
        method = msg.get("method")
        params = msg.get("params", {})
        sid = params.get("sessionId", "")
        mid = msg.get("id")
        result = {}
        if not method:
            if mid == "perm" and mode == "agent" and pending:
                perm_sid, prompt_mid = pending.pop("perm_turn", ("", None))
                outcome = ((msg.get("result") or {}).get("outcome") or {})
                if prompt_mid is not None:
                    if outcome.get("outcome") == "selected" and outcome.get("optionId") == "allow_once_id":
                        sid = perm_sid
                        cwd_name = Path(sessions.get(perm_sid, {}).get("cwd", "")).name
                        text = f"工具已完成\n工作目录:{cwd_name}"
                        update("agent_message_chunk", content={"type": "text", "text": text})
                        send(id=prompt_mid, result={"stopReason": "end_turn"})
                    else:
                        send(id=prompt_mid, result={"stopReason": "cancelled"})
            continue
        if method == "initialize":
            assert params["protocolVersion"] == 1 and params["clientCapabilities"]["session"]["notices"] == {}
            assert params["clientInfo"]["name"] == "relic"
            result = {"agentInfo": {"name": "Mock"}, "agentCapabilities": {
                "promptCapabilities": {"image": mode != "blind"}, "sessionCapabilities": {"close": {}, "resume": {}},
            }}
            if mode == "legacy":
                result = {"agent_info": {"name": "Legacy"}, "agent_capabilities": {
                    "prompt_capabilities": {"image": True}, "session_capabilities": {"close": {}},
                }}
        elif method == "session/new":
            if mode != "agent":
                assert params["cwd"] == os.getcwd()
            assert not params["mcpServers"]
            sid = f"{os.getpid()}-private-{len(sessions)}"
            sessions[sid] = {"cwd": params["cwd"]}
            result = {"sessionId": sid, "configOptions": options}
            if mode == "legacy":
                result = {"sessionId": sid, "models": {"availableModels": [{"modelId": "old", "name": "Old"}]}}
        elif method == "session/resume":
            sessions[sid] = {"cwd": params.get("cwd", "")}
        elif method == "session/set_config_option":
            if mode == "legacy":
                send(id=mid, error={"code": -32601, "message": "Method not found"})
                continue
            assert params["configId"] in ("agent-model", "depth")
            sessions[sid][params["configId"]] = params["value"]
            if params["configId"] == "agent-model" and params["value"] in ("m2", "m3"):
                effort = "high" if params["value"] == "m2" else "xhigh"
                result = {"configOptions": [{**options[1], "options": [{"value": effort}]}]}
        elif method == "session/prompt":
            prompt = params["prompt"][0]["text"]
            model = sessions[sid].get("agent-model")
            update("agent_thought_chunk", content={"type": "text", "text": "SECRET THOUGHT"})
            if model in ("web", "local_search"):
                source = "webSearch" if model == "web" else "mcpToolCall"
                update("tool_call", toolCallId="q", kind="search", rawInput={"type": source})
                update("tool_call_update", toolCallId="q", status="completed")
            if mode == "agent" and "RUN_TOOL" in prompt:
                pending[sid] = mid
                pending["perm_turn"] = (sid, mid)
                update("tool_call", toolCallId="run_cmd")
                send(
                    id="perm",
                    method="session/request_permission",
                    params={
                        "sessionId": sid,
                        "options": [
                            {"optionId": "reject_id", "kind": "reject_once", "name": "Reject"},
                            {"optionId": "allow_once_id", "kind": "allow_once", "name": "Allow once"},
                        ],
                    },
                )
                continue
            if "BLOCK" in prompt or model in ("tool", "tool_only", "tool_both", "ask_once"):
                pending[sid] = mid
                if model in ("tool_only", "tool_both"):
                    update("tool_call", toolCallId="read")
                if model in ("tool", "tool_both", "ask_once"):
                    options_for_call = [{"kind": "allow_once", "optionId": "once"}] if model == "ask_once" else []
                    send(id="perm", method="session/request_permission",
                         params={"sessionId": sid, "options": options_for_call})
                continue
            if model == "update":
                send(id="unknown", method="fs/read_text_file", params={"sessionId": sid})
                update("config_option_update", configOptions=[
                    {"id": "depth", "category": "thought_level", "options": [{"value": "xhigh"}]}
                ])
            if model in ("quota", "context"):
                message = "quota exceeded retry after 60s" if model == "quota" else "maximum context length"
                send(id=mid, error={"code": -32000, "message": message})
                continue
            if model == "notice":
                update("notice", severity="warning", title="Internal startup warning")
            if model == "gate":
                reply = "是" if "值得接话" in prompt else "否"
            else:
                reply = "1: 今天不想上班"
            for text in (reply[:1], reply[1:]):
                update("agent_message_chunk", content={"type": "text", "text": text})
            result = {"stopReason": "end_turn"}
        elif method == "session/cancel":
            if sid in pending:
                send(id=pending.pop(sid), result={"stopReason": "cancelled"})
            continue
        elif method not in ("session/close", "session/set_model"):
            raise AssertionError(method)
        send(id=mid, result=result)
