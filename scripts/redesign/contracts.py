"""Derive branch-safe schemas from the repair's choice objects. Inputs stay closed."""

from copy import deepcopy
from dataclasses import replace

from codex_local_mcp.operation_contracts import Choice, compact_schema, enum
from codex_local_mcp.profiles import ToolProfile
from .surface import MODEL_TOOLS


def _operation(op, choices, *, field, default=None, extra=None, constraints=None):
    fields = {k: v for k, v in op.properties.items() if k != op.field}
    fields.update(extra or {})
    if field:
        fields[field] = enum(*choices, default=default)
    result = replace(op, field=field, default=default, choices=choices, properties=fields,
                     constraints=constraints or {})
    used = set().union(*(result.allowed(c) for c in choices.values()))
    return replace(result, properties={k: v for k, v in fields.items() if k in used})


def _apply(tool, op, **labels):
    """Re-factor after moving parameters. Reusing old references could lose their targets."""
    original = tool["inputSchema"]["properties"]
    schema = compact_schema(op)
    props = schema["properties"]
    for key, field in list(props.items()):
        text = labels[key] if key in labels else original[key]["description"]
        props[key] = {**field, "description": text}
    if "task_ids" in props:
        items = props["task_ids"]["items"]
        items["description"] = original["task_ids"]["items"]["description"]
    tool.update(inputSchema=schema, annotations=op.annotations())


def _success(tool):
    return tool["outputSchema"]["anyOf"][0]


def _prune(result, *fields):
    for key in fields:
        result["properties"].pop(key)


def _progress(events, op):
    journal, wait = events, deepcopy(events)
    wait["name"] = "codex_wait"
    wait["description"] = ("Wait up to 25s for completion, progress or blockers. Include children by default. "
                           "Reuse per-task tokens and a separate global scan cursor. Timeout can leave work running. "
                           "Read answers via codex_evidence.")
    journal["description"] = ("Read ordered activity after a sequence. Includes children by default. "
                              "Poll up to 25s. Finish fragments before after=cursor. For completion use codex_wait.")
    fragment, *scope = op.constraints["not"]["anyOf"]
    _apply(wait, _operation(op, {None: op.choices["outcome"]}, field=None, constraints={"not": {"anyOf": scope}}),
           limit="Outcomes/page")
    _apply(journal, _operation(op, {"full": op.choices["default"], "headers": op.choices["compact"]},
                               field="detail", default="full", constraints={"not": fragment}),
           detail="Full bodies or headers without fragments", limit="Events/page")
    for tool, views in ((journal, ["default", "compact"]), (wait, ["outcome"])):
        result = _success(tool)
        result["properties"]["view"] = enum(*views)
        result["required"].append("view")
    # Preserve the fixture result shape including its empty event list on waits.
    _prune(_success(journal), "outcomes", "cursors", "tasks_next_cursor")
    _prune(_success(wait), "event_seq", "next_event_offset")
    _success(wait)["required"].extend(("outcomes", "cursors", "tasks_next_cursor"))
    return [journal, wait]


def _inspection(design, tools, ops):
    tool, op = tools["codex_get"], ops["codex_get"]
    choices, default, fields, text = dict(op.choices), op.default, {}, {}
    state = "default/compact"
    if "state-detail" in design:
        state = "state, compact unless detail=full"
        default = "state"
        choice = choices.pop("default")
        del choices["compact"]
        choices = {"state": replace(choice, optional=(*choice.optional, "detail")), **choices}
        fields["detail"] = enum("compact", "full", default="compact")
        text["detail"] = "State only, compact by default"
        text["view"] = "Select a task snapshot or a dedicated view"
    extras, branches = [], []
    result = _success(tool)
    if "discovery-scope" in design:
        choices["capabilities"] = Choice("read")
        extras.append("capabilities")
        capabilities = _success(tools["codex_options"])
        branch = deepcopy(capabilities["anyOf"][2])
        branch["required"].append("kind")
        branches.append(branch)
        result["properties"].update({k: capabilities["properties"][k] for k in branch["required"] if k != "kind"})
    if "settings-read" in design and "codex_settings" in tools:
        choices["settings"] = Choice("read")
        extras.append("settings")
        branches.append({"required": ["id", "approval_mode", "permission_view", "service_tier"]})
    _apply(tool, _operation(op, choices, field="view", default=default, extra=fields), **text)
    if branches:
        result["anyOf"] = [{"required": result.pop("required")}, *branches]
    extra = "".join(f", {v}" for v in extras)
    tool["description"] = (f"Inspect task state, usage and claims ({state}){extra}, recovery (reconciliation) "
                           "or receipts (permissions). Wait via codex_events. Output via codex_evidence.")


def _options(tool, op, split):
    models, skills = (op.choices[k] for k in ("models", "skills"))
    result = _success(tool)
    result["anyOf"].pop(2)
    _prune(result, "native_methods", "compatibility", "os_process_check", "can_accept_direct_input",
           "permission_profiles")
    first = "List models, efforts and tiers. Visibility does not guarantee access."
    second = "List enabled skills for one task, project or workdir. Reload to refresh."
    if not split:
        _apply(tool, _operation(op, {"models": models, "skills": skills}, field="kind"),
               task_id="codex_list id for skills or a saved model provider")
        tool["description"] = ("List models, efforts and tiers (kind=models) or enabled skills in one project "
                               "(kind=skills, reload to refresh). No access guarantee. Task controls via codex_get.")
        return [tool]
    other = deepcopy(tool)
    for i, item, kind, label in ((0, tool, "models", first), (1, other, "skills", second)):
        item.update(name=MODEL_TOOLS[kind], description=label + " Task controls via codex_get.")
        _apply(item, _operation(op, {None: op.choices[kind]}, field=None),
               task_id="codex_list id" + (" for saved provider" if i == 0 else ""))
        success = _success(item)
        success["anyOf"] = [success["anyOf"][i]]
        _prune(success, *(("enabled_skills", "force_reload", "scope") if i == 0 else ("nextCursor", "next_reads")))
    return [tool, other]


