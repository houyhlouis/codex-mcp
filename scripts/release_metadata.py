"""Offline comparison of the checkout, published releases and their public guides."""

import re
from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class Release:
    version: str
    published: str
    commit: str

    @property
    def tag(self):
        return "v" + self.version


# Keep the audit and upgrade sources fixed. Advance only LATEST and PREVIOUS
# after publication. Dating a changelog does not publish a tag or release.
BASE = Release("0.3.0", "2026-11-29", "620a44e70ed50b1d7b6054f76a51e8fab21f5bc2")
RELEASE = Release("0.4.0", "2026-12-20", "55498873463dc6eb97123da183c8c443ac9b612a")
PREVIOUS = RELEASE
LATEST = Release("0.5.0", "2026-12-27", "b8c5ae97be146649605d107f898bb7dc01de24ae")
REPOSITORY = "https://github.com/houyhlouis/codex-mcp"
EDITIONS = (".md", ".zh-CN.md")
DRAFT = re.compile(r"\b(?:unreleased|candidate|draft)\b|未发布|候选|草稿", re.I)
VERSION = re.compile(r"(?<![\d.])\d+\.\d+\.\d+(?!\d|\.\d)")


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


def check_final_guide(path, version, paragraphs):
    """Check instructions throughout the guide, including upgrades and version examples."""
    for paragraph in paragraphs:
        # Keep dated validation rows as evidence of what was true at the time.
        lines = [line for line in paragraph.splitlines()
                 if not re.match(r"^\s*\|\s*\d{4}-\d\d-\d\d\s*[(（]", line)]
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
        expected = list(dict.fromkeys((version, LATEST.version, PREVIOUS.version)))
        if list(sections)[:len(expected)] != expected:
            raise ValueError(f"{path}: incorrect release order")
        status, body = sections[version]
        if version != LATEST.version and status is None:
            raise ValueError(f"{path}: expected unreleased status or a finalization date for {version}")
        # The lead describes this checkout. Later entries can retain evidence
        # recorded while a stage or an earlier release was still a candidate.
        check_status(path, status, re.split(r"(?m)^###\s+", body, maxsplit=1)[0])
        for release in (LATEST, PREVIOUS):
            status, body = sections[release.version]
            publication = [line for line in body.splitlines()
                           if all(item in line for item in (release.tag, release.published, release.commit))]
            if (status == "unreleased" or len(publication) != 1
                    or re.search(r"unreleased|not (?:yet )?published|未发布", publication[0], re.I)):
                raise ValueError(f"{path}: inconsistent publication record for {release.tag}")
    return headings[0][1]


def check_installation(path, suffix, version, status):
    text = path.read_text(encoding="utf-8")
    tag = LATEST.tag
    release = f"{REPOSITORY}/releases/tag/{tag}"
    pinned = f"{REPOSITORY}/blob/{tag}/README{suffix}"
    # Check every occurrence, including secondary download and update links.
    links = re.findall(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)", text)
    targets = {url for _, url in links}
    if release not in targets or (version != LATEST.version and pinned not in targets):
        raise ValueError(f"{path}: missing {tag} release page or pinned README")
    for label, url in links:
        if "/releases/tag/v" in url or "/blob/v" in url or re.search(r"v\d+\.\d+\.\d+", label):
            if url not in {release, pinned} or re.findall(r"v\d+\.\d+\.\d+", label) != [tag]:
                raise ValueError(f"{path}: stale release reference {label!r} -> {url}")

    paragraphs = re.split(r"\n\s*\n", text)
    summary = [p.replace("`", "") for p in paragraphs if re.search(r"latest|最新", p, re.I)
               and all(item in p for item in (release, LATEST.commit, LATEST.published))]
    if len(summary) != 1:
        raise ValueError(f"{path}: missing current version or latest publication record")
    # A warning quoting obsolete text from a prior tagged README is historical.
    sentences = re.split(r"。|(?<=\.)\s+", summary[0])
    current = [s for s in sentences if version in VERSION.findall(s)]
    if not current:
        raise ValueError(f"{path}: missing current version {version}")
    if status == "unreleased":
        check_status(path, status, " ".join(current))
    else:
        check_final_guide(path, version, paragraphs)
    reports = [p for p in paragraphs if re.search(r"codex-local-mcp \d", p)]
    expected = sorted({LATEST.version, version})
    if not any("--version" in p for p in reports):
        raise ValueError(f"{path}: missing --version output")
    for report in reports:
        output = re.findall(r"`codex-local-mcp (\d+\.\d+\.\d+)`", report)
        labels = re.findall(r"`v?(\d+\.\d+\.\d+)`", report)
        if sorted(output) != expected or ("--version" in report and labels != output):
            raise ValueError(f"{path}: incorrect --version output")
    checkouts = set(re.findall(r"git checkout --detach ([^\s`]+)", text))
    required = {"TAG_OR_REVIEWED_SHA"}
    if version != LATEST.version:
        required.add("REVIEWED_COMMIT_SHA")
    if "GitHub Desktop" in text:
        required.add(tag)
    if (f"git clone --branch {tag} {REPOSITORY}.git" not in text
            or set(re.findall(r"--branch\s+([\w.-]+)", text)) != {tag}
            or "git fetch --tags" not in text
            or not required <= checkouts <= {"TAG_OR_REVIEWED_SHA", "REVIEWED_COMMIT_SHA", tag}):
        raise ValueError(f"{path}: incorrect clone or detached checkout instructions")


def check_guides(root, version, status):
    for suffix in EDITIONS:
        for page in ("README", "docs/installation"):
            check_installation(root / (page + suffix), suffix, version, status)


def require_finalized(root, version):
    """Reject drafts at release-tag verification, while allowing candidate builds."""
    status = check_changelogs(root, version, finalized=True)
    check_guides(root, version, status)
