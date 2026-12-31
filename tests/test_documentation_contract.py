"""Offline checks for documented tool calls, names, counts and local Markdown links."""

import hashlib
import html
import json
import re
import tempfile
import unicodedata
import unittest
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from urllib.parse import unquote, urlsplit

from codex_local_mcp import __version__
from codex_local_mcp.contract import MCP_MODERN_VERSION
from codex_local_mcp.operation_contracts import OPERATIONS, PUBLIC_ROUTES
from codex_local_mcp.profiles import ToolProfile as PublicProfile
from codex_local_mcp.result_contracts import SUCCESS_SCHEMAS, output_schema
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import ERROR_RESULT, RESULT_VERSION, TOOLS, validate
from tests.helpers import temp_root
from tests.history import ToolProfile, catalog_for, check, frontend_call

ROOT = Path(__file__).resolve().parents[1]
PLACEHOLDERS = {
    "TASK": "10000000-0000-4000-8000-000000000001", "TASK_ID": "10000000-0000-4000-8000-000000000001",
    "PROJECT_ID": "10000000-0000-4000-8000-000000000002", "PENDING_ID": "10000000-0000-4000-8000-000000000003",
    "PENDING_REQUEST_ID": "10000000-0000-4000-8000-000000000003", "TURN": "10000000-0000-4000-8000-000000000004",
    "TURN_ID": "10000000-0000-4000-8000-000000000004", "ARTIFACT": "10000000-0000-4000-8000-000000000005",
    "ARTIFACT_ID": "10000000-0000-4000-8000-000000000005", "OPERATION_ID": "documentation-operation-1",
    "HASH_FROM_THE_REQUEST": "a" * 64, "PROPOSAL_HASH": "a" * 64,
}
# These identifiers are a configuration key and the Python package, not tools.
NON_TOOL_NAMES = {"codex_binary", "codex_local_mcp", "codex_reviewer"}  # setting, module, decision_source value
# (kind, repository-relative file, SHA-256 of the exact example/link/mention) -> reason.
# A marker is an assertion about an existing failure: fixed or removed text fails it.
KNOWN_ISSUES = {}
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)([\s\S]*?)(?<!`)\1(?!`)")


def blank(text):
    return re.sub(r"[^\n]", " ", text)


@dataclass(frozen=True)
class Issue:
    kind: str
    path: str
    line: int
    subject: str
    reason: str

    @property
    def key(self):
        return self.kind, self.path, hashlib.sha256(self.subject.encode()).hexdigest()

    def __str__(self):
        return f"{self.path}:{self.line}: {self.kind}: {self.reason}"


def unexpected_issues(issues, known):
    seen, failures = set(), []
    for issue in issues:
        if known.get(issue.key) == issue.reason:
            seen.add(issue.key)
        else:
            failures.append(str(issue))
    failures.extend(f"{key[1]}: stale known issue ({key[0]}, {key[2]}); remove its marker" for key in sorted(set(known) - seen))
    return failures


def markdown(source):
    """Mask comments/fences without moving line numbers; retain JSON fence bodies."""
    visible, blocks, issues = [], [], []
    fence, body, comment = None, [], False
    for line_number, original in enumerate(source.splitlines(keepends=True), 1):
        if fence:
            visible.append(blank(original))
            if re.fullmatch(r" {0,3}" + re.escape(fence[0]) + r"{" + str(fence[1]) + r",}[ \t]*\n?", original):
                if fence[2] == "json":
                    blocks.append((fence[3], "".join(body)))
                fence, body = None, []
            else:
                body.append(original)
            continue
        line, start = "", 0
        while start < len(original):
            boundary = original.find("-->" if comment else "<!--", start)
            if boundary < 0:
                line += blank(original[start:]) if comment else original[start:]
                break
            end = boundary + (3 if comment else 4)
            line += blank(original[start:end]) if comment else original[start:boundary] + blank(original[boundary:end])
            comment, start = not comment, end
        opening = re.fullmatch(r" {0,3}(`{3,}|~{3,})([^\n]*)\n?", line)
        if opening:
            info = opening[2].strip().split()
            fence = (opening[1][0], len(opening[1]), info[0].lower() if info else "", line_number)
            visible.append(blank(original))
        else:
            visible.append(line)
    if fence:
        issues.append((fence[3], "Unclosed Markdown code fence"))
    return "".join(visible), blocks, issues


def replace_placeholders(value, *, cursor_keys=False):
    if isinstance(value, str):
        return PLACEHOLDERS.get(value, value)
    if isinstance(value, list):
        return [replace_placeholders(child) for child in value]
    if isinstance(value, dict):
        # In outcome examples a task ID appears both in task_ids and
        # as a cursor-map key. Do not rewrite ordinary argument names.
        return {(PLACEHOLDERS.get(key, key) if cursor_keys else key):
                replace_placeholders(child, cursor_keys=key == "cursors") for key, child in value.items()}
    return value


@cache
def descriptors(profile):
    return {t["name"]: t for t in catalog_for(MCP_MODERN_VERSION, profile)}


def valid_launch_profiles(args, profile=ToolProfile.FULL):
    """Only explicitly labelled historical examples may launch the named old profile."""
    for index, arg in enumerate(args):
        if arg == "--tool-profile":
            if index + 1 == len(args):
                return False
            selected = args[index + 1]
        elif arg.startswith("--tool-profile="):
            selected = arg.partition("=")[2]
        else:
            continue
        if selected not in tuple(PublicProfile) and not (ToolProfile(profile).legacy and selected == profile):
            return False
    return True


def example_shape(value, profile=ToolProfile.FULL):
    """Explicit non-argument shapes; no general JSON-object exemption."""
    if isinstance(value, dict):
        if set(value) == {"next_reads"} and not ToolProfile(profile).legacy:
            # The usage guide shows part of one default journal page. The
            # fragment must preserve that task, cursor, filters and limits.
            args = {"task_id": PLACEHOLDERS["TASK"], "after": 12, "view": "default",
                    "include_descendants": True, "limit": 100, "requests_limit": 50}
            reads = value["next_reads"]
            if reads != [{"tool": "codex_events", "arguments": args, "unit": "sequence"}]:
                return None
            try:
                schema = output_schema("codex_events", profile=profile, expanded=True)
                validate(reads, schema["anyOf"][0]["properties"]["next_reads"], "next_reads")
                actual = reads[0]["arguments"]
                validate(actual, descriptors(profile)["codex_events"]["inputSchema"])
                operation, values = frontend_call("codex_events", actual, profile)
                check(OPERATIONS[operation], values)
            except BridgeError:
                return None
            return "journal continuation"
        if set(value) == {"mcpServers"} and isinstance(value["mcpServers"], dict) and value["mcpServers"]:
            for name, config in value["mcpServers"].items():
                if (not name or not isinstance(config, dict) or set(config) - {"command", "args", "env"}
                        or not isinstance(config.get("command"), str) or not config["command"]
                        or not isinstance(config.get("args"), list) or not all(isinstance(arg, str) for arg in config["args"])
                        or not isinstance(config.get("env", {}), dict)
                        or not all(isinstance(v, str) for v in config.get("env", {}).values())):
                    return None
                if not valid_launch_profiles(config["args"], profile):
                    return None
            return "MCP client configuration"
        if type(value.get("result_version")) is int and value["result_version"] == RESULT_VERSION and type(value.get("ok")) is bool:
            if value["ok"] is False:
                try:
                    validate(value.get("error"), ERROR_RESULT, "error")
                    if value["error"]["code"] in BridgeError.CODES:
                        return "error envelope"
                except BridgeError:
                    pass
            else:
                for tool in descriptors(profile).values():
                    try:
                        validate(value, tool["outputSchema"], "result")
                        return "result envelope"
                    except BridgeError:
                        pass
    if value == "..." or value == {"...": "..."} or value == ["..."]:
        return "placeholder illustration"
    return None


