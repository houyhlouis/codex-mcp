"""Guidance on nested input fields. Keep the broker's validation rules unchanged."""

from . import decisions, plans


def _describe(schema, **fields):
    properties = schema["properties"]
    for name, text in fields.items():
        # Scalars and local references can have multiple uses with different
        # meanings. Keep the annotation on this use, never on the shared rule.
        properties[name] = {**properties[name], "description": text}
    return properties


def _plan(spec):
    plan = _describe(spec, version="Graph format", name="Plan label",
                     max_parallel="Concurrent nodes",
                     nodes="Order overlapping paths via after even at parallelism 1",
                     needs_resolution="Omit or echo unordered ID pairs")
    node = _describe(plan["nodes"]["items"],
                     id="Unique in plan", action="New chat, follow-up or code review",
                     target="Project for start, node for send/review",
                     prompt=f"Nonempty for start/send. Max {plans.PROMPT_BYTES} UTF-8 bytes",
                     settings="Start only", after="Dependency IDs that must succeed. No cycles",
                     priority="Higher runs sooner",
                     on_failure="Continue independent work only",
                     handoff="Pass same-project dependency IDs")
    _describe(node["target"], project_id="Registered ID", workdir="Absolute directory",
              node="Start ancestor via after")
    _describe(node["settings"], access="Sandbox, default write", approval_mode="Reviewer, default inherit",
              collaboration_mode="Plan first or default", model="Listed model ID",
              effort="Reasoning level", service_tier="Model priority")


def _contract(contract):
    fields = _describe(contract, version="Guidance format", id="Nonsecret guidance ID",
                       goal="Desired outcome", constraints="Work limits, no grants",
                       deliverables="Expected outputs", verification="Checks to run",
                       options="Offered choices", evidence="Live references in same family and project",
                       ttl_seconds=f"{decisions.TTL_MIN}-{decisions.TTL_MAX} seconds. Omit for no expiry")
    _describe(fields["options"]["items"], id="Unique option ID", label="Choice text")
    _describe(fields["evidence"]["items"], task_id="Owning bridge task", turn_id="Captured turn",
              result_id="Pinned result", artifact_id="From that result",
              sha256="Artifact digest if given, else result")


def _response(response):
    fields = _describe(response, text="Nonblank ask_parent answer")
    _describe(fields["decision"]["anyOf"][1], version="Answer format", id="Decision envelope ID",
              context_hash="Copy from unexpired question", option_id="Offered ID", rationale="Choice reason")
    for branch in response["anyOf"]:
        properties = branch["properties"]
        if "permissions" in properties:
            _describe(branch, permissions="Requested subset or {} to deny", scope="This turn only")
        if "answers" in properties:
            _describe(branch, answers="Map every question ID")
            _describe(properties["answers"]["additionalProperties"], answers="Nonsecret text replies")
        if "action" in properties:
            _describe(branch, action="Form decision")
            if "content" in properties:
                _describe(branch, content="Match requestedSchema")


def describe(properties):
    if "spec" in properties:
        _plan(properties["spec"])
    if "contract" in properties:
        _contract(properties["contract"])
    if "response" in properties:
        _response(properties["response"])
    if "budget" in properties:
        _describe(properties["budget"], max_turns="Hard bridge start cap",
                  max_children="Hard child cap at delegation",
                  max_active_seconds="Soft stop on summed seconds",
                  max_tokens="Soft stop on reported usage",
                  max_output_bytes="Soft stop on journal and artifact bytes")
