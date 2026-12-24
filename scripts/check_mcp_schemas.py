#!/usr/bin/env python3
"""Validate the recorded MCP messages with pinned upstream JSON Schemas.

Use --download to fetch the three public files in memory, or --directory with
2025-11-25.json, 2026-07-28.json and tasks.json for an offline check.
"""
import argparse
import hashlib
import json
from pathlib import Path
from urllib.request import urlopen

from jsonschema import Draft202012Validator
from referencing import Registry

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
LEGACY, MODERN, TASKS = "2025-11-25", "2026-07-28", "tasks"
CORE_SOURCE = "modelcontextprotocol/fb2bcf7ed6be7c262d60b4323690b08d08b8c1ad"
TASKS_SOURCE = "ext-tasks/09781e83a0ff0367b7df591ceb21ad9562d0e229"
SCHEMAS = {
    LEGACY: (CORE_SOURCE, LEGACY, "268a5f82ba70fd7e4b6dc4aa1e64f116f74b4d0edcb69dc046829c79dd4e97e7"),
    MODERN: (CORE_SOURCE, MODERN, "2e3a8972df2154523045cd33e388f8856b3505cbcd7d38d048f3cd3cf6c5d937"),
    TASKS: (TASKS_SOURCE, MODERN, "bf30afb7ac251e3e22c037b7a685f60ef6603031b5484c0d08b1fa0bbe86d460"),
}


def load_schema(name, directory):
    source, revision, digest = SCHEMAS[name]
    if directory is None:
        url = f"https://raw.githubusercontent.com/modelcontextprotocol/{source}/schema/{revision}/schema.json"
        with urlopen(url, timeout=30) as response:
            data = response.read(1_000_000)
    else:
        data = (directory / f"{name}.json").read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"Unexpected SHA-256 for {name} from {source}")
    schema = json.loads(data)
    Draft202012Validator.check_schema(schema)
    return schema


# Pin the expected definition by exchange, independently of the recorded
# resultType. A tool acknowledgement must never pass as a Tasks handle.
LEGACY_EXCHANGES = {
    "initialize": ("InitializeRequest", "InitializeResult"),
    "tools": ("ListToolsRequest", "ListToolsResult"),
    "call": ("CallToolRequest", "CallToolResult"),
    "unsupported": ("CallToolRequest", "CallToolResult"),
    "review": ("CallToolRequest", "CallToolResult"),
    "review:fixture": ("ElicitRequest", "ElicitResult"),
}
MODERN_EXCHANGES = {
    "discover": ("DiscoverRequest", "DiscoverResult"),
    "tools": ("ListToolsRequest", "ListToolsResult"),
    "call": ("CallToolRequest", "CallToolResult"),
    "unsupported": ("JSONRPCRequest", "MethodNotFoundError"),
    "create": ("CallToolRequest", "CreateTaskResult"),
    "review-no-form": ("CallToolRequest", "CallToolResult"),
    "missing-capability": ("GetTaskRequest", "MissingRequiredClientCapabilityError"),
    "pending": ("GetTaskRequest", "GetTaskResult"),
    "input": ("UpdateTaskRequest", "UpdateTaskResult"),
    "complete": ("GetTaskRequest", "GetTaskResult"),
    "follow-up": ("CallToolRequest", "CreateTaskResult"),
    "cancel": ("CancelTaskRequest", "CancelTaskResult"),
    "cancel-pending": ("GetTaskRequest", "GetTaskResult"),
    "cancelled": ("GetTaskRequest", "GetTaskResult"),
    "review": ("CallToolRequest", "InputRequiredResult"),
    "review-response": ("CallToolRequest", "CallToolResult"),
}


def validate(schemas, revision, definition, value, field):
    source = TASKS if revision == MODERN and "Task" in definition else revision
    # All refs are local. An empty registry prevents implicit network access.
    schema = {**schemas[source], "$ref": f"#/$defs/{definition}"}
    validator = Draft202012Validator(schema, registry=Registry())
    validator.validate(value)
    # A negative control for each shape guards against empty/permissive refs.
    if validator.is_valid({**value, field: None}):
        raise ValueError(f"{definition} accepted a malformed {field}")


def check_fixture(schemas, revision, exchanges):
    fixture = json.loads((FIXTURES / f"mcp-{revision}.json").read_bytes())
    if fixture["protocol_version"] != revision or fixture["catalog_fixture"] != "mcp-tools.json":
        raise ValueError("Unexpected fixture revision or tool catalog")
    tools = json.loads((FIXTURES / "mcp-tools.json").read_bytes())["tools"]
    if not tools:
        raise ValueError("Empty shared catalog")
    expected = {(key, direction) for key in exchanges for direction in ("inbound", "outbound")}
    if revision == LEGACY:
        expected.add((None, "inbound"))
    for frame in fixture["messages"]:
        message, direction = frame["message"], frame["direction"]
        key = message.get("id")
        if (key, direction) not in expected:
            raise ValueError(f"Unexpected or duplicate {revision} frame {key} {direction}")
        expected.remove((key, direction))
        if key is None:
            validate(schemas, revision, "InitializedNotification", message, "method")
            continue
        request, response = exchanges[key]
        request_direction = "outbound" if request == "ElicitRequest" else "inbound"
        if direction == request_direction:
            validate(schemas, revision, request, message, "method")
            # The extension's own request definitions leave core metadata open.
            if revision == MODERN:
                validate(schemas, revision, "RequestMetaObject", message["params"]["_meta"],
                         "io.modelcontextprotocol/clientCapabilities")
            continue
        if ("error" in message) == ("result" in message):
            raise ValueError(f"Expected exactly one result or error for {revision} {key}")
        if response.endswith("Error"):
            validate(schemas, revision, "JSONRPCErrorResponse", message, "error")
            if response == "MethodNotFoundError":
                validate(schemas, revision, response, message["error"], "code")
            else:
                validate(schemas, revision, response, message, "error")
            continue
        result = message["result"]
        if revision == MODERN:
            tag = {"CreateTaskResult": "task", "InputRequiredResult": "input_required"}.get(response, "complete")
            if result["resultType"] != tag:
                raise ValueError(f"Expected {tag} for {revision} {key}")
        if response == "ListToolsResult":
            if result["tools"] != {"$fixture": "mcp-tools.json"}:
                raise ValueError("Unexpected catalog reference")
            result["tools"] = tools
        validate(schemas, revision, "JSONRPCResultResponse", message, "result")
        field = {"InitializeResult": "protocolVersion", "CallToolResult": "content",
                 "CreateTaskResult": "taskId", "GetTaskResult": "status",
                 "ElicitResult": "action", "ListToolsResult": "tools"}.get(response, "resultType")
        validate(schemas, revision, response, result, field)
        if response == "GetTaskResult" and result["status"] == "completed":
            validate(schemas, revision, "CallToolResult", result["result"], "content")
    if expected:
        raise ValueError(f"Missing {revision} messages {expected}")
    return len(fixture["messages"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--download", action="store_true")
    source.add_argument("--directory", type=Path)
    args = parser.parse_args()
    schemas = {name: load_schema(name, args.directory) for name in SCHEMAS}
    legacy = check_fixture(schemas, LEGACY, LEGACY_EXCHANGES)
    modern = check_fixture(schemas, MODERN, MODERN_EXCHANGES)
    print(f"Official MCP schemas passed for {legacy} legacy and {modern} modern core/Tasks frames, "
          "including expanded catalogs and negative controls")


if __name__ == "__main__":
    main()
