"""Stateless, scoped continuations over the broker's indexed task history."""

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass

from .security import BridgeError


def signed(prefix, key, values):
    """Keep the existing per-task outcome token encoding."""
    body = json.dumps(values, separators=(",", ":")).encode()
    signature = hmac.new(key, body, hashlib.sha256).hexdigest()
    return prefix + base64.urlsafe_b64encode(body).decode() + "." + signature


def verified(token, prefix, key, limit):
    if not isinstance(token, str) or not token.startswith(prefix) or len(token) > limit:
        raise ValueError
    encoded, signature = token[len(prefix):].split(".")
    body = base64.b64decode(encoded, altchars=b"-_", validate=True)
    # Reject alternate spellings, including changed padding bits.
    if (base64.urlsafe_b64encode(body).decode() != encoded
            or not hmac.compare_digest(signature, hmac.new(key, body, hashlib.sha256).hexdigest())):
        raise ValueError
    return json.loads(body)


class Continuation:
    """Bind the signed position to a database, retention epoch and exact query."""

    def __init__(self, identity, kind, restart, *scope, limit=2048):
        database, epoch = identity
        context = json.dumps(["page-v1", epoch, kind, *scope], separators=(",", ":")).encode()
        self.key = hmac.digest(database.encode(), context, "sha256")
        self.kind, self.restart, self.limit = kind, restart, limit

    def expired(self):
        return BridgeError(f"Invalid or expired {self.kind} cursor, or its scope changed. {self.restart}",
            code="cursor_expired", details={"cursor_kind": self.kind, "resume_cursor": None},
            next_steps=[self.restart])

    def read(self, token):
        try:
            return verified(token, "page:", self.key, self.limit)
        except (TypeError, ValueError):
            raise self.expired() from None

    def issue(self, *position):
        token = signed("page:", self.key, position)
        if len(token) > self.limit:
            raise BridgeError("The next page cursor exceeds the input limit", code="result_too_large",
                              next_steps=[self.restart])
        return token


@dataclass(frozen=True)
class TaskScan:
    """Newest first. An offset is only used to enter a legacy scan.

    Saves and updates preserve rowids. Deletion keeps a tombstone, and
    maintenance advances the retention epoch before any VACUUM.
    """
    cursor: Continuation
    watermark: int
    through: int
    offset: int

    @classmethod
    def start(cls, store, kind, restart, token, offset, *scope):
        cursor = Continuation(store.scan_identity(), kind, restart, "rowid-desc", *scope)
        if token is None:
            watermark = store.task_watermark()
            return cls(cursor, watermark, watermark, offset)
        if offset:
            raise BridgeError("Use the page cursor or a numeric offset separately", code="invalid_arguments")
        watermark, last, consumed = cursor.read(token)
        return cls(cursor, watermark, last - 1, consumed)

    def advance(self, last, consumed):
        return self.cursor.issue(self.watermark, last, consumed)
