"""Rebuild the offline Linux candidate and compare exact release and stdio bytes.

In a fresh Linux CPython 3.11–3.14 environment, install the pinned tools once.
python -m pip install --require-hashes --only-binary=:all: --force-reinstall -r scripts/requirements-release.txt
python -m scripts.release_artifacts build NEW_DIRECTORY
python -m scripts.release_artifacts verify DIRECTORY

Build and verify run offline. Both derive SOURCE_DATE_EPOCH from HEAD's
committer timestamp and build the wheel from the normalized sdist.
"""

import argparse
import asyncio
import gzip
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

from codex_local_mcp.probe_environment import probe_environment
from scripts import benchmark_catalog as catalog
from scripts.audit_v050.public import require
from scripts.quality.public import RELEASE, SERVER_NAME, freeze
from scripts.quality.scores import PROTOCOL, canonical, digest, parse, write
from scripts.quality.treatments import experiment
from scripts.release_check import REPO, expected_modules, inspect_sdist, inspect_wheel, install_check, release_version
from scripts.release_evidence import git
from scripts.routing.v4.catalog import DESIGN


def checkout(*, export=None):
    """Verify tracked bytes even with stale Git stat data or assume-unchanged flags."""
    require(not git("rev-parse", "--show-prefix") and not git("status", "--porcelain", "--untracked-files=all"),
            "Use a clean Git checkout and keep release evidence outside the worktree")
    revision, tree, epoch = git("show", "-s", "--format=%H %T %ct", "HEAD").split()
    tracked = set()
    for row in git("ls-tree", "-rz", tree).split("\0")[:-1]:
        entry, name = row.split("\t", 1)
        mode, kind, oid = entry.split()
        source = REPO / name
        require(kind == "blob" and mode in {"100644", "100755"} and source.is_file() and not source.is_symlink(),
                f"Expected a tracked regular file at {name}")
        data = source.read_bytes()
        require(hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest() == oid,
                f"Checkout bytes differ from HEAD at {name}")
        tracked.add(name)
        if export is not None:
            target = export / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as out:
                out.write(data)
            target.chmod(int(mode, 8) & 0o777)
    require((expected_modules(REPO) | {"server.py"}) <= tracked, "Unexpected untracked server sources")
    version = release_version(REPO, guides=True)
    require(version == RELEASE, "Wrong candidate release version")
    return {"revision": revision, "tree": tree, "version": version, "source_date_epoch": int(epoch),
            "source_sha256": catalog.source_digest(REPO)}


async def capture(directory, tree=REPO):
    """Measure the retained repair through real, fresh stdio servers on all revisions."""
    directory.mkdir(parents=True, exist_ok=True)
    require(not any(directory.iterdir()), "Expected an empty capture directory")
    profiles = {}
    for profile in catalog.PROFILES:
        pins = DESIGN["retained_repair"][profile]
        rows = {}
        for version in (PROTOCOL, *(v for v in catalog.VERSIONS if v != PROTOCOL)):
            async with asyncio.timeout(45), catalog.session(tree, profile, version) as (hello, wire, _, _):
                row = catalog.check_frame(wire, profile, version, baseline=False)
            info, result = parse(hello)["result"], parse(wire)["result"]
            instructions = info["instructions"].encode()
            key = f"{profile}-{version}"
            server = {"name": SERVER_NAME, "version": RELEASE}
            if version == catalog.MODERN:
                require(info["supportedVersions"] == list(catalog.VERSIONS)
                        and all(value["_meta"]["io.modelcontextprotocol/serverInfo"] == server
                                for value in (info, result)), f"Wrong modern server identity for {key}")
            else:
                require(info["serverInfo"] == server and result.keys() == {"tools"}, f"Wrong server for {key}")
            require(len(instructions) <= {"full": 3000, "core": 2200}[profile]
                    and digest(instructions) == pins["instructions_sha256"], f"Changed instructions for {key}")
            if version == PROTOCOL:
                tools, _, repair = experiment("repaired-" + profile, hello.decode(), wire.decode())
                require(digest(canonical(repair)) == pins["manifest_sha256"]
                        and repair["catalog_sha256"] == pins["catalog_sha256"], f"Changed repair for {key}")
                legacy = [{k: v for k, v in tool.items() if k != "outputSchema"} for tool in tools]
            require(canonical(result["tools"]) == canonical(legacy if version < "2025-06-18" else tools),
                    f"Changed descriptors for {key}")
            # Use v4's canonical result digest. The frame digest retains wire order and LF.
            rows[version] = {**row, "result_sha256": digest(canonical(result)), "hello_sha256": digest(hello),
                             "hello_bytes": len(hello), "instructions_sha256": digest(instructions),
                             "instructions_bytes": len(instructions)}
            (directory / f"hello-{key}.json").write_bytes(hello)
            (directory / f"wire-{key}.json").write_bytes(wire)
        profiles[profile] = {"catalog_sha256": pins["catalog_sha256"], "instructions_sha256": pins["instructions_sha256"],
                             "revisions": rows}
    return profiles


def _builder():
    require(sys.platform == "linux" and sys.implementation.name == "cpython" and (3, 11) <= sys.version_info[:2] <= (3, 14),
            "Use Linux CPython 3.11–3.14 for the reproducible build")
    lock = (REPO / "scripts/requirements-release.txt").read_bytes()
    pins = dict(line.split()[0].split("==") for line in lock.decode().splitlines())
    # Match the isolated interpreter used below, even if the caller has a PYTHONPATH override.
    probe = ("import importlib.metadata as m, json, sys; "
             "print(json.dumps({k: m.version(k) for k in sys.argv[1:]}))")
    installed = subprocess.check_output([sys.executable, "-I", "-c", probe, *pins], timeout=30)
    require(parse(installed) == pins, "Install the pinned tools from scripts/requirements-release.txt")
    return {"platform": "linux", "toolchain": pins, "requirements_sha256": digest(lock)}


