"""Negative controls for the installed rehearsal. No Git history or build tools needed."""

import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from scripts import check_upgrade as run
from scripts import upgrade_install as install
from scripts import upgrade_state as state
from scripts import upgrade_v040 as rehearsal


class UpgradeInstallTest(unittest.TestCase):
    def test_direct_upgrade_pins_the_frozen_050_release_and_requires_it_locally(self):
        with (patch.object(install.subprocess, "run", return_value=Mock(returncode=1)) as invoke,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(run.main(["--from-version", "0.5.0"]), 1)
        invoke.assert_called_once()
        self.assertEqual(invoke.call_args.args[0][:6], ["git", "--no-replace-objects", "archive", "--format=tar",
                         "b8c5ae97be146649605d107f898bb7dc01de24ae", "--"])
        self.assertEqual(json.loads(errors.getvalue()), {"status": "failed",
            "reason": "The pinned v0.5.0 Git object must be present locally"})

    def test_installed_cli_must_reject_both_retired_profile_names_for_serve_and_call(self):
        installed = install.Installation(Path("python"), "0.6.0")
        config = Path("original.toml")
        for bad in (None, 0, 1):
            def result(command, **kwargs):
                self.assertEqual(command[:6], [*installed.command, "--config"])
                self.assertEqual(command[-2], "--tool-profile")
                code = bad if bad is not None and command[-1] == "v0.4-core" and "call" in command else 2
                return Mock(returncode=code, stdout=b"", stderr=b"--tool-profile " + command[-1].encode())

            with self.subTest(bad=bad), patch.object(rehearsal.subprocess, "run", side_effect=result) as invoke:
                if bad is None:
                    rehearsal.check_retired_profiles(installed, config)
                    self.assertEqual(invoke.call_count, 4)
                else:
                    with self.assertRaisesRegex(run.CheckFailed, "Retired profile"):
                        rehearsal.check_retired_profiles(installed, config)

    def test_pinned_release_must_be_local_before_any_install(self):
        output, errors = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, GIT_DIR="other", OPENAI_API_KEY="secret", PIP_INDEX_URL="other"),
              patch.object(install.subprocess, "run", return_value=Mock(returncode=1, stderr=b"secret")) as invoke,
              redirect_stdout(output), redirect_stderr(errors)):
            self.assertEqual(run.main(["--from-version", "0.4.0"]), 1)
        invoke.assert_called_once()
        argv = invoke.call_args.args[0]
        self.assertEqual(argv[:6], ["git", "--no-replace-objects", "archive", "--format=tar",
                                    "55498873463dc6eb97123da183c8c443ac9b612a", "--"])
        env = invoke.call_args.kwargs["env"]
        self.assertEqual((env["GIT_ALLOW_PROTOCOL"], env["GIT_NO_LAZY_FETCH"]), ("", "1"))
        self.assertFalse({"GIT_DIR", "OPENAI_API_KEY", "PIP_INDEX_URL"} & env.keys())
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(json.loads(errors.getvalue()), {"status": "failed",
            "reason": "The pinned v0.4.0 Git object must be present locally"})

    def test_supplied_wheel_requires_same_code_and_no_install_hooks(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = "codex_local_mcp/__init__.py"
        (root / source).parent.mkdir()
        code = b'__version__ = "0.5.0"\n'
        (root / source).write_bytes(code)
        info = "codex_local_mcp-0.5.0.dist-info/"
        wheel = root / "codex_local_mcp-0.5.0-py3-none-any.whl"
        for extra, reason in (({source: code + b"# mismatch"}, "differs"),
                              ({"extra.pth": b"hook"}, "Unexpected file"), ({}, None)):
            with self.subTest(reason=reason):
                with zipfile.ZipFile(wheel, "w") as archive:
                    archive.writestr(info + "METADATA", b"Name: codex-local-mcp\nVersion: 0.5.0\n")
                    archive.writestr(info + "LICENSE", b"MIT")
                    archive.writestr(info + "entry_points.txt",
                                     b"[console_scripts]\ncodex-local-mcp = codex_local_mcp.cli:main\n")
                    for name, value in {source: code, **extra}.items():
                        archive.writestr(name, value)
                if reason:
                    with self.assertRaisesRegex(run.CheckFailed, reason):
                        install.verify_wheel(wheel, root, "0.5.0")
                else:
                    self.assertEqual(install.verify_wheel(wheel, root, "0.5.0"),
                                     hashlib.sha256(wheel.read_bytes()).hexdigest())

    def test_only_a_disposable_environment_is_the_install_target(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        wheel = base / "candidate.whl"
        wheel.write_bytes(b"fixture")
        instance = install.Installer.__new__(install.Installer)
        instance.base, instance.env, instance.python = base, base / "venv", base / "venv" / "python"
        instance.wheels = {"0.5.0": wheel}
        instance.digests = {"0.5.0": hashlib.sha256(wheel.read_bytes()).hexdigest()}
        with (patch.object(install.release_check, "console_entry", return_value=base / "console"),
              patch.object(install, "verify_installation") as verify,
              patch.object(install.subprocess, "run", return_value=Mock(returncode=0, stdout=b"codex-local-mcp 0.5.0")) as call):
            target = instance.install("0.5.0")
            self.assertEqual(target.command, [instance.python, "-I", "-B", "-m", "codex_local_mcp"])
            pip, version, probe = call.call_args_list
            argv = pip.args[0]
            self.assertEqual(argv[argv.index("--python") + 1], instance.python)
            self.assertTrue({"--no-index", "--no-compile", "--no-deps", "--no-cache-dir"} <= set(argv))
            self.assertEqual(pip.kwargs["env"]["PIP_CONFIG_FILE"], os.devnull)
            self.assertEqual(version.args[0][-1], "--version")
            self.assertEqual(probe.args[0][:3], [instance.python, "-I", "-B"])
            verify.assert_called_once()
            wheel.write_bytes(b"replaced")
            with self.assertRaisesRegex(run.CheckFailed, "changed before install"):
                instance.install("0.5.0")
            self.assertEqual(call.call_count, 3)

    def test_old_reader_cannot_import_a_leftover_candidate_module(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        module = base / "site-packages" / "codex_local_mcp" / "__init__.py"
        module.parent.mkdir(parents=True)
        module.write_bytes(b"release")
        path = base / "release.whl"
        with zipfile.ZipFile(path, "w") as wheel:
            wheel.writestr("codex_local_mcp/__init__.py", module.read_bytes())
        install.verify_installation(path, base, module)
        with self.assertRaisesRegex(run.CheckFailed, "outside"):
            install.verify_installation(path, base / "other", module)
        module.with_name("candidate.py").write_bytes(b"stale")
        with self.assertRaisesRegex(run.CheckFailed, "differs"):
            install.verify_installation(path, base, module)

    def test_allowlists_are_checked_independently_for_old_and_current_clients(self):
        from codex_local_mcp.profiles import catalog_for
        from tests.history import catalog_for as historical_catalog
        for profile in (*rehearsal.PROFILES, *rehearsal.LEGACY):
            with self.subTest(profile=profile):
                if profile in rehearsal.LEGACY:
                    with self.assertRaises(ValueError):
                        catalog_for("2025-11-25", profile)
                    tools = historical_catalog("2025-11-25", profile)
                else:
                    tools = catalog_for("2025-11-25", profile)
                rehearsal.check_catalog(profile, tools, old=False)
                with self.assertRaises(run.CheckFailed):
                    rehearsal.check_catalog(profile, [*tools[:-1], tools[0]], old=False)
                if profile in rehearsal.PROFILES:
                    with self.assertRaises(run.CheckFailed):
                        rehearsal.check_catalog(profile, tools, old=True)


class UpgradeStateTest(unittest.TestCase):
    def setUp(self):
        self.previous = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.current = self.enterContext(closing(sqlite3.connect(":memory:")))

    def test_historical_network_denial_stays_on_the_same_request_and_destination(self):
        destination = {"host": "Fixture.Example.Invalid.", "protocol": "https"}
        params = {"threadId": "H", "turnId": "U", "networkApprovalContext": destination}
        request = {"kind": "command_approval", "id": "R", "task_id": "T", "generation": 4, "params": params}
        receipt = {"request_id": "R", "task_id": "T", "generation": 4, "thread_id": "H", "turn_id": "U",
                   "decision": "decline", "delivery": "sent", "authorization_scope": "request",
                   "one_shot": True, "reusable": False}
        state.check_network_denial(request, receipt, destination)
        for key, value in (("request_id", "other"), ("task_id", "other"), ("generation", 5),
                           ("thread_id", "other"), ("turn_id", "other"), ("decision", "accept"),
                           ("delivery", "uncertain"), ("authorization_scope", "session"),
                           ("one_shot", False), ("reusable", True)):
            with self.subTest(key=key), self.assertRaisesRegex(run.CheckFailed, "network denial"):
                state.check_network_denial(request, {**receipt, key: value}, destination)
        for change in ({"host": "fixture.example.invalid"}, {"protocol": "http"}, {"port": 443}):
            with self.subTest(change=change), self.assertRaisesRegex(run.CheckFailed, "network denial"):
                state.check_network_denial(request, receipt, {**destination, **change})

    def test_only_the_known_evidence_index_is_additive(self):
        schema = (((11, "layout"),), [("table", "turn_results")])
        indexed = [*schema[1], *state.INDEX_OBJECTS]
        for after, valid in (((schema[0], indexed), True), (((), indexed), False),
                             ((schema[0], indexed[:-1]), False), ((schema[0], indexed[1:]), False),
                             ((schema[0], [*indexed, ("trigger", "other")]), False)):
            with self.subTest(after=after), patch.object(state, "layout", side_effect=(schema, after)):
                if valid:
                    state.schema("backup", "candidate", indexed=True)
                else:
                    with self.assertRaisesRegex(run.CheckFailed, "migration"):
                        state.schema("backup", "candidate", indexed=True)

    def seed_immutable_rows(self):
        immutable = ("artifacts", "plans", "plan_nodes", "operation_tombstones", "decision_receipts")
        tables = (*immutable, "turn_results", "events")
        self.previous.execute("CREATE TABLE tasks (id,project_id,project,thread_id,parent_task_id,root_task_id)")
        self.previous.execute("INSERT INTO tasks VALUES ('T','P','p','H',NULL,'T')")
        for name in tables:
            self.previous.execute(f"CREATE TABLE {name} (id, data)")
            self.previous.execute(f"INSERT INTO {name} VALUES (1,'original')")
        self.previous.commit()
        return tables

    def test_immutable_evidence_plan_decision_and_task_rows_survive_appends(self):
        tables = self.seed_immutable_rows()
        for name in (*tables, "tasks"):
            with self.subTest(table=name):
                self.previous.backup(self.current)
                for table in ("turn_results", "events"):
                    self.current.execute(f"INSERT INTO {table} VALUES (2,'new')")
                state.compare_rows(self.previous, self.current)
                self.current.execute("UPDATE tasks SET thread_id='changed'" if name == "tasks" else
                                     f"UPDATE {name} SET data='replaced' WHERE id=1")
                with self.assertRaises(run.CheckFailed):
                    state.compare_rows(self.previous, self.current)
                self.current.rollback()

    def seed_interrupted_delegation(self):
        self.seed_immutable_rows()
        self.previous.executescript("""
            CREATE TABLE operations (id, state, fingerprint, result);
            INSERT INTO operations VALUES ('inflight', 'running', 'original', NULL);
            CREATE TABLE operation_details (id, name);
            INSERT INTO operation_details VALUES ('inflight', 'codex_delegate');
            CREATE TABLE operation_times (id, updated_at);
            INSERT INTO operation_times VALUES ('inflight', 10);
            CREATE TABLE resource_reservations (id, task_id, state, children, turns);
            INSERT INTO resource_reservations VALUES ('inflight','T','admitted',1,0),('queue','Q','queued',0,1);
            CREATE TABLE admissions (operation_id);
            INSERT INTO admissions VALUES ('inflight');
            CREATE TABLE workspace_claims (task_id,kind,family_id,project,state,data,revision);
            INSERT INTO workspace_claims VALUES ('T','turn','T','p','active','{"turn_id":"U"}',2),
                ('Q','queue','Q','q','active','{}',3),
                ('Q','uncertain','Q','q','uncertain','{"reason":"backend_disconnected"}',4);
            CREATE TABLE metadata (key, value);
            INSERT INTO metadata VALUES ('mcp_execution:live','{"turn_id":"U","state":"working"}'),
                ('mcp_execution:form','{"inputs":{"key":{"consumed":true,"proposal_hash":"hash"}}}');
            CREATE TABLE requests (id,data,revision,status);
            INSERT INTO requests VALUES ('R','{"status":"pending","proposal_hash":"hash"}',2,'pending');
        """)
        self.previous.backup(self.current)
        self.current.executescript("""
            DELETE FROM admissions;
            UPDATE operations SET state='uncertain',result='{"error_data":{"uncertain":true}}';
            UPDATE resource_reservations SET state='uncertain' WHERE id='inflight';
            UPDATE requests SET status='expired',revision=3,data=json_set(data,'$.status','expired');
        """)
        return {"working": "live", "approval": {"request_id": "R"}}

    def test_released_shutdown_expires_forms_and_retains_uncertain_child_slot(self):
        data = self.seed_interrupted_delegation()
        state.verify_shutdown(self.previous, self.current, data)
        for sql in ("UPDATE resource_reservations SET children=0", "UPDATE operations SET state='done'",
                    "UPDATE requests SET status='pending'", "DELETE FROM workspace_claims WHERE kind='turn'",
                    "INSERT INTO admissions VALUES ('inflight')"):
            with self.subTest(sql=sql), self.assertRaises(run.CheckFailed):
                self.current.execute(sql)
                state.verify_shutdown(self.previous, self.current, data)
            self.current.rollback()

    def test_in_place_reopens_compare_the_actual_stopped_rows(self):
        self.seed_interrupted_delegation()
        self.current.backup(self.previous)
        # Reopening may refresh the queued owner's warning and append journal rows.
        self.current.execute("UPDATE workspace_claims SET revision=revision+3 WHERE kind='uncertain'")
        self.current.execute("INSERT INTO events VALUES (2,'recovery')")
        self.current.commit()
        state.verify_in_place(self.previous, self.current, "Q")
        for sql in (
            "UPDATE operations SET fingerprint='other'", "UPDATE operation_details SET name='codex_send'",
            "DELETE FROM resource_reservations WHERE id='queue'",
            "UPDATE resource_reservations SET children=0 WHERE id='inflight'",
            "UPDATE resource_reservations SET state='admitted' WHERE id='inflight'",
            "UPDATE workspace_claims SET data='{}' WHERE kind='turn'",
            "UPDATE workspace_claims SET family_id='other' WHERE kind='queue'",
            "UPDATE workspace_claims SET revision=1 WHERE kind='uncertain'",
            "DELETE FROM workspace_claims WHERE kind='uncertain'",
            "UPDATE metadata SET value='{}' WHERE key='mcp_execution:live'",
            "UPDATE metadata SET value=json_set(value,'$.inputs.key.consumed',0) WHERE key='mcp_execution:form'",
            "UPDATE requests SET revision=4", "UPDATE requests SET data=json_set(data,'$.proposal_hash','other')",
            "DELETE FROM decision_receipts",
        ):
            with self.subTest(sql=sql), self.assertRaises(run.CheckFailed):
                self.current.execute(sql)
                state.verify_in_place(self.previous, self.current, "Q")
            self.current.rollback()

    def test_answer_consumption_proposal_revisions_and_handle_targets_are_not_reset(self):
        self.previous.executescript("""
            CREATE TABLE metadata (key, value);
            CREATE TABLE requests (id, data, revision);
            INSERT INTO requests VALUES ('R','{"status":"pending","proposal_hash":"hash"}',2);
        """)
        record = {"id": "handle", "operation_id": "operation", "tool_name": "codex_start", "bridge_task_id": "task",
                  "thread_id": "thread", "turn_id": "turn", "generation": 2, "state": "working",
                  "inputs": {"key": {"consumed": True}}}
        self.previous.execute("INSERT INTO metadata VALUES (?,?)", ("mcp_execution:handle", json.dumps(record)))
        self.previous.commit()
        for change in ({"turn_id": "other"}, {"generation": 3}, {"inputs": {"key": {"consumed": False}}}, {}):
            with self.subTest(change=change):
                self.previous.backup(self.current)
                self.current.execute("UPDATE requests SET revision=3,data=json_set(data,'$.status','expired')")
                self.current.execute("UPDATE metadata SET value=?", (json.dumps({**record, "state": "cancelled", **change}),))
                if not change:
                    state.compare_executions(self.previous, self.current, "handle", cancelled=True)
                    self.current.execute("UPDATE requests SET data=json_set(data,'$.proposal_hash','changed')")
                with self.assertRaises(run.CheckFailed):
                    state.compare_executions(self.previous, self.current, "handle", cancelled=True)
                self.current.rollback()

    def test_poll_only_advances_one_expired_round_without_reopening_any_input(self):
        self.previous.executescript("""
            CREATE TABLE metadata (key, value);
            CREATE TABLE requests (id, data, revision);
            INSERT INTO metadata VALUES ('mcp_execution:working','{"state":"working"}');
        """)
        record = {"revision": 4, "updated_at": 20, "state": "input_required", "turn_id": "U",
                  "inputs": {"answered": {"consumed": True}, "pending": {"consumed": False}}}
        self.previous.execute("INSERT INTO metadata VALUES ('mcp_execution:polled',?)", (json.dumps(record),))
        self.previous.commit()
        self.previous.backup(self.current)
        updated = {**record, "revision": 5, "updated_at": 21, "state": "working"}
        for delta in ({}, {"state": "input_required"}, {"turn_id": "another"}, {"revision": 6}, {"updated_at": 19},
                      {"inputs": {**record["inputs"], "pending": {"consumed": True}}},
                      {"inputs": {**record["inputs"], "answered": {"consumed": False}}}):
            with self.subTest(delta=delta):
                self.current.execute("UPDATE metadata SET value=? WHERE key='mcp_execution:polled'",
                                     (json.dumps({**updated, **delta}),))
                if not delta:
                    state.compare_executions(self.previous, self.current, "working", cancelled=False, polled="polled")
                    with self.assertRaisesRegex(run.CheckFailed, "one-shot"):
                        state.compare_executions(self.previous, self.current, "working", cancelled=False)
                else:
                    with self.assertRaisesRegex(run.CheckFailed, "partial"):
                        state.compare_executions(self.previous, self.current, "working", cancelled=False, polled="polled")


class UpgradeCursorTest(unittest.IsolatedAsyncioTestCase):
    def test_archived_child_scan_requires_the_exact_native_scope_position_and_record(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log = base / "child-pages"
        scope = {"parent": "H", "archived": True, "limit": 1,
                 "kinds": ["subAgent", "subAgentThreadSpawn", "subAgentReview", "subAgentCompact", "subAgentOther"]}
        first = {**scope, "cursor": None, "offset": 0, "ids": ["archived-one"], "next": "1"}
        second = {**scope, "cursor": "1", "offset": 1, "ids": ["archived-two"], "next": None}
        for positions, prefix in (((1,), []), ((0, 1), [first])):
            for tail in ([second], [], [first], [second, second], [{**second, "cursor": None}],
                         [{**second, "offset": 0}], [{**second, "parent": "other"}],
                         [{**second, "archived": False}], [{**second, "ids": ["archived-one"]}]):
                with self.subTest(positions=positions, tail=tail):
                    log.write_text("".join(json.dumps(row) + "\n" for row in prefix + tail), encoding="utf-8")
                    if tail == [second]:
                        rehearsal.check_child_pages(base, "H", "1", positions)
                    else:
                        with self.assertRaisesRegex(run.CheckFailed, "child"):
                            rehearsal.check_child_pages(base, "H", "1", positions)

    async def test_history_restart_fails_closed_and_journal_keeps_numeric_position(self):
        data = {"history_id": "task", "turns": list(range(8)), "cursor": "7",
                "journal": {"events": [{"seq": 2}], "has_more": True, "cursor": 2}, "events": [2, 4]}
        for first, code, valid in (([1, 2], "cursor_expired", False), (range(7), "other", False),
                                   (range(7), "cursor_expired", True)):
            with self.subTest(first=first, code=code):
                client = AsyncMock()
                client.request.return_value = {"result": {"isError": True, "structuredContent": {"error": {
                    "code": code, "cursor_kind": "history", "next_steps": ["Restart codex_history"]}}}}
                client.tool.side_effect = [{"data": [{"id": i} for i in first], "nextCursor": "signed"},
                                           {"data": [{"id": 7}], "nextCursor": None},
                                           {"events": [{"seq": 4}], "has_more": False}]
                if not valid:
                    with self.assertRaises(run.CheckFailed):
                        await run.check_history(client, data, restart=True)
                    continue
                await run.check_history(client, data, restart=True)
                self.assertEqual(client.request.await_args.args[1]["arguments"]["cursor"], "7")
                initial, resumed, journal = client.tool.await_args_list
                self.assertNotIn("cursor", initial.kwargs)
                self.assertEqual((resumed.kwargs["cursor"], journal.kwargs["after"]), ("signed", 2))
