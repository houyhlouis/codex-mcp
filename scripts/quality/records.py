"""Only collect executes an explicitly authorized, digest-bound external adapter.

One fresh process per request. The adapter is the independent evaluator's trust
boundary for provider identity, no caching and settings. Replay never runs it.
"""

from datetime import datetime, timezone
import hashlib
import subprocess
import sys

from scripts.audit_v050.public import DIMENSIONS, SERVER, require
from .plan import catalogs, register
from .public import SERVER_NAME, identity, utc
from .reference import ORDERS, ordered, prompt, reference
from .rubric import evaluate, extract
from .scores import canonical, digest, parse, read


def response(raw, request, seen):
    item = parse(raw)
    require(isinstance(item, dict) and item.get("kind") == "provider", "Synthetic or unknown evidence cannot qualify")
    require(item.keys() == {"kind", "id", "request_sha256", "judge", "input_tokens", "output_tokens",
                            "cached_tokens", "finish_reason", "content"}, "Unexpected provider record")
    judge = request["judge"]
    require(canonical(item["judge"]) == canonical(judge) and item["request_sha256"] == digest(canonical(request)),
            "Wrong model, settings or request")
    identity = item["id"]
    require(isinstance(identity, str) and identity.strip() and identity not in seen, "Missing or reused provider ID")
    require(item["finish_reason"] == "stop" and type(item["cached_tokens"]) is int and item["cached_tokens"] == 0
            and all(type(item[k]) is int and 0 < item[k] <= judge["max_" + k]
                    for k in ("input_tokens", "output_tokens")), "Cached, incomplete or over-budget response")
    require(isinstance(item["content"], str), "Expected a raw provider response string")
    content = parse(item["content"])
    require(isinstance(content, dict) and isinstance(content.get("summary"), str)
            and content["summary"].strip(), "Missing judge summary")
    scores = content.get("scores")
    require(isinstance(scores, dict) and scores.keys() in (set(DIMENSIONS.values()), set(SERVER.values()))
            and all(isinstance(v, dict) and type(v.get("score")) is int and 1 <= v["score"] <= 5
                    and isinstance(v.get("justification"), str) and v["justification"].strip()
                    for v in scores.values()), "Missing rationale or invalid score")
    seen.add(identity)
    return content


class Client:
    def __init__(self, schedule, judge, run_id, stream, seen):
        self.model = judge["snapshot"]
        self.schedule, self.judge, self.run_id = schedule, judge, run_id
        self.stream, self.seen, self.index = stream, seen, 0
        self.blocked = False

    def complete_json(self, *, system, user, response_type):
        # TDQS queues jobs even with one worker. Other jobs can run before the
        # original exception reaches the caller. Only a valid result reopens dispatch.
        require(not self.blocked, "Dispatch stopped after an incomplete or invalid response")
        self.blocked = True
        payload = prompt(system, user, response_type)
        require(digest(canonical(payload)) == self.schedule["requests_sha256"][self.index],
                "Scorer request differs from preregistered prompt")
        nonce = digest(canonical([self.run_id, self.index]))
        request = {"nonce": nonce, "judge": self.judge, "cache": False, **payload}
        raw = self.stream(request)
        content = response(raw, request, self.seen)
        validated = response_type.model_validate(content, strict=True)
        require(canonical(validated.model_dump(exclude_unset=True)) == canonical(content), "Unexpected response fields")
        self.index += 1
        self.blocked = False
        return validated