def check_json(body, profile=ToolProfile.FULL, *, name=None):
    def reject_constant(value):
        raise ValueError(f"Non-finite JSON value {value}")

    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Duplicate JSON field")
        return fields

    try:
        value = json.loads(body, parse_constant=reject_constant, object_pairs_hook=unique_fields)
    except ValueError as exc:
        return f"Invalid JSON: {exc}"
    value = replace_placeholders(value)
    profile = ToolProfile(profile)
    catalog = descriptors(profile)
    if name is None and isinstance(value, dict) and set(value) == {"name", "arguments"}:
        name, value = value["name"], value["arguments"]
        if not isinstance(name, str):
            return "Expected a tool name"
    if name is not None and name not in catalog:
        return f"Unknown tool `{name}` on {profile}"
    if isinstance(value, dict):
        for public in (catalog if name is None else (name,)):
            try:
                validate(value, catalog[public]["inputSchema"])
                operation, args = frontend_call(public, value, profile)
                # During v0.4 discovery the offset asserts the cursor's
                # position. Dispatch removes it before the broker check.
                if profile.broker_method(operation, args) == "v04_subagents" and "cursor" in args and args["refresh"]:
                    args.pop("offset", None)
                # The v0.4 broker also checks a narrower plan contract than
                # either its historical opaque spec or the current plan schema.
                registry = profile.operations if profile.legacy else OPERATIONS
                check(registry[operation], args)
                return None
            except BridgeError:
                pass
    if name is not None:
        return f"Invalid {profile} arguments for `{name}`"
    if example_shape(value, profile):
        return None
    return "JSON matches no tool input schema/argument rules and no recognised configuration, result, error or placeholder shape"


def unescape(text):
    return html.unescape(re.sub(r"\\([!\"#$%&'()*+,\-./:;<=>?@\[\]\\^_`{|}~])", r"\1", text))


def balanced(text, start, opening, closing):
    depth, escaped = 0, False
    for index in range(start, len(text)):
        char = text[index]
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return index
    return None


def destination(text):
    text = text.strip()
    if text.startswith("<"):
        end = text.find(">")
        return unescape(text[1:end]) if end >= 0 else None
    depth = 0
    for index, char in enumerate(text):
        if char == "(" and (index == 0 or text[index - 1] != "\\"):
            depth += 1
        elif char == ")" and (index == 0 or text[index - 1] != "\\"):
            depth -= 1
        elif char.isspace() and depth == 0 and (index == 0 or text[index - 1] != "\\"):
            return unescape(text[:index])
    return unescape(text)


def markdown_links(visible):
    """Inline/image and full/collapsed/shortcut reference links, outside code."""
    visible = CODE_SPAN.sub(lambda match: blank(match[0]), visible)
    definitions, lines = {}, visible.splitlines(keepends=True)
    normalize = lambda label: " ".join(unescape(label).split()).casefold()
    for index, line in enumerate(lines):
        match = re.match(r" {0,3}\[([^]\n]+)\]:[ \t]*(.*)", line)
        if match:
            target = destination(match[2] or (lines[index + 1].strip() if index + 1 < len(lines) else ""))
            definitions.setdefault(normalize(match[1]), target)
            lines[index] = blank(line)
            yield index + 1, line.strip(), target
    text = "".join(lines)
    reference_tails = set()
    for index, char in enumerate(text):
        if index in reference_tails or char != "[" or (index and text[index - 1] == "\\"):
            continue
        end = balanced(text, index, "[", "]")
        if end is None:
            continue
        label, tail = text[index + 1:end], end + 1
        line = text.count("\n", 0, index) + 1
        if tail < len(text) and text[tail] == "(":
            close = balanced(text, tail, "(", ")")
            if close is not None:
                yield line, text[index:close + 1], destination(text[tail + 1:close])
        elif tail < len(text) and text[tail] == "[":
            close = balanced(text, tail, "[", "]")
            if close is not None:
                reference_tails.update(range(tail, close + 1))
                key = normalize(text[tail + 1:close] or label)
                yield line, text[index:close + 1], definitions.get(key)
        elif normalize(label) in definitions:
            yield line, text[index:end + 1], definitions[normalize(label)]


def heading_text(text):
    text = re.sub(r"!?\[([^]]*)\]\([^\n]*?\)", r"\1", text)
    text = CODE_SPAN.sub(lambda match: match[2].replace("\n", " "), text)
    text = re.sub(r"</?[A-Za-z][A-Za-z0-9]*(?:\s[^<>]*)?/?>", "", text)
    text = re.sub(r"(?<!\w)(\*{1,3}|_{1,3})(?=\S)(.+?)\1", r"\2", text)
    return unescape(text)


def heading_anchors(visible):
    used, counts, previous = set(), {}, ""
    for line in visible.splitlines():
        match = re.match(r" {0,3}#{1,6}(?:[ \t]+(.*?)|[ \t]*)$", line)
        title = None
        if match:
            title = re.sub(r"[ \t]+#+[ \t]*$", "", match[1] or "").strip()
        elif previous.strip() and re.fullmatch(r" {0,3}(?:=+|-+)[ \t]*", line):
            title = previous.strip()
        if title is not None:
            text = heading_text(title).lower()
            base = "".join(char for char in text if char in "-_" or char.isspace() or unicodedata.category(char)[0] in "LNM")
            base = re.sub(r"\s", "-", base)
            slug = base
            while slug in used:
                counts[base] = counts.get(base, 0) + 1
                slug = f"{base}-{counts[base]}"
            used.add(slug)
        if (title is not None or not line.strip() or re.match(r"(?: {4}|\t| {0,3}(?:>|[-+*] |\d+[.)] |\[[^]]+\]:))", line)
                or re.fullmatch(r" {0,3}(?:[-*_][ \t]*){3,}", line)):
            previous = ""
        else:
            previous = (previous + " " + line.strip()).strip()
    return used


