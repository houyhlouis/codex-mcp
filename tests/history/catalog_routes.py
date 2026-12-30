"""Project old response bodies without ever interpreting native or client text."""

from contextlib import contextmanager
import json
from unittest.mock import patch

from codex_local_mcp import approval_routes, catalog_routes as live, continuations, organize_routes
from codex_local_mcp.catalog_routes import recovery_guidance, step
from codex_local_mcp.operation_contracts import REVIEW_OPERATION
from codex_local_mcp.security import BridgeError

from . import ToolProfile, frontend_call, public_route


def example(name, selector=None, *, profile="full", **values):
    if not ToolProfile(profile).legacy:
        return live.example(name, selector, profile=profile, **values)
    operation, selector = public_route(name, selector, profile)
    choice = operation.choices[selector]
    args = dict(choice.example)
    if values.keys() & set(choice.exactly):
        for key in choice.exactly:
            args.pop(key, None)
    args.update(values)
    return operation.name + " " + json.dumps(args, ensure_ascii=False, separators=(",", ":"))


def tool_name(name, profile="full"):
    return public_route(name, None, profile)[0].name


def parent_guidance(profile):
    return f"Use {tool_name('codex_delegate', profile)} on its parent"


def _available(name, profile):
    return name in profile.operations and profile.base in profile.operations[name].profiles


def _without_private(value, *_args, **_kwargs):
    if "_requests_tail" in value:
        return {k: v for k, v in value.items() if k != "_requests_tail"}
    return value


def _link(summary, profile, *, page=False):
    if not isinstance(summary, dict):
        return summary
    summary = _without_private(summary)
    identity = summary.get("pending_request_id", summary.get("id"))
    if (summary.get("detail_tool") != REVIEW_OPERATION or not isinstance(identity, str) or not identity
            or summary.get("id", identity) != identity or summary.get("request_id_kind", "pending_request") != "pending_request"):
        return summary
    op, selector = approval_routes.public_route(REVIEW_OPERATION, "details", profile)
    args = {op.field: selector} if selector is not None else {}
    args["pending_request_id"] = identity
    if page and type(summary.get("next_offset")) is int:
        args["offset"] = summary["next_offset"]
    return {**summary, "detail_tool": op.name, "detail_arguments": args}


@contextmanager
def _projection():
    # Reuse only the bridge-owned slot traversal. These synchronous patches
    # never span I/O, and no profile is registered on the installed server.
    route = public_route if approval_routes.public_route is live.public_route else approval_routes.public_route
    with (patch.object(approval_routes, "public_route", route),
          patch.object(approval_routes, "link", _link),
          patch.object(approval_routes, "without_guidance", _without_private),
          patch.object(continuations, "present", lambda name, value, *_: _without_private(value)),
          patch.object(organize_routes, "available", _available),
          patch.object(organize_routes, "public_route", public_route),
          patch.object(organize_routes, "HANDOFF", "v0.4-full")):
        yield


def link(summary, profile, **kwargs):
    profile = ToolProfile(profile)
    if not profile.legacy:
        return approval_routes.link(summary, profile, **kwargs)
    with _projection():
        return _link(summary, profile, **kwargs)


def present_protocol(value, profile):
    profile = ToolProfile(profile)
    if not profile.legacy:
        return live.present_protocol(value, profile)
    with _projection():
        return organize_routes.protocol(approval_routes.protocol(value, profile), profile)


def present_result(name, value, profile, args=None):
    profile = ToolProfile(profile)
    if not profile.legacy:
        return live.present_result(name, value, profile, args)
    value = _without_private(value)
    if value.get("ok") is False:
        return value
    if name == "codex_skills" and isinstance(value.get("data"), list):
        return {k: v for k, v in value.items() if k not in ("enabled_skills", "scope", "force_reload")}
    with _projection():
        value = approval_routes.result(name, value, profile, args)
        value = organize_routes.result(name, value, profile, args)
    cursor = {"codex_list": "next_cursor", "codex_events": "tasks_next_cursor"}.get(name)
    return {k: v for k, v in value.items() if k != cursor} if cursor in value else value


def present_failure(failure, profile):
    profile = ToolProfile(profile)
    if not profile.legacy:
        return live.present_failure(failure, profile)
    failure = _without_private(failure)
    error = failure["error"]
    with _projection():
        archive = organize_routes.failure(error, profile)
        if archive is not error:
            return {**failure, "error": archive}
        review = approval_routes.failure(error, profile)
        if review is not None:
            return {**failure, "error": review}
    code, action = error["code"], error.get("recovery_action")
    inspect = BridgeError.CODES["operation_uncertain"][3] if error.get("uncertain") else ()
    if code == "invalid_arguments" and isinstance(action, str) and action in live._DISCOVERY:
        name = live._DISCOVERY[action]
        advice = f"Check {name} for this project" if action == "discover_skills" else f"Check {name}"
        if not _available(name, profile):
            advice = profile.restart
        projected = {**error, "message": error["message"] + " " + advice, "next_steps": [*inspect, advice]}
    elif code == "artifact_not_found" and error["next_steps"] == list(BridgeError.CODES[code][3]):
        projected = {**error, "next_steps": ["Read codex_get view=result for retained references"]}
    elif code == "state_conflict" and action == "delegate_to_parent":
        advice = parent_guidance(profile)
        projected = {**error, "message": f"{error['message'].removesuffix('.')}. {advice}.",
                     "next_steps": [*inspect, advice]}
    elif profile.base == "full":
        return failure
    elif error.get("recovery_profile") == "full" and isinstance(error.get("recovery_summary"), str):
        projected = {**error, "message": error["recovery_summary"], "next_steps": [profile.restart]}
    elif summary := live._legacy_workspace_summary(error, profile.base):
        projected = {**error, "message": summary, "next_steps": [profile.restart]}
    elif code in live._DEFAULT_RECOVERY and error["next_steps"] == list(BridgeError.CODES[code][3]):
        name, summary = live._DEFAULT_RECOVERY[code]
        if _available(name, profile):
            return failure
        projected = {**error, "next_steps": [summary, profile.restart]}
    else:
        return failure
    return {**failure, "error": projected}
