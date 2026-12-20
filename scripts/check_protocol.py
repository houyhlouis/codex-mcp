#!/usr/bin/env python3
"""Check sample and actual fake-backend wire shapes against installed Codex schemas.

Outbound and inbound fake frames, including native RPC results, are fully
validated. Consumed-field contracts and guarded extensions are checked as well.
Optional development dependency: jsonschema. Each native command gets a fresh
empty home. --stdio-smoke adds an account-free initialize and config/read
exchange to --version and app-server generate-json-schema.
Full generated schemas stay in a temporary directory. --report FILE saves the
version, compatibility status, bundle SHA-256, drift class and next steps.
Drift classes:
  pinned       Tested version, matching bundle hash, all checks passed.
  compatible   Untested version, checked shapes passed. See optional gaps.
  breaking     A shape failed validation or a tested bundle changed.
  unsupported  The version is below the minimum or could not be parsed.
  error        The check could not run to completion.
Regenerate ALL pinned fixtures after a wire, tool-schema or adapter change:
  python3 scripts/check_protocol.py --codex /absolute/path/to/codex --update-fixtures
This refreshes native frames/schema, the shared MCP catalog, every revision,
the complete result/error registry snapshot and structural incident examples.
Only a tested Codex build may regenerate fixtures; each changed file is reported.
"""
import argparse
import asyncio
import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import jsonschema
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT7

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from codex_local_mcp.contract import (CODEX_TESTED_VERSIONS, MCP_VERSIONS, NATIVE_METHODS, NATIVE_NOTIFICATIONS, REQUIRED, OPTIONAL,
    NATIVE_SERVER_REQUESTS, SERVER_RESPONSE_SCHEMAS, NATIVE_RESPONSE_SCHEMAS, INBOUND_FIELDS, INBOUND_ITEM_FIELDS, INBOUND_OPTIONAL_EXTENSIONS,
    VERSION_REQUIRED, codex_compatibility, parse_codex_version)
from codex_local_mcp.platforms import executable_argv
from codex_local_mcp.probe_environment import probe_environment
from scripts.protocol_stdio import ProbeFailure, run_stdio_smoke, smoke_report
from tests.native_wire import capture_native_wire
from tests.mcp_wire import CATALOG_FIXTURE, capture_mcp_wire, revision_fixture
from codex_local_mcp.tools import TOOLS
from codex_local_mcp.security import BridgeError


FIXTURES = REPO / "tests" / "fixtures"
HASH_FIXTURE = "native-schema-hashes.json"
# An empty registry resolves local fragment references without retrieving URLs.
LOCAL_SCHEMAS = Registry()
SCHEMA_ERRORS = (LookupError, ValueError, TypeError, AttributeError, RecursionError, jsonschema.ValidationError,
                 jsonschema.SchemaError, Unresolvable)


class SchemaProblem(ValueError):
    """A structural diagnostic constructed from bridge-owned names only."""


def schema_failure(exc):
    # Native const values, enum choices and descriptions may appear even in
    # the first line of a validator exception. Keep the fixture path and rule.
    if isinstance(exc, jsonschema.ValidationError):
        path = ".".join(map(str, exc.absolute_path)) or "root"
        rule = exc.validator if exc.validator in jsonschema.Draft7Validator.VALIDATORS else "schema"
        return f"{path} failed the {rule} check"
    if isinstance(exc, SchemaProblem) or type(exc) is LookupError:
        return str(exc)
    return f"Invalid schema ({type(exc).__name__})"


def schema_bundle_sha256(directory):
    """Hash sorted UTF-8 relative POSIX paths and file bytes, each prefixed by its uint64 big-endian length."""
    root = Path(directory)
    names = sorted(path.relative_to(root).as_posix() for path in root.rglob("*.json") if path.is_file())
    if not names:
        raise ValueError("Codex generated no JSON schema files")
    digest = hashlib.sha256()
    for name in names:
        for data in (name.encode("utf-8"), (root / name).read_bytes()):
            digest.update(len(data).to_bytes(8, "big"))
            digest.update(data)
    return digest.hexdigest()


def native_command(binary):
    # Preserve relative --codex paths when changing to an empty working directory.
    if os.path.dirname(binary):
        binary = os.path.abspath(binary)
    return executable_argv(binary)


def run_codex(binary, *args, timeout):
    with tempfile.TemporaryDirectory(prefix="cdp-") as root:
        env = probe_environment(Path(root))
        return subprocess.run([*native_command(binary), *args], cwd=root, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE if args == ("--version",) else subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, text=True, encoding="utf-8", check=True, timeout=timeout)