def _normalize(sdist, epoch):
    # setuptools embeds local owners, permissions, fractional mtimes and gzip
    # headers. Keep every file's payload and emit stable POSIX tar metadata.
    path = sdist.with_suffix(".tmp")
    with (tarfile.open(sdist, "r:gz") as source, path.open("xb") as raw,
          gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=epoch, compresslevel=9) as compressed,
          tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as target):
        for member in sorted(source, key=lambda m: m.name):
            member.uid = member.gid = 0
            member.uname = member.gname = ""
            member.mode = 0o755 if member.isdir() else 0o644
            member.mtime = epoch
            member.pax_headers = {}
            target.addfile(member, source.extractfile(member) if member.isfile() else None)
    path.replace(sdist)


def _package(root, output, workspace, source):
    env = probe_environment(workspace)
    epoch, version = source["source_date_epoch"], source["version"]
    env.update(SOURCE_DATE_EPOCH=str(epoch), PIP_NO_INDEX="1", PIP_CONFIG_FILE=os.devnull,
               TZ="UTC", LC_ALL="C.UTF-8", PYTHONHASHSEED="0")
    output.mkdir()
    sdist = output / f"codex_local_mcp-{version}.tar.gz"
    wheel = output / f"codex_local_mcp-{version}-py3-none-any.whl"
    inputs = dict(source=root, modules=expected_modules(root), readme=(root / "README.md").read_bytes(), log=sys.stderr)

    def assemble(option, path):
        subprocess.run([sys.executable, "-I", "-m", "build", "--no-isolation", "--outdir", str(output),
                        option, str(path)], cwd=workspace, env=env, check=True, umask=0o022,
                       stdout=subprocess.DEVNULL, timeout=180)

    def install(artifact, folder):
        path = workspace / folder
        path.mkdir()
        target = install_check(artifact, path, version, environment=env, log=sys.stderr)
        # Use exactly the same launcher as the checkout with each installed package.
        shutil.copyfile(root / "server.py", target / "server.py")
        require(catalog.source_digest(target) == source["source_sha256"], f"Installed {folder} differs from HEAD")
        return target

    assemble("--sdist", root)
    _normalize(sdist, epoch)
    inspect_sdist(sdist, version, **inputs)
    assemble("--wheel", sdist)
    require(set(output.iterdir()) == {sdist, wheel}, "Expected one wheel and one sdist")
    inspect_wheel(wheel, version, **inputs)
    install(sdist, "sdist")
    installed = install(wheel, "wheel")
    return installed, {"wheel_sha256": digest(wheel.read_bytes()), "sdist_sha256": digest(sdist.read_bytes())}


def _create(workspace, output):
    root = workspace / "source"
    source = checkout(export=root)
    builder = _builder()
    output.mkdir()
    installed, hashes = _package(root, output / "dist", workspace, source)
    captures = output / "captures"
    profiles = asyncio.run(capture(captures, installed))
    require(profiles == asyncio.run(capture(workspace / "source-captures", root)),
            "Installed wheel discovery differs from checkout")
    hello, listing = [(captures / f"{kind}-full-{PROTOCOL}.json").read_bytes().decode() for kind in ("hello", "wire")]
    manifest = freeze(hello, listing, hashes["wheel_sha256"], source["revision"], source["tree"])
    identity = {"format": 1, **source, **hashes, "build": builder, "profiles": profiles,
                "manifest_sha256": write(output / "manifest.json", manifest)}
    write(output / "identity.json", identity)
    require(checkout() == source, "Checkout changed during release checks")
    return identity


def build(directory):
    """Only export a completed candidate into an empty output directory."""
    directory.mkdir(parents=True, exist_ok=True)
    require(not directory.is_symlink() and not any(directory.iterdir()), "Use an empty release directory")
    if directory.resolve().is_relative_to(REPO):
        try:
            git("check-ignore", "-q", "--", str(directory.resolve().relative_to(REPO)) + "/")
        except subprocess.CalledProcessError as exc:
            raise ValueError("Keep artifacts outside the checkout or in an ignored directory") from exc
    with tempfile.TemporaryDirectory(prefix="codex-candidate-") as work:
        workspace = Path(work).resolve()
        identity = _create(workspace, workspace / "candidate")
        shutil.copytree(workspace / "candidate", directory, dirs_exist_ok=True)
    return identity


def _compare(expected, supplied):
    require(not supplied.is_symlink(), f"Unexpected release symlink: {supplied.name}")
    if expected.is_dir():
        require(supplied.is_dir() and {f.name for f in expected.iterdir()} == {f.name for f in supplied.iterdir()},
                f"Unexpected release inventory in {supplied.name}")
        for child in expected.iterdir():
            _compare(child, supplied / child.name)
    else:
        require(supplied.is_file() and supplied.stat().st_size == expected.stat().st_size
                and supplied.read_bytes() == expected.read_bytes(), f"Release bytes differ for {supplied.name}")


def verify(directory):
    """Rebuild from clean HEAD. Never install, execute or extract supplied files."""
    with tempfile.TemporaryDirectory(prefix="codex-replay-") as work:
        workspace = Path(work).resolve()
        identity = _create(workspace, workspace / "candidate")
        _compare(workspace / "candidate", directory)
        return identity


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["build", "verify"])
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        identity = (build if args.action == "build" else verify)(args.directory)
        print(canonical(identity).decode())
        return 0
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, tarfile.TarError, zipfile.BadZipFile) as exc:
        print(f"FAIL release artifacts: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