def documentation_paths(root):
    paths = {root / "README.md", root / "README.zh-CN.md"}
    paths.update(path for path in root.iterdir() if path.is_file() and path.suffix.lower() in {".md", ".markdown"})
    paths.update(path for folder in ("docs", "examples") for path in (root / folder).rglob("*")
                 if path.is_file() and path.suffix.lower() in {".md", ".markdown"})
    return sorted(paths, key=lambda path: path.relative_to(root).as_posix())


# Only these dated comparisons describe intermediate surfaces. Start with the
# migration inventory and project each retired family onto its public routes.
# A later addition to full/core does not change an earlier checkpoint.
RETIREMENTS = (
    ("codex_delegate",), ("codex_usage",), ("codex_review_request",), ("codex_diff",),
    ("codex_sessions",), ("codex_models", "codex_skills", "codex_capabilities"),
    ("codex_rename", "codex_archive"),
)


def comparison_size(number, profile):
    names = set(descriptors(ToolProfile("v0.4-" + profile)))
    for retired in RETIREMENTS[:number]:
        names.difference_update(retired)
        names.update(public for (old, _), (public, _) in PUBLIC_ROUTES.items()
                     if old in retired and public in descriptors(profile))
    return len(names)


PROFILE = r"(?:v0\.4-)?(?:full|core)"
PROFILE_LABEL = re.compile(
    rf"(?:(?:legacy|canonical|current|旧版|标准|当前)\s*)?(?:--tool-profile\s+)?({PROFILE})"
    r"(?:\s*(?:profile|examples?|reference|migration|工具集|示例|迁移|参考))*[：:]?", re.I)
TOOL = re.compile(r"\bcodex_[A-Za-z0-9_]+\b")


def crosswalk_rows(visible):
    """Bind only a version-labelled migration table to three generations of routes."""
    active = False
    for number, line in enumerate(visible.splitlines(), 1):
        cells = [cell.strip() for cell in line.split("|")[1:-1]]
        if not line.startswith("|") or len(cells) != 3:
            active = False
        elif all(cell.startswith(f"`{version}`") for cell, version in
                 zip(cells, ("0.4.0", "0.5.x", __version__), strict=True)):
            active = True
        elif active and not all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells):
            yield number, cells


def example_label(text, fallback):
    """A guide paragraph mentioning migration does not switch following calls."""
    text = text.strip().removeprefix("- ").strip(" `*")
    match = PROFILE_LABEL.fullmatch(text.replace("`", "").replace("*", ""))
    if match:
        return ToolProfile(match[1].lower())
    if re.fullmatch(r"(?:canonical|current)(?: examples?)?|(?:标准|当前|规范)(?:示例)?", text, re.I):
        return ToolProfile.FULL
    return fallback


def section_scopes(visible, relative):
    """Scope historical evidence to a release section or a single dated row."""
    stack = [(0, ToolProfile.FULL, False)]
    for line in visible.splitlines():
        heading = re.match(r" {0,3}(#{1,6})\s+(.+)", line)
        if heading:
            depth, title = len(heading[1]), heading[2].strip()
            while stack[-1][0] >= depth:
                stack.pop()
            profile = example_label(title, stack[-1][1])
            comparison = False
            if (relative in ("CHANGELOG.md", "CHANGELOG.zh-CN.md") and depth == 2
                    and re.match(r"v?0\.[1-4]\.\d+\b", title)):
                profile = ToolProfile.V04_FULL
            if re.match(r"(?:Frozen v0\.[34]\.0 audit baseline|已冻结的 v0\.[34]\.0 审计基线)", title):
                profile = ToolProfile.V04_FULL
            stage = re.match(r"\d{4}-\d\d-\d\d (?:Stage ([56])\b|第\s*([56])\s*阶段)", title)
            if stage:
                comparison = "6" in stage.groups()
                profile = ToolProfile.FULL if comparison else ToolProfile.V04_FULL
            stack.append((depth, profile, comparison))
        _, profile, comparison = stack[-1]
        if re.match(r"\|\s*\d{4}-\d\d-\d\d\s*[(（]v?0\.[1-4]\.\d+\b", line):
            profile = ToolProfile.V04_FULL
        yield profile, comparison


# A role or a profile label applies locally. A later label starts a new
# scope even in one sentence comparing two generations of the catalog.
ROLE = re.compile(
    rf"(?<![a-z0-9_-])(?P<profiles>{PROFILE}(?:\s*(?:and|or|和|与|/|、)\s*{PROFILE})?)(?![a-z0-9_])"
    r"|(?P<current>\b(?:current|canonical)\b|标准|当前|规范)"
    r"|(?P<internal>\binternal(?:ly)?\b|内部)"
    r"|(?P<former>\breplac(?:e|es|ing)\b|替代|取代|legacy standalone|旧版独立"
    r"|historical v0\.4\.0\b|v0\.4\.0\s*的历史)", re.I)
INVENTORY = re.compile(
    r"\s*(?:alone\s+)?(?:also\s+)?(?:retains?|retaining|exposes|lists?|仅?保留|公开|提供)?"
    r"\s*(?:standalone|独立的)?[\s(（:：]*(?:codex_\w+\s*(?:,\s*(?:and\s*)?|and|、|和|与)\s*)*", re.I)
HEALTH_FIELDS = re.compile(
    r'`view:\s*"health"`[^`]*?(?:\breturns?\b|返回)\s*'
    r'(?:`\w+`\s*(?:\([^)]*\)|（[^）]*）)?\s*(?:[,，、]\s*(?:and\s+)?|和\s*))*$', re.I)