def representative_samples():
    return {
        "InitializeParams": {"clientInfo": {"name": "codex_local_mcp", "title": "Codex Local MCP", "version": "0.1.1"}, "capabilities": {"experimentalApi": True}},
        "ThreadStartParams": {"cwd": "/tmp/project", "permissions": "local_mcp_write_test", "runtimeWorkspaceRoots": ["/tmp/project"],
            "approvalPolicy": "on-request", "model": "catalog-model", "ephemeral": False,
            "dynamicTools": [{"type": "function", "name": "ask_parent", "description": "Ask parent", "inputSchema": {"type": "object"}}]},
        "ThreadResumeParams": {"threadId": "thread", "cwd": "/tmp/project", "permissions": "local_mcp_write_test",
            "runtimeWorkspaceRoots": ["/tmp/project"], "approvalPolicy": "on-request", "excludeTurns": True},
        "TurnStartParams": {"threadId": "thread", "input": [{"type": "text", "text": "task", "text_elements": []}], "permissions": "local_mcp_write_test", "effort": "medium"},
        "TurnSteerParams": {"threadId": "thread", "expectedTurnId": "turn", "input": [{"type": "text", "text": "steer", "text_elements": []}]},
        "TurnInterruptParams": {"threadId": "thread", "turnId": "turn"},
        "ModelListParams": {"limit": 100, "cursor": None},
        "GetAccountParams": {"refreshToken": False},
        "ConfigReadParams": {"cwd": "/tmp/project", "includeLayers": False},
        "ThreadTurnsListParams": {"threadId": "thread", "limit": 50, "sortDirection": "asc", "itemsView": "summary", "cursor": None},
        "ThreadItemsListParams": {"threadId": "thread", "turnId": "turn", "limit": 50, "sortDirection": "asc", "cursor": None},
        "CommandExecutionRequestApprovalResponse": {"decision": "cancel"},
        "FileChangeRequestApprovalResponse": {"decision": "accept"},
        "PermissionsRequestApprovalResponse": {"permissions": {"network": {"enabled": True}}, "scope": "turn"},
        "ToolRequestUserInputResponse": {"answers": {"question": {"answers": ["answer"]}}},
        "DynamicToolCallResponse": {"success": True, "contentItems": [{"type": "inputText", "text": "answer"}]},
        "McpServerElicitationRequestResponse": {"action": "decline", "content": None},
        "ThreadSettingsUpdateParams": {"threadId": "thread", "approvalsReviewer": "auto_review", "collaborationMode": {"mode": "plan", "settings": {"model": "catalog-model", "reasoning_effort": "medium", "developer_instructions": None}}},
        "TurnSettingsUpdateParams": {"threadId": "thread", "turnId": "turn", "approvalsReviewer": "auto_review", "effort": "high"},
        "ThreadForkParams": {"threadId": "thread", "permissions": "local_mcp_write_test", "runtimeWorkspaceRoots": ["/tmp/project"], "excludeTurns": True, "deferGoalContinuation": True, "ephemeral": False},
        "ThreadSetNameParams": {"threadId": "thread", "name": "Renamed"},
        "ThreadArchiveParams": {"threadId": "thread"},
        "ThreadUnarchiveParams": {"threadId": "thread"},
        "ThreadDeleteParams": {"threadId": "thread"},
        "ThreadCompactStartParams": {"threadId": "thread"},
        "ThreadRevertParams": {"threadId": "thread", "beforeTurnId": "turn"},
        "ThreadQueueAddParams": {"threadId": "thread", "clientUserMessageId": "client", "input": [{"type": "text", "text": "queued"}]},
        "ThreadQueueListParams": {"threadId": "thread", "cursor": None, "limit": 50},
        "ThreadQueueUpdateParams": {"threadId": "thread", "queuedSubmissionId": "queued", "input": [{"type": "text", "text": "updated"}]},
        "ThreadQueueDeleteParams": {"threadId": "thread", "queuedSubmissionId": "queued"},
        "ThreadQueueReorderParams": {"threadId": "thread", "queuedSubmissionIds": ["one", "two"]},
        "ThreadQueueStartParams": {"threadId": "thread", "queuedSubmissionId": "queued"},
        "ReviewStartParams": {"threadId": "thread", "delivery": "inline", "target": {"type": "custom", "instructions": "Review"}},
        "ThreadBackgroundTerminalsListParams": {"threadId": "thread", "cursor": None, "limit": 50},
        "ThreadBackgroundTerminalsTerminateParams": {"threadId": "thread", "processId": "process"},
        "ThreadBackgroundTerminalsCleanParams": {"threadId": "thread"},
        "ThreadGoalSetParams": {"threadId": "thread", "objective": "Explicitly requested goal", "status": "paused", "origin": "user", "tokenBudget": 2000},
        "ThreadGoalGetParams": {"threadId": "thread"},
        "ThreadGoalClearParams": {"threadId": "thread", "origin": "user"},
        "SkillsListParams": {"cwds": ["/tmp/project"], "forceReload": False},
        "ThreadListParams": {"ancestorThreadId": "thread", "sourceKinds": ["subAgent", "subAgentThreadSpawn"], "limit": 50, "cursor": None},
        "ThreadReadParams": {"threadId": "thread", "includeTurns": False},
    }


