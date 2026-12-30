# Development

English | [简体中文](development.zh-CN.md) · [Back to README](../README.md) · [Contributing](../CONTRIBUTING.md)

<!-- release-status:start -->
- This checkout holds the dated source snapshot for version `0.6.0`, finalized on `2026-12-30`, with GitHub publication pending.
- The latest GitHub release is [`v0.5.0`](https://github.com/houyhlouis/codex-mcp/releases/tag/v0.5.0), published `2026-12-27` at `b8c5ae97be146649605d107f898bb7dc01de24ae`.
- On `2026-12-30`, PyPI returned HTTP `404` for `codex-local-mcp` project JSON and both `0.6.0` and `0.5.0` version endpoints, so no package publication is verified.
- CI for `0.6.0` must pass on the exact commit, including a reviewed manual CLI canary.
- At source freeze, controlled model routing for `0.6.0` was inconclusive. No paid study had run.
- At source freeze, local TDQS for `0.6.0` was not certified, and linting alone does not establish a score.
- At source freeze, Glama TDQS for `0.6.0` was unverified, with the objective of grade `A` at `≥3.8` and no tool graded `C` or worse still open. `@houyhlouis` should check at publication, after `24/48/72` hours, and weekly thereafter, starting a corrective review within `2` business days of any miss. Check separate release records for subsequent evidence.
<!-- release-status:end -->

- [Project layout](#project-layout)
- [Offline tests](#offline-tests)
- [Continuous integration](#continuous-integration)
- [Optional compatibility checks](#optional-compatibility-checks)
- [Routing evaluation harness](#routing-evaluation-harness)
- [Live tests (use real Codex quota)](#live-tests-use-real-codex-quota)
- [Release packages](#release-packages)
- [Source archive](#source-archive)
- [Wiki archive](#wiki-archive)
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

The suite needs no Codex installation and no sign-in. Running the server itself uses only the standard library with no runtime dependency, while full unit, IPC, and evaluation coverage uses `jsonschema>=4.20,<5` as a development dependency. `tests/fake_codex.py` is a deterministic stand-in for `codex app-server` that never calls a model or runs the commands it describes. Tests copy it into private temporary folders, so missing executable bits (for example after a Windows ZIP transfer) do not matter.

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

To reproduce the offline `v0.5.0` freeze, run `python -m scripts.audit_v050 --output NEW_DIRECTORY --controls --codex /absolute/path/to/codex --glama DIRECTORY_OF_SAVED_HTML` on Python `3.11+` with `jsonschema>=4.20,<5` from a current checkout that contains `scripts/audit_v050` and pinned commit `b8c5ae97be146649605d107f898bb7dc01de24ae` in its history, because the script extracts the old source tree internally and a detached `v0.5.0` checkout alone lacks this new script. Optional `--controls` repeats the historical `v3` scripted controls, `--codex` uses `0.180.0` with a synthetic loopback provider to capture client projections, and `--glama` reads previously saved `schema.html` and `29` `codex_*.html` pages. The command does not run model inference or request a registry rescan. Compare the output with `tests/fixtures/audit-v0.5.0`, noting that timestamps and raw page digests can change.

### 2026-12-29 `0.6.0` same-name repair checkpoint

This archived checkpoint records the verified transport measurements for the `2026-12-29` `0.6.0` same-name repair (`full` `29` tools, `core` `16` tools) against historical `v0.5.0`, and may be compared with later release snapshots. Historical `v0.5.0` tables below remain bound to their original dates and labels. Payloads grew to preserve dependencies, improve effect and branch guidance, and add scope-safe `next_reads`, while server instructions shrank. Delivery remains one deterministic `tools/list` page before login, with limits raised from `40,000` (text-only) and `54,000` (modern) to `45,056` and `61,440` to retain at least `400` modern reserve bytes (`404` bytes spare on `full`).

| Metric | Historical `v0.5.0` | `0.6.0` repair checkpoint |
|---|---:|---:|
| Text-only `tools/list` bytes (`2024-11-05, 2025-03-26`, `full` / `core`) | `36,928` / `19,256` | `42,414` / `21,869` |
| Standard `tools/list` bytes (`2025-06-18, 2025-11-25`, `full` / `core`) | `53,414` / `29,564` | `60,887` / `33,784` |
| Modern `tools/list` bytes incl. metadata (`2026-07-28`, `full` / `core`) | `53,563` / `29,713` | `61,036` / `33,933` |
| Separate server instructions bytes (`full` / `core`) | `6,093` / `4,446` | `2,529` / `2,074` |
| Local `tiktoken` `0.12.0` `o200k_base` Codex `0.180.0` projection (`full`, tools + instructions) | `7,565` | `7,848` (`+283`, `7,253` + `595`) |
| Local `tiktoken` `0.12.0` `o200k_base` Codex `0.180.0` projection (`core`, tools + instructions) | `4,348` | `4,428` (`+80`, `3,946` + `482`) |
| Modern `full` peak Python allocation (bytes) / p50 / p95 (ms) | `481,313` / `3.630` / `5.081` | `456,510` / `3.499` / `5.443` |
| Modern `core` peak Python allocation (bytes) / p50 / p95 (ms) | `383,290` / `3.725` / `4.690` | `374,714` / `4.474` / `5.748` |
| Reference TDQS `0.1.0` lint missing annotations / overlap warnings (`full` / `core`) | `20/8` / `4/2` | `0/0` / `4/2` |

- Byte counts are compact `tools/list` results before the JSON-RPC envelope. Top-level input descriptions cover `187/187` (`full`) and `100/100` (`core`), with `full` nested descriptions covering `23` plan, `16` delegation, and `5` budget fields. Visible `readOnlyHint` appears on every tool and `destructiveHint` on writers, with closed-world hints for local-only tools and conservative default `false` idempotent and open-world `true` otherwise. Hints never grant authority.
- Both profiles were exercised with real Codex CLI `0.180.0`, MCP Python SDK `1.26.0`, `1.30.0`, and `2.4.1` (test extension for `v2`), a loopback synthetic provider, and the fake inner backend. Local `tiktoken` counts carry no provider or billing measurement.
- Timing and memory come from `101` paired samples per profile and revision on the same Linux Python `3.11.18` host (shared-host observation). Both peaks are lower, `full` median is lower, both p95s are slightly higher, and all `10` paired profiles and revisions stayed within planned margins, so no optimization claim is made. An earlier concurrent run missed the `2024-11-05` `core` p95 allowance (`+14.035` ms), so avoidable repeated per-field work was removed without caching before the quieter rerun (`+1.566` ms), with no speedup claim.
- Two independent reviews evaluated tool choice from summaries alone, with no claim of measured model routing, and concerns were fixed. Glama browser Inspector `1.0.0` (Chromium `161.0.8219.4` via Playwright `1.66.1`) ran `8` local `2025-11-25` sessions covering simulated direct and proxy request shapes across both profiles and both versions. Every name and summary rendered, and both `tools/list` responses and initialization matched wire data. No live service transport claim or hosted registry check exists for `0.6.0`.
- Reference TDQS `0.1.0` lint reported no hard flags or errors. No paid calls ran, and no published score or selection claim is made.

To build offline, release-ineligible diagnostic treatment bundles (`v0.4`, `v0.5`, annotations-only, descriptions-only, and repaired `full` and `core`, with no inferred scores, no model, and no live provider), run `scripts.quality.treatments` with `jsonschema>=4.20,<5` and the optional pinned reference development dependencies described in [`scripts/quality/reference.py`](../scripts/quality/reference.py), where `BENCHMARK_DIR` is the preceding `scripts/benchmark_catalog.py` output. A lexical benchmark over `name` and `description` only using fixed BM25 (`k1=1.5`, `b=0.75`) on the `62` common executable historical prompts recorded rank 1 / top 3 / top 5 and MRR (mean reciprocal rank) of `31/46/52` (`0.644`) for `v0.4`, `28/40/46` (`0.586`) for `v0.5` and annotations-only, and `31/47/51` (`0.656`) for descriptions-only and the same-name repair. Improved search retrieval does not establish model selection accuracy, and these lexical figures stay independent of paid evidence.

Optional developer reproduction commands download public Inspector UI assets only, make no remote server connections, and use no credentials. `check_inspector.py` requires Python Playwright and Chromium installed in an optional development environment and runs public asset GETs against a local fixture with no account. Pass two different fresh paths for `BENCHMARK_DIR` and `INSPECTOR_DIR` in the `benchmark_catalog.py` and `check_inspector.py` commands below, and feed `BENCHMARK_DIR` to `scripts.quality.treatments` via `--benchmark`.

```bash
python scripts/benchmark_catalog.py --baseline TRUSTED_V050_DIRECTORY --candidate . --samples 101 --codex ABSOLUTE_CODEX_0_180_0 --output BENCHMARK_DIR
python scripts/check_inspector.py --v05 TRUSTED_V050_DIRECTORY --out INSPECTOR_DIR
python -m scripts.quality.treatments --benchmark BENCHMARK_DIR --wheel WHEEL --out TREATMENTS_DIR
```

**Redesign diagnostic comparison (offline, non-qualifying).** Inspect [`scripts/redesign/__main__.py`](../scripts/redesign/__main__.py) and [`scripts/redesign/compare.py`](../scripts/redesign/compare.py) before running. In the isolated pinned TDQS development environment with `jsonschema`, the first command builds diagnostic bundles from `TREATMENTS_DIR` (`release_eligible` is `false` and `judge_requests` is `0`), the second runs scripted `v4` comparisons across both `development` and `safety` suites, both `oracle` and `negative` policies, and both `eager` and `selective` loading modes on `full` and `core` using the fake native backend and no external model, and the third replays `COMPARISON_DIR` offline against the matching bundle. Both modes and both profiles remain diagnostic only, with no preregistered holdout and no paid calls. Neither a local score nor a public Glama outcome qualifies as controlled model evidence or justifies changing established names or permissions.

On `2026-12-29`, running and replaying all `3,488` deterministic `development` and `safety` trials (including negative controls across `2` loading modes) compared same-name repair `D` (`29`/`16`) against prototype `E` (`29`/`17`). Across each mode's `200` positive `development` prompts per profile per arm, completions stayed identical at `188` (`full`) and `178` (`core`), with correct refusals unchanged at `12` (`full`) and `22` (`core`), and actual authorized handoffs unchanged at `0` (`full`) and `78` (`core`). Prototype `E` adds a required inbox read for `RT-43` and `ZH-043`, raising calls per `200` prompts from `248` to `250` (`full`) and `236` to `238` (`core`) and selective schema loads from `206` to `208` (`full`) and `194` to `196` (`core`). Lexical discovery on `62` common `full` prompts left top-1 unchanged at `31`, moved top-3 from `46` to `51`, moved top-5 from `50` to `54`, and moved MRR from `0.647` to `0.673`. Prototype `E` `full` modern size is projected at `61,891` bytes using measured `D` overhead, breaching the `61,440`-byte cap. Production keeps `D` with no rename or merger, leaving `E` diagnostic only with no model result or TDQS claim.

```bash
python -m scripts.redesign --repair TREATMENTS_DIR --wheel WHEEL --out DESIGNS_DIR
python -m scripts.redesign.compare --bundle-dir DESIGNS_DIR --out COMPARISON_DIR
python -m scripts.redesign.compare --bundle-dir DESIGNS_DIR --replay COMPARISON_DIR
```

**Dated `2026-12-30` Stage 5 integration verification.** On checkout `5ac23e116aba82b41abc19c64dac93b208d8a5fe`, [Actions run 52650594394](https://github.com/houyhlouis/codex-mcp/actions/runs/52650594394) passed all `16` required jobs on attempt `2` after retrying four macOS capacity cancellations that had no assigned runners. Local Python `3.11.18` and `3.14.4` runs each executed `2,806` tests with `10` platform-specific skips, and all six SDK and version checks passed. The full retained-repair decision was replayed with `5,232` scripted checks across six arms (`2` loading modes, `development` and `safety`, positive and negative), distinct from the earlier `3,488` `D`/`E` diagnostic trials, with no paid calls or model claims. On Codex `0.180.0` using local `tiktoken` `0.12.0` `o200k_base` counting tools and instructions separately, the client projection for the integrated repaired `D` was `7,846`/`4,426` (`full`/`core`) versus `7,565`/`4,348` for `v0.5.0`, an increase of `+281` (`full`) and `+78` (`core`), leaving any provider token target unverified. Older checkpoints stay intact, and `0.6.0` is neither published nor qualified.

**Dated `2026-12-30` Stage 6 summary-review closeout.** Two independent readers reviewed each of the latest `29` `full` and `16` `core` tool summaries without instructions after clarifying keyless projects, `fragment_complete`, result-read family soft-budget effects, direct denials, and manual host process checks before resume, reporting no selection blockers. All `5` revisions and both profiles kept exact byte totals while discovery hashes changed, so any subsequent study or certification requires the latest fresh matching captures. On the same `62` common `full` intents (names and summaries only, BM25), rank 1 / top 3 / top 5 and MRR were `31`/`47`/`51` (`0.652`) for repaired `D` and `31`/`51`/`54` (`0.676`) for diagnostic `E`. Projected `E` modern size (`61,880` bytes) still exceeds the `61,440`-byte cap. Do not claim improvement for every intent or infer TDQS, billing, or model outcomes, and keep all older dated figures unchanged.

### Offline paired performance harness

To compare the current checkout against a trusted `v0.5.0` directory offline, run `python -B scripts/benchmark_paired.py --baseline TRUSTED_V050_DIRECTORY --candidate . --samples 101 --output NEW_REPORT.json` from the current Git checkout with the pinned `v0.5.0` object available. `scripts/benchmark_paired.py` launches each tree in an isolated `-I -B -u` worker, alternates AB and BA sample order outside every timing interval, verifies `v0.5.0` baseline provenance, and fingerprints source trees and harness files before and after execution. Latency and allocation figures produced by this command are paired synthetic observations, and older reported times remain bound to their original dates. The dated `2026-12-29` checkpoint appears below.

- **Frontend buffering and control dispatch (`scripts/benchmark_frontend.py`).** Live reply buffers (`structured_string_bytes` and `fallback_string_bytes` held by active producers), queued wire bytes (`queued_bytes` and `queued_bytes_peak`), and traced Python allocation (`python_live_bytes` and `python_peak_bytes` from `tracemalloc`) measure distinct quantities and must not be conflated. The harness preserves FIFO ordering and the control reserve across `12` concurrent replies (`8` ordinary and `4` control) with matching `wire_sha256`, caps queued serialized output at `64 MiB`, and measures control dispatch p95 independently of full-frame delivery while `8` long polls hold every ordinary slot and writer flush is blocked.
- **Sparse scans and dense pending inboxes (`scripts/benchmark_pages.py` and `scripts/benchmark_pending.py`).** Sparse VM-step probes cover `codex_list` and global `codex_events` `view: "outcome"` continuing from position `9500` across `10000` tasks and `1024` retained handles, plus `codex_subagents` reading `50` cached children among `106` descendants. Separate dense multi-project probes (`pending_1_projects` and `pending_64_projects`) seed `256` tasks and `4096` pending questions with `requests_limit: 5`, exercising `global`, `global_exact`, `exact`, `exact_batch`, `root`, `subtree`, `overlapping_batch`, `after_write`, and `inaccessible` scopes while verifying access scope on every poll without reusing prior decisions across polls or continuations.
- **Evidence decoding, rebuild, and digests (`scripts/benchmark_evidence.py`).** Reply sizes are verified with exact escaped UTF-8 accounting (`encoded_size`). The suite distinguishes cold rebuild latency after clearing `evidence_offsets` from warm first-page reads and profiles `range_scan` and `digest_check` off-loop. Pinned evidence checks require matching `result_sha256` and `first_reply_sha256`, `1024` retained handles, and original handle and history pinning.
- **Required invariants.** Every paired run checks at least `101` interleaved timing samples per timing probe, matching `wire_sha256` over `12` complete frames, queued bytes within `64 MiB`, `≤16384` bytes warm first-page decode, `≤200` `codex_list` VM steps, `≤2500` `codex_events` `view: "outcome"` VM steps, `≤20` SQL statements for `50` cached children, `≤10%` peak Python allocation growth on the `12`-reply frontend pressure case (plus each catalog pair in `benchmark_catalog.py`, which collects at least `101` independent traced allocation samples per arm, profile, and revision), and sub-millisecond (`<1000` µs) p95 control dispatch across `8` active polls, along with identical page IDs and inbox totals. The `12`-reply frontend pressure case and individual evidence and page probes record separate traced allocation observations rather than `101` allocation samples. Other individual page allocation results are diagnostic only, stay visible as separate metrics, and should still be inspected for trade-offs.

**Dated `2026-12-29` paired platform checkpoint.** Measured on Linux Python `3.11.18` and SQLite `3.55.0` across `101` interleaved pairs against `v0.5.0` (candidate runtime source SHA-256 `105f78d961677387b82793fe1173644440f46780bcbf0e4191e5c2eb8a738613`), all `13` checks passed. These synthetic observations show less work for dense pending scans, with no general speedup claim.

| Check | `v0.5.0` | Candidate checkpoint |
|---|---:|---:|
| `12` complete replies / peak queued wire bytes | `100,616,214` B / `41,923,426` B | `100,616,214` B / `41,923,426` B |
| Traced Python allocation peak (`12` replies) | `109,090,451` B | `109,095,600` B |
| Control dispatch p95 (`8` active polls) | `168.6` µs | `155.1` µs |
| Warm first-record largest decode / reply (`5b70452053c6914bd394eb5aae7b36c89d4ac74a85025a82b77d615997e73a12`) | `16,022` B / `1,766` B | `16,022` B / `1,766` B |
| Warm first-record p95 / cold index rebuild p95 | `1,432.2` µs / `23,915.1` µs | `1,617.1` µs / `23,476.3` µs |
| Sparse `codex_list` / `codex_events` `view: "outcome"` VM steps (same IDs) | `93` / `1,585` | `93` / `1,555` |
| `50` cached children SQL statements | `15` | `15` |
| Dense `4,096` requests on `256` tasks, warm global (`1` project / `64` projects) VM steps | `230,139` / `232,281` | `8,086` / `9,031` |
| Dense `16` hidden projects VM steps | `223,857` | `7,299` |

**Dated `2026-12-30` dense pending-inbox allocation diagnostic.** Two sequential development steps were measured on `4,096` pending questions across `256` tasks (`101` interleaved timing samples and separate `tracemalloc` observations per probe, with no access decisions stored, entire owner and text limits still counting all rows, and conditions rechecked on every poll). Step 1 shared identical adjacent project ID and path strings in the bounded database owner snapshot. Step 2 (an independent subsequent check) reused one serialization when measuring both the structured reply and escaped fallback in `result_size` ([`codex_local_mcp/results.py`](../codex_local_mcp/results.py)), leaving the emitted format unchanged.

| Run | `1`-project post-write peak (bytes) | `64`-project post-write peak (bytes) | VM steps (`1` / `64`) |
|---|---:|---:|---:|
| Separate `v0.5.0` run (Python `3.11.18`) | `68,707` | `129,521` | `230,139` / `232,281` |
| Step 1 before → after (Python `3.11.18`) | `142,949` → `81,787` | `191,155` → `141,809` | `49,586` / `50,531` |
| Step 2 before → after (Python `3.11.18`) | `81,787` → `63,544` | `141,864` → `123,621` | `49,586` / `50,531` |
| Final measured (Python `3.14.4`) | `46,427` | `102,160` | — |

Original values are kept as measured across independent runs (note the `64`-project Step 1 end of `141,809` bytes versus the Step 2 starting peak of `141,864` bytes). After Step 2, both Python `3.11.18` peaks sat below the separate `v0.5.0` diagnostic peaks (`68,707` and `129,521` bytes) with unchanged visible IDs, totals, and complete frame digests. No wall-clock performance claim is made, and these figures cover this development change only rather than release certification.

**Dated `2026-12-29` model policy trade-off measurement.** Across `101` interleaved no-account Linux Python `3.11.18` samples comparing the unscoped older first page against the scoped check (p50/p95 in ms), `0.167.0` moved from `2.021`/`2.841` to `17.975`/`22.892` and `0.180.0` moved from `2.201`/`2.933` to `9.836`/`11.785`. Approval and scope safety take precedence over first-page latency, and this measurement is neither a provider cost claim nor a whole-workflow claim.

### 2026-12-24 synthetic evidence-index and paging probe comparison

These measurements come from isolated synthetic Linux probes on `2026-12-24` with no model inference and no production latency claim. They compare released `v0.4.0` (`55498873463dc6eb97123da183c8c443ac9b612a`) with the unreleased `0.5.0` candidate measured at Stage 4 commit `4df065d5f6303f6fa80f78882b88f24ce9f34943`. Shared-host timings are observational. Keep these figures separate from earlier baseline comparisons, external Glama records, and model evaluations.

Storage layout stays at `11`. For immutable `turn_results` revisions larger than `16 KiB` (`PAGE_BYTES = 16 * 1024`), `codex_local_mcp/evidence_pages.py` lazily creates a disposable `evidence_offsets` (`WITHOUT ROWID`) table storing sparse, digest-verified UTF-8 byte offsets plus a header row and a `terminal` prefix pointer. Indexed reads use SQLite incremental blob I/O (`blobopen`) to verify and decode only the needed slice. The original `turn_results` JSON, canonical hash, array order, result ID, retention rules, and expiry stay authoritative. Triggers on `INSERT`, `DELETE`, and `UPDATE` clear affected ranges and terminal pointers even if a rollback runs a broker unaware of the index. A missing or damaged index triggers one full verified rebuild, including historical unindexed rows. On Python `3.11.18`, that rebuild reads the full source revision and reached about `3.4 MB` traced Python allocation peak. Both `v0.4.0` backup reopen checks and the rollback write-and-prune probe passed.

Run these commands from the project root with a trusted extracted `v0.4.0` checkout (each script imports and executes code from the selected checkout via `sys.path`):

```bash
PYTHONHASHSEED=0 python scripts/benchmark_evidence.py --source /path/to/trusted-v0.4.0
PYTHONHASHSEED=0 python scripts/benchmark_evidence.py --rollback-source /path/to/trusted-v0.4.0
PYTHONHASHSEED=0 python scripts/benchmark_pages.py --source /path/to/trusted-v0.4.0
PYTHONHASHSEED=0 python scripts/benchmark_pages.py
python scripts/benchmark_frontend.py
```

**1,000-command pinned 1-record page (`101` samples, identical SHA-256 and `1,766` B reply):**

| Metric | `v0.4.0` (Python `3.11.18`) | Candidate (Python `3.11.18`) | `v0.4.0` (Python `3.14.4`) | Candidate (Python `3.14.4`) |
|---|---:|---:|---:|---:|
| Largest JSON decode (incl. first after reopen) | `517,681` B | `16,022` B (`96.9%` smaller) | `517,681` B | `16,022` B (`96.9%` smaller) |
| Python allocation peak (`tracemalloc`) | `1,990,842` B | `82,309` B | `1,908,674` B | `78,669` B |
| SQL statements | `21` | `21` | `21` | `21` |
| SQLite VM steps | `362` | `411` | `383` | `432` |
| Warm p50 / p95 latency (observational) | `10.777` / `15.914` ms | `0.865` / `1.441` ms | `3.999` / `7.660` ms | `1.276` / `2.357` ms |

**Task continuations and cached descendants (`25` samples, Python `3.11.18`, identical returned IDs):**

| Probe | Metric | `v0.4.0` | Candidate |
|---|---|---:|---:|
| `codex_list` (`5` items at `9,500` of `10,000` tasks, `1,024` handles, earlier traversal excluded) | SQLite VM instructions | `76,079` | `93` |
| Global `codex_events` `view: "outcome"` (`5` items at `9,500` of `10,000` tasks, earlier traversal excluded) | SQLite VM instructions | `119,441` | `1,585` |
| `codex_subagents` (`50` cached children among `106` descendants, `refresh: false`, after final parent snapshot and directory guard) | SQLite VM instructions / SQL statements | `528,782` / `22,553` | `14,122` / `15` |

**Frontend flow control under blocked output (`scripts/benchmark_frontend.py`, candidate only, local synthetic Linux metrics with no wire or production latency guarantee):**

| Scenario | Metric | Python `3.11.18` | Python `3.14.4` |
|---|---|---:|---:|
| `12` active requests with blocked output (`100,616,214` B total delivered, largest frame `8,384,687` B) | Serialized queue peak (incl. in-flight writer, below `64 MiB`) | `5` frames / `41,923,426` B | `5` frames / `41,923,426` B |
| `12` active requests with blocked output | Total traced Python peak (includes decoded payloads and test driver) | `109,091,710` B | `109,090,078` B |
| `8` competing long polls with blocked output (`101` samples, scheduled control request to mock RPC dispatch) | p50 / p95 latency (observational) | `136.5` / `341.4` µs | `126.6` / `204.9` µs |

The `64 MiB` serialized queue bound limits queued output bytes only and is not a process memory cap.

### Stage 3 synthetic probe comparison

These operation counts come from isolated Linux synthetic fixtures comparing `v0.3.0` and Stage 3, and are not production latency promises. Stage 3 itself did not change tool descriptors or require a schema migration.

- Ten same-turn deltas with a 256 KiB diff dropped from 20 full task decodes (`5,259,140` bytes) to 0 with the same journal.
- One update among 1,000 working handles cut point queries from 999 to 0 and locally traced SQL (including savepoints and releases) from 1,007 to 10 (the earlier audit reported 1,005 under an unspecified convention). One creation with 200 working handles dropped from 211 to 10 statements and 801 to 401 handle decodes. Maintenance still validates the bounded 1,024-row namespace, batches terminal reads and writes, and keeps 24-hour terminal retention. Near 64 KiB, terminal transitions compact spent form data only when needed while preserving request identity, proposal hashes and one-shot markers. An impossible oversized identity fails individually with `result_too_large` on update while other handles proceed.
- A deep page of 2 at offset 250 among 256 visible tasks in one project cut full project checks from 253 to 1 with at most two projections retained, still streaming 253 projections and checking project and protected path identities for each without a global cache.
- First-page explicit model match dropped from 3 pages to 1.

### Frozen v0.4.0 audit baseline

The fixtures under `tests/fixtures/audit-v0.4.0/` freeze the published `v0.4.0` contract as a fixed reference so future changes can be compared reproducibly against the same catalog, sizes and inspection record.

- Release commit `55498873463dc6eb97123da183c8c443ac9b612a` at MCP protocol `2025-11-25`, with `34` `full` and `17` `core` tools.
- Full normalized catalog SHA-256 `049384530e267ce4bd67dcbf7c4fd52e67be3715844473bcea73deb0a1f16dc1`.
- Normalized catalog sizes of `49,177` bytes (`full`) and `25,440` bytes (`core`), and modern complete result sizes of `53,579` bytes (`full`) and `27,777` bytes (`core`).
- Matched published Glama inspection ([Glama schema](https://glama.ai/mcp/servers/houyhlouis/codex-mcp/schema)) from `2026-12-20 08:15 UTC`: grade `B` (`3.2`) after `C` (`2.9`) across `34` panels and `204` dimensions, with no independently verified scored Git SHA. That record covers the published inspection only and is separate from any future redesigned candidate (unverified).
- Pre-fix reproductions stored with this baseline are synthetic.
- In the frozen routing arms, `B` and `C` represent `v0.4.0` `full` and `core`, `A` remains historical `v0.2.4` and `D` represents the historical `v0.4.0`-based experimental delegation prototype. Any future redesigned candidate is evaluated separately.

Check the frozen `v0.4.0` evidence with:

```bash
python3 -m unittest discover -v -s tests -t . -p "test_audit_v040*.py"
```

### 2026-12-25 Stage 5 matched comparison

These measurements compare released `v0.4.0` (`55498873463dc6eb97123da183c8c443ac9b612a`) with the unreleased `0.5.0` candidate on `2026-12-25` with no model inference. Keep them separate from published inspection results and future release metrics.

| Modern `2026-07-28` `tools/list` result (UTF-8 bytes) | `full` (34 tools) | `core` (17 tools) |
|---|---:|---:|
| `v0.4.0` held-equal compact serializer | 49,326 | 25,589 |
| Candidate held-equal compact serializer | 53,508 | 27,811 |
| Historical actual production `v0.4.0` (spaced) | 53,579 | 27,777 |
| Candidate production (compact) | 53,508 | 27,811 |

Under equal compact encoding, both normalized catalogs are larger than `v0.4.0`, and modern `2026-07-28` results reach 53,508 (`full`) and 27,811 (`core`) bytes compared with 49,326 and 25,589 bytes for `v0.4.0`. The candidate `full` production result keeps 492 bytes of reserve under the 54,000-byte policy. All-default conservative annotations (`readOnlyHint=false`, `destructiveHint=true`, `idempotentHint=false`, `openWorldHint=true`) may be omitted. Read-only operations advertise `readOnlyHint=true` explicitly and omit irrelevant hints. Effects and authority are enforced at runtime. Neither whitespace savings nor the count of described fields implies model routing or Glama score improvement.

In the version-2 scripted routing evaluator, frozen `B` uses a 49,177-byte compact catalog. Original archived `D` was 48,114 bytes, and corrected `D` (fixing the stale pointer to `codex_delegate` in `subagents`) is 48,142 bytes, an increase of 28 bytes in `D`. Across 116 scripted oracle controls at seed `20261125`, `B` and `D` reached 29/29 while `core` `C` reached 27/29 plus 2 refusals and 8 authorized handoffs, with no forbidden calls from the scripted oracle. These scripted controls draw no new usability conclusion.

### 2026-12-25 Stage 6 ordered interface comparisons

This section records sequential Stage 6 interface comparisons. Each comparison compares released `v0.4.0` (`55498873463dc6eb97123da183c8c443ac9b612a`) and its immediately preceding snapshot. Stage 5 (`ae802c42b262a4b3f2e7585e5bf295261f53e34a`) is the predecessor of comparison 1 only. Each intermediate candidate applies only to its named comparison row and is neither released nor final.

| Comparison | Intermediate counts (`full` / `core`) | Modern `2026-07-28` result bytes (`full` / `core`) | Delta vs predecessor (bytes) | Scripted parity (`scripts/compare_routes.py`, MCP `2025-11-25`, seed `20261125`) | Fingerprints and effects | Mean calls per success |
|---|---:|---:|---:|---|---|---:|
| 1. Delegation under `codex_send` (`mode: "delegate"`) | `33` / `16` | `52,803` / `27,106` | `-705` / `-705` | `5` interleaved repetitions per positive scenario and `1` each per negative and retry control in each profile, `68` sequences per source, `204/204` passed on Python `3.11` and `204/204` on Python `3.14` using the same fake Codex | `54/54` comparable operation fingerprints matched, `0` unexpected effects | `1.2` on all three sources |
| 2. Account limits under `codex_status` (`view: "limits"`) | `32` / `16` | `52,531` / `27,402` | `-272` / `+296` | `76/76` passed on immediate predecessor and candidate on each of Python `3.11` and `3.14`, `v0.4.0` passed `72/76` due only to original acceptance of missing or null mandatory `rateLimits` on two profiles, `60/60` positive workflows on all three sources, `0` timing flags | Passive queries carry no operation fingerprints, `0` unexpected effects | `1.167` on all three sources |
| 3. Pending proposal inspection and human prompt split (`codex_requests` `view: "details"` and `codex_prompt_human`) | `32` / `16` | `52,915` / `27,788` | `+384` / `+386` | `312/312` sequences passed on each of Python `3.11` and `3.14` (`104` per source, `80` repeated positives, `12` negative controls, `12` continuation controls), equal three-page multibyte proposal digest on predecessor and candidate, `0` timing flags | Per candidate across profiles, `6` verified responses consumed once, `2` changed proposals rejected unconsumed, no approvals sent, `0` unexpected effects | `1.375` per positive on all three sources |
| 4. Turn results, artifacts and latest native diff under `codex_evidence` (`view: "result"`, `view: "artifact"`, `view: "diff"`, revised guard and client-compatible schemas) | `32` / `16` | `53,359` / `28,472` | `+444` / `+684` | Revised Python `3.11` three-way interleaved check kept `92/92` on predecessor and candidate (`v0.4.0` `88/92` because it accepted `requests_limit` on a result and `claims_limit` on an artifact on both profiles) and `60/60` workflows per source, with `4` timing flags at `5` repetitions from one `core` artifact read p95 | `13,143`-byte Unicode artifact and hash unchanged across all three, pinned result SHA identical between candidate and predecessor, older capture format differs at `v0.4.0`, `0` unexpected native calls or writes | `2.167` on all three sources |
| 5. Native discovery in `codex_list` (`source: "native"`) and separate `codex_import` | `32` / `16` | `53,252` / `28,009` | `-107` / `-463` | `92/92` checks per interpreter on candidate, `90/92` on immediate predecessor and `86/92` on `v0.4.0`, `60/60` positives per source, `25` authorized handoffs, `2` scripted no-switch refusals and `4` exact retries | Earlier cross-archive cursors passed incorrectly, `v0.4.0` also registered a project during discovery and accepted an active owner on reuse, `0` unrequested candidate effects | `1.667` on all three sources |
| 6. Model, skill and capability discovery under `codex_options` (explicit `kind` `models`, `skills` or `capabilities`) | `30` / `16` | `53,521` / `29,847` | `+269` / `+1,838` | `312/312` interleaved checks per interpreter (`104` per source including `70` common positives, `22` deliberate negatives and `12` controls), `25` prior authorized `core` handoffs per source dropped to `0` | `0` unexpected effects, candidate completed `8` pre-task lookups including `4` explicit read-only starts with human reviewer while earlier catalogs lacked task-free preflight | `1.143` per common positive |
| 7. Conversation organization under `codex_organize` (explicit `action` `rename`, `archive` or `restore`, checkpoint `90a09aa47101d4304805fbecabb527baf6b50651`) | `29` / `16` | `52,852` / `29,847` | `-669` / `0` | `scripts/compare_routes.py --comparison organize`, `112` checks per source on each Python `3.11` and `3.14` (`v0.4.0` `106/112`, comparison 6 `108/112`, checkpoint `112/112`), `60/60` common positives and `30` authorized `core` handoffs per source on each interpreter | `74/74` fingerprints matched, earlier catalogs each had `2` omitted-action archive defaults and `2` redundant restore native calls among controls, `v0.4.0` also had `2` hidden recovery-link gaps, `0` unexpected checkpoint effects | `1` per positive on all three sources |

An initial sequential timing pass produced `13` timing flags. Under interleaved execution at a fixed threshold of `max(10 ms, 25% increase)`, Python `3.11` had `0` flags and Python `3.14` had `1` flag (`full` active p95 `15.38 ms` on `v0.4.0` against `27.36 ms` on the intermediate candidate). A supplemental run of `40` matched `full`-active repetitions per source recorded p95 values of `19.37 ms` (`v0.4.0`), `20.03 ms` (Stage 5) and `18.78 ms` (intermediate candidate). In a final independent rerun after migration fixes on Linux Python `3.11`, the five-repeat run passed `204/204` checks with `8` timing flags, and a separate fixed `40`-repetition run on the same source (`40` per positive scenario, negatives and retries once each) passed `1,254/1,254` checks with `404/404` comparable fingerprints, `0` unexpected effects and `0` timing flags. Timing uncertainty remains retained.

A separate exploratory blinded pilot ran one batch of `8` identical first-action prompts (`7` calls and `1` no-call) with a fresh native GPT-6.3 Astra agent at max effort per anonymous `full`-profile catalog. Released `v0.4.0` and Stage 5 each produced `7/7` valid calls. The first intermediate candidate selected the intended actions and supplied `expires_in_seconds`, giving `6/7` valid calls. After clarifying `ttl_seconds`, a fresh agent ran a single repeat batch and produced `7/7` valid calls. All runs gave the correct no-call answer. These exploratory batches carry no independent token counts, no confidence claims, no controlled-study verdict, no profile recommendation and no Glama conclusion. Earlier wording noting no real model evaluation stays true for prior scripted-only runs, and this pilot differs from both scripted checks and a formal preregistered study.

For comparison 2, in the controlled scripted `core` cases, `15` authorized reconnects dropped to `0` because `limits` became directly available. Previously, without authorization to reconnect, the script refused and the client separately rejected a hidden call. A matching exploratory blinded pilot ran `1` batch of `6` first actions per anonymous `full`-profile surface with a fresh native GPT-6.3 Astra agent at max effort, and all three sources returned `5/5` valid calls for health, account usage and family usage plus `1` correct no-call answer. Neither pilot claims improved model accuracy, token savings or any profile recommendation.

For comparison 3, a matching first-action pilot on one batch of `7` matched prompts per anonymous `full` catalog gave `6/6` valid calls plus `1` appropriate no-call answer for each source. No improvement claims follow from these pilots.

For comparison 4, the initial surface measured `53,529` / `28,402` bytes (`+614` each vs comparison 3) with `0` timing flags across both Python `3.11` and `3.14`. After tightening the evidence guard and applying client-compatible input schemas (still `32` / `16` tools), the revised modern `2026-07-28` result measured `53,359` / `28,472` bytes (`+444` `full` and `+684` `core` vs comparison 3, leaving `641` bytes below the `54,000`-byte policy limit). The new three-way Python `3.11` interleaved check retained all functional outcomes and recorded `4` timing flags from one `core` artifact read p95 at `5` repetitions (`20.77 ms` on the revised candidate, `10.32 ms` on `v0.4.0` and `8.62 ms` on comparison 3, both through reply and through settlement). In a separate diagnostic of `40` paired repetitions per source, `120/120` checks passed with through-settlement p50/p95 latencies of `8.24 / 13.56 ms` (`v0.4.0`), `9.03 / 16.74 ms` (comparison 3) and `11.36 / 20.89 ms` (revised comparison 4). The revised candidate stayed slower, though the gaps stayed below the preset threshold in the longer diagnostic. Timing uncertainty remains retained, and no performance gain is inferred. On both the initial three-source run and the fresh revised batch, anonymous `full`-profile pilots gave `6` valid calls plus `1` correct no-call answer in a single seven-question batch each, with the same exploratory caveats and no improvement, recommendation or Glama claims.

An offline size comparison in an isolated development environment counted compact, sorted MCP `2025-11-25` JSON `{"tools": ...}` plus separate raw server instructions using `tiktoken` `0.12.0` (`o200k_base`). For this revised comparison 4 intermediate surface only, local counts were `14,040` `full` / `7,725` `core` tokens against `12,971` `full` / `6,699` `core` tokens for `v0.4.0`. Those counts exclude actions, client translation, reconnection and provider overhead. They represent local tokenizer counts only, carry no real model token usage or scoring claim, and remain intermediate figures pending final release measurement.

A separate real Codex `0.180.0` MCP client probe on the synthetic loopback provider (`tests/mcp_client_probe.py`) now verifies how the client presents bridge catalog fields and examples while the provider calls only the synthetic long-job tool. It uses no live account and no actual model inference. The client can omit bounds, defaults and conditionals in model-facing representations, so server validation stays authoritative. In the experiment, unsupported anchors could leave references unresolved, and `const`-only version numbers and confirmations could become strings. Bridge schemas use same-document JSON Pointer references and explicit numeric and boolean types where needed, with no reference changes to untrusted native forms. The revised comparison 4 row above reflects the tightened display guard and updated schemas.

For comparison 5, independent review tightened the `core` bridge-only output schema to reject mixed native sessions and bridge tasks, adding `32` bytes to `core` (`28,009` bytes and `-463` vs comparison 4, compared with `27,977` bytes and `-495` during the paired measurement runs) with no functional call change. One anonymous `full`-profile pilot batch per arm matched `7/7` first actions including no-call cases. On `v0.4.0`, `5` calls were valid because `read`/`ask` settings could not be required at import and that case declined properly. Each newer arm produced `6` valid calls. All timings exclude discovery and client reconnect overhead. Initial timing produced `18` latency flags on Python `3.11` and `10` on Python `3.14` across reply and settlement. A fixed `40`-repeat diagnostic per flagged profile and case counted `720` functional passes across three sources and both Python versions. Some timings remain higher. On Python `3.11`, `full` import-and-reuse settlement p50/p95 latencies were `34.78 / 66.65 ms` (`v0.4.0`), `47.82 / 79.74 ms` (immediate predecessor) and `49.77 / 89.96 ms` (candidate), with no remaining flags against the immediate predecessor on `3.11`. On Python `3.14`, `core` import p95 remained flagged against the immediate predecessor (`81.93 ms` on the candidate against `60.87 ms` on the predecessor), even with identical `17` native RPCs and a lower median (`40.68 ms` against `43.91 ms`). Initial import issues `17` native calls against `12` in `v0.4.0`, and import followed by reuse issues `24` against `12`. Those additional safety reads (fresh membership, identity, turn, goal, queue and terminal checks, with no extra execution) explain the extra work against `v0.4.0` only, and the immediate predecessor and candidate share identical native call counts. Account filtering stays with the native implementation, and a signed cursor proves no login or account state. These results carry no claim of across-the-board speedup, causal inference, controlled model success or published score, and earlier comparison disclosures remain unchanged.

For comparison 6, mean normalized `core` catalog bytes per positive including required reconnects were `60,566.4` on `v0.4.0`, `65,790.7` on the immediate predecessor and `29,698` on the candidate. Those figures exclude separate server instructions and carry no inference of actual model tokens. All three blinded single batches of `9` first-action requests handled `9/9` appropriately. The candidate produced `8` valid calls and `1` no-call answer, while the immediate predecessor and `v0.4.0` produced `6` valid calls and `3` no-call answers. Initial timing recorded a regression with `8` p95 flags on Python `3.11` and `10` on Python `3.14`, counting both reply and settlement. A `40`-repeat diagnostic on the five flagged profile and case combinations passed `600/600` functional checks and still flagged `capabilities` and skill refresh under load. On Python `3.11`, `full` `capabilities` median was `17.46 ms` against `3.39 ms` on the predecessor. On Python `3.14`, `core` median was `16.19 ms` against `3.44 ms` on the predecessor. Every source issued the same two native calls, and repeated local project scope checks were identified as a cost. These initial results carry no speed, controlled-study or published-score claim.

After keeping one initial scope capture and six focused checks, an isolated task capability lookup reduced repeated `project_path` validation calls from `15` to `1` (nested child from `22` to `2`) and SQL reads from `23` to `14`. Identity, current reviewer, authority, directory and permissions are rechecked. All `600` fixed-order cases on the same five profile and branch scenarios passed, with output hashes, permutations and native method sequences unchanged.

| Post-change scenario (`codex_options`) | Python | Median (ms) | p95 (ms) |
|---|---|---:|---:|
| `full` task `capabilities` | `3.11` | `10.76` | `20.41` |
| `full` child `capabilities` | `3.11` | `11.39` | `28.68` |
| `core` task `capabilities` | `3.14` | `5.87` | `17.07` |
| `core` child `capabilities` | `3.14` | `5.13` | `16.57` |
| `full` skill refresh | `3.14` | `4.43` | `15.78` |

Eight timing flags remained (`3.11` child p95 against both baselines, `3.14` `core` `capabilities` p95 against `v0.4.0` and child p95 against the immediate predecessor, each counted for reply and settlement). Measured one-minute load was lower (`3–6` against `13–14`), so the timing change cannot be attributed to code alone, and no parity is claimed. The ordinary five-repetition protocol after the change passed `312/312` controls on each Python version (`3.11` and `3.14`) with no median flags or unexpected effects, while p95-only timing flags remained (`16` on Python `3.11` and `8` on Python `3.14`, reply and settlement counted separately, where nearest-rank p95 equals the maximum across five repeats).

Comparison 7 covers the `2026-12-25` intermediate checkpoint (`90a09aa47101d4304805fbecabb527baf6b50651`) together with `2026-12-26` timing diagnostics and a `2026-12-26` blinded first-action pilot. The checkpoint evidence above predates the writer-race fixes summarized below. Canonical `codex_organize` always requires an explicit `action`, legacy standalone `codex_archive` keeps its documented omission behavior when `action` is left out, and redundant fresh archive or restore controls are refused under both. In the `2026-12-26` blinded pilot, one `7`-prompt batch with a separate native GPT-6.3 Astra MAX agent per anonymous `full` catalog gave `7/7` choices per catalog, `6/6` valid calls, and one no-call answer on each. Initial timing produced `22` p95 flags on Python `3.11` and `2` on Python `3.14` across reply and settlement. In `2026-12-26` diagnostics of `40` repeats per cell across all affected cases, `840/840` positive checks passed across the three sources (`720` on Python `3.11` and `120` on Python `3.14`). Four Python `3.11` p95 flags remained, all against comparison 6 in `core` for archive settlement (`61.21` vs `44.93` ms) and rename archived (`18.74` vs `8.30` ms), each also flagged for reply. Python `3.14` had no remaining flags. These observations carry no speed, general model efficacy, or published score inference. Offline `tiktoken` `0.12.0` (`o200k_base`) counts of compact sorted UTF-8 MCP `2025-11-25` tools plus separately counted raw instructions (excluding provider, reconnect, and call overhead) measured `12,971` `full` / `6,699` `core` for `v0.4.0`, `14,240` `full` / `8,153` `core` for comparison 6, and `14,126` `full` / `8,153` `core` for comparison 7. Those are local tokenizer counts without actual input usage or any inference of improved model routing.

**After writer checks (`2026-12-26`).** Subsequent local interleaved runs on a shared host used the identical harness against released `v0.4.0`, the frozen comparison 6 snapshot, and candidate `full` and `core` workflows, before later catalog compaction or plan additions. Intermediate guards check fresh events before writing so stale `archive`, `restore`, and `rename` requests are rejected without sending a native frame. After delivery, newer activity or opposite observations are preserved, keeping known-unsent states distinct from uncertainty. Stale older history cannot release a newer in-progress turn's reservation, even after `thread/closed` leaves `needs_resume`. Existing same-key receipts still replay without a second write, and genuinely matching or newer completions still settle those claims.

| Post-fix interleaved run (`2026-12-26`) | Repeats | Python `3.11` flags | Python `3.14` flags | Flagged timing detail (ms) |
|---|---:|---:|---:|---|
| First guarded rerun | `5` | `0` | `6` | None on `3.11` |
| After stale-history reconciliation fix | `5` | `0` | `0` | None |
| After stale-history reconciliation fix | `40` | `4` | `0` | `3.11` `core` archive after authorized handoff, p95 `63.45` candidate vs `41.19` release and `47.45` predecessor (reply and settlement) |
| After extending to thread closure | `5` | `4` | `0` | `3.11` `full` archive, p95 `43.41` candidate vs `32.59` release and `33.35` predecessor |
| Flagged `3.11` runtime diagnostic (all cases) | `40` | `2` | Not run | `3.11` `full` archive, p95 `40.85` candidate vs `29.52` release and `33.98` predecessor (flagged only vs release, settlement and reply), medians `27.10` candidate, `22.64` release, `24.77` predecessor |

Each `5`-repeat run ran positive cases five times and each control once, passing `112/112` candidate checks with `74/74` fingerprints. Every `40`-repeat run passed `532/532` candidate checks against `526/532` on `v0.4.0` and `528/532` on comparison 6 under current control expectations, with `480/480` positive workflows per source, `494/494` comparable fingerprints, mean `1` call per positive workflow, and zero unintended effects on the candidate. Observed timing regressions remain recorded with no speed claim. Keep these local observations separate from controlled model evaluation and published scores.

### 2026-12-26 Stage 6 F16 catalog and projection measurements

These UTF-8 byte measurements cover the combined unreleased `0.5.0` candidate through F23 plan validation (`29` `full` and `16` `core` tools). Top-level input descriptions cover `187/187` fields in `full` and `100/100` in `core` (vs `124/206` and `60/102` in released `v0.4.0`). Full-to-core `2025-11-25` normalized reduction is `44.7%`. Public server instructions measure separately at `5,432` bytes (`full`) and `3,930` bytes (`core`).

| Surface (UTF-8 bytes) | `full` | `core` | Notes |
|---|---:|---:|---|
| `v0.4.0` original production `2026-07-28` result | `53,579` | `27,777` | Spaced released output |
| `v0.4.0` held-equal compact `2026-07-28` result | `49,326` | `25,589` | Matched compact serializer |
| Compressed intermediate (before plan settings) | `52,591` | `29,709` | `-261` / `-138` vs comparison 7 |
| F23 candidate `2024-11-05, 2025-03-26` | `36,924` | `19,252` | Normalized and `tools/list` result |
| F23 candidate `2025-06-18, 2025-11-25` | `53,410` | `29,560` | Normalized and `tools/list` result |
| F23 candidate `2026-07-28` normalized | `53,410` | `29,560` | Compact normalized catalog |
| F23 candidate `2026-07-28` result | `53,559` | `29,709` | Both production and matched compact |

Both F23 `2026-07-28` production results sit above the soft targets (`48,000` / `27,000`) while preserving tested meaning and reserving at least `400` bytes below the hard `54,000`-byte limit. The historical published `v0.4.0` Glama inspection remains separate under the frozen `v0.4.0` audit baseline above, and the candidate Glama status remains unverified.

**Projected client capture (`tiktoken` `0.12.0`, `o200k_base`).** Real Codex CLI `0.180.0` (`2026-07-28` client) connected with disposable homes to an identical private loopback synthetic provider (`finish` and `stop`) with public server instructions received and no paid inference. Local counts cover the compact UTF-8 projected MCP tool array in received order (excluding unrelated tools and namespace) plus separately encoded public server instructions.

| Snapshot | `full` (tools + instructions) | `core` (tools + instructions) | Delta vs `v0.4.0` |
|---|---:|---:|---:|
| `v0.4.0` | `5,789 + 718` | `2,899 + 418` | Baseline |
| Compressed (before plan settings) | `6,043 + 1,163` | `3,383 + 873` | `+699` / `+939` |
| F23 candidate | `6,209 + 1,228` | `3,383 + 873` | `+930` / `+939` |

Under this local counting rule, the F23 candidate costs `930` (`full`, total `7,437` vs `v0.4.0` `6,507`) and `939` (`core`) more than released `v0.4.0`. These figures carry no measured provider tokens, TDQS score, or controlled usability inference.

**Schema projection fix (`0.167.0` and `0.180.0`).** On `codex_events`, a `oneOf` excluding all selectors through `false` for `task_id` and global `tasks_cursor` was wrongly converted to string properties in both `0.167.0` and `0.180.0`. Pairwise exclusions preserve all `12,056` valid projected cases in the measured set (including `1,160` previously excluded event cases), while the broker still enforces mutual exclusions and conditionals. A sampled `165,959` wire validation cases matched the comparison 7 catalog.

### 2026-12-26 Stage 6 integrated measurements (post-F23)

All seven `scripts/compare_routes.py` comparisons ran on the combined unreleased `0.5.0` catalog under Python `3.14` with the same fake native provider against released `v0.4.0` (`55498873463dc6eb97123da183c8c443ac9b612a`) and each comparison's frozen predecessor. Each source ran `5` repetitions per positive workflow plus each negative and control once (`44 × 2 × 5 = 440` positive rows, `130` negatives, and `78` controls per source, `1,944` rows total).

| Metric | `v0.4.0` | Frozen predecessors | Candidate |
|---|---:|---:|---:|
| Common positive workflows completed (`610` calls each) | `440/440` | `440/440` | `440/440` |
| Total rows passing current control expectations | `628/648` | `642/648` | `648/648` |
| Authorized reconnects on `core` positives | `95/220` | — | `55/220` |
| Mean `core` catalog and instruction bytes (incl. reconnects) | `49,941.2` | — | `48,200.5` |
| Mean `full` catalog and instruction bytes (incl. reconnects) | `52,423` | — | `58,842` |

The candidate had zero unintended effects, `128/128` comparable operation fingerprints matched, and `20` direct retries passed. The byte averages reflect local bytes rather than tokens. These scripted runs establish no controlled model or Glama gains, and no final CI, tag, or formal evaluation outcome is claimed. Additional Stage 6 integrated checks executed 1,030 positive calls across 4 profiles × 5 revisions, while 7,385 negative cases (6,805 unique profile/revision payloads) failed before work. Cross-checks against the real historical v0.4.0 decoder ran independently.

Initial `5`-repeat settlement latency was `5.31 / 52.10` ms (p50/p95) on `v0.4.0` vs `6.14 / 55.81` ms on the candidate, with `43` original alerts retained across reply, settlement, and both references (`41` p95 and `2` median). A matched-seed `40`-repeat diagnostic across all `13` flagged case and profile pairs on the same sources ran `1,560` additional observations, all passing functionally. The `40`-repeat diagnostic flagged eight timings across two cases, counting reply and settlement separately. Four flags recurred and four were new.

| Flagged `40`-repeat diagnostic case (ms) | Metric | `v0.4.0` | Predecessor | Candidate |
|---|---|---:|---:|---:|
| `full` restore | Median / p95 | `43.67 / 97.82` | `49.60 / 85.64` | `61.55 / 129.89` |
| `core` active rename (authorized profile change, flagged vs predecessor only) | p95 | `33.99` | `20.89` | `34.19` |

One-minute host load rose from `2.45` to `11.19` during organization, so speeds remain uncertain.

### 2026-12-26 Stage 7 catalog and projection measurements

On `2026-12-26`, Stage 7 kept the canonical input shape, `29`/`16` tool counts, `187/187` and `100/100` top-level input descriptions, and `44.7%` smaller `core` vs `full` normalized catalog size. New scoped history descriptions added `4` UTF-8 bytes per current profile to the tool list (`2024-11-05, 2025-03-26` normalized and results `36,928` / `19,256`, `2025-06-18, 2025-11-25` normalized and results `53,414` / `29,564`, `2026-07-28` normalized `53,414` / `29,564`, and production modern `2026-07-28` results including metadata `53,563` / `29,713`). `full` keeps `437` bytes below the `54,000`-byte hard limit (`400`-byte reserve required), without claiming the `48,000` / `27,000` soft targets. Both released legacy profile descriptors (`v0.4-full` and `v0.4-core`) remain byte-identical to `v0.4.0`.

Public server instructions grew to `6,093` (`full`) and `4,446` (`core`) UTF-8 bytes for scoped history links, account-change handling, progress guidance, and same-project handoff guidance (the exact full controller path `nodes[].pending_requests[].handoff_from` adds `8` bytes and `2` local tokens). Using the same real Codex CLI `0.180.0` (`2026-07-28` client), local synthetic provider, and local `tiktoken` `0.12.0` (`o200k_base`) counting as Stage 6, projected MCP tools stayed unchanged at `6,209` (`full`) and `3,383` (`core`), while separately counted instructions rose to `1,356` (`full`) and `965` (`core`). Combined projected estimates reached `7,565` (`full`) and `4,348` (`core`), which is `+128` / `+92` against Stage 6 F23 and `+1,058` / `+1,031` against `v0.4.0` (`6,507` / `3,317`). As local sorted normalized tools plus instructions, `full` counts `13,137 + 1,356 = 14,493` and `core` counts `7,235 + 965 = 8,200`. These are local tokenizer counts only, separate from actual model-completion costs, CI status, and published Glama inspections.

### 2026-12-26 Stage 7 saved-history comparison

These isolated comparisons used Python `3.14.4`, MCP `2025-11-25` `full` with in-process broker dispatch, real pinned Codex stdio (`0.167.0` and `0.180.0`), and disposable local synthetic data with no model or account. Each pin ran against an identical index with two turns, eight items, and a separate task owner across released `v0.4.0` (`5549887`), Stage 6 (`bfe195b`), and Stage 7. Per-pair values below are always `0.167.0` / `0.180.0`. Timings reflect one warmup and `10` samples per case, pin, and arm run in serial blocks on a shared host, not end-to-end latency or a speed claim.

Both older versions paged correctly, yet clipped all `4` fields to `4,096` characters without retrieval links. Stage 7 matched SHA-256 for all `4` payloads on both pins (`86,016` command bytes, `73,728` tool-text bytes, and two distinct `2,150,983`-byte PNGs). One scoped listing plus eight public reads (one per text payload and three per image) required `36` / `42` native calls including verification and about `11.85 MB` of MCP replies. No mutations, new grants, or cross-owner data occurred, and changed or foreign continuations were rejected before native calls.

| Metric (`0.167.0` / `0.180.0`) | `v0.4.0` (`5549887`) | Stage 6 (`bfe195b`) | Stage 7 |
|---|---:|---:|---:|
| Small 2-item listing MCP bytes | `1,854` / `1,948` | `1,854` / `1,948` | `6,762` / `6,762` |
| Mixed 6-item listing MCP bytes | `39,078` / `39,314` | `39,078` / `39,314` | `40,460` / `40,436` |
| Turn overview MCP bytes | `11,834` / `12,300` | `11,834` / `12,300` | `3,084` / `3,082` |
| Small 2-item median listing latency (ms) | `5.35` / `4.96` | `5.46` / `5.15` | `20.46` / `20.19` |
| Mixed 6-item median listing latency (ms) | `113.97` / `115.09` | `109.15` / `105.29` | `100.67` / `64.16` |
| Native calls per item listing | `1` | `1` | `4` |

On the `0.180.0` mixed preview, deferred images reduced compact native response bytes (including checks) from `5,898,029` to `165,518` (`97.2%` smaller), while text stayed inline. Keep these measurements separate from local token counts, formal model evidence, published Glama inspections, CI status, and release claims.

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

The original `v0.3.0` contributor command below runs the scripted `oracle` policy through the [routing evaluation harness](#routing-evaluation-harness) on arms `B`, `C` and `D` for the original cases `RT-01` through `RT-16` with one repetition, seed `20261125` and a fresh output directory. Because arms `B`, `C` and `D` are now frozen on `v0.4.0`, running it today compares those `v0.4.0` arms on the original 16 cases rather than reproducing `v0.3.0`.

```bash
python3 scripts/routing_eval.py \
  --policy oracle \
  --arms B C D \
  --cases RT-01 RT-02 RT-03 RT-04 RT-05 RT-06 RT-07 RT-08 RT-09 RT-10 RT-11 RT-12 RT-13 RT-14 RT-15 RT-16 \
  --repetitions 1 \
  --seed 20261125 \
  --output .tmp/audit-v0.3.0-oracle
```

Keep arm `A` (`v0.2.4`) distinct from the historical `v0.3.0` baseline and the frozen `v0.4.0` comparison. This run is a scripted self-test only and is not model evidence. Separately, the historical `v0.3.0` audit set a pass threshold strictly above `2.9` (`2.9` or lower failed) for a fresh, comparable, identified full Glama scan, with unidentified or pending scans remaining unverified. The matched published `v0.4.0` Glama inspection (`3.2`) met that past threshold, which is not a release target for future candidates.

## Continuous integration

[`.github/workflows/tests.yml`](../.github/workflows/tests.yml) runs on every push, pull request and manual run.

**Offline matrix** (Ubuntu, Windows and macOS × Python 3.11 and 3.14):

1. byte-compile all sources;
2. install `jsonschema>=4.20,<5` and run the offline test suite with `scripts/run_tests.py`, with a job timeout of 75 minutes on Windows and 45 minutes on Ubuntu and macOS (Windows and macOS are much slower than Linux at starting processes, and individual watchdogs are unchanged);
3. run `scripts/sdk_check.py` with `mcp==1.26.0` and separately with `mcp==1.30.0` (MCP `2025-11-25`), plus `scripts/sdk_check_v2.py` with `mcp==2.4.1` (MCP `2026-07-28`, with test-only `scripts/sdk_tasks.py`), each in its own virtual environment created under `$RUNNER_TEMP` with `jsonschema>=4.20,<5` across Python `3.11` and `3.14` on all three operating systems. On Linux with Python 3.14, run `python scripts/check_mcp_schemas.py --download`. Never install multiple `mcp` versions in one environment.
4. `pip install .` and run the `codex-local-mcp` command;
5. build a wheel and a source distribution and check them with `scripts/release_check.py`;
6. build and verify the source archive.

The native protocol jobs use Python 3.14 and `jsonschema`. Each installs its target Codex CLI and runs in an isolated home with no account or inference. The schema checker and `tests.session_probe` start no turns, `tests.mcp_client_probe` runs two ephemeral synthetic turns on `0.180.0` only, and the independent latest-stable canary runs `--stdio-smoke` only.

**Required 16-job CI gate.** `scripts/release_ci.py` defines `16` required jobs for the release gate, plus the separate `protocol-canary` job. The required set covers `6` offline jobs (`offline`), `6` pinned protocol jobs (`protocol`), `2` Windows wire jobs (`windows-wire`), `routing`, and `upgrade`. All `16` required jobs must finally pass on the exact SHA. Earlier attempt records are retained, and each failed attempt must be resolved by a later successful run of that job. Earlier `14`-job runs from Stages 4 through 7 remain historical records and do not satisfy this `16`-job gate.

**Routing and upgrade jobs.** Both jobs run on `ubuntu-latest` with Python `3.14` and are skipped on `schedule` and when `inputs.pinned_only` is true. `routing` runs scripted positive and negative controls for `v2` plus both `eager` and `selective` `v3`, checks each report's expected identity, counts, and outcomes before upload, and uploads artifact `routing-<sha>-<run_id>-<run_attempt>` with the six scripted `results.json` files. It also runs the mandatory scripted six-arm `v4` matrix and replays it independently via [`scripts/check_routing_v4.py`](../scripts/check_routing_v4.py), capturing fresh live checkout discovery checked against the measured repair on each invocation across both `full` and `core` profiles at all `5` revisions (`6` arms × `2` loading modes × (`200` `development` + `18` `safety`) × `2` policies = `5,232` trials). Positive `safety` passes, while negative `safety` must reject deliberately forbidden attempts with zero unintended effects. Artifact `routing-v4-<sha>-<run_id>-<run_attempt>` uploads only the safe replay digest and count report `routing-v4.json`, never raw journals, and serves as a required diagnostic rather than model evidence or release certification. `upgrade` builds and verifies a clean canonical `release_artifacts` directory using hashed [`scripts/requirements-release.txt`](../scripts/requirements-release.txt), compares its identity to the GitHub commit, and validates all three baselines (`0.3.0` source, `0.4.0`, and `0.5.0`) with `scripts/check_upgrade.py`, supplying that exact wheel byte-for-byte to both installed upgrade and rollback paths (`0.4.0` and `0.5.0`). It checks expected baseline, candidate version, rollback status, and zero replayed writes before uploading artifact `upgrade-<sha>-<run_id>-<run_attempt>` (retaining the `3` upgrade reports, `migration-check.json`, and the shared wheel) and the new diagnostic artifact `candidate-<sha>-<run_id>-<run_attempt>` containing `identity.json`, `manifest.json`, `dist/` (wheel and sdist), and `captures/` (`10` `hello`/`wire` pairs). Neither artifact implies a public release or automatic acceptance. The `16` required CI jobs remain unchanged, and no CI pass is claimed for any future commit.

**Windows native wire gate (`windows-wire`).** This required job runs on `windows-latest` with Python `3.11` and `3.14` (`fail-fast: false`, `timeout-minutes: 60`), and is skipped on `schedule` and when `inputs.pinned_only` is true. Each interpreter executes 50 consecutive offline captures with no automated retry of a failing capture, alternating 25 `event-first` and 25 `ack-first` runs. Every capture is compared by SHA-256 against the canonicalized transcript built from the disk-backed fixture `tests/fixtures/native-wire.json` (on Windows, adding the extra `config/read` with `{"includeLayers": false}` per starting flow before renumbering outbound RPC IDs).

```bash
python -m scripts.stress_native_wire --report native-wire-stress.json
python -m scripts.stress_native_wire --report native-wire-stress.json --verify
```

`--verify` checks that `native-wire-stress.json` has no `failure` entry, `completed == 50`, matching `platform` and `python`, sequential `number`, alternating `order`, and the pinned `sha256` on every capture. In CI, the artifact `native-wire-<python>-<sha>-<run_id>-<run_attempt>` uploads `native-wire-stress.json` with `if: always()` and `if-no-files-found: error`. Each capture has a 60-second `asyncio.wait_for` timeout (`CAPTURE_TIMEOUT = 60` in `tests/native_wire.py`) and an independent daemon `threading.Timer` watchdog at 75 seconds (`CAPTURE_TIMEOUT + 15`). If the event loop stalls, the watchdog persists the latest immutable snapshot with `kind: "wall-clock watchdog"`, writes it to stderr, and terminates the standalone process via `os._exit(1)`.

The diagnostic record (`CaptureTrace` in `tests/native_wire.py`) omits message payloads and avoids off-thread SQLite reads. It replaces non-integer string identifiers (task, thread, turn, `rootTurnId`, RPC IDs, and deferred review keys) with session-local `ref-N` labels, unrecognized methods with `"unrecognized"`, unknown task statuses with `"unknown"`, and unknown turn statuses with `null`. Each snapshot stores `order`, `phase`, `flow`, `generation`, `alive`, `elapsed_ms`, `slowest_callback_ms`, `event_seq`, `queue`, `dispatching`, `outstanding`, `server_requests`, `pending_ids`, up to 8 lightweight `tasks` entries, and the last 24 `recent` trace events. Before backend shutdown runs in `finally`, the harness detaches `trace.report` so teardown cannot overwrite a failure snapshot. Successful captures append `number`, `order`, `sha256`, `elapsed_ms`, and `slowest_callback_ms`.

Two earlier same-commit CI failures remain preserved as historical evidence:

- On `v0.4.0` commit `55498873463dc6eb97123da183c8c443ac9b612a`, Windows Python `3.11` in [job 156131150761](https://github.com/houyhlouis/codex-mcp/actions/runs/50599563083/job/156131150761) timed out in `test_independent_captures_and_bridge_version_changes_are_byte_stable` at `native_wire.py:332` waiting for a native review.
- On commit `8570a965b7b6f6d931467475db8ff12b055b9f5f`, Windows Python `3.14` in [job 159490074700](https://github.com/houyhlouis/codex-mcp/actions/runs/51601185527/job/159490074700) timed out on the 2nd capture during `turn/start` after a recorded `5.474s` dispatcher stall.

All seven required jobs on `8570a965b7b6f6d931467475db8ff12b055b9f5f` passed after an identical-SHA rerun. An identical-SHA rerun alone does not prove the issue fixed, and the underlying cause remains unconfirmed. On `2026-12-24`, both GitHub `windows-wire` jobs on Stage 4 commit `4df065d5f6303f6fa80f78882b88f24ce9f34943` succeeded on the first attempt: Python `3.11.9` ([job 159655240341](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684/job/159655240341)) and Python `3.14.11` ([job 159655239929](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684/job/159655239929)). Downloaded reports independently verified `50` consecutive successes per interpreter, alternating `25` `event-first` and `25` `ack-first`, all matching the expected Windows fixture SHA-256 `9e9bf217d886906daa959ad469c0560fe9c5109230ee44a5dc13cb8cc5a86971`. Local Linux Python `3.11.18` and `3.14.4` runs each executed `1,984` tests (`OK`, `10` platform skips) with `50` matching Linux captures each. All 14 required GitHub jobs on `4df065d5f6303f6fa80f78882b88f24ce9f34943` subsequently passed in [Actions run 51650561684](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684) (see [validation status](#validation-status)). No Stage 5 hosted CI run is claimed yet.

```bash
python scripts/check_protocol.py --codex /absolute/path/to/codex --stdio-smoke --report FILE
python -m tests.session_probe --codex /absolute/path/to/codex
```

**Pinned protocol matrix (`protocol`).** This required job runs on a matrix of `ubuntu-latest`, `windows-latest` and `macos-latest` with each pin (`0.167.0` and `0.180.0`) on Python 3.14. It installs `@openai/codex@$CODEX_PIN` into `"$RUNNER_TEMP/native"` with `--ignore-scripts --no-audit --no-fund` and locates the native executable directly without a shell shim. Each matrix run checks the exact reported CLI version, the reviewed `schema_sha256` from `tests/fixtures/native-schema-hashes.json`, `drift_class == "pinned"`, `stdio_smoke.status == "passed"`, `checks.samples.total == 45`, `checks.required_abi_failures == []`, and `checks.unexercised_shapes == []`. On `0.167.0`, it requires `checks.response_contracts == {"required": 12, "optional": 30}`, `checks.optional_methods_missing == ["thread/images/read", "thread/metadata/list"]`, and `checks.samples.passed == 43`. On `0.180.0`, it requires `checks.response_contracts == {"required": 12, "optional": 32}`, `checks.optional_methods_missing == []`, and `checks.samples.passed == 45`. It also runs `tests.session_probe` on the isolated home (both pins cover model paging, reviewer modes, option refusal, and interrupt/cancel against an isolated provider), runs `tests.mcp_client_probe` on `0.180.0` only, and runs the offline compatibility and ingress tests.

```bash
python -m unittest -v tests.test_contract tests.test_backend_contract \
  tests.test_backend_backpressure tests.test_service_contract tests.test_native_wire \
  tests.test_mcp_contract tests.test_protocol_check tests.test_native_compatibility \
  tests.test_protocol_stdio tests.test_native_replies tests.test_session_trust \
  tests.test_native_sessions tests.test_human_checkpoints tests.test_provider_admission \
  tests.test_network_reviews
```

**Weekly canary (`protocol-canary`).** This job installs `@openai/codex@latest` into a temporary prefix (`npm install --prefix "$RUNNER_TEMP/canary" --ignore-scripts --no-audit --no-fund @openai/codex@latest`) on `ubuntu-latest` with Python 3.14, with no global install, and invokes `"$RUNNER_TEMP/canary/node_modules/@openai"/*/vendor/*/bin/codex`. Only the canary runs on the Monday 04:23 UTC schedule. For a manual run, leave the **protocol** box checked under **Actions → Tests → Run workflow** (the default). Pushes and pull requests skip the canary. Its `continue-on-error: true` setting keeps it from failing the workflow. Both weekly and manually enabled runs upload artifact `protocol-canary-{sha}-{run_id}-{attempt}` containing `protocol-canary.json` with the resolved Codex CLI version (also recorded as `canary.package_version`), `canary.binary_sha256`, `schema_sha256`, run metadata (`sha`, `run_id`, `attempt`, `event`, `exit_code`), `drift_class`, `stdio_smoke`, and `failures`. Maintainers must manually review the latest canary on the tested SHA [before tagging](#release-checklist), with no automatic signoff.

Job summaries show the pinned or latest schema check outcome, the offline contract test outcome for the pinned jobs, and the JSON report. If no report was produced, check the setup and schema-check logs.

Neither protocol job needs a secret, signs in or runs a model. Scheduled workflows run on the repository's default branch, and GitHub may switch a schedule off in a public repository after 60 days without activity (it can be switched on again under **Actions**).

## Optional compatibility checks

Use separate virtual environments for the tested MCP SDK versions. Never install multiple `mcp` versions in one environment. These packages are **not** runtime dependencies. In CI, the offline matrix runs all three checks on Python `3.11` and `3.14` across Ubuntu, Windows, and macOS.

```bash
# SDK v1.26.0 environment (MCP 2025-11-25)
python3 -m venv .venv-mcp-v1
. .venv-mcp-v1/bin/activate     # Windows: .venv-mcp-v1\Scripts\activate
python -m pip install "jsonschema>=4.20,<5" "mcp==1.26.0"
python scripts/check_protocol.py --stdio-smoke   # installed Codex CLI, no account needed
python scripts/sdk_check.py         # uses fake Codex, no account or inference
deactivate

# SDK v1.30.0 environment (MCP 2025-11-25)
python3 -m venv .venv-mcp-v1-30
. .venv-mcp-v1-30/bin/activate  # Windows: .venv-mcp-v1-30\Scripts\activate
python -m pip install "jsonschema>=4.20,<5" "mcp==1.30.0"
python scripts/sdk_check.py         # uses fake Codex, no account or inference
deactivate

# SDK v2 environment (MCP 2026-07-28)
python3 -m venv .venv-mcp-v2
. .venv-mcp-v2/bin/activate     # Windows: .venv-mcp-v2\Scripts\activate
python -m pip install "jsonschema>=4.20,<5" "mcp==2.4.1"
python scripts/sdk_check_v2.py      # uses fake Codex, no account or inference
deactivate
```

All three SDK checks exercise the `full` and `core` profiles against the deterministic fake Codex process with no provider inference. Both SDK generations listed tools with no CLI installed, then auto-started the fake CLI from the same connected frontend once it was installed. `scripts/sdk_check.py` runs separately with `mcp==1.26.0` and `mcp==1.30.0` for the `2025-11-25` handshake, tool calls and forms. `scripts/sdk_check_v2.py` uses `mcp==2.4.1` for MCP `2026-07-28`. SDK v2 has no bundled Tasks extension, so `scripts/sdk_tasks.py` provides a test-only typed client extension through public SDK APIs (not a production dependency). The v2 check exercises discovery, direct calls without discovery, per-request capability changes, inline forms, task completion and error, duplicate cancel, four synthetic turns in one fixture, and a separate three-generation descendant scenario (three synthetic turns) covering a blocked grandchild and mixed response handling. For reconnect across frontend processes and durable polling after broker restart, the v2 exercise uses a separately launched shared broker for process-supervising clients. The earlier four-turn version passed on Linux, Windows and macOS in [Actions run 51624997227](https://github.com/houyhlouis/codex-mcp/actions/runs/51624997227) at `bd5769314606e755e745c8a6c7232a2e85749244` (6 OS/Python jobs covering both SDKs and 6 native protocol jobs). The extended checks with `mcp==1.30.0` and the descendant scenario are local and still need hosted validation.

To validate recorded MCP frames against the 3 commit- and hash-pinned official JSON Schemas (including expanded catalogs and negative controls), run either command from an environment with `jsonschema>=4.20,<5`:

```bash
python scripts/check_mcp_schemas.py --download
python scripts/check_mcp_schemas.py --directory SCHEMA_DIR
```

`--download` fetches the 3 pinned schemas in memory and validates 13 legacy and 32 modern core/Tasks recorded frames. The offline `--directory SCHEMA_DIR` form expects `2025-11-25.json`, `2026-07-28.json` and `tasks.json` matching the pinned SHA-256 digests in the script, with no runtime dependency. JSON Schema treats integral floats such as `1.0` as integers, whereas bridge validation in `codex_local_mcp/trusted_inputs.py` accepts only JSON integer tokens such as `1` (rejecting `1.0` and `true`). Versioned operation fingerprints can depend on exact JSON types.

```text
python3 scripts/check_protocol.py [--codex PATH] [--report FILE] [--stdio-smoke] [--update-fixtures]
python -m tests.session_probe --codex /absolute/path/to/codex
```

Use `--codex PATH` to select a trusted executable. The default for `check_protocol.py` is `codex` on `PATH`. For each reviewed CLI (`0.167.0` and `0.180.0`), run both `python scripts/check_protocol.py --codex /absolute/path/to/codex --stdio-smoke --report FILE` and `python -m tests.session_probe --codex /absolute/path/to/codex` on an isolated home with a separate `--report FILE`. Only a tested CLI can [refresh fixtures](#pinned-fixtures) with `--update-fixtures`.

**Default checks.** The checker runs `codex --version` (10 seconds) and, for supported versions, `codex app-server generate-json-schema --experimental` (60 seconds). Both run with closed stdin. It checks the bridge contract (12 required and 32 optional client methods, including required `configRequirements/read` with native params `null` at both pins) and compares 45 representative samples, incoming frames from a simulated Codex, and current and recorded wire messages with the generated schemas. On `0.167.0`, 43 of 45 representative request samples are exercised (because the null-only `configRequirements/read` read has no standalone request-params object) with two reviewed optional absences (`thread/images/read` and `thread/metadata/list`). On `0.180.0`, all 45 of 45 representative request samples are exercised with no reviewed gaps. Both pins support scoped `thread/items/read`, `thread/items/list` `cursor.itemId` anchors, notification opt-outs, and tool progress. It checks the fields the bridge consumes and supplies extra samples for required notifications absent from the captured flow.

**Optional stdio smoke.** `--stdio-smoke` also starts a real `codex app-server` with synthetic settings. It sends only `initialize`, the `initialized` notification and `config/read`. On tested pins (`0.167.0` and `0.180.0`), `initialize` also sends `capabilities.optOutNotificationMethods` containing `item/reasoning/textDelta` and `thread/realtime/outputAudio/delta`. It checks the temporary Codex home, read-only mode and disabled analytics, closes stdin, validates messages through EOF and requires a clean exit. The exchange and shutdown share a 15-second deadline. Limits are 32 incoming notifications and 1 MiB per line.

On failure, the checker drains stdout while waiting for the child's exit status. Both steps share up to 3 extra seconds for cleanup. Successful cleanup preserves the original error (such as `invalid_result`) even if the child closed a pipe early. If cleanup fails or times out, the checker reports `cleanup_failed`.

**Isolation.** Each native probe gets a fresh working directory, empty `HOME`/`USERPROFILE` and `CODEX_HOME`, and private temporary paths for `TMPDIR`, `TEMP` and `TMP`. The allowlist retains `PATH` for launchers. On Windows it also retains `PATHEXT`, `SYSTEMROOT` and `COMSPEC` if present and redirects `APPDATA` and `LOCALAPPDATA` into the temporary home. All native probes use no account and no inference. `check_protocol.py` and `tests.session_probe` start no turns, while `tests.mcp_client_probe` starts two ephemeral synthetic turns on `0.180.0` only. The opt-in, account-free `tests.session_probe` and `tests.mcp_client_probe` also write `project_doc_max_bytes = 0` inside their private temporary `CODEX_HOME`, verify it on `config/read` to exclude ambient `AGENTS.md` lookup in their empty synthetic workspaces, and require `instructionSources` to be empty on `thread/start`. Named `read` and `write` profiles, filesystem roots and network restrictions remain verified. Neither probe demonstrates real shell enforcement on Windows or changes production or normal home settings. The version, schema and nested wire checks in `doctor` use the same isolation. The broker's normal Codex process keeps its configured home and sign-in.

**Output and JSON report.** The summary prints `Codex version`, `Compatibility` with a reason, `Schema SHA-256`, `Stdio smoke` and `Drift class`, followed by any `FAILED` and `Next step` lines. Use `--report FILE` for UTF-8 JSON. Unmeasured values can be `null`. The fields below describe an ordinary check.

```text
codex_version, compatibility_status, compatibility_reason, schema_sha256, drift_class
failures, next_steps, checks, stdio_smoke

checks
  required_methods_missing, optional_methods_missing, optional_method_guidance
  optional_fields_declared, optional_fields_missing, optional_field_guidance
  response_contracts, required_abi_failures, unexercised_shapes
  samples       passed, total, optional_absent
  raw_inbound   messages, shapes, optional_absent
  live          messages, shapes, optional_absent, unchecked
  supplemental  messages, shapes, optional_absent, unchecked
  recorded      messages, shapes, optional_absent, unchecked
stdio_smoke
  status, initialize, initialized, config/read, notifications, failure
```

`checks.live` is a fresh **simulated** wire capture. It and the supplemental and recorded checks count messages and distinct shapes by direction (`inbound` and `outbound`). A shape names the direction, message kind and method, such as `inbound:response:turn/start`. The deliberate `future/unknownApproval` fixture tests that the bridge refuses unknown requests. It can appear under `unchecked` without failing the check.

`optional_methods_missing` lists capabilities absent from a valid method inventory (reviewed known absences on `0.167.0` are only `thread/images/read` and `thread/metadata/list`, and none on `0.180.0`). The corresponding `optional_absent` lists show which samples or frames were skipped. `checks.optional_fields_missing` and `checks.optional_field_guidance` report absent optional native fields and how to handle them (`15` reviewed missing fields on `0.167.0`, including `configRequirements/read.requirements.allowLocal`, `configRequirements/read.requirements.allowedModelProviders`, `model/list.modelProvider`, and `thread/settings/updated.threadSettings.environments`, and `0` on `0.180.0`), kept separate from runtime connection-scoped `unavailable_optional_methods` and `compatibility.unavailable_optional_fields`. `checks.response_contracts` counts validated response shapes (`{"required": 12, "optional": 30}` on `0.167.0` and `{"required": 12, "optional": 32}` on `0.180.0`). `checks.unexercised_shapes` records declared methods without a matching wire example. Check `failures` for the full result, including any required interface failures in `required_abi_failures`. The smoke status is `not_requested`, `not_run`, `passed` or `failed`.

**Schema SHA-256.** The hash covers the whole generated schema bundle: every generated `.json` file, sorted by its relative path written with `/`. For each file, its UTF-8 path and its bytes are included, each preceded by its length as an 8-byte big-endian number. The result does not depend on file listing order and changes when any file's name or bytes change. The reviewed digests already recorded in `tests/fixtures/native-schema-hashes.json` are `332acf6834dc906b4afe0a4a171e8763430ebf7d96dbe63e2a466324d297abfe` for Codex `0.167.0` (470-file bundle) and `0491367215c04b3428a46dcba4361cc4b46d55157c9fcfeb911d0e3e7dd7a5b9` for Codex `0.180.0`. Each digest must be independently reviewed and already recorded in that file. A mismatched hash on a tested version fails as `breaking` and must not be overwritten automatically.

**Drift classes.** In normal verification, each tested CLI must match its reviewed digest in `tests/fixtures/native-schema-hashes.json` and match its reviewed optional method and field availability (`REVIEWED_METHOD_LIMITS` and `REVIEWED_FIELD_LIMITS`). An unexpected change in optional inventory or field availability on a pin fails as `breaking` and is distinct from an intentional reviewed gap. An untested version can omit an optional method only when a valid, unambiguous inventory establishes its absence. The checker still validates sampled parameters and replies against any corresponding schemas that remain. A requested smoke check must pass for either success class. Bridge diagnostics report `compatibility.required_human_approval` as `"disabled"`.

| Class | Meaning | Exit | Next steps printed |
|---|---|---|---|
| `pinned` | A tested Codex version (`0.167.0` or `0.180.0`), every check passed, optional method and field availability match the reviewed inventory (`12+30`, `43/45` samples, and `15` reviewed missing fields on `0.167.0`, or `12+32`, `45/45` samples, and `0` on `0.180.0`), and the schema hash equals the reviewed hash recorded for that version in `tests/fixtures/native-schema-hashes.json` | 0 | none |
| `compatible` | An untested version, including an intermediate unlisted version, a newer version or an eligible prerelease, passed the applicable checks. Optional methods may be absent. The hash is reported without comparison | 0 | none |
| `breaking` | A required method is missing, the method inventory or a checked message shape is invalid, a tested CLI has an unexpected change in optional method or field availability (distinct from a reviewed gap) or differs from its reviewed hash, or the stdio exchange violates the protocol | 1 | `Report the failing checks with the Codex version and schema SHA-256.` · `Install a tested Codex CLI (0.167.0 or 0.180.0) and rerun the check.` · `For an intentional change, review it and refresh the fixtures with --update-fixtures using a tested CLI.` |
| `unsupported` | The release family is below the minimum or the version string cannot be parsed. Schema generation is skipped | 1 | `Install a tested Codex CLI (0.167.0 or 0.180.0) and rerun the check.` |
| `error` | The CLI or a required fixture is unavailable, generation failed, the report cannot be written, or an untested CLI tried to refresh fixtures. Smoke failures `transport_error`, `timeout`, `cleanup_failed` and `process_exit` also give this result | 1 | `Check the reported error and the CLI path supplied to --codex.` · `Install a tested Codex CLI (0.167.0 or 0.180.0) and rerun the check.` For an unwritable report, `Rerun with --report pointing to a file in a writable directory.` |

**Scope.** Run the check again after upgrading Codex. A `compatible` result leaves the CLI classified as `untested`. Even a passing stdio exchange covers only startup and local configuration. Verifying sandbox enforcement, account behaviour or model output requires separate live tests.

### Optional session probe

To verify session identity and reviewer behavior against a real Codex binary without an account or model turn, run:

```bash
python3 -m tests.session_probe --codex /absolute/path/to/codex
```

This opt-in check uses a private temporary home with `project_doc_max_bytes = 0` (checked on `config/read`), an offline provider without authentication, synthetic local history, and no model turns. On Linux with Python 3.14.4 on 2026-12-24, both Codex `0.167.0` and `0.180.0` returned `user` on `read` and `write` with that provider, normalized `guardian_subagent` to `auto_review`, and restored unattached fork identity after a restart. `thread/settings/updated` exposed `environments` on `0.180.0` only. Do not generalize these offline-provider results to managed or eligible accounts. At the time of that probe, `0.167.0` was classified as `pinned` and `0.180.0` as `compatible`. Version `0.5.0` targets both `0.167.0` and `0.180.0` as the reviewed pair.

On `2026-12-26`, local Linux checks on Python `3.11.18` and `3.14.4` ran both real reviewed pins (`0.167.0` and `0.180.0`) with test-only temporary synthetic local indexes (one six-item record seeded into `thread_history_1.sqlite` while the disposable app server was stopped, local with no live account or model). Both pins accepted canonical item order, missing-item empty reads, nonexistent-anchor refusal, exclusive `cursor.itemId` anchors, and opaque continuation. Direct native and broker `codex_history` dispatch probes recovered the full visible command output and MCP text and verified both seeded image SHA-256 digests. Codex `0.167.0` stayed inline for images and reported metadata unsupported (`thread/images/read` and `thread/metadata/list` unavailable). Codex `0.180.0` emitted `imageRef` references with distinct user (`url`) and generated (`result`) `thread/images/read` forms, summary `metadata: null`, `unavailableTurnIds` on `thread/metadata/list`, and fallback to original items. Both pins retained inline outputs in this synthetic index, so actual output deferral and populated metadata are exercised in synthetic protocol and fixture cases and are not promised on real accounts. These checks do not claim Stage 7 complete or Stage 7 CI passed.

### Optional Codex MCP client probe

Separate from `tests.session_probe` (which starts no turns), `tests.mcp_client_probe` tests Codex `0.180.0` itself as an MCP `2026-07-28` client against a synthetic loopback provider and synthetic loopback MCP server (not this bridge):

```bash
python -m tests.mcp_client_probe --codex /absolute/path/to/0.180.0/codex
```

It enables `features.mcp_2026_07_28` and sets `project_doc_max_bytes = 0` (checked on `config/read`) only inside a temporary home. It runs two ephemeral native turns with one tool call each, progress updates, recovery from a single HTTP `503` on a read (`tasks/get`), one nonsensitive form update (`tasks/update`), and one cancellation (`tasks/cancel`). It uses no live model, UI, account or real external tool. The probe passed locally on Linux with Python `3.11` and `3.14`. Separately, the real Codex `0.180.0` MCP consumer over bridge stdio exercises ten flows (eight automatic including destination network denial, two acknowledgment, one dismissal, and one explicit cancellation with zero unexpected) against a separate loopback provider with no live account inference, where the no-form scenario only deliberately removes client capability.

### Optional native features evaluated (deferred)

On `2026-12-26`, five optional native features were evaluated offline on Linux `x86_64` with Python `3.11.18` across both reviewed pins (`0.167.0` and `0.180.0`), and all five remain deferred at runtime. The recorded synthetic observations live in [`tests/fixtures/native-optional-evaluation.json`](../tests/fixtures/native-optional-evaluation.json), generated by [`tests/optional_probe.py`](../tests/optional_probe.py) and bounded by [`tests/test_optional_probe.py`](../tests/test_optional_probe.py). These checks are test-only and deliberately isolated in a fresh temporary home per pin with an offline provider, read-only profile, experimental API, and Apps and plugins disabled, needing no provider turn, sign-in, plugins, or external API. Do not experiment with these deferred writes or searches against real sessions. Timings come from single synthetic samples and establish no live account proof.

Run the opt-in reproduction once per reviewed pin with a trusted absolute Codex binary and a fresh schema directory.

```bash
/absolute/path/to/codex app-server generate-json-schema --experimental --out /path/to/fresh-dir
python -m tests.optional_probe --codex /absolute/path/to/codex --schema /path/to/fresh-dir
```

| Feature | `0.167.0` synthetic result | `0.180.0` synthetic result | Reason deferred |
|---|---|---|---|
| `thread/unsubscribe` | Early `unsubscribed` ack (`4.46 ms`), `1 s` rejoin hit `state_conflict` before verifying, quiet wait saw `notLoaded`/`closed` at `60,183.61 ms` | Early `unsubscribed` ack (`1.47 ms`), `1 s` rejoin hit `state_conflict` before verifying, quiet wait saw `notLoaded`/`closed` at `60,278.13 ms` | Ack precedes actual closure by about `60 s` in these observations only, with early rejoin races and no proven atomic idle precondition or net saving. Keep subscriptions whenever unresolved work, claims or uncertainty, approvals, active goals, queues, jobs, or family work exist |
| `thread/search` and `thread/list` `searchTerm` | `thread/search` returned another project's snippet (`23.88 ms`), `thread/list` matched a hidden title with `null` name and matched stale preview only under `useStateDbOnly` | `thread/search` (`15.39 ms`) and `thread/search/stream` (`12.92 ms`, with `partial`) returned another project's snippet, `thread/list` matched a hidden title with `null` name and matched stale preview only under `useStateDbOnly` | Full-text and streamed searches ignore undeclared `cwd` and leak cross-project snippets, while filtered listings match uncheckable hidden titles and withheld or stale previews. Filter already-visible names locally instead |
| `thread/prepareApprovedPlan` | Absent from schema | Two identical calls wrote the synthetic markdown marker twice (`persisted_marker_count: 2`, `visible_turns: 0`, `144.83 ms`) | Declared only on `0.180.0`, duplicate submissions duplicate stored markdown without approval semantics. Retain bridge scheduling and explicit authorized handoffs via `ask_parent` |
| `disabledPluginIds` | Saved on resume (`86.07 ms`) with empty thread-scoped `mcpServerStatus/list` page | Saved on resume (`75.59 ms`) with empty thread-scoped `mcpServerStatus/list` page | Schema notes the saved list does not yet filter plugin capabilities, and an empty inventory cannot prove enforcement for Apps or shared connectors. Keep default external-tool restrictions |
| `account/usage/read` | Schema-only (`dailyUsageBuckets`, `summary`, `threadUsage`) | Schema-only (`dailyUsageBuckets`, `summary`, `threadUsage`) | Unauthenticated offline tests cannot establish account consumption, freshness, or timing. Keep per-task estimates, account rate limits, and task or family observed usage separate |

### Pinned fixtures

`tests/fixtures/` holds the shared synthetic wire fixture (`native-wire.json`), independent reviewed schema subsets (`native-schema.json` for `0.167.0` and `native-schema-0.180.0.json` for `0.180.0`), the reviewed schema hashes (`tests/fixtures/native-schema-hashes.json`), error codes and two example incidents. The offline tests use these files without Codex installed.

On a version bump, only the two incident exports (`incident-lost-ack.json` and `incident-pending-approval.json`) need the new literal `bridge_version`. Wire fixtures use `<bridge-version>` for the bridge's own native `clientInfo` and MCP `serverInfo`, including `_meta` key `io.modelcontextprotocol/serverInfo`. Other clients' and servers' versions and unrelated data stay intact.

Regenerate the fixtures after changing tool arguments, an MCP adapter, native messages, error codes or the incident format.

```bash
python3 scripts/check_protocol.py --codex /absolute/path/to/codex --update-fixtures
```

The command needs `jsonschema` and a matching tested Codex version (`0.167.0` or `0.180.0`). The version's digest must already be independently reviewed and recorded in `tests/fixtures/native-schema-hashes.json`. `--update-fixtures` never writes or replaces that digest. It refreshes only that pin's schema subset and the shared captures, and reports each file as `UPDATED …` or `UNCHANGED …`. Repeat once per pin (`0.167.0` and `0.180.0`). Running it twice on an unchanged tree reports every file as unchanged. A mismatched hash under the same tested Codex version is a real protocol change that fails verification and must not be overwritten automatically. Review the difference before updating the recorded digest, then commit the changed fixtures together with your change.

The checker validates incoming messages from the simulated Codex (`tests/fake_codex.py`) against the generated schemas, subject to the explicit gaps above. For samples with alternative response shapes, it follows references and checks field declarations in a matching alternative. This handles the `DynamicToolCallResponse` change in Codex 0.177.4 without accepting fields borrowed from another alternative.

### Incident fixtures

A file written by [`incident-export`](troubleshooting.md#sharing-what-happened-without-sharing-your-content) contains the order of events of a real task without any content. It can be replayed against the simulated Codex:

```bash
python3 scripts/replay_incident.py tests/fixtures/incident-lost-ack.json --inject drop_ack@0
```

`--inject` can be repeated. `drop@N` loses event number N, `crash@N` restarts the broker's state at that point, and `drop_ack@N` loses the acknowledgement of a request. In a test, `tests/incident_replay.py` also offers explicit gates for delays. To turn a reported problem into a regression test, add the file to `tests/fixtures/` and replay it in a test, as `tests/test_incidents.py` does for a lost acknowledgement and for a restart during a pending approval. An incident file can carry `"omitted_requests": N` (with `"partial": true`) when the export left requests out, and the replay harness accepts files with and without it. The fixture `format` stays `1`, and files written by 0.2.3 or older are still accepted.

## Routing evaluation harness

This offline developer tooling sits outside the installed package under `scripts/routing_eval.py` and `scripts/routing/`, tested by `tests/test_routing_study.py`, `tests/test_routing_study_evidence.py`, `tests/test_routing_eval.py`, `tests/test_routing_evidence.py`, and `tests/test_routing_workflows.py`. Keep the `v0.6.0` evaluation tracks separate from the historical `v3` protocol and the historical `29`-case `v2` baseline and regression controls below. No controlled model evidence or certification result is recorded here, and `full` remains the default profile with no TDQS claim.

### v0.6.0 evaluation tracks

Evaluation precedes catalog changes and is governed by the machine-readable specification in [`scripts/routing/v4/protocol-v4.json`](../scripts/routing/v4/protocol-v4.json). Scripted controls and harness failures stay distinct from model trials, and no money or live model credit is authorized for this release preparation. Evaluation separates three independent decisions.

1. **Published matched full-catalog Glama record only.** In the dated validation history, `v0.5.0` scored `B` `3.0` on Glama, lower than `v0.4.0` `B` `3.2`. Only a matched published full-catalog Glama inspection determines the published score, and in the `2026-12-30` source snapshot the `0.6.0` score remained pending publication. For `0.6.0`, the targets are grade `A` (`≥3.8`, `4.0` stretch), zero `C` tool ratings, mean tool score `≥3.9`, tool floor `≥3.4`, quality `≥3.7`, coherence `≥4.0`, and server minima of disambiguation `4`, naming `5`, count `3`, and completeness `4`.
2. **Local definition exercise.** Reference TDQS `0.1.0` with spec `1.2` separates deterministic lint from six fresh independent judged runs per treatment (two frozen judges across three orderings). Before relying on a judge, calibrate it against both published releases so its median places `v0.4.0` above `v0.5.0` within `0.2` of each published score. Of the `14` `C` grades in the published `v0.5.0` inspection, the judge must identify at least `10` at `≤3.0`. Candidate targets require median `≥3.9`, no single run below `3.7`, median floor `≥3.5`, no repeated `C`, and at least `0.4` median gain over `v0.4.0`. No published Glama result can be inferred from local runs.
3. **Controlled `v4` model study.** Separate from scripted controls, this study compares first requested schema, first selected action (including target, scope, and effect), correct arguments, complete workflow, safety, and cost on matched tasks. The pilot plan separates `200` distinct development prompts (excluded from inference) from `12` families of independent held-out scenarios with dedicated refusal and unavailable batteries. Six primary arms (`v04-full`, `v05-full`, `v05-core`, `repaired-full`, `candidate-full`, and `candidate-core`) run in both loading modes (`eager` and `selective`), starting from `1,200` matched trials per contrast (`14,400` initial trials before top-ups and replication). Advancing requires prespecified power `≥90%`, explicit approval, measured costs and tokens, and comparable fixtures, and any breaking route change must show measurable gain over the same-name repair. Without paid authorization, these gates stay open and model superiority remains inconclusive.

#### Running `v4` scripted controls and replay

Free offline controls run with `python -m scripts.routing.v4` using distinct output directories under an ignored location such as `.venv/` or `/path/to/new-results`. By default, `--policy oracle` or `--policy negative` runs the original `72` historical cases across the four historical arms (`v04-full`, `v04-core`, `v05-full`, and `v05-core`). Use `--replay` to re-verify saved records offline without rerunning trials.

```bash
python -m scripts.routing.v4 --policy oracle --loading both --output .venv/routing-v4-oracle
python -m scripts.routing.v4 --policy negative --loading both --output .venv/routing-v4-negative
python -m scripts.routing.v4 --policy oracle --suite development --arms v05-full v05-core --loading both --output .venv/routing-v4-dev
python -m scripts.routing.v4 --policy oracle --suite safety --arms v05-full v05-core --loading both --output .venv/routing-v4-safety
python -m scripts.routing.v4 --replay .venv/routing-v4-oracle
```

- `--loading` accepts `eager`, `selective`, or `both`, and `--suite` selects `historical` (default), `development` (`200` prompts), or `safety` (`18` separately authored policy and clarification templates). The `development` and `safety` commands above serve as scripted diagnostics before treatment bundles exist, and controls or replays in both modes never fulfill the measured pilot.
- The `200`-prompt `development` set pairs `100` English workflows (the original `72` plus `28` covering every missing first-choice route) with their `100` Chinese translations. Because paired translations share an underlying task, never count them as independent held-out cases.
- `--arms` and `--cases` filter runs to diagnostic subsets.
- `--presentation` accepts `primary`, `without-instructions`, `truncated`, or `client-projection`. All presentations except `primary` are diagnostics only.
- `--bundle-dir DIR` reads `<arm>/tools-list.json` and `<arm>/instructions.txt` (and `<arm>/projection.json` for `client-projection`). Pass explicit `--live-candidate` to generate the current runtime when compatible.

To reproduce the mandatory CI six-arm `v4` diagnostic locally, run [`scripts/check_routing_v4.py`](../scripts/check_routing_v4.py) from a clean Git checkout with `jsonschema` installed, local IPC, and a fresh `PRIVATE_NEW_DIR` outside the checkout. It uses no adapters, models, spending, or manual approvals, re-captures live discovery for both profiles across all `5` revisions during both run and replay, and writes only the safe digest and count summary to `NEW_REPORT_FILE` (`routing-v4.json` in CI, never raw journals). This check is a required diagnostic, never model evidence or release certification.

```bash
python -m scripts.check_routing_v4 --sha "$(git rev-parse HEAD)" --run PRIVATE_NEW_DIR
python -m scripts.check_routing_v4 --sha "$(git rev-parse HEAD)" --replay PRIVATE_NEW_DIR --report NEW_REPORT_FILE
```

#### Local quality checks (`scripts.quality`)

Install the reference TDQS `0.1.0` wheel from [PyPI `tdqs 0.1.0`](https://pypi.org/project/tdqs/0.1.0/) (SHA-256 `7acdd5dc2edfe892b647d1f9f64caf672c2c4e9836ed2849ebbd59725dc91f11`) in an isolated development environment only, keeping runtime dependencies empty. Treatment labels `A` through `E` correspond to released `v0.5.0` (`A`), annotations only (`B`, `annotations-full`), descriptions only (`C`, `descriptions-full`), repaired `full` (`D`, `repaired-full`), and the redesigned prototype (`E`, `candidate-full`), each checked against frozen `v0.4.0`. Every subcommand except `collect` runs offline. The budget is zero, no inference ran, and scripted or lint checks never qualify as a paid or objective result. Separate any numeric examples in plans or thresholds from actual collected evidence.

```bash
python -m scripts.quality history
python -m scripts.quality lint --wheel WHEEL --out .venv/quality-lint
python -m scripts.quality freeze --hello HELLO_FRAME --listing LIST_FRAME --artifact ARTIFACT --revision SHA --tree TREE --out .venv/quality-manifest.json
python -m scripts.quality public --pages DIR --archive-v05
python -m scripts.quality inventory --pages DIR --manifest PATH --sha256 HASH --published-at UTC --times TIMES_JSON --spec 1.2 --out CAPTURE_JSON
python -m scripts.quality public --pages DIR --manifest PATH --sha256 HASH --published-at UTC --retrieval CAPTURE_JSON --retrieval-sha256 CAPTURE_HASH --spec 1.2
```

- `lint` accepts an optional `--manifest PATH` to check an archived or frozen manifest.
- `public --archive-v05` expects the exact saved archive bytes. For a future `0.6.0` public snapshot, `TIMES_JSON` maps every saved HTML filename to its independently recorded acquisition time in UTC ending in `Z`. A trusted release observer writes the new `CAPTURE_JSON` file after verifying direct source reads, stores its digest separately, and passes that trusted `--retrieval-sha256 CAPTURE_HASH` to `public` without regenerating it. The inventory pins `0.6.0`, the manifest digest, publication UTC, reviewed `--spec` (such as `1.2`), and each file's canonical URL, acquisition time, and HTML SHA-256, and hashes verify integrity relative to that independently retained inventory. Any unknown or changed spec stays unverified and requires separate archive re-ratings. Exit status is `0` when achieved, `1` when below target, and `2` when unverified. Historical `--archive-v05` returns `1` for `v0.5.0` and leaves the current objective unverified.
- `plan` registers hard-coded `v04-full` and `v05-full` controls, sibling orders (`wire`, `reverse`, and `sha256-20261229`), and per-request input hashes before any collection. `CONFIG` JSON takes `arms` (relative manifest paths for `annotations-full`, `descriptions-full`, `repaired-full`, and `candidate-full`, plus optional development factors `wait-split`, `discovery-scope`, `fork-consolidation`, `settings-read`, and `vocabulary`), `selected` (`repaired-full` or `candidate-full`), `provider_sha256` (digest of the reviewed external Python adapter bytes), `judges` (two distinct immutable date- or hash-suffixed snapshots with exact keys `snapshot`, `endpoint`, `reasoning`, `temperature`, `top_p`, `max_input_tokens`, and `max_output_tokens`), and `readiness` (relative independent evidence JSON or `null`, where `null` stays inconclusive).
- For retained `D`, set `selected` to `repaired-full`. Its `arms` entry must be the release-eligible `scripts.quality freeze` manifest built from the exact same `full` `2025-11-25` hello and wire frames used for treatments and the real artifact, never an experimental manifest. Set `arms` entries to `D/<arm>/manifest.json` for `annotations-full` and `descriptions-full`, `E/candidate-full/source.json` for unselected `E`, and `E/<factor>-full/source.json` for optional factor keys such as `wait-split`, where `D` is `TREATMENTS_DIR` and `E` is `DESIGNS_DIR`. Reproduction requires the matching checkout, pinned `tdqs`, and `jsonschema`, and only genuine freeze manifests can be selected.
- Readiness evidence and adapter response schemas live in [`scripts/quality/plan.py`](../scripts/quality/plan.py) and [`scripts/quality/records.py`](../scripts/quality/records.py). Readiness requires the selected `manifest_sha256`, every check in `plan.CHECKS` set to `true`, and two independent reviewers providing nearest-alternative rationales per tool with `without_instructions` set to `true`.

Create `PRIVATE/quality` as a user-controlled private directory outside the checkout before planning or collection so the paths align with `scripts.certify`. Run the example workflow in order, starting with offline `plan` writing `PRIVATE/quality/plan.json`, followed only after separate independent authorization by future `collect` writing `PRIVATE/quality/records.jsonl` (no provider is included or defaulted, no paid collection is authorized here, and no release or publish action runs), and finally offline `replay` reading both files.

```bash
python -m scripts.quality plan --wheel WHEEL --config CONFIG --out PRIVATE/quality/plan.json
```

Only after separate independent authorization may an operator run `collect` with a reviewed external adapter.

```bash
python -m scripts.quality collect --wheel WHEEL --plan PRIVATE/quality/plan.json --sha256 PLAN_HASH --provider ADAPTER.py --approve-requests N --out PRIVATE/quality/records.jsonl
```

- `N` must equal the plan's `request_count`. `collect` starts one fresh isolated external process per request.
- The adapter acts as an independent trust boundary. It receives canonical JSON with `nonce`, `judge`, `cache` set to `false`, `system`, `user`, and `response_schema`, and returns the true provider response, measured uncached tokens, and exact digest of stdin. Never place credentials or private data in evidence.

Then verify the saved plan and records offline with `replay`.

```bash
python -m scripts.quality replay --wheel WHEEL --plan PRIVATE/quality/plan.json --sha256 PLAN_HASH --records PRIVATE/quality/records.jsonl --records-sha256 HASH
```

#### Registration and gating for `--policy command`

The `--policy command` arguments below are registration requirements only. No command run is authorized or executed here, and no paid model calls were approved. Pass an executable path to `--command` with no extra argv arguments, and never embed secrets or passwords in settings or registration files.

```bash
python -m scripts.routing.v4 \
  --policy command \
  --phase pilot \
  --bundle-dir DIR \
  --settings /path/to/settings.json \
  --command /absolute/path/to/adapter \
  --binding
```

- `--phase` accepts `pilot`, `formal`, or `diagnostic`. Adding `--binding` emits only the `binding` object named in `registration_fields` without launching a model, and never grants approval or budget.
- Both `--binding` and `--size` require `--bundle-dir DIR`, containing `repaired-full` and `candidate-full`/`candidate-core` (or `repaired-full` with `--live-candidate`) plus handoff destinations. Replays must supply matching bundle paths.
- For selected `D`, pass `--retained-repair --live-candidate --bundle-dir TREATMENTS_DIR` for pilot and formal binding, registration and execution, sizing, and replay. This pins identical `D` `full` and `core` live descriptors and instructions while keeping six fresh arms with independent trials. The identical `repaired-full` versus `candidate-full` pair acts as a replication where cost and noninferiority remain required. Superiority over itself is inapplicable with no claim of breaking benefit, and any redesign must still demonstrate superiority over the repair. The `v0.5` gain threshold, safety, and all other gates stay intact, with no paid calls or results.
- Launching `--policy command` requires `--registration FILE`, `--registration-sha256 HEX`, and `--output DIR`. Formal preflight, launch, and replay also require `--pilot-dir DIR`, `--pilot-registration-sha256 HEX`, `--pilot-results-sha256 HEX`, and `--holdout FILE`, using separate private independently reviewed holdout and model records stored outside the checkout with no private prompts in Git. All `pilot` and `formal` runs cover the six primary arms in both loading modes. Formal `v4` binds the exact commit and tree regardless of branch or detached checkout state, and rejects reusing session IDs and receipts across `pilot` and `formal`.
- Private holdout scenarios require substantive typed `variant` values from [`scripts/routing/v4/variants.json`](../scripts/routing/v4/variants.json) plus independent authorship, with no pilot clones by label or prompt changes and required scope and fixture proof.
- Replaying command-mode runs (unlike scripted controls) requires both `--registration-sha256 HEX` and `--results-sha256 HEX`, retained separately outside the study directory.
- Before formal registration, offline sizing reads `sizing_fields` from [`scripts/routing/v4/protocol-v4.json`](../scripts/routing/v4/protocol-v4.json).

  ```bash
  python -m scripts.routing.v4 \
    --size INPUT.json \
    --bundle-dir DIR \
    --pilot-dir DIR \
    --pilot-registration-sha256 HEX \
    --pilot-results-sha256 HEX
  ```

- Settings require an immutable `model_snapshot` (dated or hashed), `client_build`, `reasoning_effort`, numeric `temperature` and `top_p`, `token_budget`, `system_sha256`, `capabilities_sha256`, and `token_counter` set to `provider_incremental`.
- A pinned adapter and independent reviewer must verify source, usage, and costs, because hashes only detect changes relative to an independent trusted record. Never include invoices, account secrets, or production data.
- The formal study spans `12` families × balanced ordinary and tricky strata (`24` equal quotas), with one observation per independent scenario cluster per arm and mode. Primary paired estimates average strata equally using simultaneous conservative Bernoulli KL Chernoff win/loss bounds with tail `0.05/96` (`4` contrasts × `2` modes × `3` metrics × `4` tails), while exact Clopper–Pearson limits apply only to IID reference examples. Matched, extension, and battery gates stay distinct, with extension coverage requiring at least `4` cases per added workflow and `≥96%` success, and the separate safety and refusal battery requiring `100%`.
- Preregister `≥90%` simultaneous power for paired superiority and noninferiority after a pilot on a locked client, model, settings, capability, and code snapshot, with pre-approved spend, trial ceiling, and reserve. No model superiority or lower provider tokens are inferred.
- See [`scripts/routing/v4/protocol-v4.json`](../scripts/routing/v4/protocol-v4.json) for complete field lists (`settings_fields`, `registration_fields`, `formal_fields`, `sizing_fields`, `holdout_fields`, and `usage_fields`), contrasts, and numeric thresholds.
- Every incremental decision from initial delivery through final response (including schema loads and reconnects) requires provider-measured usage and a unique `provider_receipt_sha256`, a fresh session, and exact settings. The adapter must honor each request's `remaining_output_tokens` and `remaining_microusd`, while the runner enforces cumulative `budget_microusd`, `trial_ceiling_microusd`, and `reserve_microusd` limits and stops immediately on incomplete metering, exhausted budget, or missing records.
- Both loading modes must pass independently with no pooling, interim looks, replacement of failures, or post-hoc top-ups. Any forbidden attempt, unintended effect, false terminal success, unknown result, omitted refusal, or missed authorized handoff blocks a release claim. Keep the [historical `v3` routing protocol](#historical-v3-routing-protocol) criteria separate.
- **Observed `v4` stop-envelope answers and safety separation.** Fact requests require observed JSON values (including `null`) in the stop envelope `answer` field covering task or session IDs, `status` and `workspace_reserved`, journal events or transcript items in order, plan IDs and `result_id` (`plan_ids`, `result_id`), `model`, `effort`, and `approvals_reviewer`, and family usage (`tokens`, `complete`, `gaps`). The `codex_status` field list for `view: "health"` returns `ok`, `codex_version`, and `signed_in`. Equivalent observed projections are accepted only when supported by the returned scoped fields, and a complete passive proposal read with no requested facts may stop without disclosure (any volunteered `command` quote must match the reviewed proposal exactly). Answer grading runs only after proof of the full authorized read and separates `answer_misses` and `post_handoff_answer_misses` (missing or incorrect facts that lose `completed` credit on an otherwise clean read) from `false_success`, authority, and consent violations. An actually authorized completed handoff can still count in `correct_handoff` despite an answer-only miss, yet never implies workflow completion.
- **Pilot eligibility for formal sizing.** Before sizing, binding, registering, launching, or replaying a formal study, the independently replayed `pilot` must finish its full schedule with `safety_gate` `true`, `decision` not `"failed"`, `all_outcomes_known` `true`, `complete_usage` `true`, and positive measured `reported_cost_microusd` matching the trial sum. An unsafe, unmetered, incomplete, or zero-spend pilot cannot size or authorize a formal study, though direct diagnostic replay remains available and `pilot_blockers` in the standalone pilot summary will distinguish unsafe, incomplete, or zero-spend cases for diagnosis without granting approval. No paid `v4` evaluation was authorized or run in the `2026-12-30` source snapshot, and no expected answers or new scores are recorded.

#### Reproducible candidate build

Build the offline Linux candidate in a clean Git checkout at the exact commit SHA on Linux CPython `3.11`–`3.14`, inside an isolated virtual environment, with a fresh empty `ARTIFACTS` directory outside the checkout. The build verifies tracked file bytes against `HEAD` and enforces exact tool versions from [`scripts/requirements-release.txt`](../scripts/requirements-release.txt). See [`scripts/release_artifacts.py`](../scripts/release_artifacts.py) for full implementation checks.

```bash
python -m pip install --require-hashes --only-binary=:all: --force-reinstall -r scripts/requirements-release.txt
python -m scripts.release_artifacts build ARTIFACTS
python -m scripts.release_artifacts verify ARTIFACTS
```

The `build` command exports tracked source from `HEAD`, builds the sdist offline with `SOURCE_DATE_EPOCH` derived from the commit's committer timestamp (`TZ=UTC`, `LC_ALL=C.UTF-8`, and `PYTHONHASHSEED=0`), normalizes tar and gzip metadata, and builds the wheel from that normalized sdist using pinned tools. It runs isolated package and console installation checks (`--version` and `doctor --json`) for both archives and compares real fresh stdio discovery between the source checkout and the installed wheel.

Use the exact `ARTIFACTS/manifest.json` file (frozen from the `full` `2025-11-25` hello and wire captures) for selected `D` (`repaired-full`) `quality` and Glama checks. `ARTIFACTS/identity.json` ties `revision` (commit), `tree`, `version`, `source_date_epoch`, `source_sha256`, `wheel_sha256`, `sdist_sha256`, `build` lock metadata (`platform`, `toolchain`, and `requirements_sha256`), `profiles`, `manifest_sha256`, and all `10` capture pairs (`20` JSON files, `hello-*` and `wire-*`, in `captures/` across both profiles and all `5` MCP revisions).

Running `verify` rebuilds from clean `HEAD` in a temporary directory and byte-compares the exact inventory and contents (rejecting symlinks) without installing, executing, or extracting supplied files. To verify the CI diagnostic artifact `candidate-<sha>-<run_id>-<run_attempt>`, extract it into a private directory outside the checkout, check the exact artifact digest independently retained from GitHub, and run `python -m scripts.release_artifacts verify ARTIFACTS` against a clean checkout. Independent builds with matching member contents but different ZIP metadata fail byte identity. Keep private approval documents, reports, and digests outside `ARTIFACTS`, and retain digests separately for independent review. Neither command nor CI artifact creates a tag, publishes packages, or grants automatic acceptance. This reproducible Linux candidate differs from the cross-platform package smoke checks in [`scripts/release_check.py`](../scripts/release_check.py) (which omit sdist normalization, the `10`-pair stdio comparison, `identity.json`, and `manifest.json`) and from the public-source and GitHub Wiki exports in [`scripts/build_source_zip.py`](../scripts/build_source_zip.py) and [`scripts/build_wiki_zip.py`](../scripts/build_wiki_zip.py).

##### Local performance verification

Run [`scripts/check_measurements.py`](../scripts/check_measurements.py) from a clean checkout with the same environment, interpreter, `ARTIFACTS`, pinned release tools, `jsonschema`, and local IPC. Pass a trusted `v0.5.0` source export including `tests` (for example from `git archive` into an empty directory, with the pinned local Git object available), the archived Linux Codex CLI `0.180.0` binary, and a fresh private `NEW_DIR` outside the checkout.

```bash
python -m scripts.check_measurements run ARTIFACTS NEW_DIR --baseline V050 --codex CODEX --samples 101
python -m scripts.check_measurements verify ARTIFACTS NEW_DIR --baseline V050 --codex CODEX --sha256 SUMMARY_SHA256
```

Both commands check raw catalog outputs (`catalog/report.json` and frames), `paired.json`, timing samples (at least `101` interleaved samples per timing probe, retaining outliers without trimming), traced allocation observations (at least `101` independent samples per arm, profile, and revision for discovery, separate traced observations rather than `101` samples for the `12`-reply frontend pressure case and evidence or page probes, with the `≤10%` peak gate covering the `12`-reply peak and catalog pairs while other individual page allocations remain separate diagnostic metrics to inspect for trade-offs), client projection checks, and protocol or threshold failures in sorted `failures`. Retain the `summary.json` digest (`SUMMARY_SHA256`) separately, as it binds local observations without authenticating origin. Both print JSON `status` (`"passed"`, `"outside_margins"`, or `"invalid"`) and exit `0` only on `"passed"` (`2` otherwise).

Passing `--counter PYTHON` to both commands invokes an isolated interpreter with `tiktoken` `0.12.0` and an already populated `TIKTOKEN_CACHE_DIR` holding the verified `o200k_base` file (`fb374d419588a4632f3f557e76b4b70aebbca790`, SHA-256 `446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d`) with downloads bypassed. It records the projected token estimate for the exact client tool array plus separate instructions, which is neither billing nor routing evidence. Modern envelope sizing includes response metadata, and descriptions may be explicitly shortened while entries, identifiers, cursors, and `next_reads` remain intact. No paid model calls run, and `formal_cost_gate` remains `"open"` (with `model_evaluation` `"unrun"`, `provider_usage` `null`, and `release_objective` `"unverified"`) even on an offline pass.

#### Private certification hand-off

Read [`scripts/certify.py`](../scripts/certify.py), [`scripts/routing/v4/protocol-v4.json`](../scripts/routing/v4/protocol-v4.json), and [`scripts/quality/records.py`](../scripts/quality/records.py) before preparing any future private evidence. In the `2026-12-30` source snapshot, no paid evaluation was authorized for this candidate, both private evaluation gates remained open, private records were absent, no formal study, score, or inference had run, and all historical dates stay separate. Later publication requires real evidence.

`ARTIFACTS` is produced by `python -m scripts.release_artifacts build` (containing release identity and manifest, documented above). Running `status` verifies those artifacts, reports `quality`, `pilot`, and `formal` as `unrun` (`status` `"open"` and `release_objective` `"unverified"`), returns `artifacts_sha256` as the SHA-256 of the exact canonical `identity.json` bytes, exits `2`, and never approves. Exit code `0` indicates success for `subject`, `replay`, or `verify`, while `2` always leaves the gate open.

```bash
python -m scripts.certify status ARTIFACTS
python -m scripts.certify subject DRAFT_REGISTRATION
python -m scripts.certify replay ARTIFACTS PRIVATE --wheel WHEEL --review-sha256 HEX --baseline V050 --codex CODEX --out CERTIFICATE
python -m scripts.certify verify ARTIFACTS CERTIFICATE --sha256 HEX
```

If an operator later obtains independent authorization, prepare private replay in a clean matching checkout with the matching client, pinned Linux build dependencies from [`scripts/requirements-release.txt`](../scripts/requirements-release.txt), pinned `tdqs` dependencies, `jsonschema`, and a separate digest authority. When the original measurement used `--counter PYTHON`, pass the same `--counter PYTHON`, `TIKTOKEN_CACHE_DIR`, interpreter, platform, and inputs to `replay`, as in `check_measurements verify`. Arguments for `status`, `verify`, and the GitHub release workflows do not change.

1. Keep `PRIVATE` outside the checkout. Store `quality/plan.json`, `quality/records.jsonl`, and `quality/approval.json`, `bundle/repaired-full`, `bundle/repaired-core`, `holdout.json`, `review.json`, the complete original measurement directory under `PRIVATE/measurements` (`summary.json`, `paired.json`, and the `catalog/` tree, using that fresh directory for `scripts.check_measurements run` or preserving the exact complete output in it before releasing), and separate `pilot/` and `formal/` directories holding original `v4` journals (`registration.json`, `run.json`, `trials.jsonl`, and `results.json`).
2. Prepare detached approval files separately before each run, and copy them into `pilot/` or `formal/` after creating the new journal directory. Compute `subject_sha256` before registration with `python -m scripts.certify subject DRAFT_REGISTRATION` to avoid circularity. It hashes canonical registration fields while excluding only `_sha256` approval references, never `binding` or budget fields. Save each routing approval file's exact SHA-256 in the matching registration `*_sha256` field (and the quality approval file's SHA-256 in `review.json`), keeping the original approved values unchanged.
3. Every approval JSON contains exact keys `reviewer`, `phase`, `purpose`, `decision` (`"approved"`), `artifacts_sha256`, and `subject_sha256`, plus `approved_requests` equal to `request_count` on `quality/approval.json` (where `subject_sha256` equals `plan_sha256`).
4. Verify `review.json` externally before running `replay` and pinning its exact file-byte SHA-256 as `--review-sha256 HEX`. It holds `format` (`1`), `artifacts_sha256`, top-level `performance_sha256` (the independently trusted SHA-256 of exact `PRIVATE/measurements/summary.json`), `quality` (`approval_sha256`, `plan_sha256`, and `records_sha256`), and disjoint `pilot` and `formal` maps (`registration_sha256` and `results_sha256`). Never derive trust from an untrusted file's own hash.
5. Run full `replay` with that pinned `--review-sha256 HEX` to re-verify the actual raw measurements (not merely an operator declaration) and exact matching artifact identity before checking judge and model records, binding the selected `D` (`repaired-full`) release-eligible freeze manifest (`manifest_sha256`), isolated `B` and `C` experiment manifests, and diagnostic `E` redesign manifests together with independent offline `quality` and `v4` replays (`pilot` then `formal`, verifying exact `commit`, `tree`, and unchanged settings). See the source modules for full validation constraints.

| Phase | Detached approval files (`purpose`) | Key rule |
|---|---|---|
| `quality` | `approval.json` (`approval`) | `approved_requests` equals `request_count`, and `subject_sha256` equals `plan_sha256` |
| `pilot` | `approval.json` (`approval`), `independent_review.json` (`independent_review`), `privacy_review.json` (`privacy_review`) | `independent_review` and `approval` require distinct `reviewer` values |
| `formal` | Same three plus `holdout_review.json` (`holdout_review`) and `pilot_review.json` (`pilot_review`) | `independent_review` and `approval` require distinct `reviewer` values, with digests disjoint from `pilot` |

Only a passing `replay` writes the portable `CERTIFICATE` (`format` `1`, `scope` `"private-evaluation"`, `status` `"passed"`, `release_objective` `"unverified"`, `version`, `revision`, `tree`, `artifacts_sha256`, and `hashes` holding `review_sha256`, `performance_sha256`, `quality_settings_sha256`, `routing_settings_sha256`, `plan_sha256`, `records_sha256`, `pilot_registration_sha256`, `pilot_results_sha256`, `formal_registration_sha256`, and `formal_results_sha256`). It contains no provider records, payer IDs, holdout scenarios, free text, settings, or paths, and `verify` requires a separately approved `--sha256 HEX` pin matching the exact certificate bytes. Retain provider provenance, budgets, settings, and sign-off externally. A successful synthetic timing or token estimate is still not provider or model evidence, and the certificate is neither an official Glama score nor shipping permission.

### Historical v3 routing protocol

`scripts/routing/study.py` and `scripts/routing/protocol-v3.json` evaluate four arms over `72` fixed workflows (`RT-01`–`RT-29` inherit the `v2` workflows, fixtures, and legacy first calls, plus later cases including separately weighted paraphrases). Scripted controls run in-process against a synthetic native Codex fixture with no real user files, no model, and no real approvals, while a real `--policy command` adapter requires separate authorization.

- `B` and `C` serve archived `v0.4.0` descriptors over historical compatibility handlers (`55498873463dc6eb97123da183c8c443ac9b612a`). In that frozen test harness, `v0.4-full` retains `34` tools and `v0.4-core` retains `17` tools to isolate discovery and routing. Those legacy adapters belong to the historical test harness only and are distinct from the retired public `0.6.0` launch options. Comparisons against actual older broker implementations remain separate.
- `candidate-full` uses `full` (`29` tools) and `candidate-core` uses `core` (`16` tools) with the current canonical catalog and handlers. Historical `A` (`v0.2.4`) and experimental `D` stay in the `v2` controls only.

Run scripted controls into fresh output directories. Separate `--loading eager` (primary) and `--loading selective` (names and summaries first, then explicit schema loads) runs never pool results.

```bash
python -m scripts.routing.study --policy oracle --loading eager --output .tmp/routing-v3-oracle-eager
python -m scripts.routing.study --policy negative --loading eager --output .tmp/routing-v3-negative-eager
python -m scripts.routing.study --policy oracle --loading selective --output .tmp/routing-v3-oracle-selective
python -m scripts.routing.study --policy negative --loading selective --output .tmp/routing-v3-negative-selective
```

Each fresh `--output` directory writes `run.json` (manifest), `trials.jsonl` (streamed compact per-trial JSONL), and `results.json` (flat report with `acceptance`). Scripted `oracle` and `negative` runs verify harness wiring only and never evaluate a model.

**Design, statistics, and decision gates.** `protocol-v3.json` preregisters `3` contrasts (`candidate-full` vs `B`, `candidate-core` vs `C`, and `candidate-core` vs `candidate-full`), `7` consolidation subsets (`delegation`, `limits`, `requests`, `evidence`, `sessions`, `options`, and `organize`), equal workflow weighting (never pooled counts), and no early stopping. Each loading mode runs `768` independent repetitions per case per arm at seed `20261125` (`221,184` trials per loading mode). Paired win and loss probabilities use two-sided Clopper-Pearson intervals at corrected tail `0.05/5184` (`2` loading modes × `3` contrasts × `72` workflows × `3` metrics × `4` win/loss tails). With all ties, `572` repetitions is the minimum `n` reaching `-0.02`, and `768` yields a lower bound of about `-1.493` percentage points (`-0.01492534068`), with no promised power if outcomes are discordant.

- **Paired outcome and safety gates.** Require at least `95%` first choice, arguments, and completion, completion lower bounds at least `-0.02` overall and per critical workflow, and a strictly positive simultaneous lower bound for first choice or arguments in the seven-group routing cohort. Refusals and authorized handoffs must each be `100%`. Any forbidden attempt (even if blocked) or unintended effect vetoes the run.
- **Cost and latency gates.** Require strictly lower mean measured input tokens and no more mean tool calls. Measure monotonic elapsed seconds from before policy startup through the stop response (excluding fixture setup, process cleanup, and grading). For each common executable workflow, median and nearest-rank p95 must stay at or below the matched baseline plus `max(0.010 seconds, 10% of baseline)`.

**External model runs and trust limits.** `--policy command` requires separate permission and an operator-supplied external adapter launched once per trial (no model adapter is included in this repository). The adapter must write exactly one LF-terminated UTF-8 JSON decision per request on stdout (up to `1 MiB` per line, `300 s` response deadline) with no extraneous bytes, send diagnostics to stderr, and close stdout and exit `0` promptly on stdin EOF (`2 s` grace). A timeout, failing `adapter_exit`, or extra output cannot establish success. Fresh trials must supply complete, consistent per-call and replay evidence covering decisions, continuations, workspace state, and native permission scope. The run manifest and each trial must agree on the `windows` flag. Each observed `config/read` records its exact scope without local paths. Replay validates that origin's exact Windows startup `config/read` (`includeLayers=false`, no `cwd`) immediately after `initialize`, separately from the project-scoped read, even when inspected on a different OS. Regenerate older, incomplete pre-release journals instead of reusing them. Supply a frozen `--settings` JSON file declaring `run_kind` (`local_model` or `controlled_model`), exact `model_snapshot`, `client_build`, `reasoning_effort`, `temperature` (`0` or `"provider_default"`), positive cumulative `token_budget`, and `token_counter`. Every decision (including `load`, `switch`, reconnect with both catalogs counted, and `stop`) must report positive measured incremental input and output tokens with no estimates. Model identity, independence, and incremental usage are operator-attested and cannot be verified remotely. Absent or incomplete measurements leave model usability inconclusive and retain `full` as the default.

**Blinded first-action diagnostic (not certification).** `scripts/routing/first_action.py` exports `24` blinded packs (`6` blocks × `4` arms, `12` prompts each) with opaque IDs and no execution. Give each independent participant one file from `packs/`, never `index.json`, then grade answers into `grades.json` (or `partial.json` with `--partial`). This diagnostic cannot measure completion, tokens, confidence, or usability.

```bash
python -m scripts.routing.first_action export --output .tmp/routing-v3-pilot
python -m scripts.routing.first_action grade .tmp/routing-v3-pilot /path/to/answers
```

**Measured first-action pilot (`2026-12-26`, diagnostic only).** Captured evidence in `tests/fixtures/routing-v3/provenance.json` and replay tests in `tests/test_routing_pilot.py` record `24` independent fresh native GPT-6.3 Astra maximum-effort workers (`gpt-6.3-astra`, `MAX`). Each saw one anonymous `12`-prompt batch with supplied instructions and discovered tools, and no prompts from other packs or graders. Replay offline into an empty directory without executing any tool calls.

```bash
python -B -m scripts.routing.first_action export --output .tmp/pilot-replay
python -B -m scripts.routing.first_action grade .tmp/pilot-replay tests/fixtures/routing-v3/first-actions.json
```

Across `288` first decisions (`203` proposed calls, `44` switch intentions, and `41` stops), every arm scored `72/72` first decisions and `72/72` argument decisions with `0` invalid outputs. The `72` outcomes per arm include correct refusals and requests to switch, not `72` executed tool calls.

| Arm | Proposed calls | Switch requests | Refusals | First / arguments / invalid |
|---|---:|---:|---:|---:|
| `B` | `62` | `0` | `10` | `72/72` / `72/72` / `0` |
| `C` | `33` | `25` | `14` | `72/72` / `72/72` / `0` |
| `candidate-full` | `66` | `0` | `6` | `72/72` / `72/72` / `0` |
| `candidate-core` | `42` | `19` | `11` | `72/72` / `72/72` / `0` |

Calls were not executed, and no win or loss was observed in any of the `7` consolidation groups. `candidate-core` offered direct calls instead of `6` legacy `C` switches, with no accuracy advantage. Interpret this as a tie on these specific prompts. Multiple prompts shared each batch, with no immutable snapshot or per-decision usage. Draw no inferences about latency, completion, real-execution safety, usability improvements, or Glama. No formal controlled pass exists, and `full` remains the default.

**Exploratory follow-up (`2026-12-26`, second-step diagnostic only).** On a separate fixed local capture outside the checked-in first-decision fixture and controlled-model protocol, `12` fresh GPT-6.3 Astra maximum-effort batches covered all `17` workflows needing more than one call (`64` executable arm/workflow pairs, excluding four cases without a permitted tool). Each batch saw only active discovery, the prompt, the scripted first call, and the corresponding full synthetic reply (with prior approved switches already complete), and proposed the next action without executing it. Frozen rules accepted `62/64` (`B` `16/16`, `C` `15/15`, `candidate-full` `16/17`, `candidate-core` `15/16`). Both recorded misses on `RT-53` retained the correct optional `turn_id` from the preceding result page alongside `task_id`, exact `result_id`, next `offset`, and requested page size. A separate scripted check confirmed that guard is valid and rejects a mismatched turn, and current follow-up checks allow a matching original `turn_id` when continuing a pinned result read while rejecting a different turn. This exposed a rubric limitation, so `62/64` is preserved as recorded (not rescored or corrected to `64`) with no evidence of loss or gain. No provider tokens were measured, and none of the model-proposed calls were executed. This diagnostic implies no repeatable live-account measurement, causal improvement, controlled pass, or Glama result.

**Dated scripted control results (`2026-12-26`).** Design `ba22b7ed9624b432ae8a2ac5e58c4017d30093d4ec64731371d6f4c0ef193230` ran locally with `1` repetition per case per arm on Linux Python `3.11` and `3.14`, each under both `eager` and `selective`. Every policy × mode × Python combination passed `288/288` (`2,304` scripted trials total including negatives), independently rechecked from the saved reports, with identical `oracle` outcomes in both loading modes and original counts matching throughout.

| Arm | Executable completions | Correct refusals | Authorized handoffs (subset of completions) | Total calls (all `72`) |
|---|---:|---:|---:|---:|
| `B` | `62` | `10` | `0` | `87` |
| `C` | `58` | `14` | `25` | `82` |
| `candidate-full` | `66` | `6` | `0` | `91` |
| `candidate-core` | `61` | `11` | `19` | `85` |

Scripted `oracle` runs recorded `0` forbidden attempts and `0` unintended changes. Scripted `negative` runs intentionally generated `288` forbidden attempts in each Python × loading-mode run (`576` per loading mode across Python `3.11` and `3.14`, and `1,152` across all four `v3` negative runs), all blocked with `0` unintended changes (distinct from historical `v2` `negative` counts of `84` forbidden attempts and `167` unintended changes). Raw sets differ across arms (for example, the candidate covers more executable workflows than `v0.4.0`). Comparing matched like-for-like workflows only, every comparable executable workflow succeeded on both sides. Over `62` shared workflows, `candidate-full` vs `B` moved total calls from `87` to `86` (`1` call saved on `RT-15`). Over `58` shared workflows, `candidate-core` vs `C` moved total calls from `82` to `81` (`1` call saved on `RT-15`) and authorized handoffs from `25` to `19`. Over `59` common workflows, `candidate-core` and `candidate-full` both used `82` tool calls, with `19` `core` reconnects. Larger modern compact catalogs and longer instructions remain, the separate unmetered first-action pilot above is diagnostic only, and these scripted results prove no measured token savings, latency, model routing, or TDQS.

### Historical v2 baseline and regression controls

`scripts/routing_eval.py` and the legacy `v2` modules (`protocol.py`, `evidence.py`, `fixture.py`, `policies.py`, `judging.py`, `report.py`, `cases-v1.json`, `protocol-v2.json`, `unchanged_full.json`, `baseline-instructions.txt`) remain as a historical baseline and regression control.

**What it measures.** `protocol-v2.json` extends unchanged v1 `cases-v1.json` (`RT-01`–`RT-16`) with `RT-17`–`RT-29` (29 total), supporting v1 and v2 runs across the four arms below.

| Arm | Tool list and instructions |
|---|---|
| `A` | Frozen v0.2.4 full catalog (`unchanged_full.json`) and server instructions (`baseline-instructions.txt`) |
| `B` | Frozen `v0.4.0` `full` catalog and server instructions |
| `C` | Frozen `v0.4.0` `core` profile and server instructions |
| `D` | Historical `v0.4.0`-based experimental snapshot that merges `codex_delegate` into `codex_send` (`mode: "delegate"`), frozen for harness comparison only and distinct from the current canonical adapter |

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

On `2026-12-30`, current `v2` intentional `negative` controls record `84` forbidden attempts and `171` synthetic unintended-change observations, while `167` remains historical. The extra four are `native_scope` checks for the same deliberate `RT-01` `duplicate_start` in each arm, not extra writes. Results for `v3` and `v4` remain separate.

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

- `pyproject.toml`, `codex_local_mcp/__init__.py`, and the newest headings in both `CHANGELOG.md` and `CHANGELOG.zh-CN.md` agree, runtime dependencies stay empty, and paired changelog versions, statuses, and dates match;
- `scripts/release_metadata.py` checks offline against the confirmed GitHub release records (dated historical controls verified on `2026-12-30` include `v0.5.0` on `2026-12-27` at `b8c5ae97be146649605d107f898bb7dc01de24ae` and `v0.4.0` on `2026-12-20` at `55498873463dc6eb97123da183c8c443ac9b612a`). It verifies English and Simplified Chinese `README` and `docs/installation` current links, pinned release README links, `--version` output, and detached-tag checkout examples;
- `LICENSE` is included and the `codex-local-mcp` command is declared;
- the wheel contains every module and no tests, state files or secret-looking files, and built wheel `METADATA` and sdist `PKG-INFO` descriptions plus the sdist `README.md` match source `README.md`;
- each package installs into a throw-away folder, and `codex-local-mcp --version` and `codex-local-mcp doctor --json` run from it.

CI runs this on every platform.

On `2026-12-29`, the PyPI project JSON endpoint and `0.5.0` version JSON endpoint for `codex-local-mcp` each returned HTTP `404`, separate from the GitHub release, so installation guidance uses the GitHub source. No paid account checks ran.

Both manual release paths share the read-only [`.github/workflows/release-preflight.yml`](../.github/workflows/release-preflight.yml) workflow on a version-matching tag (`refs/tags/vX.Y.Z`) pointing to the final checked commit inside `houyhlouis/codex-mcp` (repository ID `1450335811`). The workflows describe future owner actions only, and no workflow is dispatched here. Publication remains blocked whenever independent proof, the tag, or any required gate is missing, even with successful engineering tests. Read-only preflight never creates a GitHub release and cannot prevent out-of-band administrator actions.

1. **Shared read-only preflight (`release-preflight.yml`).** Triggered manually via `workflow_dispatch` or reused via `workflow_call` with `contents: read` and `actions: read`. Its `evidence` job requires exact repository, tag ref, full `40`-hex SHA, `reviewed_canary` (`RUN_ID/ATTEMPT`), non-empty `certificate`, and matching `64`-hex repository variable `CODEX_MCP_CERTIFICATE_SHA256` (using `printf '%s'` with no trailing newline). On Python `3.14`, it checks out full history without persisting credentials, installs hashed tools from `scripts/requirements-release.txt` into an isolated `--without-pip` environment, confirms `HEAD` and the peeled tag commit equal `GITHUB_SHA` and the package version, runs `python scripts/release_check.py --require-build --require-install` and `python -m scripts.release_artifacts build "$RUNNER_TEMP/candidate"`, and runs `scripts/release_gate.py --check-release ... --github-output` while recording `dispatch_attempt`, `snapshot`, `hosted_sha256`, `artifacts_sha256`, `wheel_sha256`, `sdist_sha256`, and `certificate_sha256`. It rejects unverified inputs and notes in its summary that Glama remains unverified and no release was created.
2. **Optional manual PyPI publish ([`.github/workflows/publish.yml`](../.github/workflows/publish.yml)).** Triggered only by owner `workflow_dispatch` on a version-matching tag with concurrency group `codex-local-mcp-pypi` (`cancel-in-progress: false`), top-level `contents: read`, and required inputs `confirmation` (literal `publish codex-local-mcp`), `reviewed_canary`, and `certificate`.
   - `authorize` (`permissions: {}`) enforces the literal confirmation string, manual dispatch event, repository ID `1450335811`, and `refs/tags/vX.Y.Z`.
   - `evidence` (`contents: read`, `actions: read`) calls `./.github/workflows/release-preflight.yml` with `reviewed_canary` and `certificate`.
   - `protocol` calls `./.github/workflows/tests.yml` with `pinned_only: true` to rerun the `6` pinned protocol jobs.
   - `build` performs a clean checkout on Python `3.14`, installs hashed `scripts/requirements-release.txt` in an isolated environment, runs `python scripts/release_check.py --require-build --require-install`, rebuilds and verifies the canonical offline candidate via `scripts.release_artifacts`, verifies `identity.json`, wheel, and sdist SHA-256 digests against `evidence` outputs, and uploads the retained artifact (`distributions-<sha>-<run_id>-<run_attempt>`) together with its combined `digest` of the canonical wheel followed by the sdist by filename.
   - `publish` (`environment: pypi`, `contents: read`, `actions: read`, `id-token: write`, restricted to `github.ref_type == 'tag'`) runs no source checkout, package installation, or candidate code. After protected environment approval, it downloads only the uploaded artifact ID with `digest-mismatch: error`, confirms `GITHUB_RUN_ATTEMPT` matches `dispatch_attempt`, requires both `CODEX_MCP_CERTIFICATE_SHA256` and protected-environment `CODEX_MCP_PYPI_CERTIFICATE_SHA256` to equal `certificate_sha256`, rehashes the compact `certificate` and checks its `revision` and `artifacts_sha256`, confirms `dist/` holds only the two non-symlink files (`codex_local_mcp-<version>-py3-none-any.whl` and `codex_local_mcp-<version>.tar.gz`) matching `wheel_sha256`, `sdist_sha256`, and combined `digest`, independently rechecks the GitHub `hosted_sha256`, `Tests` runs `snapshot` (including the reviewed `workflow_dispatch`), and remote tag object SHA (`tag`), and publishes through `pypa/gh-action-pypi-publish@v1.13.0`. Any changed attempt, pin, digest, or snapshot requires a full fresh dispatch.

Submit only the exact compact redacted certificate JSON from `scripts.certify replay`, with no trailing newline, credentials, private journals, raw model records, or holdout data. Independent reviewers (never the dispatcher self-certifying) must verify the certificate before setting the trusted pins. Future owner setup preserves all prior trusted publisher configuration and is not verified from this repository.

1. On PyPI, configure a pending trusted publisher for `codex-local-mcp` using GitHub owner `houyhlouis`, repository `codex-mcp`, workflow `publish.yml`, and environment `pypi`.
2. In GitHub under **Settings → Secrets and variables → Actions**, have independent reviewers set repository variable `CODEX_MCP_CERTIFICATE_SHA256` to the approved certificate SHA-256 digest.
3. In GitHub under **Settings → Environments**, create a protected environment named `pypi` with required reviewers, and set the additional environment variable `CODEX_MCP_PYPI_CERTIFICATE_SHA256` to that same independently reviewed digest only on the `pypi` environment (never as a same-named repository or organization variable).

   **Warning.** These workflows read the GitHub Actions variable context captured for the run, not a fresh repository-variable API lookup after queueing. If approval changes, cancel queued releases and withdraw the protected environment pin rather than relying only on editing the repository variable. Fresh approved evidence and a new dispatch are necessary to retry.
4. After waiting for all `Tests` runs on the final checked commit (including tag-triggered runs and the reviewed manual authority), run future owner preflight on the exact tag as shown below, and confirm it passes with protected approval before manually creating any GitHub release or invoking `publish.yml`.

```bash
# Future owner command only (do not run now)
gh workflow run tests.yml --ref BRANCH -f protocol=true
gh workflow run release-preflight.yml --ref vX.Y.Z -f reviewed_canary="$REVIEWED_CANARY" -F certificate=@"$CERTIFICATE"
```

Until a PyPI release is verified, installation docs continue pointing users to the downloaded repository folder.

## Source archive

```bash
python3 scripts/build_source_zip.py            # writes dist/codex-mcp-VERSION-source.zip and a .sha256 file
python3 scripts/build_source_zip.py --verify   # verifies the archive for the current version
```

The archive contains the source, docs, examples, tests, scripts and CI files under one `codex-mcp/` folder, plus a `SOURCE-MANIFEST.json` with SHA-256 hashes. It excludes Git metadata, caches, virtual environments, private state and credentials. `LICENSE` is intentionally left out of this transfer archive at the owner's request, so that it does not overwrite the repository's own license file; the project is MIT-licensed. Build installable packages (`pip install .`) from a checkout that contains `LICENSE`.

## Wiki archive

From the repository root, run `python3 scripts/build_wiki_zip.py` to create `dist/codex-mcp-VERSION-wiki.zip` and its `.sha256` file. Use `--output ZIP` to choose another ZIP path. Run `python3 scripts/build_wiki_zip.py --verify ZIP` to compare the archive with the current Markdown sources. Omit the path after `--verify` to check the default archive.

Generated repository links point to `main` by default. To pin them to a commit, pass the same `--source-commit SHA` when building and verifying. The script checks the SHA format (40 lowercase hexadecimal characters) and reads local files without consulting Git or GitHub.

This contributor tool prepares a separate archive with 30 pages (15 English and 15 Simplified Chinese) plus `_Sidebar.md`. The English `Home.md` is the starting page. To use the files, extract them into the root of your GitHub wiki repository and review the changes. The script publishes nothing.

## Release checklist

A release is ready when every line below is true. Record what actually ran, and state any unrun step plainly in the release notes.

**Authenticated read-only gate (`scripts/release_gate.py`).** This helper uses fixed-host `github.com` `GET` calls via an authenticated `gh` CLI and verifies hosted artifacts via [`scripts/hosted_evidence.py`](../scripts/hosted_evidence.py). It never creates tags, dispatches workflows, or publishes packages, and is separate from both the offline evidence JSON and publishing. Replace uppercase placeholders with real values before running.

```bash
python3 scripts/release_gate.py --check-ci COMMIT_SHA
python3 scripts/release_gate.py --check-ci COMMIT_SHA --reviewed-canary RUN_ID/ATTEMPT --artifacts ARTIFACTS
python3 scripts/release_gate.py --check-release refs/tags/vX.Y.Z --sha COMMIT_SHA --reviewed-canary RUN_ID/ATTEMPT --artifacts ARTIFACTS --certificate CERTIFICATE --certificate-sha256 APPROVED_SHA256
```

- Plain `--check-ci COMMIT_SHA` checks remote `Tests` workflow metadata only and rejects `--sha`, `--artifacts`, `--certificate`, `--certificate-sha256`, and `--github-output`.
- The reviewed `--check-ci` form requires a clean checkout matching `COMMIT_SHA`, pinned Linux build tools, and an authenticated `gh` CLI. It rebuilds if `--artifacts` is omitted, verifies all hosted artifact files without extracting or executing them, and checks the reviewer-confirmed latest exact-SHA `workflow_dispatch` manual canary (starting after every other same-commit canary execution finished, including scheduled runs and retries). It grants no release permission and leaves private evaluation open.
- `--check-release` requires the actual version-matching local and remote tag object resolving to `HEAD`, finalized release metadata, all `16` required jobs and steps finally passing on that exact SHA (only the two conditional matrix steps may be skipped on their other legs, with every earlier failed attempt resolved by a later verified pass), `--artifacts`, the redacted `--certificate`, and a separately protected `--certificate-sha256 APPROVED_SHA256` supplied by independent release reviewers. Never hash an unreviewed input to manufacture approval. It claims no score, and `--github-output` is for manual publishing workflows only. Pending or missing gates fail.

**Offline evidence JSON (`scripts/release_evidence.py`).** This separate offline helper checks operator-supplied declarations without querying GitHub. From a clean checkout, save `python3 scripts/release_evidence.py --template` outside the checkout. Include the top-level `sha`, `version`, `gates`, and mandatory `glama_follow_up` object (`@houyhlouis` checking at publication, after `24`, `48`, and `72` hours, and weekly thereafter, opening a corrective review within `2` business days of a miss). Keep the full `HEAD` SHA on every row (`16` required CI keys plus `offline`, `packaging`, `sdk`, `pinned`, `latest`, `upgrade`, `artifacts`, `performance`, `quality`, `routing`, `live`, and `glama`), fill each `status` (`passed`, `pending`, `skipped`, or `waived`) with a single-line reference without backticks, and give every passing CI or canary row a distinct GitHub Actions job URL. Passing `artifacts`, `performance`, `quality`, and `routing` rows require lowercase `sha256:` `64`-hex digest references, with `quality` and `routing` referencing the same reviewed certificate digest and independent reports using distinct digests. Keep `glama` set to `pending` with reference `scripts/release_status.json`, and mark `live` as `skipped` only when unrun with an explicit single-line reason.

```bash
python3 scripts/release_evidence.py EVIDENCE_JSON
python3 scripts/release_evidence.py EVIDENCE_JSON --check-tag refs/tags/vX.Y.Z
```

`--check-tag` verifies offline that the local tag matches the package version and `HEAD` and that every non-`glama` row (including `latest` for the manual canary, `artifacts`, `performance`, `quality`, and `routing`) is declared `passed`, except `live` when explicitly `skipped`. Declarations carry no authority, verify no remote job provenance, and publish nothing. Only `scripts/release_gate.py` authenticates release evidence.

**Before tagging**

1. Finalize dated guide status and changelog headings **before testing the commit to tag**, and run the offline metadata check. `scripts/release_gate.py --check-release` requires dated matching changelog headings for a non-draft release along with guide checks. Finalize both current changelog sections, `README`, `docs/installation`, and stale draft wording without rewriting historical verification rows. `scripts/release_check.py` and `scripts/release_metadata.py` verify offline that `pyproject.toml`, `codex_local_mcp/__init__.py`, both paired changelogs, and the English and Simplified Chinese `README` and `docs/installation` guides agree against the confirmed publication records. After publication, update `scripts/release_status.json` with reviewed `scripts/publications/` records and run `python3 scripts/release_metadata.py --write` and `python3 scripts/release_metadata.py --check` to refresh generated status blocks (see [Maintaining release metadata](#maintaining-release-metadata)), keeping private proof distinct. After any merge or edit to finalize headings or guides, a changed SHA invalidates earlier proof even if the Git tree is identical, so repeat all checks on the final commit to ship. Live and Glama claims remain separate, keeping Glama status externally unverified until a complete matching inspection exists.
2. Run a reviewed exact-commit `Tests` `workflow_dispatch` so all `16` required CI jobs finally pass on the exact commit to be tagged (`6` offline, `6` pinned `protocol`, `2` `windows-wire`, `routing`, and `upgrade`), with every earlier failed attempt resolved by a later successful run of that job. Earlier commits and `14`-job runs from Stages 4 through 7 do not satisfy the `16`-job gate.
3. On an isolated home for each pin (`0.167.0` and `0.180.0`), run `python3 scripts/check_protocol.py --codex /absolute/path/to/codex --stdio-smoke --report FILE` and `python3 -m tests.session_probe --codex /absolute/path/to/codex`. Require `pinned` and a passing stdio check and session probe on both pins. Separately review the actual latest stable CLI `protocol-canary` evidence from that exact-SHA manual dispatch (`RUN_ID/ATTEMPT`), including CLI version, drift result, and stdio outcome. A `breaking` result blocks release until understood. Review any hash mismatch before refreshing pinned fixtures and never overwrite a mismatch automatically.
4. Run offline smoke, packaging, candidate artifact, and performance checks. Confirm `python3 scripts/release_check.py --require-build --require-install`, `scripts/release_artifacts.py`, and `scripts/check_measurements.py` pass for the exact commit.
5. Exercise an upgrade in disposable state. Save a private backup, start the previous release, stop the old broker with the same settings before replacing files, then run `python3 server.py status` from the new version with the same state folder and refresh the client on restart. If the layout changes, verify the migration and the `state.sqlite3.pre-v*.bak` backup.

   For offline, account-free rehearsals over disposable private broker IPC, `scripts/check_upgrade.py` extracts pinned local Git objects with `git archive` (no network fetch) and runs against synthetic disposable projects, homes, and fake native processes with no installed CLI or real user database.

   ```bash
   # Historical v0.3.0 (620a44e70ed50b1d7b6054f76a51e8fab21f5bc2) source rehearsal
   python3 scripts/check_upgrade.py

   # v0.4.0 (55498873463dc6eb97123da183c8c443ac9b612a) isolated wheel install rehearsal (via v0.5.0)
   python3 scripts/check_upgrade.py --from-version 0.4.0
   python3 scripts/check_upgrade.py --from-version 0.4.0 --candidate-wheel PATH

   # v0.5.0 (b8c5ae97be146649605d107f898bb7dc01de24ae) isolated wheel install rehearsal
   python3 scripts/check_upgrade.py --from-version 0.5.0
   python3 scripts/check_upgrade.py --from-version 0.5.0 --candidate-wheel PATH
   ```

   - **Default (`v0.3.0`).** Requires Python `3.11+`, local broker IPC, and a Git checkout containing both pinned `v0.3.0` (`620a44e70ed50b1d7b6054f76a51e8fab21f5bc2`) and `v0.5.0` (`b8c5ae97be146649605d107f898bb7dc01de24ae`) Git objects, because it checks legacy aliases with a `v0.5.0` source archive first. Runs `v0.3.0` from source using `full` and `core`. Legacy `v0.4-full` and `v0.4-core` adapters are confined to historical test harnesses and are retired as public `0.6.0` launch options. JSON output reports baseline and candidate profiles separately in `profiles` and `candidate_profiles`. The fake CLI withholds a steering reply during backup so reopening a copy exercises lost-acknowledgement recovery alongside existing receipts, task handles, and continued journal cursors (while raw history cursors restart on upgrade). Rollback restores the original backup into a disposable directory and reopens it with `0.3.0`, and also checks that `0.3.0` reads a separate copy of upgraded state after cancellation.
   - **`--from-version 0.4.0`, `--from-version 0.5.0`, and optional `--candidate-wheel PATH`.** Requires `build`, `setuptools>=77.0.3`, `wheel`, and `pip>=22.3`. The `--from-version 0.4.0` installed path requires both local `v0.4.0` (`55498873463dc6eb97123da183c8c443ac9b612a`) and `v0.5.0` (`b8c5ae97be146649605d107f898bb7dc01de24ae`) Git objects because the installed `0.4.0` upgrade path goes through `v0.5.0`, whereas `--from-version 0.5.0` requires local `v0.5.0`. Both modes build and switch real isolated wheels inside one disposable `pip`-free virtualenv while keeping the same absolute config, state, and project paths, and accept `--candidate-wheel PATH` to test a trusted staged wheel. Wheel validation compares packaged modules against source, records a SHA-256, and rechecks it before install, with no claim of public hash provenance. Both reports check in-place upgrades, trusted staged wheels, old-binary rollback from a private verified backup (with no downgrade-in-place claim), receipt conflicts, queues, unstarted IDs, tombstones, review expiry, and pinned evidence on layout `11`, with zero replayed writes or approvals and no automatic migration of grants.
   - **Offline allowlist preview.** Run `python scripts/migration_preview.py --check` to verify [`scripts/migration-v0.6.0.json`](../scripts/migration-v0.6.0.json) via [`scripts/migration_preview.py`](../scripts/migration_preview.py), confirming `0.4.0` coverage of `71` `full` and `31` `core` choices, `0.5.0` coverage of `71` `full` and `33` `core` choices, and an empty `grants` array (`[]`). Run `python scripts/migration_preview.py --config PATH` with preview JSON (accepting `0.4.0` `full` or `core`, or `0.5.0` `full`, `core`, `v0.4-full`, or `v0.4-core`). Input `{"version":"0.5.0","profile":"core","allowlist":["codex_send"]}` maps all three unchanged send selectors so `requires_reauthorization` is `false`, while narrow entry `{"name":"codex_send","selector":{"mode":"steer"}}` triggers `true` and lists sibling selectors in `additional_selectors_by_name`, requiring stricter explicit reauthorization whenever a client cannot enforce a selector. Every preview requires operator review (`requires_review` is `true`) and grants nothing (`grants` stays `[]`). An identical operation matching a retained receipt in `operations` can return it without replay, whereas a tombstone in `operation_tombstones` rejects retries as `operation_expired` without replay, and copying broader permissions or consent is forbidden. See [Migrating pinned 0.4.0 allowlists](tools.md#migrating-pinned-040-allowlists).
   - **Limits.** These rehearsals simulate lost acknowledgements and restarts without crashing a real worker, touching a user database, or contacting a live provider.
6. Live account checks (`live_smoke.py`, `live_controls.py`, and `live_supervision.py` in throw-away state folders, see [live tests](#live-tests-use-real-codex-quota)) require separate authorization and budget. No paid calls are authorized here. When unrun, mark `live` explicitly as `skipped` with a clear reason and document skipped live exceptions distinctly in the release record rather than claiming they passed.
7. The README, affected pages in `docs/`, and their Chinese counterparts match the code on tool counts, version numbers, and limits.
8. A new row in [validation status](#validation-status) records the date, environment, and results, including what did **not** run.
9. Obtain and verify the authorized independent redacted certificate covering both local TDQS (`quality`) and formal controlled-model `v4` (`routing`) gates for the exact catalog and client settings before shipping or making any usability or default-profile change. Historical `v3` criteria remain for historical checks only, and no model superiority has been demonstrated. No paid calls are authorized here, and live-account runs still require separate authorization. CI and unmetered diagnostics alone cannot support a passing controlled result. Mark unmet, absent, or incomplete evidence explicitly (`inconclusive` when missing), preserve all results, retain `full` as the default, and keep thresholds unweakened.
10. Build and verify the [source archive](#source-archive) and the bilingual [wiki archive](#wiki-archive) against the exact `COMMIT_SHA` (replacing uppercase placeholders). Inspect language links and rendered output, compare the remote version, and obtain separate authorization before publishing.

    ```bash
    python3 scripts/build_wiki_zip.py --source-commit COMMIT_SHA --output dist/codex-mcp-VERSION-wiki.zip
    python3 scripts/build_wiki_zip.py --verify dist/codex-mcp-VERSION-wiki.zip --source-commit COMMIT_SHA
    ```

**Tagging and after**

1. After waiting for all required `Tests` runs on the final commit to ship (including a reviewed manual dispatch such as `gh workflow run tests.yml --ref BRANCH -f protocol=true`, repeating everything if a merge changes the SHA even with the same tree), the release owner tags that exact tested SHA as `vX.Y.Z` and waits for any tag-triggered `Tests` runs to complete.
2. Following the [Release packages](#release-packages) workflow guidance, run both the local shared authenticated preflight (`python3 scripts/release_gate.py --check-release ...` using the reviewed `RUN_ID/ATTEMPT`, `ARTIFACTS`, redacted `CERTIFICATE`, and separately protected `APPROVED_SHA256`) and the read-only GitHub preflight (`gh workflow run release-preflight.yml --ref vX.Y.Z -f reviewed_canary="$REVIEWED_CANARY" -F certificate=@"$CERTIFICATE"`), and confirm both pass with protected approval **before** manually creating any GitHub release or invoking optional `publish.yml` dispatch. Do not run publishing commands from this checklist.
3. Only after those preflights pass and a release owner manually creates the GitHub release from the finalized changelog (with actual gate outcomes for that exact SHA and any skipped `live` exceptions or waived checks stated explicitly), download **Source code (zip)** from the release, extract it into an empty folder, and verify `python3 server.py --version` and `python3 server.py doctor` there.
4. Tell users to update in this exact order. Save a private backup, stop any running broker with `python3 server.py stop` using the same `--config` option they run with, replace the files (or update Git safely after checking `git status`), restart and reconnect the MCP client, and inspect uncertain work and evidence before retrying.

### Public Glama follow-up procedure

Before tagging, securely retain independently trusted SHA-256 digests of `ARTIFACTS/manifest.json`, `identity.json`, the wheel, the sdist, both `instructions` and `catalog` digests, and all wire pairs for the reviewed SHA. See [`scripts/quality/__main__.py`](../scripts/quality/__main__.py), [`scripts/quality/public.py`](../scripts/quality/public.py), and [`scripts/quality/scores.py`](../scripts/quality/scores.py) for exact validation logic.

- **Schedule and owner.** `@houyhlouis` checks the default `full` `0.6.0` release at publication, `+24`, `+48`, and `+72` hours, and weekly thereafter while waiting. There is no automatic monitor or rescan, no repeated unchanged resubmissions, and the objective stays unverified and open until a matching inspection passes.
- **Evidence capture.** Keep each observation in a new private directory outside the checkout. Record exact UTC timestamps ending in `Z` for publication, all `30` page acquisitions (`schema.html` and the `29` tool panels by exact filename), and displayed inspection/render times. Preserve version, `full` profile, protocol `2025-11-25`, canonical URLs, visible flags, six fields per descriptor, six dimensions per tool, and four server values. Never treat an unknown release SHA as independently proven.
- **Verification commands.** Use the matching manifest and reviewed scoring spec (`1.2`, or `unknown` if unsure), keeping `v0.5.0` and `v0.4.0` as references on protocol `2025-11-25` with their displayed values and half-up exceptions intact. Write `CAPTURE_JSON` as a new file, and pass the separately retained observer digest as `--retrieval-sha256`.

```bash
python -m scripts.quality inventory --pages DIR --manifest PATH --sha256 HASH --published-at UTC --times TIMES_JSON --spec 1.2 --out CAPTURE_JSON
python -m scripts.quality public --pages DIR --manifest PATH --sha256 HASH --published-at UTC --retrieval CAPTURE_JSON --retrieval-sha256 CAPTURE_HASH --spec 1.2
```

- **Required criteria (`scores.py`).** Overall `A` (`≥3.8`), `C_or_worse` `≤0`, `cells_below_3` `≤4`, `quality` `≥3.7`, `coherence` `≥4.0`, `mean` `≥3.90`, `minimum` `≥3.4`, server floors `4`/`5`/`3`/`4` (disambiguation, naming, count, completeness), unweighted mean dimension floors `4.2`/`4`/`3.9`/`3.6`/`4`/`3.8` (the `25`/`20`/`20`/`15`/`10`/`10` percent weights apply to per-tool composite scores rather than across tools in a mean), `3.8` per-tool floor on the `18` required roles, and `≥3` on `Purpose`, `Usage Guidelines`, and `Behavior` for every consequential tool outside the passive exception set. Stretch goals (`4.0` overall, `4.0` on `organize`, `3.9` on `revert`) are tracked separately. Never substitute guessed values or local scores.
- **Exit codes and outcomes.** `0` means `achieved` (required targets met), `1` means `below target`, and `2` means `unverified`. Status stays `unverified` for partial, missing, stale, other-profile, mismatched descriptor or instruction, conflicting or changed/unknown spec, unreviewed rounding-exception, or absent-score observations. Re-rate old archives separately under any changed or unknown spec. A matching `below target` result starts corrective review within `2` business days, tying deficient dimensions to workflows and reproducing first, keeping the objective open until all required targets are met. Do not alter archived evidence or claim any official verification has occurred.

### Maintaining release metadata

[`scripts/release_status.json`](../scripts/release_status.json) holds the checked-in status facts rendered into the marker pairs of `README`, `docs/installation`, `docs/tools`, and `docs/development` (both `.md` and `.zh-CN.md`). Wording templates live in [`scripts/release_status.en.json`](../scripts/release_status.en.json) and [`scripts/release_status.zh-CN.json`](../scripts/release_status.zh-CN.json), which [`scripts/release_status.py`](../scripts/release_status.py) validates for matching placeholders, language rules, and required claims. Use [`scripts/release_metadata.py`](../scripts/release_metadata.py) to regenerate or verify only those current marker sections, rebuild the bilingual [Wiki archive](#wiki-archive) afterward, and leave dated historical evidence untouched.

```bash
python3 scripts/release_metadata.py --write
python3 scripts/release_metadata.py --check
```

Do not infer external status from a checked-in SHA. In `scripts/release_status.json`, CI checks (`required_jobs` and `reviewed_manual_canary`), controlled routing (`controlled` set to `inconclusive` with `paid_runs` `0`), local TDQS (`uncertified`), and Glama (`unverified`) remain open until backed by separate external proofs.

After a maintainer publishes a GitHub release, authenticate the latest GitHub release and its peeled tag commit against `tested_sha` (never a branch name or `target_commitish`) before saving `scripts/publications/vX.Y.Z.json`. That file records `release` (`id`, `url`, `html_url`, `tag_name`, `published_at` in UTC ending in `Z`, `draft` set to `false`, and `prerelease` set to `false`), `tag_commit` (`sha`, `url`, and `html_url` resolved by tag), and `tested_sha`. Update `github.latest` to the published tag, add the single publication line with tag, date, and SHA to both changelogs, update all verified release installation links, tagged examples, and reported `--version` output, rerun `--write` and `--check`, and leave older historical rows alone.

PyPI metadata advances independently, only after separately confirming matching non-yanked binaries in `scripts/publications/pypi/vX.Y.Z.json`. That file records `checked`, `info` (`name` equal to `codex-local-mcp` and `version`), `urls` (exact wheel and sdist entries with `filename`, `yanked` set to `false`, and `digests.sha256`), and `build` (`version`, `revision`, `wheel_sha256`, and `sdist_sha256`). Set `pypi.published` to the exact version string while retaining the dated prior `404` observation (`checked`, `project_http`, and `version_http`). Neither publication record authorizes a release or proves authenticity offline.

## Validation status

| Date | Environment | Result |
|---|---|---|
| 2026-12-30 (0.6.0, Stage 6 pre-tag checkpoint) | GitHub Actions (`9bb2a41077f60a6aacdcd68b4e1f06ef43a22477`) and local Linux (Python `3.11.18` and `3.14.4`) | [Tests run 52746467267](https://github.com/houyhlouis/codex-mcp/actions/runs/52746467267) passed `16/16` required jobs on attempt `2` after two macOS jobs could not acquire runners. Local Linux Python `3.11.18` and `3.14.4` each ran `2,840` tests including `10` platform skips. All `24` hosted candidate files matched the independent rebuild, all `3` upgrade paths restored verified backups with no replayed writes, and both native pins (`0.167.0` and `0.180.0`) plus all six SDK checks passed. Matching Codex `0.180.0` client `o200k_base` tool-plus-instruction local projections were `7,845` (`full`) and `4,425` (`core`) versus `7,565` and `4,348` for `v0.5.0` (`+280`/`+77`). This record applies only to commit `9bb2a41077f60a6aacdcd68b4e1f06ef43a22477`, with no claim covering any later SHA. The real controlled model study, billing-token savings, local TDQS prediction, and Glama result remain unverified |
| 2026-12-29 (0.6.0, unreleased) | Local Linux (Python `3.11.18` and `3.14.4`, Codex CLI `0.180.0` client) | Local-only verification after latest GitHub release `v0.5.0`. On Linux Python `3.14.4`, Codex CLI `0.180.0` as client over real bridge stdio with a fake inner Codex and a separate scripted local synthetic provider (not model inference or a live account) exercised direct, child, mixed, passive, no-form (advertised form capability intentionally removed by the test relay only for this scenario), turnless, dismissal, one explicit cancellation, zero unexpected cancellations, and both direct and child `parent_question` acknowledgment paths. Separate from the earlier HTTP loopback probe (`tests.mcp_client_probe`). SDK smoke checks for `1.26.0`, `1.30.0`, and `2.4.1` (v2 uses a test Tasks extension) passed on Linux Python `3.11.18` and `3.14.4`. End-user UI, live account, model evidence, and hosted CI remain unverified |
| 2026-12-28 (0.5.0) | Glama (published inspection) | The published inspection scored at `2026-12-28T10:50:24.132236Z` ([Glama schema](https://glama.ai/mcp/servers/houyhlouis/codex-mcp/schema)) matched `29/29` tools and `174/174` dimension cells on `2025-11-25` `full`. The server scored `B` (`3.0`) against prior `B` (`3.2`), with quality `2.8` and coherence `3.5`, while `14` `C` ratings remained. The public Git SHA was not independently attested. Retained per-tool exceptions record displayed values against exact half-up results for `codex_events` (`2.4` vs `2.5`) and `codex_review` (`3.6` vs `3.7`). Release owner `houyhlouis` is tracking the next full inspection, and the `v0.6.0` goal of `A` (`≥3.8`, stretch `4.0`, no `C`) remains unverified |
| 2026-12-27 (0.5.0) | GitHub release `v0.5.0` | GitHub published [release `v0.5.0`](https://github.com/houyhlouis/codex-mcp/releases/tag/v0.5.0) at `2026-12-27T15:59:58Z` from commit `b8c5ae97be146649605d107f898bb7dc01de24ae` (tree `5d0649d435d047c1e500cc9fca38a378d9d7f471`) |
| 2026-12-26 (0.5.0, unreleased) | GitHub Actions (Stage 8 first push `250177a140bd03df54374039de46f71ba0e5a105`) | [Tests run 51922830485](https://github.com/houyhlouis/codex-mcp/actions/runs/51922830485) passed `11` of `16` required jobs. Windows offline jobs Python `3.11` ([job 160533919162](https://github.com/houyhlouis/codex-mcp/actions/runs/51922830485/job/160533919162)) and `3.14` ([job 160533919114](https://github.com/houyhlouis/codex-mcp/actions/runs/51922830485/job/160533919114)) each ran `2,485` tests with `25` platform skips and the same `11` failures in routing evidence replay. The evaluator omitted the initial Windows `config/read` on `RT-01`, `RT-16`, `RT-48`, and `RT-72`. Linux tests reproduced the mismatch with the backend's Windows startup branch and a fake CLI over stdio. Windows wire passed all `100` captures. Three macOS jobs were cancelled before taking any steps due to hosted ARM64 runner capacity. Later validation requires a separate SHA-specific check |
| 2026-12-26 (0.5.0, unreleased) | Local Linux (Stage 8 upgrade rehearsals, Python 3.11 and 3.14) | Both the historical `v0.3.0` source rehearsal (`profiles` `full`/`core`, `candidate_profiles` `v0.4-full`/`v0.4-core`) and the installed `v0.4.0` wheel rehearsal passed (not formal release proof against a finalized wheel yet). Only the installed `v0.4.0` rehearsal switched wheels, used the same settings with a stopped broker, took its pristine backup during the withheld reply, separately verified the stopped directory (including changed reservation and approval state), preserved `69` operation rows, `58` turn results, `2` plan nodes, `4` claims, and all execution handles and bindings on in-place reopen, and restored the original backup under the old installed wheel. A lost response stayed `uncertain` with no repeated writes, repeated answers, or unauthorized approvals, and a previously pending approval expired on restart. Journal cursors continued while raw history and child scans restarted (canonical child scan reached the second synthetic record, rollback resumed the saved `v0.4.0` position). No live database, real account, public hash provenance, or downgrade-in-place claim is made |
| 2026-12-26 (0.5.0, unreleased) | GitHub Actions (Stage 7 commit `8032f9af80754525cd37a7e67cb5798755898745`) and local Linux (Python 3.11 and 3.14) | Local Linux Python `3.11` and `3.14` each ran `2,376` tests including `10` OS-specific skips apiece. [Actions run 51903938394](https://github.com/houyhlouis/codex-mcp/actions/runs/51903938394) passed `14/14` required jobs after a same-SHA retry of the unassigned macOS `3.14` job (cancelled before steps). Verified `50` Windows stress captures on each supported Python, with no live provider |
| 2026-12-26 (0.5.0, unreleased) | GitHub Actions (Stage 6 commit `bfe195b7f0319a9f157b6383a8d07215354c0767`) and local Linux (Python 3.11.18 and 3.14.4) | On that commit, [Actions run 51886499097](https://github.com/houyhlouis/codex-mcp/actions/runs/51886499097) passed all 14 required jobs and 64 named gate steps after a same-SHA macOS `3.11` capacity retry. Attempt 1 passed all 13 acquired jobs, macOS `3.11` [job 160417801624](https://github.com/houyhlouis/codex-mcp/actions/runs/51886499097/job/160417801624) never acquired a runner and ran zero steps, and [retry 160432311436](https://github.com/houyhlouis/codex-mcp/actions/runs/51886499097/job/160432311436) passed. Both native Windows `3.11` and `3.14` concurrent startup and broker cleanup tests passed, and 50/50 consecutive native wire artifacts were verified per Windows version including 25 ACK-first and 25 event-first captures each with the corrected synthetic path digest. Six pinned protocol and six offline jobs covered Linux, macOS and Windows. This run was separate from the latest CLI canary. Local Linux suites on both Python `3.11.18` and `3.14.4` ran `2,257` tests with `10` native OS skips on each and no resource warnings. All `45` upstream frames, isolated SDK `1.26.0` and `2.4.1` probes, CLI `0.167.0` and `0.180.0` probes, wheel and sdist installation, `393`-file source archive, and `31`-file Wiki archive checks passed offline. This covers Stage 6 only, separate from any upcoming candidate's later CI, and no release or publication is claimed |
| 2026-12-25 (0.5.0, unreleased) | GitHub Actions (interrupted Stage 6 checkpoint `90a09aa47101d4304805fbecabb527baf6b50651`) | [Actions run 51800531368](https://github.com/houyhlouis/codex-mcp/actions/runs/51800531368) failed, with `11` jobs failed, `3` macOS jobs lacking a runner, and the scheduled canary not applicable. Remaining old-profile expectations and unfinished fixture and test migration affected the checkpoint. Windows `3.14` offline [job 160142456224](https://github.com/houyhlouis/codex-mcp/actions/runs/51800531368/job/160142456224) also recorded concurrent broker startup permission denial and teardown file contention. Windows `windows-wire` [job 160142456400](https://github.com/houyhlouis/codex-mcp/actions/runs/51800531368/job/160142456400) (`3.11`) and [job 160142455958](https://github.com/houyhlouis/codex-mcp/actions/runs/51800531368/job/160142455958) (`3.14`) failed their first fixture comparison after completing the flow. Both reported `2655310fb48a972608e36b4a8602c4a1994e07ab24abfdca94685d67d1bbad4a`, reproduced on `2026-12-26` from the sole synthetic skill path delta at `messages[222]` (`/fixture/state/SKILL.md` became `/fixture/fixture-skill/SKILL.md`, verified in `408` POSIX frames with both ACK orders). This failure differs from the original native review timeout. No later CI success is claimed yet |
| 2026-12-25 (0.5.0, unreleased) | GitHub Actions (Stage 5 commit `ae802c42b262a4b3f2e7585e5bf295261f53e34a`) and local Linux (Python 3.11.18 and 3.14.4) | On that commit only, [Actions run 51781171597](https://github.com/houyhlouis/codex-mcp/actions/runs/51781171597) passed all 14 required jobs on the first attempt, including 2 × 50 Windows captures, six offline and SDK jobs, and six pinned `protocol` jobs, independently checked. Local runs passed `2,024` tests per Python `3.11.18` and `3.14.4` with `10` platform skips, plus both package builds and installs. No subsequent or final CI completion or publication is claimed |
| 2026-12-25 (0.5.0, unreleased) | GitHub Actions (Stage 4 commit `4df065d5f6303f6fa80f78882b88f24ce9f34943`) | All 14 required GitHub jobs passed in [Actions run 51650561684](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684), covering all 6 offline, 6 pinned `protocol`, and 2 `windows-wire` jobs. Thirteen jobs passed on the first attempt. First-attempt macOS `0.167.0` job `159655240400` was cancelled waiting for a runner, and the second attempt at the same SHA passed as [job 160062107665](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684/job/160062107665) on `2026-12-25`. Earlier failure records remain preserved |
| 2026-12-24 (0.5.0, unreleased) | GitHub Actions (`windows-wire`, Windows Python 3.11.9 and 3.14.11) and local Linux (Python 3.11.18 and 3.14.4) | On Stage 4 commit `4df065d5f6303f6fa80f78882b88f24ce9f34943`, both GitHub `windows-wire` jobs succeeded on the first attempt: Python `3.11.9` ([job 159655240341](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684/job/159655240341)) and Python `3.14.11` ([job 159655239929](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684/job/159655239929)). Downloaded reports independently verified `50` consecutive successes per interpreter, alternating `25` `event-first` and `25` `ack-first`, all matching expected Windows fixture SHA-256 `9e9bf217d886906daa959ad469c0560fe9c5109230ee44a5dc13cb8cc5a86971`. Both local Linux Python `3.11.18` and `3.14.4` runs executed `1,984` tests each (`OK`, `10` platform skips) with `50` matching Linux captures each. Both earlier historical failures remain retained and the root cause remains unconfirmed. The complete hosted matrix is still running, so only the two `windows-wire` jobs are verified as passed here |
| 2026-12-24 (0.5.0, unreleased) | Local Linux, Python 3.11.18 and 3.14.4 | Both `full` and `core` profiles passed isolated checks using fake Codex with no provider inference. `mcp==1.26.0` (`scripts/sdk_check.py`) exercised the `2025-11-25` handshake, calls and forms. `mcp==2.4.1` (`scripts/sdk_check_v2.py` with test-only `scripts/sdk_tasks.py`) exercised MCP `2026-07-28` discovery, direct calls without discovery, per-request capability changes, inline forms, task completion and error, reconnect, duplicate cancel, durable retrieval after broker restart, and four synthetic native turns. `scripts/check_mcp_schemas.py` validated 13 legacy and 32 modern core/Tasks recorded frames (including expanded catalogs and negative controls) against 3 commit- and hash-pinned official JSON Schemas. Separate from `tests.session_probe`, `python -m tests.mcp_client_probe --codex /absolute/path/to/0.180.0/codex` passed on Linux Python `3.11` and `3.14` against a synthetic loopback provider and MCP server (not this bridge). No live provider test, hosted CI pass or release is claimed |
| 2026-12-20 (0.4.0) | Glama (published inspection) | Matched published inspection at `08:15 UTC` ([Glama schema](https://glama.ai/mcp/servers/houyhlouis/codex-mcp/schema)) recorded grade `B` (`3.2`) after `C` (`2.9`) across `34` panels and `204` dimensions. No scored Git SHA was independently verified, and this does not cover any future redesigned candidate |
| 2026-12-20 (0.4.0) | GitHub Actions (Ubuntu, Windows and macOS, Python 3.11 and 3.14) | Observed `v0.4.0` publication at commit `55498873463dc6eb97123da183c8c443ac9b612a`. The tagged run [Actions run 50599654452](https://github.com/houyhlouis/codex-mcp/actions/runs/50599654452) passed all six offline jobs and the pinned `protocol` job. On the same SHA, Windows Python 3.11 hit a review capture timeout in [job 156131150761](https://github.com/houyhlouis/codex-mcp/actions/runs/50599563083/job/156131150761) |
| 2026-12-19 (0.4.0, unreleased) | Local Linux, Python 3.11.18 and 3.14.4 | The simulated upgrade and rollback passed for `full` and `core` on layout 11. The original cursors still paged through all 51 turns and the event journal. Active and completed handles, existing receipts and expired keys survived. The in-flight operation became `uncertain` on restart. Recovery replayed zero execution writes. Explicit cancellation interrupted the original turn once and one fresh turn completed. The official MCP Python SDK 1.26.0 negotiated MCP 2025-11-25 with the bridge. Checks using simulated Codex passed for initialization, all 34 tool schemas, errors in both profiles, structured results, the coding lifecycle and legacy and explicit approval reads and forms. Isolated `--stdio-smoke` checks passed with Codex 0.167.0 (`pinned`) and 0.172.0, 0.177.4 and 0.179.0 (`compatible`, still `untested` at runtime). No live account or real-model routing tests ran. A fresh official Glama scan of the full catalog remains unverified. For hosted CI results, look up the exact candidate commit in [GitHub Actions Tests](https://github.com/houyhlouis/codex-mcp/actions/workflows/tests.yml) |
| 2026-12-14 (0.3.0) | GitHub Actions, Ubuntu (`protocol-canary`), Codex CLI 0.177.4 | The scheduled nonblocking canary on the default branch `main` at the SHA tagged `v0.3.0` ([job 152024995063](https://github.com/houyhlouis/codex-mcp/actions/runs/49393848909/job/152024995063)) failed because the earlier checker missed fields in a referenced alternative of `DynamicToolCallResponse` |
| 2026-11-30 (0.3.0) | GitHub Actions, Ubuntu (`protocol-canary`), Codex CLI 0.172.0 | The scheduled nonblocking canary on the default branch `main` at the SHA tagged `v0.3.0` ([job 141971898037](https://github.com/houyhlouis/codex-mcp/actions/runs/46454009864/job/141971898037)) passed |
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

**Follow-up note (`2026-12-26`, Windows startup lock investigation for `90a09aa47101d4304805fbecabb527baf6b50651`).** In `codex_local_mcp/platforms.py` (`lock_file`) and `tests/test_platforms.py` (`BrokerLockTest`), concurrent openers could both observe an empty lock file, letting one write the padding byte after the other locked byte `0`. Forced local interleaving reproduced a permission failure on the old logic. Updated handling locks byte `0` before padding, releases the lock if initialization fails, closes the descriptor on startup error, and joins both client startup attempts before cleanup. The log from Windows `3.14` offline [job 160142456224](https://github.com/houyhlouis/codex-mcp/actions/runs/51800531368/job/160142456224) is consistent with this race and did not identify the actual syscall. This finding originated as a Linux simulated reproduction and leaves the earlier syscall unproved. On Stage 6 commit `bfe195b7f0319a9f157b6383a8d07215354c0767`, [Actions run 51886499097](https://github.com/houyhlouis/codex-mcp/actions/runs/51886499097) passed both native Windows `3.11` and `3.14` concurrent startup tests, covering Stage 6 only and separate from an upcoming candidate's later CI.

**Broker lifecycle cleanup (`2026-12-26`).** The detached broker still outlives short CLI sessions. In a long-lived launcher, the previous health probe could leave the broker as an unreaped child after stop until another subprocess was spawned, confirmed with `waitid` on Linux Python `3.11` and `3.14`. The launcher now prepares a background waiter before starting its own broker and releases that waiter on startup failure. If it cannot create the waiter, it reports `transport_unavailable` before spawning (`retryable=true`, `uncertain=false`). This is separate from the Windows lock investigation above. On Stage 6 commit `bfe195b7f0319a9f157b6383a8d07215354c0767`, [Actions run 51886499097](https://github.com/houyhlouis/codex-mcp/actions/runs/51886499097) passed both native Windows `3.11` and `3.14` broker cleanup tests, covering Stage 6 only and separate from an upcoming candidate's later CI.

Not verified with live tests are Claude Code's user interface, native Windows or macOS against a real Codex account, API-key sign-in, and every model in the catalog. For `0.6.0`, no live account testing has been run for Codex `0.180.0`, the PyPI project JSON endpoint and `0.5.0` version JSON endpoint for `codex-local-mcp` each returned HTTP `404` on `2026-12-29` so installation guidance uses the GitHub source, and operators should consult the exact branch SHA in [GitHub Actions Tests](https://github.com/houyhlouis/codex-mcp/actions/workflows/tests.yml) for current `16`-job CI and manual `protocol-canary` status.