def _answer(tool):
    """Partition response shapes. Preserve the optional structured parent decision."""
    parent = deepcopy(tool)
    parent.update(name="codex_answer_parent",
                  description="Answer a pending ask_parent question by ID with response.text. "
                              "No approvals or grants. For decisions use codex_respond.")
    schema = parent["inputSchema"]
    del schema["properties"]["proposal_hash"]
    body = schema["properties"]["response"]
    body["description"] = "Parent text and optional decision envelope"
    body["properties"]["decision"] = {**body["properties"]["decision"]["anyOf"][1],
                                      "description": "Parent guidance, no grant"}
    body.update(required=["text"], additionalProperties=False)
    del body["anyOf"]
    tool["description"] = tool["description"].replace("Use response.text for ask_parent.",
                                                      "Parent questions via codex_answer_parent.")
    schema = tool["inputSchema"]
    del schema["$defs"]
    body = schema["properties"]["response"]
    del body["anyOf"][0], body["properties"]["text"]
    body["properties"]["decision"] = {**body["properties"]["decision"]["anyOf"][0],
                                      "description": "Approval decision"}
    return [tool, parent]


def _rewrite(design, name, tool, tools, ops):
    op = ops[name]
    if name == "codex_events" and "wait-split" in design:
        return _progress(tool, op)
    if name == "codex_options" and "discovery-scope" in design:
        return _options(tool, op, "models-skills" in design)
    if name == "codex_respond" and "parent-answer" in design:
        return _answer(tool)
    if name == "codex_settings" and "settings-read" in design:
        _apply(tool, _operation(op, {k: v for k, v in op.choices.items() if k != "get"}, field="scope"))
        tool["description"] = ("Change the active turn by ID (scope=current) or save defaults (next). "
                               "Root budgets apply immediately even on next. Pending approvals keep their reviewer. "
                               "Read via codex_get view=settings.")
        _success(tool)["required"].append("operation_id")
    if name == "codex_status" and "inbox" in design:
        choices = {k: replace(v, optional=()) for k, v in op.choices.items()}
        _apply(tool, _operation(op, choices, field="view", default="health"), view="Health or account limits")
        tool["description"] = ("Check broker version, sign-in and pending count (health) or account limits (limits). "
                               "Inbox via codex_requests. Task usage via codex_get.")
        result = _success(tool)
        _prune(result, "pending_requests", "pending_requests_next_cursor")
        result["properties"]["pending_requests_total"] = {"type": "integer", "minimum": 0}
        result["anyOf"][0]["required"] = ["codex_version", "state_schema_version", "os_process_check",
                                           "pending_requests_total"]
    if name == "codex_fork" and "fork-consolidation" in design:
        return []
    if name == "codex_organize" and "fork-consolidation" in design:
        fork = ops["codex_fork"]
        _apply(tool, _operation(op, {**op.choices, "fork": fork.choices[None]}, field="action",
                                extra={"last_turn_id": fork.properties["last_turn_id"]}),
               last_turn_id="Fork through codex_history id", name="Required on rename, optional on fork",
               action="Archive hides, restore shows, only fork copies")
        tool["description"] = ("Rename a chat, archive or restore an idle family with the same IDs. "
                               "Fork copies idle history to a new task in the same project without work or goal. "
                               "Permanent removal via codex_delete.")
    if name == "codex_revert" and "fork-consolidation" in design:
        tool["description"] = tool["description"].replace("codex_fork.", "codex_organize action=fork.")
    if name == "codex_projects" and "register" in design:
        fields = tool["inputSchema"]["properties"]
        fields["action"].update(enum=["list", "register", "create"], description="register/create persist")
        tool["description"] = tool["description"].replace("Select registers", "Register saves")
    if name == "codex_send" and "explicit-mode" in design:
        tool["inputSchema"]["required"].append("mode")
        del tool["inputSchema"]["properties"]["mode"]["default"]
        tool["description"] = tool["description"].replace("Use follow_up", "Specify mode. Use follow_up")
    if name == "codex_subagents" and "explicit-refresh" in design:
        tool["inputSchema"]["required"].append("refresh")
        del tool["inputSchema"]["properties"]["refresh"]["default"]
        tool["description"] = tool["description"].replace("Default refresh=true", "Explicit refresh=true")
    if "wait-split" in design and name in ("codex_get", "codex_start", "codex_interrupt", "codex_compact", "codex_review"):
        tool["description"] = tool["description"].replace("codex_events", "codex_wait")
    return [tool]


def build(design, profile, descriptors, instructions):
    """Return a fresh descriptor list. No registry mutation, including nested schema definitions."""
    tools = {t["name"]: deepcopy(t) for t in descriptors}
    ops = ToolProfile(profile).operations
    if ("state-detail" in design or "discovery-scope" in design
            or "settings-read" in design and profile == "full"):
        _inspection(design, tools, ops)
    items = [item for name, tool in tools.items() for item in _rewrite(design, name, tool, tools, ops)]
    for tool in items:
        tool["name"] = design.name(tool["name"])
        tool["description"] = design.guidance(tool["description"])
        for field in tool["inputSchema"]["properties"].values():
            field["description"] = design.guidance(field["description"])
            if isinstance(field.get("items"), dict) and "description" in field["items"]:
                field["items"]["description"] = design.guidance(field["items"]["description"])
    return items, design.instructions(instructions)
