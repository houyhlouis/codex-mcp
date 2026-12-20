#!/usr/bin/env python3
"""Build or verify the bilingual GitHub wiki from the repository's Markdown."""

import argparse
import hashlib
import html
import posixpath
import re
import stat
import struct
import sys
import tempfile
import tomllib
import unicodedata
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))
from scripts.build_source_zip import MAX_FILE, TREES, portable_name, public_source

REPO = "https://github.com/houyhlouis/codex-mcp"
DEFAULT_SOURCE_REF = "main"
WIKI = REPO + "/wiki/"
TEMPLATE = ".github/PULL_REQUEST_TEMPLATE.md"
# The allowlist also defines the reading order in the sidebar.
PAGES = {
    "README.md": "Home",
    "docs/installation.md": "Installation",
    "docs/configuration.md": "Configuration",
    "docs/usage.md": "Usage",
    "docs/tools.md": "Tools",
    "docs/troubleshooting.md": "Troubleshooting",
    "docs/security.md": "Security-model",
    "docs/limitations.md": "Limitations",
    "examples/CLAUDE.md": "CLAUDE",
    "docs/architecture.md": "Architecture",
    "docs/development.md": "Development",
    "CONTRIBUTING.md": "Contributing",
    TEMPLATE: "Pull-request-template",
    "SECURITY.md": "Security-policy",
    "CHANGELOG.md": "Changelog",
}
LANGUAGES = ("English", "简体中文")
PR_TITLES = ("Pull request template", "拉取请求模板")
CODE = re.compile(r"(?<!`)(`+)(?!`)([\s\S]*?)(?<!`)\1(?!`)")
H1 = re.compile(r"^ {0,3}#[ \t]+(.+)$", re.M)
LINK_END = re.compile(r"""(?:\s+(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^)\\])*\)))?\s*\)""")


def blank(match):
    return re.sub(r"[^\n]", " ", match[0])


def visible_markdown(source):
    """Mask non-rendered blocks at their original offsets."""
    lines, fence = [], None
    for line in source.splitlines(keepends=True):
        opening = re.match(r" {0,3}(`{3,}|~{3,})", line)
        if fence:
            if fence.fullmatch(line):
                fence = None
        elif opening:
            marker = opening[1]
            fence = re.compile(r" {0,3}" + marker + marker[0] + r"*[ \t]*\n?")
        elif not line.startswith(("    ", "\t")):
            lines.append(line)
            continue
        lines.append(re.sub(r"[^\n]", " ", line))
    if fence:
        raise ValueError("Unclosed Markdown code fence")
    return re.sub(r"<!--.*?-->", blank, "".join(lines), flags=re.S)


def plain_text(title):
    title = re.sub(r"!?\[([^]]*)\]\([^\n]*?\)", r"\1", title)
    title = CODE.sub(r"\2", title)
    title = re.sub(r"</?[A-Za-z][A-Za-z0-9]*(?:\s[^<>]*)?/?>", "", title)
    title = re.sub(r"(?<!\w)(\*{1,3}|_{1,3})(?=\S)(.+?)\1", r"\2", title)
    return html.unescape(re.sub(r"\\([^\w\s])", r"\1", title))


def heading_anchors(visible):
    """Match the GitHub heading rules in tests/test_documentation_contract.py."""
    used, counts, previous = set(), {}, ""
    for line in visible.splitlines():
        match = re.match(r" {0,3}#{1,6}[ \t]+(.+)", line)
        if match:
            title = re.sub(r"[ \t]+#+[ \t]*$", "", match[1]).strip()
        elif previous and re.fullmatch(r" {0,3}(?:=+|-+)[ \t]*", line):
            title = previous
        else:
            if not line.strip() or re.match(r" {0,3}(?:>|[-+*] |\d+[.)] |\[[^]]+\]:|[-*_]{3})", line):
                previous = ""
            else:
                previous = (previous + " " + line.strip()).strip()
            continue
        previous = ""
        base = "".join(c for c in plain_text(title).lower()
                       if c in "-_" or c.isspace() or unicodedata.category(c)[0] in "LNM")
        base = slug = re.sub(r"\s", "-", base)
        while slug in used:
            counts[base] = counts.get(base, 0) + 1
            slug = f"{base}-{counts[base]}"
        used.add(slug)
    return used


