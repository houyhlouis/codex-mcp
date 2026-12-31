"""Required Tests jobs shared by the offline checklist and authenticated gate."""

from dataclasses import dataclass

REPOSITORY = "houyhlouis/codex-mcp"
REPOSITORY_ID = 1450335811
WORKFLOW_ID = 411271446
WORKFLOW = ".github/workflows/tests.yml"

CANARY = "protocol-canary"
SCHEMAS = "Verify MCP fixtures against the pinned upstream specifications"
CLIENT = "Exercise Codex as a client of a synthetic MCP server"
SETUP = ("Run actions/checkout@v7", "Run actions/setup-python@v7")
OFFLINE = (
    "Byte-compile sources",
    "Schema validator dependency",
    "Offline unit and IPC tests",
    "Official MCP clients in separate virtual environments",
    SCHEMAS,
    "Package install smoke test",
    "Public release build dependencies",
    "Check public wheel and sdist",
    "Build source ZIP",
    "Verify source ZIP",
)
PROTOCOL = (
    "Schema validator dependency",
    "Install tested Codex CLI",
    "Locate the native executable without a command shell shim",
    "Check generated native protocol and account-free stdio",
    "Verify native sessions with the offline provider",
    CLIENT,
    "Offline compatibility and ingress tests",
    "Report protocol result",
)


@dataclass(frozen=True)
class Job:
    key: str
    label: str
    runner: str
    steps: tuple[str, ...]
    skipped: tuple[str, ...] = ()


RUNNERS = ("ubuntu", "windows", "macos")
PYTHONS = ("3.11", "3.14")
PINS = ("0.167.0", "0.180.0")
REQUIRED = {
    f"offline ({os}-latest, {python})": Job(
        f"ci-{os}-{python}", f"CI offline / {os} / Python {python}", f"{os}-latest", SETUP + OFFLINE,
        () if (os, python) == ("ubuntu", "3.14") else (SCHEMAS,),
    ) for os in RUNNERS for python in PYTHONS
}
REQUIRED.update({
    f"protocol ({os}-latest, {pin})": Job(
        f"ci-protocol-{os}-{pin}", f"CI pinned protocol and contracts / {os} / Codex {pin}",
        f"{os}-latest", SETUP + PROTOCOL, () if pin == "0.180.0" else (CLIENT,),
    ) for os in RUNNERS for pin in PINS
})
REQUIRED.update({
    f"windows-wire ({python})": Job(
        f"ci-windows-wire-{python}", f"CI Windows wire stress / Python {python}", "windows-latest",
        SETUP + ("Capture 50 consecutive native wire transcripts", "Verify all 50 pinned captures",
                 "Preserve per-attempt timings and redacted failure diagnostics"),
    ) for python in PYTHONS
})
REQUIRED["routing"] = Job(
    "ci-routing", "CI routing controls", "ubuntu-latest",
    SETUP + ("Install routing dependencies", "Run positive routing controls", "Run negative routing controls",
             "Verify scripted routing reports", "Preserve scripted routing reports",
             "Capture both profiles and run scripted v4 controls", "Independently replay all scripted v4 trials",
             "Preserve scripted v4 diagnostics only"),
)
REQUIRED["upgrade"] = Job(
    "ci-upgrade", "CI upgrade and rollback", "ubuntu-latest",
    SETUP + ("Install pinned release tools in an isolated environment",
             "Verify migration manifest and build the release candidate", "Rehearse upgrade and rollback",
             "Verify the release candidate against both installed upgrades", "Preserve upgrade and rollback reports",
             "Preserve the verified release candidate"),
)
CANARY_JOB = Job(
    "latest", "Latest CLI canary", "ubuntu-latest",
    SETUP + ("Schema validator dependency", "Install current Codex CLI",
             "Check for native protocol drift and account-free stdio", "Preserve stable CLI canary evidence",
             "Report canary result"),
)
