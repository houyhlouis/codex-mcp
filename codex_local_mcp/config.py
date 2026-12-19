"""Optional server settings. Work directories are selected by MCP callers."""
import hashlib
import json
import os
import stat
import tomllib
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path

from . import __version__
from .platforms import IS_WINDOWS, binary_candidate, default_state_dir, resolve_codex
from .security import BridgeError, within, read_config_file, checked_directory, toolchain_path
from .resources import validate_budget


def effective_codex_home():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()
    return os.path.normcase(os.path.realpath(home))


@dataclass(frozen=True)
class Config:
    path: Path | None
    state_dir: Path
    codex: str
    max_tasks: int = 4
    approval_relay: bool = False
    allow_external_tools: bool = False
    toolchain_paths: tuple[Path, ...] = ()
    sandbox_process_check: bool = True
    budget: dict | None = None
    worktrees: bool = False
    worktree_root: Path | None = None
    codex_home: str = field(default_factory=effective_codex_home)

    @property
    def socket(self):
        return self.state_dir / "broker.sock"

    @property
    def endpoint(self):
        if IS_WINDOWS:
            from .windows import current_sid
            identity = current_sid() + "|" + os.path.normcase(str(self.state_dir))
            return "\\\\.\\pipe\\codex-mcp-" + hashlib.sha256(identity.encode()).hexdigest()[:32]
        return str(self.socket)

    @property
    def fingerprint_inputs(self):
        return {"bridge_version": __version__, "config_path": str(self.path) if self.path else None,
                "state_dir": str(self.state_dir), "codex": self.codex, "codex_home": self.codex_home, "max_tasks": self.max_tasks,
                "approval_relay": self.approval_relay, "allow_external_tools": self.allow_external_tools,
                "toolchain_paths": [str(p) for p in self.toolchain_paths],
                "sandbox_process_check": self.sandbox_process_check, "budget": self.budget or {},
                "worktrees": self.worktrees, "worktree_root": str(self.worktree_root) if self.worktree_root else None}

    @property
    def fingerprint(self):
        data = list(self.fingerprint_inputs.values())
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    @property
    def codex_home_digest(self):
        """Identify a home mismatch on refusal without sending either path."""
        return hashlib.sha256(json.dumps(self.codex_home).encode()).hexdigest()

    def subprocess_environment(self, env=None):
        if env is None:
            env = os.environ.copy()
        # Keep Codex's implicit default when it still selects the captured home.
        if env.get("CODEX_HOME") or self.codex_home != os.path.normcase(str(Path.home() / ".codex")):
            env["CODEX_HOME"] = self.codex_home
        return env


def executable_accessible(path):
    return Path(path).is_file() and os.access(path, os.R_OK if Path(path).suffix.lower() == ".py" else os.X_OK)


@dataclass(frozen=True)
class ParsedConfig:
    """Validated settings. Only a resolved Config supplies a broker identity."""
    settings: Config

    @cached_property
    def runtime(self):
        # Pin the first successful lookup for both the ping and all later RPCs.
        try:
            executable = resolve_codex(self.settings.codex)
            if not executable_accessible(executable):
                raise ValueError(f"The Codex program at {executable} cannot be run or read")
        except (OSError, ValueError) as exc:
            raise BridgeError(str(exc), next_steps=[
                "Install Codex or set codex_binary to the absolute path of a working Codex executable"
            ]) from exc
        return replace(self.settings, codex=executable)


def environment_identity(codex_home=None):
    """Only home paths and opaque profile selection, never auth/environment dumps."""
    profile = os.environ.get("CODEX_PROFILE")
    return {"codex_home": codex_home or effective_codex_home(),
            "profile_selection": "bridge-managed permission profiles; no CLI --profile",
            "profile_selection_digest": hashlib.sha256(profile.encode()).hexdigest() if profile is not None else None}


