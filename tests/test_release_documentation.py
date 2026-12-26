"""Cross-check dated evidence, tags, broker routes and client guidance offline."""

import ast
import json
import re
import tomllib
import unittest

from codex_local_mcp import __version__
from codex_local_mcp.contract import CODEX_TESTED_VERSIONS, MCP_MODERN_VERSION
from codex_local_mcp.profiles import ToolProfile
from scripts import upgrade_install
from scripts.release_metadata import BASE, EDITIONS, LATEST, PREVIOUS, RELEASE, REPOSITORY, changelog
from tests.test_documentation_contract import CODE_SPAN, ROOT, markdown


def page(name, suffix):
    return (ROOT / (name + suffix)).read_text(encoding="utf-8")


def terms(line):
    return [match[2] for match in CODE_SPAN.finditer(line)]


def section(path, heading):
    text = (ROOT / path).read_text(encoding="utf-8").lower()
    for part in re.split(r"(?m)^##[ \t]+", text)[1:]:
        title, _, body = part.partition("\n")
        if re.search(heading, title):
            return body.replace("*", "").replace("`", "")
    raise AssertionError(f"Missing section in {path}: {heading}")


class ReleaseDocumentationTest(unittest.TestCase):
    def record(self, text, *items):
        rows = [row for row in text.splitlines() if all(item in row for item in items)]
        self.assertTrue(rows, f"Missing related fields {items!r}")
        return rows[0]

    def test_project_links_publication_records_and_tag_instructions(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(project["urls"]["Repository"], REPOSITORY)
        self.assertEqual(project["urls"]["Changelog"], REPOSITORY + "/blob/main/CHANGELOG.md")
        self.assertEqual(project["urls"]["Documentation"], REPOSITORY + "/tree/main/docs")
        self.assertEqual((upgrade_install.BASE, upgrade_install.RELEASE), (BASE.commit, RELEASE.commit))
        ci = json.loads((ROOT / f"tests/fixtures/audit-{RELEASE.tag}/ci.json").read_bytes())
        self.assertEqual((ci["revision"], ci["tag"]["ref"]), (RELEASE.commit, "refs/tags/" + RELEASE.tag))
        for suffix in EDITIONS:
            with self.subTest(edition=suffix):
                notes = changelog(ROOT / ("CHANGELOG" + suffix))
                # The earlier changelog date preceded the actual publication by a day.
                self.assertEqual(str(notes[BASE.version][0]), "2026-11-28")
                dev = page("docs/development", suffix)
                for release in (LATEST, PREVIOUS):
                    self.record(dev, "scripts/release_metadata.py", release.tag, release.commit, release.published)
                for release in (BASE, RELEASE):
                    self.record(notes[release.version][1], release.tag, release.commit, release.published)
                    self.record(dev, "| " + release.published, release.tag, release.commit, "GitHub Actions")
                self.record(dev, "| " + RELEASE.published, RELEASE.tag, ci["tag"]["url"], ci["main"]["job"]["url"])
                self.record(dev, "--check-release refs/tags/vX.Y.Z", "--sha", "--reviewed-canary")
                self.record(dev, "--check-tag refs/tags/vX.Y.Z")
                self.assertEqual(set(re.findall(r"--from-version (\d+\.\d+\.\d+)", dev)), {RELEASE.version})
                self.record(page("docs/tools", suffix), RELEASE.version, RELEASE.commit,
                            *(f"--tool-profile {profile}" for profile in ToolProfile))

    def test_dated_live_and_inspection_results_stay_bound_to_the_right_catalog(self):
        panels = json.loads((ROOT / f"tests/fixtures/audit-{RELEASE.tag}/panels.json").read_bytes())
        grade, score = panels["overall_grade"], str(panels["overall_score"])
        count = str(len(panels["tools"]))
        dimensions = str(sum(len(tool["dimensions"]) for tool in panels["tools"].values()))
        self.assertIsNone(panels["scored_commit"])
        self.assertEqual(panels["schema_version_observed"], RELEASE.tag)
        for suffix in EDITIONS:
            with self.subTest(edition=suffix):
                dev = page("docs/development", suffix)
                pre = self.record(dev, "| 2026-12-19", RELEASE.version, "Glama")
                self.assertRegex(pre, r"unreleased|未发布")
                self.assertRegex(pre, r"unverified|未核实")
                inspection = self.record(dev, "| " + panels["scored_at_as_displayed"][:10], RELEASE.version,
                                         panels["source_url"], f"`{grade}`", f"`{score}`", f"`{count}`", f"`{dimensions}`")
                self.assertRegex(inspection, r"No scored Git SHA|Git SHA 未经")
                self.assertNotIn(__version__, inspection)
                for name in ("README", "docs/installation"):
                    report = self.record(page(name, suffix), panels["source_url"], RELEASE.published, RELEASE.tag,
                                         f"`{grade} {score}`", f"`{count}`", __version__)
                    self.assertRegex(report, r"without independently|未独立")
                    self.assertRegex(report, r"no verified TDQS|没有经过验证的 TDQS")
                pending = self.record(page("docs/tools", suffix), "Glama", "TDQS", __version__, RELEASE.tag)
                self.assertRegex(pending, r"unverified|未验证")
                self.assertNotIn(score, pending)
                old, current = CODEX_TESTED_VERSIONS
                installation = page("docs/installation", suffix)
                self.assertRegex(self.record(installation, "| Codex CLI " + old).split("|")[2], r"Live|真实运行")
                newer = self.record(installation, "| Codex CLI " + current)
                self.assertNotRegex(newer.split("|")[2], r"Live|真实运行")
                self.assertRegex(newer, r"No live provider|尚未针对")
                self.assertRegex(self.record(dev, __version__, current, "PyPI", "404"), r"no live account|尚未针对")

    def test_security_guide_routes_match_the_private_broker_dispatch(self):
        tree = ast.parse((ROOT / "codex_local_mcp/broker.py").read_bytes())
        handler, = (node for node in ast.walk(tree)
                    if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_payload")
        routes = {node.comparators[0].value for node in ast.walk(handler) if isinstance(node, ast.Compare)
                  and isinstance(node.left, ast.Name) and node.left.id == "method"
                  and isinstance(node.ops[0], ast.Eq) and isinstance(node.comparators[0], ast.Constant)}
        self.assertIn("mcp_tasks", routes)
        for suffix in EDITIONS:
            with self.subTest(edition=suffix):
                security = page("docs/security", suffix)
                self.assertCountEqual(terms(self.record(security, "`ping`", "`tool`")), routes)
                self.record(security, "`mcp_tasks`", MCP_MODERN_VERSION, "Tasks")

    def check_id_guidance(self, text):
        visible, _, _ = markdown(text)
        records = [line for line in visible.splitlines() if "`codex_start`" in line and "`server.py call`" in line]
        self.assertTrue(records)
        for line in records:
            spans = terms(line)
            after_start = spans[spans.index("codex_start") + 1:]
            fields = [token for token in after_start if token in ("id", "task_id", "taskId", "result.id")]
            self.assertEqual(fields[:1], ["id"])
            self.assertIn("task_id", after_start)
            pairs = list(zip(spans, spans[1:]))
            self.assertIn(("server.py call", "id"), pairs)
            self.assertIn(("2025-06-18", "result.structuredContent.id"), pairs)
            self.assertIn(("result.content[0].text", "id"), pairs)
            self.assertRegex(line, r"`result\.content\[0\]\.text`[^`]*JSON[^`]*`id`")
            self.assertRegex(line.lower(), r"(?:never|do not|切勿|不要)[^`]*`result\.id`")
        tasks = self.record(visible, "`taskId`", "`task_id`", "`tasks/get`")
        self.assertRegex(tasks, r"(?i)distinct|\bnot\b|不同|不是|区分")
        self.record(visible, "`taskId`", MCP_MODERN_VERSION)

    def check_agent_example(self, text, *, readme=False):
        self.check_id_guidance(text)
        self.record(text, "`codex_projects`", "`projects[].id`", "`project_id`")
        self.record(text, "`codex_list`", "`tasks[].id`", "`sessions[].thread_id`")
        if readme:
            self.record(text, "`operation_id`", "`codex_start`")
            project = self.record(text, "`codex_projects`", "`projects[].id`")
        else:
            project = self.record(text, "`operation_id`", "`codex_projects`")
        self.assertRegex(project, r"keyless|no key|无需")
        pending = self.record(text, "`pending_request_id`", "`codex_requests`", "`codex_prompt_human`",
                              "`codex_respond`", "`full`", "`core`", "`request_id`")
        self.assertRegex(pending, r"reject|拒绝")
        window = __version__.rsplit(".", 1)[0] + ".x"
        self.record(text, "`request_id`", RELEASE.tag, window, *(profile for profile in ToolProfile if profile.legacy))

    def test_agent_typed_answers_and_uncertain_recovery_require_the_right_evidence(self):
        for suffix in EDITIONS:
            with self.subTest(edition=suffix):
                example = page("examples/CLAUDE", suffix)
                choice = self.record(example, "`codex_respond`", "`pending_request_id`", "`response.text`",
                                     "`response.decision`", "`version: 1`", "`id`", "`context_hash`",
                                     "`option_id`", "`decision_envelope.options`")
                self.assertRegex(choice, r"`decision_summary\.typed_response_allowed`[^`]*true")
                self.assertRegex(choice, r"`decision_summary\.expired`[^`]*false")
                for scope in ("`needs_resume`", "`codex_delete`"):
                    recovery = self.record(example, "`uncertain`", scope, "`codex_get`", "`codex_history`", "`codex_resume`")
                    self.assertLess(recovery.index("`codex_history`"), recovery.index("`codex_resume`"))
                    self.assertRegex(recovery, r"(?i)explicit user|用户的?明确")
                    if scope == "`codex_delete`":
                        self.assertRegex(recovery, r"(?i)(?:never|do not) automatically|(?:绝不能|切勿)自动")
                self.record(example, "`codex_delete`", "`confirm_thread_id`", "`thread_id`")

    def test_id_extraction_and_compatibility_guidance_in_both_languages(self):
        for suffix in EDITIONS:
            for name in ("docs/installation", "docs/usage", "docs/tools", "docs/architecture"):
                with self.subTest(path=name + suffix):
                    self.check_id_guidance(page(name, suffix))
            self.check_agent_example(page("README", suffix), readme=True)
            self.check_agent_example(page("examples/CLAUDE", suffix))

    def test_detect_incorrect_task_and_request_id_advice_even_with_other_correct_mentions(self):
        for suffix in EDITIONS:
            example = page("examples/CLAUDE", suffix)
            for old, new in (("result.structuredContent.id", "result.id"), ("result.content[0].text", "result.text"),
                             ("2025-06-18", "2025-11-25"), ("taskId", "task_id"), ("tasks[].id", "tasks[].task_id"),
                             ("operation_id", "request_id"), ("pending_request_id", "operation_id")):
                with self.subTest(edition=suffix, field=old), self.assertRaises(AssertionError):
                    self.check_agent_example(example.replace(f"`{old}`", f"`{new}`", 1))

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
