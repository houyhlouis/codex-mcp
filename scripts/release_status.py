"""Offline release facts and publication records used by both guide editions."""

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from string import Formatter

REPOSITORY = "https://github.com/houyhlouis/codex-mcp"
API = "https://api.github.com/repos/houyhlouis/codex-mcp"
EDITIONS = (".md", ".zh-CN.md")
PAGES = ("README", "docs/installation", "docs/tools", "docs/development")
STATUS = "scripts/release_status.json"
START = "<!-- release-status:start -->"
END = "<!-- release-status:end -->"


@dataclass(frozen=True)
class Release:
    version: str
    published: str
    commit: str

    @property
    def tag(self):
        return "v" + self.version


# Historical audit and upgrade anchors. Publication of a new version never
# changes the meaning of the commands or score vectors for these releases.
BASE = Release("0.3.0", "2026-11-29", "620a44e70ed50b1d7b6054f76a51e8fab21f5bc2")
RELEASE = Release("0.4.0", "2026-12-20", "55498873463dc6eb97123da183c8c443ac9b612a")
BRIDGE = Release("0.5.0", "2026-12-27", "b8c5ae97be146649605d107f898bb7dc01de24ae")


def unique_fields(pairs):
    data = dict(pairs)
    if len(pairs) != len(data):
        raise ValueError("Duplicate release field")
    return data


