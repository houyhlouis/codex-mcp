"""Keep release guidance and the historical v0.3.0 record consistent."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def section(path, heading):
    text = (ROOT / path).read_text(encoding="utf-8").lower()
    for part in re.split(r"(?m)^##[ \t]+", text)[1:]:
        title, _, body = part.partition("\n")
        if re.search(heading, title):
            return body.replace("*", "").replace("`", "")
    raise AssertionError(f"Missing section in {path}: {heading}")


class ReleaseDocumentationTest(unittest.TestCase):
    def test_update_guides_stop_old_broker_before_replacing_files_then_restart_client(self):
        steps = {
            "stop broker": (r"\bserver\.py(?: --config \S+)? stop\b"
                            r"|\bstop (?:(?:the|your|old|running|existing) )*broker\b"),
            "replace files": (r"\bgit pull\b|\b(?:replac|updat)(?:e|ing)\b.{0,40}?"
                              r"\b(?:code|files|folder|checkout|installation)\b"),
            "restart client": r"\b(?:restart|reopen)\b.{0,40}?\bclient\b",
        }
        for path, heading in (("README.md", r"updat|upgrad"), ("docs/installation.md", r"updat|upgrad"),
                              ("docs/development.md", r"release checklist")):
            with self.subTest(path=path):
                guide = " ".join(section(path, heading).split())
                self.assertIsNone(re.search(r"\bstop(?: the (?:old )?broker)? after (?:updat|replac)", guide))
                previous = -1
                for step, pattern in steps.items():
                    match = re.search(pattern, guide)
                    self.assertIsNotNone(match, f"Missing step in {path}: {step}")
                    self.assertGreater(match.start(), previous, f"Out of order in {path}: {step}")
                    previous = match.start()

    def test_published_030_notes_preserve_unrun_live_checks_without_draft_blockers(self):
        notes = section("CHANGELOG.md", r"^\[?v?0\.3\.0\b")
        history = section("docs/development.md", r"validation status")
        rows = "\n".join(line for line in history.splitlines() if "0.3.0" in line)
        stale = (r"\b(?:must|should) not be (?:tagged|published)|\bawaiting (?:the )?live\b"
                 r"|\btagged\b.{0,40}\bstill needs\b|\bcanary\b.{0,80}\bhas (?:still )?not (?:yet )?run\b"
                 r"|\blive (?:tests|checks|scripts) (?:all |have |were )?(?:passed|run successfully)\b")
        skipped = (r"\blive\b.{0,180}?\b(?:skipped|not (?:run|executed|performed)|unrun)\b"
                   r"|\b(?:skipped|did not run|no)\b.{0,25}?\blive (?:tests|checks|scripts)\b")
        for path, record in (("CHANGELOG.md", notes), ("docs/development.md", rows)):
            with self.subTest(path=path):
                self.assertIsNotNone(re.search(skipped, record), f"Missing v0.3.0 live test status in {path}")
                self.assertIsNone(re.search(stale, record), f"Stale v0.3.0 release claim in {path}")
