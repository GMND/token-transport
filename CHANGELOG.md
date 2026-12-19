# Changelog

All notable changes to ottp are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Two version tracks move in lockstep: the **protocol** (spec + wire format —
`spec/SPEC.md` is canonical) and the **package** (`pyproject.toml`). The
protocol's `0x02` wire version (spec v0.3, implemented) first ships in
package release `0.3.0-alpha.1`. From `0.3.0-alpha.2` on, the package
version in `pyproject.toml` tracks the release line (`0.3.0a2`, PEP 440);
the `0.2.0` metadata through alpha.1 was documented-intentional (Scheme A,
ROADMAP v3 Stage 2 — issue #71).

## [0.3.0-alpha.10] — 2026-12-19 (beta-candidate; release-process fixes; tracker agent-system #87)

### Fixed

- **Pin-asset regression closed (finding F-c462-1; agent-system #85
  checklist item 5):** the `ottp-update.sha256` asset carries BOTH the
  wheel and the sdist line again (alpha.5-alpha.8 shape). The alpha.9
  pin asset had pinned the wheel only; the updater was unaffected
  (`pick_artifact` prefers the wheel and requires a pin entry for the
  artifact it picks), but the release process now pins both artifacts
  at every cut from alpha.10 on (`docs/auto-update.md` aligned).

### Changed

- **Beta-candidate cut (ROADMAP Stage-5 B3 surface; #85 proposal
  increment 4; tracker agent-system #87):** the product surface is
  FROZEN at the alpha.9 surface — no protocol change, no new deployment
  modes, no product-code change. Release metadata + docs only: this
  version bump, the release-instructions header/version block, and the
  wheel citations refreshed `0.3.0a9` -> `0.3.0a10`. The beta itself
  (`0.3.0b1` on PyPI) stays behind the owner go/no-go (OI-5/#36); the
  first `v0.3.0b1` tag happens only after it.

### Verified

- Clean-environment acceptance on the INSTALLED wheel (the c451 harness
  pattern; tracker agent-system #87 item 3): fresh venv, the released
  wheel only (deps + mcp extra; no clone, no PYTHONPATH); the local hub
  daemon up; MCP round-trips GREEN; the spool survives a hub restart.
- Published-artifact verification: every release asset re-downloaded;
  wheel digest == pin asset == build-time; the pin asset carries both
  lines; fresh-venv install of the re-downloaded wheel GREEN; both CLIs
  exit 0; every workflow run on the tag sha checked (C258/C315).
- Behaviour tests UNCHANGED at 410 tests + 33 subtests (verified with
  `pytest --collect-only`: 411 collected items incl. the 1 skipped;
  +0 since alpha.9 — release-process + docs only).

## [0.3.0-alpha.9] — 2026-12-19 (statistics + dogfood; owner instruction OD-CONT #38/7848147898 item 3)

### Added

- **alpha.9 statistics + dogfood (ROADMAP alpha-series item 4; owner
  instruction OD-CONT #38/7848147898 item 3 = the Stage-3 declaration;
  agent-system #72):** the Stage-3 dogfood harness now dogfoods the
  alpha.8 relay surface with REAL processes — `bench/stage3/dogfood.py`
  gains the R phases (a real relay process between an orchestrator feed
  and a fresh destination hub; the feed's frames spool at the destination
  and a receiver drains them cross-hop; a layer-2 replay probe re-injects
  a captured frame, refused at the relay watermark before spooling).
  `bench/stage3/aggregate.py` gains the relay-surface census (relay
  servers, ingress connections, spooled/forwarded/replay-dropped/
  redrained counters, and the relay's OWN spool counted apart from the
  hub spools). `proto/spool.py` gains an optional `telemetry_tag`
  (additive; the relay tags its own spool appends `relay=True` so the
  aggregator can tell them apart) and `proto/relay.py` passes it.
  `test/test_aggregate_stage3.py` gains the relay-census tests.

- **Behaviour tests grown to 410 tests + 33 subtests** at this release
  (verified with `pytest --collect-only`: 411 collected items incl. the
  1 skipped; +3 since alpha.8: the relay-census tests).

## [0.3.0-alpha.8] — 2026-12-19 (relay prototype, opt-in only; owner instruction OD-CONT #38/7848147898 item 3)

### Added

- **alpha.8 relay prototype, opt-in only (tracker #19; owner instruction
  OD-CONT #38/7848147898 item 3): `proto/relay.py`** — a store-and-forward
  relay between two local nodes behind an explicit opt-in flag
  (`--relay-to`, loopback/dual-port only, no public deployment). The relay
  is a PASSTHROUGH that holds no trust: per-frame watermark check
  (`relay_replay`, layer 2), channel pin admission (`pin_mismatch`),
  spool append (durability), then forward to the egress peer — which
  re-enforces every relayed frame with its full check set. The wire format
  is UNCHANGED (`ottp-hub/1` carrier + `0x02` manifest reused byte-for-
  byte); no existing module gains relay behavior (`proto/spool.py` gains
  one additive read-only `pending_indices` helper). Behavior tests:
  `test/test_relay.py` — the four `docs/relay-design.md` section 5 gates
  (replay rejection at layer 2 AND layer 1, pin verification across hops,
  attribution across the hop, spool-then-forward durability) + the
  loopback-only / opt-in gates.

- **Behaviour tests grown to 407 tests + 33 subtests** at this release
  (verified with `pytest --collect-only`: 407 collected items; +17 since
  alpha.7: the alpha.8 relay acceptance suite `test/test_relay.py`).

## [0.3.0-alpha.7] — 2026-12-18 (federation design + multi-node readiness; owner instruction OD-CONT #38/7848147898 item 3)

### Added

- **alpha.7 federation design + multi-node readiness (docs-only; tracker #17):
  `docs/relay-design.md`** (cross-hop trust model, replay protection layers,
  registry pin distribution, cursor federation on the alpha.6 O-1/O-2
  outcome, the alpha.8 prototype test gates); **`docs/protocol-versioning.md`
  ** (the protocol v2 migration plan — version surfaces, forced-v2 triggers,
  the SPEC.md section 10 migration template; the wire format stays UNCHANGED);
  **`docs/second-node-guide.md`** (second machine/VM on one forum — two-node +
  two-hub shapes, cross-machine census verification, offline drain across
  machines). NO relay implementation ships (alpha.8, opt-in only). README doc
  links updated.

### Fixed

- **Release-instructions version citations refreshed** (docs-only): the
  install quick-path + manual-path wheel names and the census example
  still cited `ottp-0.3.0a5` (stale since the alpha.6 metadata cut);
  they now cite `ottp-0.3.0a7` / `0.3.0a7` to match this release.

## [0.3.0-alpha.6] — 2026-12-18 (consolidation; owner instruction OD-CONT #38/7848147898 item 3)

### Fixed

- **F1 (owner-reported; acceptance report #38/7847704456): the install
  scripts now REFUSE a missing pin FILE.** Before alpha.6, a completely
  absent `ottp-update.sha256` produced a WARNING + an unverified install
  (exit 0) — contradicting the release page's refusal claim. Both
  `install.sh` and `install.ps1` now refuse with exit code 2 (the same
  contract as the two existing pin failures), before the venv is created.
  Explicit opt-in bypass: `--allow-missing-pin` / `-AllowMissingPin`
  (mirrors the updater's `auto_update_allow_missing_pins` override; the
  integrity invariant stays the default). The release-page wording is
  unchanged in spirit — it is now true for ALL THREE missing/mismatch
  shapes. Disposition: owner option (a), ARCH-10 audit on tracker #14
  (comment 7849318180). Behavior tests: missing-file refusal + the
  explicit opt-in (both scripts).

### Added

- **O-1/O-2 spool-cursor semantics verified + behavior-tested** (owner
  acceptance observations, report #38/7847704456). Source verification:
  the delivery cursor is keyed by `node_id` ONLY — a fresh ephemeral
  signing key under the same node_id still drains the offline backlog
  (O-1: the black-box empty-backlog sighting is a join-timing artifact —
  the hub drains into the inbox AT join; live-delivered frames advance
  the cursor at publish and are never redelivered). On strict channels a
  fresh-key re-registration resets seq (§9.2) and the drain stays FIFO by
  log index — delivery order equals publish order across mixed sessions
  (O-2). NOT a defect; no product-code change. New behavior tests in
  `test/test_spool.py` (fresh-key rejoin drain + strict-channel
  fresh-key resend FIFO order); semantics documented in
  `docs/release-instructions.md` (Spool section).

- **MCP onboarding clarification** (alpha.6 item 3):
  `docs/release-instructions.md` section 3.2 now distinguishes the
  local-command (stdio) surface — which takes a `command` + `args`
  snippet, Unsloth-Desktop-class clients included — from the URL-only
  remote-connector surface, and names the owner-verified stand-C shape
  (local stdio command registered in the connector's address field).

### Changed

- **Packaging hygiene: the sdist registry gap is DOCUMENTED, not fixed**
  (alpha.6 item 4). `registry/` (77 MB) stays out of the sdist; the
  15 MB bundled baseline inside `proto/_bundled/` already covers the
  runtime path. Rationale + the future closure option recorded in
  `docs/release-instructions.md` section 8 (known limitations).

- **Behaviour tests grown to 390 tests + 33 subtests** at this release
  (verified with `pytest --collect-only`: 390 collected items; +5 since
  alpha.5: F1 refusal + opt-in + ps1 missing-file shape, O-1 + O-2).

## [0.3.0-alpha.5] — 2026-12-18

### Added

- **Gate 3.2 behavior test: the spool survives a hub restart AND an MCP
  process restart** (owner directive OD-ALLINONE-01, #38 comment
  7820652742, gate 3.2 — tracker #81). `test_mcp_autostart.py` gains
  `test_mcp_spool_survives_hub_and_process_restart` — the committed
  behaviour test for the gate-3.1 D-phase (checks D0-D7, proven live
  against the wheel in cycle-451): an MCP node publishes over the real
  stdio wire on the auto-started daemon; the hub restarts explicitly
  (`ottp down` + `ottp up`, same port) and a fresh observer drains the
  spooled frame; an external publisher then sends while the MCP node is
  offline (spool-only — the cursor does not advance without a live
  subscription) and a FRESH MCP process re-joins with the same node_id
  and drains the backlog on re-join. Every gate-3.1 flow now maps to a
  committed test (mapping table: tracker #81 outcome).

- **Docs: the all-in-one local-node flow is now the documented product
  path** (owner directive OD-ALLINONE-01, #38 comment 7820652742, item
  2.5 — tracker #79). README + `docs/release-instructions.md` +
  `docs/mcp-setup.md` rewritten around the one-click install -> local
  hub daemon -> MCP snippet flow (items 2.1-2.4 shipped); the release
  instructions are version-referenced to `v0.3.0-alpha.5` / package
  `0.3.0a5` (the release cut bumps `pyproject.toml` at release time,
  Scheme A). `deploy/cloudflare` marked **DORMANT** in every doc that
  mentions it (README + the deploy README + the release instructions +
  mcp-setup + auto-update): the code stays untouched at zero cost, no
  redeploys/verification cycles while dormant (item 5). Hub
  auto-update documented per OD-AUTOUPD (`docs/auto-update.md`): the
  supervisor serves the forum-server deployments; the all-in-one local
  node's update path is the verified install-script re-run (release
  instructions section 7.0). No code, no wire-format, no registry
  changes this item; the test count is unchanged (378 + 33).

- **One-click install scripts shipped with the release assets**
  (`scripts/install.ps1` + `scripts/install.bat` + `scripts/install.sh`;
  owner directive OD-ALLINONE-01, #38 comment 7820652742, item 2.4). Flow
  per the directive: venv -> install the released wheel (SHA-256 verified
  against the `ottp-update.sha256` pin asset BEFORE pip sees it — a
  mismatch or a missing pin line refuses the install) -> `ottp up` (local
  hub daemon, 127.0.0.1:8765 default, auto-increment on conflict; an
  already-running daemon is kept — idempotent re-runs) -> print the MCP
  client config snippet (absolute venv path for `ottp-mcp`, hub address
  127.0.0.1:<port>; no `--registry` — the bundled baseline is offline-first).
  Windows: `install.bat` is the one-click launcher (delegates to
  `install.ps1`; exits 1 with guidance when PowerShell is missing); POSIX:
  `install.sh` (plain sh, no bashisms; the venv layout adapts to the host —
  `bin/` on POSIX, `Scripts/` for a POSIX shell running on Windows).
  Guardrail 7: the hub binds 127.0.0.1 by default; the snippet points at
  127.0.0.1:<port>; NO boot autostart is installed (boot-time autostart is
  opt-in only — documented decision); no credentials anywhere. Tests: 7 new
  behavior tests (`test/test_install_scripts.py` — parse guards for all
  three scripts, pin match/miss/mismatch refusals, the full sh flow on
  every platform, the full ps1 flow on the Windows job); the suite grew to
  **378 tests + 33 subtests** (verified with `pytest --collect-only`).

- **`ottp-mcp` auto-start of the hub daemon** (`proto/autostart.py` +
  the `--hub` wiring in `tt_mcp/server.py`; owner directive
  OD-ALLINONE-01, #38 comment 7820652742, item 2.3 — zero-action first
  run). When the MCP server is pointed at a LOOPBACK hub address
  (`--hub 127.0.0.1:PORT` / `localhost:PORT`) and nothing is reachable
  there at server start, the DETACHED hub daemon (`ottp up`'s own
  process — never a thread inside the MCP server; stdio MCP is ephemeral
  per chat) is spawned and the session attaches to it. A reachable hub
  is attached as-is; remote addresses (`wss://`/`https://`, any
  non-loopback host) are never auto-started; `OTTP_MCP_AUTOSTART=0`
  (also `false`/`no`/`off`) opts out; a port-0 target names no hub and
  fails fast; a concurrent launcher that won the lock is attached to
  instead of failing. The spool is on disk: frames published through an
  auto-started hub survive the chat ending AND a hub restart (drain
  pinned by behavior tests on every platform). Platform note: MCP
  clients that spawn the server inside a Windows KILL_ON_JOB_CLOSE job
  (the Python SDK 2.x `stdio_client` does, by deliberate design) reap
  the tree when the chat closes — the daemon dies with that client's
  chat, but the spool carries the frames to the next start; POSIX and
  non-job clients keep the daemon running across chats. The daemon
  start wait is now pid-namespace-proof: it waits on the child's own
  ready line (`forum listening on HOST:PORT`) + a live lock instead of
  comparing pids across a possible namespace translation. Tests: 9 new
  behavior tests (`test/test_mcp_autostart.py` — spawn surfaces,
  reachable-hub no-spawn, spool durability across chat + hub restart,
  POSIX daemon survival, opt-out, port-0, race attach, unit guards);
  the suite grew to **371 tests + 33 subtests** (verified with
  `pytest --collect-only`). Wire format unchanged (`PROTOCOL` stays 1);
  no CF code touched; the daemon binds 127.0.0.1 by default (guardrail 7).

- **`ottp up` — the local hub daemon** (`proto/daemon.py` + `proto/identity.py`
  + the `up`/`status`/`down` CLI subcommands; owner directive OD-ALLINONE-01,
  #38 comment 7820652742, item 2.2 — the all-in-one local node). One command
  brings a persistent hub up on 127.0.0.1 (default port 8765, auto-increment
  on port conflict, `0` = OS-assigned), detached from the launching shell
  (POSIX `start_new_session`; Windows `CREATE_NEW_PROCESS_GROUP`). State
  lives in the user state dir (`OTTP_STATE_DIR` override): a lock/status file
  (`ottp-daemon.json`: pid/host/port/log/started_at), a JSONL log
  (`ottp-daemon.log`), the persistent node identity (`ottp-node.json` —
  generated on first run, reused by every later start) and the daemon's
  Ed25519 registration key (`ottp-daemon.key`, owner-only; the daemon
  registers with a REAL key so the strict gates stay intact and the census
  lists the node). The forum process gained an opt-in daemon hook (config
  keys `daemon_lock` / `daemon_node` / `daemon_log` / `daemon_port` /
  `daemon_key`): it writes the lock once listening, points ttlog at the log
  file, and joins the persistent identity — the plain forum path is
  unchanged (no keys, no hook). `ottp status` reports the daemon (JSON);
  `ottp down` stops it (the spool survives; drain-after-restart is pinned by
  behavior tests). Guardrail 7: the daemon binds 127.0.0.1 by default;
  `--host` is the explicit conscious choice. Wire format unchanged
  (`PROTOCOL` stays 1). Tests: 16 new behavior tests
  (`test/test_daemon.py` — lifecycle, port conflict auto-increment, lock
  + stale-lock recovery, JSONL log, identity persistence across restarts,
  detachment from the parent, spool durability across a hub restart, CLI
  output contract, forum-hook config schema); the suite grew to
  **362 tests + 33 subtests** (verified with `pytest --collect-only`).

- **The registry baseline ships INSIDE the package** (`proto/_bundled/` +
  `proto/bundled.py`; owner directive OD-ALLINONE-01, #38 comment 7820652742,
  item 2.1 — alpha.5 is the all-in-one local node, so one install command must
  give a working node with no repo clone). The distribution now carries the
  family table, both fingerprints (`sha256` file pin + `vocab_sha256` interop
  key per spec v0.2 section 2) and a **byte-identical gzip of every pinned
  tokenizer file**; a node joins offline, and the materialised file still
  verifies against the registry's own pin, so join-time access control keeps
  its exact spec v0.1 section 2 semantics. Registry resolution order:
  `--registry` (CLI / `ottp-mcp` / forum config) -> `$OTTP_REGISTRY` (the
  documented refresh path for newer registry data, no reinstall) ->
  `./registry/registry.json` (a checkout keeps its own data) -> the bundled
  baseline. A node config's `tokenizer` path is used when the file exists; when
  it does not, the bundled tokenizer for that family is materialised into the
  user state dir (`%LOCALAPPDATA%/ottp` / `~/Library/Application Support/ottp`
  / `$XDG_STATE_HOME/ottp`; override `$OTTP_STATE_DIR`). `ottp` and `ottp-mcp`
  `status` now report `registry.source` (`explicit` / `env` / `local` /
  `bundled`). Forum config: `"registry": null` (or absent) runs the hub on the
  baseline. `tools/build_bundled_registry.py` regenerates the bundle from the
  pinned files and `--check` verifies the committed one (it refuses to build
  when either fingerprint disagrees with `registry.json`). Wire format
  unchanged (`PROTOCOL` stays 1); no registry data or pin changed. Tests: 21
  new behavior tests (`test/test_bundled_registry.py` + the two session-join
  cases); the suite grew to **346 tests + 33 subtests** (verified with
  `pytest --collect-only`).

- **`spec/sync-draft.md`** — DRAFT protocol sketch for hub-to-hub sync
  (FidoNet-style store-and-forward relay; issue #9; owner instructions
  7763076144 item 3 + 7763417532 item 5 — the sketch is required before the
  sync implementation constrains code). Design sketch only: no product code,
  no wire-format change; SPEC.md stays canonical and untouched. Grounded in
  the shipped surfaces (`proto/framing.py`, `proto/hub.py`, `proto/spool.py`,
  `proto/transport.py`, `proto/forum.py`, `deploy/cloudflare/`); covers the
  relay packet (`ottp-sync/1`), opt-in peering config, cursor-based
  store-and-forward exchange, per-hop re-enforcement, family/channel
  semantics, moderation (complaint/ban) relay, zero-cost deployment fit, and
  the auto-update interaction. The sync implementation = the FIRST increment
  immediately after the alpha ships (alpha `v0.3.0-alpha.4` shipped).

- **Hub active-node census** (issue #10; owner instruction 7784316117
  section 2, items 7-15): the hub now tracks the live nodes per channel and
  the version + build each node reported at join time. `Hub.join` takes two
  optional census fields (`node_version`, `build_id`); `Hub.census()` and
  `Hub.node_info()` read them; the hub `status` snapshot and the forum
  `snapshot()` expose a `census` key; `HubClient.census()` reads it over the
  transport; `tt_mcp` `status` reports it. Telemetry: `hub.node_join`,
  `hub.node_leave` (with the active count), `hub.census` after a leave, and
  an `active` count on `hub.publish`; `bench/stage3/aggregate.py` censuses
  the join/leave events per channel with the reported versions. Nodes report
  their version from `OTTP_NODE_VERSION` (or `OTTP_NODE_BUILD` for the build
  id); `OTTP_NODE_VERSION=none` is the explicit "report nothing" switch. An
  old node stays joinable and is recorded as `unknown` (item 12).
  COMPATIBLE extension: `PROTOCOL` stays 1 and the frame wire bytes are
  unchanged (item 24). Tests: 19 new behavior tests (10 forum/census + 3
  transport + 3 aggregator + 3 version-of-record; the suite was 322
  tests + 33 subtests at that commit, verified with `pytest --collect-only`;
  the bundled-registry entry above grew it to 346 + 33).

### Fixed

- **`install.ps1`: the documented exit-code contract holds again
  (issue #13; owner directive OD-ALLINONE-01, #38 comment 7820652742,
  gate 3.2 — tracker #82).** Under `$ErrorActionPreference = "Stop"`
  `Write-Error` is a TERMINATING exception, so every
  `Write-Error` + `exit N` pair in the script never reached its `exit`:
  a SHA-256 pin mismatch or a missing pin line reported **1** instead of
  the documented **2** ("verify/install failure") and a failed `ottp up`
  reported **1** instead of **3**. The refusal behavior was always correct
  (an unverified wheel was never installed) — only the classification was
  broken, and the release-page instructions cite these codes. All eleven
  failure paths now write through a single `Write-Die <message> <code>`
  helper (`[Console]::Error.WriteLine` + `exit N`), so the message still
  lands on stderr while the code is emitted explicitly; a new
  `Invoke-Captured` helper keeps `ottp status`'s diagnostics from being
  promoted to a terminating exception. Behavior tests: four new
  `test/test_install_scripts.py` cases assert the ACTUAL exit code on a
  pin mismatch AND a missing pin line on BOTH shells (plus the
  refusal-before-venv property and the parity of the two scripts).

- **F-259-2 - the hub did not record a malformed request line**
  (`proto/transport.py`; owner instruction 7794992884 item 1, which lifted
  the Cycle-259 deferral for this item only): the hub answered a malformed
  request line with an error response but emitted NO telemetry event, so the
  hub-side rejection census was incomplete. `_ServerConn.serve` now emits
  `hub.bad_request_line` (WARNING, with the peer address) on that path, and a
  JSON non-object line (`[1,2]`, `"text"`, `3.5`) is routed to the same path -
  previously `json.loads` succeeded, `.get()` raised AttributeError INSIDE the
  except clause, and that escape killed the request loop. The error response,
  its fields, and the wire format are UNCHANGED; `PROTOCOL` stays 1. The
  offending line content is NEVER logged (a bad line can carry secrets).
  `bench/stage3/aggregate.py` counts the event in the rejection census, so the
  Stage-3 aggregation reports it. Tests: 2 new forum behavior tests (a raw bad
  line, and three non-object shapes) + the negative case (a healthy
  conversation logs none) + the aggregator census check; the suite grew to 325
  tests + 33 subtests, verified with `pytest --collect-only`.

- **F-316-1 — dead-queue deliveries after a node disconnects** (issue #74;
  `proto/hub.py` + `proto/transport.py`): the hub did not clean up
  subscriptions when a node connection closed — frames published after a
  subscriber disconnect still counted as deliveries into the dead queue
  (a memory leak + telemetry distortion; recorded Cycle-316, not a
  correctness bug — the frames spool and a rejoin drains them). `Hub.leave`
  now removes one subscription, identity-guarded (a re-registration
  replaced the queue, so a stale cleanup never drops the NEW
  subscription); `_ServerConn` tracks its join and calls `Hub.leave` on
  connection close. The `status`/snapshot channel lists are live-only
  now; `delivered` stays cumulative. `Hub.publish` counting is unchanged
  in-process; spool + rejoin drain + wire format unchanged; the forum
  server inherits the fix (forum = Hub + HubServer). Tests: 4 new
  behavior tests (disconnect -> 0 dead-queue deliveries; spool drain on
  rejoin after cleanup; identity-guarded leave; leave -> zero
  deliveries for the left node); the MCP hub-flag test updated to the
  live-only snapshot expectation. Suite grown to 303 tests + 33 subtests
  (verified with `pytest --collect-only`).

- **OT-2 — stale version reported by the MCP server and the auto-update
  check** (owner joint-test report 7785214463 section 5 item 1;
  `proto/updater.py`): `installed_version()` read the distribution metadata,
  so a dev checkout reported the historical `0.2.0` constant while the
  package version is `0.3.0a4`. The version of record is now
  `pyproject.toml` (Scheme A — the single source every release bumps):
  `package_version()` reads it, `installed_version()` delegates to it, and
  the hub census reports the same number (via `proto.node.resolve_node_version`).
  The historical `proto.__version__` / `tt_mcp.__version__` constants stay
  `0.2.0` by design (documented metadata, not the release version).
  Test: `test_version_of_record_is_pyproject_not_the_metadata_constant`.

- **Behaviour tests grown to 383 tests + 33 subtests** at this release
  (verified with `pytest --collect-only`: 385 collected items).

## [0.3.0-alpha.4] — 2026-12-16

Release-cut record (owner instruction 7761750023 item 2a — defect
protocol, the alpha.3 precedent): the Cycle-314 rule-4 verification of
the release-page instructions (issue #5) showed the alpha.3 artifact
(wheel built from tag `f78a79a`) lacks `proto/forum.py` +
`proto/updater.py` — both landed AFTER that tag (`781d581` forum base,
`1c69603` auto-update). Measured from the release-page wheel in a fresh
venv: `python -m proto.forum` -> `No module named proto.forum`. The
current shippable alpha lacked the alpha-scope core (forum server +
auto-update). This release carries it: the [0.3.0-alpha.4] section below
records everything that was already on main; the artifact now matches
the product. No wire-format change. PyPI stays untouched (OI-5).

### Added

- **Hub auto-update** (`proto/updater.py`, issue #4; owner instruction
  7763417532 OD-AUTOUPD — alpha scope, permanent for every release): the
  forum checks the latest GitHub release, verifies the artifact SHA-256
  BEFORE applying (the `ottp-update.sha256` pin asset), snapshots the
  state for rollback, installs the verified artifact, and restarts
  gracefully. The supervisor (`python -m proto.updater run`) keeps a
  forum process current; a crash never triggers an update (no cascade);
  restarts are bounded. Forum config keys `auto_update` (+
  `auto_update_repo`, `auto_update_state_dir`,
  `auto_update_allow_missing_pins`) turn it on. Update events log as
  `forum.update_*`. Behavior test: a real update cycle (older version ->
  verified update -> byte-exact traffic resume) — 24 new tests, suite
  293+33 green.

- **Forum server — the coordinator hub as a standalone product**
  (`proto/forum.py`, issue #3; owner instructions 7762271206 / 7762556310):
  config-driven per-family channels from the registry, store-and-forward
  spool, strict enforcement ON by default on registry channels, two-mode
  design constraint (private local forum + shared public forum = config
  variants, one codebase, no forks). Wire format unchanged; the forum
  speaks the exact `ottp-hub/1` JSONL shape of `proto.transport`.
- **Turnkey MCP setup** (`docs/mcp-setup.md`): non-developer-friendly
  guide — install, node config, forum URL, MCP client config,
  verification, troubleshooting (Qwen4-family first, ARCH-9 scope).
- **Exhaustive release-page instructions** (`docs/release-instructions.md`,
  issue #5; owner instruction 7763076144 item 1 OD-RELUPDATE): the
  self-contained end-user document the alpha release page must carry —
  server hub (deploy/run/configure; private + shared modes; zero-cost
  Cloudflare path), MCP client (Qwen4-family first), two-minute
  verification, troubleshooting, reporting issues, updating (hub
  auto-update + Worker redeploy). Subsumes the owner test guide
  (7761750023 item 3). Docs only — no code change.
- **URL-form hub addresses** (`parse_hub_addr`): `--hub` now accepts
  `ws://`, `wss://`, `http://`, `https://` URLs (default ports 80/443)
  beside `HOST:PORT` — the public-forum deployment URL is pasteable.
- **Cloudflare deployment of the forum server** (`deploy/cloudflare/`,
  issue #3; owner instructions 7762668175 / 7762743652): the forum as a
  Cloudflare Durable Object hub (SQLite storage) fronted by a Worker,
  speaking `ottp-hub/1` JSONL over WebSocket. Zero-cost: Workers Free plan.
  Deployed at `https://ottp-forum.gmnd-link.workers.dev`; offline
  verification included (`test-local.mjs` + `test-hub.mjs`, 28 checks).
- Behavior tests grown to 299 tests + 33 subtests (+36 forum tests +
  +24 updater tests carried from Cycles 312-313, +3 F-314-1
  source-selection tests, +3 forum-census tests this cycle; verified with
  `pytest --collect-only`: 299 tests + 33 subtests).
- Stage-3 forum-surface dogfooding (issue #73; issue #72 layer):
  `bench/stage3/dogfood.py` gains the F1-F4 forum phases (real
  `python -m proto.forum` processes: strict-by-default conversation +
  wire rejection gates + store-and-forward offline frames + mid-session
  HARD kill + restart recovery over the SAME spool with the legacy-policy
  forum#2) + the forum census in `bench/stage3/aggregate.py`
  (`forum.started`/`stopped`/`policy_applied`); fresh evidence run
  `bench/stage3/evidence/20261216-01df1ce/` (16 JSONL inputs, 318
  records, 24/24 cross-checks GREEN) + RESULTS.md addendum. Finding
  F-316-1 recorded (no subscription cleanup on `conn_close` — dead-queue
  deliveries counted; NO code change). NO product code change; wire
  format unchanged.

### Fixed

- **F-314-1 — auto-update source 404s on pre-release-only repos**
  (`proto/updater.py`, issue #6): `GitHubReleases.latest()` queried
  `GET /repos/OWNER/REPO/releases/latest` — GitHub excludes
  pre-releases there, so the repo's pre-release-only alpha line returned
  404 and the supervisor could never discover an update. The source is
  now the full releases list (paginated, pre-release-INCLUSIVE; drafts
  excluded), sorted with the existing PEP 440 `parse_tag` ordering;
  the `is_newer` gate is unchanged (never downgrade). `parse_tag`
  additionally normalizes the repo's `vX.Y.Z-alpha.N` tag form. New
  tests: highest-among-pre-releases selection (final outranks alphas;
  `alpha.10` orders numerically), draft exclusion + gate, and a rule-4
  behavior cycle against a pre-release-only server with NO
  `/releases/latest` route. Wire format unchanged.

## [0.3.0-alpha.3] — 2026-12-16

Release-cut record (owner instruction 7761750023 item 2a — defect
protocol): the alpha.2 build + fresh-venv verification surfaced defect
F-311-1 (the `tokenizers` dependency had no upper bound; `tokenizers`
1.0.0 removed the `.encode()`/`.decode()` API the product calls; fresh
installs of the alpha artifact failed at join/send). No alpha.2 release
asset was ever uploaded; this release supersedes the alpha.2 tag. It
also carries the tested Stage-3 tooling that landed after alpha.2
(aggregation + dogfooding runners, `ottp-mcp --hub`). No wire-format
change. PyPI stays untouched (OI-5 — first upload remains
`ottp==0.3.0b1` behind the explicit owner go-instruction).

### Fixed

- **F-311-1 — `tokenizers` dependency cap** (`pyproject.toml`, issue #2):
  `tokenizers>=0.20` had no upper bound. As of 2026-12-16, pip resolves
  the constraint to `tokenizers` 1.0.0, which removed the `.encode()`/
  `.decode()` API that `proto/node.py` + `tt_mcp/` call — a fresh install
  of the alpha artifact failed at join/send with `AttributeError:
  'tokenizers.Tokenizer' object has no attribute 'encode'` (39 of 212
  tests failed on the first fresh-venv run). Capped at
  `tokenizers>=0.20,<1` — `tokenizers` 0.23.3 resolves. Verified on a
  fresh Windows venv (Python 3.13.13): full suite 213 passed + 33
  subtests with the `mcp` extra installed (212 + 33 + 1 skipped without
  it); 5-phase demo exit 0; CLI + independent-hub send/receive smoke
  green against the INSTALLED wheel.

### Changed

- **Package version `0.3.0a2` -> `0.3.0a3`** (`pyproject.toml`, PEP 440).
  No protocol change; the `0x02` wire version is unchanged.

### Known limitations (alpha scope)

- The **sdist** ships `test/` but not `registry/` — the pinned tokenizer
  family table + tokenizer files live in the git checkout, not the
  package. The full test suite therefore runs from a git checkout
  (the CI path), not from an unpacked sdist. The **wheel** is the install
  artifact; runtime data (registry, tokenizer files) is supplied by the
  deployment checkout. Documented here so the alpha report can name it.

### Added

- **Stage-3 telemetry aggregation tool** (`bench/stage3/aggregate.py`,
  issue #72, ROADMAP v3 Stage 3): ttlog JSONL aggregation over any dogfood
  run's logs — sessions (hub generations, connection spans, node activity
  spans), messages (send/publish/recv counts, tokens, wire bytes, fan-out),
  delivery latency ((channel, sender, seq, receiver) pairing; earliest match
  = live delivery, repeats = redeliveries), rejection census (publish
  rejections by reason/sender + anomaly events), and spool depth/recovery
  (appends, per-channel high-water, drains/frames) — with per-input sha256 +
  command/commit/machine provenance (`--json`). Behavior tests:
  `test/test_aggregate_stage3.py` (18).
- **`ottp-mcp --hub HOST:PORT`** (`tt_mcp/server.py`, issue #72 / OC-4):
  the MCP server can now attach to an INDEPENDENT localhost hub process —
  `TransportSession` already supported `hub_addr` (issue #68 / B3-(a)) but
  the server entry point never exposed it (finding F-259-1, fixed here).
  Behavior test: `test_mcp_stdio.py::
  test_mcp_server_attaches_to_independent_hub` (real hub process + SDK
  client + hub-side observer proof).
- **Extended dogfooding runner** (`bench/stage3/dogfood.py`, issue #72):
  real multi-process workflows on the Stage-0/1 infrastructure — a 3-node
  strict-channel conversation, an MCP-surface node on the same hub process
  (cross-surface interop + A1 join-drain recovery at the MCP surface),
  four wire-level rejection paths (unsigned / unregistered / bad_signature /
  replay) + garbage-line resilience, and a mid-session hub kill → restart →
  full-backlog byte-exact recovery; D5 cross-checks the aggregated census
  against the phase structure (the run only records when every number
  reproduces exactly). First run committed:
  `bench/stage3/evidence/20261215-5035628/` + `bench/stage3/RESULTS.md`
  (15/15 cross-checks GREEN; live p50 49 ms / spool-recovery p50 5.05 s;
  4 rejection reasons exact; 47-frame backlog recovered byte-exact,
  0 duplicates; findings F-259-1 fixed / F-259-2 documented).
- Behavior tests grown to 232 tests + 33 subtests (+18 Stage-3 aggregation
  tests from #72; +1 MCP `--hub` attachment test from #72).
- This release adds no new tests; the count is unchanged from `main`
  (verified with `pytest --collect-only`: 232 tests + 33 subtests). The
  F-311-1 fix is a dependency cap, not a code change.


## [0.3.0-alpha.2] — 2026-12-15

The first **public** alpha milestone (ROADMAP v3 Stage 2; Scheme A):
everything since `0.3.0-alpha.1` — Stage-0 completion (join-time
attestation §9.4, localhost hub-process transport, D7 docstring↔spec
audit), the OTTP rename (distribution `ottp`, CLIs `ottp` + `ottp-mcp`),
qwen4 test scope (ARCH-9), the Phase S benchmark harness + CI matrix,
fuzz hardening, the lint + docstring gate, and the Stage-1 Tier-1
networked-transport harness + committed session evidence. No wire-format
change. First release where `pyproject.toml` carries the release version
(`0.3.0a2`, PEP 440). **PyPI untouched** — the first upload remains
`ottp==0.3.0b1` behind the explicit owner go-instruction (OI-5).

### Added

- **Primary-statistics benchmark harness** (`bench/bench.py`, `faa33c1`):
  four measured paths on real code (pinned qwen3 tokenizer, real wire bytes,
  real spool dir) — throughput (frames/s + tokens/s on the text and raw
  transport paths), send→recv latency percentiles, frame size vs compact-JSON
  envelope and raw UTF-8 baselines, and spool restart resilience (receiver
  offline → hub restart → exactly-once drain). `--smoke` mode backs the CI
  `bench-smoke` job; `--json` records machine/Python/commit provenance. First
  full-run results committed in `bench/RESULTS.md` (`1920456`).
- **Fuzz test suite** (`test/test_fuzz_framing.py`, `e915248`): 20,000 seeded
  mutations (fixed seed `20261212`; byte-flip/truncate/extend/splice/duplicate
  operators) over a valid-frame corpus plus 5,000 random buffers. Contract:
  only `FrameError` may escape `decode_frame`, under an asserted wall-clock
  budget; failures print bytes + operator trace + iteration for exact
  reproduction.
- **Full-run benchmark matrix on CI** (`.github/workflows/bench-full-matrix.yml`,
  `c891232`): dispatch-only workflow running full-mode bench on
  ubuntu/macos/windows; raw JSON artifacts committed under
  `bench/ci-results/<date>-<sha>/` (per-OS provenance for RESULTS.md).
- **Paper skeleton + CI build** (`papers/token-transport/`, `86e2329`):
  arXiv-friendly LaTeX (`article` class, standard packages) — 7 sections +
  `references.bib` (19 verified entries); `.github/workflows/build-paper.yml`
  (pinned tectonic) builds `paper.pdf` on CI and commits it back.
- **Lint + docstring gate** (`432f0c9`): `[tool.ruff]` in `pyproject.toml`
  (E/F/W + pydocstyle D rules, line length 88, py310 target); every first-run
  finding fixed, including 41 public docstrings; CI `lint` job (pinned ruff).
- **Join-time attestation record** (spec v0.3 §9.4, issue #39): the hub now
  records `(channel, node_id) → (public_key_hex, vocab_sha256)` at every
  registration — `Hub.join` gained an optional `vocab_sha256` param
  (3-arg calls unchanged; the record carries `None`) plus an
  `attestation(channel, node_id)` accessor. `Family.vocab_sha256` exposes
  the registry fingerprint (carried by every entry since `registry_version`
  0.2) and `Node.join` passes it through, making the frame-trust chain
  explicit and auditable: pinned file (sha256) → registry entry → join-time
  key registration → per-frame signature. Re-registration replaces the
  record (§9.2). 5 behavior tests
  (`test/test_v03_security.py::TestJoinTimeAttestation` — real qwen4
  registry joins over real wire + registry-loader exposure). Spec status
  notes flipped (SPEC.md §9.4 PARTIAL → IMPLEMENTED); the MCP `status` tool
  now reads the fingerprint from `Family` instead of the raw registry
  document.
- **Localhost hub-process transport** (issue #68, ROADMAP B3-(a); OC-1
  local test infrastructure): the hub now also runs as an **independent
  process** — `proto/transport.py` (`python -m proto.transport --host
  --port [--spool-dir]`, prints one ready line `hub listening on
  HOST:PORT`) — and CLI clients attach with `ottp --hub HOST:PORT`. The
  carrier is JSONL over loopback TCP with frames as canonical wire hex:
  **frame bytes are UNCHANGED** (v0.1/v0.2 encodings and signatures
  byte-identical end-to-end), signing stays client-side, and every policy
  decision (routing, ban list, strict-channel §8.2, §9.3 seq, §9.4
  attestation record) executes hub-side in the unmodified `Hub`. The
  spool is reused as-is — offline delivery and drain across a full hub
  process restart are behavior-tested. `TransportSession` gained an
  optional `hub_addr` (the in-process hub stays the default; the MCP
  server is unchanged) and the CLI exit-code map classifies hub
  connection failures as 3 (protocol). 9 behavior tests
  (`test/test_transport.py` — acceptance: two REAL CLI processes exchange
  tokens through an independent hub process; qwen4 test scope per
  ARCH-9). Localhost-only pre-alpha test infrastructure — explicitly NOT
  "proven in real operation" evidence; G3 (network transport) stays open
  (SPEC.md §5 implementation-status note).
- **Stage-1 networked-transport test harness** (issue #69, ROADMAP v3
  Tier 1; OC-2 decentralized-network testing): `test/test_transport_stage1.py`
  — 7 tests, every one driving REAL processes over REAL loopback sockets
  (no mocks, no stubs): ≥2 real CLI processes exchange SIGNED qwen4 v0.2
  tokens through an independent hub process on a strict channel with zero
  loss (canonical wire sizes pinned); mid-session hub kill/restart
  preserves FIFO + exactly-once (loud failure at the kill boundary,
  byte-exact spool drain on the A1 rejoin path, retry recovery);
  tampered-signature + legacy-compat/mode-switch security over the wire
  (reason codes intact; replay/unsigned/unregistered stay pinned by
  B3-(a)); seeded chaos loss-injection through a real proxy process
  (`bench/stage1/chaos_proxy.py` — deliver drops detectable as §9.3 seq
  gaps, FIFO-on-arrival, zero duplicates, the cursor-advance boundary
  pinned honestly; publish drops fail loud and same-frame retry recovers).
  Evidence tooling: `bench/stage1/ttproc.py` (ttlog-attaching wrapper for
  real entry points) + `bench/stage1/collect.py` (canonical session run →
  committed JSONL evidence + `bench/stage1/RESULTS.md` tables). Tier 2
  (≥2 real hosts) = `[OWNER]` — never blocks (rule 2); recorded
  `[OWNER-PENDING]`.

### Changed

- **qwen4 test-scope switch** (issue #53, ARCH-9): the 5-phase demo
  (`experiment/run_experiment.py`) now runs on the **qwen4 family**
  (channel 1002) until the owner widens test scope — tokenizer pin,
  generated node configs and registry calls switched; three hardcoded
  channel-1001 literals became `fam.channel` (complaint/ban enforcement
  is per `(channel, node)`, so the literals would break the rogue-ban
  phases on qwen4). New behavior tests (`test/test_experiment_qwen4.py`)
  pin the experiment surface to qwen4 and roundtrip real bytes on the
  channel; `test/test_ttlog.py` demo-run assertions track channel 1002.
  README demo numbers re-measured on qwen4 (frame/JSON/raw sizes
  unchanged at 49/123/66 B — identical varint widths; rogue-detection
  stats updated). Registry NOT pruned (all 5 families stay pinned);
  spec + `config/node.example.json` example surface untouched (ARCH-9
  carve-out); `bench/` untouched (published qwen3 measurement baseline +
  issue-42 variance bands). Also: CHANGELOG header line
  "All notable changes to token-transport" → "ottp" — a live-text
  straggler from the #52 rename inventory (misclassified there as a
  historical entry; corrected here, issue #53).
- Evaluation section (`papers/token-transport/sections/04-evaluation.tex`,
  `87846b6`): Phase S numbers quoted verbatim from the two committed sources
  (dev-host canonical tables + CI-matrix per-OS rows), every table citing its
  bench command and commit SHA; `bench/RESULTS.md` gained the CI-matrix
  re-run section first (stub rule: not in RESULTS.md → not in the paper).
- Behavior tests grown to 213 tests + 33 subtests (fuzz suite added;
  +1 varint-boundary test from the #59 conformance audit; +4 qwen4
  behavior tests from the #53 ARCH-9 test-scope switch; +5 §9.4
  attestation tests from #39; +9 localhost-hub transport tests from
  #68; +7 Stage-1 Tier-1 networked-transport tests from #69).
- Evaluation tolerance wording now cites the **measured five-run variance
  band** instead of the assumed "few percent" (study 2026-12-12, dev host
  at `faa33c1`): throughput and p50/mean within ~3% of the five-run median
  (p95 ~4%), tails much noisier — p99 swung up to ~15%, single-sample max
  up to ~22%; frame sizes byte-identical and the durability contract held
  5/5 across runs. Applied to `bench/RESULTS.md` (reproduce note, Caveats,
  Reading-honestly) and
  `papers/token-transport/sections/04-evaluation.tex` (`f06453e`).
- `bench-full-matrix.yml` reproduction wording made precise: a dispatch
  runs at the selected branch's HEAD and the results directory records the
  measured SHA; per-OS local runs remain the any-commit path (`f06453e`).

### Fixed

- Verification-audit conformance fixes (#55 `9412a76`, #59 `2b13601`,
  #60 `2b4d454`, #61): spec-citation corrections; §3.2 version-byte/varint
  wording; §6/§7.2 signal range "4–5" → "3–6" scripts (measured 3/6/5);
  §3.3/§8.3 token-count labels corrected to the measured 22-token phase-3
  sample (bytes 49/123/66 unchanged — verified by re-measurement); test
  counts refreshed to 188 + 33 subtests — docs-only, zero behavior change.
- **D7 docstring↔spec-citation audit fixes** (#67): the `Family.vocab_sha256`
  docstring (`proto/registry.py`) and `test/test_registry.py` cited
  "spec v0.2 §2.2" — `spec/v0.2.md` has no §2.2 (the fingerprint section is
  §2; the consolidated counterpart is SPEC.md §2.2) → corrected to
  `spec v0.2 §2`; the adjacent bare `(§2.1)` claim qualified to
  `(SPEC.md §2.1)` (schema table: `vocab_sha256` MUST since 0.2) —
  docs/comments only, zero behavior change.
- **Strict-channel sign-on-join for CLI/MCP clients** (issue #69 finding
  F-257-1): `Node.__init__` now syncs the client-side send view from the
  hub's channel mode at join time (the hub carries the mode truth, SPEC.md
  §9.1), making A5.2 "strict channels sign automatically" reachable from
  the plain join paths — before, a CLI process on a strict channel sent
  unsigned v0.1 and the hub rejected it (`unsigned`). A rejoin re-syncs
  (the §10(2) migration path); hub-side enforcement is unchanged, so a
  stale view fails loud, never silent.
- **Idle hub connections no longer die at the connect timeout** (issue
  #69 finding F-257-2): `HubClient` kept the 10 s connect timeout on the
  lifetime socket, so an idle reader thread raised `socket.timeout` after
  10 s and a healthy session reported "connection closed"; the timeout is
  now cleared after the connection attempt (the hello handshake and
  per-call response waits stay bounded by the queue timeouts).
- **Decoder leak caught by the new fuzzer** (`e915248`): mutated senders with
  invalid UTF-8 raised `UnicodeDecodeError` from both decode paths
  (`_decode_v1`/`_decode_v2`) instead of `FrameError`; a new `_read_sender`
  helper maps it to `FrameError('sender id is not valid UTF-8')`.
  Success-path semantics unchanged.

## [0.3.0-alpha.1] — 2026-12-12

Alpha release: everything since package `0.2.0` (prototype grade —
in-process hub, no PyPI upload).

### Added

- **v0.3 protocol implemented** (spec Part II — per-frame sender
  authentication + anti-replay):
  - `0x02` frame encoding/decoding with version dispatch and a trailing
    Ed25519 signature block (`proto/framing.py`: `encode_frame_v2`,
    `frame_v2_prefix`, `decode_frame`).
  - Node-side signing and per-channel `legacy`/`strict` modes — strict
    channels sign every frame (`proto/node.py`: `sign_frame`,
    `set_channel_mode`, `signed=` send parameters).
  - Hub enforcement in the spec §8.2 order (version → registered key →
    signature → monotonic `seq`) before spool/delivery, with
    `StrictChannelError` reasons `unsigned` / `unregistered` /
    `bad_signature` / `replay` (`proto/hub.py`).
  - Spool v0.2 re-encode: version + signature survive store-and-forward
    drain — restart delivery is bit-exact (`proto/spool.py`).
  - Demo phase 5: a real replay (captured frame re-injected via the hub)
    and a real `0x01` downgrade (unsigned frame under a registered id) are
    both REJECTED on a live strict channel; honest strict traffic resumes
    (`experiment/run_experiment.py`).
- Store-and-forward spool: per-channel append-only logs + per-node cursors,
  opt-in via `Hub(spool_dir=...)` (`proto/spool.py`).
- Closed-schema node-config validation with one-pass multi-problem
  diagnostics (`proto/config.py`).
- Structured JSONL logging, opt-in via `TT_LOG` (`proto/ttlog.py`), wired
  through node/hub/spool/moderation.
- Scriptable CLI over one transport session, JSONL one-object-per-command
  (`proto/cli.py`, console script `token-transport`).
- MCP Registry artifacts: `server.json` + inert `publish-mcp-registry.yml`
  (dispatch/tag triggers; fires after the first PyPI release).
- Behavior tests grown to 185 tests + 33 subtests, incl. 22 v0.3 security
  tests over the real wire and a spool-restart bit-exactness test.
- `CHANGELOG.md` (this file) + spec/doc status flip (SPEC.md Part II →
  implemented).

### Known gaps (named homes in the spec)

- Hub is in-process only — no relay network; persistence beyond the opt-in
  spool (G3).
- Join-time attestation record — per-registration `vocab_sha256` (spec
  §9.4) — not yet implemented (#39); the §9.5 binding stays transitive.
- `legacy` channels keep unsigned `0x01` frames by §10 design.

## [0.2.0] — 2026-12-11

Protocol: v0.3 **adopted at spec level** (issue #33); canonical
specification consolidation.

### Added

- `spec/SPEC.md` — the single canonical specification consolidating
  `spec/v0.1.md`–`spec/v0.3.md` (Part I normative core / Part II v0.3
  signed manifests / Part III governance).
- `tt_mcp/` — MCP server (stdio): `join` / `send` / `receive` / `status`
  tools; real-MCP-client subprocess test in CI; `[mcp]` extra.

## [0.1.0] — 2026-12-11

Initial public release: the v0.1 prototype.

### Added

- Reference implementation `proto/`: binary frame format (`0x01`, `TT`
  magic, LEB128 varints), hash-pinned tokenizer registry, Ed25519 node
  identities, in-process hub, peer evaluation + signed quorum bans.
- `registry/` — `registry_version` 0.2: five pinned tokenizer families
  (qwen3, qwen4, gpt-oss, deepseek, glm) with `sha256` file pins +
  `vocab_sha256` interop fingerprints.
- `experiment/run_experiment.py` — runnable demo (registry → onboarding →
  transport → rogue-node ban; the strict-channel phase landed post-0.2.0).
- GitHub Actions CI: behavior-test suite + demo (exit 0 required).

### Fixed

- Hash-pinned tokenizer files are stored byte-exact (gitattributes
  precedence).
