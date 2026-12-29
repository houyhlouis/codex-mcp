"""Observe synthetic Codex client method counts across the real server.py pipes.

Replies pass through byte for byte. The sole request variation removes the
advertised elicitation capability on the explicitly named no_form call.
"""

import json
import subprocess
import sys
import threading
from pathlib import Path


def relay(config, mode):
    server = Path(__file__).resolve().parents[1] / "server.py"
    requests = {}
    lock = threading.Lock()
    args = [sys.executable, str(server), "--config", str(config), "serve"]
    if mode != "auto":
        args.extend(("--task-mode", mode))
    with (config.with_suffix(".jsonl").open("a", encoding="utf-8") as log,
          subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as bridge):
        def record(row):
            with lock:
                print(json.dumps(row), file=log, flush=True)

        def forward():
            with bridge.stdin:
                for line in sys.stdin.buffer:
                    frame = json.loads(line)
                    params = frame.get("params", {})
                    meta = params.get("_meta", {})
                    call, method = meta.get("callId"), frame["method"]
                    if "id" in frame:
                        requests[frame["id"]] = (call, method)
                    caps = meta.get("io.modelcontextprotocol/clientCapabilities", {})
                    row = {"call": call, "method": method, "version": meta.get("io.modelcontextprotocol/protocolVersion"),
                           "client": meta.get("io.modelcontextprotocol/clientInfo", {}).get("version"),
                           "tasks": "io.modelcontextprotocol/tasks" in caps.get("extensions", {})}
                    if call == "no_form":
                        row["suppressed"] = "elicitation" in caps
                        caps.pop("elicitation", None)
                        line = json.dumps(frame).encode() + b"\n"
                    record(row)
                    bridge.stdin.write(line)
                    bridge.stdin.flush()

        reader = threading.Thread(target=forward)
        reader.start()
        for line in bridge.stdout:
            frame = json.loads(line)
            call, method = requests.pop(frame.get("id"), (None, None))
            value = frame.get("result", {})
            if call:
                details = value.get("_meta", {}).get("codex-local-mcp/pendingRequests", [])
                record({"call": call, "reply": method, "type": value.get("resultType"), "status": value.get("status"),
                        "forms": len(value["inputRequests"]) if "inputRequests" in value else None,
                        "kinds": [d["kind"] for d in details], "ids": all(d["pending_request_id"] for d in details)})
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
        reader.join()
        return bridge.wait()


if __name__ == "__main__":
    raise SystemExit(relay(Path(sys.argv[1]), sys.argv[2]))