def check_document(schema):
    """Reject malformed documents and unresolved refs, even in an unused branch."""
    try:
        jsonschema.Draft7Validator.check_schema(schema)
    except jsonschema.SchemaError:
        raise SchemaProblem("Malformed Draft 7 schema") from None
    pending = [DRAFT7.create_resource(schema)]
    while pending:
        resource = pending.pop()
        node = resource.contents
        if isinstance(node, dict):
            if "$schema" in node and node["$schema"].rstrip("#") not in (
                    "http://json-schema.org/draft-07/schema", "https://json-schema.org/draft-07/schema"):
                raise SchemaProblem("Unsupported schema dialect")
            if "$ref" in node:
                ref = node["$ref"]
                if (not ref.startswith("#/definitions/")
                        or ref.removeprefix("#/definitions/") not in schema.get("definitions", {})):
                    raise SchemaProblem("Unresolvable schema reference")
        pending.extend(resource.subresources())


def validate_sample(schema, sample):
    """Check Draft 7 and require a declaration for every supplied top-level key.

    Alternatives must actually match, and may not borrow properties from one
    another. Conjunctive constraints (including sibling keywords) apply together.
    """
    validator = jsonschema.Draft7Validator(schema, registry=LOCAL_SCHEMAS)
    validator.validate(sample)

    def declarations(node):
        if isinstance(node, bool):
            return {frozenset()}
        if "$ref" in node:
            return declarations(schema["definitions"][node["$ref"].removeprefix("#/definitions/")])
        # Bound combinations by subsets of the supplied fields, even when
        # many alternative branches declare the same or unrelated properties.
        choices = {frozenset(sample.keys() & node.get("properties", {}).keys())}
        for child in node.get("allOf", []):
            fields = declarations(child)
            choices = {a | b for a in choices for b in fields}
        for kind in ("oneOf", "anyOf"):
            if kind in node:
                fields = {keys for child in node[kind] if validator.evolve(schema=child).is_valid(sample)
                          for keys in declarations(child)}
                choices = {a | b for a in choices for b in fields}
        return choices

    if not any(sample.keys() <= fields for fields in declarations(schema)):
        raise SchemaProblem("Unknown fields in the matching schema branch")


class SchemaIndex:
    def __init__(self, directory):
        self.files = {}
        for path in Path(directory).rglob("*.json"):
            self.files.setdefault(path.stem, []).append(path)
        self.documents = {}
        self.branches = {}

    def document(self, name):
        if name not in self.documents:
            files = self.files.get(name, [])
            if len(files) != 1:
                raise LookupError(f"Expected exactly one {name} schema, got {len(files)}")
            schema = json.loads(files[0].read_text(encoding="utf-8"))
            check_document(schema)
            self.documents[name] = schema
        return self.documents[name]

    def methods(self, name):
        """Only a complete, unambiguous method inventory proves absence."""
        if name not in self.branches:
            document = self.document(name)
            validator = jsonschema.Draft7Validator(document, registry=LOCAL_SCHEMAS)
            methods = {}
            for branch in document["oneOf"]:
                discriminator = branch["properties"]["method"]
                values = discriminator.get("enum")
                # Draft 7 ignores all siblings of $ref, even an apparent enum.
                if (not isinstance(values, list) or not values
                        or any("$ref" in node for node in (document, branch, discriminator))):
                    raise SchemaProblem(f"Unsupported {name} method declaration")
                accepts = validator.evolve(schema=discriminator)
                for method in values:
                    if not isinstance(method, str) or not method.strip() or not accepts.is_valid(method):
                        raise SchemaProblem(f"Invalid {name} method declaration")
                    if method in methods:
                        raise SchemaProblem(f"Ambiguous {name} method declaration")
                    methods[method] = branch
            self.branches[name] = methods
        return self.branches[name]

    def wire_schema(self, key):
        direction, kind, method = key.split(":", 2)
        if kind == "error":
            return self.document("JSONRPCError")
        if kind == "response":
            response = self.document((NATIVE_RESPONSE_SCHEMAS if direction == "inbound" else SERVER_RESPONSE_SCHEMAS)[method])
            return {"type": "object", "required": ["id", "result"], "properties": {
                "id": self.document("RequestId"), "result": {k: v for k, v in response.items() if k != "definitions"}},
                "definitions": response.get("definitions", {})}
        name = {("outbound", "request"): "ClientRequest", ("outbound", "notification"): "ClientNotification",
                ("inbound", "request"): "ServerRequest", ("inbound", "notification"): "ServerNotification"}[direction, kind]
        document = self.document(name)
        branch = self.methods(name).get(method)
        if branch is None:
            raise LookupError(f"No {name} schema for {method}")
        common = {k: v for k, v in document.items() if k not in ("oneOf", "definitions")}
        return {"allOf": [common, branch], "definitions": document.get("definitions", {})}


