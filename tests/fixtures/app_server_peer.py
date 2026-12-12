"""Strict stdio peer run in its own process by test_live_transports."""
import json
import sys
import time
from pathlib import Path


def read():
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    return json.loads(line)


def send(**msg):
    print(json.dumps(msg), flush=True)


def respond(request, result):
    send(id=request["id"], result=result)


def emit(method, **params):
    send(method=method, params=dict(threadId="native", turnId="turn-1", **params))


def message(item_id, text, **fields):
    return dict(type="agentMessage", id=item_id, text=text, **fields)


def completed(status="completed", items=()):
    emit("turn/completed", turn=dict(id="turn-1", status=status, items=items))


def request(rid, method, **fields):
    send(id=rid, method=method, params=dict(threadId="native", turnId="turn-1", itemId=str(rid), **fields))


def main():
    assert sys.argv[1:] == ["app-server", "--listen", "stdio://"]
    sys.stdout.buffer.write(b"startup diagnostic: " + bytes([255, 10]))
    sys.stdout.buffer.flush()
    init = read()
    assert init["method"] == "initialize"
    fresh = init["params"]["capabilities"]["experimentalApi"]
    assert isinstance(fresh, bool)
    respond(init, {})
    assert read()["method"] == "initialized"
    thread = read()
    if fresh:
        # New dispatches look up their desktop project before opening a thread.
        assert thread["method"] == "project/list"
        respond(thread, {"data": [{"id": "demo", "roots": [{"path": str(Path.cwd())}]}]})
        thread = read()
        assert thread["method"] == "thread/start" and thread["params"]["projectId"] == "demo"
        respond(thread, {"thread": {"id": "native", "projectId": "demo", "turns": []}})
        start = read()
        assert start["method"] == "turn/start" and start["params"]["input"][0]["text"] == "series"
        respond(start, {"turn": {"id": "turn-1"}})
        for n in range(1, 22):
            request(n, "item/tool/requestUserInput", questions=[dict(id="go", question=f"Continue {n}?")])
            assert read() == {"id": n, "result": {"answers": {"go": {"answers": ["yes"]}}}}
            emit("serverRequest/resolved", requestId=n)
        completed(items=[message("final", "21 answers received")])
        return
    if thread["method"] == "config/read":
        respond(thread, {"config": {"model": "fixture-default"}})
        thread = read()
    question = "继续只读检查，还是停止任务？"
    assert thread["method"] == "thread/resume"
    params = thread["params"]
    assert params["threadId"] == "native" and params["cwd"] == str(Path.cwd())
    assert params["ephemeral"] is False and params["sandbox"] == "read-only" and "approvalPolicy" not in params
    respond(thread, {"thread": dict(id="native", path="rollout.jsonl", turns=[dict(items=[message("old", question)])])})
    start = read()
    assert start["method"] == "turn/start" and start["params"]["effort"] == "high"
    case = start["params"]["input"][0]["text"]
    respond(start, {"turn": {"id": "turn-1"}})
    if case == "rpc":
        form = [dict(id="path", question="Which?", isOther=True, options=[dict(label="A", description="First")]),
                dict(id="why", question="Reason?", options=None)]
        request(50, "item/tool/requestUserInput", questions=form)
        assert read() == {"id": 50, "result": {"answers": {"path": {"answers": ["A"]}, "why": {"answers": ["reason"]}}}}
        emit("serverRequest/resolved", requestId=50)
        for rid, method, decision in [("cmd", "commandExecution", "decline"), (52, "fileChange", "accept")]:
            request(rid, "item/" + method + "/requestApproval", reason="native details")
            assert read() == {"id": rid, "result": {"decision": decision}}
        request("withdrawn", "item/commandExecution/requestApproval", command="never")
        emit("serverRequest/resolved", requestId="withdrawn")
        emit("item/started", item=dict(id="command", type="commandExecution", command="pwd"))
        emit("item/commandExecution/outputDelta", itemId="command", delta="output")
        emit("item/completed", item=dict(id="command", type="commandExecution", exitCode=0))
        emit("item/completed", item=dict(id="file", type="fileChange", status="completed",
             changes=[dict(path="x", kind=dict(type="add"), diff="+hello"),
                      dict(path="old.txt", kind=dict(type="update", move_path="new.txt"), diff="-before\n+after")]))
        emit("thread/tokenUsage/updated", tokenUsage=dict(modelContextWindow=100, last=dict(totalTokens=92)))
        item = dict(id="compaction", type="contextCompaction")
        emit("item/started", item=item)
        emit("thread/tokenUsage/updated", tokenUsage=dict(modelContextWindow=100, total=dict(totalTokens=8000),
             last=dict(totalTokens=6, inputTokens=3, cachedInputTokens=1, outputTokens=3, reasoningOutputTokens=0)))
        emit("item/completed", item=item)
        emit("thread/compacted")
        emit("item/completed", item=message("note", question, phase="commentary"))
        completed(items=[message("final", "OK")])
    elif case in ("steer", "race", "buffered"):
        if case == "steer":
            item = message("new", "", delivery="async", questions=[{"title": "Choose one", "options": ["A", "B"]}])
        else:
            item = message("new", question)
        emit("item/completed", item=item)
        if case == "buffered":
            completed(items=[item])
            return
        steer = read()
        assert steer["method"] == "turn/steer" and steer["params"]["expectedTurnId"] == "turn-1"
        assert "choice" in steer["params"]["input"][0]["text"]
        if case == "steer":
            respond(steer, {"turnId": "turn-1"})
            completed(items=[item])
        else:
            completed(items=[item])
            send(id=steer["id"], error=dict(code=-32600, message="no active turn"))
    elif case in ("stubborn", "interrupt"):
        request("stop", "item/fileChange/requestApproval", reason="scope")
        interrupt = read()
        assert interrupt["method"] == "turn/interrupt" and interrupt["params"] == {"threadId": "native", "turnId": "turn-1"}
        assert read() == {"id": "stop", "result": {"decision": "decline"}}
        Path("interrupted").touch()
        if case == "stubborn":
            time.sleep(30)
        completed("interrupted")
    else:
        assert "choice" in case
        completed(items=[message("next-turn", "continued OK")])


if __name__ == "__main__":
    main()
