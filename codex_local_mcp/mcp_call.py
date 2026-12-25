"""Shared tools/call boundary for negotiated and per-request MCP clients."""

from .catalog_routes import present_failure
from .contract import MCP_MODERN_VERSION
from .security import BridgeError
from .tools import BY_NAME, arguments, tool_failure, tool_result

INVALID_PARAMS = frozenset({
    "invalid_arguments", "invalid_response", "tool_not_in_profile", "not_found", "stale_request",
    "stale_proposal", "stale_turn", "human_review_required", "person_review_required", "state_conflict",
})


def has_form(capabilities):
    value = capabilities.get("elicitation")
    return isinstance(value, dict) and (value == {} or isinstance(value.get("form"), dict))


def _identify(profile, version, params):
    """Reject malformed calls and unauthorized continuations before tool validation."""
    name = params.get("name")
    if not isinstance(name, str) or name not in BY_NAME:
        raise BridgeError("Unknown tool", code="invalid_arguments")
    profile.check_tool(name)
    values = params.get("arguments", {})
    if not isinstance(values, dict):
        raise BridgeError("Tool arguments must be an object", code="invalid_arguments")
    meta = params.get("_meta", {})
    if not isinstance(meta, dict) or ("progressToken" in meta and type(meta["progressToken"]) not in (str, int, float)):
        raise BridgeError("Invalid tool request metadata", code="invalid_arguments")
    if name in ("codex_review_request", "codex_respond") and {"requestState", "inputResponses", "review_source"} & values.keys():
        raise BridgeError("Review state and authority cannot be supplied as tool arguments", code="invalid_arguments")
    responding = "inputResponses" in params or "requestState" in params
    if responding:
        if version != MCP_MODERN_VERSION or name != "codex_review_request":
            raise BridgeError("Review responses require the original tool and server-issued requestState", code="invalid_arguments")
        if not isinstance(params.get("requestState"), str):
            raise BridgeError("Review responses require server-issued requestState", code="stale_request")
        if not isinstance(params.get("inputResponses"), dict):
            raise BridgeError("Review responses require inputResponses", code="invalid_arguments")
    return name, values, responding


def _error_result(version, profile, failure):
    failure = present_failure(failure, profile)
    result = tool_result(failure, structured=version >= "2025-06-18")
    result["isError"] = True
    if version == MCP_MODERN_VERSION:
        result["resultType"] = "complete"
    return result


async def invoke_tool(config, profile, version, params, ensure_broker, execute):
    """Keep protocol failures distinct from correctable tool errors and lost replies."""
    name, values, responding = _identify(profile, version, params)
    try:
        args = arguments(name, values)
        # Explicit details and legacy paged reads both normalize to an offset.
        if responding and "offset" in args:
            raise BridgeError("A detail read cannot answer a human review form", code="invalid_arguments")
    except BridgeError as exc:
        if version < "2025-11-25" or responding:
            raise
        # No identity, alias or other field is trusted until normalization succeeds.
        return _error_result(version, profile, tool_failure(exc, name, {}))

    try:
        await ensure_broker(config)
    except (BridgeError, OSError) as exc:
        failure = tool_failure(exc, name, args)
        error = failure["error"]
        if error["code"] in ("transport_unavailable", "native_timeout"):
            # Even a lost broker ping cannot have dispatched this tool.
            if isinstance(exc, (PermissionError, IsADirectoryError, NotADirectoryError)):
                error.update(uncertain=False, retryable=False, next_steps=["Check broker access before retrying"])
            else:
                error.update(uncertain=False, retryable=True, next_steps=["Reconnect and retry the same request"])
        return _error_result(version, profile, failure)

    try:
        return await execute(name, args)
    except (BridgeError, OSError) as exc:
        # An invalid issued form is a protocol error. A lost answer
        # acknowledgement still has a potentially applied outcome.
        if responding and isinstance(exc, BridgeError) and exc.code in INVALID_PARAMS:
            raise
        return _error_result(version, profile, tool_failure(exc, name, args))
