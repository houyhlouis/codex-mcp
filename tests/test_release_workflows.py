"""Exercise the read-only release steps with local inputs, without dispatching workflows."""

import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

from codex_local_mcp import __version__ as VERSION
from scripts.release_ci import REPOSITORY, REPOSITORY_ID

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"


def step(filename, title):
    contents = (WORKFLOWS / filename).read_text(encoding="utf-8")
    body = contents.split("      - name: " + title, 1)[1].split("        run: |\n", 1)[1]
    return textwrap.dedent(re.split(r"^ {0,9}\S", body, maxsplit=1, flags=re.M)[0])


def digest(data):
    return hashlib.sha256(data).hexdigest()


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash") and shutil.which("sha256sum"),
                     "The release builder uses Ubuntu, bash and sha256sum")
class ReleaseWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="release workflow ")))
        self.output = self.root / "output"
        self.env = dict(PATH=f"{self.root}:/usr/bin:/bin", GITHUB_REPOSITORY=REPOSITORY,
                        GITHUB_REPOSITORY_ID=str(REPOSITORY_ID), GITHUB_SHA="a" * 40,
                        GITHUB_REF=f"refs/tags/v{VERSION}", GITHUB_REF_TYPE="tag",
                        GITHUB_EVENT_NAME="workflow_dispatch", RUNNER_TEMP=str(self.root),
                        GITHUB_OUTPUT=str(self.output))

    def check_step(self, script, *, success=False, **overrides):
        self.output.unlink(missing_ok=True)
        result = subprocess.run(["bash", "--noprofile", "--norc", "-c", script], cwd=self.root,
                                env={**self.env, **overrides}, capture_output=True, timeout=10)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        if not success:
            self.assertFalse(self.output.exists())

    def test_manual_authorization_is_exact_and_precedes_the_shared_gate(self):
        authorize = step("publish.yml", "Require a manual release tag dispatch")
        self.env["CONFIRMATION"] = "publish codex-local-mcp"
        self.check_step(authorize, success=True)
        for text in ("", "Publish codex-local-mcp", "publish codex-local-mcp "):
            self.check_step(authorize, CONFIRMATION=text)
        self.check_step(authorize, GITHUB_REPOSITORY_ID="1")
        self.check_step(authorize, GITHUB_EVENT_NAME="push")
        self.check_step(authorize, GITHUB_REF="refs/heads/main")

    def test_preflight_refuses_untrusted_dispatch_and_preserves_exact_input_bytes(self):
        check = step("release-preflight.yml", "Require a manual tag dispatch")
        # Deliberately invalid certificate text. This step checks transport and the independent pin only.
        raw = b'{"fixture":"$(touch executed) %s \\n"}'
        self.env.update(REVIEWED_CANARY="101/2", CERTIFICATE=raw.decode(), CERTIFICATE_SHA256=digest(raw))
        self.check_step(check, success=True)
        self.assertEqual((self.root / "certificate.json").read_bytes(), raw)
        self.assertFalse((self.root / "executed").exists())
        for change in (dict(GITHUB_REF_TYPE="branch"), dict(GITHUB_REF="refs/tags/v1.0.0-rc1"),
                       dict(GITHUB_EVENT_NAME="push"), dict(GITHUB_REPOSITORY="other/fork"),
                       dict(GITHUB_REPOSITORY_ID="1"), dict(GITHUB_SHA="abc"), dict(REVIEWED_CANARY=""),
                       dict(REVIEWED_CANARY="101/0"), dict(CERTIFICATE=""), dict(CERTIFICATE_SHA256=""),
                       dict(CERTIFICATE_SHA256="a" * 64), dict(CERTIFICATE=raw.decode() + "\n")):
            with self.subTest(change=change):
                self.check_step(check, **change)

    def test_upload_requires_a_verified_rebuild_and_matching_identity_and_package_bytes(self):
        build = step("publish.yml", "Rebuild, install and match both packages")
        for name, commands in (("git", """
case "$*" in
  'rev-parse --verify HEAD') echo "$GITHUB_SHA" ;;
  'status --porcelain --untracked-files=normal') echo "${DIRTY:-}" ;;
  *) exit 1 ;;
esac
"""), ("python", """
case "$*" in
  'scripts/release_check.py --require-build --require-install') exit 0 ;;
  "-m scripts.release_artifacts build $RUNNER_TEMP/candidate") exit 0 ;;
  "-m scripts.release_artifacts verify $RUNNER_TEMP/candidate") exit "${VERIFY_STATUS:-0}" ;;
  *) exit 1 ;;
esac
""")):
            program = self.root / name
            program.write_text("#!/bin/bash\nset -eu\n" + commands, encoding="utf-8")
            program.chmod(0o700)
        candidate = self.root / "candidate"
        (candidate / "dist").mkdir(parents=True)
        prefix = f"dist/codex_local_mcp-{VERSION}"
        wheel, sdist = prefix + "-py3-none-any.whl", prefix + ".tar.gz"
        (candidate / "identity.json").write_bytes(b"identity")
        (candidate / wheel).write_bytes(b"wheel")
        (candidate / sdist).write_bytes(b"sdist")
        self.env.update(EXPECTED_ARTIFACTS=digest(b"identity"), EXPECTED_WHEEL=digest(b"wheel"),
                        EXPECTED_SDIST=digest(b"sdist"))
        self.check_step(build, success=True)
        rows = f"{digest(b'wheel')}  {wheel}\n{digest(b'sdist')}  {sdist}\n"
        self.assertEqual(self.output.read_text(encoding="utf-8"), f"digest={digest(rows.encode())}\n")
        self.check_step(build, DIRTY="?? extra")
        self.check_step(build, VERIFY_STATUS="1")
        for pin in ("EXPECTED_ARTIFACTS", "EXPECTED_WHEEL", "EXPECTED_SDIST"):
            with self.subTest(pin=pin):
                self.check_step(build, **{pin: "f" * 64})
