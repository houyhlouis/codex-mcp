"""One checked project scope for skill preflight and native input selection."""

import os
import stat
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from . import projects
from .platforms import canonical_system_path
from .security import (BridgeError, checked_directory, project_boundaries, project_path, redact, toolchain_path,
                       validate_windows_path, within)


def _changed():
    return BridgeError("The project or native skill scope changed. Check access and discover skills again.",
                       code="scope_unverified")


def _identity(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)


def _boundaries(config):
    # Keep the same protected paths *and* targets throughout this request.
    # A private alias may stay put while another link in its target changes.
    home, private, files = project_boundaries(config)
    return tuple((path, path.resolve()) for path in (home, *private, *files))


def _owner(service, task):
    # The light task projection omits native permissions and approval policy.
    fields = ("thread_id", "session_id", "parent_task_id", "root_task_id", "project_id", "project",
              "access", "archived", "deleted", "native_cwd", "native_permission_profile", "native_approval_policy",
              "approval_mode", "approvals_reviewer", "can_accept_direct_input", "native_model_provider")
    return {**{k: task.get(k) for k in fields}, "epoch": service.protocol_epochs.get(task["id"], 0)}


def _directories(project, directory):
    if not os.access(directory, os.R_OK | os.X_OK):
        raise _changed()
    return (_identity(project),) if project == directory else (_identity(project), _identity(directory))


@dataclass(frozen=True)
class Scope:
    project: Path
    directory: Path
    project_id: str | None
    task_id: str | None
    owner: dict
    identity: tuple
    boundaries: tuple

    @classmethod
    def capture(cls, service, *, task_id=None, project_id=None, workdir=None):
        selectors = [v for v in (task_id, project_id, workdir) if v is not None]
        if (len(selectors) != 1 or not isinstance(selectors[0], str) or not selectors[0].strip()
                or workdir is not None and not Path(workdir).is_absolute()):
            raise BridgeError("Supply exactly one task_id, project_id or existing absolute workdir",
                              code="invalid_arguments")
        boundaries = _boundaries(service.config)
        task = service.store.get("tasks", task_id) if task_id else None
        if task:
            project_id = task["project_id"]
            descriptor = service.store.get("projects", project_id)
            projects.require_available(descriptor)
            service.checked_task(task, projects={project_id: descriptor})
            project = Path(descriptor["path"])
        else:
            project = Path(service.select_project(workdir, project_id, register=False)["path"])
        if project_id and projects.project_id(project) != project_id:
            raise _changed()
        directory, owner = project, {}
        if task:
            if Path(task["project"]) != project:
                raise _changed()
            owner = _owner(service, task)
            cwd = task.get("native_cwd", task["project"])
            if not isinstance(cwd, str) or not Path(cwd).is_absolute() or not within(Path(cwd), project):
                raise _changed()
            if Path(cwd) != project:
                directory = project_path(service.config, cwd)
                if not within(directory, project):
                    raise _changed()
        identity = _directories(project, directory)
        if _boundaries(service.config) != boundaries:
            raise _changed()
        return cls(project, directory, project_id, task_id, owner, identity, boundaries)

    def public(self):
        result = {"workdir": str(self.directory)}
        if self.project_id:
            result["project_id"] = self.project_id
        if self.task_id:
            result["task_id"] = self.task_id
        return result

    def check(self, service):
        try:
            if self.task_id and _owner(service, service.store.get("tasks", self.task_id)) != self.owner:
                raise _changed()
            key = self.project_id or projects.project_id(self.project)
            if self.project_id or service.store.db.execute("SELECT 1 FROM projects WHERE id=?", (key,)).fetchone():
                descriptor = service.store.get("projects", key)
                projects.require_available(descriptor)
                if Path(descriptor["path"]) != self.project:
                    raise _changed()
            # A checked child walk includes every component of its project.
            # Reopen the entire chain and rebind to the initial, fully checked
            # boundary set, without resolving the same project twice per RPC.
            if (checked_directory(self.directory) != self.directory
                    or _directories(self.project, self.directory) != self.identity
                    or _boundaries(service.config) != self.boundaries):
                raise _changed()
        except (BridgeError, OSError, KeyError, TypeError, ValueError, RuntimeError):
            raise _changed() from None

    def bind(self, service):
        """Re-resolve the owner at the writer boundary and after each reply."""
        backend = service.backend
        generation = backend.generation

        def guard():
            if backend is not service.backend or not backend.alive or generation != backend.generation:
                raise _changed()
            self.check(service)

        return guard


