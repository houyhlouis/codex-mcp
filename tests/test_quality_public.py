"""Exercise the offline reader with deliberately synthetic, unscorable saved pages."""

from contextlib import redirect_stdout
from copy import deepcopy
from html import escape
import io
import json
from pathlib import Path
import tempfile
import unittest

from scripts.audit_v050.public import BASE, DIMENSIONS, SERVER, collect_pages
from scripts.quality.__main__ import main
from scripts.quality.public import CAPABILITIES, PROTOCOL, SERVER_NAME, check_manifest, freeze, inspect, inventory
from scripts.quality.reference import control
from scripts.quality.scores import canonical, digest, parse, read, write

STAMP = "2026-01-01T00:00:00Z"


def manifest(tools, instructions="Synthetic input only"):
    def frame(result):
        return canonical({"jsonrpc": "2.0", "id": 1, "result": result}).decode() + "\n"

    hello = frame({"protocolVersion": PROTOCOL, "capabilities": CAPABILITIES, "instructions": instructions,
                   "serverInfo": {"name": SERVER_NAME, "version": "0.6.0"}})
    return freeze(hello, frame({"tools": tools}), "a" * 64, "b" * 40, "c" * 40)


def html(route, words, links):
    table = []

    def store(value):
        if value is None:
            return -5
        i = len(table)
        table.append(None)
        if isinstance(value, dict):
            value = {"_" + str(store(k)): store(v) for k, v in value.items()}
        elif isinstance(value, list):
            value = [store(v) for v in value]
        table[i] = value
        return i

    server = "schema" in route
    loader = "routes/_public/mcp/servers/~namespace/~slug/_pages/"
    loader += "schema/_route" if server else "tools/~toolName/_route"
    url = "https://glama.ai" + BASE + ("/schema" if server else "/tools/" + route["mcpServerTool"]["name"])
    route["meta"] = [{"rel": "canonical", "href": url}, {"property": "og:url", "content": url}]
    store({"loaderData": {loader: route, "root": {"renderedAt": 1767225600000}}})
    visible = "".join(f"<span>{escape(str(w))}</span>" for w in words)
    visible += "".join(f'<a href="{BASE}/tools/{n}"></a>' for n in links)
    payload = json.dumps(json.dumps(table))
    return (f'<link rel="canonical" href="{url}"/><meta property="og:url" content="{url}"/>'
            f'{visible}<time datetime="{STAMP}"></time>'
            f'<script>window.__reactRouterContext.streamController.enqueue({payload})</script>')


def synthetic_pages(directory, tools):
    # The fake spec is intentionally incomparable, and the panel misses all thresholds.
    schema = {"protocolVersion": PROTOCOL, "capabilities": CAPABILITIES, "instructions": "Synthetic input only",
              "prompts": None, "resources": None}
    server = {"namespace": {"slug": "houyhlouis"}, "slug": "codex-mcp", "toolCount": len(tools),
              "uid": "o36pgozue1", "id": 138677, "scores": {"quality": "D"},
              "repository": {"githubRepository": {"fullName": "houyhlouis/codex-mcp"}}}
    entries = [{"name": t["name"], "tier": "D", "description": t["description"]} for t in tools]
    names = [t["name"] for t in tools]

    def quality(grade, labels, key):
        grade[key] = {}
        words = ["TDQS", "D", 1, "/5.0"]
        for label, field in labels.items():
            start, *tail = field.split("_")
            grade[start + "".join(k.title() for k in tail)] = 1
            grade[key][field] = {"score": 1, "justification": "synthetic " + field}
            words.extend([label, 1, "/5", "synthetic " + field])
        return words

    score = {"overallTier": "D", "overallScore": 1, "scoredToolCount": len(names), "toolCount": len(names),
             "scoredAt": STAMP, "descriptionQualityTier": "D", "descriptionQualityScore": 1,
             "coherenceTier": "D", "coherenceScore": 1, "meanTdqs": 1, "minTdqs": 1, "specVersion": "synthetic"}
    words = ["Instructions", "Testing", schema["instructions"], "Capabilities", "Protocol revision", PROTOCOL,
             "tools", '{"listChanged":false}', "No prompts", "No resources"]
    for entry in entries:
        words.extend(entry.values())
    words.extend(quality(score, SERVER, "coherenceJustifications"))
    words.extend(["Scored", "2026-01-01 00:00", "across", len(names), "tools"])
    route = {"schema": schema, "tools": entries, "mcpServer": server, "sidebarData": {"serverQualityScore": score}}
    (directory / "schema.html").write_text(html(route, words, names), encoding="utf-8")
    for tool in tools:
        name = tool["name"]
        score = {"tier": "D", "tdqs": 1, "smells": list(DIMENSIONS.values())}
        words = [name, "Instructions", tool["description"], "Added", "v", "0.6.0"]
        words.extend(quality(score, DIMENSIONS, "justifications"))
        siblings = [row for row in entries if row["name"] != name]
        route = {"mcpServer": server, "mcpServerTool": {"annotations": None, "title": None, **tool},
                 "qualityScore": score, "siblingMcpServerTools": siblings,
                 "schemaChangelog": [{"releaseVersion": "0.6.0", "observedAt": STAMP, "type": "added"}]}
        page = html(route, words, [r["name"] for r in siblings])
        (directory / (name + ".html")).write_text(page, encoding="utf-8")
    return {n + ".html": STAMP for n in ["schema", *names]}


class QualityPublicTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.tools = [{"name": t["name"], "description": "Input only " + t["name"],
                       "inputSchema": {"default": None}, "outputSchema": {"type": "object"}}
                      for t in control("0.5.0")[0]]

    def test_manifest_raw_wire_hashes_json_types_and_coverage(self):
        frozen = manifest(self.tools)
        self.assertEqual(check_manifest(frozen)[0], self.tools)
        with_nulls = manifest([{**t, "annotations": None, "title": None} for t in self.tools])
        self.assertEqual(check_manifest(with_nulls)[0], self.tools)
        self.assertEqual(with_nulls["catalog_sha256"], frozen["catalog_sha256"])
        self.assertNotEqual(with_nulls["listing_sha256"], frozen["listing_sha256"])
        for patch in ({"profile": "core"}, {"catalog_sha256": "0" * 64}, {"listing": frozen["listing"][:-1]},
                      {"hello": frozen["hello"].replace("false", "0")}, {"version": "0.5.0"}):
            with self.assertRaises(ValueError):
                check_manifest({**frozen, **patch})
        for tools in (self.tools[1:], self.tools + self.tools[:1], control("0.5.0", "core")[0]):
            with self.assertRaises(ValueError):
                manifest(tools)
        for raw in ('{"grade":"A","grade":"B"}', '{"score":NaN}', '{"score":1e999}'):
            with self.assertRaises(ValueError):
                parse(raw)

    def test_cli_requires_separately_retained_manifest_digest(self):
        target = self.directory / "release.json"
        sealed = write(target, manifest(self.tools))
        self.assertEqual(read(target, sealed)["profile"], "full")
        args = ["public", "--manifest", str(target), "--pages", str(self.directory), "--spec", "1.2",
                "--sha256", "f" * 64, "--published-at", STAMP, "--retrieval", "missing.json",
                "--retrieval-sha256", "1" * 64]
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(args), 2)
        self.assertIn("Digest mismatch", json.loads(out.getvalue())["reason"])

    def capture(self):
        times = synthetic_pages(self.directory, self.tools)
        frozen = manifest(self.tools)
        source = {"manifest": frozen, "manifest_sha256": digest(canonical(frozen)), "published_at": STAMP, "spec": "1.2"}
        retrieval = inventory(self.directory, times=times, **source)
        return {**source, "retrieval": retrieval, "retrieval_sha256": digest(canonical(retrieval))}

    def test_real_html_parser_cross_checks_saved_pages_and_chronology(self):
        options = self.capture()
        result = inspect(self.directory, **options)
        self.assertEqual(result["status"], "unverified")
        self.assertIn("spec", result["reason"])
        self.assertEqual(result["panels"]["catalog_sha256"], options["manifest"]["catalog_sha256"])
        changed = deepcopy(options["retrieval"])
        changed["pages"]["schema.html"]["acquired_at"] = "2025-12-31T12:00:00Z"
        with self.assertRaisesRegex(ValueError, "UTC"):
            inspect(self.directory, **{**options, "retrieval": changed, "retrieval_sha256": digest(canonical(changed))})
        page = self.directory / (self.tools[0]["name"] + ".html")
        original = page.read_text(encoding="utf-8")
        for old, new in (("0.6.0</span>", "0.5.0</span>"), ("D</span>", "A</span>"),
                         ("1</span><span>/5.0", "4</span><span>/5.0"), ("<span>1</span><span>/5<", "<span>2</span><span>/5<"),
                         ("<span>Input only", "<span>Stale")):
            self.assertIn(old, original)
            page.write_text(original.replace(old, new, 1), encoding="utf-8")
            with self.subTest(old=old), self.assertRaises(ValueError):
                inspect(self.directory, **options)
        page.unlink()
        with self.assertRaisesRegex(ValueError, "file set"):
            inspect(self.directory, **options)

    def test_independent_capture_binds_release_spec_every_url_and_original_bytes(self):
        options = self.capture()
        for change in ({"retrieval_sha256": None}, {"retrieval_sha256": "a" * 64}, {"manifest_sha256": None},
                       {"published_at": "2026-01-02T00:00:00Z"}, {"spec": "1.3"}, {"retrieval": {}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                inspect(self.directory, **{**options, **change})
        for key, value in (("version", "0.5.0"), ("manifest_sha256", "0" * 64), ("spec", "1.3"),
                           ("pages", {}), ("url", "https://example.invalid"), ("html_sha256", "0" * 64)):
            changed = deepcopy(options["retrieval"])
            if key in ("url", "html_sha256"):
                changed["pages"]["schema.html"][key] = value
            else:
                changed[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                inspect(self.directory, **{**options, "retrieval": changed, "retrieval_sha256": digest(canonical(changed))})
        new = self.directory / "extra.html"
        new.touch()
        with self.assertRaisesRegex(ValueError, "file set"):
            inspect(self.directory, **options)
        new.unlink()
        for filename in ("schema.html", self.tools[-1]["name"] + ".html"):
            file = self.directory / filename
            raw = file.read_bytes()
            file.write_bytes(raw + b" ")
            with self.assertRaisesRegex(ValueError, "Capture mismatch"):
                inspect(self.directory, **options)
            file.write_bytes(raw)

    def test_synthetic_router_unrelated_server_or_wrong_release_cannot_be_sealed(self):
        times = synthetic_pages(self.directory, self.tools)
        frozen = manifest(self.tools)
        params = {"manifest": frozen, "manifest_sha256": digest(canonical(frozen)), "times": times,
                  "published_at": STAMP, "spec": "1.2"}
        for filename in ("schema.html", self.tools[0]["name"] + ".html"):
            file = self.directory / filename
            raw = file.read_bytes()
            for old, new in ((b"routes/_public/", b"synthetic/"), (b'rel="canonical"', b'rel="other"'),
                             (b'property="og:url"', b'property="og:other"'), (b"o36pgozue1", b"synthetic"),
                             (b"138677", b"138678"), (b"houyhlouis/codex-mcp", b"unknown/repository")):
                self.assertIn(old, raw)
                file.write_bytes(raw.replace(old, new))
                with self.subTest(filename=filename, old=old), self.assertRaises(ValueError):
                    inventory(self.directory, **params)
            file.write_bytes(raw)
        other = freeze(frozen["hello"].replace("0.6.0", "0.5.0"), frozen["listing"], "a"*64, "b"*40, "c"*40)
        with self.assertRaisesRegex(ValueError, "intended release"):
            inventory(self.directory, **{**params, "manifest": other, "manifest_sha256": digest(canonical(other))})

    def test_cli_does_not_derive_the_observers_digest(self):
        times = synthetic_pages(self.directory, self.tools)
        file = self.directory / "release.json"
        sealed = write(file, manifest(self.tools))
        clock = self.directory / "times.json"
        write(clock, times)
        capture = self.directory / "capture.json"
        flags = ["--pages", str(self.directory), "--manifest", str(file), "--sha256", sealed,
                 "--published-at", STAMP, "--spec", "1.2"]
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["inventory", *flags, "--times", str(clock), "--out", str(capture)]), 0)
        retained = json.loads(out.getvalue())["retrieval_sha256"]
        self.assertEqual(retained, digest(capture.read_bytes()))
        for extra, reason in (([], "retrieval-sha256"), (["--retrieval-sha256", "0"*64], "Digest mismatch"),
                              (["--retrieval-sha256", retained], "Conflicting spec")):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(["public", *flags, "--retrieval", str(capture), *extra]), 2)
            self.assertIn(reason, json.loads(out.getvalue())["reason"])

    def test_count_not_hard_coded_and_all_six_descriptor_fields(self):
        tools = self.tools[:2]
        synthetic_pages(self.directory, tools)
        instructions = b"Synthetic input only"
        result = collect_pages(self.directory, tools, instructions, "0.6.0")
        self.assertEqual(result["scored_tool_count"], 2)
        self.assertEqual(result["catalog_sha256"], digest(canonical({"tools": tools})))
        for key, value in (("name", "codex_missing"), ("title", "New"), ("description", "Changed"),
                           ("inputSchema", {}), ("outputSchema", {}), ("annotations", {"readOnlyHint": True})):
            changed = deepcopy(tools)
            changed[0][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                collect_pages(self.directory, changed, instructions, "0.6.0")
        with self.assertRaises(ValueError):
            collect_pages(self.directory, tools, instructions + b"\n", "0.6.0")
