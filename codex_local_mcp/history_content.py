"""Public projections for saved items. Never echo an arbitrary native payload."""

import base64
import hashlib
import hmac
import re
from dataclasses import dataclass

from .history_access import identity, opaque, require
from .history_text import clean, hidden, safe_position, sensitive
from .results import RESULT_BUDGET, bounded_result, encoded_size, json_text, result_size
from .security import BridgeError

RECORD_BUDGET = 16 * 1024
MAX_IMAGE = 8 * 1024 * 1024
_DATA_URL = re.compile(r"data:image/(png|jpeg|webp|gif);base64,", re.I)


def fields(source, *names, project=None):
    result = {}
    if hidden(source):
        return result
    for key in names:
        if key in source:
            value = source[key]
            if value is None or type(value) in (bool, int):
                result[key] = value
            elif key in ("id", "rootTurnId", "turnId", "sourceItemId"):
                result[key] = identity(value)
            elif isinstance(value, str):
                result[key] = clean(value, project, key)
    return result


def facts(row, project):
    """Compact completed-turn facts. Detailed disclosure stays on the source item."""
    record = row.get("record")
    require(isinstance(record, dict) and isinstance(record.get("type"), str))
    if hidden(row) or hidden(record):
        return {**fields(row, "firstSeenOrdinal", "turnId"), "record": {"type": "omitted"}}
    value = {"type": identity(record["type"])}
    if record["type"] == "mcpToolCall":
        value.update(fields(record, "server", "tool", "requiresFullItem"))
    elif record["type"] == "webSearch":
        value.update(fields(record, "query"))
    elif record["type"] == "generatedImage":
        value.update(fields(record, "status"))
    if record["type"] == "fileEdits":
        files = record.get("files", [])
        require(isinstance(files, list) and all(isinstance(f, dict) for f in files))
        value["files"] = [fields(f, "added", "removed", "path", "renamedTo", project=project)
                          for f in files if not hidden(f)]
    elif record["type"] == "agent" and isinstance(record.get("activity"), dict) and not hidden(record["activity"]):
        value["activity"] = fields(record["activity"], "type", "kind", "status", "tool")
    return {**fields(row, "firstSeenOrdinal", "turnId", "sourceItemId"), "record": value}


@dataclass(frozen=True)
class Image:
    index: int
    field: str
    value: str | dict

    @property
    def deferred(self):
        return isinstance(self.value, dict)

    def describe(self):
        return {"index": self.index, "deferred": self.deferred}


def image_source(access, turn, item_id, index, part, field):
    ref = part.get("imageRef")
    if ref is not None:
        access.match(ref, turn, item_id)
        if hidden(ref):
            return None
        require(ref.get("turnId") == turn and ref.get("itemId") == item_id and
                type(ref.get("index")) is int and ref["index"] == index and field not in part)
        if ref.get("sourceKey") is not None:
            opaque(ref["sourceKey"])
        return Image(index, field, ref)
    raw = part.get(field)
    if isinstance(raw, str) and raw and (field == "result" or _DATA_URL.match(raw)):
        return Image(index, field, raw)
    return None