def wire_shapes(fixture):
    pending = {}
    for frame in fixture["messages"]:
        direction, message = frame["direction"], frame["message"]
        if "method" in message:
            kind = "request" if "id" in message else "notification"
            method = message["method"]
            if direction == "inbound" and kind == "request":
                pending[message["id"]] = method
        elif direction == "outbound" and "error" in message:
            kind, method = "error", pending.pop(message["id"], "unknown")
        elif direction == "outbound" and "result" in message:
            kind, method = "response", pending.pop(message["id"])
        elif direction == "inbound" and "reply_to" in frame:
            kind, method = "error" if "error" in message else "response", frame["reply_to"]
        else:
            raise ValueError(f"Unexpected recorded frame: {direction}")
        yield f"{direction}:{kind}:{method}", message


def json_type(value):
    return {type(None): "null", bool: "boolean", int: "integer", float: "number",
            str: "string", list: "array", dict: "object"}[type(value)]


def schema_nodes(root, node, seen=()):
    if isinstance(node, bool):
        if node:
            yield {}
        return
    reference = node.get("$ref")
    if reference:
        if not reference.startswith("#/definitions/"):
            raise SchemaProblem("Unsupported schema reference")
        if reference not in seen:
            yield from schema_nodes(root, root["definitions"][reference.split("/")[-1]], (*seen, reference))
        return
    yield node
    for kind in ("allOf", "oneOf", "anyOf"):
        for child in node.get(kind, []):
            yield from schema_nodes(root, child, seen)


def field_schema_types(root, path):
    nodes = [root]
    for part in path:
        found = []
        for parent in nodes:
            for node in schema_nodes(root, parent):
                child = node.get("items") if part == "*" else node.get("properties", {}).get(part)
                if isinstance(child, (dict, bool)):
                    found.append(child)
        nodes = found
    types = set()
    for parent in nodes:
        for node in schema_nodes(root, parent):
            kind = node.get("type")
            if kind:
                types.update(kind if isinstance(kind, list) else [kind])
            elif not node or set(node) <= {"title", "description"}:
                types.update(("null", "boolean", "integer", "number", "string", "array", "object"))
    return types


def field_values(value, path):
    if not path:
        return [value]
    part, *rest = path
    if part == "*" and isinstance(value, list):
        return [found for item in value for found in field_values(item, rest)]
    if isinstance(value, dict) and part in value:
        return field_values(value[part], rest)
    return [MISSING]


MISSING = object()


def check_inbound_contract(key, message, schema):
    method = message["method"]
    if method not in INBOUND_FIELDS:
        raise LookupError(f"No consumed-field contract for {method}")
    fields = {"method": "string", "params": "object"}
    if "id" in message:
        fields["id"] = "integer|string"
    for path, kind in INBOUND_FIELDS[method].items():
        fields[("?params." + path[1:]) if path.startswith("?") else ("params." + path)] = kind
    item = message.get("params", {}).get("item", {})
    for path, kind in INBOUND_ITEM_FIELDS.get(item.get("type"), {}).items():
        fields[("?params.item." + path[1:]) if path.startswith("?") else ("params.item." + path)] = kind
    for raw_path, expected in fields.items():
        optional = raw_path.startswith("?")
        path = raw_path.lstrip("?").split(".")
        native_types = field_schema_types(schema, path)
        accepted = set(expected.split("|"))
        if not native_types.intersection(accepted):
            raise SchemaProblem(f"Consumed field {'.'.join(path)} is absent or has an incompatible native schema type")
        for value in field_values(message, path):
            if value is MISSING:
                if not optional:
                    raise SchemaProblem(f"Fake frame lacks consumed field {'.'.join(path)}")
            elif json_type(value) not in accepted or json_type(value) not in native_types:
                raise SchemaProblem(f"Fake field {'.'.join(path)} has an incompatible type: {json_type(value)}")
    extensions = []
    for path, kinds in INBOUND_OPTIONAL_EXTENSIONS.get(method, {}).items():
        full_path = ("params." + path).split(".")
        native_types = field_schema_types(schema, full_path)
        for value in field_values(message, full_path):
            if value is not MISSING:
                if json_type(value) not in kinds.split("|") or (native_types and json_type(value) not in native_types):
                    raise SchemaProblem(f"Guarded optional field {path} has an incompatible type")
                if not native_types:
                    extensions.append(f"params.{path} ({json_type(value)}; guarded optional extension, not declared by native schema)")
    return extensions


