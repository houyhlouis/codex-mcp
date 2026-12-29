"""Bind a pre-tag full wire capture to a later, independently saved Glama inspection."""

from datetime import datetime, timezone
from decimal import Decimal
import re

from scripts.audit_v050.public import BASE, DIMENSIONS, FIELDS, Page, collect_pages, descriptor, require
from .scores import (ARCHIVE, PROTOCOL, ROOT, SPEC, archive, canonical, decision, digest,
                     grade, historical, measure, parse, read, successors, tenth, values)

SERVER_NAME = "codex-local-mcp"
CAPABILITIES = {"tools": {"listChanged": False}}
RELEASE = "0.6.0"
LOADER = "routes/_public/mcp/servers/~namespace/~slug/_pages/"


def utc(value):
    require(isinstance(value, str) and value.endswith("Z") and "T" in value, "Expected UTC timestamp with Z")
    return datetime.fromisoformat(value)


def _wire(raw):
    frame = parse(raw)
    require(frame.keys() == {"jsonrpc", "id", "result"} and frame["jsonrpc"] == "2.0", "Expected MCP reply")
    return frame["result"]


def freeze(hello, listing, artifact_sha256, revision, tree):
    """The two input strings are exact stdio frames, including key order and LF."""
    require(all(re.fullmatch("[0-9a-f]{40}", value) for value in (revision, tree))
            and re.fullmatch("[0-9a-f]{64}", artifact_sha256), "Expected full Git and artifact digests")
    init, result = _wire(hello), _wire(listing)
    version = init["serverInfo"]["version"]
    require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) and
            init["serverInfo"] == {"name": SERVER_NAME, "version": version}, "Missing release identity")
    require(init.keys() == {"protocolVersion", "serverInfo", "instructions", "capabilities"}
            and init["protocolVersion"] == PROTOCOL and canonical(init["capabilities"]) == canonical(CAPABILITIES)
            and init["instructions"].strip(), "Unsupported discovery or empty instructions")
    tools = result["tools"]
    require(result.keys() == {"tools"} and isinstance(tools, list)
            and len({t["name"] for t in tools}) == len(tools), "Incomplete or duplicate tools")
    for tool in tools:
        require(tool.keys() <= set(FIELDS) and isinstance(tool["inputSchema"], dict)
                and tool["description"].strip() and isinstance(tool["outputSchema"], dict)
                and (tool.get("title") is None or isinstance(tool["title"], str))
                and (tool.get("annotations") is None or isinstance(tool["annotations"], dict)),
                "Invalid release descriptor")
    result["tools"] = [descriptor(t) for t in tools]
    routes = successors(t["name"] for t in tools)
    return {"format": 1, "profile": "full", "protocol": PROTOCOL, "version": version,
            "revision": revision, "tree": tree, "artifact_sha256": artifact_sha256, "successors": routes,
            "catalog_sha256": digest(canonical(result)), "instructions_sha256": digest(init["instructions"].encode()),
            "hello_sha256": digest(hello.encode()), "listing_sha256": digest(listing.encode()),
            "hello": hello, "listing": listing}


def check_manifest(manifest):
    expected = freeze(*(manifest[k] for k in ("hello", "listing", "artifact_sha256", "revision", "tree")))
    require(canonical(manifest) == canonical(expected), "Manifest does not match capture")
    tools = [descriptor(t) for t in _wire(manifest["listing"])["tools"]]
    return tools, _wire(manifest["hello"])["instructions"].encode()


def identity(manifest):
    return {k: v for k, v in manifest.items() if k not in ("hello", "listing", "successors")}


def _origin(page, name):
    path = "schema" if name == "schema" else "tools/" + name
    url = "https://glama.ai" + BASE + "/" + path
    route = "schema" if name == "schema" else "tools/~toolName"
    server = page.data["mcpServer"]
    require(page.route == LOADER + route + "/_route", f"Unexpected loader for {name}")
    require(server["uid"] == "o36pgozue1" and type(server["id"]) is int and server["id"] == 138677
            and server["repository"]["githubRepository"]["fullName"] == "houyhlouis/codex-mcp",
            f"Wrong public server identity for {name}")
    meta = page.data["meta"]
    require(page.canonical_urls == page.og_urls == [url]
            == [m["href"] for m in meta if m.get("rel") == "canonical"]
            == [m["content"] for m in meta if m.get("property") == "og:url"], f"Wrong URL for {name}")
    return url


