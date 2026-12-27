"""Passive history, inclusive logical turn boundaries and scoped recovery reads."""

from . import history_content as content, native_turns
from .backend import NativeCompatibilityError, OptionalCapabilityUnavailable, RpcError
from .history_access import (Access, IMAGES, ITEMS, METADATA, READ, RESTART, TURNS, advance,
                             digest, identity, owner, require)
from .operation_arguments import arguments
from .results import encoded_size, result_size
from .security import BridgeError

_OUTPUT = {"commandExecution": "aggregatedOutput", "mcpToolCall": "result"}
_UNAVAILABLE = ("This Codex build cannot read saved items individually. Restart codex_history without cursor "
                "for inline items. Inspect oversized records in Codex.")
_ORIGINALS = "Saved metadata is unavailable. Use items_read for the original items."


def _header(turn):
    value = content.fields(turn, "id", "status", "startedAt", "completedAt", "durationMs", "rootTurnId")
    if value.get("rootTurnId") is not None:
        identity(value["rootTurnId"])
    return value


def _metadata(access, turn, page, limit=128):
    require(isinstance(page, dict) and isinstance(page.get("data"), list) and len(page["data"]) <= limit)
    access.match(page, turn)
    result = []
    for row in page["data"]:
        access.match(row, turn)
        require(row.get("turnId") == turn and type(row.get("firstSeenOrdinal")) is int)
        if row.get("sourceItemId") is not None:
            identity(row["sourceItemId"])
        access.match(row.get("record"), turn)
        result.append(content.facts(row, access.task["project"]))
    return result


def _key(row):
    return identity(row["turnId"]), identity(row["item"]["id"])


def _boundary(marks, prior=None):
    # Remember the first row of the scan as well as both edges of the most
    # recent nonempty page. An ignored cursor can restart a much older page.
    if not marks:
        return prior
    require(len(set(marks)) == len(marks) and not set(marks).intersection(prior or ()),
            "Native history repeated an earlier position")
    return [prior[0] if prior else marks[0], marks[0], marks[-1]]


def _more(codec, page, position, keys, **state):
    previous = _boundary([digest(key) for key in keys], position.get("previous"))
    following = advance(page, position.get("next"))
    if following:
        return codec.issue({"next": following, "previous": previous, **state})
    return None