def destinations(visible):
    """Yield only URL spans, including both targets in a linked image."""
    text = CODE.sub(blank, visible)
    stack, defined, used = [], set(), set()
    skip = 0
    for token in re.finditer(r"\\.|[\[\]]", text):
        if token.start() < skip:
            continue
        if token[0] == "[":
            stack.append(token.start())
            continue
        if token[0] != "]" or not stack:
            continue
        left, right = stack.pop(), token.end()
        tail = text[right:right + 1]
        if tail == "[":
            ref = re.match(r"\[([^]\n]*)\]", text[right:])
            if ref:
                used.add(" ".join((ref[1] or text[left + 1:right - 1]).split()).casefold())
            continue
        if tail == ":" and re.fullmatch(r" {0,3}", text[text.rfind("\n", 0, left) + 1:left]):
            defined.add(" ".join(text[left + 1:right - 1].split()).casefold())
        elif tail != "(":
            continue
        start = right + 1
        while start < len(text) and text[start].isspace():
            start += 1
        if text[start:start + 1] == "<":
            start += 1
            end = text.find(">", start)
            if end < 0:
                raise ValueError("Unclosed Markdown link destination")
            skip = end + 1
        else:
            end, depth = start, 0
            while end < len(text):
                char = text[end]
                if char.isspace() or (char == ")" and depth == 0):
                    break
                if char == "\\":
                    end += 1
                elif char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                end += 1
            skip = end
        if tail == "(":
            closing = LINK_END.match(text, skip)
            if not closing:
                raise ValueError(f"Malformed Markdown link: {text[left:left + 80]}")
            skip = closing.end()
        yield start, end
    if used - defined:
        raise ValueError(f"Undefined Markdown references: {sorted(used - defined)}")


def repository_path(name):
    portable_name(name)
    relative = PurePosixPath(name)
    path = ROOT
    for part in relative.parts:
        path /= part
        if path.is_symlink():
            raise ValueError(f"Refusing a symlink: {name}")
    return path


def rewrite_url(raw, source, slugs, anchors, source_ref=DEFAULT_SOURCE_REF):
    target = html.unescape(re.sub(r"\\([^\w\s])", r"\1", raw))
    parsed = urlsplit(target)
    path = unquote(parsed.path, errors="strict")
    if ("\\" in path or parsed.scheme in {"file", "javascript"} or len(parsed.scheme) == 1
            or parsed.hostname in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}):
        raise ValueError(f"Unsafe link in {source}: {raw}")
    if target.startswith(WIKI):
        slug = unquote(target[len(WIKI):].split("#")[0].split("?")[0])
        if slug not in anchors:
            raise ValueError(f"Unknown wiki page in {source}: {slug}")
        result = raw
    elif parsed.scheme or parsed.netloc:
        return raw
    else:
        if not path:
            name = source
        elif path.startswith("/"):
            name = posixpath.normpath(path[1:])
        else:
            name = posixpath.normpath(posixpath.join(posixpath.dirname(source), path))
        suffix = ("?" + parsed.query if parsed.query else "") + ("#" + parsed.fragment if parsed.fragment else "")
        if name not in slugs:
            if name != "LICENSE" and name not in TREES and not public_source(PurePosixPath(name)):
                raise ValueError(f"Not a public repository path: {name}")
            file = repository_path(name)
            if (name.lower().endswith((".md", ".markdown"))
                    or not (file.is_file() or file.is_dir() or name == "LICENSE")):
                raise ValueError(f"Unknown link target in {source}: {name}")
            kind = "tree" if file.is_dir() else "blob"
            return f"{REPO}/{kind}/{source_ref}/{quote(name)}{suffix}"
        slug = slugs[name]
        result = raw if raw.startswith("#") else WIKI + slug + suffix
    if parsed.fragment and unquote(parsed.fragment, errors="strict") not in anchors[slug]:
        raise ValueError(f"Missing heading in {source}: {raw}")
    return result