def validate_wire(fixture, schema_for, label, output=print, *, unavailable=()):
    checked = {"outbound": set(), "inbound": set()}
    counts = {"outbound": 0, "inbound": 0}
    unchecked, failures, omissions, extensions = [], [], set(), set()
    skipped, failed = set(), set()
    for key, message in wire_shapes(fixture):
        direction = key.split(":", 1)[0]
        if key in unavailable:
            skipped.add(key)
            continue
        try:
            schema = schema_for(key)
        except LookupError as exc:
            reason = f"{key}: {schema_failure(exc)}"
            unchecked.append(reason)
            if key != "inbound:request:future/unknownApproval":
                failed.add(key)
                failures.append(reason)
            output(f"UNCHECKED {label} {reason}" + (" (intentional fail-closed probe)" if key.endswith(":future/unknownApproval") else ""))
            continue
        except SCHEMA_ERRORS as exc:
            failure = f"{key}: {schema_failure(exc)}"
            failed.add(key)
            failures.append(failure)
            output(f"FAILED {label} {failure}")
            continue
        try:
            jsonschema.Draft7Validator(schema, registry=LOCAL_SCHEMAS).validate(message)
            if direction == "inbound" and "method" in message:
                extensions.update(f"{key} {field}" for field in check_inbound_contract(key, message, schema))
        except SCHEMA_ERRORS as exc:
            failure = f"{key}: {schema_failure(exc)}"
            failed.add(key)
            failures.append(failure)
            output(f"FAILED {label} {failure}")
        else:
            counts[direction] += 1
            checked[direction].add(key)
    for direction in ("outbound", "inbound"):
        mode = "fully validated"
        output(f"{label} {direction}: {counts[direction]} messages, {len(checked[direction])} shapes {mode}")
    for omission in sorted(omissions):
        output(f"FAKE OMITS {label} {omission}")
    for extension in sorted(extensions):
        output(f"FAKE EXTENSION {label} {extension}")
    for key in sorted(skipped):
        output(f"OPTIONAL ABSENT {label} {key}")
    output(f"{label} unchecked: {len(unchecked)}; failures: {len(failures)}")
    return {"counts": counts, "shapes": checked, "unchecked": unchecked, "failures": failures,
            "failed_shapes": failed, "optional_absent": skipped,
            "fake_schema_omissions": sorted(omissions), "fake_extensions": sorted(extensions)}


def schema_subset(index, keys, version):
    definitions, schemas = {}, {}

    def strip(value):
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                if key in ("description", "title", "$schema"):
                    continue
                if key in ("properties", "definitions", "patternProperties"):
                    result[key] = {name: strip(child) for name, child in item.items()}
                elif key in ("const", "enum", "default", "examples"):
                    result[key] = item
                else:
                    result[key] = strip(item)
            return result
        return [strip(item) for item in value] if isinstance(value, list) else value

    def collect(schema, local):
        if isinstance(schema, dict):
            reference = schema.get("$ref", "")
            if isinstance(reference, str) and reference.startswith("#/definitions/"):
                name = reference[len("#/definitions/"):]
                value = strip(local[name])
                if name in definitions:
                    if definitions[name] != value:
                        raise ValueError(f"Conflicting generated definition: {name}")
                else:
                    definitions[name] = value
                    collect(value, local)
            for key, value in schema.items():
                if key not in ("const", "enum", "default", "examples"):
                    collect(value, local)
        elif isinstance(schema, list):
            for value in schema:
                collect(value, local)

    for key in sorted(keys):
        schema = strip(copy.deepcopy(index.wire_schema(key)))
        local = schema.pop("definitions", {})
        collect(schema, local)
        schemas[key] = schema
    return {"format": 1, "codex_version": version,
            "generated_by": "codex app-server generate-json-schema --experimental",
            "scope": "Recorded wire shapes and transitive definitions; schema descriptions and titles removed",
            "schemas": schemas, "definitions": definitions}


