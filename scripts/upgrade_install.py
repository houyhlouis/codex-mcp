"""Build and switch isolated, offline bridge installations for check_upgrade."""

import hashlib
import io
import os
import shutil
import subprocess
import sys
import tarfile
import venv
import zipfile
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import Path

from codex_local_mcp import __version__
from scripts import release_check

REPO = Path(__file__).resolve().parents[1]
BASE = "620a44e70ed50b1d7b6054f76a51e8fab21f5bc2"
RELEASE = "55498873463dc6eb97123da183c8c443ac9b612a"
BRIDGE = "b8c5ae97be146649605d107f898bb7dc01de24ae"
REVISIONS = {"0.3.0": BASE, "0.4.0": RELEASE, "0.5.0": BRIDGE}
BUILD_FILES = ("pyproject.toml", "LICENSE", "README.md")


class CheckFailed(Exception):
    pass


def check(condition, message):
    if not condition:
        raise CheckFailed(message)


def archive_sources(old, version):
    # No user-selected revision, network fallback, replacement object or checkout.
    commit = REVISIONS[version]
    files = ("server.py", "codex_local_mcp", "tests/fake_codex.py", *(BUILD_FILES if version != "0.3.0" else ()))
    archive = subprocess.run(["git", "--no-replace-objects", "archive", "--format=tar", commit, "--", *files],
        cwd=REPO, timeout=30, capture_output=True,
        env=dict(os.environ, GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1"))
    check(archive.returncode == 0, f"The pinned v{version} Git object must be present locally")
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as source:
        check(source.pax_headers.get("comment") == commit, "Unexpected Git archive identity")
        for member in source:
            if member.isdir():
                continue
            path = Path(member.name)
            module = path.parent == Path("codex_local_mcp") and path.suffix == ".py"
            check(member.isfile() and (module or member.name in files and member.name != "codex_local_mcp"),
                  "Unexpected source archive entry")
            (old / path).parent.mkdir(parents=True, exist_ok=True)
            with (old / path).open("xb") as output:
                output.write(source.extractfile(member).read())


def isolated(command, cwd, reason):
    run = subprocess.run(command, cwd=cwd, capture_output=True, timeout=90, stdin=subprocess.DEVNULL,
        env=dict(os.environ, PIP_CONFIG_FILE=os.devnull, PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1"))
    check(run.returncode == 0, reason)
    return run.stdout


def verify_wheel(path, root, version):
    modules = release_check.expected_modules(root)
    with redirect_stdout(io.StringIO()):
        release_check.inspect_wheel(path, version, modules)
    with zipfile.ZipFile(path) as wheel:
        # A same-version artifact containing different code, import hooks or
        # scripts would not rehearse this checkout.
        info = f"codex_local_mcp-{version}.dist-info/"
        check(all(name in modules or name.startswith(info) for name in wheel.namelist()),
              "Unexpected file in bridge wheel")
        check(all(wheel.read(name) == (root / name).read_bytes() for name in modules),
              "Bridge wheel differs from its source")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_installation(wheel, env, module):
    # The same venv is reused. A successful version probe alone would miss
    # files left over from the other release after a partial uninstall.
    package = module.resolve().parent
    check(package.is_relative_to(env.resolve()) and package.name == "codex_local_mcp",
          "Bridge imported outside the temporary installation")
    with zipfile.ZipFile(wheel) as artifact:
        expected = {name for name in artifact.namelist() if name.startswith("codex_local_mcp/")}
        check(release_check.expected_modules(package.parent) == expected and all(
            (package.parent / name).read_bytes() == artifact.read(name) for name in expected),
            "Installed bridge differs from wheel")


@dataclass(frozen=True)
class Installation:
    python: Path
    version: str

    @property
    def command(self):
        return [self.python, "-I", "-B", "-m", "codex_local_mcp"]


class Installer:
    def __init__(self, base, sources, candidate_wheel):
        self.base = base
        self.digests = {}
        self.wheels = {}
        for version, root in {**sources, __version__: REPO}.items():
            stage = base / ("build-" + version)
            stage.mkdir()
            if root == REPO and candidate_wheel:
                wheel = stage / candidate_wheel.name
                shutil.copyfile(candidate_wheel, wheel)
            else:
                for name in (*BUILD_FILES, *release_check.expected_modules(root)):
                    (stage / name).parent.mkdir(exist_ok=True, parents=True)
                    shutil.copyfile(root / name, stage / name)
                isolated([sys.executable, "-I", "-B", "-m", "build", "--no-isolation", "--wheel"], stage,
                         "Offline build failed. Install build, setuptools>=77.0.3 and wheel before rehearsal")
                wheel, = (stage / "dist").glob("*.whl")
            self.digests[version] = verify_wheel(wheel, root, version)
            self.wheels[version] = wheel

        # pip --python targets a pip-free venv. Never uninstall from the driver.
        self.env = base / "venv"
        venv.EnvBuilder(with_pip=False).create(self.env)
        self.python = self.env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

    def install(self, version):
        wheel = self.wheels[version]
        check(hashlib.sha256(wheel.read_bytes()).hexdigest() == self.digests[version], "Wheel changed before install")
        isolated([sys.executable, "-I", "-B", "-m", "pip", "--python", self.python, "install", "--no-index",
                  "--no-cache-dir", "--no-compile", "--no-deps", "--force-reinstall", wheel], self.base,
                 "Offline install failed. Install pip>=22.3 before rehearsal")
        entry = release_check.console_entry(self.env)
        check(isolated([entry, "--version"], self.base, "Installed CLI failed").strip() ==
              f"codex-local-mcp {version}".encode(), "Installed CLI version mismatch")
        module = isolated([self.python, "-I", "-B", "-c",
            "import codex_local_mcp, os, sys; sys.stdout.buffer.write(os.fsencode(codex_local_mcp.__file__))"],
            self.base, "Isolated bridge import failed")
        verify_installation(wheel, self.env, Path(os.fsdecode(module)))
        return Installation(self.python, version)