def _location(config, value):
    """Native user and built-in skills can live outside the project.

    Check the metadata without opening a skill or adding a sandbox read root.
    A native catalog path can be unavailable on the bridge filesystem.
    """
    try:
        path = canonical_system_path(Path(value))
        if not path.is_absolute() or ".." in path.parts or not path.name or "\0" in value:
            raise _changed()
        if os.name == "nt":
            validate_windows_path(value)
        try:
            info = path.lstat()
        except FileNotFoundError:
            # A missing ancestor can mask invalid later components. Check
            # those against the nearest existing, accessible filesystem.
            missing = [path.name]
            for parent in path.parents:
                try:
                    info = parent.lstat()
                except FileNotFoundError:
                    missing.append(parent.name)
                    continue
                if not stat.S_ISDIR(info.st_mode) or not os.access(parent, os.R_OK | os.X_OK):
                    raise _changed()
                break
            else:
                raise _changed()
            project_path(config, path.parent, allow_missing=True)
            if os.name == "nt":
                if any(len(part.encode("utf-16-le")) > 2 * 255 for part in missing):
                    raise _changed()
            else:
                maximum = os.pathconf(parent, "PC_NAME_MAX")
                if maximum > 0 and any(len(os.fsencode(part)) > maximum for part in missing):
                    raise _changed()
            return None
        if not stat.S_ISREG(info.st_mode) or not os.access(path, os.R_OK):
            raise _changed()
        return _identity(toolchain_path(config, path))
    except (BridgeError, OSError, ValueError, RuntimeError):
        raise _changed() from None


def _enabled(service, scope, response):
    if not isinstance(response, dict) or not isinstance(response.get("data"), list):
        raise _changed()
    candidates = []
    for group in response["data"]:
        cwd = group.get("cwd") if isinstance(group, dict) else None
        if (not isinstance(cwd, str) or not Path(cwd).is_absolute() or "\0" in cwd
                or canonical_system_path(Path(cwd)) != scope.directory or not isinstance(group.get("skills"), list)):
            raise _changed()
        for skill in group["skills"]:
            if (not isinstance(skill, dict) or not isinstance(skill.get("name"), str)
                    or not isinstance(skill.get("path"), str) or type(skill.get("enabled")) is not bool):
                raise _changed()
            if skill["enabled"]:
                candidates.append((skill["name"], skill["path"]))
    counts = Counter(name for name, _ in candidates)
    entries = {}
    for name, path in candidates:
        if (counts[name] != 1 or not name.strip() or len(name) > 100000 or not name.isprintable()
                or not path.strip() or len(path) > 100000 or not path.isprintable()
                or "[REDACTED]" in name or "[REDACTED]" in path or redact(name) != name or redact(path) != path):
            continue
        entries[name] = path, _location(service.config, path)
    return entries


async def read(service, scope, force_reload=False):
    if type(force_reload) is not bool:
        raise BridgeError("force_reload must be a boolean", code="invalid_arguments")
    await service.ensure_backend(passive=True)
    guard = scope.bind(service)
    guard()
    result = await service.backend.call("skills/list", {"cwds": [str(scope.directory)], "forceReload": force_reload},
                                        before_send=guard)
    guard()
    return result, _enabled(service, scope, result), guard


async def select(service, scope, names):
    # Every operation requests a new project catalog, including when a
    # previous preflight reported these names. A caller cannot provide paths.
    _, entries, guard = await read(service, scope)
    selected = []
    for name in names:
        if not isinstance(name, str) or name not in entries:
            raise BridgeError("Skill must uniquely identify an enabled entry in this project.",
                              code="invalid_arguments", details={"recovery_action": "discover_skills"})
        path, identity = entries[name]
        selected.append((name, path, identity))

    def check():
        guard()
        for _, path, identity in selected:
            if _location(service.config, path) != identity:
                raise _changed()

    return [{"type": "skill", "name": name, "path": path} for name, path, _ in selected], check