def render_page(pair, lang, sources, slugs, anchors, source_ref=DEFAULT_SOURCE_REF):
    name, other = pair[lang], pair[1 - lang]
    source, visible = sources[name]
    parts, last = [], 0
    for start, end in destinations(visible):
        parts.append(source[last:start])
        parts.append(rewrite_url(source[start:end], name, slugs, anchors, source_ref))
        last = end
    page = "".join(parts) + source[last:]
    visible = visible_markdown(page)
    title_end = H1.search(visible).end()
    alternate = WIKI + slugs[other]
    first_paragraph = visible[title_end:].lstrip().split("\n\n", 1)[0]
    if f"]({alternate})" in CODE.sub(blank, first_paragraph):
        return page
    labels = list(LANGUAGES)
    labels[1 - lang] = f"[{labels[1 - lang]}]({alternate})"
    switch = " | ".join(labels)
    if pair[0] in {TEMPLATE, "examples/CLAUDE.md"}:
        switch += f" · [`{PurePosixPath(name).name}`]({REPO}/blob/{source_ref}/{quote(name)})"
    return page[:title_end] + "\n\n" + switch + page[title_end:]


def wiki_pages(source_commit=None):
    if source_commit is not None and not re.fullmatch(r"[0-9a-f]{40}", source_commit):
        raise ValueError("--source-commit must be 40 lowercase hexadecimal characters")
    source_ref = source_commit or DEFAULT_SOURCE_REF
    pairs = [(name, name[:-3] + ".zh-CN.md") for name in PAGES]
    slugs = {name: PAGES[pair[0]] + ("-zh-CN" if lang else "")
             for pair in pairs for lang, name in enumerate(pair)}
    if len({slug.casefold() for slug in slugs.values()}) != len(pairs) * 2:
        raise ValueError("Duplicate wiki page name")
    sources, titles, anchors = {}, {}, {}
    for name, slug in slugs.items():
        portable_name(slug + ".md")
        if not re.fullmatch(r"[A-Za-z0-9-]+", slug):
            raise ValueError(f"Unsafe wiki page name: {slug}")
        file = repository_path(name)
        if not file.is_file() or file.stat().st_size > MAX_FILE:
            raise ValueError(f"Missing or oversized wiki source: {name}")
        text = file.read_text(encoding="utf-8")
        if not text.strip():
            raise ValueError(f"Empty wiki source: {name}")
        visible = visible_markdown(text)
        if name.replace(".zh-CN.md", ".md") == TEMPLATE and not H1.search(visible):
            title = PR_TITLES[1] if name.endswith(".zh-CN.md") else PR_TITLES[0]
            text = f"# {title}\n\n{text}"
            visible = visible_markdown(text)
        sources[name] = text, visible
        heading = H1.search(visible)
        if not heading or not heading[1].strip():
            raise ValueError(f"Missing page title: {name}")
        titles[name] = plain_text(heading[1]).strip()
        anchors[slug] = heading_anchors(visible)

    pages, sidebar = {}, []
    for lang, language in enumerate(LANGUAGES):
        links = []
        for pair in pairs:
            name = pair[lang]
            slug = slugs[name]
            page = render_page(pair, lang, sources, slugs, anchors, source_ref)
            pages[slug + ".md"] = page.encode("utf-8")
            title = titles[name].replace("[", "\\[").replace("]", "\\]")
            if pair[0] == "README.md":
                links.append(f"**[{title} · {language}]({WIKI}{slug})**\n")
            else:
                links.append(f"- [{title}]({WIKI}{slug})")
        sidebar.append("\n".join(links))
    pages["_Sidebar.md"] = ("\n\n---\n\n".join(sidebar) + "\n").encode("utf-8")
    return pages