def pinned_schema(document, key):
    return {"allOf": [document["schemas"][key]], "definitions": document["definitions"]}


def method_inventories():
    yield "ClientRequest", "outbound:request", NATIVE_METHODS
    yield "ServerRequest", "inbound:request", NATIVE_SERVER_REQUESTS
    yield "ClientNotification", "outbound:notification", {m: r for m, r in NATIVE_NOTIFICATIONS.items() if m == "initialized"}
    yield "ServerNotification", "inbound:notification", {m: r for m, r in NATIVE_NOTIFICATIONS.items() if m != "initialized"}


def report_unrecorded(fixture, output=print, *, supplemental_keys=(), required_failures=None):
    keys = {key for key, _ in wire_shapes(fixture)}
    missing = []
    for _, prefix, inventory in method_inventories():
        kind = prefix.split(":")[1]
        for method, requirement in inventory.items():
            key = f"{prefix}:{method}"
            if key not in keys:
                output(f"NOT RECORDED {requirement} {kind} {method}: no representative offline flow emitted this shape")
                if requirement == REQUIRED and key not in supplemental_keys:
                    missing.append(f"No validation sample for required {kind} {method}")
                    if required_failures is not None:
                        required_failures.add(key)
    return missing


def refresh_fixtures(live, subset, mcp, directory=None, output=print, *, schema_sha256=None):
    directory = directory or FIXTURES
    documents = {"native-wire.json": live, "native-schema.json": subset,
                 CATALOG_FIXTURE: {"format": 1, "source": "MCP tools/list result; shared by every supported revision", "tools": TOOLS}}
    documents.update({f"mcp-{version}.json": revision_fixture(transcript) for version, transcript in mcp.items()})
    documents["result-contract.json"] = {"result_version": 1, "errors": {code: {
        "when": row[0], "retryable": row[1], "uncertain": row[2], "next_steps": list(row[3])} for code, row in BridgeError.CODES.items()}}
    from tests.incident_samples import sample_incidents
    documents.update(sample_incidents())
    if schema_sha256 is not None:
        path = directory / HASH_FIXTURE
        hashes = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        hashes[parse_codex_version(subset["codex_version"]).version] = schema_sha256
        documents[HASH_FIXTURE] = hashes
    directory.mkdir(parents=True, exist_ok=True)
    for name, document in documents.items():
        path = directory / name
        compact = name == "native-schema.json"
        data = (json.dumps(document, sort_keys=True, **({"separators": (",", ":")} if compact else {"indent": 2})) + "\n").encode("utf-8")
        old = path.read_bytes() if path.exists() else b""
        if old == data:
            output(f"UNCHANGED {name} ({len(data)} bytes)")
        else:
            path.write_bytes(data)
            before = hashlib.sha256(old).hexdigest()[:12] if old else "absent"
            output(f"UPDATED {name}: {len(old)} -> {len(data)} bytes; sha256 {before} -> {hashlib.sha256(data).hexdigest()[:12]}")


async def capture_mcp_revisions():
    return {version: await capture_mcp_wire(version) for version in MCP_VERSIONS}


def inventory_coverage(index, strict, checks, failures):
    """Scope exceptions to missing methods in a valid, matching inventory."""
    required, absent, unexercised, failed = set(), set(), set(), set()
    missing = {REQUIRED: [], OPTIONAL: []}
    for name, prefix, inventory in method_inventories():
        if not inventory:
            continue
        try:
            methods = index.methods(name)
        except SCHEMA_ERRORS as exc:
            failures.append(f"{name}: invalid method inventory ({schema_failure(exc)})")
            methods = None
        for method, policy in inventory.items():
            key = f"{prefix}:{method}"
            # Parameter and response schemas on this ABI share a base name.
            # Only skip a companion document when the file is actually absent.
            companions = {}
            if name == "ClientRequest":
                response = NATIVE_RESPONSE_SCHEMAS[method]
                params = response.removesuffix("Response") + "Params"
                companions = {params: params, f"inbound:response:{method}": response}
            elif name == "ServerRequest":
                response = SERVER_RESPONSE_SCHEMAS[method]
                companions = {response: response, f"outbound:response:{method}": response}
            if policy == REQUIRED:
                required.update((key, *companions))
                if name == "ClientRequest":
                    required.add(f"inbound:error:{method}")
                elif name == "ServerRequest":
                    required.add(f"outbound:error:{method}")
            if methods is None:
                continue
            if method in methods:
                unexercised.add(key)
                continue
            missing[policy].append(method)
            if policy == REQUIRED or strict:
                failed.add(key)
                failures.append(f"Missing {policy} {key}")
            else:
                print(f"OPTIONAL ABSENT {key}")
                absent.add(key)
                absent.update(shape for shape, document in companions.items() if document not in index.files)
    checks["required_methods_missing"] = sorted(missing[REQUIRED])
    checks["optional_methods_missing"] = sorted(missing[OPTIONAL])
    return required, absent, unexercised, failed


