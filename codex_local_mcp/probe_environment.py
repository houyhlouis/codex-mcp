"""Isolated child environments for native checks that need no account."""

import os
from pathlib import Path


def probe_environment(root: Path) -> dict[str, str]:
    """Prepare one probe under a fresh, private temporary directory."""
    root = root.resolve()
    home, codex, temporary = root / "home", root / "codex-home", root / "tmp"
    for directory in (home, codex, temporary):
        directory.mkdir(mode=0o700)
    # Keep executable lookup for npm launchers. Never copy the caller's
    # credentials, profiles, interpreters' startup options or home paths.
    env = {"PATH": os.environ.get("PATH", os.defpath),
           "HOME": str(home), "USERPROFILE": str(home), "CODEX_HOME": str(codex),
           "TMPDIR": str(temporary), "TEMP": str(temporary), "TMP": str(temporary)}
    if os.name == "nt":
        env.update({key: os.environ[key] for key in ("PATHEXT", "SYSTEMROOT", "COMSPEC")
                    if key in os.environ})
        env.update(APPDATA=str(home / "AppData" / "Roaming"),
                   LOCALAPPDATA=str(home / "AppData" / "Local"))
    return env
