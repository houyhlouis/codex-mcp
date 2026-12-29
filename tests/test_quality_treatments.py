"""Real adapter frames with no broker, provider, network service or TDQS dependency."""

import asyncio
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from scripts.audit_v050.capture import exchange
from scripts.quality.plan import TREATMENTS, catalogs
from scripts.quality.public import check_manifest
from scripts.quality.scores import ARCHIVE, PROTOCOL, canonical, parse
from scripts.quality.treatments import PROFILES, experiment, materialize
from scripts.routing.v4.catalog import bundle
from tests.test_quality_records import treatments
from tests.test_result_contract import Draft202012Validator


class QualityTreatmentsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        async def capture():
            return {p: [f.decode() for f in await exchange(p, PROTOCOL)] for p in PROFILES}

        cls.frames = asyncio.run(capture())

    def test_isolated_fields_and_selected_release_boundary(self):
        config = treatments()  # Existing synthetic plan fixture supplies only the fourth arm.
        arms = config["arms"]
        for arm in TREATMENTS[:3]:
            arms[arm] = experiment(arm, *self.frames["full"])[2]
        data = catalogs(config)
        for arm, field in zip(TREATMENTS[:2], ("annotations", "description"), strict=True):
            pairs = zip(data["v05-full"][0], data["repaired-full"][0], strict=True)
            expected = [{**a, field: d[field]} for a, d in pairs]
            self.assertEqual(canonical(data[arm][0]), canonical(expected))
            self.assertEqual(arms[arm]["instructions_sha256"], data["v05-full"][1]["instructions_sha256"])
        for arm in TREATMENTS[:3]:
            self.assertFalse(arms[arm]["release_eligible"])
            self.assertFalse(data[arm][1]["release_eligible"])
            self.assertNotIn("revision", arms[arm])
            with self.assertRaises((KeyError, ValueError)):
                check_manifest(arms[arm])
        with self.assertRaisesRegex(ValueError, "unselected"):
            catalogs({**config, "selected": "repaired-full"})
        for key, value in (("catalog_sha256", "0" * 64), ("release_eligible", True), ("field_only", "description")):
            changed = deepcopy(config)
            changed["arms"]["annotations-full"][key] = value
            with self.assertRaisesRegex(ValueError, "Changed experimental"):
                catalogs(changed)
        changed = deepcopy(config)
        changed["arms"]["descriptions-full"]["input"]["listing"] += "\n"
        with self.assertRaisesRegex(ValueError, "Changed experimental"):
            catalogs(changed)

    def test_reject_bad_frames_even_if_the_treatment_would_ignore_the_changed_field(self):
        hello, listing = self.frames["full"]
        altered = parse(listing)
        altered["result"]["tools"].reverse()
        for init, catalog in ((hello, self.frames["core"][1]), (hello, listing.rstrip()),
                              (hello.replace(PROTOCOL, "2025-06-18"), listing),
                              (hello, canonical(altered).decode() + "\n")):
            with self.assertRaises(ValueError):
                experiment("annotations-full", init, catalog)

    @unittest.skipUnless(Draft202012Validator, "Draft 2020-12 validator unavailable")
    def test_real_frames_produce_v4_bundles_and_reproduce_the_two_search_controls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            out = root / "treatments"
            for profile, frames in self.frames.items():
                for key, raw in zip(("hello", "wire"), frames, strict=True):
                    (root / f"{key}-{profile}-{PROTOCOL}.json").write_bytes(raw.encode())
            report = materialize(root, out)
            search = report["bm25_names_and_descriptions"]
            for arm, expected in (("v04-full", (31, 46, 52, .644)), ("v05-full", (28, 40, 46, .586))):
                row = search[arm]
                self.assertEqual((row["top1"], row["top3"], row["top5"], round(row["mrr"], 3)), expected)
            self.assertEqual(search["v05-full"], search["annotations-full"])
            self.assertEqual(search["repaired-full"], search["descriptions-full"])
            for profile, count in (("full", 71), ("core", 33)):
                self.assertEqual(report["repair"][profile]["prefill_dispatch_unchanged"], count)
                base = out / f"v05-{profile}"
                for key, suffix in (("tools-list", "json"), ("instructions", "txt")):
                    raw = (ARCHIVE / f"{key}-{profile}.{suffix}").read_bytes()
                    self.assertEqual((base / f"{key}.{suffix}").read_bytes(), raw)
            with bundle(tuple(report["arms"]), out) as (arms, _):
                for arm, metadata in arms.items():
                    for key in ("catalog_sha256", "instructions_sha256"):
                        self.assertEqual(metadata[key], report["arms"][arm][key])
