"""Keep both language editions discoverable, executable and present in the source ZIP."""

import json
import re
import shlex
import tempfile
import tomllib
import unittest
import zipfile
from pathlib import Path

from scripts import build_source_zip, migration_preview
from tests.test_documentation_contract import CODE_SPAN, blank, documentation_paths, markdown, valid_launch_profiles

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ".github/PULL_REQUEST_TEMPLATE.md"
INSTRUCTIONS = "examples/CLAUDE.md"
REQUIRED = {
    TEMPLATE, INSTRUCTIONS, "README.md", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md",
    "docs/architecture.md", "docs/configuration.md", "docs/development.md", "docs/installation.md",
    "docs/limitations.md", "docs/security.md", "docs/tools.md", "docs/troubleshooting.md", "docs/usage.md",
}
HAN = re.compile(r"[\u3400-\u9fff]")
HEADING = re.compile(r"^ {0,3}(#{1,6})(?=[ \t]|$).*", re.M)


def localized(page):
    return page.removesuffix(".md") + ".zh-CN.md"


def documents():
    paths = set(documentation_paths(ROOT)) | set((ROOT / ".github").rglob("*.md"))
    return {p.relative_to(ROOT).as_posix() for p in paths if p.is_file() and p.suffix == ".md"}


def json_fields(obj):
    # Example prompts and replies are user-provided prose. Keep keys and all machine values.
    return {k: "..." if k in {"prompt", "text"} and isinstance(v, str) and v.strip() else v for k, v in obj.items()}


def example(language, body):
    if language == "json":
        return json.loads(body, object_hook=json_fields)
    if language == "toml":
        return tomllib.loads(body)
    if language in {"bash", "sh", "powershell"}:
        return [args for line in body.splitlines() if (args := shlex.split(line, comments=True, posix=False))]
    # Diagrams, free-form text and example requests can be localized.
    return bool(body.strip())


def examples(source):
    closing = None
    for line in source.splitlines():
        if closing is None:
            match = re.fullmatch(r" {0,3}(`{3,}|~{3,})([^\n]*)", line)
            if match:
                marker, info = match.groups()
                closing = re.compile(r" {0,3}" + marker[0] + "{" + str(len(marker)) + r",}[ \t]*")
                language, body = (info.split() or [""])[0].lower(), []
        elif closing.fullmatch(line):
            yield language, example(language, "\n".join(body))
            closing = None
        else:
            body.append(line)
    if closing:
        raise ValueError("Unclosed example fence")


def inline_identifiers(visible):
    literals = set()
    for span in CODE_SPAN.finditer(visible):
        literals.update(re.findall(r"\bcodex_[a-zA-Z0-9_]+\b", span[2]))
        if re.match(r"^(?:python3?|py -3|server\.py|claude mcp|codex|--tool-profile|--from-version|--candidate-wheel) ", span[2]):
            literals.add(span[2])
        if re.match(r"^(?:v0\.4-(?:full|core)$|scripts/migration[_-])", span[2]):
            literals.add(span[2])
        if span[2].startswith("{") and re.search(r'"(?:allowlist|selector)"\s*:', span[2]):
            literals.add(json.dumps(json.loads(span[2]), sort_keys=True))
    return literals


def outline(visible):
    prose = CODE_SPAN.sub(lambda m: blank(m[0]), visible)
    headings = [len(m) for m in HEADING.findall(prose)]
    tables = [len(re.findall(r"(?<!\\)\|", s)) for s in prose.splitlines() if s.startswith("|") and s.endswith("|")]
    checkboxes = re.findall(r"^\s*[-*+] \[([ xX])\] ", prose, re.M)
    return headings, tables, checkboxes


def prose_sections(visible):
    # The language switch, translated titles and literal code cannot stand in for a translated body.
    prose = CODE_SPAN.sub("", visible).replace("简体中文", "")
    return HEADING.split(prose)[::2]