def _score(tdqs, plan, lock, stream):
    config = plan["configuration"]
    data, seen, runs, flags, summaries = catalogs(config), set(), [], {}, {}
    selected = config["selected"]
    for j, judge in enumerate(config["judges"]):
        cells = {}
        for name, arm in sorted(plan["arms"].items()):
            parsed = tdqs.parse_tool_definitions(data[name][0]).tools
            cells[name] = {}
            for order in ORDERS:
                run_id = f"{j}/{name}/{order}"
                schedule = arm["orders"][order]
                client = Client(schedule, judge, [lock, run_id], stream, seen)
                report = tdqs.score_server(concurrency=1, llm=client, server_name=SERVER_NAME,
                                           tools=ordered(parsed, order))
                require([row.name for row in report.tools] == schedule["order"] and
                        client.index == len(parsed) + 1, "Incomplete tool or coherence run")
                raw = report.model_dump(mode="json", exclude={"generated_at"})
                stream(None, {"run_id": run_id, "report": raw})
                values, issues = extract(report)
                cells[name][order] = values
                summaries[run_id] = {"overall": values["overall"], "floor": values["minimum"],
                                     "report_sha256": digest(canonical(raw))}
                if name == selected and issues:
                    flags[run_id] = issues
        runs.append({**cells, "selected": cells[selected]})
    require(len(seen) == plan["request_count"], "Unexpected number of requests")
    result = evaluate(runs, (t["name"] for t in data[selected][0]), flags)
    return {**result, "selected": selected, "runs": summaries,
            "selected_source": identity(config["arms"][selected]),
            "selected_manifest_sha256": data[selected][1]["manifest_sha256"],
            "independent_review": plan["independent_review"], "release_objective": "unverified"}


def verify(wheel, path, lock):
    require(lock, "Missing preregistered plan digest")
    plan = read(path, lock)
    tdqs, provenance = reference(wheel)
    expected = register(tdqs, provenance, plan["configuration"])
    require(canonical(expected) == canonical(plan), "Reference, arms, settings or prompts changed")
    return tdqs, plan


def _now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def collect(wheel, path, lock, provider, approved, output):
    tdqs, plan = verify(wheel, path, lock)
    require(type(approved) is int and approved == plan["request_count"] > 0, "Request count not authorized")

    with output.open("xb") as file:
        def stream(request, report=None):
            if report is not None:
                file.write(canonical(report) + b"\n")
                file.flush()
                return
            require(digest(provider.read_bytes()) == plan["configuration"]["provider_sha256"], "Changed provider")
            started = _now()
            process = subprocess.run([sys.executable, "-I", str(provider.resolve())], input=canonical(request),
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=300)
            record = {"request": request, "started": started, "ended": _now(),
                      "exit": process.returncode, "raw": process.stdout.decode("utf-8")}
            file.write(canonical(record) + b"\n")
            file.flush()
            require(process.returncode == 0, "Provider failed. Preserve partial evidence and do not retry blindly.")
            return record["raw"]

        _score(tdqs, plan, lock, stream)
    with output.open("rb") as file:
        return {"records_sha256": hashlib.file_digest(file, "sha256").hexdigest(),
                "requests": approved, "local_prediction": "pending replay"}


def replay(wheel, path, lock, records, expected):
    tdqs, plan = verify(wheel, path, lock)
    with records.open("rb") as file:
        hasher = hashlib.sha256()

        def stream(request, report=None):
            raw = file.readline()
            require(raw, "Missing request, response or report")
            hasher.update(raw)
            record = parse(raw)
            if report is not None:
                require(canonical(record) == canonical(report), "Raw score replay disagrees")
                return
            require(record.keys() == {"request", "started", "ended", "exit", "raw"} and
                    type(record["exit"]) is int and record["exit"] == 0 and
                    utc(record["started"]) <= utc(record["ended"]) <= datetime.now(timezone.utc) and
                    canonical(record["request"]) == canonical(request), "Wrong record, settings or time")
            return record["raw"]

        result = _score(tdqs, plan, lock, stream)
        require(not file.read(1) and hasher.hexdigest() == expected, "Extra or changed evidence")
    status = "inconclusive"
    if result["calibrated"] and result["independent_review"]:
        status = "passed" if result["meets_numeric_gates"] else "below target"
    return {**result, "local_prediction": status, "plan_sha256": lock, "records_sha256": expected}
