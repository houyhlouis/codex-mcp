"""Portable release integrity controls. All writes stay in temporary fixtures."""

import asyncio
from contextlib import asynccontextmanager
import io
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from scripts import release_artifacts as artifacts, release_evidence
from scripts.audit_v050.capture import exchange
from scripts.quality.public import check_manifest
from scripts.quality.scores import PROTOCOL, canonical, digest, parse, read
from tests.helpers import thread_wakeups
from tests.test_release_check import write_release_fixture


class ReleaseArtifactsTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))

    @unittest.skipUnless(shutil.which("git"), "Git required for a release checkout")
    def test_checkout_rejects_staged_untracked_and_hidden_changes_and_binds_commit(self):
        root = self.base / "source"
        root.mkdir()
        self.enterContext(patch.object(artifacts, "REPO", root))
        self.enterContext(patch.object(release_evidence, "REPO", root))
        git = release_evidence.git
        git("init", "-q", "--template=")
        git("config", "core.autocrlf", "false")
        git("config", "core.hooksPath", str(root / "no-hooks"))
        write_release_fixture(root, artifacts.RELEASE, draft=True)
        (root / ".gitignore").write_bytes(b"ignored.py\ndist/\n")
        launcher = root / "server.py"
        launcher.write_bytes(b"# committed\n")
        git("add", ".")
        commit = ("-c", "user.name=test", "-c", "user.email=test@example.invalid",
                  "-c", "commit.gpgSign=false", "commit", "-q", "--allow-empty", "-m", "fixture")
        git(*commit)
        (root / "dist").mkdir()
        (root / "dist/stale.whl").touch()
        first = artifacts.checkout(export=self.base / "export")
        self.assertFalse((self.base / "export/dist").exists())
        self.assertEqual(first["revision"], git("rev-parse", "HEAD"))
        self.assertEqual(first["tree"], git("rev-parse", "HEAD^{tree}"))
        git(*commit)
        second = artifacts.checkout()
        self.assertNotEqual(first["revision"], second["revision"])
        for field in ("tree", "source_sha256", "version"):
            self.assertEqual(first[field], second[field])
        for name in ("untracked.txt", "codex_local_mcp/ignored.py"):
            (root / name).touch()
            with self.subTest(name=name), self.assertRaises(ValueError):
                artifacts.checkout()
            (root / name).unlink()
        git("update-index", "--assume-unchanged", "server.py")
        launcher.write_bytes(b"# different\n")
        with self.assertRaisesRegex(ValueError, "bytes differ"):
            artifacts.checkout()
        git("update-index", "--no-assume-unchanged", "server.py")
        git("add", "server.py")
        with self.assertRaisesRegex(ValueError, "clean Git"):
            artifacts.checkout()

    def test_build_tools_must_match_locked_versions(self):
        with (patch.object(artifacts.sys, "platform", "linux"),
              patch.object(artifacts.subprocess, "check_output", return_value=b'{"build":"wrong"}'),
              self.assertRaisesRegex(ValueError, "pinned tools")):
            artifacts._builder()

    def test_normalized_sdist_is_independent_of_local_archive_metadata_and_order(self):
        archives = []
        for n in (1, 2):
            path = self.base / f"run-{n}.tar.gz"
            with tarfile.open(path, "w:gz") as archive:
                for name in ("ab" if n == 1 else "ba"):
                    entry = tarfile.TarInfo(name)
                    entry.size, entry.mode, entry.uid, entry.mtime = 1, 0o600 + n, n, n + 0.5
                    entry.uname = str(n)
                    archive.addfile(entry, io.BytesIO(name.encode()))
            artifacts._normalize(path, 1700000000)
            archives.append(path.read_bytes())
            with tarfile.open(path) as archive:
                self.assertEqual(archive.extractfile("a").read(), b"a")
                self.assertTrue(all(m.mtime == 1700000000 and not m.uname and m.mode == 0o644 for m in archive))
        self.assertEqual(*archives)

    def test_all_protocols_must_match_the_retained_repair_and_its_instructions(self):
        frames = {}

        @asynccontextmanager
        async def session(tree, profile, version):
            key = profile, version
            if key not in frames:
                with thread_wakeups():
                    frames[key] = await exchange(*key)
            yield *frames[key], None, None

        self.enterContext(patch.object(artifacts.catalog, "session", session))
        profiles = asyncio.run(artifacts.capture(self.base / "captures"))
        self.assertEqual(len(frames), 10)
        for profile, count in (("full", 29), ("core", 16)):
            revisions = profiles[profile]["revisions"]
            self.assertEqual(set(revisions), set(artifacts.catalog.VERSIONS))
            self.assertTrue(all(row["tool_count"] == count for row in revisions.values()))
            self.assertEqual(revisions[PROTOCOL]["result_sha256"], profiles[profile]["catalog_sha256"])
        for key, index in ((("full", "2024-11-05"), 1), (("core", artifacts.catalog.MODERN), 0)):
            changed = list(frames[key])
            value = parse(changed[index])
            if index:
                value["result"]["tools"][0]["description"] = "wrong"
            else:
                value["result"]["instructions"] = "wrong"
            changed[index] = artifacts.catalog.compact(value) + b"\n"
            with (self.subTest(key=key), patch.dict(frames, {key: changed}),
                  self.assertRaisesRegex(ValueError, "Changed descriptors|Changed instructions")):
                asyncio.run(artifacts.capture(self.base / key[0]))

    def test_replay_rebuilds_the_manifest_and_rejects_tampering_even_if_rehashed(self):
        source = {"revision": "a" * 40, "tree": "b" * 40, "version": artifacts.RELEASE}
        contents = {"wheel": b"fixture wheel", "sdist": b"fixture source"}
        hashes = {key + "_sha256": digest(data) for key, data in contents.items()}

        def package(root, output, workspace, source):
            output.mkdir()
            for name, data in contents.items():
                (output / name).write_bytes(data)
            return root, hashes

        async def capture(folder, tree):
            folder.mkdir()
            with thread_wakeups():
                pair = await exchange("full", PROTOCOL)
            for label, data in zip(("hello", "wire"), pair, strict=True):
                (folder / f"{label}-full-{PROTOCOL}.json").write_bytes(data)
            return {"fixture": True}

        folder = self.base / "artifacts"
        with (patch.object(artifacts, "checkout", return_value=source),
              patch.object(artifacts, "_builder", return_value={}),
              patch.object(artifacts, "_package", package), patch.object(artifacts, "capture", capture)):
            identity = artifacts.build(folder)
            manifest = read(folder / "manifest.json", identity["manifest_sha256"])
            check_manifest(manifest)
            self.assertEqual(manifest["artifact_sha256"], hashes["wheel_sha256"])
            self.assertEqual(artifacts.verify(folder), identity)
            with self.assertRaisesRegex(ValueError, "empty release"):
                artifacts.build(folder)
            with patch.dict(source, revision="c" * 40), self.assertRaises(ValueError):
                artifacts.verify(folder)
            for path in (folder / "manifest.json", folder / f"captures/hello-full-{PROTOCOL}.json",
                         folder / "dist/sdist", folder / "dist/wheel"):
                data = path.read_bytes()
                path.write_bytes(data + b"!")
                with self.subTest(file=path.name), self.assertRaises(ValueError):
                    artifacts.verify(folder)
                path.write_bytes(data)
            (folder / "dist/stale.whl").touch()
            with self.assertRaisesRegex(ValueError, "inventory"):
                artifacts.verify(folder)
            (folder / "dist/stale.whl").unlink()
            (folder / "dist/wheel").write_bytes(b"wrong")
            identity["wheel_sha256"] = manifest["artifact_sha256"] = digest(b"wrong")
            (folder / "manifest.json").write_bytes(canonical(manifest))
            identity["manifest_sha256"] = digest(canonical(manifest))
            (folder / "identity.json").write_bytes(canonical(identity))
            with self.assertRaisesRegex(ValueError, "bytes differ"):
                artifacts.verify(folder)