class History:
    def __init__(self, access, kind, turn, limit):
        self.access, self.turn, self.limit = access, turn, limit
        self.codec = access.codec(kind, turn)
        self.scope = native_turns.for_task(access.service.store, access.task_id)

    async def headers(self, cursor, limit, summary=False):
        options = self.access.options(TURNS) if summary else {}
        page = await self.access.call(TURNS, cursor=cursor, limit=limit, sortDirection="asc",
                                      itemsView="summary" if summary else "notLoaded", **options)
        for turn in page["data"]:
            self.access.match(turn, identity(turn["id"]))
        keys = [turn["id"] for turn in page["data"]]
        require(len(keys) == len(set(keys)), "Native history repeated a turn")
        self.scope.known.update(keys)
        return page

    async def prove(self, ids, location=None):
        """Find visible native IDs, never replace a requested ID with its logical root.

        Long histories can enter at a previously signed summary page. A manual
        turn selection has a fixed search budget, even on an endless server.
        """
        if not ids:
            return {}
        cursor, size, summary, expected = location or (None, 100, False, None)
        found, seen = {}, set()
        for _ in range(1 if location else 5):
            page = await self.headers(cursor, size, summary)
            for row in page["data"]:
                key = row["id"]
                if key not in ids:
                    continue
                require(key not in found and not content.hidden(row) and self.scope.owns(key),
                        "This task does not own that visible native turn")
                version = digest(_header(row))
                if expected and version != expected:
                    raise self.codec.expired()
                found[key] = (row, [cursor, size, summary, version])
            if ids == found.keys():
                return found
            after = advance(page, cursor=cursor)
            if not after or after[0] in seen:
                break
            cursor = after[0]
            seen.add(cursor)
        raise BridgeError("Turn is absent or outside the bounded search. Page codex_history turns and use items_read.",
                          code="not_found", next_steps=[RESTART])

    def summary(self, turn, cursor):
        key = turn["id"]
        if content.hidden(turn):
            return {"id": key, "limitation": "Hidden turn details are unavailable."}
        row = {**_header(turn), "logical_turn_id": native_turns.logical_id(turn, self.scope)}
        if not self.scope.owns(key):
            return {**row, "limitation": "Inherited turn. Read its original task for item details."}
        location = [cursor, self.limit, True, digest(_header(turn))]
        row["items_read"] = self.access.args(key, **({"location": location} if cursor else {}))
        row["items"] = [content.project(self.access, key, item)[0] for item in turn["items"]]
        require(len({item["id"] for item in row["items"]}) == len(row["items"]), "Duplicate summary item")
        row["itemsView"] = "summary"
        if isinstance(turn.get("error"), dict) and not content.hidden(turn["error"]):
            row["error"] = content.fields(turn["error"], "message")
        meta = turn.get("metadata") if self.access.supports(TURNS, "data.*.metadata") else None
        if meta is None or content.hidden(meta):
            row.update(metadata=None, limitation=_ORIGINALS)
        else:
            codec = self.access.codec("items", key)
            facts = _metadata(self.access, key, meta)
            following = advance(meta)
            row["metadata"] = {"data": facts, "complete": following is None}
            if following:
                prior = _boundary([content.stamp(codec, fact) for fact in meta["data"]])
                row["metadata"]["next"] = self.access.args(key, mode="metadata", location=location,
                    next=following, previous=prior, stamp=content.stamp(codec, meta))
            if result_size(row["metadata"]) > content.RECORD_BUDGET // 2:
                # The inline summary cannot be shortened behind its own cursor.
                # Re-enter metadata/list at the beginning of this same turn.
                original = encoded_size(row)
                row["metadata"] = {"complete": False, "next": self.access.args(key, mode="metadata",
                    location=location, stamp=content.stamp(codec, meta))}
                row.update(truncated=True, truncated_fields=["/metadata/data"], original_bytes=original)
        return content.preview(row, "items")

    async def turns(self, position):
        cursor = position["next"][0] if position else None
        page = await self.headers(cursor, self.limit, True)
        keys = [row["id"] for row in page["data"]]
        return {"data": [self.summary(turn, cursor) for turn in page["data"]],
                "nextCursor": _more(self.codec, page, position, keys), "source": "turns"}

    async def metadata(self, position, header):
        meta = header.get("metadata")
        if meta is not None and self.access.supports(METADATA):
            if content.stamp(self.codec, meta) != position["stamp"]:
                raise self.codec.expired()
            limit = min(128, self.limit)
            try:
                page = await self.access.call(METADATA, turnId=self.turn, limit=limit,
                                              cursor=position["next"][0] if "next" in position else None)
            except OptionalCapabilityUnavailable:
                pass
            else:
                facts = _metadata(self.access, self.turn, page, limit)
                missing = page.get("unavailableTurnIds")
                require(missing in ([], [self.turn]))
                if not missing:
                    # An item can yield several different facts with the
                    # same ordinal. Compare the entire original fact.
                    marks = [content.stamp(self.codec, fact) for fact in page["data"]]
                    previous = _boundary(marks, position.get("previous"))
                    for row in facts:
                        if result_size(row) > content.RECORD_BUDGET:
                            row.update(record={"type": row["record"]["type"]}, truncated=True, original_bytes=encoded_size(row),
                                       truncated_fields=["/record"], items_read=self.access.args(self.turn,
                                       location=position["location"]))
                    after = advance(page, position.get("next"))
                    return {"source": "metadata", "data": facts, "nextCursor":
                            self.codec.issue({**position, "previous": previous, "next": after}) if after else None}
        # A null/pending page is different from a complete empty page. Never
        # pass its cursor to the original-item method.
        items = await self.items({"location": position["location"]})
        return {**items, "limitation": "Metadata unavailable. Showing original items from the start of this turn."}

    def entry(self, row, location, *, anchor=None):
        turn, key = _key(row)
        self.access.match(row, turn, key)
        if content.hidden(row):
            require(anchor is not None, "This saved item is no longer visible")
            return {"turnId": turn, "item": {"id": key, "type": "omitted"},
                    "limitation": "Hidden item details are unavailable."}, []
        value, images = content.project(self.access, turn, row["item"])
        deferred = row.get("outputDeferred", False)
        output = _OUTPUT.get(value["type"])
        require(type(deferred) is bool and (not deferred or output is not None))
        data = {"turnId": turn, "item": value, **content.fields(row, "startedAtMs", "completedAtMs", "outputDeferred")}
        if output and value.get(output) is None and not deferred:
            data["limitation"] = "No saved output was returned with this item. Check the original in Codex."
        if not self.access.supports(READ):
            data["limitation"] = _UNAVAILABLE
        elif anchor is not None or images:
            omitted = output if deferred else None
            stamp = content.fingerprint(self.access.codec("items", turn), row, omitted)
            detail = {"location": location, "item": key, "stamp": stamp,
                      "omitted": omitted, "deferred": deferred, "refs": any(image.deferred for image in images)}
            if anchor is not None:
                data["read"] = self.access.args(turn, mode="read", **detail)
                if self.access.supports(ITEMS, "cursor.itemId"):
                    data["after"] = self.access.args(turn, mode="after", **anchor, **detail)
            if images:
                data["images"] = [{**image.describe(), "read": self.access.args(turn, mode="image",
                                  image=image.index, **detail)} for image in images]
        return data, images

    async def anchor(self, position, keys):
        expected = self.turn, position["item"]
        require(expected not in keys, "Native item anchor was not exclusive")
        if position["successor"]:
            require(keys and digest(keys[0]) == position["successor"], "Native item anchor changed")
            return
        # An anchor at the previous page boundary has no known successor.
        # Confirm adjacency with one reverse read, never guess from item IDs.
        before = {"type": "item", "itemId": keys[0][1]} if keys else None
        reverse = await self.access.call(ITEMS, turnId=self.turn, sortDirection="desc", cursor=before, limit=1,
                                         **self.access.options(ITEMS, output=True))
        require(reverse["data"] and _key(reverse["data"][0]) == expected, "Native item anchor changed")
        self.access.match(reverse["data"][0], *expected)
        self.access.match(reverse["data"][0]["item"], *expected)

    async def items(self, position):
        mode = position.get("mode")
        anchor = mode == "after"
        cursor = position["next"][0] if "next" in position else None
        selection = {}
        if self.turn:
            selection = await self.prove({self.turn}, position.get("location"))
            if mode == "metadata":
                return await self.metadata(position, selection[self.turn][0])
            if mode in ("read", "image", "after"):
                result = await self.target(position)
                if not anchor:
                    return result
                if not self.access.supports(ITEMS, "cursor.itemId"):
                    raise self.codec.expired()
                cursor = {"type": "item", "itemId": position["item"]}
        page = await self.access.call(ITEMS, **({"turnId": self.turn} if self.turn else {}), cursor=cursor, limit=self.limit,
            sortDirection="asc", **self.access.options(ITEMS, output=self.turn is not None))
        rows = page["data"]
        keys = [_key(row) for row in rows]
        require(len(set(keys)) == len(keys) and all(not self.turn or key[0] == self.turn for key in keys))
        remaining = position.get("remaining")
        if remaining is not None:
            # A scoped listing previously showed the end. Even if a server
            # ignores both directions of an anchor, it cannot restart there.
            require(len(keys) <= remaining and (len(keys) == remaining) == (page.get("nextCursor") is None)
                    and (keys or not remaining), "Native item continuation changed its known end")
        elif self.turn and page.get("nextCursor") is None:
            remaining = len(keys)
        if anchor:
            await self.anchor(position, keys)
        if not self.turn:
            selection = await self.prove({turn for turn, _ in keys})
        data = []
        for index, row in enumerate(rows):
            successor = keys[index + 1] if index + 1 < len(keys) else None
            expected = digest(successor) if successor and successor[0] == row["turnId"] else None
            previous = position.get("previous")
            start = digest(keys[0])
            after = {"successor": expected,
                     "previous": [previous[0] if previous else start, start, digest(keys[index])]}
            if remaining is not None:
                after["remaining"] = remaining - index - 1
            elif successor is None and page.get("nextCursor") is None:
                after["remaining"] = 0
            value, _ = self.entry(row, selection[row["turnId"]][1], anchor=after)
            data.append(content.preview(value, "item"))
        location = selection[self.turn][1] if self.turn else None
        following = _more(self.codec, page, position, keys, location=location,
                          remaining=remaining - len(keys) if remaining is not None else None)
        return {"data": data, "source": "items", "nextCursor": following}

    async def target(self, position):
        if not self.access.supports(READ):
            raise BridgeError(_UNAVAILABLE, code="optional_native_capability_unavailable", next_steps=[RESTART])
        key = position["item"]
        options = self.access.options(READ, output=position["mode"] == "after" and position["deferred"])
        if not position["refs"]:
            # A source can retain inline bytes even when a list requests
            # deferral. Reproduce the observed representation on disclosure.
            options.pop("deferImages", None)
        try:
            page = await self.access.call(READ, turnId=self.turn, itemIds=[key], **options)
        except OptionalCapabilityUnavailable as exc:
            exc.next_steps.append(_UNAVAILABLE)
            raise
        rows = page.get("data")
        require(isinstance(rows, list) and len(rows) <= 1 and page.get("nextCursor") is None)
        if not rows:
            raise BridgeError("This saved item no longer exists. Refresh the turn.", code="not_found")
        require(_key(rows[0]) == (self.turn, key))
        data, images = self.entry(rows[0], position["location"])
        omitted = position["omitted"]
        item = data["item"]
        if content.fingerprint(self.codec, rows[0], omitted) != position["stamp"]:
            raise self.codec.expired()
        if position["mode"] == "after":
            return None
        if data.get("outputDeferred") or position["deferred"] and (not item.get(omitted) or
                omitted == "result" and not item["result"]["content"]):
            raise BridgeError("Deferred output was not saved or returned. Inspect the source item in Codex.",
                              code="state_conflict")
        if omitted:
            # The first explicit read supplies the omitted body. Pin it too,
            # including bytes that redaction can make look identical.
            full = content.fingerprint(self.codec, rows[0])
            if position.get("body", full) != full:
                raise self.codec.expired()
            position = {**position, "body": full}
        if position["mode"] == "image":
            source = next((image for image in images if image.index == position["image"]), None)
            if not source:
                raise self.codec.expired()
            raw = source.value
            if source.deferred:
                if not self.access.supports(IMAGES):
                    raise BridgeError("Deferred image reads are unavailable. Inspect this image in Codex.",
                                      code="optional_native_capability_unavailable")
                options = {"sourceKey": raw["sourceKey"]} if raw.get("sourceKey") is not None else {}
                reply = await self.access.call(IMAGES, turnId=self.turn, itemId=key, index=source.index, **options)
                require(source.field in reply and len({"url", "result"} & reply.keys()) == 1)
                raw = reply[source.field]
            payload, mime = content.image_bytes(raw, source.field)
            result = content.chunk(self.codec, position, self.turn, key, payload, mime)
            return {**result, "source": "image"}
        if "offset" in position or result_size(data) > content.RECORD_BUDGET:
            return {**content.chunk(self.codec, position, self.turn, key, data), "source": "item"}
        return {"source": "item", "data": [data], "nextCursor": None}


