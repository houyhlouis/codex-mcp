"""Negative controls and wire parity for the offline delivery comparison."""

from copy import deepcopy
import json
import unittest

from scripts import benchmark_catalog as bench
from tests.test_catalog_delivery import listing
from tests.test_result_contract import Draft202012Validator


class CatalogBenchmarkTest(unittest.IsolatedAsyncioTestCase):
    async def test_trace_covers_every_complete_writer_frame(self):
        measured = await bench.traces(2)
        self.assertEqual(len(measured), 10)
        for profile in bench.PROFILES:
            for revision in bench.VERSIONS:
                with self.subTest(profile=profile, revision=revision):
                    _, raw = await listing(profile, revision, raw=True)
                    metric = bench.check_frame(raw, profile, revision, baseline=False)
                    row = measured[f"{profile}-{revision}"]
                    self.assertEqual(row["frame_sha256"], metric["frame_sha256"])
                    self.assertEqual(len(row["peaks"]), 2)
                    self.assertGreaterEqual(min(row["peaks"]), len(raw))

    def test_missing_tail_duplicate_pagination_wrong_projection_and_overflow_are_refused(self):
        for profile in bench.PROFILES:
            raw = (bench.ARCHIVE / f"wire-{profile}.json").read_bytes()
            bench.check_frame(raw, profile, bench.MODERN, baseline=True)
            frame = json.loads(raw)
            tools = frame["result"]["tools"]
            mutations = {
                "tail": lambda page: page["tools"].pop(),
                "duplicate": lambda page: page["tools"].__setitem__(-1, tools[0]),
                "order": lambda page: page["tools"].reverse(),
                "cursor": lambda page: page.update(nextCursor=None),
                "missing output": lambda page: page["tools"][-1].pop("outputSchema"),
                "reserve": lambda page: page.update(padding="x" * (61040 - len(bench.compact(page)))),
            }
            for name, mutate in mutations.items():
                with self.subTest(profile=profile, mutation=name):
                    changed = deepcopy(frame)
                    mutate(changed["result"])
                    data = bench.compact(changed) + b"\n"
                    with self.assertRaises(ValueError):
                        bench.check_frame(data, profile, bench.MODERN, baseline=False)
            # Guidance-only drift must invalidate the historical control.
            tools[-1]["description"] += "!"
            with self.assertRaisesRegex(ValueError, "Baseline"):
                bench.check_frame(bench.compact(frame) + b"\n", profile, bench.MODERN, baseline=True)

    @unittest.skipUnless(Draft202012Validator, "Optional development dependency: jsonschema")
    def test_projection_requires_all_public_descriptors_and_unchanged_field_guidance(self):
        from tests.catalog_client_probe import check_projection
        for profile in bench.PROFILES:
            with self.subTest(profile=profile):
                source = json.loads((bench.ARCHIVE / f"wire-{profile}.json").read_bytes())["result"]["tools"]
                projected = json.loads((bench.ARCHIVE / f"client-{profile}.json").read_bytes())
                check_projection(source, projected, profile)
                with self.assertRaisesRegex(AssertionError, "Incomplete"):
                    check_projection(source, projected[:-1], profile)
                start = next(t for t in projected if t["name"] == "codex_start")
                start["parameters"]["properties"]["operation_id"]["description"] = "Unsafe retry"
                with self.assertRaisesRegex(AssertionError, "operation_id"):
                    check_projection(source, projected, profile)