def checked_worktree_root(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise BridgeError("worktree_root must be an absolute private directory", code="invalid_arguments")
    path = Path(value).expanduser()
    if not path.is_absolute() or ".." in path.parts or "\x00" in value:
        raise BridgeError("worktree_root must be an absolute private directory", code="invalid_arguments")
    if within(Path.home().resolve(), path.resolve()):
        raise BridgeError("worktree_root must use a dedicated private directory, not the home directory or a filesystem root", code="invalid_arguments")
    existing = path
    while not os.path.lexists(existing):
        existing = existing.parent
    checked_directory(existing)
    if path.exists():
        if IS_WINDOWS:
            from .windows import api, open_handle
            try:
                handle = open_handle(path, directory=True)
                try:
                    api().check_access(handle)
                finally:
                    api().kernel.CloseHandle(handle)
            except OSError as exc:
                raise BridgeError("worktree_root must be owned by this user with private permissions", code="invalid_arguments") from exc
        else:
            info = path.stat()
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise BridgeError("worktree_root must be owned by this user with private permissions (0700 on POSIX)", code="invalid_arguments")
    return path.resolve()


def _valid_legacy_toolchains(settings, entries):
    """Recognize pre-upgrade settings for shutdown and offline maintenance only."""
    try:
        for entry in entries:
            path = Path(entry).expanduser()
            if not path.is_absolute():
                return False
            target = path.resolve(strict=True)
            if (within(Path.home().resolve(), target) or within(settings.state_dir, target)
                    or (settings.path and within(settings.path, target))):
                return False
    except (OSError, ValueError, RuntimeError):
        return False
    return True


def load_config(filename=None, legacy_stop=False, *, defer_binary=False):
    path = Path(filename).expanduser().absolute() if filename else None
    data = tomllib.loads(read_config_file(path)) if path else {}
    if legacy_stop:
        data.pop("workspace_roots", None)
    if "workspace_roots" in data:
        raise BridgeError("workspace_roots was removed. The main agent must select/create a project and pass workdir or project_id to each task")
    allowed = {"state_dir", "codex_binary", "max_tasks", "approval_relay", "allow_external_tools", "toolchain_paths", "sandbox_process_check", "budget", "worktrees", "worktree_root"}
    if set(data) - allowed:
        raise BridgeError("Unknown configuration keys: " + ", ".join(sorted(set(data) - allowed)))
    value = data.get("state_dir", str(default_state_dir()))
    if not isinstance(value, str):
        raise BridgeError("state_dir must be a path string")
    state = Path(value).expanduser()
    if not state.is_absolute() or state.is_symlink() or within(Path.home().resolve(), state.resolve()):
        raise BridgeError("Use a dedicated absolute private state directory, not the home directory or a filesystem root")
    # Do not follow a junction/symlink hidden in an existing parent.
    parent = state
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    checked_directory(parent)
    state = state.resolve()
    if not IS_WINDOWS and len(os.fsencode(state / "broker.sock")) > 100:
        raise BridgeError("state_dir is too long for a Unix socket path (100 byte limit)")
    binary = data.get("codex_binary", "codex")
    if not isinstance(binary, str):
        raise BridgeError("codex_binary must be a bare command name or an absolute path")
    if not legacy_stop:
        try:
            binary_candidate(binary)
        except ValueError as exc:
            raise BridgeError(str(exc)) from exc
    maximum = data.get("max_tasks", 4)
    if type(maximum) is not int or not 1 <= maximum <= 32:
        raise BridgeError("max_tasks must be between 1 and 32")
    for key, default in (("approval_relay", False), ("allow_external_tools", False), ("sandbox_process_check", True), ("worktrees", False)):
        if type(data.get(key, default)) is not bool:
            raise BridgeError(f"{key} must be boolean")
    toolchains = data.get("toolchain_paths", [])
    if not isinstance(toolchains, list) or any(not isinstance(p, str) for p in toolchains):
        raise BridgeError("toolchain_paths must be an array of absolute paths")
    settings = Config(path.resolve() if path else None, state, binary, maximum,
                      data.get("approval_relay", False), data.get("allow_external_tools", False), (),
                      data.get("sandbox_process_check", True), validate_budget(data.get("budget", {})),
                      data.get("worktrees", False), checked_worktree_root(data.get("worktree_root")))
    if toolchains:
        try:
            settings = replace(settings, toolchain_paths=tuple(toolchain_path(settings, p) for p in toolchains))
        except BridgeError:
            if not legacy_stop or defer_binary or not _valid_legacy_toolchains(settings, toolchains):
                raise
            # Stop ignores the fingerprint. Never carry old grants into a profile.
    parsed = ParsedConfig(settings)
    if defer_binary:
        return parsed
    try:
        return parsed.runtime
    except BridgeError:
        if not legacy_stop:
            raise
        return settings