def reference_known(name, line, start, profile, *, crosswalk=False):
    """Validate prose references, including both columns of a migration table."""
    if name in NON_TOOL_NAMES:
        return True
    if explicit := example_label(line[:start], None):
        return name in descriptors(explicit)
    if line.startswith("|"):
        cells = line.split("|")
        column = line.count("|", 0, start)
        if crosswalk and column in (1, 3):
            scopes = re.findall(r"`(full|core)`", cells[column])
            prefix = "v0.4-" if column == 1 else ""
            return bool(scopes) and all(name in descriptors(prefix + scope) for scope in scopes)
        if column + 1 < len(cells):
            labels = re.findall(rf"`({PROFILE})`", cells[column + 1])
            if labels and column in (1, 3) and len(cells) == 6:
                return all(name in descriptors(label) for label in labels)
    boundary = r"(?<=\.)\s+|[。；;|]"
    clause = re.split(boundary, line[:start])[-1]
    # Only standalone field names in a health result list can use the
    # status output vocabulary. Tool inventories and calls stay separate.
    if (name in SUCCESS_SCHEMAS["codex_status"]["properties"] and not ToolProfile(profile).legacy
            and line.startswith(f"`{name}`", start) and HEALTH_FIELDS.search(clause)
            and not (set(TOOL.findall(clause)) - {"codex_status"})):
        return True
    before = clause.replace("`", "").replace("--tool-profile ", "")
    roles = list(ROLE.finditer(before))
    role = roles[-1] if roles else None
    if role and role["current"]:
        return name in descriptors(profile.base)
    # Only an explicit inventory can narrow an otherwise valid reference.
    # For example, a core handoff can name a tool served by full.
    explicit = role and role["profiles"] and INVENTORY.fullmatch(before[role.end():])
    # Suffix labels such as "on v0.4-full" also bind locally.
    after = re.split(boundary, line[start:], maxsplit=1)[0].partition(name)[2]
    after = after.replace("`", "").replace("--tool-profile ", "")
    # Bind explicit exclusions to this tool as well as its positive scope.
    exclusive = (re.match(rf"\s*\((?:which )?belonged to historical ({PROFILE}) only, never ({PROFILE})\)", after)
                 or re.search(rf"仅属于历史\s*({PROFILE})（从未属于\s*({PROFILE})）的\s*$", before))
    if exclusive:
        return name in descriptors(exclusive[1]) and name not in descriptors(exclusive[2])
    direct = re.match(r"\s*(?:on\s+|在\s*)(?:explicit\s+|显式\s*)?", after)
    if direct and not explicit:
        suffix = ROLE.match(after, direct.end())
        if suffix and suffix["profiles"]:
            role, explicit = suffix, True
    if name in descriptors(profile) and not explicit:
        return True
    if role and role["internal"]:
        return name in OPERATIONS
    if role and role["former"]:
        if re.search(r"\bwith\s*$", before[role.end():], re.I):
            return name in descriptors(profile.base)
        return name in descriptors(ToolProfile.V04_FULL)
    if not role:
        # A trailing profile label must refer to this mention, not a later tool.
        role = ROLE.search(TOOL.split(after, maxsplit=1)[0])
    if role and role["profiles"]:
        labels = re.findall(PROFILE, role["profiles"].lower())
        return all(name in descriptors(label) for label in labels)
    return False


TOOL_COUNT = re.compile(rf"""
    (?<![\d.-])(?P<count>\d+)
    (?:
        \s+(?:MCP\s+)?(?:(?P<english>full-only|{PROFILE}|v0\.4\.0)\s+)?(?:(?:default|public|current|overlapping)\s+)?
            (?:tools\b|tool\s+names\b)
      | \s*[个個]\s*(?P<chinese>{PROFILE}|核心|完整|仅限\s*full\s*的|v0\.4\.0)?\s*(?:MCP\s*|当前|重叠(?:的)?)?工具
      | \s+(?P<paired>{PROFILE})(?=\s+(?:and|or)\s+\d+\s+{PROFILE}\s+tools\b)
      | -tool\s+(?:(?:optional|default)\s+)?(?P<hyphen>{PROFILE})\b
      | \s*(?:工具\s*|on\s+(?:optional|explicit|default)\s+)(?P<suffix>{PROFILE})\b
    )
""", re.VERBOSE | re.IGNORECASE)
COUNT_PREFIX = re.compile(
    rf"(?<![\w-])({PROFILE}|核心|完整)(?:\s*profile|\s*工具集)?[ *\t]*"
    r"(?:(?:is optional with|lists|retains|exposes|,?\s*which exposes|提供|保留|公开|按顺序列出|为可选配置，提供|启动，公开|为)\s*)?"
    r"[(（:：]?[ \t]*$", re.I)
SHORT_COUNT = re.compile(
    rf"(?<![\w-])(?P<profile>{PROFILE})\s*(?:[(（]\s*(?P<parens>\d+)\s*[个個]?\s*[)）]"
    r"|为\s*(?P<zh>\d+)\s*[个個](?=\s*(?:[且、，。；,;）)]|$)))", re.I)
PAIRED_COUNT = re.compile(
    r"(?<![\d.-])(\d+)\s*个?\s*(?:and|和|/)\s*(\d+)\s*"
    r"(?:个?\s*(?:工具目录|公开名称)|(?:v0\.4\.0\s+)?(?:(?:tool )?catalogs|public names)\b)", re.I)


def count_lines(visible):
    def label(match):
        token = match[2].removeprefix("--tool-profile ")
        if re.fullmatch(rf"{PROFILE}|\d+|v0\.4\.0", token, re.I):
            return token
        return blank(match[0])

    # Keep the number's source line when prose wraps before the noun.
    def join(match):
        return match[0].replace("\n", " ") + "\n" * match[0].count("\n")

    return TOOL_COUNT.sub(join, CODE_SPAN.sub(label, visible)).split("\n")


def tool_counts(text, profile=ToolProfile.FULL, comparisons=False):
    """Associate each count locally, including paired counts on the same line."""
    if comparisons:
        row = re.match(r"\|\s*(\d+)\.[^|]*\|\s*(\d+)\s*/\s*(\d+)\s*\|", text)
        case = re.search(r"comparison (\d+)|第\s*(\d+)\s*项对比", text, re.I)
        if row or case:
            number = int(row[1] if row else case[1] or case[2])
            if 1 <= number <= len(RETIREMENTS):
                counts = row or re.search(r"(\d+)\s*/\s*(\d+)\s*(?:tools\b|个工具)", text)
                if counts:
                    for family, count in zip(("full", "core"), counts.groups()[-2:], strict=True):
                        yield counts[0], family, int(count), comparison_size(number, family)
                    text = text[:counts.start()] + blank(counts[0]) + text[counts.end():]
    # A profile can carry the count on its own or share a noun with its peer.
    for short in SHORT_COUNT.finditer(text):
        label = short["profile"].lower()
        if profile.legacy and not label.startswith("v0.4-"):
            label = "v0.4-" + label
        yield short[0], label, int(short["parens"] or short["zh"]), len(descriptors(label))
        text = text[:short.start()] + blank(short[0]) + text[short.end():]
    for pair in PAIRED_COUNT.finditer(text):
        clause = re.split(r"(?<=\.)\s+|[。；;]", text[:pair.end()])[-1] + re.split(
            r"(?<=\.)\s+|[。；;]", text[pair.end():], maxsplit=1)[0]
        old = profile.legacy or re.search(r"\bv0\.4(?:-(?:full|core)|\.0)\b", clause)
        for family, count in zip(("full", "core"), pair.groups(), strict=True):
            label = ("v0.4-" if old else "") + family
            yield pair[0], label, int(count), len(descriptors(label))
        text = text[:pair.start()] + blank(pair[0]) + text[pair.end():]
    for match in TOOL_COUNT.finditer(text):
        before = text[:match.start()]
        label = next((v for key, v in match.groupdict().items() if key != "count" and v), "")
        prefix = COUNT_PREFIX.search(before)
        suffix = re.match(rf" (?:on|in) (?:explicit |default |optional )?({PROFILE})\b", text[match.end():], re.I)
        context = suffix or prefix
        label = (label or (context[1] if context else profile.value)).lower()
        only = re.sub(r"\s", "", label) in ("full-only", "仅限full的") or re.search(r"仅在\s*full\s*中提供（$", before)
        if only:
            label = "full-only"
            expected = len(descriptors("v0.4-full" if profile.legacy else "full").keys()
                           - descriptors("v0.4-core" if profile.legacy else "core").keys())
        else:
            label = {"核心": "core", "完整": "full", "v0.4.0": "v0.4-full"}.get(label, label)
            if not label.startswith("v0.4-") and (profile.legacy or re.search(r"合并前[^，]*$", before)):
                label = "v0.4-" + label
            expected = len(descriptors(label))
        yield match[0], label, int(match["count"]), expected


