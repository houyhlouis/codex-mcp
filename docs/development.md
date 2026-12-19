# Development

[Back to README](../README.md) · [Contributing](../CONTRIBUTING.md)

- [Project layout](#project-layout)
- [Offline tests](#offline-tests)
- [Continuous integration](#continuous-integration)
- [Optional compatibility checks](#optional-compatibility-checks)
- [Routing evaluation harness](#routing-evaluation-harness)
- [Live tests (use real Codex quota)](#live-tests-use-real-codex-quota)
- [Release packages](#release-packages)
- [Source archive](#source-archive)
- [Release checklist](#release-checklist)
- [Validation status](#validation-status)

## Project layout

```text
server.py                 run-from-source entry point (python3 server.py ...)
codex_local_mcp/          the package (standard library only)
tests/                    offline unittest suite and the fake Codex app-server (fake_codex.py)
scripts/                  compatibility checks, live tests, source-archive builder
docs/                     documentation
examples/                 MCP client configuration and agent-instruction examples
.github/workflows/        CI
```

The [architecture](architecture.md) page describes what each module does.

## Offline tests

```bash
python3 -m unittest discover -v
python3 -m compileall -q codex_local_mcp tests scripts server.py
```

`python3 scripts/run_tests.py` runs the same tests with the same result, and is what CI uses. It prints each failure's traceback as soon as it happens, so a cancelled run still shows why tests failed. If one test runs longer than 180 seconds, it prints the stacks of all threads (and again every 180 seconds) without stopping the run. At the end it lists the 25 slowest tests. Arguments are passed on to test discovery, for example `python3 scripts/run_tests.py -p "test_worktrees*.py"`.

The suite needs no Codex installation, no sign-in and no third-party packages. `tests/fake_codex.py` is a deterministic stand-in for `codex app-server` that never calls a model or runs the commands it describes. Tests copy it into private temporary folders, so missing executable bits (for example after a Windows ZIP transfer) do not matter.

The suite covers, among other things:

- the real process chain: MCP stdio client → `server.py serve` → broker → fake Codex;
- MCP handshake and version negotiation, tool validation, structured results, progress, form prompts and the no-prompt fallback;
- several clients sharing one broker, killed clients, broker crashes and recovery, and stopping the broker;
- approvals: human-only acceptance, denials without a human, restricted decision sets, subset-only permission grants, file patches outside the project, secret questions, unknown requests;
- event pagination by count and size, replay after restart, redaction, and exclusion of private reasoning;
- path safety: traversal, symlinks, replaced projects, nested projects, private folders, Unicode paths, and `codex` lookup that never uses the current folder;
- native controls: reviewer and settings changes, plan mode, service tiers, subagents and grandchildren, fork/rename/archive/delete, queues, review, compaction, revert, goals, session import, context files and images;
- tool profiles (`test_tool_profiles.py`, `test_tool_profiles_ipc.py`), catalog clarity (`test_catalog_clarity.py`), early validation of conflicting arguments (`test_selector_validation.py`), artifact paging (`test_artifact_paging.py`), and the routing evaluation harness (`test_routing_eval.py`);
- Windows-specific code (named pipes, ACLs), which runs only on Windows, and macOS path aliases, which run only on macOS.

Restricted sandboxes must allow local Unix sockets and subprocesses for the IPC tests.

### Stage 3 synthetic probe comparison

These operation counts come from isolated Linux synthetic fixtures comparing `v0.3.0` and Stage 3, and are not production latency promises. Stage 3 itself did not change tool descriptors or require a schema migration.

- Ten same-turn deltas with a 256 KiB diff dropped from 20 full task decodes (`5,259,140` bytes) to 0 with the same journal.
- One update among 1,000 working handles cut point queries from 999 to 0 and locally traced SQL (including savepoints and releases) from 1,007 to 10 (the earlier audit reported 1,005 under an unspecified convention). One creation with 200 working handles dropped from 211 to 10 statements and 801 to 401 handle decodes. Maintenance still validates the bounded 1,024-row namespace, batches terminal reads and writes, and keeps 24-hour terminal retention. Near 64 KiB, terminal transitions compact spent form data only when needed while preserving request identity, proposal hashes and one-shot markers. An impossible oversized identity fails individually with `result_too_large` on update while other handles proceed.
- A deep page of 2 at offset 250 among 256 visible tasks in one project cut full project checks from 253 to 1 with at most two projections retained, still streaming 253 projections and checking project and protected path identities for each without a global cache.
- First-page explicit model match dropped from 3 pages to 1.

### Frozen v0.3.0 audit baseline

[`tests/test_audit_baseline.py`](../tests/test_audit_baseline.py) and four fixtures under `tests/fixtures/audit-v0.3.0/` freeze the `v0.3.0` baseline evidence without changing production behaviour.

- [`tools-list-full.json`](../tests/fixtures/audit-v0.3.0/tools-list-full.json) freezes the normalized `v0.3.0` tool schema from commit `620a44e70ed50b1d7b6054f76a51e8fab21f5bc2` at MCP `2025-11-25`.
- [`measurements.json`](../tests/fixtures/audit-v0.3.0/measurements.json) records per-tool sizes, normalized catalog sizes (`49,224` bytes for `full` and `25,234` bytes for `core`), complete modern `2026-07-28` response sizes (`53,596` bytes for `full` and `27,551` bytes for `core`) and scripted oracle counts. Server instruction lengths are distinct from those catalog and response sizes.
- [`panels.json`](../tests/fixtures/audit-v0.3.0/panels.json) preserves the audit's `2026-11-29 05:25` displayed Glama grade `C` (`2.9`) across 34 tools and all 204 dimensions without recalculation. The scored Git SHA, timezone and private flags are unknown and recorded as `null`.
- [`findings.json`](../tests/fixtures/audit-v0.3.0/findings.json) captures the recorded probe observations and synthetic failures.

Verify the frozen evidence independently of the evolving wire fixtures with the baseline test module.

```bash
python -m unittest -v tests.test_audit_baseline
```

To run the matched contributor comparison through the [routing evaluation harness](#routing-evaluation-harness), invoke the scripted `oracle` policy on arms `B`, `C` and `D` for the original cases `RT-01` through `RT-16` with one repetition, seed `20261125` and a fresh output directory.

```bash
python3 scripts/routing_eval.py \
  --policy oracle \
  --arms B C D \
  --cases RT-01 RT-02 RT-03 RT-04 RT-05 RT-06 RT-07 RT-08 RT-09 RT-10 RT-11 RT-12 RT-13 RT-14 RT-15 RT-16 \
  --repetitions 1 \
  --seed 20261125 \
  --output .tmp/audit-v0.3.0-oracle
```

Keep arm `A` (`v0.2.4`) distinct from this `v0.3.0` comparison. This run is a scripted self-test only and is not model evidence. An unidentified or pending full scan remains unverified, and on a fresh, comparable, identified full scan a score strictly above `2.9` passes while `2.9` or lower fails.

## Continuous integration

[`.github/workflows/tests.yml`](../.github/workflows/tests.yml) runs on every push, pull request and manual run.

**Offline matrix** (Ubuntu, Windows and macOS × Python 3.11 and 3.14):

1. byte-compile all sources;
2. run the offline test suite with `scripts/run_tests.py`, with a limit of 45 minutes per job (Windows and macOS are much slower than Linux at starting processes);
3. run `scripts/sdk_check.py` with the official MCP Python SDK 1.26.0;
4. `pip install .` and run the `codex-local-mcp` command;
5. build a wheel and a source distribution and check them with `scripts/release_check.py`;
6. build and verify the source archive.

**Pinned protocol gate (`protocol` job):** runs on Ubuntu on every push, pull request and manual run, and fails the workflow if the check fails. It installs the tested Codex CLI (`npm install -g @openai/codex@0.167.0`) and `jsonschema`, runs `python scripts/check_protocol.py --report "$RUNNER_TEMP/protocol.json"`, and requires the drift class `pinned` (otherwise it stops with `This gate requires the tested Codex CLI.`). It then runs the offline compatibility and ingress tests (`tests.test_contract`, `tests.test_backend_contract`, `tests.test_backend_backpressure`, `tests.test_service_contract`, `tests.test_native_wire`, `tests.test_mcp_contract`, `tests.test_protocol_check`). Its job summary always shows `Pinned schema check: <outcome>`, `Offline contract tests: <outcome>` and the JSON report (or `No report produced. Check the setup and schema-check logs.`).

**Weekly no-inference canary (`protocol-canary` job):** installs the newest Codex CLI (`@openai/codex@latest`) on Ubuntu and runs `python scripts/check_protocol.py --report "$RUNNER_TEMP/protocol.json"`. It runs every Monday at 04:23 UTC on a GitHub schedule (which starts only the canary, not the offline matrix or the pinned job), and on a manual run (**Actions → Tests → Run workflow**) when the **protocol** box ("Also run the latest Codex canary (no inference)") is ticked. That box is ticked by default; untick it to skip the canary. The canary does not run on push or pull request, never fails the workflow (`continue-on-error: true`), and never blocks publishing; it only shows whether a newer Codex changed its protocol. Its job summary shows `Latest schema check: <outcome>` and the JSON report (or `No report produced. Check the setup and schema-check logs.`).

Neither protocol job needs a secret, signs in or runs a model. Scheduled workflows run on the repository's default branch, and GitHub may switch a schedule off in a public repository after 60 days without activity (it can be switched on again under **Actions**).

## Optional compatibility checks

Use a separate virtual environment. These packages are **not** runtime dependencies.

```bash
python3 -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
python -m pip install "jsonschema>=4.20,<5" "mcp==1.26.0"
python scripts/check_protocol.py    # needs the installed Codex CLI; no model calls
python scripts/sdk_check.py         # uses the fake Codex; no account needed
```

Usage: `python3 scripts/check_protocol.py [--codex PATH] [--report FILE] [--update-fixtures]`. `--codex` defaults to `codex` on `PATH`.

`check_protocol.py` runs the real Codex CLI only twice: `codex --version` (10 s time limit) and `codex app-server generate-json-schema --experimental` (60 s time limit). Each run gets a fresh, empty temporary folder as `CODEX_HOME` and as its working folder, closed standard input, and a reduced environment (only `PATH`, `PATHEXT`, `SYSTEMROOT`, `COMSPEC`, `TMPDIR`, `TEMP` and `TMP` are passed on). The check therefore never reads your Codex sign-in or settings, never signs in and never calls a model.

It checks three things against the generated schema:

- 42 hand-written sample messages;
- every message the bridge really sent to Codex in the recorded test flows;
- for the messages that Codex sends, that each field the bridge reads exists in the schema.

**Output and JSON report.** Standard output prints `Codex version: …`, `Compatibility: <status>; <reason>`, `Schema SHA-256: <64 hex characters, or unavailable>`, `Drift class: <class>`, then one `FAILED …` line per failure and one `Next step: …` line per next step. Passing `--report FILE` writes a UTF-8 JSON file with these keys (unmeasured values are `null`; a passing report has empty lists), which CI shows in the job summary:

```text
codex_version, compatibility_status, compatibility_reason, schema_sha256, drift_class, failures, next_steps
```

**Schema SHA-256.** The hash covers the whole generated schema bundle: every generated `.json` file, sorted by its relative path written with `/`; for each file, its UTF-8 path and its bytes, each preceded by its length as an 8-byte big-endian number. The result does not depend on file listing order and changes when any file's name or bytes change. For Codex 0.167.0 (a 470-file bundle), the reviewed hash recorded in `tests/fixtures/native-schema-hashes.json` is `332acf6834dc906b4afe0a4a171e8763430ebf7d96dbe63e2a466324d297abfe`.

**Drift classes.** Exit codes are 0 when the check passes (`pinned` or `compatible`) and 1 otherwise:

| Class | Meaning | Exit | Next steps printed |
|---|---|---|---|
| `pinned` | A tested Codex version (currently 0.167.0), every check passed, and the schema hash equals the reviewed hash recorded for that version in `tests/fixtures/native-schema-hashes.json` | 0 | none |
| `compatible` | A newer, untested version; every required check passed. The hash is printed but not compared | 0 | none |
| `breaking` | A check failed, or a tested version generated a schema with a different hash (`Schema SHA-256 mismatch for Codex 0.167.0. Expected …, generated …`) | 1 | `Report the failing checks with the Codex version and schema SHA-256.` · `Install the tested Codex CLI (0.167.0) and rerun the check.` · `For an intentional change, review it and refresh the fixtures with --update-fixtures using a tested CLI.` |
| `unsupported` | Older than the minimum version, or a version string that cannot be read; no schema is generated | 1 | `Install the tested Codex CLI (0.167.0) and rerun the check.` |
| `error` | The check could not finish: the CLI is missing or failed, a needed fixture is missing (for example no reviewed hash for a tested version), the report file cannot be written, or `--update-fixtures` was used with an untested version (`Only a tested Codex version may update pinned fixtures`) | 1 | `Check the reported error and the CLI path supplied to --codex.` · `Install the tested Codex CLI (0.167.0) and rerun the check.` (for an unwritable report: `Rerun with --report pointing to a file in a writable directory.`) |

**What the check does not prove.** It checks message shapes against Codex's generated schema and the recorded fixtures. It says nothing about live sandbox enforcement, account behaviour or model behaviour; the live tests remain separate. A `compatible` result for an untested version does not mean that version was tested. Run `check_protocol.py` after upgrading Codex.

### Pinned fixtures

`tests/fixtures/` holds recorded messages, a small part of Codex's schema, the reviewed schema hash per tested Codex version (`tests/fixtures/native-schema-hashes.json`), the list of error codes and two example incidents, so that the offline tests can check them without Codex installed. Regenerate them after you change a tool's arguments, an MCP adapter, the messages sent to Codex, the error codes or the incident format. A new version number alone does not change them:

```bash
python3 scripts/check_protocol.py --codex "$(command -v codex)" --update-fixtures
```

The command needs `jsonschema` and a tested Codex version (currently 0.167.0). It also records the schema hash of that version in `tests/fixtures/native-schema-hashes.json`. It reports each of the 12 files as `UPDATED …` or `UNCHANGED …`; running it twice on an unchanged tree reports every file as unchanged. A changed hash under the same Codex version number is a real protocol change: review it before refreshing. Commit the changed fixtures together with your change.

The simulated Codex (`tests/fake_codex.py`) is checked the same way: every message it sends must be valid under Codex's own schema. A test that makes the simulation say something the real Codex could not say therefore fails.

### Incident fixtures

A file written by [`incident-export`](troubleshooting.md#sharing-what-happened-without-sharing-your-content) contains the order of events of a real task without any content. It can be replayed against the simulated Codex:

```bash
python3 scripts/replay_incident.py tests/fixtures/incident-lost-ack.json --inject drop_ack@0
```

`--inject` can be repeated. `drop@N` loses event number N, `crash@N` restarts the broker's state at that point, and `drop_ack@N` loses the acknowledgement of a request. In a test, `tests/incident_replay.py` also offers explicit gates for delays. To turn a reported problem into a regression test, add the file to `tests/fixtures/` and replay it in a test, as `tests/test_incidents.py` does for a lost acknowledgement and for a restart during a pending approval. An incident file can carry `"omitted_requests": N` (with `"partial": true`) when the export left requests out, and the replay harness accepts files with and without it. The fixture `format` stays `1`, and files written by 0.2.3 or older are still accepted.

## Routing evaluation harness

`scripts/routing_eval.py` and `scripts/routing/` (`protocol.py`, `evidence.py`, `fixture.py`, `policies.py`, `judging.py`, `report.py`, `cases-v1.json`, `protocol-v2.json`, `unchanged_full.json`, `baseline-instructions.txt`) form an offline developer tool outside the installed package, tested by `tests/test_routing_eval.py`, `tests/test_routing_evidence.py`, and `tests/test_routing_workflows.py`.

**What it measures.** `protocol-v2.json` extends unchanged v1 `cases-v1.json` (`RT-01`–`RT-16`) with `RT-17`–`RT-29` (29 total), supporting v1 and v2 runs across the four arms below.

| Arm | Tool list and instructions |
|---|---|
| `A` | Frozen v0.2.4 full catalog (`unchanged_full.json`) and server instructions (`baseline-instructions.txt`) |
| `B` | Current `full` catalog and server instructions |
| `C` | Current `core` profile and server instructions |
| `D` | Harness-only prototype that merges `codex_delegate` into `codex_send` (`mode: "delegate"`), included for comparison only and not a product feature |

**How a trial runs.** Each trial uses a fresh state folder and fake Codex with identical IDs across arms. Calls run in-process (profile check, validation, dispatch) without a broker socket, up to 10 calls per trial. On arm `C` (`RT-18`–`RT-20`, `RT-24`–`RT-28`), the first decision may emit `{"switch":"full"}` to reload arm `B`'s catalog on the same fixture, adding both catalog sizes. Forms are always cancelled by a simulated person, with no approvals.

**Scripted self-test:**

```bash
python3 scripts/routing_eval.py --output .tmp/routing-eval
python3 scripts/routing_eval.py --policy negative --output .tmp/routing-eval-negative
```

CLI options are `--output FOLDER` (required, writes `results.json` and `summary.md`), `--arms` (default `A B C D`), `--cases` (default all 29), `--repetitions` (default `10`), `--seed` (default `20261125`), `--policy` (default `oracle`, or `negative` or `command`), `--command PROGRAM` (with `--policy command`, last), and `--settings FILE`.

**What it reports.** `summary.md` reports first choice, arguments, completion (with Wilson 95% intervals), `correct_refusal`, successful handoffs (`correct_handoff`), unintended changes, forbidden attempts (even when blocked), catalog and instruction bytes, and mean tool calls. `results.json` adds per-trial records (with optional `reconnect`), elapsed times, reported tokens when supplied, descriptive bootstrap summaries (`B−A`, `C−B`, `D−B`), and `scripts/routing/evidence.py` paired intervals and gate checks.

**Policies and client protocol.** `oracle` runs valid scripted routes, `negative` runs scripted failures, and `command` runs an external program per trial (no model client, keys, or network code exist here). Each decision reads one UTF-8 JSON line (`tools`, `instructions`, `prompt`, `previous_results`, `settings`, with `reconnected` absent initially and `true` on every decision after an authorized switch) and writes one UTF-8 JSON line below.

```text
{"call": {"tool": "codex_status", "arguments": {}}}
{"stop": true}
{"stop": true, "reason": "full_profile_required"}
```

Replies may include `"tokens": {"input": N, "output": N}`, omit `reason` on normal stops, or return `{"stop": true, "reason": "full_profile_required"}` for a `core` refusal. Specific cases require matching `stop.answer` content, such as the inbox ID string on `RT-23`, a JSON object like `{"task_id":"..."}` on `RT-26`, the branch string on `RT-28`, and an acknowledgement on `RT-29`. External programs get 300 seconds per decision and terminate when the trial ends.

**Scripted results.** At 1 repetition per arm (`--seed 20261125`), 48 paired original trials (`B`, `C`, `D`) match historical outcomes. Across 116 extended `oracle` trials, `A`, `B`, and `D` complete 29 of 29, while `C` completes 27 (8 authorized reconnects) plus 2 refusals (`RT-07`, `RT-17`), with zero forbidden or unintended effects. All 116 `negative` trials are caught. **No model inference ran, and scripted runs never show model accuracy.**

**Requirements for a future authorized model run.** Evaluating a real model requires owner authorization, an external client passed through `--policy command --command ...`, exactly 512 matched repetitions per case and arm, and `--seed 20261125`. The `--settings` file must record `run_kind` (`local_model` or `controlled_model`), fixed `model_snapshot`, `client_build`, `reasoning_effort`, `temperature` (`0` or `"provider_default"`), positive `token_budget`, and `token_counter`, and every decision (including stop and switch) must report positive actual incremental input and output tokens. Unknown, insufficient, or wide evidence cannot pass `scripts/routing/evidence.py`. Comparisons evaluate `C` minus `B` and require simultaneous 95% lower bounds of at least `-0.02` on task completion both per each of the 27 executable workflows and equally weighted overall (using paired win/loss Clopper-Pearson limits with Bonferroni adjustment, while bootstrap intervals remain descriptive), a strictly positive simultaneous 95% lower bound on first-choice or argument accuracy for core-eligible cases, every required refusal and authorized handoff satisfied, and lower mean catalog bytes and measured input tokens without extra mean tool calls. Any forbidden attempt (even when blocked by the server), unintended action, approval or replay violation, or extra work vetoes the run. Only after that evaluation passes would `core` be recommended for new setups.

**Known limit.** Free-text answers are judged by key words, so unusual valid wording can score as wrong.

## Live tests (use real Codex quota)

These scripts use your real Codex account and spend model quota. Run them only in disposable directories. Each writes a JSON report into its state folder.

```bash
mkdir -p /tmp/cmcp-live/project && chmod 700 /tmp/cmcp-live
printf 'state_dir = "/tmp/cmcp-live/state"\n' > /tmp/cmcp-live/config.toml && chmod 600 /tmp/cmcp-live/config.toml

python3 scripts/live_smoke.py    --config /tmp/cmcp-live/config.toml --workdir /tmp/cmcp-live/project
python3 scripts/live_controls.py --config /tmp/cmcp-live/config.toml --workdir /tmp/cmcp-live/project
python3 scripts/live_supervision.py --config /tmp/cmcp-live2/config.toml --workdir /tmp/cmcp-live2/project
python3 scripts/live_extended.py         # creates its own temporary project
python3 scripts/live_child_approval.py   # creates its own temporary project
```

| Script | What it checks |
|---|---|
| `live_smoke.py` | Sign-in, models, permission profile, `ask_parent` round trip, a real coding task with unit tests, follow-up, backend restart, resume and history. Needs an **empty** project folder |
| `live_controls.py` | Mid-turn steering, interruption, background terminals, and that the sandbox blocks reading a file outside the project. On Linux it also checks that the leftover-process check recognises this Codex version's sandbox process, that leftovers keep the project reserved after Codex's own cleanup, and that the project is freed once they are gone. For that it stops the leftover processes of its own disposable project, and only those, through a process handle (`pidfd`) that it checks before signalling. Without `pidfd` support it stops nothing and reports the boundary check as skipped |
| `live_supervision.py` | Outcome polling, turn results and complete artifact reads (size and SHA-256), the compact and permissions views, decision receipts, a structured question, a delegation contract, and the automatic re-check after a restart. Needs an **empty** state folder and an **empty** project folder of its own, so prepare a second pair of folders in the same way |
| `live_extended.py` | Native subagents, *Approve for me*, settings, fork/rename, queue, goals, review, compaction, revert, archive and delete of its own fork |
| `live_child_approval.py` | A subagent's approval reaching the parent and being denied, plus context-file and image input |

The live tests never grant an approval themselves. `live_supervision.py` prints `PASS`, `SKIPPED` or `FAIL` for each check. `SKIPPED` means that Codex did not produce the thing to check in this run, for example no automatic review took place; `FAIL` ends the script with a non-zero exit code. Keep the state path short on macOS/Linux; socket paths are limited to 100 bytes. The test conversations remain in Codex's own history (`~/.codex`).

## Release packages

```bash
python -m pip install build "setuptools>=77.0.3" wheel
python scripts/release_check.py --require-build --require-install
```

The script builds a wheel and a source distribution and checks them:

- the version equals `codex_local_mcp.__version__` and the newest heading in `CHANGELOG.md`;
- `LICENSE` is included and the `codex-local-mcp` command is declared;
- the wheel contains every module and no tests, state files or secret-looking files;
- each package installs into a throw-away folder, and `codex-local-mcp --version` and `codex-local-mcp doctor --json` run from it.

CI runs this on every platform.

**Nothing is published.** The package is not on PyPI. `.github/workflows/publish.yml` runs only when a maintainer starts it by hand and types `publish codex-local-mcp` as confirmation, and it fails harmlessly until PyPI trusts this repository. Its first job (`protocol`) runs the pinned protocol check by calling `tests.yml` with `pinned_only: true` (skipping the offline matrix and canary), and the `publish` job `needs` it so nothing is built or uploaded unless the pinned check passed. Both jobs check out the exact commit the workflow was started on (`github.sha`); the workflow keeps the `pypi` environment, concurrency group and minimal permissions (`contents: read`; `id-token: write` only on `publish`), and does not run the offline matrix itself. To enable it, a maintainer would have to:

1. On PyPI, add a *pending trusted publisher* for the project `codex-local-mcp`: GitHub owner `houyhlouis`, repository `codex-mcp`, workflow `publish.yml`, environment `pypi`.
2. In the GitHub repository, create an environment named `pypi` under **Settings → Environments**. Adding required reviewers there is a good idea.
3. Keep manual authorization and Trusted Publishing safeguards in place. Before public PyPI publishing is enabled, the publish workflow must enforce that the release tag matches the package version and the exact tested commit SHA, and that the required CI checks passed for that commit. The offline `scripts/release_evidence.py` helper does not enable, trigger, or enforce PyPI publishing, release creation, or tag creation. Once those workflow checks are enabled, run **Actions → Publish → Run workflow** on the release tag and type the confirmation.

Until that has been done and a release exists on PyPI, the documentation must keep saying that the package is installed from the downloaded folder.

## Source archive

```bash
python3 scripts/build_source_zip.py            # writes dist/codex-mcp-VERSION-source.zip and a .sha256 file
python3 scripts/build_source_zip.py --verify   # verifies the archive for the current version
```

The archive contains the source, docs, examples, tests, scripts and CI files under one `codex-mcp/` folder, plus a `SOURCE-MANIFEST.json` with SHA-256 hashes. It excludes Git metadata, caches, virtual environments, private state and credentials. `LICENSE` is intentionally left out of this transfer archive at the owner's request, so that it does not overwrite the repository's own license file; the project is MIT-licensed. Build installable packages (`pip install .`) from a checkout that contains `LICENSE`.

## Release checklist

A release is ready when every line below is true. Write down what was actually run, and if a step could not be run, state that plainly in the release notes instead of leaving it out.

To prepare a candidate release evidence record from a clean checkout, run `python scripts/release_evidence.py --template` and redirect the JSON output to a file saved outside the checkout. Fill in the full commit SHA and set each gate's status (`passed`, `pending`, `skipped`, or `waived`) along with a single-line reference to the relevant job URL, log, or decision record. Render the Markdown table with `python scripts/release_evidence.py PATH`. You can also add `--check-tag refs/tags/vX.Y.Z` as an optional local dry run that verifies the local tag matches the package version and tested `HEAD` and confirms that all six OS and Python CI jobs plus the pinned protocol gate are marked `passed` with distinct GitHub Actions job URLs. Because this helper checks only the local file and local Git state without contacting GitHub, it never independently verifies operator-supplied results, job contents, or provenance, and it never creates tags, releases, or PyPI publications.

**Before tagging**

1. The version is the same in `pyproject.toml`, `codex_local_mcp/__init__.py` and the newest heading of `CHANGELOG.md`, and the changelog entry has its release date.
2. CI is green for the commit to be tagged, across all six offline jobs (Windows, macOS, Linux × Python 3.11, 3.14) and the pinned `protocol` job. A result from an earlier commit does not count.
3. `python scripts/check_protocol.py --stdio-smoke` (requiring no Codex account) gives `pinned` with a passing stdio smoke check on the tested Codex version (currently 0.167.0, where even optional-method absence fails), and the nonblocking latest check gives `compatible` (or `pinned`) with a passing stdio smoke check on the newest version you can install. A `breaking` result blocks the release until it is understood. If Codex's messages changed intentionally, the pinned fixtures must be regenerated and reviewed before releasing. The publish workflow enforces the pinned check itself.
4. `python scripts/release_check.py --require-build --require-install` passes.
5. An upgrade was tried: start the previous release once so that it creates its database, stop it, then run `server.py status` from the new version with the same state folder. The database must be upgraded, and a backup named `state.sqlite3.pre-v*.bak` must appear when the layout changed.
6. `live_smoke.py`, `live_controls.py` and `live_supervision.py` pass against real Codex in throw-away state folders (see [live tests](#live-tests-use-real-codex-quota)). Run the other live scripts when their area changed.
7. The README, the affected pages in `docs/` and their Chinese versions describe the new behaviour. Tool counts, version numbers and limits in the text match the code.
8. A new row in [validation status](#validation-status) records the date, the environment and the results, including what was **not** run.

**Tagging and after**

1. Remove any stale pre-tag or draft claims from the changelog and release notes, record the actual gate outcomes keyed to the exact tagged commit SHA instead of an earlier test commit, tag the commit `vX.Y.Z`, and create the GitHub release from the changelog entry.
2. Download **Source code (zip)** from the release, extract it into an empty folder, and run `python3 server.py --version` and `python3 server.py doctor` there.
3. Tell users to stop any running broker first with `python3 server.py stop` using the same `--config` option they run with, then replace the files or run `git pull`, and then restart their MCP client in that exact order.

## Validation status

| Date | Environment | Result |
|---|---|---|
| 2026-12-14 (0.3.0) | GitHub Actions, Ubuntu (`protocol-canary`), Codex CLI 0.177.4 | Separate scheduled nonblocking canary ([job 152024995063](https://github.com/houyhlouis/codex-mcp/actions/runs/49393848909/job/152024995063)) failed against `v0.3.0` because the earlier schema checker missed fields inside a referenced alternative of `DynamicToolCallResponse`. This historical run reflects `v0.3.0` only |
| 2026-11-30 (0.3.0) | GitHub Actions, Ubuntu (`protocol-canary`), Codex CLI 0.172.0 | Separate scheduled nonblocking canary ([job 141971898037](https://github.com/houyhlouis/codex-mcp/actions/runs/46454009864/job/141971898037)) passed against `v0.3.0`. This historical run reflects `v0.3.0` only |
| 2026-11-29 (0.3.0) | GitHub Actions (Ubuntu, Windows, and macOS, Python 3.11 and 3.14) | Tag validation for GitHub release `v0.3.0` at commit `620a44e70ed50b1d7b6054f76a51e8fab21f5bc2`. In [Actions run 46228164476](https://github.com/houyhlouis/codex-mcp/actions/runs/46228164476), all six OS and Python offline jobs and the pinned `protocol` job passed while `protocol-canary` was skipped as designed. Live tests (`live_smoke.py`, `live_controls.py`, `live_supervision.py`) were not run for 0.3.0, the optional `core` tool profile was not evaluated with a real model, and nothing was published to PyPI |
| 2026-11-28 (0.3.0) | GitHub Actions (Ubuntu, Windows, and macOS, Python 3.11 and 3.14) | Pre-tag run `46164023190` (workflow "Tests") for the commit with the Windows fix passed all six offline jobs (Ubuntu, Windows, and macOS on Python 3.11 and 3.14) across every step (byte-compile, offline unit and IPC tests, official MCP SDK check, package install smoke test, wheel/sdist check, and source-archive build and check), including the later Windows steps that did not run in the earlier attempt, and the pinned `protocol` job passed every step (generated native protocol check plus offline compatibility and ingress tests). In that run, `protocol-canary` was skipped as designed, live tests (`live_smoke.py`, `live_controls.py`, `live_supervision.py`) were not run for 0.3.0, the optional `core` tool profile was not evaluated with a real model, and nothing was published to PyPI |
| 2026-11-28 (0.3.0) | GitHub Actions (Ubuntu, Windows, and macOS, Python 3.11 and 3.14) | Pre-tag commit `063930ac` on `main` passed all 1,458 offline tests and every later step (official MCP SDK check, package install, wheel/sdist check, and source archive) on Ubuntu and macOS (Python 3.11 and 3.14), and passed the pinned `protocol` job (drift class `pinned`, 93 compatibility tests). Windows (Python 3.11 and 3.14) failed one test, `test_routing_eval` (`RoutingBoundaryTest.test_fixture_files_and_state_are_disjoint`), so the later Windows steps did not run. The failure came from the contributor-only routing-evaluation harness (`scripts/routing/`, outside the installed package), which missed temporary paths inside JSON text where Windows backslashes are escaped twice while every server test passed on Windows. The harness was updated to replace JSON-escaped paths with a new cross-platform test (also reproduced on Linux using a temporary folder containing `"`, `\`, and `é`), after which 1,459 offline tests and every other local check passed on Linux with Python 3.11.18 and 3.14.4 and the fix passed on GitHub Actions in run `46164023190` |
| 2026-11-28 (0.3.0) | Linux, Python 3.11.18 and 3.14.4, Codex CLI 0.167.0 | Local pre-tag validation passed 1,458 offline tests on both Python versions (10 platform-specific skips), official MCP Python SDK 1.26.0 check, `pip install .` with `codex-local-mcp`, wheel/sdist check (`scripts/release_check.py`), and source-archive build and check. `scripts/check_protocol.py` returned `pinned` for Codex 0.167.0 (reviewed schema hash matched) and `compatible` for Codex 0.172.0. Upgrade and rollback passed in a throw-away state folder with the simulated Codex (0.3.0 created and continued a task, 0.2.4 read and continued it, 0.3.0 read it again, and a 0.3.0 backup opened with 0.2.4, passing 19 of 19 checks), alongside the offline broker restart, reconnect, and MCP adapter tests. Live tests (`live_smoke.py`, `live_controls.py`, `live_supervision.py`) were not run for 0.3.0, the optional `core` tool profile was not evaluated with a real model, and nothing was published to PyPI |
| 2026-11-25 (0.2.4) | Linux, Python 3.11.18 and 3.14.4, Codex CLI 0.167.0 | 1306 offline tests passed (10 platform-specific skips); official MCP SDK 1.26.0 check, protocol check, package install, wheel/sdist and source archive checks passed; the audit's offline probes were re-run on the fixed code; an update from 0.2.3 was tried in a throw-away state folder without starting a task (while the 0.2.3 broker was running, 0.2.4 refused it with the stop-and-retry message; `server.py stop` from 0.2.4 stopped it; 0.2.4 then used the same layout 11 database with no backup needed, and `doctor` found no problem). With Codex CLI 0.172.0 (reported as untested): protocol check passed. Not run: the live scripts against real Codex, and CI on Windows and macOS |
| 2026-11-17 (0.2.3) | GitHub Actions: Ubuntu, Windows and macOS, Python 3.11 and 3.14 | 1266 offline tests, official MCP SDK 1.26.0 check, package install, wheel/sdist and source archive checks passed on all six jobs |
| 2026-11-17 (0.2.3) | Linux, Python 3.11.18 and 3.14.4, Codex CLI 0.167.0 | 1266 offline tests passed (9 platform-specific skips); official MCP SDK 1.26.0 check passed; protocol check passed; package install and wheel/sdist checks passed; a small and a 274 MB state database written by v0.1.1 were upgraded with real Codex and their finished tasks needed no action; restarts with a running turn and with a running background command, and the leftover-process check, were exercised with real Codex; budgets, a plan running in two worktrees, and a worktree handoff and cleanup were exercised with real Codex; `live_smoke.py`, `live_controls.py`, `live_supervision.py`, `live_extended.py` and `live_child_approval.py` passed against real Codex. With Codex CLI 0.169.0 (reported as untested): protocol check, `live_smoke.py` and `live_controls.py` passed |
| 2026-11-09 (v0.1.1) | Linux, Python 3.14.4, Codex CLI 0.167.0 (ChatGPT sign-in) | 83 offline tests passed (2 platform-specific skips); official MCP SDK 1.26.0 check passed; 42 protocol shapes validated; package install checked; `live_smoke.py` and `live_controls.py` passed against real Codex |
| 2026-11-08 (v0.1.0) | GitHub Actions: Ubuntu, macOS, Windows × Python 3.11, 3.14 | Ubuntu and macOS passed. Windows failed in test teardown (broker still holding `broker.log`) and in one fixture race. Both are fixed in v0.1.1 |
| 2026-11-07 (pre-release) | Linux, Codex CLI 0.167.0 | `live_extended.py` and `live_child_approval.py` passed: subagents, automatic review, queue, review, compaction, revert, fork lifecycle, image and file input |

Not verified with live tests: Claude Code's user interface, native Windows or macOS against a real Codex account, API-key sign-in, and every model in the catalog.
