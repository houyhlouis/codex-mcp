"""Exercise the guides' examples on disposable projects with the fake app-server."""

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp import __version__
from codex_local_mcp.config import load_config
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_VERSIONS
from codex_local_mcp.mcp_modern import META_CAPABILITIES, META_VERSION
from codex_local_mcp.profiles import ToolProfile as PublicProfile
from codex_local_mcp.security import BridgeError
from codex_local_mcp.trusted_inputs import validate
from scripts.release_metadata import EDITIONS, LATEST, RELEASE
from tests import test_decisions
from tests.contract_clients import Client, ProfileHarness
from tests.helpers import install_fake_codex, stop_test_broker, temp_root, write_config
from tests.history import ToolProfile
from tests.history.transport import server_script
from tests.test_documentation_contract import CODE_SPAN, ROOT, descriptors, markdown
from tests.test_mcp_modern import TASK_CAPS


def guide(page, suffix):
    return (ROOT / "docs" / (page + suffix)).read_text(encoding="utf-8")


def examples(suffix):
    _, blocks, _ = markdown(guide("usage", suffix))
    return [json.loads(body) for _, body in blocks]


def start_arguments(start, profile, project_id, key):
    if start["project_id"] != "PROJECT_ID":
        raise ValueError("Expected the project placeholder in the start example")
    args = dict(start, project_id=project_id, operation_id=start["operation_id"] + key)
    if profile.legacy:
        args["request_id"] = args.pop("operation_id")
    return args


def command_examples(text):
    """Recognize only documented invocations. Preserve literal JSON and stdin."""
    syntax = {
        "bash": r"python3 server\.py call (?P<name>codex_\w+) --args '(?P<body>[^'\n]+)'",
        "powershell": r"'(?P<body>[^'\n]+)' \| py -3 server\.py call (?P<name>codex_\w+) --args -",
    }
    for block in re.finditer(r"(?ms)^```(bash|powershell)\n(.*?)^```$", text):
        language, source = block.groups()
        if "server.py call" not in source:
            continue
        call = re.fullmatch(syntax[language], source.strip())
        if not call or call["name"] not in ("codex_options", "codex_events"):
            raise ValueError(f"Unexpected {language} call syntax: {source}")
        heading = text[:block.start()].rstrip().splitlines()[-1]
        yield language, heading, call["name"], call["body"]


def released_catalog(release, profile=ToolProfile.FULL):
    archive = ROOT / "tests/fixtures" / f"audit-{release.tag}" / f"tools-list-{profile.base}.json"
    return {tool["name"]: tool for tool in json.loads(archive.read_bytes())["tools"]}


