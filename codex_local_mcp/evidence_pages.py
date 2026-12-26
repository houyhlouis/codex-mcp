"""Optional byte offsets into immutable layout-11 turn_results JSON.

Only capture and a missing/damaged index read a whole large revision. The
authoritative row, its canonical hash and the order of its arrays never change.
SQLite incremental I/O reads TEXT as the original UTF-8 bytes.
"""

import hashlib
import json
import re

from .security import BridgeError

CATEGORIES = ("agent_claims", "observed_commands", "reported_changes", "artifacts", "limitations")
PAGE_BYTES = 16 * 1024
IDENTITY = "rowid,id,task_id,turn_id,revision,sha256"


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


# This table is disposable. Even a rollback to a broker unaware of it must
# discard the affected ranges on prune, update or INSERT OR REPLACE (which
# does not necessarily fire SQLite's DELETE triggers).
_SCHEMA = {
    "evidence_offsets": """CREATE TABLE evidence_offsets (
        result_id TEXT, category TEXT, ordinal INTEGER, position INTEGER, size INTEGER,
        digest BLOB, metadata BLOB, PRIMARY KEY(result_id,category,ordinal)) WITHOUT ROWID""",
}
for _event, _sides in (("INSERT", ("NEW",)), ("DELETE", ("OLD",)), ("UPDATE", ("OLD", "NEW"))):
    _name = "evidence_removed" if _event == "DELETE" else "evidence_before_" + _event.lower()
    _sql = f"CREATE TRIGGER {_name} BEFORE {_event} ON turn_results BEGIN"
    for _side in _sides:
        # Appending a later revision cannot change which terminal was first.
        # Any change in the covered prefix invalidates the terminal pointer.
        _sql += f"""
            DELETE FROM evidence_offsets WHERE category='terminal' AND position>={_side}.revision
                AND result_id=(SELECT id FROM turn_results WHERE task_id={_side}.task_id
                    AND turn_id={_side}.turn_id ORDER BY revision LIMIT 1);
            DELETE FROM evidence_offsets WHERE result_id={_side}.id;"""
    if "NEW" in _sides:
        _sql += """
            DELETE FROM evidence_offsets WHERE result_id=(SELECT id FROM turn_results
                WHERE task_id=NEW.task_id AND turn_id=NEW.turn_id AND revision=NEW.revision);"""
    _SCHEMA[_name] = _sql + " END"


def _invalid():
    return BridgeError("Stored turn result failed its integrity check", code="state_invalid")


def _verify(row, value, *, stream=False):
    if (not isinstance(value, dict) or value.get("task_id") != row["task_id"] or value.get("turn_id") != row["turn_id"]
            or any(not isinstance(value.get(k), list) for k in CATEGORIES)):
        raise _invalid()
    if stream:
        # An old revision may be large. Check the original canonical digest
        # without allocating a second complete encoding alongside its values.
        digest = hashlib.sha256()
        encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for part in encoder.iterencode(value):
            digest.update(part.encode())
    else:
        digest = hashlib.sha256(canonical(value))
    if digest.hexdigest() != row["sha256"]:
        raise _invalid()


def _digest(row, category, ordinal, position, data):
    # A range copied from another category/revision, or moved to a different
    # ordinal in the same revision, cannot pass the checksum.
    check = hashlib.sha256(canonical([row["id"], row["task_id"], row["turn_id"], row["sha256"], row["revision"],
                                      category, ordinal, position]))
    check.update(data)
    return check.digest()


def _ranges(raw, captured):
    """Locate complete JSON values, including escaped strings and nested arrays.

    Use the standard decoder for every key/value. Keep character positions
    separate from byte offsets for historical JSON written with non-ASCII text.
    """
    text = raw.decode("utf-8")
    decode = json.JSONDecoder().raw_decode
    space = re.compile(r"[ \n\r\t]*").match

    def after(i, token):
        if text[i] != token:
            raise ValueError
        return space(text, i + 1).end()

    value, spans = {}, []
    i = after(space(text).end(), "{")
    byte_pos = last = 0
    while True:
        key, i = decode(text, i)
        if not isinstance(key, str) or key in value:
            raise ValueError
        i = after(space(text, i).end(), ":")
        if key not in CATEGORIES:
            value[key], i = decode(text, i)
        else:
            entries = value[key] = []
            i = after(i, "[")
            begin = ordinal = None
            index = 0
            while text[i] != "]":
                entry, end = decode(text, i)
                byte_pos += len(text[last:i].encode())
                stop = byte_pos + len(text[i:end].encode())
                if begin is not None and stop - begin > PAGE_BYTES:
                    spans.append((key, ordinal, begin, previous - begin))
                    begin = None
                if begin is None:
                    begin, ordinal = byte_pos, index
                # A new capture already owns the decoded and hashed values.
                if captured is None:
                    entries.append(entry)
                index += 1
                previous = byte_pos = stop
                last = end
                i = space(text, end).end()
                if text[i] == "]":
                    break
                i = after(i, ",")
                if text[i] == "]":
                    raise ValueError
            if begin is not None:
                spans.append((key, ordinal, begin, previous - begin))
            i += 1
        i = space(text, i).end()
        if text[i] == "}":
            if after(i, "}") != len(text):
                raise ValueError
            return (captured if captured is not None else value), spans
        i = after(i, ",")