def image_bytes(raw, field):
    prefix = _DATA_URL.match(raw) if isinstance(raw, str) else None
    if prefix:
        raw = raw[prefix.end():]
    elif field != "result" or not isinstance(raw, str):
        raw = ""
    if len(raw) > 4 * ((MAX_IMAGE + 2) // 3):
        raise BridgeError("Saved image exceeds the 8 MiB retrieval limit. Inspect the saved item in Codex.",
                          code="result_too_large")
    try:
        data = base64.b64decode(raw, validate=True)
    except ValueError:
        data = b""
    mime = next((kind for kind, magic in (
        ("png", b"\x89PNG\r\n\x1a\n"), ("jpeg", b"\xff\xd8\xff"), ("gif", b"GIF87a"), ("gif", b"GIF89a"))
        if data.startswith(magic)), None)
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        mime = "webp"
    if not mime or prefix and prefix[1].lower() != mime or len(data) > MAX_IMAGE:
        raise BridgeError("Missing, unsupported or invalid saved image. Inspect the source item in Codex.",
                          code="state_conflict")
    # Don't encode recognizable credentials from e.g. textual image metadata
    # into an otherwise opaque result. Changing the bytes would corrupt it.
    text = data.decode("latin1")
    if sensitive(text):
        raise BridgeError("Saved image has private data. Inspect it in Codex.", code="state_conflict")
    return data, "image/" + mime


# A newly introduced native field is private until reviewed. In particular,
# reasoning contents, hidden annotations, encrypted inputs, server metadata,
# attachment handles and external paths are not general history text.
_DISPLAY = {
    "agentMessage": ("text", "phase"), "plan": ("text",), "commandExecution": ("command", "cwd", "exitCode", "aggregatedOutput"),
    "fileChange": (), "mcpToolCall": ("server", "tool"), "userMessage": (), "imageGeneration": ("revisedPrompt",),
    "functionCallOutput": ("name",), "dynamicToolCall": ("tool", "success"), "enteredReviewMode": ("review",),
    "exitedReviewMode": ("review",), "contextCompaction": (), "sleep": (), "webSearch": ("query",),
    "collabAgentToolCall": ("tool", "model"), "subAgentActivity": ("kind", "model"), "imageView": ("path",),
}


def text_parts(parts, project):
    """Only visible text blocks. A tool cannot smuggle fields through its result."""
    require(isinstance(parts, list))
    result = []
    for part in parts:
        if (isinstance(part, dict) and not hidden(part) and part.get("type") in ("text", "inputText", "input_text")
                and isinstance(part.get("text"), str)):
            result.append(fields(part, "type", "text", project=project))
        else:
            result.append({"type": "omitted", "limitation": "Only visible text is available. Inspect tool images "
                           "and other media in Codex."})
    return result


def collaboration(access, item):
    """Expose only the saved messages of known receivers in this same project and family."""
    task = access.task
    states, receivers = item.get("agentsStates"), item.get("receiverThreadIds")
    if (item.get("senderThreadId") != access.thread_id or not task.get("session_id")
            or not isinstance(states, dict) or not isinstance(receivers, list) or len(receivers) > 32):
        return {}
    shown = {}
    for thread_id in receivers:
        if not safe_position(thread_id, 256):
            continue
        state = states.get(thread_id)
        if not isinstance(state, dict) or hidden(state):
            continue
        agent = access.service.task_for_thread(thread_id)
        if (agent and not agent.get("deleted") and agent.get("session_id") == task["session_id"]
                and agent["project_id"] == task["project_id"] and agent["project"] == task["project"]
                and (agent.get("root_task_id") or agent["id"]) == (task.get("root_task_id") or task["id"])):
            shown[thread_id] = fields(state, "status", "message", project=task["project"])
    return shown


def project(access, turn, item):
    project = access.task["project"]
    access.match(item, turn)
    key, kind = identity(item.get("id")), item.get("type")
    access.match(item, turn, key)
    require(isinstance(kind, str))
    if kind not in _DISPLAY or hidden(item):
        return {"id": key, "type": "reasoning" if kind == "reasoning" else "omitted",
                "limitation": "Private reasoning and unsupported item types are unavailable."}, []
    value = {"id": key, "type": kind, **fields(item, "status", "durationMs", *_DISPLAY[kind], project=project)}
    images = []

    def image(part, index, field):
        source = image_source(access, turn, key, index, part, field)
        if source and len(images) < 32:
            images.append(source)
            return source.describe()
        return {"index": index, "limitation": "Image is not inline or exceeds 32 images. Inspect it in Codex."}

    if kind == "userMessage":
        parts = item.get("content")
        require(isinstance(parts, list))
        content = value["content"] = []
        for index, part in enumerate(parts):
            require(isinstance(part, dict))
            if hidden(part):
                content.append({"type": "omitted"})
            elif part.get("type") == "text":
                content.append(fields(part, "type", "text", project=project))
            elif part.get("type") == "image":
                content.append({"type": "image", **image(part, index, "url")})
            elif part.get("type") in ("skill", "mention"):
                content.append(fields(part, "type", "name"))
            else:
                content.append({"type": "omitted", "limitation": "Inspect local or non-text attachments in Codex."})
    elif kind == "imageGeneration":
        value["image"] = image(item, 0, "result")
    elif kind == "commandExecution" and "commandActions" in item:
        actions = item["commandActions"]
        require(isinstance(actions, list) and all(isinstance(action, dict) for action in actions))
        value["commandActions"] = [fields(action, "command", "name", "type", "path", "query", project=project)
                                   for action in actions if not hidden(action)]
    elif kind == "fileChange":
        changes = item.get("changes", [])
        require(isinstance(changes, list) and all(isinstance(change, dict) for change in changes))
        value["changes"] = [{**fields(change, "path", "diff", project=project),
                            **({"kind": fields(change["kind"], "type", "move_path", project=project)}
                               if isinstance(change.get("kind"), dict) and not hidden(change["kind"]) else {})}
                            for change in changes if not hidden(change)]
    elif kind == "webSearch":
        action = item.get("action")
        if isinstance(action, dict) and not hidden(action):
            value["action"] = fields(action, "type", "query", "url", "pattern", project=project)
            if isinstance(action.get("queries"), list):
                value["action"]["queries"] = [clean(q, project) for q in action["queries"] if isinstance(q, str)]
        if item.get("results"):
            value["limitation"] = "Inspect structured search results in Codex."
    elif kind == "collabAgentToolCall":
        value["agentsStates"] = collaboration(access, item)
        value["disclosure"] = "Only visible messages for registered receivers in this task family are available."
    elif kind == "mcpToolCall":
        result = item.get("result")
        if result is not None:
            require(isinstance(result, dict))
            if not hidden(result):
                value["result"] = {"content": text_parts(result.get("content"), project)}
        if isinstance(item.get("error"), dict) and not hidden(item["error"]):
            value["error"] = fields(item["error"], "message", project=project)
        value["disclosure"] = "Visible text only. Inspect arguments, structured results and tool metadata in Codex."
    elif kind in ("functionCallOutput", "dynamicToolCall"):
        field = "output" if kind == "functionCallOutput" else "contentItems"
        if isinstance(item.get(field), list):
            value[field] = text_parts(item[field], project)
        elif isinstance(item.get(field), str):
            value[field] = clean(item[field], project)
        if kind == "dynamicToolCall":
            value["disclosure"] = "Visible text only. Inspect arguments, structured results and tool images in Codex."
    return value, images


def stamp(codec, value):
    """Authenticate even hidden fields without making their plain hashes public."""
    return hmac.digest(codec.key, json_text(value).encode(), "sha256").hex()


def fingerprint(codec, row, omitted=None):
    # Two different invocations can have identical public projections. Bind
    # the saved entry itself, except for the one explicitly deferred output.
    item = row["item"]
    body = {k: v for k, v in item.items() if k != omitted}
    return stamp(codec, [row["turnId"], row.get("startedAtMs"), row.get("completedAtMs"), body])


def preview(record, field):
    """Keep routing fields and signed tokens whole even when the preview is short."""
    if result_size(record) <= RECORD_BUDGET:
        return record
    original = record.get("original_bytes") or encoded_size(record)
    result = {**record, "truncated": True, "original_bytes": original,
              "truncated_fields": [*record.get("truncated_fields", []), "/" + field]}
    if field == "item":
        value = record[field]
        result[field] = {k: value[k] for k in ("id", "type")}
        try:
            brief = bounded_result(value, max(256, RECORD_BUDGET - result_size(result) - 512))
            if brief.get("id") == value["id"]:
                result[field] = brief
        except BridgeError:
            pass
    else:
        result[field] = []
        if result_size(result) > RECORD_BUDGET and "error" in result:
            result["error"] = {"message": "Inspect this oversized error in Codex."}
            result["truncated_fields"].append("/error/message")
    if result_size(result) > RECORD_BUDGET and "images" in result:
        result.pop("images")
        result["truncated_fields"].append("/images")
    if result_size(result) > RECORD_BUDGET:
        raise BridgeError("History links exceed the record budget. Inspect this item in Codex.", code="result_too_large")
    return result


def chunk(codec, position, turn, item_id, content, mime=None):
    """Offsets count Unicode characters in JSON, decoded bytes for images."""
    binary = mime is not None
    payload = content if binary else json_text(content)
    raw = payload if binary else payload.encode()
    sha = hashlib.sha256(raw).hexdigest()
    offset = position.get("offset", 0)
    if position.get("sha256", sha) != sha or offset >= len(payload):
        raise codec.expired()
    row = {"id": item_id, "turnId": turn, "offset": offset, "sha256": sha, "total_bytes": len(raw)}
    if binary:
        row.update(format="base64", mime_type=mime, index=position["image"], offset_unit="bytes")
    else:
        row.update(format="json", total_chars=len(payload), offset_unit="characters")
    # Only explicit recovery reads can use a larger page. Reserve space for
    # the signed cursor and both copies of the result in the MCP envelope.
    size = 1024 * 1024
    while True:
        piece = payload[offset:offset + size]
        after = offset + len(piece)
        row.update(chunk=base64.b64encode(piece).decode() if binary else piece,
                   next_offset=after if after < len(payload) else None)
        if result_size(row) <= RESULT_BUDGET - 32 * 1024:
            break
        size //= 2
    cursor = codec.issue({**position, "sha256": sha, "offset": after}) if row["next_offset"] else None
    return {"data": [row], "nextCursor": cursor}
