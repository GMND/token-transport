# Hub auto-update — operator guide

Issue #4; owner instructions 7763076144 (item 2) + 7763417532 (OD-AUTOUPD).
The network must always keep its nodes at the current version: a stale node
drifts, and a network of stale nodes ceases to be a network. Hub
auto-update is the invariant that keeps this true. It is permanent for
every release (alpha -> beta -> stable). It serves the **forum-server
deployments** (`python -m proto.forum` with `"auto_update": true`). The
**all-in-one local node** (`ottp up`, the alpha.5 product) does not run
the supervisor — its generated daemon config carries no `auto_update`
key; its update path is documented in `docs/release-instructions.md`
section 7.0 (re-run the install script on a newer release, verified
against that release's `ottp-update.sha256`, then restart the hub).

## What ships

`proto/updater.py` — the mechanism, in one module:

1. **Source** — GitHub releases (free; zero-cost compatible). The updater
   queries the FULL releases list `GET /repos/GMND/token-transport/releases`
   (paginated, pre-release-INCLUSIVE; drafts excluded) and picks the
   highest tag with the PEP 440 ordering (unauthenticated by default;
   the GitHub API rate limit applies). The `releases/latest` endpoint
   is NOT used — GitHub excludes pre-releases there, so a
   pre-release-only line would 404 (defect F-314-1, issue #6).
2. **Integrity** — SHA-256 verify BEFORE applying. The release ships an
   `ottp-update.sha256` asset with one line per PINNED artifact:
   `<sha256-hex>  <artifact-name>`. Every artifact download is verified
   against it. The updater prefers the wheel and requires a pin entry for
   the artifact it picks (refusal otherwise), so a wheel-only pin asset
   is sufficient for updates. The alpha.9 pin asset had pinned the wheel
   only (finding F-c462-1); alpha.10 RESTORES the sdist line (wheel +
   sdist, the alpha.5-alpha.8 shape) — every release from alpha.10 on
   pins BOTH artifacts. A release WITHOUT the asset
   is refused by default (set `auto_update_allow_missing_pins` to
   override — the operator must add the asset; a WARNING event fires
   either way).
3. **Apply** — the verified artifact is installed with pip; the forum
   process restarts gracefully into the new version.
4. **Rollback** — a state snapshot (config + registry + state tree, with
   a manifest of absolute paths) is taken BEFORE the apply;
   `python -m proto.updater rollback --snapshot DIR --state-dir DIR`
   restores it.
5. **Supervisor** — `python -m proto.updater run` runs a forum process
   and keeps it current. A clean exit (code 0) triggers the update
   check + restart. A CRASH (any other non-zero code) NEVER triggers an
   update — a bad version must not cascade. Restarts are bounded
   (`--max-restarts`, default 3).
6. **Logging** — every step emits `forum.update_*` events (JSONL via
   `proto.ttlog`): `forum.update_checked`, `forum.update_query`,
   `forum.update_up_to_date`, `forum.update_hash_asset_missing`,
   `forum.update_download_started`, `forum.update_downloaded`,
   `forum.update_snapshot_taken`, `forum.update_install_started`,
   `forum.update_installed`, `forum.update_applied`,
   `forum.update_restart_scheduled`, `forum.update_rollback_restored`,
   `forum.update_failed`, `forum.update_supervisor_stopped`.

## Run a forum under auto-update

Config-driven (the forum config carries the switch):

```json
{
  "host": "0.0.0.0",
  "port": 8765,
  "registry": "registry/registry.json",
  "spool_dir": ".forum-spool",
  "auto_update": true,
  "auto_update_repo": "GMND/token-transport"
}
```

Then start the forum as usual:

```
python -m proto.forum --config forum.json
```

With `auto_update: true` the forum runs under the supervisor: it checks
the latest release on every clean exit, applies a newer one (verified),
and restarts. The state dir for update artifacts + snapshots defaults to
`spool_dir` (override with `auto_update_state_dir`).

Or supervise explicitly (full control):

```
python -m proto.updater run --state-dir .forum-state --config forum.json \
    -- python -m proto.forum --config forum.json
```

## One-shot update check (no restart)

```
python -m proto.updater update --state-dir .forum-state --config forum.json
```

Checks, downloads, verifies, snapshots — and prints the result JSON.
The install happens when the supervised forum restarts.

## Rollback

```
python -m proto.updater rollback --snapshot .forum-state-update-snapshot-<stamp> \
    --state-dir .forum-state
```

Restores the config, registry, and state tree from the snapshot taken
before the apply.

## Release operator duties (per release)

1. Attach the wheel artifact to the GitHub release.
2. Attach `ottp-update.sha256` — one line per artifact: `<sha256-of-X>  <X-name>`
   (the wheel AND the sdist; the alpha.5 release is the model).
3. From `v0.3.0-alpha.5` on, also attach the one-click install scripts
   (`scripts/install.ps1`, `scripts/install.bat`, `scripts/install.sh` —
   owner directive OD-ALLINONE-01 item 2.4). The install scripts verify the
   wheel against `ottp-update.sha256` BEFORE pip sees it, so the pin asset
   and the scripts must ship together. End-user flow: download the release
   assets, run `install.bat` (Windows) or `sh install.sh` (POSIX) — venv ->
   verified wheel -> `ottp up` -> the MCP config snippet is printed.
4. Nothing else. The mechanism verifies, applies, restarts, and logs.

## Cloudflare Durable Object deployment (DORMANT track)

The DO Worker has no in-place code update path — the Worker code updates
by redeploy (`wrangler deploy`). The deployment runbook
(`deploy/cloudflare/README.md`) covers it. The Cloudflare track is
DORMANT per OD-ALLINONE-01 item 5 (no redeploys / verification cycles
while dormant; the wire format + registry contracts stay unchanged for a
possible re-activation). This module serves the process deployments
(the standalone forum deployments + every third-party deployment).

## Version semantics

PEP 440 ordering: `1.0a1 < 1.0b1 < 1.0rc1 < 1.0`. The updater never
downgrades on its own (an equal or older release is a no-op). Release
tags follow `vX.Y.Z[-pre]` (e.g. `v0.3.0-alpha.3`).
