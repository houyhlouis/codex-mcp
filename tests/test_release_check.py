import io
import json
import shutil
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp import __version__
from scripts import release_status
from scripts.release_check import REPO, inspect_wheel, inspect_sdist, check, console_entry, release_version
from scripts.release_metadata import BRIDGE, EDITIONS, RELEASE, REPOSITORY, Release, require_finalized


def write_publication(root, release):
    directory = root / "scripts/publications"
    directory.mkdir(exist_ok=True)
    commit = release.commit
    api = release_status.API
    record = {
        "tested_sha": commit,
        "tag_commit": {"sha": commit, "url": f"{api}/commits/{commit}", "html_url": f"{REPOSITORY}/commit/{commit}"},
        "release": {"id": 5, "tag_name": release.tag, "url": f"{api}/releases/5", "draft": False,
                    "html_url": f"{REPOSITORY}/releases/tag/{release.tag}", "prerelease": False,
                    "published_at": f"{release.published}T00:00:00Z"},
    }
    path = directory / (release.tag + ".json")
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def model_commands(latest, version, cn):
    labels = [("已发布的" if cn else "Released") + f" `{latest.tag}`"]
    if latest.version != version:
        labels.append(f"`{version}` `full`")
    body = json.dumps({"kind": "models", "limit": 3})
    commands = (("bash", "macOS / Linux", f"python3 server.py call codex_options --args '{body}'"),
                ("powershell", "Windows PowerShell", f"'{body}' | py -3 server.py call codex_options --args -"))
    return "".join(f"\n{label} {platform}\n\n```{language}\n{command}\n```\n"
                   for language, platform, command in commands for label in labels)