def select(value, counts, read, offset=0, limit=0, *, terminal=False):
    """Slice the combined category order without flattening the revision."""
    result = {**value, **{k: [] for k in CATEGORIES}}
    if terminal:
        if value["status"] != "inProgress":
            if counts["agent_claims"]:
                result["agent_claims"] = read("agent_claims", counts["agent_claims"] - 1, 1)
            result["artifacts"] = read("artifacts", 0, min(counts["artifacts"], limit))
        return result
    for key in CATEGORIES:
        count = min(limit, max(0, counts[key] - offset))
        if count:
            result[key] = read(key, offset, count)
            limit -= count
        offset = max(0, offset - counts[key])
    return result


class RevisionPages:
    def __init__(self, db):
        self.db = db
        self.schema_version = None
        self.installed = False
        self.changes = 0

    def _layout(self):
        return dict(self.db.execute("""SELECT name,sql FROM sqlite_master
            WHERE name COLLATE NOCASE IN (?,?,?,?) OR tbl_name='evidence_offsets'""", tuple(_SCHEMA)))

    def ensure(self, *, install=True):
        # Lazy installation keeps opening a store for inspection, backup or
        # offline maintenance free of cache writes. DDL rolls back with capture.
        version = self.db.execute("PRAGMA schema_version").fetchone()[0]
        if self.schema_version == version and (self.installed or not install):
            return self.installed
        definitions = self._layout()
        if not definitions and not install:
            self.schema_version, self.installed = version, False
            return False
        if any(name not in _SCHEMA or sql != _SCHEMA[name] for name, sql in definitions.items()):
            # A future version or an unrelated object is never ours to alter.
            raise BridgeError("Unrecognized evidence index layout", code="state_invalid")
        if definitions != _SCHEMA:
            if "evidence_offsets" in definitions:
                # Without all invalidation triggers, no range is trusted.
                self.changes += self.db.execute("DELETE FROM evidence_offsets").rowcount
            for name, sql in _SCHEMA.items():
                if name not in definitions:
                    self.db.execute(sql)
            version = self.db.execute("PRAGMA schema_version").fetchone()[0]
        self.schema_version, self.installed = version, True
        return True

    def _build(self, row, raw, captured=None):
        value, spans = _ranges(raw, captured)
        if captured is None:
            _verify(row, value, stream=True)
        counts = {k: len(value[k]) for k in CATEGORIES}
        head = json.dumps([{**value, **{k: [] for k in CATEGORIES}}, counts], ensure_ascii=False).encode()
        identity = row["id"]

        def records():
            yield (identity, "", 0, 0, len(raw), _digest(row, "", 0, len(raw), head), head)
            for key, ordinal, pos, size in spans:
                digest = _digest(row, key, ordinal, pos, raw[pos:pos + size])
                yield (identity, key, ordinal, pos, size, digest, None)

        self.changes += self.db.execute("DELETE FROM evidence_offsets WHERE result_id=? AND category!='terminal'", (identity,)).rowcount
        self.changes += self.db.executemany("INSERT INTO evidence_offsets VALUES (?,?,?,?,?,?,?)", records()).rowcount
        return value

    def _first(self, task, turn):
        return self.db.execute(f"""SELECT {IDENTITY} FROM turn_results
            WHERE task_id=? AND turn_id=? ORDER BY revision LIMIT 1""", (task, turn)).fetchone()

    def _remember(self, first, last, status):
        # The first retained row anchors a checked prefix of in-progress
        # observations, ending either there or at its first terminal revision.
        payload = canonical([last["id"], last["sha256"], status])
        check = _digest(first, "terminal", 0, last["revision"], payload)
        self.changes += self.db.execute("""INSERT OR REPLACE INTO evidence_offsets
            VALUES (?,'terminal',0,?,0,?,?)""", (first["id"], last["revision"], check, payload)).rowcount

    def _remembered(self, first):
        if not self.ensure(install=False):
            return None
        cached = self.db.execute("""SELECT position,digest,metadata FROM evidence_offsets
            WHERE result_id=? AND category='terminal' AND ordinal=0""", (first["id"],)).fetchone()
        if cached and isinstance(cached[2], bytes) and type(cached[0]) is int:
            revision, check, payload = cached
            if _digest(first, "terminal", 0, revision, payload) == check:
                result_id, digest, status = json.loads(payload)
                return result_id, revision, digest, status

    def insert(self, row, value, previous, prior_status):
        text = json.dumps(value)
        active = value["status"] == "inProgress" or prior_status == "inProgress"
        self.ensure(install=active or len(text) > PAGE_BYTES)
        self.db.execute("""INSERT INTO turn_results VALUES
            (:id,:task_id,:turn_id,:revision,:created_at,:sha256,:data)""", {**row, "data": text})
        if len(text) > PAGE_BYTES:  # Capture uses ASCII-escaped json.dumps.
            self._build(row, text.encode(), value)
        if active:
            first = self._first(row["task_id"], row["turn_id"])
            if previous is None or (prior_status == "inProgress" and (previous["id"] == first["id"]
                    or self._remembered(first) == (previous["id"], previous["revision"], previous["sha256"], prior_status))):
                self._remember(first, row, value["status"])

    def terminal(self, task, turn, limit):
        first = self._first(task, turn)
        if first is None:
            return None
        pointer = self._remembered(first)
        if pointer and pointer[3] != "inProgress":
            row = self.db.execute(f"""SELECT {IDENTITY} FROM turn_results
                WHERE task_id=? AND turn_id=? AND id=? AND revision=? AND sha256=?""", (task, turn, *pointer[:3])).fetchone()
            if row is None:
                raise _invalid()
            value, counts = self.read(row, limit=limit, terminal=True)
            if value["status"] != pointer[3]:
                raise _invalid()
            return row, value, counts
        # An old release may have written any number of unindexed revisions.
        # Discover the first terminal in order once, never from the latest row.
        for row in self.db.execute(f"""SELECT {IDENTITY} FROM turn_results
                WHERE task_id=? AND turn_id=? ORDER BY revision""", (task, turn)):
            value, counts = self.read(row, limit=limit, terminal=True)
            if value["status"] != "inProgress":
                if first["id"] != row["id"]:
                    self.ensure()
                    self._remember(first, row, value["status"])
                return row, value, counts
        return None

    def _indexed(self, row, blob, offset, limit, terminal):
        identity = row["id"]
        head = self.db.execute("""SELECT size,digest,metadata FROM evidence_offsets
            WHERE result_id=? AND category='' AND ordinal=0""", (identity,)).fetchone()
        if not head or head[0] != len(blob) or _digest(row, "", 0, len(blob), head[2]) != head[1]:
            raise ValueError
        value, counts = json.loads(head[2])

        def read(category, start, count):
            if not count:
                return []
            entries = []
            rows = self.db.execute("""SELECT ordinal,position,size,digest FROM evidence_offsets
                WHERE result_id=? AND category=? AND ordinal >= (
                    SELECT MAX(ordinal) FROM evidence_offsets WHERE result_id=? AND category=? AND ordinal<=?
                ) AND ordinal<? ORDER BY ordinal""", (identity, category, identity, category, start, start + count))
            for ordinal, pos, size, digest in rows:
                if pos < 0 or size <= 0 or pos + size > len(blob):
                    raise ValueError
                blob.seek(pos)
                data = blob.read(size)
                if _digest(row, category, ordinal, pos, data) != digest:
                    raise ValueError
                chunk = json.loads(b"[" + data + b"]")
                if entries and start + len(entries) != ordinal:
                    raise ValueError
                entries.extend(chunk[max(0, start - ordinal):start + count - ordinal])
            if len(entries) != count:
                raise ValueError
            return entries

        return select(value, counts, read, offset, limit, terminal=terminal), counts

    def read(self, row, offset=0, limit=0, *, terminal=False, readonly=False):
        """For read-only inspection, omit large results that require installation or repair."""
        try:
            with self.db.blobopen("turn_results", "data", row["rowid"], readonly=True) as blob:
                if len(blob) > PAGE_BYTES:
                    if readonly:
                        # Even ensure(install=False) can repair missing triggers.
                        # Trust only an intact index and its invalidation rules.
                        if self._layout() != _SCHEMA:
                            return None
                    else:
                        self.ensure()
                    try:
                        return self._indexed(row, blob, offset, limit, terminal)
                    except (ValueError, TypeError, KeyError, OverflowError):
                        if readonly:
                            return None
                        blob.seek(0)
                        value = self._build(row, blob.read())
                else:
                    value = json.loads(blob.read())
                    _verify(row, value)
            counts = {k: len(value[k]) for k in CATEGORIES}
            def read(key, start, count):
                return value[key][start:start + count]
            return select(value, counts, read, offset, limit, terminal=terminal), counts
        except (ValueError, TypeError, KeyError, IndexError, RecursionError, OverflowError) as exc:
            raise _invalid() from exc
