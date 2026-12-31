"""Run the offline Windows wire gate with no retries and a persistent report."""

import argparse
import asyncio
import copy
import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path

from tests.native_wire import CAPTURE_TIMEOUT, WIRE_ORDERS, capture_native_wire


REPETITIONS = 50
FIXTURE = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "native-wire.json"


def expected_wire(*, windows):
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    if windows:
        # Windows adds one global sandbox check per connection. The normalized
        # wire groups identical requests and keeps one identical reply per flow.
        # Provider checks also read the global config and the project config.
        messages = fixture["messages"]
        starts = [m["flow"] for m in messages if m["direction"] == "outbound"
                  and m["message"].get("method") == "initialize"]
        for flow in starts:
            for index, frame in enumerate(messages):
                message = frame["message"]
                if (frame["flow"] == flow and frame["direction"] == "outbound" and "id" in message
                        and message.get("method") == "config/read" and message["params"] == {"includeLayers": False}):
                    messages.insert(index + 1, copy.deepcopy(frame))
                    break
            else:
                raise ValueError(f"Missing global config/read in the pinned {flow} flow")
        requests = (m["message"] for m in messages if m["direction"] == "outbound"
                    and "method" in m["message"] and "id" in m["message"])
        for rpc_id, message in enumerate(requests, 1):
            message["id"] = rpc_id
    return fixture


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def verify(path):
    report = json.loads(path.read_text(encoding="utf-8"))
    captures = report["captures"]
    if ("failure" in report or len(captures) != REPETITIONS or report["completed"] != REPETITIONS
            or report["platform"] != sys.platform or report["python"] != sys.version.split()[0]):
        raise ValueError("Expected 50 consecutive successful captures on this interpreter")
    expected = digest(expected_wire(windows=sys.platform == "win32"))
    for index, entry in enumerate(captures):
        if (entry["number"] != index + 1 or entry["order"] != WIRE_ORDERS[index % len(WIRE_ORDERS)]
                or entry["sha256"] != expected):
            raise ValueError(f"Invalid native wire capture {index + 1}")
    print(f"Verified {len(captures)} consecutive captures, fixture sha256={expected}")


async def stress(path):
    report = {"python": sys.version.split()[0], "platform": sys.platform, "completed": 0, "captures": []}

    def save():
        path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    def stalled(number, snapshot):
        # A blocked event loop cannot fire asyncio's own watchdog. This is
        # a standalone CI process, so terminate it after saving the last view.
        report["failure"] = {"number": number, "kind": "wall-clock watchdog", "snapshot": snapshot.copy()}
        try:
            save()
            print(json.dumps(report["failure"]), file=sys.stderr, flush=True)
        finally:
            os._exit(1)

    save()
    try:
        expected = digest(expected_wire(windows=sys.platform == "win32"))
    except Exception as exc:
        report["failure"] = {"number": 0, "kind": type(exc).__name__, "snapshot": {"phase": "expected_wire"}}
        save()
        raise
    for index in range(REPETITIONS):
        number = index + 1
        order = WIRE_ORDERS[index % len(WIRE_ORDERS)]
        snapshot = {}
        watchdog = threading.Timer(CAPTURE_TIMEOUT + 15, stalled, args=(number, snapshot))
        watchdog.daemon = True
        started = time.monotonic()
        watchdog.start()
        try:
            wire = await capture_native_wire(order=order, diagnostics=snapshot)
            actual = digest(wire)
            if actual != expected:
                raise ValueError(f"Capture {number} differs from the pinned wire ({actual} vs {expected})")
        except BaseException as exc:
            report["failure"] = {"number": number, "kind": type(exc).__name__, "snapshot": snapshot}
            save()
            raise
        finally:
            watchdog.cancel()
        elapsed = round((time.monotonic() - started) * 1000)
        report["captures"].append({"number": number, "order": order, "sha256": actual, "elapsed_ms": elapsed,
                                   "slowest_callback_ms": snapshot["slowest_callback_ms"]})
        report["completed"] = number
        save()
        print(f"{number}/{REPETITIONS} {order} {elapsed} ms", flush=True)
    verify(path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--verify", action="store_true", help="Independently verify an existing report")
    args = parser.parse_args()
    if args.verify:
        verify(args.report)
    else:
        asyncio.run(stress(args.report))