def documentation_issues(root):
    root = root.resolve()
    issues, anchor_cache, count_mentions = [], {}, 0
    for path in documentation_paths(root):
        relative = path.relative_to(root).as_posix()
        source = path.read_text(encoding="utf-8")
        visible, blocks, fence_errors = markdown(source)
        lines, raw = visible.splitlines(), source.splitlines()
        scopes = list(section_scopes(visible, relative))
        crosswalk = dict(crosswalk_rows(visible))
        for line, reason in fence_errors:
            issues.append(Issue("fence", relative, line, source.splitlines()[line - 1], reason))
        for line, body in blocks:
            profile, _ = scopes[line - 1]
            label = next((s for s in reversed(raw[:line - 1]) if s.strip()), "")
            named = re.fullmatch(r"\s*`(codex_\w+)`[：:]?\s*", label)
            reason = check_json(body, example_label(label, profile), name=named[1] if named else None)
            if reason:
                issues.append(Issue("json", relative, line, body, reason))
        for span in CODE_SPAN.finditer(visible):
            line = visible.count("\n", 0, span.start()) + 1
            profile, _ = scopes[line - 1]
            column = span.start() - visible.rfind("\n", 0, span.start()) - 1
            call = re.fullmatch(r"(codex_\w+)\s+(\{.*)", span[2], re.DOTALL)
            if call:
                selected = example_label(lines[line - 1][:column], profile)
                reason = check_json(call[2], selected, name=call[1])
                if reason:
                    issues.append(Issue("json", relative, line, span[2], reason))
            for name in TOOL.findall(span[2]):
                if not reference_known(name, lines[line - 1], column, profile, crosswalk=line in crosswalk):
                    issues.append(Issue("tool", relative, line, name, f"Unknown tool `{name}`"))
        prose = count_lines(visible)
        for line, context in enumerate(scopes, 1):
            for mention, profile, count, expected in tool_counts(prose[line - 1], *context):
                count_mentions += 1
                if count != expected:
                    issues.append(Issue("count", relative, line, mention,
                        f"Documented tool count {count} differs from {profile} catalog size {expected}"))
        for line, subject, target in markdown_links(visible):
            reason = None
            if target is None:
                reason = "Undefined Markdown reference or invalid link destination"
            else:
                parsed = urlsplit(target)
                if parsed.scheme or parsed.netloc:
                    continue  # Never fetch external links (including mailto:).
                local = unquote(parsed.path)
                resolved = (root / local.lstrip("/") if local.startswith("/") else path.parent / local).resolve() if local else path
                if root not in resolved.parents:
                    reason = f"Relative link leaves repository: {target}"
                elif not resolved.is_file():
                    reason = f"Relative link target is not an existing file: {target}"
                elif parsed.fragment:
                    if resolved.suffix.lower() not in {".md", ".markdown"}:
                        reason = f"Heading anchor targets a non-Markdown file: {target}"
                    else:
                        if resolved not in anchor_cache:
                            anchor_cache[resolved] = heading_anchors(markdown(resolved.read_text(encoding="utf-8"))[0])
                        if unquote(parsed.fragment) not in anchor_cache[resolved]:
                            reason = f"No GitHub heading anchor for {target}"
            if reason:
                issues.append(Issue("link", relative, line, subject, reason))
    if not count_mentions:
        issues.append(Issue("count", "README.md", 1, "missing tool count", "No documented tool count was checked"))
    return issues


