"""Real discovery and diagnostic bundles with synthetic release IDs. No judge or provider."""

import asyncio
from pathlib import Path
import tempfile
import unittest

from scripts.audit_v050.capture import compact, exchange
from scripts.quality.plan import CANDIDATE, FACTORS, REDESIGN, REPAIR, TREATMENTS, _arm, catalogs
from scripts.quality.public import check_manifest, freeze
from scripts.quality.scores import PROTOCOL, canonical, digest, parse
from scripts.quality.treatments import experiment, write_arm
from scripts.redesign.contracts import build
from scripts.redesign.surface import Design
from tests.test_quality_records import treatments
from tests.test_result_contract import Draft202012Validator


@unittest.skipUnless(Draft202012Validator, "Independent Draft 2020-12 validator unavailable")
class QualityRedesignTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        frames = [raw.decode() for raw in asyncio.run(exchange("full", PROTOCOL))]
        base, original, cls.repair = experiment(REPAIR, *frames)
        cls.arms = {name: experiment(name, *frames)[2] for name in TREATMENTS[:2]}
        cls.arms[REPAIR] = freeze(*frames, "a" * 64, "b" * 40, "c" * 40)
        cls.inputs = {}
        for name in (CANDIDATE, *FACTORS):
            design = Design("candidate" if name == CANDIDATE else name)
            tools, text = build(design, "full", base, original)
            source = design.source("full", tools, text, digest(canonical(cls.repair)))
            folder = cls.root / (design.label + "-full")
            write_arm(folder, tools, text, source)
            cls.arms[name] = _arm(folder / "source.json")
            cls.inputs[name] = compact(tools)

    def test_registered_diagnostics_reproduce_prompt_inputs_after_plan_round_trip(self):
        data = catalogs(parse(canonical({"selected": REPAIR, "arms": self.arms})))
        self.assertEqual(set(data), {"v04-full", "v05-full", *TREATMENTS, *FACTORS})
        self.assertEqual(data[REPAIR][1], {"manifest_sha256": digest(canonical(self.arms[REPAIR]))})
        self.assertNotEqual(data[REPAIR][1]["manifest_sha256"], digest(canonical(self.repair)))
        for name, expected in self.inputs.items():
            tools, identity = data[name]
            # Preserve even nested insertion order, which TDQS includes in its prompts.
            self.assertEqual(compact(tools), expected, name)
            self.assertEqual(identity, {"kind": REDESIGN, "release_eligible": False,
                                        "manifest_sha256": digest(canonical(self.arms[name]))})
            with self.assertRaises((KeyError, ValueError)):
                check_manifest(self.arms[name])

    def test_only_a_frozen_release_can_be_selected(self):
        for selected, source in ((REPAIR, self.repair), (CANDIDATE, self.arms[CANDIDATE])):
            with self.assertRaisesRegex(ValueError, "unselected"):
                catalogs({"selected": selected, "arms": {**self.arms, selected: source}})
        # Exercise the E release path with an experimental D and its development factors.
        arms = {name: self.arms[name] for name in (*TREATMENTS[:2], "wait-split")}
        candidate = treatments()["arms"][CANDIDATE]
        arms.update({REPAIR: self.repair, CANDIDATE: candidate})
        data = catalogs({"selected": CANDIDATE, "arms": arms})
        self.assertEqual(data[CANDIDATE][1], {"manifest_sha256": digest(canonical(candidate))})
        self.assertFalse(data[REPAIR][1]["release_eligible"])
        self.assertFalse(data["wait-split"][1]["release_eligible"])

    def test_reject_wrong_parent_profile_factor_and_release_metadata(self):
        source = self.arms[CANDIDATE]
        for patch in ({"repair_manifest_sha256": digest(canonical(self.arms[REPAIR]))}, {"profile": "core"},
                      {"factors": ["vocabulary"]}, {"catalog_sha256": "0" * 64}, {"instructions_sha256": "0" * 64},
                      {"release_eligible": True}, {"revision": "a" * 40}, self.arms["vocabulary"]):
            with self.subTest(patch=patch), self.assertRaisesRegex(ValueError, "Changed redesign"):
                catalogs({"selected": REPAIR, "arms": {**self.arms, CANDIDATE: {**source, **patch}}})
        # A factor label cannot be used to register another variant.
        arms = {name: self.arms[name] for name in TREATMENTS[:3]}
        arms.update({CANDIDATE: treatments()["arms"][CANDIDATE], "wait-split": self.arms["settings-read"]})
        with self.assertRaisesRegex(ValueError, "Changed redesign"):
            catalogs({"selected": REPAIR, "arms": arms})

    def test_identical_descriptors_in_another_capture_do_not_rebind_old_sources(self):
        release = self.arms[REPAIR]
        frames = (release["hello"], " " + release["listing"])
        arms = {name: experiment(name, *frames)[2] for name in TREATMENTS[:2]}
        arms[REPAIR] = freeze(*frames, "a" * 64, "b" * 40, "c" * 40)
        self.assertEqual(arms[REPAIR]["catalog_sha256"], release["catalog_sha256"])
        arms[CANDIDATE] = self.arms[CANDIDATE]
        with self.assertRaisesRegex(ValueError, "Changed redesign"):
            catalogs({"selected": REPAIR, "arms": arms})

    def test_reject_changed_materialized_files_before_registration(self):
        folder = self.root / CANDIDATE
        for filename in ("tools-list.json", "instructions.txt"):
            path = folder / filename
            before = path.read_bytes()
            try:
                path.write_bytes(before + b" ")
                with self.assertRaisesRegex(ValueError, "Changed redesign"):
                    _arm(folder / "source.json")
            finally:
                path.write_bytes(before)
