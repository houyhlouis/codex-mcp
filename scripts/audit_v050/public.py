"""Verify the December 2026 Glama capture offline. No HTML or JavaScript is executed."""

from datetime import datetime, timezone
from html.parser import HTMLParser
import json

from .capture import compact, digest, save

BASE = "/mcp/servers/houyhlouis/codex-mcp"
FIELDS = ("name", "title", "description", "inputSchema", "outputSchema", "annotations")
DIMENSIONS = {"Purpose": "purpose_clarity", "Usage Guidelines": "usage_guidelines",
              "Behavior": "behavioral_transparency", "Parameters": "parameter_semantics",
              "Conciseness": "conciseness_structure", "Completeness": "contextual_completeness"}
SERVER = {"Disambiguation": "disambiguation", "Naming Consistency": "naming_consistency",
          "Tool Count": "tool_count_appropriateness", "Completeness": "completeness"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def decode_route(text):
    """Only decode the plain indexed JSON graph used in these particular snapshots."""
    prefix = "window.__reactRouterContext.streamController.enqueue("
    require(text.count(prefix) == 1, "Expected a single router payload")
    table = json.loads(json.JSONDecoder().raw_decode(text.split(prefix)[1])[0])

    def unpack(index):
        if index == -5:  # JSON null. Never convert other negative sentinels.
            return None
        require(type(index) is int and 0 <= index < len(table), "Unknown router reference")
        item = table[index]
        if isinstance(item, dict):
            return {unpack(int(key.removeprefix("_"))): unpack(value) for key, value in item.items()}
        if isinstance(item, list):
            return [unpack(value) for value in item]
        return item

    loaders = unpack(0)["loaderData"]
    route, = [value for name, value in loaders.items() if name.endswith("/_route")]
    when = datetime.fromtimestamp(loaders["root"]["renderedAt"] / 1000, tz=timezone.utc)
    return route, when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Page(HTMLParser):
    """Read displayed panel values independently from the routed JSON."""

    def __init__(self, path):
        super().__init__()
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        self.words, self.links, self.times = [], [], []
        self.feed(text)
        self.close()
        self.data, rendered = decode_route(text)
        self.source = {"html_sha256": digest(raw), "rendered_at": rendered}
        server = self.data["mcpServer"]
        require((server["namespace"]["slug"], server["slug"], server["toolCount"]) ==
                ("houyhlouis", "codex-mcp", 29), "Unexpected server or incomplete catalog")

    def handle_data(self, data):
        if data.strip():
            self.words.append(data.strip())

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "time":
            self.times.append(attrs["datetime"])
        if tag == "a" and attrs.get("href", "").startswith(BASE + "/tools/"):
            self.links.append(attrs["href"].removeprefix(BASE + "/tools/"))

    def panel(self, quality, *, server=False):
        require(self.words.count("TDQS") == 1, "Missing or ambiguous TDQS panel")
        panel = self.words[self.words.index("TDQS") + 1:]
        grade, score, scale = panel[:3]
        expected = ("overallTier", "overallScore") if server else ("tier", "tdqs")
        require((grade, float(score), scale) == (quality[expected[0]], quality[expected[1]], "/5.0"),
                "Displayed TDQS grade or score disagrees with page data")
        reasoning = quality["coherenceJustifications" if server else "justifications"]
        dimensions = {}
        for label, key in (SERVER if server else DIMENSIONS).items():
            require(panel.count(label) == 1, f"Missing or ambiguous score for {label}")
            i = panel.index(label)
            field, *suffix = key.split("_")
            name = field + "".join(word.title() for word in suffix)
            value = quality[name]
            require(type(value) is int and 1 <= value <= 5 and reasoning[key]["score"] == value
                    and panel[i + 1:i + 3] == [str(value), "/5"], f"Dimension mismatch for {label}")
            dimensions[label] = value
        return {"grade": grade, "score": float(score), "dimensions": dimensions,
                "assessment_sha256": digest(compact(quality, sort=True))}


def descriptor(tool):
    """Drop optional nulls at the top level only. Preserve all nested nulls."""
    return {key: tool[key] for key in FIELDS if key in ("name", "inputSchema") or tool.get(key) is not None}


def inspect_pages(directory, output):
    index = Page(directory / "schema.html")
    schema = index.data["schema"].copy()
    instructions = (output / "instructions-full.txt").read_bytes()
    require(schema.pop("instructions").encode() == instructions, "Server instructions changed")
    expected = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {"listChanged": False}},
                "prompts": None, "resources": None}
    require(compact(schema, sort=True) == compact(expected, sort=True), "Server protocol or capabilities changed")
    quality = index.data["sidebarData"]["serverQualityScore"]
    aggregate = index.panel(quality, server=True)
    require(quality["scoredToolCount"] == quality["toolCount"] == 29
            and index.times == [quality["scoredAt"]], "Incomplete or undated server score")
    tools = json.loads((output / "tools-list-full.json").read_bytes())["tools"]
    local = {tool["name"]: tool for tool in tools}
    summaries = index.data["tools"]
    require(len(local) == len(tools) == 29 and sorted(index.links) == sorted(local) and
            index.links == [tool["name"] for tool in summaries], "Index or tool links differ from release")
    public, panels = {}, {}
    for entry in summaries:
        name = entry["name"]
        page = Page(directory / (name + ".html"))
        observed = descriptor(page.data["mcpServerTool"])
        if compact(observed, sort=True) != compact(local[name], sort=True):
            raise ValueError(f"Public fields changed for {name}")
        public[name] = observed
        change = page.data["schemaChangelog"][0]
        version = change["releaseVersion"]
        require(version == "0.5.0" and change["observedAt"] == page.times[0]
                and change["type"] in ("added", "changed") and version in page.words,
                f"Stale release or inconsistent observation date for {name}")
        position = page.words.index(version)
        require(position >= 2 and page.words[position - 2].lower() == change["type"]
                and page.words[position - 1] == "v", f"Visible release history mismatch for {name}")
        scores = page.data["qualityScore"]
        i = index.words.index(name)
        require(index.words[i + 1:i + 3] == [scores["tier"], observed["description"]]
                == [entry["tier"], entry["description"]], f"Index differs from detail for {name}")
        panels[name] = {**page.panel(scores), "flags": scores["smells"],
                        "descriptor_sha256": digest(compact(observed, sort=True)),
                        "change": change["type"], "observed_at": change["observedAt"],
                        "release_version": change["releaseVersion"], **page.source}

    def catalog(order):
        return digest(compact({"tools": [public[name] for name in order]}, sort=True))

    save(output / "panels.json", {
        "source_url": "https://glama.ai" + BASE + "/schema", **index.source,
        "profile": "full", "protocol": schema["protocolVersion"], "capabilities": schema["capabilities"],
        "prompts": schema["prompts"], "resources": schema["resources"], "fields": list(FIELDS),
        "catalog_sha256": catalog(local), "sorted_catalog_sha256": catalog(sorted(local)),
        "instructions_sha256": digest(instructions), "scored_at_as_displayed": quality["scoredAt"],
        "schema_version_observed": "v0.5.0", "timezone": "UTC", "scored_commit": None,
        "scored_tool_count": quality["scoredToolCount"], "overall_score": aggregate["score"],
        "overall_grade": aggregate["grade"], "server_dimensions": aggregate["dimensions"],
        "assessment_sha256": aggregate["assessment_sha256"],
        "definition_quality": [quality["descriptionQualityTier"], quality["descriptionQualityScore"]],
        "coherence": [quality["coherenceTier"], quality["coherenceScore"]],
        "mean": quality["meanTdqs"], "minimum": quality["minTdqs"], "tools": panels,
    })
