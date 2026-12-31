"""Cross-check dated evidence, tags, broker routes and client guidance offline."""

import ast
import json
import re
import tomllib
import unittest

from codex_local_mcp import __version__
from codex_local_mcp.contract import CODEX_TESTED_VERSIONS, MCP_MODERN_VERSION
from codex_local_mcp.profiles import ToolProfile
from scripts import migration_preview, upgrade_install
from scripts.release_metadata import BASE, BRIDGE, EDITIONS, RELEASE, REPOSITORY, changelog, load_status
from tests.history import ToolProfile as HistoricalProfile
from tests.test_documentation_contract import CODE_SPAN, ROOT, crosswalk_rows, descriptors, markdown


RETIRED = tuple(profile for profile in HistoricalProfile if profile.legacy)
PAGING = {
    "codex_list": ({"offset", "next_offset"}, {"cursor", "next_cursor"}),
    "codex_subagents": ({"cursor", "offset"}, {"cursor", "nextCursor"}),
    "codex_events": ({"tasks_offset", "tasks_next_offset"}, {"tasks_cursor", "tasks_next_cursor"}),
}


def page(name, suffix):
    return (ROOT / (name + suffix)).read_text(encoding="utf-8")


def audit(release, filename):
    return json.loads((ROOT / f"tests/fixtures/audit-{release.tag}" / filename).read_bytes())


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
        self.assertEqual((upgrade_install.BASE, upgrade_install.RELEASE, upgrade_install.BRIDGE),
                         (BASE.commit, RELEASE.commit, BRIDGE.commit))
        self.assertEqual(upgrade_install.REVISIONS, {r.version: r.commit for r in (BASE, RELEASE, BRIDGE)})
        ci = audit(RELEASE, "ci.json")
        self.assertEqual((ci["revision"], ci["tag"]["ref"]), (RELEASE.commit, "refs/tags/" + RELEASE.tag))
        publication = audit(BRIDGE, "release.json")
        self.assertEqual((publication["repository"], publication["tag"], publication["revision"],
                          publication["release_published_at"][:10]),
                         (REPOSITORY, BRIDGE.tag, BRIDGE.commit, BRIDGE.published))
        for suffix in EDITIONS:
            with self.subTest(edition=suffix):
                notes = changelog(ROOT / ("CHANGELOG" + suffix))
                # The earlier changelog date preceded the actual publication by a day.
                self.assertEqual(str(notes[BASE.version][0]), "2026-11-28")
                dev = page("docs/development", suffix)
                releases, _ = load_status(ROOT, __version__, notes[__version__][0])
                latest = releases[0]
                for flag in ("--write", "--check"):
                    self.record(dev, "python3 scripts/release_metadata.py " + flag)
                self.record(dev, "scripts/publications/vX.Y.Z.json", "tag_commit", "tested_sha", "github.latest")
                self.record(dev, "scripts/publications/pypi/vX.Y.Z.json", "wheel_sha256", "sdist_sha256", "pypi.published")
                self.record(dev, "| " + BRIDGE.published, f"{REPOSITORY}/releases/tag/{BRIDGE.tag}",
                            publication["release_published_at"], BRIDGE.commit, publication["tree"])
                self.record(notes[BRIDGE.version][1], BRIDGE.tag, BRIDGE.commit, BRIDGE.published)
                for name in ("README", "docs/installation"):
                    self.record(page(name, suffix), latest.tag, "`codex_options`", '`kind: "models"`')
                for release in (BASE, RELEASE):
                    self.record(notes[release.version][1], release.tag, release.commit, release.published)
                    self.record(dev, "| " + release.published, release.tag, release.commit, "GitHub Actions")
                self.record(dev, "| " + RELEASE.published, RELEASE.tag, ci["tag"]["url"], ci["main"]["job"]["url"])
                self.record(dev, "--check-release refs/tags/vX.Y.Z", "--sha", "--reviewed-canary")
                self.record(dev, "--check-tag refs/tags/vX.Y.Z")
                tools = page("docs/tools", suffix)
                self.record(tools, "`serve`", "`call`", "--tool-profile {" + ",".join(ToolProfile) + "}")
                history = self.record(tools, RELEASE.tag, RELEASE.commit, BRIDGE.tag, BRIDGE.commit, __version__,
                                      *(f"--tool-profile {profile}" for profile in RETIRED))
                self.assertRegex(history, r"retired|退役")

    def test_upgrade_guide_covers_source_and_both_installed_paths(self):
        command = "python3 scripts/check_upgrade.py"
        installed = (RELEASE.version, BRIDGE.version)
        expected = [command] + [f"{command} --from-version {version}{wheel}"
                                for version in installed for wheel in ("", " --candidate-wheel PATH")]
        for suffix in EDITIONS:
            with self.subTest(edition=suffix):
                dev = page("docs/development", suffix)
                self.assertEqual(set(re.findall(r"--from-version (\d+\.\d+\.\d+)", dev)), set(installed))
                commands = [line.strip() for line in dev.splitlines() if line.strip().startswith(command)]
                self.assertCountEqual(commands, expected)
                source = self.record(dev, BASE.tag, BASE.commit, BRIDGE.tag, BRIDGE.commit,
                                     "`profiles`", "`candidate_profiles`", *RETIRED)
                self.assertRegex(source, r"(?i)rollback|回滚")
                wheels = self.record(dev, RELEASE.tag, RELEASE.commit, BRIDGE.tag, BRIDGE.commit,
                                     *(f"--from-version {v}" for v in installed), "--candidate-wheel PATH")
                self.assertRegex(wheels, r"rollback.*verified backup|已核验备份.*回滚")
                self.assertRegex(wheels, r"zero replayed|零重放")

    def test_preview_and_backup_use_the_right_installation(self):
        command = "python scripts/migration_preview.py --config PATH"
        for suffix in EDITIONS:
            for name in ("README", "docs/installation", "docs/tools"):
                with self.subTest(page=name + suffix):
                    visible, _, _ = markdown(page(name, suffix))
                    first, = (line for line in visible.splitlines() if line.startswith("1. ") and command in line)
                    self.assertRegex(first.partition(command)[0],
                                     r"(?:separate|独立).{0,30}`0\.6\.0`.{0,20}(?:checkout|检出|副本)")
                    self.assertRegex(first, r"separate JSON inventory|独立的 JSON 允许列表")
                    self.assertRegex(first, r"did not exist in `0\.5\.0` or `0\.4\.0`|`0\.5\.0` 和 `0\.4\.0` 不包含")
                    # Restrict the check to the same numbered instructions.
                    steps = visible.split(first, 1)[1].partition("\n\n")[0]
                    after = first.partition(command)[2] + steps
                    self.assertIn("--config FILE", after)
                    for pattern in (r"original installation|原始安装", r"original configuration|原有配置",
                                    r"backup|备份", r"stop the (?:old|original) broker|停止(?:旧版|原) broker"):
                        match = re.search(pattern, after, re.I)
                        self.assertIsNotNone(match, pattern)
                        after = after[match.end():]

    def test_restore_drill_does_not_require_new_diagnostics_from_an_older_binary(self):
        for suffix in EDITIONS:
            with self.subTest(edition=suffix):
                drill = self.record(page("docs/installation", suffix), "--config COPY_CONFIG doctor --json",
                                    "facts.database.retention_blockers", BRIDGE.version)
                self.assertRegex(drill, r"original matching binary|匹配的原有二进制")
                self.assertRegex(drill, r"(?:Only|仅) `0\.6\.0` (?:and later|及更新版本).*retention_blockers")
                self.assertRegex(drill, r"do not require|请勿要求")

    def test_live_tool_inventories_and_retired_input_aliases(self):
        self.assertEqual(tuple(ToolProfile), ("full", "core"))
        self.assertEqual(RETIRED, ("v0.4-full", "v0.4-core"))
        core, full = descriptors("core"), descriptors("full")
        for suffix in EDITIONS:
            with self.subTest(edition=suffix):
                tools = page("docs/tools", suffix)
                inventories = [terms(line) for line in tools.splitlines()
                               if re.match(r"^\s+`codex_\w+`[,、]", line)]
                self.assertEqual(inventories, [list(core), [name for name in full if name not in core]])
                self.record(tools, "`request_id`", "`invalid_arguments`", "Use operation_id instead of request_id",
                            "Use pending_request_id instead of request_id", "arguments: unknown field")
                self.record(tools, "`codex_options`", '`kind: "models"`', "`task_id`", "`model_provider`",
                            "`config/read`", "`configRequirements/read`", "`model/list`", *CODEX_TESTED_VERSIONS)

    def check_transition(self, rows, old, target):
        name = old["name"]

        def selectors(route):
            # The guide groups both evidence views as view: "result" or "artifact".
            return {'"artifact"' if name == "codex_get" and value == "artifact" else f"{field}: {json.dumps(value)}"
                    for field, value in route["selector"].items()}

        # The old numeric scan covered both bridge views. Both subagent
        # refresh values now use the same continuation.
        original = set() if name == "codex_list" else selectors(old)
        current = set() if name == "codex_subagents" else selectors(target)
        matches = [line for line, (src, _, _) in rows.items() if src and src[0] == name and original <= set(src)]
        self.assertEqual(len(matches), 1, old)
        line, = matches
        src, bridge, dst = rows[line]
        self.assertEqual([p for p in src if p in tuple(ToolProfile)], old["profiles"])
        self.assertEqual([p for p in bridge if p in RETIRED], ["v0.4-" + p for p in old["profiles"]])
        self.assertEqual([p for p in dst if p in tuple(ToolProfile)], target["profiles"])
        self.assertEqual(dst[0], target["name"])
        self.assertTrue(current <= set(dst), (line, dst))
        if name != target["name"]:
            self.assertIn(target["name"], bridge)
        if name not in ("codex_events", "codex_get"):
            self.assertTrue(current <= set(bridge), (line, bridge))
        if name in PAGING:
            before, after = PAGING[name]
            self.assertTrue(before <= set(src), (line, src))
            self.assertTrue(after <= set(dst), (line, dst))
        return line

    def test_migration_table_covers_changed_routes_with_correct_selectors_and_profiles(self):
        manifest = json.loads(migration_preview.MANIFEST.read_bytes())
        for suffix in EDITIONS:
            with self.subTest(edition=suffix):
                visible, _, _ = markdown(page("docs/tools", suffix))
                rows = {line: tuple(terms(cell) for cell in cells) for line, cells in crosswalk_rows(visible)}
                seen = set()
                for route in manifest["routes"]:
                    target = route["to"]
                    for old in route["from_0.4.0"]:
                        repaged = old["name"] == "codex_subagents" or (
                            old["name"] == "codex_events" and old["selector"] == {"view": "outcome"})
                        if repaged or old["name"] != target["name"] or old["selector"] != target["selector"]:
                            seen.add(self.check_transition(rows, old, target))
                self.assertEqual(seen, set(rows))

    def test_historical_inspection_keeps_its_original_catalog_and_unverified_pre_release_row(self):
        panels = audit(RELEASE, "panels.json")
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

    def test_dated_inspection_preserves_the_observed_public_catalog_and_prior_score(self):
        panels, prior = audit(BRIDGE, "panels.json"), audit(RELEASE, "panels.json")
        grade, score = panels["overall_grade"], panels["overall_score"]
        count = len(panels["tools"])
        dimensions = sum(len(tool["dimensions"]) for tool in panels["tools"].values())
        self.assertEqual(panels["schema_version_observed"], BRIDGE.tag)
        self.assertIsNone(panels["scored_commit"])
        follow_up = audit(BRIDGE, "release.json")["public_inspection"]["follow_up"]
        self.assertEqual((follow_up["release"], follow_up["status"]), ("v0.6.0", "unverified"))
        for suffix in EDITIONS:
            with self.subTest(edition=suffix):
                published = self.record(page("docs/development", suffix),
                    "| " + panels["scored_at_as_displayed"][:10], BRIDGE.version, panels["source_url"],
                    panels["scored_at_as_displayed"], panels["protocol"], f"`{panels['profile']}`",
                    f"`{count}/{count}`", f"`{dimensions}/{dimensions}`", f"`{grade}`", f"`{score}`",
                    follow_up["owner"], follow_up["release"], f"`≥{follow_up['target']}`")
                self.assertRegex(published, r"Git SHA was not independently|Git SHA 未经独立")
                self.assertRegex(published.split(follow_up["release"])[-1], r"unverified|未验证")
                for name in ("README", "docs/installation", "docs/tools"):
                    report = self.record(page(name, suffix), panels["source_url"], panels["scored_at_as_displayed"][:10],
                                         f"`{panels['profile']}`", f"`{count}`")
                    report = report.partition(panels["source_url"])[2]
                    self.assertEqual(re.findall(r"`(v\d+\.\d+\.\d+|[A-F] \d\.\d)`", report),
                                     [BRIDGE.tag, f"{grade} {score}", RELEASE.tag,
                                      f"{prior['overall_grade']} {prior['overall_score']}"])
                    self.assertRegex(report, r"without independently|未独立")
                    self.assertNotRegex(report, r"(?i)latest inspected|最新完成检查")
                    self.assertNotIn(str(score), report.partition(f"`{follow_up['release'][1:]}`")[2])

    def test_dated_package_index_and_live_account_checks(self):
        for suffix in EDITIONS:
            with self.subTest(edition=suffix):
                index = self.record(page("docs/development", suffix), "2026-12-29", "PyPI",
                                    "`codex-local-mcp`", "HTTP `404`")
                self.assertRegex(index, r"project JSON|项目 JSON")
                self.assertRegex(index, rf"`{re.escape(BRIDGE.version)}` (?:version|版本) JSON")
                old, current = CODEX_TESTED_VERSIONS
                installation = page("docs/installation", suffix)
                self.assertRegex(self.record(installation, "| Codex CLI " + old).split("|")[2], r"Live|真实运行")
                newer = self.record(installation, "| Codex CLI " + current)
                self.assertNotRegex(newer.split("|")[2], r"Live|真实运行")
                self.assertRegex(newer, r"No live provider|尚未针对")
                self.assertRegex(self.record(page("docs/development", suffix), __version__, current,
                                             "PyPI", "404"), r"no live account|尚未针对")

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
        self.assertIn("`request_id`", pending)
        retired = self.record(text, __version__, "0.5.x", *RETIRED)
        self.assertRegex(retired, r"retire[sd]|退役")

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
