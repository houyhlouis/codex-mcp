"""Generate or verify the current guide sections offline. Never publish or edit history."""

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from scripts.release_status import (BASE, BRIDGE, EDITIONS, END, PAGES, RELEASE, REPOSITORY, START,
                                    Release, expect, load_status, pending_glama, render, replace_block, unique_fields,
                                    validate_glama)
from scripts.build_wiki_zip import visible_markdown

DRAFT = re.compile(r"\b(?:unreleased|candidate|draft)\b|未发布|候选|草稿", re.I)
VERSION = re.compile(r"(?<![\d.])\d+\.\d+\.\d+(?!\d|\.\d)")
DATED_ROW = re.compile(r"^\s*\|\s*\d{4}-\d\d-\d\d\s*[(（]")


def changelog(path):
    """Map each release to its heading status/date and its own section body."""
    sections = {}
    text = path.read_text(encoding="utf-8")
    for part in re.split(r"(?m)^##[ \t]+", text)[1:]:
        title, _, body = part.partition("\n")
        match = re.fullmatch(
            r"(?:\[v?(\d+\.\d+\.\d+)\]|v?(\d+\.\d+\.\d+))"
            r"\s*(?:(\(unreleased\)|（未发布）)|[-–—]\s*(\d{4}-\d\d-\d\d))?", title.strip(), re.I)
        if not match:
            raise ValueError(f"{path}: invalid release heading {title!r}")
        version = match[1] or match[2]
        if version in sections:
            raise ValueError(f"{path}: duplicate entry for {version}")
        status = "unreleased" if match[3] else date.fromisoformat(match[4]) if match[4] else None
        sections[version] = (status, body)
    return sections


def check_status(path, status, text):
    if status == "unreleased":
        if not re.search(r"\bunreleased\b|未发布", text, re.I):
            raise ValueError(f"{path}: missing unreleased status")
    elif DRAFT.search(text):
        raise ValueError(f"{path}: stale draft status on a finalized version")


def check_current_claims(path, version, latest, text):
    """Keep dated history while refusing a second, competing current claim."""
    subject = rf"(?<!\d)v?{re.escape(version)}(?!\d)"
    published = re.compile(
        rf"(?:\bpublished|\breleased|已发布的?)\s*(?:version|版本)?\s*{subject}"
        rf"|{subject}\s*(?:(?:was |is |has been )?(?:published|released)\b|已(?:正式)?发布)", re.I)
    duplicate = re.compile(r"\blatest (?:(?:published|inspected|GitHub|Glama) )*(?:release|catalog)\b"
                           r"|最新(?:正式发布的|发布的|完成检查的|的)?\s*(?:GitHub|Glama|发布版)", re.I)
    for row in text.splitlines():
        if DATED_ROW.match(row):
            continue
        line = row.replace("`", "").replace("**", "")
        if duplicate.search(line) and VERSION.search(line):
            raise ValueError(f"{path}: competing current release or inspection claim")
        # An explicit non-claim in a dated measurement is not a publication.
        line = re.sub(r"(?:不|未)声称\s*" + subject + r"\s*已发布", "", line)
        if latest.version != version and published.search(line):
            raise ValueError(f"{path}: publication claim without a matching release for {version}")
        for sentence in re.split(r"。|[;；]|(?<=\.)\s+", line):
            if (re.search(subject, sentence) and re.search(r"Glama|TDQS", sentence, re.I)
                    and re.search(r"\b(?:achieved|passed|scored|is verified|was verified)\b"
                                  r"|已(?:达成|达标|通过|验证|认证)|评级为", sentence, re.I)):
                raise ValueError(f"{path}: unsupported public score or TDQS claim for {version}")


def check_final_guide(path, version, paragraphs):
    """Check instructions throughout the guide, including upgrades and version examples."""
    for paragraph in paragraphs:
        # Keep dated validation rows as evidence of what was true at the time.
        lines = [line for line in paragraph.splitlines() if not DATED_ROW.match(line)]
        prose = " ".join(lines).replace("`", "")
        for sentence in re.split(r"。|[;；]|(?<=\.)\s+", prose):
            versions = list(VERSION.finditer(sentence))
            if not any(item[0] == version for item in versions):
                continue
            # A migration sentence can describe two versions. Associate each
            # status with the nearest version, ignoring an older draft label.
            for label in DRAFT.finditer(sentence):
                def distance(item):
                    return max(label.start() - item.end(), item.start() - label.end())
                if min(versions, key=distance)[0] == version:
                    raise ValueError(f"{path}: stale draft status for {version}: {sentence.strip()}")