class MigrationPreviewExamplesTest(unittest.TestCase):
    def test_documented_inventories_preview_only_the_requested_selectors(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        inventory = directory / "inventory.json"

        def preview(*options):
            command = [sys.executable, str(ROOT / "scripts/migration_preview.py"), *options]
            run = subprocess.run(command, cwd=directory, capture_output=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stderr)
            report = json.loads(run.stdout)
            self.assertEqual((report["to_version"], report["grants"]), (__version__, []))
            return report

        check = preview("--check")
        self.assertEqual(check["status"], "passed")
        for suffix in EDITIONS:
            for document in ("README", "docs/installation", "docs/tools", "docs/development"):
                with self.subTest(page=document + suffix):
                    source = (ROOT / (document + suffix)).read_text(encoding="utf-8")
                    literals = [span[2] for span in CODE_SPAN.finditer(markdown(source)[0])]
                    for options in ("--check", "--config PATH"):
                        self.assertIn("python scripts/migration_preview.py " + options, literals)
                    raw, = (item for item in literals if item.startswith("{") and '"allowlist"' in item)
                    inventory.write_text(raw, encoding="utf-8")
                    whole = preview("--config", inventory)
                    self.assertEqual(inventory.read_text(encoding="utf-8"), raw)
                    self.assertEqual((whole["from_version"], whole["from_profile"], whole["to_profile"]),
                                     (LATEST.version, "core", "core"))
                    self.assertTrue(whole["requires_review"])
                    self.assertFalse(whole["requires_reauthorization"])
                    self.assertCountEqual([row["to"] for row in whole["changes"]], [
                        {"name": "codex_send", "selector": {"mode": mode}} for mode in ("follow_up", "steer", "delegate")])
                    if document in ("docs/tools", "docs/development"):
                        entry, = (json.loads(item) for item in literals if item.startswith("{") and '"selector"' in item)
                        inventory.write_text(json.dumps(dict(json.loads(raw), allowlist=[entry])), encoding="utf-8")
                        limited = preview("--config", inventory)
                        self.assertTrue(limited["requires_reauthorization"])
                        change, = limited["changes"]
                        self.assertEqual(change["to"], {"name": "codex_send", "selector": {"mode": "steer"}})
                        self.assertCountEqual(change["additional_selectors_by_name"], [{"mode": "follow_up"}, {"mode": "delegate"}])
                        coverage, = (line for line in source.splitlines() if f"migration-v{__version__}.json" in line)
                        counts = re.findall(r"`(\d+)`\s*(?:个\s*)?`(full|core)`", coverage)
                        self.assertEqual(counts, [(str(check["choices"][version][p]), p)
                                                  for version in (RELEASE.version, LATEST.version) for p in PublicProfile])
                        self.assertEqual(re.findall(r"`(true|false)`", coverage), ["false", "true", "true"])
                        self.assertRegex(coverage, r"`requires_reauthorization`[^`]*`false`")
                        self.assertRegex(coverage, r"`requires_review`[^`]*`true`")
                        self.assertRegex(coverage, r"`grants`[^`]*`\[\]`")


class ReleaseExamplesTest(ProfileHarness):
    native_question = test_decisions.DecisionTest.native_question
    envelope = test_decisions.DecisionTest.envelope

    async def invoke(self, profile, version, name, values, *, failed=False):
        frame = await self.request(profile, version, name, values)
        return self.response(frame, profile, version, name, failed=failed)

    async def test_basic_loop_against_current_and_archived_catalogs_and_every_revision(self):
        for suffix in EDITIONS:
            create, start, events = examples(suffix)[:3]
            self.assertEqual(create["action"], "create")
            self.assertEqual(events["task_id"], "TASK")
            for profile in ToolProfile:
                path = str(self.root / (profile + suffix))
                args = dict(create, path=path)
                operation = start["operation_id"] + profile + suffix
                invalid = dict(args, operation_id=operation)
                denied = await self.invoke(profile, MCP_MODERN_VERSION, "codex_projects", invalid, failed=True)
                self.assertEqual(denied["error"]["code"], "invalid_arguments")
                self.assertFalse(Path(path).exists())
                for version in MCP_VERSIONS:
                    with self.subTest(guide=suffix, profile=profile, revision=version):
                        project = await self.invoke(profile, version, "codex_projects", args)
                        selected = await self.invoke(profile, version, "codex_projects", dict(args, action="select"))
                        self.assertEqual((selected["id"], project["id"]), (project["project_id"],) * 2)
                        self.assertNotIn("operation_id", selected)
                        values = start_arguments(start, profile, selected["project_id"], profile + suffix)
                        frame = await self.request(profile, version, "codex_start", values)
                        result = frame["result"]
                        self.assertFalse(result["isError"], frame)
                        self.assertNotIn("id", result)
                        if version >= "2025-06-18":
                            record = result["structuredContent"]
                        else:
                            self.assertNotIn("structuredContent", result)
                            record = json.loads(result["content"][0]["text"])
                        task = record["id"]
                        self.assertNotIn(task, (frame["id"], operation, selected["id"], record["thread_id"]))
                        self.assertEqual(record["operation_id"], operation)
                        page = await self.invoke(profile, version, "codex_events", dict(events, task_id=task))
                        self.assertTrue(page["events"])
                        listed = await self.invoke(profile, version, "codex_list", {} if profile.legacy else {"source": "bridge"})
                        self.assertIn(task, {row["id"] for row in listed["tasks"]})
                        if version == MCP_MODERN_VERSION:
                            await self.check_task_handle(profile, values, task)
        # Reusing the exact operation across revisions must not start more work.
        self.assertEqual(len(self.store.all("tasks")), len(EDITIONS) * len(ToolProfile))

    async def check_task_handle(self, profile, values, task):
        adapted = Client()
        adapted.profile, adapted.config = profile, self.cfg

        async def request(method, **params):
            params["_meta"] = {META_VERSION: MCP_MODERN_VERSION, META_CAPABILITIES: TASK_CAPS}
            await adapted.handle({"jsonrpc": "2.0", "id": method, "method": method, "params": params})
            return adapted.frames[-1]["message"]["result"]

        augmented = await request("tools/call", name="codex_start", arguments=values)
        self.assertEqual(augmented["resultType"], "task")
        self.assertNotEqual(augmented["taskId"], task)
        await self.until(task, ("completed",))
        completed = await request("tasks/get", taskId=augmented["taskId"])
        self.assertEqual(completed["result"]["structuredContent"]["id"], task)

    async def test_typed_parent_reply_uses_the_offered_option_and_request_binding(self):
        profile, version = ToolProfile.FULL, MCP_MODERN_VERSION
        for suffix in EDITIONS:
            _, blocks, _ = markdown(guide("tools", suffix))
            sample, = (item for _, raw in blocks if isinstance(item := json.loads(raw), dict)
                       and isinstance(item.get("response", {}).get("decision"), dict))
            task = await self.start_task("hold", path="typed" + suffix, key="typed" + suffix)
            await self.native_question(task, self.envelope())
            inbox = await self.invoke(profile, version, "codex_requests", {"task_id": task["id"]})
            request, = inbox["requests"]
            summary = request["decision_summary"]
            self.assertTrue(summary["typed_response_allowed"])
            self.assertFalse(summary["expired"])
            self.assertNotIn("options", summary)
            decision = sample["response"]["decision"]
            self.assertIn(decision["option_id"], {option["id"] for option in request["decision_envelope"]["options"]})
            sample["pending_request_id"] = request["id"]
            decision.update(id=summary["id"], context_hash=summary["context_hash"])
            sent = await self.invoke(profile, version, "codex_respond", sample)
            self.assertEqual(sent["receipt"]["decision_id"], summary["id"])

    async def test_pending_id_and_operation_key_have_distinct_roles(self):
        for suffix in EDITIONS:
            # The worked example later in the guide also contains a text
            # answer. Select the single answer from the approvals section.
            section, = (part for part in guide("usage", suffix).split("\n## ")
                        if part.splitlines()[0] in ("Questions and approvals", "问题与审批"))
            _, blocks, _ = markdown(section)
            answer, = (item for _, raw in blocks if isinstance(item := json.loads(raw), dict)
                       and isinstance(item.get("response"), dict) and "text" in item["response"])
            self.assertEqual(set(answer), {"pending_request_id", "response"})
            self.assertEqual(set(answer["response"]), {"text"})
            self.assertEqual(answer["pending_request_id"], "PENDING_ID")
            task = await self.start_task("parent", path="question" + suffix, key="start" + suffix)
            await self.until(task["id"], ("waiting",))
            for profile in ToolProfile:
                for version in MCP_VERSIONS:
                    with self.subTest(guide=suffix, profile=profile, revision=version):
                        inbox = await self.invoke(profile, version, "codex_requests", {})
                        pending, = inbox["requests"]
                        identity = pending["id"]
                        self.assertEqual(identity, pending["pending_request_id"])
                        self.assertNotIn(identity, (task["id"], task["operation_id"]))
                        name, args = ("codex_review_request", {"mode": "details", "request_id": identity}) if profile.legacy else (
                            "codex_requests", {"view": "details", "pending_request_id": identity})
                        detail = await self.invoke(profile, version, name, args)
                        self.assertEqual(detail["pending_request_id"], identity)
                        self.assertNotIn("operation_id", detail)
                        invalid = {"operation_id": identity, "response": answer["response"]}
                        rejected = await self.invoke(profile, version, "codex_respond", invalid, failed=True)
                        self.assertEqual(rejected["error"]["code"], "invalid_arguments")
                        if not profile.legacy:
                            invalid = {"request_id": identity, "response": answer["response"]}
                            rejected = await self.invoke(profile, version, "codex_respond", invalid, failed=True)
                            self.assertEqual(rejected["error"]["code"], "invalid_arguments")
            values = dict(answer, pending_request_id=identity)
            sent = await self.invoke(ToolProfile.FULL, MCP_MODERN_VERSION, "codex_respond", values)
            self.assertEqual(sent["pending_request_id"], identity)
            await self.until(task["id"], ("completed",))

    async def test_documented_journal_continuation_matches_and_reads_the_exact_next_page(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        start = self.store.highwater()
        seqs = [self.store.event(task["id"], "sample", {"n": n}) for n in range(101)]
        for suffix in EDITIONS:
            samples = examples(suffix)
            first, = (item for item in samples if set(item) == {"task_id", "after", "wait_seconds"})
            example, = (item for item in samples if "next_reads" in item)
            read, = example["next_reads"]
            self.assertEqual((read["tool"], read["unit"]), ("codex_events", "sequence"))
            self.assertEqual((read["arguments"]["task_id"], read["arguments"]["after"]), ("TASK", 12))
            for profile in (ToolProfile.FULL, ToolProfile.CORE):
                with self.subTest(guide=suffix, profile=profile):
                    page = await self.invoke(profile, MCP_MODERN_VERSION, "codex_events",
                                             dict(first, task_id=task["id"], after=start))
                    self.assertEqual([event["seq"] for event in page["events"]], seqs[:100])
                    args = dict(read["arguments"], task_id=task["id"], after=page["cursor"])
                    self.assertEqual(page["next_reads"], [dict(read, arguments=args)])
                    tail = await self.invoke(profile, MCP_MODERN_VERSION, read["tool"], args)
                    self.assertEqual([event["seq"] for event in tail["events"]], seqs[100:])
                    self.assertFalse(tail["has_more"])
                    self.assertNotIn("next_reads", tail)


class ReleaseCommandTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(dir=temp_root()))).resolve()
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.base / "codex-home")}))
        self.path = self.base / "config.toml"
        write_config(self.path, self.base / "state", install_fake_codex(self.base))
        self.addAsyncCleanup(stop_test_broker, load_config(str(self.path)))

    async def run_cli(self, *args, stdin=None, archived=None, expected_exit=0):
        # Only explicitly marked fixture replays run the archived CLI. Never
        # select it based on arguments copied from the current documentation.
        script = server_script(archived) if archived else str(ROOT / "server.py")
        process = await asyncio.create_subprocess_exec(sys.executable, script,
            "--config", str(self.path), *args, cwd=self.base, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(stdin), 30)
        finally:
            if process.returncode is None:
                process.kill()
                await asyncio.wait_for(process.wait(), 5)
        self.assertEqual(process.returncode, expected_exit, stderr)
        if expected_exit:
            self.assertEqual(stdout, b"")
            return stderr.decode()
        return stdout

    async def run_model_call(self, language, name, raw, catalog, *options, archived=None):
        # A shallow checkout or source ZIP still has the exact released schema.
        # Exercise the same arguments on the checkout's matching CLI route.
        validate(json.loads(raw), catalog[name]["inputSchema"])
        stdin = (raw + "\r\n").encode() if language == "powershell" else None
        result = await self.run_cli("call", name, *options, "--args", "-" if stdin else raw,
                                    stdin=stdin, archived=archived)
        page = json.loads(result)
        self.assertTrue(page["data"])
        return page

    async def test_model_commands_use_the_named_release_and_checkout_catalogs(self):
        catalogs = {LATEST.version: released_catalog(LATEST), __version__: descriptors(ToolProfile.FULL)}
        for suffix in EDITIONS:
            seen = []
            for language, heading, name, raw in command_examples(guide("installation", suffix)):
                with self.subTest(edition=suffix, heading=heading):
                    version, = re.findall(r"`v?(\d+\.\d+\.\d+)`", heading)
                    seen.append((language, version))
                    self.assertEqual(bool(re.search(r"\bReleased\b|已发布的", heading)), version == LATEST.version)
                    self.assertIn("Windows PowerShell" if language == "powershell" else "macOS / Linux", heading)
                    self.assertEqual((name, json.loads(raw)), ("codex_options", {"kind": "models", "limit": 3}))
                    page = await self.run_model_call(language, name, raw, catalogs[version])
                    self.assertEqual(page["kind"], "models")
            self.assertCountEqual(seen, [(lang, v) for lang in ("bash", "powershell") for v in catalogs])

    async def test_archived_v050_migration_profiles_accept_the_v040_model_command(self):
        for profile in (ToolProfile.V04_FULL, ToolProfile.V04_CORE):
            catalog = released_catalog(RELEASE, profile)
            for language in ("bash", "powershell"):
                with self.subTest(profile=profile, language=language):
                    page = await self.run_model_call(language, "codex_models", '{"limit": 3}', catalog,
                                                     "--tool-profile", profile, archived=profile)
                    self.assertNotIn("kind", page)

    async def test_current_cli_refuses_archived_profiles_names_and_aliases(self):
        for profile in (ToolProfile.V04_FULL, ToolProfile.V04_CORE):
            for command in (("serve",), ("call", "codex_models", "--args", "{}")):
                with self.subTest(profile=profile, command=command):
                    error = await self.run_cli(*command, "--tool-profile", profile, expected_exit=2)
                    self.assertIn("--tool-profile", error)
                    self.assertIn(profile, error)
        for profile in PublicProfile:
            for name, expected in (("codex_models", "Unknown tool"), ("codex_start", "Use operation_id"),
                                   ("codex_respond", "Use pending_request_id"), ("codex_projects", "unknown field")):
                with self.subTest(profile=profile, name=name):
                    body = "{}" if name == "codex_models" else '{"request_id":"old"}'
                    error = await self.run_cli("call", "--tool-profile", profile, name, "--args", body, expected_exit=1)
                    self.assertIn(expected, error)
        self.assertFalse((self.base / "state").exists())

    async def test_call_examples_and_top_level_task_id(self):
        self.assertEqual((await self.run_cli("--version")).decode().strip(), "codex-local-mcp " + __version__)
        for suffix in EDITIONS:
            create, start = examples(suffix)[:2]
            create["path"] = str(self.base / ("project" + suffix))
            project = json.loads(await self.run_cli("call", "codex_projects", "--args", json.dumps(create)))
            tasks = set()
            for profile in ToolProfile:
                args = start_arguments(start, profile, project["id"], suffix)
                record = json.loads(await self.run_cli("call", "--tool-profile", profile, "codex_start", "--args",
                                                       json.dumps(args), archived=profile if profile.legacy else None))
                self.assertNotIn("result", record)
                tasks.add(record["id"])
            task, = tasks
            (language, _, name, raw), = command_examples(guide("tools", suffix))
            self.assertEqual((language, name, json.loads(raw)["task_id"]), ("bash", "codex_events", "TASK"))
            result = await self.run_cli("call", name, "--args", raw.replace('"TASK"', json.dumps(task)))
            self.assertTrue(json.loads(result)["events"])
            # The task's verified provider is a new scope in this checkout.
            scoped = {"kind": "models", "task_id": task, "limit": 3}
            with self.assertRaises(BridgeError):
                validate(scoped, released_catalog(LATEST)["codex_options"]["inputSchema"])
            for profile in PublicProfile:
                models = await self.run_model_call("bash", "codex_options", json.dumps(scoped),
                                                   descriptors(profile), "--tool-profile", profile)
                self.assertEqual(models["kind"], "models")