def validate_generated(index, version, update_fixtures, schema_sha256, *, checks=None):
    checks = {} if checks is None else checks
    raw_count, raw_shapes, failures = 0, set(), []
    strict = update_fixtures or codex_compatibility(version)["status"] != "untested"
    required, absent, unexercised, failed = inventory_coverage(index, strict, checks, failures)
    raw_skipped = set()

    def validate_raw(key, message):
        nonlocal raw_count
        if key == "inbound:request:future/unknownApproval":
            return
        if key in absent:
            raw_skipped.add(key)
            return
        unexercised.discard(key)
        try:
            jsonschema.Draft7Validator(index.wire_schema(key), registry=LOCAL_SCHEMAS).validate(message)
        except SCHEMA_ERRORS as exc:
            failed.add(key)
            failures.append(f"raw {key}: {schema_failure(exc)}")
        else:
            raw_count += 1
            raw_shapes.add(key)

    live = asyncio.run(capture_native_wire(validate_raw))
    checks["raw_inbound"] = {"messages": raw_count, "shapes": len(raw_shapes), "optional_absent": sorted(raw_skipped)}
    print(f"Raw inbound: {raw_count} messages, {len(raw_shapes)} shapes fully validated; intermediate observation replies are not pinned")
    samples = representative_samples()
    passed = 0
    for name, sample in samples.items():
        if name in absent:
            print(f"OPTIONAL ABSENT sample {name}")
            continue
        try:
            validate_sample(index.document(name), sample)
        except SCHEMA_ERRORS as exc:
            failed.add(name)
            failures.append(f"{name}: {schema_failure(exc)}")
        else:
            passed += 1
            print(name, "OK")
    checks["samples"] = {"passed": passed, "total": len(samples), "optional_absent": sorted(samples.keys() & absent)}
    print(f"Validated {passed}/{len(samples)} representative protocol shapes")

    def check_wire(fixture, label):
        result = validate_wire(fixture, index.wire_schema, label, unavailable=absent)
        failures.extend(f"{label} {failure}" for failure in result["failures"])
        failed.update(result["failed_shapes"])
        unexercised.difference_update(key for key, _ in wire_shapes(fixture))
        checks[label] = {"messages": result["counts"],
                         "shapes": {key: len(value) for key, value in result["shapes"].items()},
                         "optional_absent": sorted(result["optional_absent"]),
                         "unchecked": sorted(set(result["unchecked"]))}
        return result["shapes"]

    shapes = check_wire(live, "live")

    # These required notifications have no representative flow in the capture.
    supplemental = {"messages": [
        {"direction": "inbound", "message": {"method": "error", "params": {
            "threadId": "thread", "turnId": "turn", "error": {"message": "failed"}, "willRetry": False}}},
        {"direction": "inbound", "message": {"method": "item/fileChange/patchUpdated", "params": {
            "threadId": "thread", "turnId": "turn", "itemId": "item",
            "changes": [{"path": "file", "kind": {"type": "add"}, "diff": "+text"}]}}},
    ]}
    extra = check_wire(supplemental, "supplemental")
    failures.extend(report_unrecorded(live, supplemental_keys=extra["inbound"], required_failures=failed))
    if update_fixtures:
        if not failures:
            subset = schema_subset(index, shapes["outbound"] | shapes["inbound"], version)
            refresh_fixtures(live, subset, asyncio.run(capture_mcp_revisions()), schema_sha256=schema_sha256)
    else:
        stored = json.loads((FIXTURES / "native-wire.json").read_text(encoding="utf-8"))
        check_wire(stored, "recorded")
    checks["required_abi_failures"] = sorted(failed & required)
    checks["unexercised_shapes"] = sorted(unexercised)
    return failures


def validate_stdio(index, key, message):
    try:
        jsonschema.Draft7Validator(index.wire_schema(key), registry=LOCAL_SCHEMAS).validate(message)
    except SCHEMA_ERRORS:
        # ValidationError may contain the entire native configuration.
        raise ProbeFailure("schema_mismatch") from None