def _binding(directory, manifest, manifest_sha256, published_at, spec, files):
    require(manifest_sha256 == digest(canonical(manifest)), "Missing or changed pre-tag manifest digest")
    tools, instructions = check_manifest(manifest)
    require(manifest["version"] == RELEASE, "Wrong intended release")
    require(isinstance(spec, str) and spec.strip(), "Missing reviewed specification")
    require(utc(published_at) <= datetime.now(timezone.utc), "Release has not been published")
    expected = {"schema.html", *(t["name"] + ".html" for t in tools)}
    actual = {p.name for p in directory.iterdir() if p.suffix.lower() == ".html"}
    require(isinstance(files, dict) and files.keys() == expected == actual, "Wrong capture file set")
    binding = {"version": RELEASE, "manifest_sha256": manifest_sha256, "published_at": published_at, "spec": spec}
    return tools, instructions, binding


def inventory(directory, *, manifest, manifest_sha256, published_at, spec, times):
    """The original observer retains this digest separately. File mtimes are not acquisition evidence."""
    tools, _, binding = _binding(directory, manifest, manifest_sha256, published_at, spec, times)
    pages = {}
    for filename, acquired in times.items():
        page = Page(directory / filename, count=len(tools))
        name = filename.removesuffix(".html")
        url = _origin(page, name)
        require(utc(published_at) <= utc(page.source["rendered_at"]) <= utc(acquired) <= datetime.now(timezone.utc),
                f"Unordered UTC observations for {name}")
        if name != "schema":
            require(page.data["schemaChangelog"][0]["releaseVersion"] == RELEASE, f"Stale release for {name}")
        pages[filename] = {"url": url, "acquired_at": acquired, "html_sha256": page.source["html_sha256"]}
    return {**binding, "pages": pages}


def check_aggregate(result, panel):
    metrics = result["metrics"]
    for key, expected in (("definition_quality", metrics["quality"]), ("coherence", metrics["coherence"]),
                          ("overall", metrics["overall"]), ("minimum", metrics["minimum"]),
                          ("mean", tenth(metrics["mean"]))):
        value = panel[key]
        if key in ("definition_quality", "coherence", "overall"):
            letter, value = value
            require(letter == grade(expected), f"Inconsistent {key} grade")
        require(type(value) in (float, int) and Decimal(str(value)) == expected, f"Inconsistent {key} score")


def _visible(page, name, score):
    words = page.words
    server = name == "schema"
    if server:
        count = score["scoredToolCount"]
        i = words.index("Scored")
        require(words[i + 1:i + 5] == [utc(score["scoredAt"]).strftime("%Y-%m-%d %H:%M"),
                                      "across", str(count), "tools"], "Stale displayed score time or count")
        require(words[words.index("Protocol revision") + 1] == PROTOCOL and
                canonical(parse(words[words.index("tools") + 1])) == canonical(CAPABILITIES["tools"])
                and "No prompts" in words and "No resources" in words, "Visible capabilities changed")
        instructions = words[words.index("Instructions") + 2:words.index("Capabilities")]
        require("\n\n".join(instructions) == page.data["schema"]["instructions"].strip(),
                "Visible instructions differ")
    else:
        tool = page.data["mcpServerTool"]
        require(words[words.index("Instructions") + 1] == tool["description"] and
                ("Read-only" in words[:words.index("Instructions")]) ==
                ((tool.get("annotations") or {}).get("readOnlyHint") is True), "Visible tool details differ")
    for row in score["coherenceJustifications" if server else "justifications"].values():
        require(row["justification"].strip() in words[words.index("TDQS"):], "Missing displayed justification")


