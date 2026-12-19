import json
import os
import stat
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from codex_local_mcp.backend import profile_config
from codex_local_mcp.config import load_config
from codex_local_mcp.platforms import IS_WINDOWS
from codex_local_mcp.security import BridgeError, project_path, toolchain_path
from tests.helpers import link_or_skip, temp_root, write_config


class ConfigBinaryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=temp_root())
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.base / "codex-home")}))
        self.client = self.base / "client"
        self.settings = self.base / "settings"
        self.package = self.base / "package"
        self.tools = self.base / "installed tools"
        for directory in (self.client, self.settings, self.package, self.tools):
            directory.mkdir()
        self.config_file = self.settings / "config.toml"
        self.state = self.base / "s"
        self.binary = self.tools / "codex.py"
        self.binary.write_text("# Never executed by these tests\n", encoding="utf-8")

    def configs_from_each_cwd(self):
        configs = []
        for directory in (self.client, self.settings, self.package):
            with chdir(directory):
                configs.append(load_config(str(self.config_file)))
        return configs

    def assert_canonical_identity(self, configs, binary):
        self.assertEqual([config.codex for config in configs], [str(binary.resolve())] * len(configs))
        self.assertEqual(len({config.fingerprint for config in configs}), 1)

    def test_absolute_binary_with_spaces_is_independent_of_cwd(self):
        write_config(self.config_file, self.state, self.binary)
        self.assert_canonical_identity(self.configs_from_each_cwd(), self.binary)

    def test_sandbox_process_check_defaults_to_true_and_changes_broker_identity(self):
        write_config(self.config_file, self.state, self.binary, sandbox_process_check=None)
        default = load_config(str(self.config_file))
        self.assertTrue(default.sandbox_process_check)
        self.assertTrue(default.fingerprint_inputs["sandbox_process_check"])
        with self.config_file.open("a", encoding="utf-8") as stream:
            stream.write("sandbox_process_check = false\n")
        disabled = load_config(str(self.config_file))
        self.assertFalse(disabled.sandbox_process_check)
        self.assertFalse(disabled.fingerprint_inputs["sandbox_process_check"])
        self.assertNotEqual(disabled.fingerprint, default.fingerprint)
        write_config(self.config_file, self.state, self.binary, sandbox_process_check=None)
        with self.config_file.open("a", encoding="utf-8") as stream:
            stream.write("sandbox_process_check = true\n")
        self.assertEqual(load_config(str(self.config_file)).fingerprint, default.fingerprint)

    def test_sandbox_process_check_requires_a_boolean_even_for_legacy_stop(self):
        for value in ('"true"', "1", "0", "[]", '"false"'):
            write_config(self.config_file, self.state, self.binary, sandbox_process_check=None)
            with self.config_file.open("a", encoding="utf-8") as stream:
                stream.write("sandbox_process_check = " + value + "\n")
            for legacy in (False, True):
                with self.subTest(value=value, legacy_stop=legacy), self.assertRaisesRegex(BridgeError, "sandbox_process_check must be boolean"):
                    load_config(str(self.config_file), legacy_stop=legacy)

    def test_bare_binary_on_absolute_path_has_one_identity_across_cwds(self):
        name = "codex.exe" if IS_WINDOWS else "codex"
        installed = self.tools / name
        installed.write_text("# Never executed\n", encoding="utf-8")
        installed.chmod(0o700)
        planted = self.client / name
        planted.write_text("# Never executed\n", encoding="utf-8")
        planted.chmod(0o700)
        write_config(self.config_file, self.state, "codex")
        value = os.pathsep.join([".", "", str(self.tools)])
        with patch.dict(os.environ, {"PATH": value, "PATHEXT": ".EXE;.CMD"}):
            self.assert_canonical_identity(self.configs_from_each_cwd(), installed)

    def test_tilde_is_expanded_before_the_absolute_path_rule(self):
        write_config(self.config_file, self.state, "~/installed tools/codex.py")
        expanduser = os.path.expanduser
        with patch("os.path.expanduser", side_effect=lambda value:
                   str(self.base) + value[1:] if value.startswith("~") else expanduser(value)):
            expanded = self.configs_from_each_cwd()
        write_config(self.config_file, self.state, self.binary)
        absolute = self.configs_from_each_cwd()
        self.assert_canonical_identity(expanded + absolute, self.binary)

    def test_symlinked_absolute_binary_has_the_target_fingerprint(self):
        link = self.tools / "linked codex.py"
        link_or_skip(self, link, self.binary)
        write_config(self.config_file, self.state, link)
        linked = self.configs_from_each_cwd()
        write_config(self.config_file, self.state, self.binary)
        direct = self.configs_from_each_cwd()
        self.assert_canonical_identity(linked + direct, self.binary)

    def test_relative_binary_is_rejected_in_client_and_broker_cwds(self):
        (self.client / "bin").mkdir()
        (self.client / "bin" / "codex.py").write_text("# Never executed\n", encoding="utf-8")
        for binary in ("./bin/codex.py", "bin/codex.py", "../client/bin/codex.py"):
            write_config(self.config_file, self.state, binary)
            messages = []
            for directory in (self.client, self.settings, self.package):
                with self.subTest(binary=binary, cwd=str(directory)), chdir(directory):
                    with self.assertRaises(BridgeError) as caught:
                        load_config(str(self.config_file))
                    message = str(caught.exception)
                    self.assertIn("codex_binary", message)
                    self.assertIn(repr(binary), message)
                    self.assertIn("broker", message)
                    self.assertIn("different working directory", message)
                    self.assertIn("absolute path", message)
                    messages.append(message)
            self.assertEqual(len(set(messages)), 1)

    def test_invalid_absolute_binary_reports_its_value_and_remedy(self):
        missing = str(self.tools / "missing codex.py")
        write_config(self.config_file, self.state, missing)
        with self.assertRaises(BridgeError) as caught:
            load_config(str(self.config_file))
        message = str(caught.exception)
        self.assertIn("not found", message)
        self.assertIn("codex_binary", message)
        self.assertIn(repr(missing), message)
        self.assertIn("absolute path", message)

    def test_stop_still_loads_legacy_configs_with_unresolvable_binaries(self):
        (self.client / "bin").mkdir()
        (self.client / "bin" / "codex.py").write_text("# Never executed\n", encoding="utf-8")
        for binary in ("./bin/codex.py", "missing-codex", str(self.tools / "missing.py")):
            write_config(self.config_file, self.state, binary)
            with self.config_file.open("a", encoding="utf-8") as stream:
                stream.write('\n[workspace_roots]\nold = "/unused"\n')
            configs = []
            for directory in (self.client, self.settings, self.package):
                with self.subTest(binary=binary, cwd=str(directory)), chdir(directory), \
                        patch.dict(os.environ, {"PATH": str(self.tools)}):
                    config = load_config(str(self.config_file), legacy_stop=True)
                    self.assertEqual(config.codex, binary)
                    configs.append(config)
            self.assertEqual(len({config.fingerprint for config in configs}), 1)


class ToolchainBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(dir=temp_root()))).resolve()
        self.home = self.base / "user"
        self.codex = self.base / "account" / "custom"
        self.state = self.base / "private" / "state"
        self.settings = self.base / "settings" / "bridge.toml"
        self.tools = self.home / "tools"
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                                     CODEX_HOME=str(self.codex)))
        for path in (self.home / ".ssh", self.home / ".aws", self.state, self.codex, self.tools):
            (path / "child").mkdir(mode=0o700, parents=True)
        self.settings.parent.mkdir()
        self.binary = self.codex / "bin" / "codex.py"
        self.binary.parent.mkdir()
        self.binary.write_text("# Never launched")
        self.ordinary = self.configure()

    def configure(self, *paths, defer=False):
        write_config(self.settings, self.state, self.binary)
        with self.settings.open("a", encoding="utf-8") as stream:
            stream.write("toolchain_paths = " + json.dumps([str(path) for path in paths]) + "\n")
        return load_config(self.settings, defer_binary=defer)

    def reject_both(self, path):
        with self.subTest(path=path):
            with self.assertRaises(BridgeError):
                project_path(self.ordinary, path)
            for defer in (False, True):
                with self.assertRaisesRegex(BridgeError, "toolchain_paths.*dedicated"):
                    self.configure(path, defer=defer)

    def test_private_directories_both_directions_and_file_ancestors(self):
        for private in (self.home / ".ssh", self.home / ".aws", self.state):
            for path in (private, private / "child", private.parent):
                self.reject_both(path)
        for path in (self.settings, self.settings.parent, self.codex, self.codex.parent):
            self.reject_both(path)
        auth = self.codex / "auth.json"
        self.assertFalse(auth.exists())
        auth.write_text("synthetic sentinel")
        self.reject_both(auth)
        self.reject_both(self.codex)
        self.assertEqual(auth.read_text(), "synthetic sentinel")

    def test_real_tools_and_exact_runtime_binary_keep_their_grants_and_identity(self):
        compiler = self.tools / "compiler"
        compiler.write_text("# Standalone tool")
        self.assertEqual(project_path(self.ordinary, self.tools), self.tools)
        for entry in (self.tools, compiler):
            config = self.configure(entry)
            self.assertNotEqual(config.fingerprint, self.ordinary.fingerprint)
            self.assertEqual(config.fingerprint, self.configure(entry, defer=True).runtime.fingerprint)
            profiles = profile_config(config)
            self.assertEqual(len(profiles), 2)
            for profile in profiles.values():
                grants = profile["filesystem"]
                self.assertEqual(grants[str(entry)], "read")
                self.assertEqual(grants[str(self.binary)], "read")
                self.assertEqual(grants[str(self.state)], "deny")
                self.assertEqual(grants[str(self.settings)], "deny")
                self.assertNotIn(str(self.codex), grants)

    def test_linked_grants_and_path_replacement_before_profile_generation(self):
        for index, target in enumerate((self.home / ".ssh", self.home / ".aws", self.state,
                                        self.codex, self.tools, self.settings)):
            link = self.base / f"alias-{index}"
            link_or_skip(self, link, target)
            self.reject_both(link)
            if target.is_dir():
                self.reject_both(link / "child")
        config = self.configure(self.tools)
        self.tools.rename(self.base / "old-tools")
        link_or_skip(self, self.tools, self.home / ".ssh")
        with self.assertRaisesRegex(BridgeError, "toolchain_paths"):
            profile_config(config)

    def test_credentials_symlink_protects_both_path_and_target(self):
        auth = self.tools / "credentials"
        auth.write_text("synthetic sentinel")
        link_or_skip(self, self.codex / "auth.json", auth)
        for path in (self.codex, self.tools, auth):
            self.reject_both(path)

    def test_reparse_point_attribute_is_rejected_even_for_a_directory(self):
        info = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        with patch.object(Path, "lstat", return_value=info), self.assertRaisesRegex(BridgeError, "toolchain_paths"):
            toolchain_path(self.ordinary, self.tools)

    def test_legacy_shutdown_discards_old_grants_and_still_refuses_invalid_configuration(self):
        missing = self.base / "removed"
        for old in (self.home / ".ssh", self.home / ".aws", self.codex, self.state / "child"):
            with self.subTest(old=old):
                write_config(self.settings, self.state, missing)
                with self.settings.open("a", encoding="utf-8") as stream:
                    stream.write("toolchain_paths = " + json.dumps([str(self.tools), str(old)]) + "\n")
                shutdown = load_config(self.settings, legacy_stop=True)
                self.assertEqual((shutdown.state_dir, shutdown.codex), (self.state, str(missing)))
                self.assertEqual(shutdown.toolchain_paths, ())
                for defer in (True, False):
                    with self.assertRaisesRegex(BridgeError, "toolchain_paths"):
                        load_config(self.settings, defer_binary=defer)
                with self.settings.open("a", encoding="utf-8") as stream:
                    stream.write("max_tasks = 0\n")
                with self.assertRaisesRegex(BridgeError, "max_tasks"):
                    load_config(self.settings, legacy_stop=True)
        for invalid in (self.state, self.settings, self.settings.parent, self.home, self.base / "missing", "relative"):
            with self.subTest(invalid=invalid):
                write_config(self.settings, self.state, missing)
                with self.settings.open("a", encoding="utf-8") as stream:
                    stream.write("toolchain_paths = " + json.dumps([str(self.home / ".ssh"), str(invalid)]) + "\n")
                with self.assertRaisesRegex(BridgeError, "toolchain_paths"):
                    load_config(self.settings, legacy_stop=True)

    def test_legacy_shutdown_discards_old_symlink_setting(self):
        link = self.base / "tools-alias"
        link_or_skip(self, link, self.tools)
        with self.assertRaisesRegex(BridgeError, "toolchain_paths"):
            self.configure(link)
        shutdown = load_config(self.settings, legacy_stop=True)
        self.assertEqual(shutdown.toolchain_paths, ())
        for profile in profile_config(shutdown).values():
            self.assertNotIn(str(self.tools), profile["filesystem"])