def check_changelogs(root, version, *, history=True, finalized=False):
    headings = None
    for suffix in EDITIONS:
        path = root / ("CHANGELOG" + suffix)
        # The version-only helper also accepts a minimal project and changelog.
        if not history and headings is not None and not path.exists():
            break
        sections = changelog(path)
        current = [(key, value[0]) for key, value in sections.items()]
        if not current or current[0][0] != version or (headings is not None and headings != current):
            raise ValueError(f"{path}: changelog versions, statuses and dates must agree with the package and peer")
        headings = current
        if finalized and not isinstance(current[0][1], date):
            raise ValueError(f"{path}: missing finalization date for {version}")
        if not history:
            continue
        if suffix == EDITIONS[0]:
            releases, _ = load_status(root, version, current[0][1])
        expected = list(dict.fromkeys((version, *(r.version for r in releases))))
        if list(sections)[:len(expected)] != expected:
            raise ValueError(f"{path}: incorrect release order")
        status, body = sections[version]
        if version != releases[0].version and status is None:
            raise ValueError(f"{path}: expected unreleased status or a finalization date for {version}")
        # The lead describes this checkout. Later entries can retain evidence
        # recorded while a stage or an earlier release was still a candidate.
        check_status(path, status, re.split(r"(?m)^###\s+", body, maxsplit=1)[0])
        check_current_claims(path, version, releases[0], body)
        for release in releases:
            status, body = sections[release.version]
            publication = [line for line in body.splitlines()
                           if all(item in line for item in (release.tag, release.published, release.commit))]
            if (status == "unreleased" or len(publication) != 1
                    or re.search(r"unreleased|not (?:yet )?published|未发布", publication[0], re.I)):
                raise ValueError(f"{path}: inconsistent publication record for {release.tag}")
    return headings[0][1]


def command_examples(text):
    """Recognize only documented invocations. Preserve literal JSON and stdin."""
    syntax = {
        "bash": r"python3 server\.py call (?P<name>codex_\w+) --args '(?P<body>[^'\n]+)'",
        "powershell": r"'(?P<body>[^'\n]+)' \| py -3 server\.py call (?P<name>codex_\w+) --args -",
    }
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    for block in re.finditer(r"(?ms)^ {0,3}```([^\n]*)\n(.*?)^ {0,3}```[ \t]*$", text):
        language, source = block.groups()
        if not re.search(r"server\.py\s+call\b", source):
            continue
        if language not in syntax:
            raise ValueError(f"Unknown platform for the call command: {language!r}")
        call = re.fullmatch(syntax[language], source.strip())
        if not call or call["name"] not in ("codex_options", "codex_events"):
            raise ValueError(f"Unexpected {language} call syntax: {source}")
        heading = text[:block.start()].rstrip().split("\n")[-1]
        yield language, heading, call["name"], call["body"]


def check_model_commands(path, text, version, latest):
    seen = []
    for language, heading, name, raw in command_examples(text):
        platform = "Windows PowerShell" if language == "powershell" else "macOS / Linux"
        labels = re.findall(r"`(v?\d+\.\d+\.\d+)`", heading)
        released = bool(re.match(r"(?:\*\*)?(?:Released|已发布的)\s+", heading))
        expected = latest.tag if released else version
        if (labels != [expected] or VERSION.findall(heading) != [expected.removeprefix("v")]
                or platform not in heading or (not released and "`full`" not in heading)):
            raise ValueError(f"{path}: incorrect release or platform label: {heading}")
        if name != "codex_options":
            raise ValueError(f"{path}: unexpected command for {expected}")
        expect(json.loads(raw, object_pairs_hook=unique_fields), {"kind": "models", "limit": 3}, "model command")
        seen.append((language, expected.removeprefix("v"), released))
    required = [(language, v, v == latest.version)
                for language in ("bash", "powershell") for v in {version, latest.version}]
    if sorted(seen) != sorted(required):
        raise ValueError(f"{path}: missing or duplicate model-list example for the named release or checkout")