class DocumentationContractTest(unittest.TestCase):
    def test_all_documentation_examples_names_counts_and_links(self):
        failures = unexpected_issues(documentation_issues(ROOT), KNOWN_ISSUES)
        self.assertFalse(failures, "\n".join(failures))

    def test_argument_examples_use_server_validation_and_specific_placeholders(self):
        for value in (
            {"task_id": "TASK", "view": "artifact", "artifact_id": "ARTIFACT", "offset": 0},
            {"task_id": "TASK_ID", "prompt": "Continue", "operation_id": "OPERATION_ID"},
            {"pending_request_id": "PENDING_ID", "response": {"decision": "decline"}},
            {"view": "outcome", "task_ids": ["TASK"], "cursors": {"TASK": "C"}},
        ):
            with self.subTest(value=value):
                self.assertIsNone(check_json(json.dumps(value)))
        for value in (
            {"task_id": "TASK", "unknown_argument": True},
            {"task_id": "TASK", "view": "artifact"},
            {"task_id": "TASK", "view": "result", "limit": 201},
            {"view": "outcome", "task_ids": ["TASK"], "cursors": {"OTHER": "C"}},
            {"prompt": "Continue", "operation_id": "OPERATION_ID"},
            {"task_id": "TASK", "prompt": "Continue", "request_id": "op"},
            {"request_id": "PENDING_ID", "response": {"decision": "decline"}},
            {"task_id": "TASK", "mode": "NOT_A_REAL_ENUM", "prompt": "Continue", "request_id": "op"},
            {"action": "create"}, {"task_id": "TASK", "wait_seconds": -1},
        ):
            with self.subTest(value=value):
                self.assertIsNotNone(check_json(json.dumps(value)))
        self.assertIsNotNone(check_json('{"wait_seconds": NaN}'))
        self.assertEqual(replace_placeholders("NOT_A_REAL_ENUM"), "NOT_A_REAL_ENUM")

    def test_profile_counts_are_local_to_each_mention_and_unqualified_means_full(self):
        full = len(catalog_for(MCP_MODERN_VERSION, "full"))
        core = len(catalog_for(MCP_MODERN_VERSION, "core"))
        self.assertGreater(full, core)
        with tempfile.TemporaryDirectory(dir=temp_root()) as temp:
            root = Path(temp)
            en, zh = root / "README.md", root / "README.zh-CN.md"
            en.write_text(f"| `full` ({full} tools) | `core` ({core} tools) |\n"
                          f"{full} `full` and {core} `core` tools. {full} MCP tools.\n", encoding="utf-8")
            zh.write_text(f"| `full`（{full} 个工具） | `core`（{core} 个工具） |\n"
                          f"{full} 个 `full` 工具和 {core} 个 `core` 工具。{core} 个核心工具。\n", encoding="utf-8")
            self.assertEqual(documentation_issues(root), [])
            en.write_text(f"`core` ({core + 1} tools). {core} tools.\n"
                          f"{core} `full` and {full} `core` tools.\n"
                          f"Hardcore ({core} tools).\n{core}\nMCP tools.\n", encoding="utf-8")
            zh.write_text(f"`core`（{core + 1} 个工具）。{core} 个工具。\n"
                          f"{core} 个 `full` 工具和 {full} 个 `core` 工具。\n", encoding="utf-8")
            issues = documentation_issues(root)
            self.assertEqual([(i.path, i.line) for i in issues],
                [(en.name, n) for n in (1, 1, 2, 2, 3, 4)] + [(zh.name, n) for n in (1, 1, 2, 2)])
            self.assertTrue(all(i.kind == "count" for i in issues))
            en.write_text("`999 tools`\n<!-- 999 tools -->\n", encoding="utf-8")
            zh.write_text("```text\n999 个工具\n```\n", encoding="utf-8")
            missing, = documentation_issues(root)
            self.assertEqual((missing.kind, missing.subject), ("count", "missing tool count"))

    def test_shorthand_counts_reject_each_independent_mutation(self):
        full, core, old_full, old_core = (len(descriptors(p)) for p in (
            ToolProfile.FULL, ToolProfile.CORE, ToolProfile.V04_FULL, ToolProfile.V04_CORE))
        for source, expected in (
            (f"`full` 为 `{full}` 个，`core` 为 `{core}` 个且限制范围，"
             f"显式 `v0.4-full` 为 `{old_full}` 个，显式 `v0.4-core` 为 `{old_core}` 个。", (full, core, old_full, old_core)),
            (f"`v0.4-full` and `v0.4-core` retain `{old_full}` and `{old_core}` `v0.4.0` public names.", (old_full, old_core)),
            (f"`v0.4-full` 和 `v0.4-core` 保留 `{old_full}` 个和 `{old_core}` 个公开名称。", (old_full, old_core)),
            (f"`--tool-profile v0.4-full` (`{old_full}`) and `--tool-profile v0.4-core` (`{old_core}`)", (old_full, old_core)),
            (f"`v0.4-full`（`{old_full}` 个）和 `v0.4-core`（`{old_core}` 个）", (old_full, old_core)),
            (f"发布标准的 `{full}` 工具 `full` 和 `{core}` 工具 `core` 目录", (full, core)),
            (f"`{full}` public tools on `full`, `{core}` on optional `core`", (full, core)),
            (f"`{full}`-tool default `full` and `{core}`-tool optional `core`", (full, core)),
            (f"`{full - core}` 个仅限full的工具", (full - core,)),
        ):
            def inspect(text):
                return [(n, size) for _, _, n, size in tool_counts(count_lines(text)[0])]

            with self.subTest(source=source):
                self.assertCountEqual(inspect(source), [(size, size) for size in expected])
                for match in re.finditer(r"`(\d+)`", source):
                    bad = source[:match.start(1)] + "999" + source[match.end(1):]
                    self.assertEqual([(n, size) for n, size in inspect(bad) if n != size], [(999, int(match[1]))])

    def test_nearest_profile_constrains_each_name_in_a_comparison(self):
        for source, correct, wrong in (
            ("Replace `codex_delegate` with canonical `codex_send`, retaining the internal `codex_delegate` operation.",
             "codex_send", "codex_delegate"),
            ("Replace `codex_delegate` with `codex_send`.", "codex_send", "codex_delegate"),
            ("标准 `codex_send` 替代 `codex_delegate`，内部路由到 `codex_delegate`。", "codex_send", "codex_delegate"),
            ("`v0.4-full` retains `codex_skills`, and `v0.4-core` retains `codex_models` only.",
             "codex_models", "codex_skills"),
            ("`v0.4-full` 保留 `codex_skills`，`v0.4-core` 仅保留 `codex_models`。", "codex_models", "codex_skills"),
            ("`v0.4-core` retains `codex_models` and `codex_diff`, unlike current `codex_options`.",
             "codex_diff", "codex_options"),
            ("`v0.4-full`保留`codex_skills`，`v0.4-core`仅保留`codex_models`。", "codex_models", "codex_skills"),
            ("`codex_models` on `v0.4-core`", "codex_models", "codex_skills"),
            ("`codex_archive` (which belonged to historical `v0.4-full` only, never `v0.4-core`)",
             "codex_archive", "codex_models"),
            ("仅属于历史 `v0.4-full`（从未属于 `v0.4-core`）的 `codex_archive`。", "codex_archive", "codex_models"),
        ):
            def invalid(text):
                return [span[2] for span in CODE_SPAN.finditer(text) if TOOL.fullmatch(span[2])
                        and not reference_known(span[2], text, span.start(), ToolProfile.FULL)]

            with self.subTest(source=source):
                self.assertEqual(invalid(source), [])
                self.assertEqual(invalid(source.replace(correct, wrong)), [wrong])

    def test_health_version_field_does_not_become_a_tool(self):
        for profile in ToolProfile:
            for source in ('`codex_status` `view: "health"` returns `bridge_version` (package), `codex_version`.',
                           '使用 `view: "health"`（默认），它会返回 `bridge_version`（当前版本）、`codex_version`。'):
                with self.subTest(profile=profile, source=source):
                    start = source.index("`codex_version`")
                    self.assertEqual(reference_known("codex_version", source, start, profile), not profile.legacy)
                    self.assertFalse(reference_known("codex_typo", source.replace("codex_version", "codex_typo"),
                                                     start, profile))
            for prefix in ("Call ", '`view: "limits"` returns ', '`codex_get` `view: "health"` returns ',
                           '`view: "health"` returns `bridge_version`. Call '):
                self.assertFalse(reference_known("codex_version", prefix + "`codex_version`", len(prefix), profile))
            call = '{"name":"codex_version","arguments":{}}'
            self.assertEqual(check_json(call, profile), f"Unknown tool `codex_version` on {profile}")

    def test_plan_examples_use_the_selected_broker_contract(self):
        node = {"id": "a", "action": "start", "target": {"project_id": "P"}, "prompt": "Inspect"}
        spec = {"version": 1, "name": "review", "nodes": [node]}
        for settings in (None, {"access": "read"}):
            if settings:
                node["settings"] = settings
            body = json.dumps({"spec": spec, "action": "submit", "operation_id": "K"})
            self.assertIsNone(check_json(body, "full", name="codex_plans"))
            self.assertEqual(check_json(body, "v0.4-full", name="codex_plans") is None, settings is None)
        preview = json.dumps({"spec": spec, "action": "validate"})
        self.assertIsNone(check_json(preview, "full", name="codex_plans"))
        for profile in ("core", "v0.4-full", "v0.4-core"):
            self.assertIsNotNone(check_json(preview, profile, name="codex_plans"))

    def test_examples_follow_each_public_selector_to_its_broker_contract(self):
        for profile in ToolProfile:
            for name in descriptors(profile):
                for selector, choice in profile.operations[name].choices.items():
                    with self.subTest(profile=profile, tool=name, selector=selector):
                        self.assertIsNone(check_json(json.dumps(choice.example), profile, name=name))
        for profile, name, args in (
            ("core", "codex_list", {"source": "native", "project_id": "PROJECT_ID"}),
            ("full", "codex_get", {"task_id": "TASK", "view": "result"}),
            ("full", "codex_options", {"kind": "capabilities"}),
            ("full", "codex_send", {"task_id": "TASK", "prompt": "Go", "request_id": "key"}),
            ("v0.4-core", "codex_usage", {}),
            ("v0.4-full", "codex_options", {"kind": "models"}),
            ("v0.4-full", "codex_sessions", {"action": "import", "thread_id": "N", "project_id": "P",
                                              "request_id": "K", "confirm_stopped": True, "access": "read"}),
            ("v0.4-full", "codex_review_request", {"request_id": "P", "pending_request_id": "Q"}),
            ("v0.4-full", "codex_get", {"task_id": "TASK", "view": "artifact"}),
        ):
            with self.subTest(profile=profile, tool=name, args=args):
                self.assertIsNotNone(check_json(json.dumps({"name": name, "arguments": args}), profile))

    def test_legacy_mentions_never_authorize_canonical_calls_or_invented_names(self):
        old = '{"task_id":"TASK","prompt":"Go","request_id":"K"}'
        with tempfile.TemporaryDirectory(dir=temp_root()) as temp:
            root = Path(temp)
            en, zh = root / "README.md", root / "README.zh-CN.md"
            en.write_text(f"`full` ({len(TOOLS)} tools)\n## `v0.4-core` examples\n"
                          f"`codex_delegate {old}`\n## Canonical examples\n"
                          "Legacy `v0.4-full` retains `codex_delegate`.\n"
                          f"`codex_send {old}`\n"
                          "`codex_get`:\n```json\n" + '{"task_id":"TASK","view":"result"}\n```\n'
                          "`v0.4-full`: `codex_missing`\n", encoding="utf-8")
            zh.write_text(f"`v0.4-full` 示例：\n```json\n{old}\n```\n"
                          f"```json\n{old}\n```\n"
                          "显式 `v0.4-core` 保留 `codex_review_request`。当前调用 `codex_delegate`。\n"
                          "| `codex_sessions` | `v0.4-core` | `codex_import` | `full` |\n"
                          "| `codex_delegate` | `v0.4-core` | `codex_delegate` | `core` |\n", encoding="utf-8")
            issues = documentation_issues(root)
            self.assertCountEqual([(issue.path, issue.line, issue.kind) for issue in issues], [
                (en.name, 6, "json"), (en.name, 8, "json"), (en.name, 11, "tool"),
                (zh.name, 5, "json"), (zh.name, 8, "tool"), (zh.name, 9, "tool"), (zh.name, 10, "tool")])

    def test_count_drift_stays_bound_to_legacy_release_or_dated_comparison(self):
        old_full, old_core = (len(descriptors(p)) for p in (ToolProfile.V04_FULL, ToolProfile.V04_CORE))
        with tempfile.TemporaryDirectory(dir=temp_root()) as temp:
            root = Path(temp)
            en, zh = root / "README.md", root / "README.zh-CN.md"
            en.write_text(f"`v0.4-full` ({old_full} tools), `v0.4-core` ({old_core} tools).\n"
                          f"`v0.4-core` ({old_full} tools), `full` ({old_full} tools).\n"
                          "### 2026-12-25 Stage 6 ordered comparisons\n"
                          f"| 1. Delegate | `{old_full - 1}` / `{old_core - 1}` | more |\n"
                          f"| 2. Limits | `{old_full - 1}` / `{old_core - 1}` | more |\n"
                          "UTF-8 MCP `2025-11-25` tools and instructions.\n", encoding="utf-8")
            zh.write_text(f"### 2026-12-25 第 5 阶段对比\n`full`（{old_full} 个工具）\n"
                          f"### 2026-12-25 第 6 阶段对比\n第 4 项对比（`{old_full - 2}` / `{old_core}` 个工具）。\n"
                          f"## 当前\n`core`（{old_core} 个工具）\n", encoding="utf-8")
            (root / "CHANGELOG.md").write_text(
                f"## 0.4.0\n### Added\n{old_full} tools. `codex_delegate`.\n"
                f"## 0.5.0\n{old_full} tools. `codex_delegate`.\n", encoding="utf-8")
            issues = documentation_issues(root)
            self.assertCountEqual([(i.path, i.line, i.kind) for i in issues], [
                ("CHANGELOG.md", 5, "count"), ("CHANGELOG.md", 5, "tool"),
                (en.name, 2, "count"), (en.name, 2, "count"), (en.name, 5, "count"),
                (zh.name, 4, "count"), (zh.name, 6, "count")])

    def test_non_argument_shapes_are_explicit_and_checked(self):
        valid = (
            {"mcpServers": {"codex": {"command": "py", "args": ["-3", "server.py", "serve"]}}},
            {"result_version": 1, "ok": True, "projects": []},
            {"result_version": 1, "ok": False, "error": {"code": "stale_turn", "message": "Refresh", "retryable": False,
                "uncertain": False, "next_steps": ["Refresh"], "ids": {"task_id": "TASK"}}},
            "...", {"...": "..."}, ["..."],
        )
        for value in valid:
            with self.subTest(value=value):
                self.assertIsNone(check_json(json.dumps(value)))
        for value in ({"something_else": {}}, {"mcpServers": {}}, {"mcpServers": {"codex": {"command": "py", "args": "serve"}}},
                {"result_version": 1, "ok": False, "error": {}}, {"result_version": 99, "ok": True}, {"example": "..."}):
            with self.subTest(value=value):
                self.assertIsNotNone(check_json(json.dumps(value)))

    def test_client_configuration_requires_current_or_explicitly_archived_profiles(self):
        self.assertFalse(valid_launch_profiles(["serve", "--tool-profile"]))
        self.assertFalse(valid_launch_profiles(["serve", "--tool-profile=v0.4-core"], ToolProfile.V04_FULL))
        for value in (*ToolProfile, "missing", ""):
            for args in (["--tool-profile", value], ["--tool-profile=" + value]):
                command = {"command": "py", "args": ["-3", "server.py", "serve", *args]}
                config = json.dumps({"mcpServers": {"codex": command}})
                with self.subTest(args=args):
                    self.assertEqual(check_json(config) is None, value in tuple(PublicProfile))
                    if value in (ToolProfile.V04_FULL, ToolProfile.V04_CORE):
                        self.assertIsNone(check_json(config, value))

    def test_journal_fragment_rejects_changed_scope_units_and_embedded_authority(self):
        args = {"task_id": "TASK", "after": 12, "view": "default",
                "include_descendants": True, "limit": 100, "requests_limit": 50}
        read = {"tool": "codex_events", "arguments": args, "unit": "sequence"}
        body = json.dumps({"next_reads": [read]})
        for profile in ToolProfile:
            with self.subTest(profile=profile):
                self.assertEqual(check_json(body, profile) is None, not profile.legacy)
                self.assertIsNotNone(check_json(body, profile, name="codex_events"))
        for change in ({"task_id": "other"}, {"after": 11}, {"after": 12.0}, {"event_offset": 0},
                       {"include_descendants": False}, {"include_descendants": 1}, {"view": "outcome"},
                       {"limit": 200}, {"requests_limit": 51}, {"response": {"decision": "accept"}}):
            with self.subTest(change=change):
                bad = {**read, "arguments": {**args, **change}}
                self.assertIsNotNone(check_json(json.dumps({"next_reads": [bad]})))
        for reads in ([], [read, read], [None], [dict(read, tool="codex_respond")],
                      [dict(read, grant=True)], [dict(read, unit="characters")],
                      [dict(read, arguments={"task_id": "TASK", "after": 12})]):
            with self.subTest(reads=reads):
                self.assertIsNotNone(check_json(json.dumps({"next_reads": reads})))
        self.assertIsNotNone(check_json(json.dumps({"next_reads": [read], "approve": True})))
        self.assertIsNotNone(check_json(body.replace('"tool":', '"tool": "codex_respond", "tool":')))

    def test_fences_comments_and_inline_code_do_not_create_links(self):
        source = '<!-- [bad](absent) -->\n```text\n[bad](absent)\n```\n   ```json\n{"task_id":"TASK"}\n   ```\n`[bad](absent)`\n[good](README.md)\n'
        visible, blocks, errors = markdown(source)
        self.assertEqual(errors, [])
        self.assertEqual(blocks, [(5, '{"task_id":"TASK"}\n')])
        self.assertEqual(list(markdown_links(visible)), [(9, "[good](README.md)", "README.md")])
        self.assertEqual(markdown("```json\n{}")[2], [(1, "Unclosed Markdown code fence")])

    def test_inline_reference_image_and_escaped_destinations(self):
        source = ('[inline](docs/a(b).md "title") ![image](<images/a b.png>)\n'
            '[full][Target] [target][] [Target] [undefined][missing]\n'
            '[target]: docs/example.md#heading "title"\n'
            r'[escaped](docs/a\(b\).md)' + '\n')
        links = list(markdown_links(source))
        self.assertEqual([target for _, _, target in links], ["docs/example.md#heading", "docs/a(b).md", "images/a b.png", "docs/example.md#heading",
            "docs/example.md#heading", "docs/example.md#heading", None, "docs/a(b).md"])

    def test_github_heading_rules_chinese_markup_and_duplicate_collisions(self):
        source = ('# Hello, **World**!\n# Hello, World!\n# Hello World-1\n'
            '# 以 Python 包安装（可选）\n## `request_id` and *forms*\n'
            'Setext &amp; <em>HTML</em>\n---\n# [Linked title](other.md)\n'
            '# Repeated\n# Repeated\n# Repeated-1\n# Repeated\n'
            '```md\n# hidden\n```\n')
        anchors = heading_anchors(markdown(source)[0])
        self.assertEqual(anchors, {"hello-world", "hello-world-1", "hello-world-1-1", "以-python-包安装可选",
            "request_id-and-forms", "setext--html", "linked-title", "repeated", "repeated-1", "repeated-1-1", "repeated-2"})
        self.assertEqual(heading_anchors("## Heading\n---\n## Heading\n\nMulti\nline\n===\n"),
            {"heading", "heading-1", "multi-line"})

    def test_known_issues_must_match_actual_failures_and_fail_when_fixed(self):
        problem = Issue("json", "docs/example.md", 12, '{"bad":true}', "Invalid example")
        marker = {problem.key: problem.reason}
        self.assertEqual(unexpected_issues([problem], marker), [])
        self.assertIn("stale known issue", unexpected_issues([], marker)[0])
        moved = Issue(problem.kind, problem.path, 99, problem.subject, problem.reason)
        self.assertEqual(unexpected_issues([moved], marker), [])
        different = Issue("json", problem.path, 12, '{"different":true}', problem.reason)
        self.assertEqual(len(unexpected_issues([different], marker)), 2)

    def test_dynamic_documents_targets_and_anchor_failures(self):
        with tempfile.TemporaryDirectory(dir=temp_root()) as temp:
            root = Path(temp)
            (root / "docs").mkdir()
            (root / "examples").mkdir()
            (root / "README.md").write_text(f'# Root\n{len(TOOLS)} tools\n[ok](docs/new.md#中文标题)\n[bad](#missing)\n[absent](none.md)\n', encoding="utf-8")
            (root / "README.zh-CN.md").write_text("# 中文\n[ok](README.md#root)\n", encoding="utf-8")
            (root / "docs" / "new.md").write_text('# 中文标题\n## Repeat\n## Repeat\n[ok](#repeat-1)\n[external](https://invalid.example/#absent)\n'
                '[encoded](#%E4%B8%AD%E6%96%87%E6%A0%87%E9%A2%98)\n[unused]: missing.md\n', encoding="utf-8")
            (root / "examples" / "new.markdown").write_text('```json\n{"task_id":"TASK","view":"result"}\n```\n`codex_typo`\n'
                '```json\n{"not_an_argument":true}\n```\n999 tools\n', encoding="utf-8")
            problems = documentation_issues(root)
            self.assertEqual([(issue.kind, issue.path, issue.line) for issue in problems], [
                ("link", "README.md", 4), ("link", "README.md", 5), ("link", "docs/new.md", 7),
                ("json", "examples/new.markdown", 5), ("tool", "examples/new.markdown", 4), ("count", "examples/new.markdown", 8)])

    def test_root_markdown_checks_examples_tools_links_and_anchors(self):
        with tempfile.TemporaryDirectory(dir=temp_root()) as temp:
            root = Path(temp)
            (root / "README.md").write_text(f"# Root\n{len(TOOLS)} tools\n", encoding="utf-8")
            (root / "README.zh-CN.md").write_text("# 中文\n", encoding="utf-8")
            (root / "CONTRIBUTING.md").write_text('```json\n{"not_an_argument":true}\n```\n`codex_not_a_tool`\n', encoding="utf-8")
            (root / "SECURITY.md").write_text("# Security\n[missing](absent.md)\n", encoding="utf-8")
            (root / "CHANGELOG.md").write_text("# Releases\n[missing](SECURITY.md#not-a-heading)\n[ok](README.zh-CN.md#中文)\n", encoding="utf-8")
            issues = documentation_issues(root)
            self.assertEqual([(issue.kind, issue.path, issue.line) for issue in issues], [
                ("link", "CHANGELOG.md", 2), ("json", "CONTRIBUTING.md", 1),
                ("tool", "CONTRIBUTING.md", 4), ("link", "SECURITY.md", 2)])


if __name__ == "__main__":
    unittest.main()
