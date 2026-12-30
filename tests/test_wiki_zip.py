"""Offline wiki packaging checks against a disposable, non-Git source tree."""

import copy
import hashlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts import build_wiki_zip as wiki, migration_preview


class WikiZipTest(unittest.TestCase):
    commit = "0123456789abcdef" * 2 + "01234567"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enterContext(patch.object(wiki, "ROOT", self.root))
        self.write("pyproject.toml", '[project]\nversion = "1.2.3"\n')
        for name, slug in wiki.PAGES.items():
            self.write(name, f"# {slug}\n")
            self.write(name[:-3] + ".zh-CN.md", f"# 中文 {slug}\n")
        self.write("README.md", "# A\n\nEnglish | [简体中文](README.zh-CN.md)\n")
        self.write("README.zh-CN.md", "# 甲\n\n[English](README.md) | 简体中文\n")
        self.template = "## A\n\n<!-- [x](absent.md) -->\n\n- [ ] `a`\n"
        self.write(wiki.TEMPLATE, self.template)
        self.write(".github/PULL_REQUEST_TEMPLATE.zh-CN.md", self.template.replace("A", "甲"))

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_flat_reproducible_bilingual_archive(self):
        for name in (".git/a.md", ".venv/a.md", "docs/temp.log", "docs/draft.md", "SOURCE-MANIFEST.json"):
            self.write(name, "x")
        output, checksum, result = wiki.build_archive()
        self.assertEqual(output, self.root / "dist" / "codex-mcp-1.2.3-wiki.zip")
        self.assertEqual(result, wiki.verify_archive(output))
        self.assertEqual(result["wiki_files"], 31)
        sha = hashlib.sha256(output.read_bytes()).hexdigest()
        self.assertEqual(checksum.read_text(), f"{sha}  {output.name}\n")
        other, _, _ = wiki.build_archive(self.root / "other.zip")
        self.assertEqual(output.read_bytes(), other.read_bytes())
        with zipfile.ZipFile(output) as archive:
            names = archive.namelist()
            self.assertEqual(len({name.casefold() for name in names}), 31)
            self.assertTrue({"Home.md", "Home-zh-CN.md", "Security-model.md", "Security-policy.md",
                             "Pull-request-template.md", "CLAUDE.md", "_Sidebar.md"} <= set(names))
            sidebar = archive.read("_Sidebar.md").decode()
            self.assertIn("[A · English]", sidebar)
            self.assertIn("[甲 · 简体中文]", sidebar)
            self.assertIn("[Pull request template]", sidebar)
            self.assertIn("[拉取请求模板]", sidebar)
            self.assertEqual(sidebar.count(wiki.WIKI), 30)
            self.assertTrue(archive.read("Pull-request-template.md").decode().endswith(self.template))
            for info in archive.infolist():
                self.assertRegex(info.filename, r"^[_A-Za-z0-9-]+\.md$")
                self.assertTrue(stat.S_ISREG(info.external_attr >> 16))
                self.assertEqual(info.date_time, (1980, 1, 1, 0, 0, 0))
                if info.filename == "_Sidebar.md":
                    continue
                slug = info.filename[:-3]
                counterpart = slug[:-6] if slug.endswith("-zh-CN") else slug + "-zh-CN"
                self.assertEqual(sidebar.count(f"]({wiki.WIKI}{slug})"), 1)
                page = archive.read(info).decode()
                self.assertEqual(page.count(f"]({wiki.WIKI}{counterpart})"), 1)
            self.assertIn(f"{wiki.REPO}/blob/main/examples/CLAUDE.md", archive.read("CLAUDE.md").decode())

    def test_links_fragments_references_images_and_verbatim_blocks(self):
        self.write("examples/a (1).svg", "x")
        self.write(".github/workflows/tests.yml", "x")
        self.write("README.md", "# A\n\n## **A**\n\n## A-1\n\n## A\n\n`request_id` &amp; B\n---\n")
        verbatim = ('<!-- [x](missing) -->\n`[x](missing)`\n    [x](missing)\n'
                    '````json\n{"x":"[x](bad)"}\n````\n~~~\n# X\n[x](bad)\n~~~\n'
                    '[x](https://example.invalid/a(b)?x=1&y=2#x) [x](mailto:a@example.invalid)\n')
        self.write("docs/usage.md", '# X\n\n' + verbatim +
                   '[x](#x) [a](../README.md#a-1-1 "title") [b](/README.md#a-2)\n'
                   '[t](../README.md#request_id--b) [u](../README.zh-CN.md#%E7%94%B2)\n'
                   '[p](../SECURITY.md) [s](%73ecurity.md) [d](../docs/)\n'
                   '[![a](<../examples/a (1).svg>)](../LICENSE)\n'
                   '[w](../.github/workflows/tests.yml?plain=1#L1-L2)\n'
                   '[x][R] [r][] [r]\n\n[r]:\n  <../README.md#a-1> "title"\n')
        page = wiki.wiki_pages()["Usage.md"].decode()
        self.assertIn(verbatim, page)
        self.assertIn(f'[x](#x) [a]({wiki.WIKI}Home#a-1-1 "title") [b]({wiki.WIKI}Home#a-2)', page)
        self.assertIn(f"[t]({wiki.WIKI}Home#request_id--b) [u]({wiki.WIKI}Home-zh-CN#%E7%94%B2)", page)
        self.assertIn(f"[p]({wiki.WIKI}Security-policy) [s]({wiki.WIKI}Security-model)", page)
        self.assertIn(f"[d]({wiki.REPO}/tree/main/docs)", page)
        self.assertIn(f"[![a](<{wiki.REPO}/blob/main/examples/a%20%281%29.svg>)]({wiki.REPO}/blob/main/LICENSE)", page)
        self.assertIn(f"[w]({wiki.REPO}/blob/main/.github/workflows/tests.yml?plain=1#L1-L2)", page)
        self.assertIn(f'[x][R] [r][] [r]\n\n[r]:\n  <{wiki.WIKI}Home#a-1> "title"', page)

    def test_source_commit_pins_only_generated_repository_links(self):
        self.write("examples/a (1).svg", "x")
        unchanged = (f"[Home]({wiki.WIKI}Home#a) [external](https://example.invalid/blob/main/file)\n"
                     f"```text\n[example]({wiki.REPO}/blob/main/LICENSE)\n```\n")
        self.write("docs/usage.md", "# X\n\n[d](../docs/) [f](<../examples/a (1).svg?plain=1#L1>)\n" + unchanged)
        output, _, result = wiki.build_archive(source_commit=self.commit)
        self.assertEqual(result, wiki.verify_archive(output, source_commit=self.commit))
        with zipfile.ZipFile(output) as archive:
            page = archive.read("Usage.md").decode()
            self.assertIn(f"[d]({wiki.REPO}/tree/{self.commit}/docs)", page)
            self.assertIn(f"[f](<{wiki.REPO}/blob/{self.commit}/examples/a%20%281%29.svg?plain=1#L1>)", page)
            self.assertIn(unchanged, page)
            for slug, source in (("CLAUDE", "examples/CLAUDE"),
                                 ("Pull-request-template", ".github/PULL_REQUEST_TEMPLATE")):
                for lang, suffix in (("", ".md"), ("-zh-CN", ".zh-CN.md")):
                    page = archive.read(f"{slug}{lang}.md").decode()
                    self.assertIn(f"]({wiki.REPO}/blob/{self.commit}/{source}{suffix})", page)
        for wrong in (None, "f" * 40):
            with self.subTest(commit=wrong), self.assertRaisesRegex(ValueError, "differs from source"):
                wiki.verify_archive(output, source_commit=wrong)

    def test_invalid_source_commit_rejected_on_build_and_verify(self):
        output, _, _ = wiki.build_archive()
        original = output.read_bytes()
        for invalid in ("", "main", "a" * 39, "a" * 41, "A" * 40, "g" * 40, self.commit + "\n",
                        "../main", self.commit + "/path", self.commit + ")(https://example.invalid"):
            with self.subTest(commit=invalid):
                with self.assertRaisesRegex(ValueError, "--source-commit"):
                    wiki.build_archive(output, source_commit=invalid)
                with self.assertRaisesRegex(ValueError, "--source-commit"):
                    wiki.verify_archive(output, source_commit=invalid)
        self.assertEqual(output.read_bytes(), original)

    def test_incomplete_pairs_and_bad_names_never_replace_an_archive(self):
        output = self.write("wiki.zip", "x")
        source = self.root / "docs/usage.zh-CN.md"
        source.unlink()
        with self.assertRaisesRegex(ValueError, "usage.zh-CN.md"):
            wiki.build_archive(output)
        for contents in (b"", b"\xff", b"## X", b"# A\n\n```"):
            source.write_bytes(contents)
            with self.assertRaises(ValueError):
                wiki.build_archive(output)
        source.write_bytes(b"# A\n")
        for slug in ("home", "aux", "../x", "a/b", "_Sidebar"):
            with patch.dict(wiki.PAGES, {"docs/usage.md": slug}), self.assertRaises(ValueError):
                wiki.build_archive(output)
        self.assertEqual(output.read_bytes(), b"x")
        self.assertFalse((self.root / "wiki.zip.sha256").exists())

    def test_rejects_broken_links_and_private_paths(self):
        self.write(".git/private", "x")
        for target in ("#absent", "../README.md#b", "../missing.md", "../examples/missing.json",
                       "../.git/private", "../../file", "%2E%2E/%2E%2E/file", "file:///tmp/a",
                       "C:/a", "http://localhost:4100", wiki.WIKI + "Missing", wiki.WIKI + "Home#b"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.write("docs/tools.md", f"# A\n\n[x]({target})\n")
                wiki.wiki_pages()
        self.write("docs/tools.md", "# A\n\n[x][undefined]\n")
        with self.assertRaisesRegex(ValueError, "Undefined"):
            wiki.wiki_pages()
        self.write("docs/tools.md", "# A\n\n[x](../README.md\n")
        with self.assertRaisesRegex(ValueError, "Malformed"):
            wiki.wiki_pages()

    def test_symlinks_are_not_sources(self):
        path = self.root / "docs/tools.md"
        path.unlink()
        try:
            path.symlink_to("usage.md")
        except OSError as exc:
            self.skipTest(str(exc))
        with self.assertRaisesRegex(ValueError, "symlink"):
            wiki.wiki_pages()

    def test_detects_damaged_headers_membership_and_stale_content(self):
        output, _, _ = wiki.build_archive()
        bad = self.root / "bad.zip"
        with zipfile.ZipFile(output) as archive:
            start_dir = archive.start_dir
            for damage in ("absent", "unsafe", "collision", "symlink", "date", "body"):
                with self.subTest(damage=damage), zipfile.ZipFile(bad, "w") as altered:
                    for original in archive.infolist():
                        info = copy.copy(original)
                        data = archive.read(original)
                        if info.filename == "Home.md":
                            if damage == "absent":
                                continue
                            if damage == "unsafe":
                                info.filename = "../x.md"
                            if damage == "collision":
                                info.filename = "home-zh-cn.md"
                            if damage == "symlink":
                                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                            if damage == "date":
                                info.date_time = (2025, 1, 1, 0, 0, 0)
                            if damage == "body":
                                data = b"?" + data[1:]
                        altered.writestr(info, data)
                with self.assertRaises(ValueError):
                    wiki.verify_archive(bad)
        original = output.read_bytes()
        for data in (b"x" + original, original + b"x", original[:10] + b"x" + original[11:]):
            bad.write_bytes(data)
            with self.assertRaises(ValueError):
                wiki.verify_archive(bad)
        # Move the directory and update its recorded offset, leaving all listed members intact.
        gap = b"unlisted"
        altered = bytearray(original)
        altered[start_dir:start_dir] = gap
        altered[-6:-2] = (start_dir + len(gap)).to_bytes(4, "little")
        bad.write_bytes(altered)
        with self.subTest(damage="gap before directory"), self.assertRaisesRegex(ValueError, "directory"):
            wiki.verify_archive(bad)
        # ZIP readers can ignore the end record's entry counts.
        altered = bytearray(original)
        altered[-14:-10] = bytes(4)
        bad.write_bytes(altered)
        with self.subTest(damage="entry counts"), self.assertRaisesRegex(ValueError, "trailer"):
            wiki.verify_archive(bad)
        bad.write_bytes(original[:-100])
        with self.assertRaises(zipfile.BadZipFile):
            wiki.verify_archive(bad)
        self.write("README.md", "# B\n")
        with self.assertRaisesRegex(ValueError, "differs from source"):
            wiki.verify_archive(output)

    def test_cli_in_a_source_tree_without_git_or_license(self):
        scripts = self.root / "scripts"
        scripts.mkdir()
        for name in ("build_source_zip.py", "build_wiki_zip.py"):
            shutil.copyfile(Path(wiki.__file__).with_name(name), scripts / name)
        self.write("README.md", "# A\n\n[x](LICENSE)\n")

        def run(*args):
            return subprocess.run([sys.executable, "-B", "scripts/build_wiki_zip.py", *args], cwd=self.root,
                                  capture_output=True, text=True, timeout=30)

        for args in ([], ["--verify"], ["--output", "wiki.zip"], ["--verify", "wiki.zip"],
                     ["--source-commit", self.commit], ["--verify", "--source-commit", self.commit]):
            process = run(*args)
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertIn("Verified 31 wiki files", process.stdout)
        mismatch = run("--verify")
        self.assertEqual(mismatch.returncode, 2)
        self.assertIn("differs from source", mismatch.stderr)
        for args in ([], ["--verify"]):
            process = run(*args, "--source-commit", "../main")
            self.assertEqual(process.returncode, 2)
            self.assertIn("--source-commit must be", process.stderr)


class WikiMigrationTest(unittest.TestCase):
    def test_checkout_exports_both_crosswalks_and_pins_preview_sources(self):
        # Exercise the real pages as well as the synthetic link and ZIP tests.
        commit = WikiZipTest.commit
        with tempfile.TemporaryDirectory() as folder:
            path, _, result = wiki.build_archive(Path(folder) / "wiki.zip", source_commit=commit)
            self.assertEqual(wiki.verify_archive(path, source_commit=commit), result)
            with zipfile.ZipFile(path) as archive:
                for lang, anchor in (("", "migrating-pinned-040-allowlists"), ("-zh-CN", "迁移固定的-040-允许列表")):
                    for title in ("Home", "Installation", "Tools", "Development"):
                        with self.subTest(language=lang, page=title):
                            body = archive.read(f"{title}{lang}.md").decode()
                            self.assertIn("`python scripts/migration_preview.py --config PATH`", body)
                            if title in ("Home", "Installation"):
                                self.assertIn(f"]({wiki.WIKI}Tools{lang}#{anchor})", body)
                            else:
                                for script in ("migration_preview.py", migration_preview.MANIFEST.name):
                                    self.assertIn(f"]({wiki.REPO}/blob/{commit}/scripts/{script})", body)


if __name__ == "__main__":
    unittest.main()