def check_installation(path, suffix, version, latest, text):
    tag = latest.tag
    release = f"{REPOSITORY}/releases/tag/{tag}"
    pinned = f"{REPOSITORY}/blob/{tag}/README{suffix}"
    # Check every occurrence, including secondary download and update links.
    links = re.findall(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)", text)
    targets = {url for _, url in links}
    if release not in targets or (version != latest.version and pinned not in targets):
        raise ValueError(f"{path}: missing {tag} release page or pinned README")
    for label, url in links:
        if "/releases/tag/v" in url or "/blob/v" in url or re.search(r"v\d+\.\d+\.\d+", label):
            if url not in {release, pinned} or re.findall(r"v\d+\.\d+\.\d+", label) != [tag]:
                raise ValueError(f"{path}: stale release reference {label!r} -> {url}")

    paragraphs = re.split(r"\n\s*\n", text)
    reports = [p for p in paragraphs if re.search(r"codex-local-mcp\s+v?\d", p)]
    expected = sorted({latest.version, version})
    if not any("--version" in p for p in reports):
        raise ValueError(f"{path}: missing --version output")
    for report in reports:
        output = re.findall(r"`codex-local-mcp (\d+\.\d+\.\d+)`", report)
        labels = re.findall(r"`v?(\d+\.\d+\.\d+)`", report)
        if sorted(output) != expected or labels != output:
            raise ValueError(f"{path}: incorrect --version output")
    checkouts = set(re.findall(r"git checkout --detach ([^\s`]+)", text))
    required = {"TAG_OR_REVIEWED_SHA"}
    if version != latest.version:
        required.add("REVIEWED_COMMIT_SHA")
    if "GitHub Desktop" in text:
        required.add(tag)
    if (f"git clone --branch {tag} {REPOSITORY}.git" not in text
            or set(re.findall(r"--branch\s+([\w.-]+)", text)) != {tag}
            or "git fetch --tags" not in text
            or not required <= checkouts <= {"TAG_OR_REVIEWED_SHA", "REVIEWED_COMMIT_SHA", tag}):
        raise ValueError(f"{path}: incorrect clone or detached checkout instructions")


def check_guides(root, version, status, *, write=False):
    releases, data = load_status(root, version, status)
    latest = releases[0]
    changes = {}
    for suffix in EDITIONS:
        rendered = render(root, suffix, latest, data)
        for page in PAGES:
            path = root / (page + suffix)
            if path.is_symlink() or path.parent.is_symlink():
                raise ValueError(f"{path}: refusing a linked guide")
            source = path.read_bytes().decode("utf-8")
            updated = replace_block(path, source, rendered)
            text = updated.replace("\r\n", "\n")
            if rendered not in visible_markdown(text):
                raise ValueError(f"{path}: release status must be visible")
            check_current_claims(path, version, latest, text.partition(START)[0] + text.partition(END)[2])
            if page in ("README", "docs/installation"):
                check_installation(path, suffix, version, latest, text)
            if page == "docs/installation":
                check_model_commands(path, text, version, latest)
            if status != "unreleased":
                checked = text if write else source.replace("\r\n", "\n")
                check_final_guide(path, version, checked.split("\n\n"))
            if source != updated:
                changes[path] = updated
    if changes and not write:
        raise ValueError("Stale current release status in " + ", ".join(str(p) for p in changes))
    # Only write after validating both languages and every target.
    for path, text in changes.items():
        path.write_bytes(text.encode("utf-8"))


def require_finalized(root, version):
    """Reject drafts at release-tag verification, while allowing candidate builds."""
    status = check_changelogs(root, version, finalized=True)
    check_guides(root, version, status)


def main(argv=None):
    from scripts.release_check import release_version

    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true", help="Verify all status sections and release instructions")
    action.add_argument("--write", action="store_true", help="Regenerate only the marked current sections")
    args = parser.parse_args(argv)
    try:
        version = release_version(ROOT)
        status = check_changelogs(ROOT, version)
        check_guides(ROOT, version, status, write=args.write)
    except (OSError, ValueError) as exc:
        print(f"FAIL release metadata: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