def compare(panels, *, spec, archived=False):
    """Call only after identity and visible/structured checks. Retain unrecognized disagreements."""
    tools = panels["tools"]
    result = measure(tools, panels["server_dimensions"])
    report = {"status": "unverified", "panels": panels, "calculated": result, "reported_spec": spec,
              "comparison_spec": SPEC, "scored_commit": None, "per_tool_score_times": None}
    if spec != SPEC and not archived:
        return {**report, "reason": "Spec changed or unknown. Review comparability and rerate both archives separately."}
    if result["rounding_exceptions"] and not archived:
        return {**report, "reason": "Unreviewed per-tool rounding differences"}
    try:
        check_aggregate(result, {**panels, "overall": [panels["overall_grade"], panels["overall_score"]]})
    except ValueError as error:
        return {**report, "reason": str(error)}
    targets = decision([values(tools, result)], tools)
    deltas = {}
    for version in ("0.4.0", "0.5.0"):
        old = historical(version)
        deltas[version] = {key: {k: v - old[key][k] for k, v in result[key].items() if k in old[key]}
                           for key in ("metrics", "scores")}
    return {**report, "status": "achieved" if targets["met"] else "below target",
            "targets": targets, "delta_vs": deltas}


def inspect(directory, *, manifest=None, manifest_sha256=None, published_at=None, retrieval=None,
            retrieval_sha256=None, spec=None, archived=False):
    if archived:
        require(all(v is None for v in (manifest, manifest_sha256, published_at, retrieval, retrieval_sha256, spec)),
                "The archive cannot verify a new release")
        release, frozen = archive("0.5.0")
        tools = read(ROOT / release["catalog"], release["catalog_sha256"])["tools"]
        instructions = (ARCHIVE / "instructions-full.txt").read_bytes()
        version, spec = "0.5.0", None
    else:
        require(isinstance(retrieval, dict) and retrieval_sha256 == digest(canonical(retrieval)),
                "Missing or changed independent retrieval digest")
        files = retrieval.get("pages")
        tools, instructions, binding = _binding(directory, manifest, manifest_sha256, published_at, spec, files)
        require(retrieval == {**binding, "pages": files}, "Capture does not match the release or reviewed spec")
        version = RELEASE

    tiers = {}
    claims = set()
    identity_checks = {}

    def observe(page, name, score):
        url = _origin(page, name)
        if not archived:
            record = files[name + ".html"]
            require(record == {"url": url, "acquired_at": record["acquired_at"],
                               "html_sha256": page.source["html_sha256"]}, f"Capture mismatch for {name}")
        _visible(page, name, score)
        for obj in (page.data, score):
            for key in ("specVersion", "tdqsSpecVersion"):
                if key in obj:
                    claims.add(obj[key])
        if name == "schema":
            tiers.update((row["name"], row["tier"]) for row in page.data["tools"])
            identity_checks.update(grade=score["overallTier"])
        else:
            siblings = page.data["siblingMcpServerTools"]
            require([row["name"] for row in siblings] == page.links and
                    sorted(page.links) == sorted(tiers.keys() - {name}) and
                    all(row["tier"] == tiers[row["name"]] for row in siblings), f"Stale siblings on {name}")
        server = page.data["mcpServer"]
        require(server["scores"]["quality"] == identity_checks["grade"], f"Different overall grade on {name}")

    panels = collect_pages(directory, tools, instructions, version, observe=observe)
    if archived:
        require(canonical(panels) == canonical(frozen), "Historical page digests changed")
    else:
        require(panels["catalog_sha256"] == manifest["catalog_sha256"]
                and panels["instructions_sha256"] == manifest["instructions_sha256"], "Wrong release")
        scored = utc(panels["scored_at_as_displayed"])
        for name, row in {"schema": panels, **panels["tools"]}.items():
            retrieved = files[name + ".html"]["acquired_at"]
            require(utc(published_at) <= utc(row.get("observed_at", published_at)) <= scored
                    <= utc(row["rendered_at"]) <= utc(retrieved) <= datetime.now(timezone.utc),
                    f"Stale or unordered UTC observations for {name}")
            row["retrieved_at"] = retrieved
    for row in panels["tools"].values():
        require(sorted(row["flags"]) == sorted(DIMENSIONS[k] for k, v in row["dimensions"].items() if v < 3),
                "Visible low scores and flags disagree")
    if claims and claims != {spec}:
        comparison = {"status": "unverified", "panels": panels, "reason": "Conflicting spec versions. Rerate archives."}
    else:
        comparison = compare(panels, spec=spec, archived=archived)
    return {**comparison, "scope": "historical" if archived else "published", "version": version,
            "manifest_sha256": manifest_sha256, "retrieval_sha256": retrieval_sha256,
            "release_source": identity(manifest) if manifest else None,
            "published_at": published_at,
            "release_objective": "unverified" if archived else comparison["status"]}
