"""Minimal ACP agent for tests. Behaviour via env FAKE_ACP: ok | rate_limit | hang | refuse."""
import json
import os
import sys
import time

mode = os.environ.get("FAKE_ACP", "ok")
log = open(os.environ.get("FAKE_ACP_LOG", os.devnull), "a")


def send(o):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **o}) + "\n")
    sys.stdout.flush()


def read():
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    m = json.loads(line)
    log.write(json.dumps(m) + "\n")
    log.flush()
    return m


while True:
    m = read()
    method, rid = m.get("method"), m.get("id")
    p = m.get("params") or {}
    if method == "initialize":
        send({"id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": False}, "authMethods": []}})
    elif method == "session/new":
        send({"id": rid, "result": {"sessionId": "sess_fake_1"}})
    elif method == "session/resume":
        send({"id": rid, "result": {}})
    elif method in ("session/set_mode", "session/set_config_option"):
        send({"id": rid, "result": {}})
    elif method == "session/cancel":
        log.write("CANCELLED\n")
        log.flush()
    elif method == "session/prompt":
        sid = p["sessionId"]
        if mode == "rate_limit":
            send({"id": rid, "error": {"code": -32000, "message": "Rate limit reached: try again in 120 seconds"}})
            continue
        if mode == "empty":
            send({"id": rid, "result": {"stopReason": "end_turn", "usage": {"totalTokens": 0}}})
            continue
        def update(kind, **kw):
            send({"method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": kind, **kw}}})

        def wait_cancel():
            while True:
                c = read()
                if c.get("method") == "session/cancel":
                    log.write("CANCELLED\n")
                    log.flush()
                    send({"id": rid, "result": {"stopReason": "cancelled"}})
                    break

        if mode == "busy_quiet_updates":  # works ~3 s, only thoughts and tool updates, then finishes
            for i in range(10):
                update("agent_thought_chunk", content={"type": "text", "text": "thinking "})
                update("tool_call_update", toolCallId="c1", status="in_progress")
                time.sleep(0.3)
            update("agent_message_chunk", content={"type": "text", "text": "done"})
            send({"id": rid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}}})
            continue
        if mode == "work_then_silent":  # writes the result, then never ends the turn
            with open(os.path.join(os.getcwd(), "out.txt"), "w") as f:
                f.write("written by fake acp agent\n")
            update("tool_call", toolCallId="c1", title="write out.txt", status="completed")
            wait_cancel()
            continue
        if mode in ("hang", "silent"):  # keep reading so a session/cancel is seen, like a real agent
            while True:
                c = read()
                if c.get("method") == "session/cancel":
                    log.write("CANCELLED\n")
                    log.flush()
                    send({"id": rid, "result": {"stopReason": "cancelled"}})
                    break
            continue
        send({"id": 900, "method": "session/request_permission", "params": {
            "sessionId": sid, "toolCall": {"toolCallId": "c1", "title": "write out.txt"},
            "options": [{"optionId": "allow-once", "name": "Allow", "kind": "allow_once"},
                        {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"}]}})
        reply = read()
        chosen = ((reply.get("result") or {}).get("outcome") or {}).get("optionId")
        if chosen == "allow-once":
            with open(os.path.join(os.getcwd(), "out.txt"), "w") as f:
                f.write("written by fake acp agent\n")
        send({"id": 901, "method": "fs/read_text_file", "params": {"sessionId": sid, "path": "/etc/hostname"}})
        read()  # client must refuse: we did not offer fs
        send({"method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "write"}}})
        send({"method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "done: " + str(chosen)}}}})
        send({"method": "session/update", "params": {"sessionId": sid, "update": {
            "sessionUpdate": "usage_update", "used": 1234, "size": 200000, "cost": {"amount": 0.0123, "currency": "USD"}}}})
        send({"id": rid, "result": {"stopReason": "refusal" if mode == "refuse" else "end_turn",
                                    "usage": {"inputTokens": 258, "outputTokens": 12, "totalTokens": 9230, "cachedReadTokens": 8960}}})
