"""Offline publication transitions and drift checks in disposable guide trees."""

import hashlib
import io
import json
import re
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp import __version__
from scripts import release_metadata as metadata, release_status as status
from scripts.release_status import BRIDGE, EDITIONS, END, PAGES, START, STATUS, Release
from tests.test_release_check import write_release_fixture


def block(path):
    return path.read_text(encoding="utf-8").split(START + "\n")[1].split("\n" + END)[0]


def put(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class ReleaseStatusTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.publication = Release(__version__, "2026-12-30", "a" * 40)
        write_release_fixture(self.root, __version__)
        self.source = self.root / STATUS
        self.source_date = status.read_object(self.source)["change_date"]
        self.assertLess(self.source_date, self.publication.published)
        self.pages = [self.root / (page + suffix) for page in PAGES for suffix in EDITIONS]
        self.frozen = {page: block(page).splitlines()[4:] for page in self.pages}

    def check(self):
        metadata.require_finalized(self.root, __version__)
        # Synthetic publication is the next day. Neither the GitHub nor PyPI
        # observation should move the source date or reword earlier evidence.
        for page, observations in self.frozen.items():
            lines = block(page).splitlines()
            self.assertIn(self.source_date, lines[0])
            self.assertEqual(lines[4:], observations)

    def changes_rejected(self, path, changes):
        original = path.read_bytes()
        for keys, value in changes:
            with self.subTest(path=path.name, keys=keys, value=value):
                item = data = json.loads(original)
                *steps, key = keys.split(".")
                for step in steps:
                    item = item[int(step)] if isinstance(item, list) else item[step]
                item[key] = value
                put(path, data)
                with self.assertRaises(ValueError):
                    day = metadata.check_changelogs(self.root, __version__)
                    metadata.check_guides(self.root, __version__, day, write=True)
                path.write_bytes(original)

    def test_real_guides_export_identical_current_facts_with_independent_claims(self):
        root = metadata.ROOT
        current = metadata.changelog(root / "CHANGELOG.md")[__version__][0]
        releases, record = status.load_status(root, __version__, current)
        latest = releases[0]
        words = []
        for suffix in EDITIONS:
            rendered, = {block(root / (name + suffix)) for name in PAGES}
            words.append(Counter(re.findall(r"`([^`]+)`", rendered)))
            checkout, github, pypi, ci, routing, local, glama = rendered.splitlines()
            self.assertIn(__version__, checkout)
            self.assertIn(str(current), checkout)
            if latest.version != __version__:
                self.assertRegex(checkout, r"pending|待")
            for field in (latest.tag, latest.published, latest.commit, f"{status.REPOSITORY}/releases/tag/{latest.tag}"):
                self.assertIn(field, github)
            self.assertIn("PyPI", pypi)
            self.assertIn("codex-local-mcp", pypi)
            if record["pypi"]["published"] is None:
                for field in (BRIDGE.version, __version__, record["pypi"]["checked"], "404"):
                    self.assertIn(field, pypi)
            else:
                self.assertIn("SHA-256", pypi)
            self.assertRegex(ci, r"exact commit|精确提交")
            self.assertRegex(ci, r"manual|人工")
            for observation in (routing, local, glama):
                self.assertRegex(observation, r"^- At source freeze\b" if suffix == ".md" else r"^- 源码定稿时")
            self.assertRegex(routing, r"inconclusive|无定论")
            self.assertRegex(local, r"not (?:yet )?certified|未认证")
            self.assertRegex(glama, r"unverified|未验证")
            for field in ("Glama", "TDQS", "@houyhlouis", "24/48/72", "≥3.8", "`2`"):
                self.assertIn(field, glama)
        self.assertEqual(*words)

    def test_source_date_and_each_as_of_claim_are_required_in_both_editions(self):
        for language, scope, date_label in (("en", "At source freeze", "finalized on"),
                                            ("zh-CN", "源码定稿时", "定稿于")):
            source = self.root / f"scripts/release_status.{language}.json"
            lines = status.read_object(source)
            self.changes_rejected(source, [
                *((key, lines[key].replace(scope, "")) for key in ("routing", "local", "glama")),
                *((key, lines[key].replace(date_label, "")) for key in ("checkout", "published")),
            ])

    def test_write_is_repeatable_and_confined_to_markers_and_check_is_read_only(self):
        sources = {path: path.read_bytes().replace(b"\r\n", b"\n") for path in self.pages}
        notes = {self.root / ("CHANGELOG" + suffix) for suffix in EDITIONS}
        history = {path: path.read_bytes() for path in notes | {self.source}}
        for newline in (b"\n", b"\r\n"):
            with (self.subTest(newline=newline), patch.object(metadata, "ROOT", self.root),
                  redirect_stderr(io.StringIO())):
                guides = {path: source.replace(b"\n", newline) for path, source in sources.items()}
                empty = {}
                for path, guide in guides.items():
                    start = guide.index(START.encode()) + len(START.encode())
                    end = guide.index(END.encode())
                    empty[path] = guide[:start] + newline + guide[end:]
                    self.assertNotEqual(empty[path], guide)
                    path.write_bytes(empty[path])
                self.assertEqual(metadata.main(["--check"]), 1)
                self.assertEqual({path: path.read_bytes() for path in empty}, empty)
                for _ in range(2):
                    self.assertEqual(metadata.main(["--write"]), 0)
                    self.assertEqual({path: path.read_bytes() for path in guides}, guides)
                self.assertEqual(metadata.main(["--check"]), 0)
                self.assertEqual({path: path.read_bytes() for path in history}, history)

    def test_missing_hidden_duplicated_and_mismatched_blocks_fail(self):
        for path in self.pages:
            source = path.read_text(encoding="utf-8")
            for bad in (source.replace(START, ""), source + START + "\n" + END + "\n",
                        source.replace(START, "```\n" + START).replace(END, END + "\n```"),
                        source.replace("@houyhlouis", "@unknown"), source.replace("≥3.8", "≥2.0")):
                with self.subTest(page=path.name), self.assertRaises(ValueError):
                    path.write_text(bad, encoding="utf-8")
                    self.check()
            path.write_text(source, encoding="utf-8")

    def test_generated_match_cannot_hide_an_invalid_template_or_competing_label(self):
        source = self.root / "scripts/release_status.en.json"
        lines = status.read_object(source)
        self.changes_rejected(source, [
            ("glama", lines["glama"].replace("unverified", "achieved")),
            ("glama", lines["glama"] + " Objective achieved."),
            ("glama", lines["glama"].replace("at publication", "later")),
            ("ci", lines["ci"].replace("{version}", "{commit}")),
            ("routing", lines["routing"].replace("inconclusive", "passed")),
            ("checkout", lines["checkout"].replace("pending", "confirmed")),
            ("local", lines["local"].replace("{version}", "{version!r}")),
        ])
        for page in ("README.md", "docs/development.zh-CN.md", "docs/tools.md", "CHANGELOG.md"):
            path = self.root / page
            source = path.read_text(encoding="utf-8")
            for claim in (f"Published v{__version__}", f"{__version__} 已发布", f"Latest GitHub release {BRIDGE.tag}",
                          f"Glama TDQS for {__version__} achieved", f"{__version__} Glama 已达标"):
                with self.subTest(page=page, claim=claim), self.assertRaises(ValueError):
                    path.write_text(source.replace("\n\n", f"\n\n{claim}\n\n", 1), encoding="utf-8")
                    self.check()
            path.write_text(source, encoding="utf-8")

    def test_invalid_or_crossed_status_fields_fail_even_if_regenerated(self):
        self.changes_rejected(self.source, [
            ("version", BRIDGE.version), ("change_date", "2026-12-28"), ("github.latest", "v" + __version__),
            ("ci.required_jobs", "passed"), ("ci.reviewed_manual_canary", "passed"), ("ci.scope", "branch"),
            ("routing.controlled", "scripted"), ("routing.paid_runs", False), ("local_tdqs.status", "verified"),
            ("pypi.project_http", 200), ("pypi.version_http", {__version__: 404}), ("pypi.published", __version__),
            ("pypi.package", "other"), ("pypi.checked", "2026-11-29"), ("pypi.checked", "9999-01-01"),
            ("glama.owner", ""), ("glama.owner", "@somebody"), ("glama.status", "achieved"),
            ("glama.score", 3.9), ("glama.release", BRIDGE.tag), ("glama.target", 3.0),
            ("glama.check_hours_after_publication", [0, 24, 72]), ("glama.then", "monthly"),
            ("glama.check_hours_after_publication", [False, 24, 48, 72]), ("glama.review_within_business_days", 3),
        ])
        self.source.write_text('{"version": "stale",' + self.source.read_text(encoding="utf-8")[1:], encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.check()

    def test_wrong_named_commands_or_version_examples_fail(self):
        for suffix in EDITIONS:
            path = self.root / ("docs/installation" + suffix)
            source = path.read_text(encoding="utf-8")
            for old, new in (("Released" if suffix == ".md" else "已发布的", ""),
                             (f"`{BRIDGE.tag}` macOS", f"`v{__version__}` macOS"),
                             ("Windows PowerShell", "macOS / Linux"), ("codex_options", "codex_models"),
                             ('"models"', '"skills"'), ("--args -", "--args ''"),
                             (f"`v{__version__}` `codex-local-mcp", f"`{BRIDGE.tag}` `codex-local-mcp")):
                with self.subTest(suffix=suffix, field=old):
                    self.assertIn(old, source)
                    path.write_text(source.replace(old, new, 1), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        self.check()
            path.write_text(source, encoding="utf-8")

    def test_github_rollover_requires_a_matching_publication_and_tag_commit(self):
        write_release_fixture(self.root, __version__, publication=self.publication)
        self.check()
        self.assertIn(self.publication.commit, block(self.pages[0]))
        self.assertIn("404", block(self.pages[0]))
        proof = self.root / "scripts/publications" / (self.publication.tag + ".json")
        self.changes_rejected(proof, [
            ("release.draft", True), ("release.prerelease", True), ("release.id", False),
            ("release.url", "https://example.invalid"), ("release.html_url", status.REPOSITORY),
            ("release.tag_name", BRIDGE.tag), ("release.published_at", "2026-12-28T00:00:00Z"),
            ("tested_sha", "b" * 40), ("tag_commit.sha", "main"), ("tag_commit.url", status.API),
        ])

    def test_pypi_verification_is_independent_and_compares_both_build_digests(self):
        record = status.read_object(self.source)
        record["pypi"]["published"] = __version__
        put(self.source, record)
        path = self.root / "scripts/publications/pypi" / (self.publication.tag + ".json")
        path.parent.mkdir(parents=True)
        review = {"revision": self.publication.commit, "version": __version__}
        observations = []
        for kind, suffix in (("sdist", ".tar.gz"), ("wheel", "-py3-none-any.whl")):
            name = f"codex_local_mcp-{__version__}{suffix}"
            digest = hashlib.sha256(name.encode()).hexdigest()
            review[kind + "_sha256"] = digest
            observations.append({"filename": name, "digests": {"sha256": digest}, "yanked": False})
        put(path, {"checked": record["pypi"]["checked"], "info": {"name": "codex-local-mcp", "version": __version__},
                   "urls": observations, "build": review})
        metadata.check_guides(self.root, __version__, metadata.check_changelogs(self.root, __version__), write=True)
        self.check()
        for page in self.pages:
            current = block(page)
            self.assertIn("SHA-256", current)
            self.assertNotIn("404", current)
            self.assertIn(BRIDGE.commit, current)
            self.assertIn("@houyhlouis", current)
        self.assertEqual(status.read_object(self.source)["pypi"]["project_http"], 404)
        self.changes_rejected(path, [
            ("info.name", "other"), ("info.version", BRIDGE.version), ("urls.0.yanked", True),
            ("urls.1.filename", "wrong.whl"), ("urls.1.digests.sha256", "f" * 64), ("urls", observations[:1]),
            ("build.version", BRIDGE.version), ("build.sdist_sha256", "1" * 64), ("build.revision", "main"),
            ("checked", "2026-12-28"),
        ])
        write_release_fixture(self.root, __version__, publication=self.publication)
        record["github"]["latest"] = self.publication.tag
        put(self.source, record)
        metadata.check_guides(self.root, __version__, metadata.check_changelogs(self.root, __version__), write=True)
        self.check()
        self.assertIn(self.publication.commit, block(self.pages[0]))
        self.assertIn("SHA-256", block(self.pages[0]))
        self.changes_rejected(path, [("build.revision", "b" * 40)])
