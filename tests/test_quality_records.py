"""Synthetic inputs and rejection cases. These fixtures contain no provider completions."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts.quality.plan import CHECKS, TREATMENTS, catalogs, judges, readiness
from scripts.quality.records import Client, collect, replay, response
from scripts.quality.reference import ORDERS, control, ordered, prompt, reference
from scripts.quality.scores import ARCHIVE, DIMENSIONS, canonical, digest, read
from tests.test_quality_public import STAMP, manifest


def judge(number):
    return {"snapshot": f"synthetic-2026-01-0{number}", "endpoint": "https://example.invalid",
            "reasoning": "none", "temperature": 0, "top_p": 1, "max_input_tokens": 1024, "max_output_tokens": 512}


def treatments():
    baseline = control("0.5.0")[0]
    instructions = (ARCHIVE / "instructions-full.txt").read_bytes().decode()
    annotations, descriptions, repaired, candidate = [deepcopy(baseline) for _ in TREATMENTS]
    for tool in annotations:
        tool.setdefault("annotations", {"readOnlyHint": False})
    for tools, name in zip((descriptions, repaired, candidate), TREATMENTS[1:], strict=True):
        tools[0]["description"] = "Synthetic input for " + name
    arms = {name: manifest(tools, instructions)
            for name, tools in zip(TREATMENTS, (annotations, descriptions, repaired, candidate), strict=True)}
    return {"arms": arms, "selected": "candidate-full"}


class QualityRecordsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def test_two_independent_judges_and_frozen_budgets(self):
        judges([judge(1), judge(2)])
        for settings in ([judge(1)], [judge(1), judge(1)], [judge(1), judge(2), judge(3)]):
            with self.assertRaises(ValueError):
                judges(settings)
        for change in ({"snapshot": "moving-latest"}, {"temperature": True}, {"top_p": 0},
                       {"max_output_tokens": 0}, {"max_input_tokens": 0.5}, {"token": "forbidden"},
                       {"endpoint": "https://example.invalid?key=forbidden"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                judges([judge(1), {**judge(2), **change}])

    def test_frozen_controls_and_treatment_isolation(self):
        config = treatments()
        data = catalogs(config)
        self.assertEqual((len(data["v04-full"][0]), len(data["v05-full"][0])), (34, 29))
        self.assertEqual(data["v05-full"][1]["catalog_sha256"],
                         "2896edded82960622c7dd0ee86dca3a167de16ba4825b37d92370d166cf2987b")
        for name in TREATMENTS:
            with self.subTest(name), self.assertRaises(ValueError):
                catalogs({**config, "arms": {k: v for k, v in config["arms"].items() if k != name}})
        arms = config["arms"]
        for change in ({"descriptions-full": arms["annotations-full"]},
                       {"annotations-full": arms["descriptions-full"]},
                       {"candidate-full": arms["repaired-full"]}):
            with self.assertRaises(ValueError):
                catalogs({**config, "arms": {**arms, **change}})

    def test_three_distinct_reproducible_sibling_orders(self):
        tools = [type("Tool", (), {"name": row["name"]}) for row in control("0.5.0")[0]]
        orders = [[t.name for t in ordered(tools, key)] for key in ORDERS]
        self.assertEqual(orders[0], list(reversed(orders[1])))
        self.assertEqual(len(set(map(tuple, orders))), 3)
        self.assertEqual(ordered(tools[::-1], ORDERS[2]), ordered(tools, ORDERS[2]))
        with self.assertRaises(ValueError):
            ordered(tools, "after-unblinding")

    def test_review_is_bound_to_manifest_and_every_tool(self):
        tools = control("0.5.0")[0]
        evidence = {"manifest_sha256": "synthetic", "checks": dict.fromkeys(CHECKS, True),
                    "reviewers": [{"id": i, "without_instructions": True,
                                   "alternatives": {t["name"]: "Synthetic input" for t in tools}} for i in ("a", "b")]}
        self.assertFalse(readiness(None, "synthetic", tools))
        self.assertTrue(readiness(evidence, "synthetic", tools))
        with self.assertRaises(ValueError):
            readiness(evidence, "other", tools)
        for key in CHECKS:
            with self.subTest(key), self.assertRaises(ValueError):
                readiness({**evidence, "checks": {**evidence["checks"], key: False}}, "synthetic", tools)
        for change in ({"id": "b"}, {"without_instructions": False}, {"alternatives": {}}):
            altered = deepcopy(evidence)
            altered["reviewers"][0].update(change)
            with self.assertRaises(ValueError):
                readiness(altered, "synthetic", tools)

    def test_synthetic_cached_incomplete_or_substituted_records_rejected(self):
        request = {"judge": judge(1), "nonce": "synthetic"}
        blank = {"judge": judge(1), "kind": "provider", "id": "test", "request_sha256": digest(canonical(request)),
                 "input_tokens": 100, "output_tokens": 50, "cached_tokens": 0, "finish_reason": "stop",
                 "content": '{"summary":"","scores":{}}'}
        for patch_data in ({"kind": "synthetic"}, {"kind": "scripted"}, {"judge": judge(2)},
                           {"request_sha256": "other"}, {"cached_tokens": 1}, {"finish_reason": "length"},
                           {"input_tokens": 1025}, {"output_tokens": 513}, {"input_tokens": True}, {"id": ""}, {}):
            with self.subTest(patch_data=patch_data), self.assertRaises(ValueError):
                response(canonical({**blank, **patch_data}), request, set())
        with self.assertRaisesRegex(ValueError, "reused"):
            response(canonical(blank), request, {"test"})

    def test_changed_prompts_and_missing_authorization_never_invoke_adapter(self):
        class Contract:
            @staticmethod
            def model_json_schema():
                return {}

        with patch("subprocess.run") as provider:
            client = Client({"requests_sha256": ["0" * 64]}, judge(1), [], provider, set())
            with self.assertRaisesRegex(ValueError, "preregistered"):
                client.complete_json(system="changed", user="request", response_type=Contract)
            with patch("scripts.quality.records.verify", return_value=(None, {"request_count": 100})):
                for count in (0, 99, 101, True):
                    with self.assertRaisesRegex(ValueError, "authorized"):
                        collect(None, None, None, None, count, self.directory / "never-created")
            provider.assert_not_called()
        with self.assertRaisesRegex(ValueError, "wheel"):
            reference(ARCHIVE / "history.json")
        with self.assertRaisesRegex(ValueError, "Digest"):
            read(ARCHIVE / "history.json", "0" * 64)

    def test_queued_work_stops_before_a_second_request_on_any_failure(self):
        class NegativeContract:
            @staticmethod
            def model_json_schema():
                return {}

            @classmethod
            def model_validate(cls, content, *, strict):
                if content.get("extra"):
                    return cls()
                raise ValueError("Synthetic schema failure")

            def model_dump(self, *, exclude_unset):
                return {}  # Dropped response fields must also stop dispatch.

        fingerprint = digest(canonical(prompt("s", "u", NegativeContract)))
        schedule = {"requests_sha256": [fingerprint] * 29}
        for case in ("timeout", "adapter", "not-json", "missing-kind", "synthetic", "empty-summary",
                     "missing-score", "invalid-score", "bool-score", "empty-rationale", "schema", "extra"):
            calls = []

            def stream(request):
                calls.append(request)
                if case == "timeout":
                    raise subprocess.TimeoutExpired("offline-stub", 1)
                if case == "adapter":
                    raise OSError("Synthetic adapter failure")
                if case in ("not-json", "missing-kind"):
                    return b"{" if case == "not-json" else b"{}"
                scores = {key: {"score": 1, "justification": "synthetic"} for key in DIMENSIONS.values()}
                content = {"summary": "synthetic negative", "scores": scores}
                if case == "empty-summary":
                    content["summary"] = " "
                elif case == "missing-score":
                    scores.pop("purpose_clarity")
                elif case in ("invalid-score", "bool-score"):
                    scores["purpose_clarity"]["score"] = 6 if case == "invalid-score" else True
                elif case == "empty-rationale":
                    scores["purpose_clarity"]["justification"] = ""
                elif case == "extra":
                    content["extra"] = True
                return canonical({"judge": judge(1), "kind": "synthetic" if case == "synthetic" else "provider",
                                  "id": "negative", "request_sha256": digest(canonical(request)),
                                  "input_tokens": 100, "output_tokens": 50, "cached_tokens": 0,
                                  "finish_reason": "stop", "content": canonical(content).decode()})

            with self.subTest(case):
                client = Client(schedule, judge(1), [], stream, set())
                with ThreadPoolExecutor(max_workers=1) as executor:
                    pending = [executor.submit(client.complete_json, system="s", user="u", response_type=NegativeContract)
                               for _ in range(29)]
                self.assertIsNotNone(pending[0].exception())
                self.assertTrue(all("Dispatch stopped" in str(f.exception()) for f in pending[1:]))
                self.assertEqual((len(calls), client.index), (1, 0))

    def test_strict_offline_replay_reader(self):
        # Isolate the stream reader from the optional reference package. No invented judge scores.
        def consume(tdqs, plan, lock, stream):
            self.assertEqual(stream({"nonce": "input-only"}), "synthetic")
            stream(None, {"run_id": "synthetic"})
            return {"calibrated": False, "independent_review": False}

        request = {"request": {"nonce": "input-only"}, "exit": 0, "started": STAMP,
                   "ended": STAMP, "raw": "synthetic"}
        recorded = canonical(request) + b"\n"
        end = canonical({"run_id": "synthetic"}) + b"\n"
        file = self.directory / "records.jsonl"
        with (patch("scripts.quality.records.verify", return_value=(None, {})),
              patch("scripts.quality.records._score", side_effect=consume), patch("subprocess.run") as provider):
            file.write_bytes(recorded + end)
            result = replay(None, None, None, file, digest(recorded + end))
            self.assertEqual(result["local_prediction"], "inconclusive")
            with self.assertRaisesRegex(ValueError, "changed evidence"):
                replay(None, None, None, file, "f" * 64)
            for data in (recorded, recorded + end + end, end + recorded, recorded + recorded,
                         recorded.replace(b"input-only", b"different") + end):
                file.write_bytes(data)
                with self.subTest(data=data), self.assertRaises(ValueError):
                    replay(None, None, None, file, digest(data))
            provider.assert_not_called()