def read_object(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing regular file: {path}")
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected an object")
    return data


def expect(value, expected, label):
    # JSON equality must distinguish false, 0 and 0.0.
    if json.dumps(value, sort_keys=True, allow_nan=False) != json.dumps(expected, sort_keys=True, allow_nan=False):
        raise ValueError(f"Invalid {label} release metadata")


def pending_glama(version):
    return {"release": "v" + version, "status": "unverified", "owner": "@houyhlouis", "target": 3.8,
            "check_hours_after_publication": [0, 24, 48, 72], "then": "weekly",
            "review_within_business_days": 2}


def validate_glama(record, version):
    """Pre-publication public scores have no verified value or success state."""
    expect(record, pending_glama(version), "Glama follow-up")


def numeric(version):
    if not isinstance(version, str) or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", version):
        raise ValueError("Invalid release version")
    return tuple(map(int, version.split(".")))


def publication(path):
    """Check a maintainer's saved GitHub release and commit resolved by tag.

    Authentication and review occur before these records are added. A branch
    name or target_commitish is insufficient to bind the peeled tag to CI.
    """
    data = read_object(path)
    published = data.get("release")
    sha = data.get("tested_sha")
    if (set(data) != {"release", "tag_commit", "tested_sha"} or not isinstance(published, dict)
            or not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{40}", sha)):
        raise ValueError(f"{path}: expected release, tag commit and exact tested SHA")
    tag = path.stem
    numeric(tag.removeprefix("v"))
    ident, stamp = published.get("id"), published.get("published_at")
    if (not tag.startswith("v") or type(ident) is not int or ident <= 0 or not isinstance(stamp, str)
            or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", stamp)
            or datetime.fromisoformat(stamp) > datetime.now(timezone.utc)):
        raise ValueError(f"{path}: invalid publication identity or UTC date")
    expect(published, {"id": ident, "url": f"{API}/releases/{ident}", "tag_name": tag, "published_at": stamp,
                       "html_url": f"{REPOSITORY}/releases/tag/{tag}", "draft": False, "prerelease": False},
           "GitHub release")
    expect(data["tag_commit"], {"sha": sha, "url": f"{API}/commits/{sha}", "html_url": f"{REPOSITORY}/commit/{sha}"},
           "GitHub tag commit")
    return Release(tag[1:], stamp[:10], sha)


def releases(root, version, status):
    archive = read_object(root / "tests/fixtures" / f"audit-{BRIDGE.tag}" / "release.json")
    if (archive.get("tag"), archive.get("repository"), archive.get("revision"),
            str(archive.get("release_published_at"))[:10]) != (BRIDGE.tag, REPOSITORY, BRIDGE.commit, BRIDGE.published):
        raise ValueError("Historical GitHub publication differs from the frozen upgrade source")
    history = [RELEASE, BRIDGE]
    directory = root / "scripts/publications"
    for release in sorted(map(publication, directory.glob("*.json")), key=lambda r: numeric(r.version)):
        if (numeric(release.version) <= numeric(history[-1].version) or release.published < history[-1].published
                or release.commit in {r.commit for r in history}):
            raise ValueError("Duplicate or out-of-order GitHub publication")
        history.append(release)
    latest = history[-1]
    if (numeric(version) <= numeric(BRIDGE.version) or numeric(version) < numeric(latest.version)
            or (version == latest.version and (not isinstance(status, date) or str(status) > latest.published))):
        raise ValueError("Invalid GitHub publication order or change date")
    return tuple(reversed(history))


def observation(value, earliest):
    if (not isinstance(value, str) or date.fromisoformat(value).isoformat() != value
            or not earliest <= value <= datetime.now(timezone.utc).date().isoformat()):
        raise ValueError("Invalid PyPI observation date")
    return value


def package_publication(path, version, earliest, latest):
    """Compare both exact PyPI file records with the reviewed build identity."""
    data = read_object(path)
    build, files = data.get("build"), data.get("urls")
    if (set(data) != {"checked", "info", "urls", "build"} or not isinstance(build, dict)
            or set(build) != {"version", "revision", "wheel_sha256", "sdist_sha256"}
            or not isinstance(files, list) or len(files) != 2 or not all(isinstance(f, dict) for f in files)):
        raise ValueError(f"{path}: missing PyPI observations or trusted build identity")
    expect(data["info"], {"name": "codex-local-mcp", "version": version}, "PyPI version")
    sha = build["revision"]
    if (not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{40}", sha)
            or build["version"] != version or (latest.version == version and latest.commit != sha)
            or build["wheel_sha256"] == build["sdist_sha256"]):
        raise ValueError("Inconsistent PyPI build identity")
    for kind, suffix in (("wheel", "-py3-none-any.whl"), ("sdist", ".tar.gz")):
        digest = build[f"{kind}_sha256"]
        if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError("Invalid trusted file digest")
        filename = f"codex_local_mcp-{version}{suffix}"
        observed = [f for f in files if f.get("filename") == filename]
        expect(observed, [{"filename": filename, "yanked": False, "digests": {"sha256": digest}}], "PyPI files")
    return observation(data["checked"], earliest)


def load_status(root, version, status):
    data = read_object(root / STATUS)
    if set(data) != {"version", "change_date", "github", "pypi", "ci", "routing", "local_tdqs", "glama"}:
        raise ValueError(f"{STATUS}: missing or unknown fields")
    history = releases(root, version, status)
    if data["version"] != version or data["change_date"] != (str(status) if isinstance(status, date) else None):
        raise ValueError("Checkout version and change date must match the paired changelogs")
    expect(data["github"], {"latest": history[0].tag}, "latest GitHub publication")
    pypi = data["pypi"]
    checked = observation(pypi.get("checked") if isinstance(pypi, dict) else None, BRIDGE.published)
    proof = root / "scripts/publications/pypi" / f"v{version}.json"
    expect(pypi, {"published": version if proof.exists() else None, "checked": checked,
                  "package": "codex-local-mcp", "project_http": 404,
                  "version_http": {BRIDGE.version: 404, version: 404}}, "PyPI observations")
    if pypi["published"]:
        if not isinstance(status, date):
            raise ValueError("A draft cannot have a verified PyPI release")
        data["pypi_verified"] = package_publication(proof, version, max(checked, str(status)), history[0])
    # These checked-in claims must be reproducible in a source ZIP. Exact-SHA
    # attestations live outside the commit and are verified by the release gate.
    expect(data["ci"], {"scope": "exact_commit", "required_jobs": "unverified",
                        "reviewed_manual_canary": "unverified"}, "CI")
    expect(data["routing"], {"controlled": "inconclusive", "paid_runs": 0}, "controlled routing")
    expect(data["local_tdqs"], {"status": "uncertified"}, "local TDQS")
    validate_glama(data["glama"], version)
    return history, data


# Templates control language and punctuation. Enforce the fields and claims
# independently so that updating both a template and its output cannot silently
# drop a check, substitute a score or reverse a pending state.
FIELDS = {
    "draft": ("version",), "checkout": ("version", "date"), "published": ("version", "date"),
    "github": ("tag", "release_url", "published", "commit"),
    "pypi": ("checked", "package", "bridge", "version", "http"),
    "pypi_published": ("checked", "package", "version", "pypi_url"),
    "ci": ("version",), "routing": ("version",), "local": ("version",),
    "glama": ("version", "owner", "target", "hours", "days"),
}
# These observations describe the source snapshot even if the publication
# records advance later. The source date and publication date can differ.
SOURCE_DATE = r"(?:source snapshot.*finalized on|源码快照.*定稿于)\s*`\{date\}`"
AT_FREEZE = r"^- (?:At source freeze\b|源码定稿时)"
CLAIMS = {
    "draft": (r"unreleased|未发布",),
    "checkout": (SOURCE_DATE, r"pending|待", r"GitHub"),
    "published": (SOURCE_DATE, r"published|已发布", r"GitHub"),
    "github": (r"latest|最新", r"GitHub", re.escape("[`{tag}`]({release_url})")),
    "pypi": (r"PyPI", r"JSON", r"HTTP"),
    "pypi_published": (r"PyPI", r"SHA-256", re.escape("[`{package}` `{version}`]({pypi_url})")),
    "ci": (r"CI", r"exact commit|精确提交", r"canary|金丝雀", r"reviewed manual|人工审阅"),
    "routing": (AT_FREEZE, r"inconclusive|无定论", r"no paid|未运行付费"),
    "local": (AT_FREEZE, r"TDQS", r"not (?:yet )?certified|未认证"),
    "glama": (AT_FREEZE, r"Glama", r"TDQS", r"unverified|未验证", r"at publication|发布时", r"weekly|每周",
              r"corrective review|整改审阅", r"business days|工作日", r"miss|未达标", r"≥\{target\}"),
}


def templates(root, suffix):
    language = "en" if suffix == ".md" else "zh-CN"
    path = root / f"scripts/release_status.{language}.json"
    lines = read_object(path)
    if lines.keys() != FIELDS.keys():
        raise ValueError(f"{path}: missing or unknown status lines")
    for key, fields in FIELDS.items():
        line = lines[key]
        if (not isinstance(line, str) or not line.startswith("- ") or not line.isprintable()
                or bool(re.search(r"[一-龥]", line)) != (language == "zh-CN")
                or re.search(r"\d", line.replace("SHA-256", ""))
                or "<" in line or not all(re.search(term, line, re.I) for term in CLAIMS[key])):
            raise ValueError(f"{path}: invalid {key} claim")
        if key in {"ci", "routing", "local", "glama"} and re.search(
                r"\b(?:achieved|passed|verified|succeeded)\b|已(?:达标|达成|通过|验证)", line, re.I):
            raise ValueError(f"{path}: unsupported {key} success claim")
        parsed = [(name, spec, conversion) for _, name, spec, conversion in Formatter().parse(line) if name is not None]
        if any(spec or conversion for _, spec, conversion in parsed) or sorted(p[0] for p in parsed) != sorted(fields):
            raise ValueError(f"{path}: invalid {key} placeholders")
    return lines


def render(root, suffix, latest, data):
    lines = templates(root, suffix)
    version, glama, pypi = data["version"], data["glama"], data["pypi"]
    current = "published" if version == latest.version else "checkout" if data["change_date"] else "draft"
    values = dict(version=version, date=data["change_date"], tag=latest.tag, commit=latest.commit,
                  published=latest.published, release_url=f"{REPOSITORY}/releases/tag/{latest.tag}",
                  checked=pypi["checked"], package=pypi["package"], bridge=BRIDGE.version, http=pypi["project_http"],
                  owner=glama["owner"], target=glama["target"], days=glama["review_within_business_days"],
                  hours="/".join(map(str, glama["check_hours_after_publication"][1:])))
    package = "pypi"
    if pypi["published"]:
        package = "pypi_published"
        values.update(checked=data["pypi_verified"], pypi_url=f"https://pypi.org/project/{pypi['package']}/{version}/")
    keys = (current, "github", package, "ci", "routing", "local", "glama")
    return "\n".join(lines[key].format_map(values) for key in keys)


def replace_block(path, text, rendered):
    if (text.count(START) != 1 or text.count(END) != 1
            or not re.search(f"^{START}\r?\n.*?^{END}\r?$", text, flags=re.M | re.S)):
        raise ValueError(f"{path}: expected one pair of release status markers on separate lines")
    before, _, rest = text.partition(START)
    old, _, after = rest.partition(END)
    if any(line and not line.startswith("- ") for line in old.splitlines()):
        raise ValueError(f"{path}: unexpected content inside release status markers")
    # Follow the opening marker's line ending, including on Windows. Never
    # normalize a different line ending in the surrounding historical text.
    newline = "\r\n" if old.startswith("\r\n") else "\n"
    return before + newline.join((START, *rendered.splitlines(), END)) + after