def _local_boundary(task):
    # thread/read itself may be the reason recovery is required. Show only
    # an already observed boundary, without querying an unverifiable owner.
    rows = []
    if task.get("turn_id"):
        key = identity(task["turn_id"])
        rows.append({"id": key, "logical_turn_id": key, "status": task.get("turn_status")})
    return {"source": "local", "data": rows, "nextCursor": None,
            "limitation": "Only the last observed turn is shown. Resume to verify native history."}


async def page(service, task_id, kind, cursor, limit, turn_id):
    # Direct callers must reject an inapplicable filter before broader reads.
    query = {"task_id": task_id, "kind": kind, "limit": limit}
    if turn_id is not None:
        query["turn_id"] = turn_id
    if cursor is not None:
        query["cursor"] = cursor
    arguments("codex_history", query)
    task = owner(service, task_id)
    if turn_id is not None:
        identity(turn_id)
    if task_id in service.protocol_quarantine and kind == "turns" and not cursor:
        return _local_boundary(task)
    if cursor is None:
        await service.ensure_backend(passive=True)
    access = Access(service, task)
    reader = History(access, kind, turn_id, limit)
    if cursor is not None and not access.backend.alive:
        raise reader.codec.expired()
    position, = reader.codec.read(cursor) if cursor is not None else ({},)
    try:
        await access.verify()
        result = await (reader.turns(position) if kind == "turns" else reader.items(position))
        await access.verify()
        return result
    except NativeCompatibilityError as exc:
        if kind == "turns" and not cursor and exc.details.get("method") == "thread/read":
            access.check()
            return _local_boundary(task)
        raise
    except OptionalCapabilityUnavailable:
        raise
    except RpcError as exc:
        raise service.unavailable_conversation(task, exc, message="Codex could not read the requested saved history. "
            "Refresh the same task or inspect this item in Codex.") from exc
