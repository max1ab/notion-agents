"""Minimal probe: start codex app-server over stdio and run one turn."""
import asyncio
import json
import shutil
import subprocess
import sys


async def main():
    prompt = sys.argv[1] if len(sys.argv) > 1 else "Reply with exactly: APP_SERVER_OK"
    cwd = sys.argv[2] if len(sys.argv) > 2 else "."
    proc = await asyncio.create_subprocess_exec(
        shutil.which("codex"), "app-server", "--listen", "stdio://",
        cwd=cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)

    def send(obj):
        proc.stdin.write((json.dumps(obj) + "\n").encode())

    async def call(request_id, method, params):
        send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            line = await proc.stdout.readline()
            if not line:
                raise SystemExit("app-server closed stdout")
            event = json.loads(line)
            if event.get("id") == request_id:
                if "error" in event:
                    raise SystemExit(f"{method} failed: {json.dumps(event['error'], ensure_ascii=False)}")
                return event["result"]
            print("event:", event.get("method"), json.dumps(event.get("params"), ensure_ascii=False)[:160])

    result = await call(1, "initialize", {"clientInfo": {"name": "notion-agent", "title": "Notion Agents", "version": "0.1.0"}})
    print("initialize ->", json.dumps(result)[:200])
    send({"jsonrpc": "2.0", "method": "initialized"})
    result = await call(2, "thread/start", {
        "cwd": cwd, "approvalPolicy": "never", "ephemeral": False,
        "sandbox": "workspace-write"})
    print("thread/start ->", json.dumps(result)[:400])
    thread_id = result["thread"]["id"]
    result = await call(3, "turn/start", {"threadId": thread_id, "input": [{"type": "text", "text": prompt}]})
    print("turn/start ->", json.dumps(result)[:200])
    while True:
        line = await proc.stdout.readline()
        if not line:
            break
        event = json.loads(line)
        method = event.get("method")
        if method == "item/completed":
            item = event["params"]["item"]
            if item.get("type") == "agentMessage":
                print("agentMessage:", item["text"][:300])
        elif method == "turn/completed":
            print("turn/completed:", event["params"]["turn"].get("status"), json.dumps(event["params"]["turn"].get("error")))
            break
        elif "id" in event and "method" in event:
            print("server request:", json.dumps(event, ensure_ascii=False)[:300])
    proc.stdin.close()
    try:
        await asyncio.wait_for(proc.wait(), 10)
    except asyncio.TimeoutError:
        proc.kill()
    print("exit", proc.returncode)
    print("stderr tail:", (await proc.stderr.read()).decode(errors="replace")[-500:])


asyncio.run(main())