def write_release_fixture(root, version, *, draft=False, publication=None):
    """Minimal synthetic checkout for offline builds and tag-gate tests."""
    latest = publication or BRIDGE
    (root / "codex_local_mcp").mkdir(exist_ok=True)
    (root / "docs").mkdir(exist_ok=True)
    (root / "scripts").mkdir(exist_ok=True)
    archive = Path("tests/fixtures") / f"audit-{BRIDGE.tag}" / "release.json"
    (root / archive).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPO / archive, root / archive)
    if publication:
        write_publication(root, publication)
    day = "2026-12-29"
    status = release_status.read_object(REPO / release_status.STATUS)
    status.update(version=version, github={"latest": latest.tag}, change_date=None if draft else day,
                  glama=release_status.pending_glama(version))
    status["pypi"]["version_http"] = {version: 404, BRIDGE.version: 404}
    status["pypi"]["published"] = None
    (root / release_status.STATUS).write_text(json.dumps(status), encoding="utf-8")
    (root / "pyproject.toml").write_text(
        f'[project]\nname="codex-local-mcp"\nversion="{version}"\ndependencies=[]\n', encoding="utf-8")
    (root / "codex_local_mcp/__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    for suffix in EDITIONS:
        cn = suffix == ".zh-CN.md"
        language = "zh-CN" if cn else "en"
        template = Path("scripts") / f"release_status.{language}.json"
        shutil.copyfile(REPO / template, root / template)
        heading = ("（未发布）" if cn else " (unreleased)") if draft else f" — {day}"
        lead = ("此版本未发布。" if cn else "This version is unreleased.") if draft else ("更新。" if cn else "Changes.")
        notes = f"## {version}{heading}\n\n{lead}\n\n### History\n\nStage 4 ({version}, unreleased)\n\n"
        for release in dict.fromkeys((latest, BRIDGE, RELEASE)):
            if release.version != version:
                notes += f"## {release.version}\n\n"
            notes += f"GitHub `{release.tag}` {release.published} `{release.commit}`\n\n"
        (root / ("CHANGELOG" + suffix)).write_text(notes, encoding="utf-8")
        rendered = release_status.render(root, suffix, latest, status)
        intro = f"{release_status.START}\n{rendered}\n{release_status.END}\n\n"
        reports = " / ".join(f"`v{v}` `codex-local-mcp {v}`" for v in dict.fromkeys((latest.version, version)))
        guide = (f"`--version` {reports}\n\n"
                 f"git clone --branch {latest.tag} {REPOSITORY}.git\ngit fetch --tags\n"
                 f"GitHub Desktop\ngit checkout --detach {latest.tag}\ngit checkout --detach TAG_OR_REVIEWED_SHA\n")
        if not publication:
            guide += (f"[`{latest.tag}` README]({REPOSITORY}/blob/{latest.tag}/README{suffix})\n"
                      "git checkout --detach REVIEWED_COMMIT_SHA\n")
        for page in release_status.PAGES:
            body = guide if page in ("README", "docs/installation") else ""
            if page == "docs/installation":
                body += model_commands(latest, version, cn)
            (root / (page + suffix)).write_text(intro + body, encoding="utf-8")


class ReleaseCheckTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.modules = {"codex_local_mcp/__init__.py", "codex_local_mcp/diagnostics.py"}

    def tearDown(self):
        self.temp.cleanup()

    def wheel(self, changes=None, omit=()):
        metadata = f"Name: codex-local-mcp\nVersion: {__version__}\n"
        files = {name: b"# module" for name in self.modules}
        files["codex_local_mcp/__init__.py"] = f"__version__ = {__version__!r}\n".encode()
        files.update({f"codex_local_mcp-{__version__}.dist-info/METADATA": metadata.encode(),
            f"codex_local_mcp-{__version__}.dist-info/licenses/LICENSE": b"MIT",
            f"codex_local_mcp-{__version__}.dist-info/entry_points.txt": b"[console_scripts]\ncodex-local-mcp = codex_local_mcp.cli:main\n"})
        files.update(changes or {})
        path = self.directory / "fixture.whl"
        with zipfile.ZipFile(path, "w") as archive:
            for name, data in files.items():
                if name not in omit:
                    archive.writestr(name, data)
        return path

    def sdist(self, *, version=__version__, missing=None, readme=b"Readme", description=b"Readme", changes=None):
        files = {name: b"# module" for name in self.modules}
        files["codex_local_mcp/__init__.py"] = f"__version__ = {version!r}\n".encode()
        files.update({"PKG-INFO": f"Name: codex-local-mcp\nVersion: {version}\n\n".encode() + description,
            "pyproject.toml": f'[project]\nname="codex-local-mcp"\nversion="{version}"\ndependencies=[]\n'.encode(),
            "README.md": readme, "LICENSE": b"MIT"})
        files.update(changes or {})
        path = self.directory / "fixture.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            for name, data in files.items():
                if name != missing:
                    info = tarfile.TarInfo("codex_local_mcp-" + version + "/" + name)
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
        return path

    def test_current_versions_agree_and_wheel_sdist_inspection_accepts_complete_artifacts(self):
        self.assertEqual(release_version(), __version__)
        self.assertEqual(release_version(guides=True), __version__)
        inspect_wheel(self.wheel(), __version__, self.modules)
        inspect_sdist(self.sdist(), __version__, self.modules)

    def test_dated_changelog_and_version_only_project(self):
        shutil.copyfile(REPO / "pyproject.toml", self.directory / "pyproject.toml")
        entry = f"## [{__version__}] - 2026-12-26\n"
        (self.directory / "CHANGELOG.md").write_text(entry, encoding="utf-8")
        self.assertEqual(release_version(self.directory), __version__)
        translated = self.directory / "CHANGELOG.zh-CN.md"
        translated.write_text(entry, encoding="utf-8")
        self.assertEqual(release_version(self.directory), __version__)
        for stale in (entry.replace("12-26", "12-25"), entry.replace(__version__, "9.8.7"),
                      entry.replace("] -", ".1] -"), entry + entry):
            with self.subTest(stale=stale), self.assertRaises(ValueError):
                translated.write_text(stale, encoding="utf-8")
                release_version(self.directory)

    def synthetic_checkout(self, *, draft):
        upcoming = Release("1.2.3", "2026-12-30", "a" * 40)
        self.enterContext(patch("scripts.release_check.__version__", upcoming.version))
        write_release_fixture(self.directory, upcoming.version, draft=draft)
        return upcoming

    def reject_changes(self, mutations, verify):
        for path, old, new in mutations:
            with self.subTest(path=path, old=old):
                file = self.directory / path
                source = file.read_text(encoding="utf-8")
                self.assertIn(old, source)
                file.write_text(source.replace(old, new, 1), encoding="utf-8")
                try:
                    with self.assertRaises(ValueError):
                        verify()
                finally:
                    file.write_text(source, encoding="utf-8")

    def test_release_drift_fails_before_optional_build_or_install(self):
        version = self.synthetic_checkout(draft=True).version
        with self.assertRaisesRegex(ValueError, "finalization date"):
            require_finalized(self.directory, version)
        mutations = [
            ("pyproject.toml", version, BRIDGE.version),
            ("codex_local_mcp/__init__.py", version, BRIDGE.version),
            ("CHANGELOG.md", " (unreleased)", ""),
            ("CHANGELOG.zh-CN.md", "（未发布）", ""),
            ("CHANGELOG.md", "is unreleased", "was published"),
            ("CHANGELOG.zh-CN.md", "此版本未发布", "此版本已发布"),
            ("CHANGELOG.md", BRIDGE.commit, RELEASE.commit),
            ("CHANGELOG.zh-CN.md", RELEASE.published, BRIDGE.published),
            ("README.md", f"unreleased `{version}`", f"released `{version}`"),
            ("README.zh-CN.md", BRIDGE.published, RELEASE.published),
            ("README.md", f"--branch {BRIDGE.tag}", f"--branch {RELEASE.tag}"),
            ("README.md", f"checkout --detach {BRIDGE.tag}", f"checkout --detach {RELEASE.tag}"),
            ("README.zh-CN.md", f"releases/tag/{BRIDGE.tag}", f"releases/tag/{RELEASE.tag}"),
            ("docs/installation.md", f"codex-local-mcp {version}", f"codex-local-mcp {BRIDGE.version}"),
            ("docs/installation.zh-CN.md", f"blob/{BRIDGE.tag}/README.zh-CN.md", f"blob/{BRIDGE.tag}/README.md"),
            ("docs/installation.md", "checkout --detach TAG_OR_REVIEWED_SHA", "pull"),
            ("docs/installation.zh-CN.md", BRIDGE.commit, RELEASE.commit),
        ]
        with patch("scripts.release_check.importlib.util.find_spec", return_value=None) as build:
            self.assertEqual(check(self.directory), 0)
            build.reset_mock()
            self.reject_changes(mutations, lambda: check(self.directory))
            build.assert_not_called()

    def test_finalization_before_tagging_and_publication_after_tagging(self):
        upcoming = self.synthetic_checkout(draft=False)
        version = upcoming.version
        # A dated build can be tagged while the latest published release is
        # still its predecessor. The stage history remains explicitly dated.
        self.assertEqual(release_version(self.directory, guides=True), version)
        require_finalized(self.directory, version)
        stale = [
            ("CHANGELOG.md", "Changes.", "This unreleased candidate"),
            ("CHANGELOG.zh-CN.md", "更新。", "本候选版本尚未发布。"),
            ("CHANGELOG.zh-CN.md", "2026-12-29", "2027-01-03"),
            ("README.md", f"version `{version}`", f"unreleased `{version}`"),
            ("README.zh-CN.md", f"版本 `{version}`", f"候选 `{version}`"),
            ("docs/installation.md", f"version `{version}`", f"`{version}` candidate"),
            ("docs/installation.zh-CN.md", f"版本 `{version}`", f"未发布的 `{version}`"),
        ]
        self.reject_changes(stale, lambda: require_finalized(self.directory, version))
        path = write_publication(self.directory, upcoming)
        self.assertTrue(path.exists())
        with self.assertRaises(ValueError):
            require_finalized(self.directory, version)
        write_release_fixture(self.directory, version, publication=upcoming)
        self.assertEqual(release_version(self.directory, guides=True), version)
        require_finalized(self.directory, version)
        write_release_fixture(self.directory, version, draft=True, publication=upcoming)
        with self.assertRaisesRegex(ValueError, "finalization date"):
            require_finalized(self.directory, version)

    def test_clean_summary_does_not_hide_a_stale_download_upgrade_or_inspection_status(self):
        version = self.synthetic_checkout(draft=False).version
        for suffix in EDITIONS:
            if suffix == ".md":
                history = (f"Upgrade from the old `{BRIDGE.version}` candidate to `{version}`.\n\n"
                           f"| 2026-12-26 ({version}, unreleased) | Stage 4 | Offline checks |")
                stale = (f"**Testing the unreleased `{version}` candidate.**",
                         f"Upgrade from `{BRIDGE.tag}` to the `{version}` candidate.",
                         f"Glama inspected `{BRIDGE.tag}`. Unreleased `{version}` has no verified TDQS.")
            else:
                history = (f"从旧的 `{BRIDGE.version}` 候选版本升级到 `{version}`。\n\n"
                           f"| 2026-12-26（{version}，尚未发布） | 第 4 阶段 | 离线检查 |")
                stale = (f"**试用尚未发布的 `{version}` 候选版本。**",
                         f"从 `{BRIDGE.tag}` 升级到 `{version}` 候选版本。",
                         f"Glama 检查了 `{BRIDGE.tag}`。尚未发布的 `{version}` 没有经过验证的 TDQS。")
            for name in ("README", "docs/installation"):
                path = self.directory / (name + suffix)
                clean = path.read_text(encoding="utf-8") + "\n" + history + "\n\n"
                path.write_text(clean, encoding="utf-8")
                require_finalized(self.directory, version)
                for claim in stale:
                    with self.subTest(path=path.name, claim=claim), self.assertRaisesRegex(ValueError, "stale draft"):
                        path.write_text(clean + claim, encoding="utf-8")
                        require_finalized(self.directory, version)
                path.write_text(clean, encoding="utf-8")

    def test_built_descriptions_and_source_readme_must_match_the_checked_guide(self):
        expected = "Published 已发布\n".encode()
        meta = f"codex_local_mcp-{__version__}.dist-info/METADATA"
        content = f"Name: codex-local-mcp\nVersion: {__version__}\n\n".encode() + expected
        inspect_wheel(self.wheel({meta: content}), __version__, self.modules, readme=expected)
        inspect_sdist(self.sdist(readme=expected, description=expected), __version__, self.modules, readme=expected)
        with self.assertRaisesRegex(ValueError, "README"):
            inspect_wheel(self.wheel({meta: content}), __version__, self.modules, readme=b"Other")
        for stale in ({"description": expected}, {"readme": expected}):
            with self.subTest(stale=stale), self.assertRaisesRegex(ValueError, "README"):
                inspect_sdist(self.sdist(**stale), __version__, self.modules, readme=expected)

    def test_wheel_rejects_missing_license_entrypoint_or_module(self):
        for name in (f"codex_local_mcp-{__version__}.dist-info/licenses/LICENSE",
                     f"codex_local_mcp-{__version__}.dist-info/entry_points.txt", "codex_local_mcp/diagnostics.py"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                inspect_wheel(self.wheel(omit=(name,)), __version__, self.modules)

    def test_wheel_rejects_wrong_version_dependency_and_secret_or_fixture_content(self):
        meta = f"codex_local_mcp-{__version__}.dist-info/METADATA"
        for changes in ({meta: b"Name: codex-local-mcp\nVersion: 9.0.0\n"},
                        {meta: f"Name: codex-local-mcp\nVersion: {__version__}\nRequires-Dist: forbidden\n".encode()},
                        {"tests/fixture.py": b"x"}, {"codex_local_mcp/fixtures/native.json": b"{}"},
                        {"state/state.sqlite3": b"x"}, {"codex_local_mcp/.env": b"x"},
                        {"codex_local_mcp/__init__.py": b"__version__ = '9.0.0'\n"},
                        {"codex_local_mcp/auth.json": b"x"}, {"../escaped.py": b"x"}):
            with self.subTest(changes=list(changes)), self.assertRaises(ValueError):
                inspect_wheel(self.wheel(changes), __version__, self.modules)

    def test_sdist_rejects_wrong_version_or_missing_build_inputs(self):
        for name in ("pyproject.toml", "LICENSE", "README.md", "codex_local_mcp/diagnostics.py"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                inspect_sdist(self.sdist(missing=name), __version__, self.modules)
        with self.assertRaises(ValueError):
            inspect_sdist(self.sdist(version="9.0.0"), __version__, self.modules)

    def test_source_checks_reject_same_version_stale_contents_or_unexpected_files(self):
        info = f"codex_local_mcp-{__version__}.dist-info/"
        generated = {info + name: b"" for name in ("WHEEL", "RECORD", "top_level.txt")}
        metadata = ("PKG-INFO", "SOURCES.txt", "entry_points.txt", "top_level.txt", "dependency_links.txt")
        source = {"codex_local_mcp.egg-info/" + name: b"" for name in metadata}
        source.update({"setup.cfg": b"", "tests/test_example.py": b"# checked"})
        with tarfile.open(self.sdist(changes=source)) as archive:
            for member in archive:
                output = self.directory / member.name.split("/", 1)[1]
                output.parent.mkdir(exist_ok=True)
                output.write_bytes(archive.extractfile(member).read())
        for inspect, build in (
            (inspect_wheel, lambda delta: self.wheel(generated | delta)),
            (inspect_sdist, lambda delta: self.sdist(changes=source | delta)),
        ):
            inspect(build({}), __version__, source=self.directory)
            for delta in ({"extra.pth": b"unused"}, {"codex_local_mcp/diagnostics.py": b"# stale"}):
                with self.subTest(inspect=inspect.__name__, delta=delta), self.assertRaises(ValueError):
                    inspect(build(delta), __version__, source=self.directory)
        source["tests/test_example.py"] = b"# stale"
        with self.assertRaisesRegex(ValueError, "differs from source"):
            inspect_sdist(self.sdist(changes=source), __version__, source=self.directory)
        generated[info + "licenses/LICENSE"] = b"Other"
        with self.assertRaisesRegex(ValueError, "LICENSE"):
            inspect_wheel(self.wheel(generated), __version__, source=self.directory)

    def test_build_absence_has_clear_skip_and_ci_can_require_it(self):
        with patch("scripts.release_check.importlib.util.find_spec", return_value=None), patch("builtins.print") as output:
            self.assertEqual(check(), 0)
            self.assertEqual(check(require_build=True), 1)
        self.assertTrue(any("SKIP build" in call.args[0] for call in output.call_args_list))

    def test_console_entry_handles_pip_target_layout_on_windows_and_posix(self):
        for windows, folder in ((True, "bin"), (True, "Scripts"), (False, "bin")):
            with self.subTest(windows=windows, folder=folder):
                target = self.directory / (str(windows) + folder)
                (target / folder).mkdir(parents=True)
                entry = target / folder / ("codex-local-mcp.exe" if windows else "codex-local-mcp")
                entry.touch()
                self.assertEqual(console_entry(target, windows=windows), entry)