def main(binary, update_fixtures=False, report_path=None, *, stdio_smoke=False):
    version = status = reason = schema_sha256 = None
    drift = "error"
    failures = []
    checks = {}
    smoke = smoke_report(stdio_smoke)
    phase = "Version check"
    try:
        raw_version = run_codex(binary, "--version", timeout=10).stdout.strip()
        compatibility = codex_compatibility(raw_version)
        status, reason = compatibility["status"], compatibility["reason"]
        try:
            parse_codex_version(raw_version)
            version = raw_version
        except ValueError:
            reason = f"Unrecognised Codex version. {VERSION_REQUIRED}"
        if status == "unsupported":
            drift = "unsupported"
        elif update_fixtures and status != "tested":
            failures.append("Only a tested Codex version may update pinned fixtures")
        else:
            with tempfile.TemporaryDirectory(prefix="codex-schema-") as directory:
                phase = "Schema generation"
                run_codex(binary, "app-server", "generate-json-schema", "--experimental", "--out", directory, timeout=60)
                schema_sha256 = schema_bundle_sha256(directory)
                index = SchemaIndex(directory)
                if stdio_smoke:
                    phase = "Stdio smoke"
                    asyncio.run(run_stdio_smoke(native_command(binary), lambda key, message: validate_stdio(index, key, message), smoke))
                    if smoke["status"] != "passed":
                        failures.append(f"Stdio smoke failed ({smoke['failure']})")
                phase = "Schema and fixture validation"
                failures.extend(validate_generated(index, version, update_fixtures and not failures, schema_sha256, checks=checks))
                if status == "tested" and not update_fixtures:
                    pins = json.loads((FIXTURES / HASH_FIXTURE).read_text(encoding="utf-8"))
                    tested_version = parse_codex_version(version).version
                    if tested_version not in pins:
                        failures.append(f"No reviewed schema SHA-256 for tested Codex {tested_version} in {HASH_FIXTURE}. "
                                        "Review the schema and use --update-fixtures with the tested CLI to record it.")
                        raise ValueError
                    if schema_sha256 != pins[tested_version]:
                        failures.append(f"Schema SHA-256 mismatch for Codex {tested_version}. "
                                        f"Expected {pins[tested_version]}, generated {schema_sha256}")
                drift = "pinned" if status == "tested" else "compatible"
                if failures:
                    drift = "breaking"
                if smoke["failure"] in ("transport_error", "timeout", "cleanup_failed", "process_exit"):
                    drift = "error"
    except Exception as exc:
        # Keep a report even if the CLI, fixture capture or local filesystem failed.
        drift = "error"
        failures.append(f"{phase} failed ({type(exc).__name__})")

    install = f"Install the tested Codex CLI ({', '.join(CODEX_TESTED_VERSIONS)}) and rerun the check."
    steps = {"unsupported": [install],
             "breaking": ["Report the failing checks with the Codex version and schema SHA-256.", install,
                          "For an intentional change, review it and refresh the fixtures with --update-fixtures using a tested CLI."],
             "error": ["Check the reported error and the CLI path supplied to --codex.", install]}.get(drift, [])
    report = {"codex_version": version, "compatibility_status": status, "compatibility_reason": reason,
              "schema_sha256": schema_sha256, "drift_class": drift,
              "checks": checks or None, "stdio_smoke": smoke,
              "failures": list(dict.fromkeys(failures)), "next_steps": steps}
    if report_path is not None:
        try:
            Path(report_path).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            report["drift_class"] = "error"
            report["failures"].append(f"Cannot write report to {report_path}: {exc}")
            report["next_steps"] = ["Rerun with --report pointing to a file in a writable directory."]

    print(f"Codex version: {version or 'unavailable'}")
    print(f"Compatibility: {status or 'unavailable'}; {reason or 'version check did not complete'}")
    print(f"Schema SHA-256: {schema_sha256 or 'unavailable'}")
    print(f"Stdio smoke: {smoke['status']}")
    print(f"Drift class: {report['drift_class']}")
    for failure in report["failures"]:
        print(f"FAILED {failure}")
    for step in report["next_steps"]:
        print(f"Next step: {step}")
    return 0 if report["drift_class"] in ("pinned", "compatible") else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--codex", default="codex")
    parser.add_argument("--stdio-smoke", action="store_true", help="Also check real isolated stdio initialization and local config/read without signing in or starting a turn")
    parser.add_argument("--update-fixtures", action="store_true", help="Refresh ALL native/MCP fixtures and the shared catalog; requires a tested Codex version")
    parser.add_argument("--report", type=Path, metavar="FILE", help="Write the drift result and next steps as UTF-8 JSON")
    args = parser.parse_args()
    raise SystemExit(main(args.codex, args.update_fixtures, args.report, stdio_smoke=args.stdio_smoke))
