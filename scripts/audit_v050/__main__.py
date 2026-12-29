"""Reproduce release observations, using only the pinned Git object and supplied pages.

From a checkout containing b8c5ae9, run with Python 3.11+ and jsonschema>=4.20,<5:

    python -m scripts.audit_v050 --output NEW_DIRECTORY --controls \
        --codex /absolute/path/to/codex --glama DIRECTORY_OF_SAVED_HTML

The CLI option requires 0.180.0 and the archived loopback-only synthetic provider.
The HTML option takes schema.html and codex_*.html. No fetch, model or account is
needed. Omit any optional source to reproduce just the other observations.
Compare generated files with tests/fixtures/audit-v0.5.0. Public page times
and raw HTML hashes are specific to retrieval. The hand-reviewed findings,
summaries, historical transcriptions and release metadata are archival inputs.
"""

import argparse
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

from .public import inspect_pages

REVISION = "b8c5ae97be146649605d107f898bb7dc01de24ae"
TREE = "5d0649d435d047c1e500cc9fca38a378d9d7f471"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--controls", action="store_true", help="Repeat four v3 scripted runs")
    parser.add_argument("--codex", type=Path, help="Capture real CLI client projections")
    parser.add_argument("--glama", type=Path, help="Compare 30 saved pages with discovery")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    git = ["git", "--no-replace-objects", "-C", str(root)]
    if subprocess.check_output([*git, "rev-parse", REVISION + "^{tree}"]).decode().strip() != TREE:
        parser.error("Expected the released v0.5.0 source tree")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="audit-v050-") as directory:
        work = Path(directory).resolve()
        source = work / "source"
        # The pinned tree has only regular, non-executable files. ZIP also
        # works on early Python 3.11 builds without tar extraction filters.
        archive = subprocess.check_output([*git, "archive", "--format=zip", REVISION])
        with zipfile.ZipFile(io.BytesIO(archive)) as files:
            files.extractall(source)
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "PATHEXT", "COMSPEC") if k in os.environ}
        for name in ("home", "tmp", "codex"):
            (work / name).mkdir()
        env.update(HOME=str(work / "home"), USERPROFILE=str(work / "home"), CODEX_HOME=str(work / "codex"),
                   TMPDIR=str(work / "tmp"), TEMP=str(work / "tmp"), TMP=str(work / "tmp"), PYTHONHASHSEED="0")
        cmd = [sys.executable, "-B", "-s", str(Path(__file__).with_name("capture.py")), str(output)]
        if args.codex:
            cmd.extend(("--codex", str(args.codex.resolve())))
        if args.controls:
            cmd.append("--controls")
        subprocess.run(cmd, env=env, cwd=source, timeout=1800, check=True)
    if args.glama:
        inspect_pages(args.glama, output)


if __name__ == "__main__":
    main()