def default_output():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    if not re.fullmatch(r"[A-Za-z0-9.+_-]+", version):
        raise ValueError("Invalid project version")
    return ROOT / "dist" / f"codex-mcp-{version}-wiki.zip"


def verify_archive(path, source_commit=None):
    expected = wiki_pages(source_commit)
    with Path(path).open("rb") as stream, zipfile.ZipFile(stream) as archive:
        # Each directory entry has a 46-byte header, an ASCII name and no extras or comments.
        count = len(expected)
        directory_size = sum(46 + len(name) for name in expected)
        trailer = struct.Struct("<4s4H2IH")
        end_record = (b"PK\x05\x06", 0, 0, count, count, directory_size, archive.start_dir, 0)
        if (archive.comment or stream.seek(-trailer.size, 2) != archive.start_dir + directory_size
                or trailer.unpack(stream.read(trailer.size)) != end_record):
            raise ValueError("Unexpected wiki ZIP trailer")
        if archive.namelist() != sorted(expected):
            raise ValueError("Unexpected wiki ZIP membership or order")
        offset = 0
        for info in archive.infolist():
            name = info.filename
            header = info.FileHeader()
            stream.seek(offset)
            if (info.orig_filename != name or info.external_attr != (stat.S_IFREG | 0o644) << 16
                    or info.header_offset != offset or stream.read(len(header)) != header
                    or info.create_system != 3 or info.compress_type != zipfile.ZIP_DEFLATED
                    or info.date_time != (1980, 1, 1, 0, 0, 0) or info.extra or info.comment or info.flag_bits):
                raise ValueError(f"Unexpected ZIP header: {name}")
            offset += len(header) + info.compress_size
            if info.file_size != len(expected[name]) or archive.read(info) != expected[name]:
                raise ValueError(f"Wiki page differs from source: {name}")
        if offset != archive.start_dir:
            raise ValueError("Unexpected data before the wiki ZIP central directory")
        stream.seek(0)
        return {"wiki_files": len(expected), "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}


def build_archive(output=None, source_commit=None):
    pages = wiki_pages(source_commit)
    output = Path(output).expanduser().absolute() if output else default_output()
    if output.suffix.lower() != ".zip":
        raise ValueError("Expected a .zip output filename")
    output.parent.mkdir(parents=True, exist_ok=True)
    checksum = output.with_name(output.name + ".sha256")
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        temp = Path(directory) / output.name
        with zipfile.ZipFile(temp, "w") as archive:
            for name, data in sorted(pages.items()):
                info = zipfile.ZipInfo(name)
                info.create_system = 3
                info.external_attr = (stat.S_IFREG | 0o644) << 16
                archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        result = verify_archive(temp, source_commit)
        sidecar = temp.with_name(checksum.name)
        sidecar.write_text(f"{result['sha256']}  {output.name}\n", encoding="utf-8", newline="\n")
        temp.replace(output)
        sidecar.replace(checksum)
    return output, checksum, result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--output", type=Path, help="Write the wiki ZIP and SHA-256 checksum")
    group.add_argument("--verify", type=Path, nargs="?", const=True, metavar="ZIP",
                       help="Compare the wiki ZIP with the current source documents")
    parser.add_argument("--source-commit", metavar="SHA",
                        help="Pin generated repository links to a 40-character lowercase commit SHA "
                             f"(default: {DEFAULT_SOURCE_REF})")
    args = parser.parse_args()
    try:
        if args.verify:
            result = verify_archive(default_output() if args.verify is True else args.verify, args.source_commit)
        else:
            output, checksum, result = build_archive(args.output, args.source_commit)
            print(f"ZIP: {output}\nChecksum: {checksum}")
        print(f"Verified {result['wiki_files']} wiki files\nSHA256 {result['sha256']}")
    except (OSError, ValueError, zipfile.BadZipFile, zlib.error) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