class DocumentationPairsTest(unittest.TestCase):
    def test_every_markdown_page_has_a_peer_and_readme_defaults_to_english(self):
        pages = documents()
        english = {page for page in pages if not page.endswith(".zh-CN.md")}
        self.assertFalse(REQUIRED - english, sorted(REQUIRED - english))
        self.assertEqual(pages - english, {localized(p) for p in english})
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(project["readme"], "README.md")

    def test_page_structure_switches_and_examples(self):
        for page in sorted(REQUIRED):
            with self.subTest(page=page):
                peer = localized(page)
                self.assertTrue((ROOT / peer).is_file(), f"Missing {peer}")
                left, right = ((ROOT / name).read_text(encoding="utf-8") for name in (page, peer))
                en, cn = (markdown(text)[0] for text in (left, right))
                if page not in {TEMPLATE, INSTRUCTIONS}:
                    self.assertIn(f"English | [简体中文]({Path(peer).name})", en)
                    self.assertIn(f"[English]({Path(page).name}) | 简体中文", cn)
                if page == TEMPLATE:
                    comments = re.findall(r"<!--(.*?)-->", right, re.S)
                    self.assertEqual(len(comments), left.count("<!--"))
                    self.assertTrue(all(HAN.search(comment) for comment in comments))
                self.assertEqual(outline(en), outline(cn))
                for n, (src, dst) in enumerate(zip(prose_sections(en), prose_sections(cn))):
                    if re.search(r"\b[a-z]{2,} [a-z]{2,} [a-z]{2,}\b", src):
                        self.assertTrue(HAN.search(dst), f"Missing translated prose in section {n} of {peer}")
                self.assertEqual(inline_identifiers(en), inline_identifiers(cn))
                blocks = list(examples(left))
                self.assertEqual(blocks, list(examples(right)))
                for language, lines in blocks:
                    if language in {"bash", "sh", "powershell"}:
                        for command in lines:
                            if "call" in command or "serve" in command:
                                self.assertTrue(valid_launch_profiles(command), command)

    def test_source_zip_preserves_both_editions(self):
        pages = documents() | REQUIRED | {localized(page) for page in REQUIRED}
        # The documented offline preview also works from a source archive.
        pages.update(("scripts/migration_preview.py", "scripts/" + migration_preview.MANIFEST.name,
                      "tests/fixtures/audit-v0.4.0/migration.json"))
        pages.update(f"tests/fixtures/audit-v{version}/tools-list-{profile}.json"
                     for version, profiles in migration_preview.COUNTS.items() for profile in profiles)
        with tempfile.TemporaryDirectory() as tmp:
            archive, _, _ = build_source_zip.build_archive(Path(tmp) / "source.zip")
            with zipfile.ZipFile(archive) as source:
                expected = {build_source_zip.PREFIX + page for page in pages}
                missing = expected - set(source.namelist())
                self.assertFalse(missing, sorted(missing))
                self.assertNotIn(build_source_zip.PREFIX + "codex_local_mcp/legacy_catalog.py", source.namelist())
                for page in sorted(pages):
                    with self.subTest(page=page):
                        name = build_source_zip.PREFIX + page
                        self.assertEqual(source.read(name), (ROOT / page).read_bytes())

    def test_localized_root_files_use_an_explicit_allowlist(self):
        for page in ("CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md"):
            self.assertTrue(build_source_zip.public_source(Path(localized(page))))
        for path in ("private.zh-CN.md", ".env.zh-CN.md", "docs/.aws/private.zh-CN.md"):
            self.assertFalse(build_source_zip.public_source(Path(path)))

    def test_example_comparison_keeps_commands_and_identifiers_but_allows_localized_prose(self):
        command = "python3 server.py stop"
        self.assertEqual(example("bash", command), example("bash", "# a\n" + command + "  # b"))
        self.assertNotEqual(example("bash", command), example("bash", command + " --config FILE"))
        payload = '{"task_id":"TASK","prompt":"A","response":{"text":"B"}}'
        other = payload.replace('"A"', '"C"').replace('"B"', '"D"')
        self.assertEqual(example("json", payload), example("json", other))
        self.assertNotEqual(example("json", payload), example("json", other.replace("TASK", "TURN")))
        self.assertNotEqual(inline_identifiers("`codex_get`"), inline_identifiers("`codex_start`"))
        self.assertNotEqual(inline_identifiers("`--tool-profile full`"), inline_identifiers("`--tool-profile v0.4-full`"))
        config = '`{"name":"codex_send","selector":{"mode":"steer"}}`'
        self.assertNotEqual(inline_identifiers(config), inline_identifiers(config.replace("steer", "delegate")))
        self.assertNotEqual(outline("## X\n| A | B |"), outline("## X\n| A |"))
