"""Persistent project identity and managed-worktree availability."""

import os
import time
import uuid

from .catalog_routes import recovery_guidance, tool_name
from .security import BridgeError


def project_id(path):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "codex-mcp:" + os.path.normcase(str(path))))


def project_record(path):
    key = project_id(path)
    return {"id": key, "project_id": key, "path": str(path), "created_at": time.time()}


def require_available(record):
    if record.get("removed"):
        raise BridgeError("Managed worktree project was removed; inspect or create a managed worktree before reusing it", code="state_conflict")
    if record.get("worktree_state") == "incomplete":
        raise BridgeError(f"Managed worktree is incomplete; use {tool_name('codex_worktrees')} inspect or cleanup before starting work",
            code="state_conflict", details=recovery_guidance("codex_worktrees", "Inspect the incomplete managed checkout before starting work."))
