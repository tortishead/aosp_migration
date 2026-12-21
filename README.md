# qssi-migrate

Migrates a downstream Android system tree — an OEM **QSSI** made of AOSP 16, Qualcomm changes
and OEM changes — to **Google AOSP 17**. Then it builds the result for **Cuttlefish** and runs
**CTS** against a vanilla-AOSP-17 baseline.

The orchestration is a deterministic, resumable Python pipeline. An LLM (GitHub Copilot, via the
Copilot SDK) is called at only two points where judgment is needed:

- resolving conflicts that git cannot resolve, and
- an optional build-fix loop.

Every AI change lands as a separate, labelled commit (`Migration-Resolved-By:` /
`Migration-Fixed-By:`), so it can be reviewed and measured.

```
 OEM QSSI 16 tree ─┐
 AOSP 16/17 mfst ──┼─▶ inventory ─▶ analyze ─▶ migrate (per project) ─▶ scan ─▶ manifest ─▶ report
 Qualcomm 16/17 ───┘    classify     patch       replay | squash | merge        A17       migrated.xml
                        projects     stack       pin | upstream | drop          checks
                                       │               │
                                       │        conflicts: override → strategies → llm → agent → command
                                       ▼
                   assemble into AOSP 17 tree ─▶ build (+agent fix loop) ─▶ Cuttlefish ─▶ CTS ─▶ diff vs vanilla
```

## What it does, per project

**1. Inventory** (manifests only). Every project in the downstream manifest is classified against
the AOSP 16 and AOSP 17 manifests, and optionally against Qualcomm's QSSI 16/17 manifests:

| category | meaning | handling |
|---|---|---|
| `aosp` | AOSP project, still in AOSP 17 (path moves detected) | migrate the downstream delta onto AOSP 17 |
| `vendor` | not in AOSP, but in Qualcomm's QSSI manifest (`vendor/qcom/*`, …) | migrate the OEM delta onto Qualcomm's 17 revision (pinned if there is none) |
| `downstream_only` | OEM-only project (`vendor/<oem>/*`) | kept at its revision (`pin`), scanned |
| `removed_upstream` | downstream uses it, gone in AOSP 17 | patches listed, flagged for a decision |
| `removed_downstream` | OEM removed an AOSP project | removed again in AOSP 17 |
| `new_upstream` | new in AOSP 17 | included |

**2. Patch analysis.** For each project the tool takes the non-merge commits in
`downstream ^aosp16 ^aosp17` and classifies each one:

- `upstreamed`: the same Gerrit Change-Id, or an identical `patch-id`, is already in AOSP 17. Typical for backports.
- `cancelled`: a revert pair inside the stack.
- `carry` / `dropped` / `report`: decided by the commit's **provenance layer** (Qualcomm, OEM, unreleased Google work…). Layers are matched on author email or subject, and each has its own policy.

**3. Migration path, chosen per project** (`[[path]]` rules by glob, or `--method GLOB=METHOD`):

| method | what happens | when |
|---|---|---|
| `replay` (default) | cherry-pick each carried patch onto AOSP 17 (`-x`, rerere, zdiff3) | best review/bisect granularity |
| `squash` | fold the carried patches into one commit on AOSP 16, then port that one commit | huge churny stacks: one conflict round per file |
| `merge` | merge AOSP 17 into the downstream branch | keep downstream SHAs/history (vendor style) |
| `pin` | keep the downstream revision | temporary, not migrated |
| `upstream` | drop the downstream delta, take vanilla AOSP 17 | delta obsolete |
| `drop` | leave the project out | not needed any more |

Example with `frameworks/base`:

```toml
[[path]]
match = "frameworks/base"
method = "squash"
note = "replay produced 40+ conflict rounds; port the delta once"
```
```bash
qssi-migrate -c migration.toml migrate --method 'frameworks/base=merge'   # try another path
```

A merge or squash that cannot be completed is reported as `failed`, and a replay where nothing
landed counts as failed too. Neither is ever silently replaced by vanilla AOSP.

**4. Conflict resolution chain** (`[resolver] chain`, tried in order):

| strategy | what |
|---|---|
| `override` | reviewed replacement patches in `overrides/<path>/<sha>.patch`, from a person or another agent; applied with the original authorship |
| `strategies` | retry the pick with histogram diff, then ignore-whitespace |
| `llm` | Copilot resolves each conflict hunk (sees AOSP 17 side, base, downstream side, and the original patch). Answers are structured JSON gated on confidence; low confidence is rejected |
| `agent` | a Copilot agent session that can only read and write inside that project's worktree (shell off by default). Also handles modify/delete and moved files |
| `command` | any external resolver (`QM_WORKTREE`, `QM_FILES`, `QM_PATCH`, `QM_MODE`, …) |

Optionally, `verify_command` runs after every AI resolution; if it fails, the resolution is rejected.
git rerere is on, so a resolution recorded once is replayed on later runs.

**5. Static Android 17 readiness checks** cover only downstream-owned code: files touched by
carried patches, plus whole OEM/vendor projects. They flag:

- SDK 36 pins, the FCM/vendor API level `202504`, sepolicy API pins
- `bp*a`/`ap*a` release configs, `RELEASE_*` flags, aconfig flag usage
- `Android.mk`, `BUILD_BROKEN_*`, HIDL, old `java_version`, old GKI branches
- **prebuilt `.so` files with LOAD segments aligned below 16 KB**

Rules live in `qssi_migrate/rules/a16_to_a17.toml`; add your own TOML files.

**6. Outputs** in `<workdir>/out`:

- `migrated.xml`: AOSP 17 manifest plus the downstream overrides
- `report.md`, `report.html`, `report.json`: scorecard, per-layer and per-method tables, a "needs attention" list, findings, build, CTS
- `conflicts/<path>/*.diff`: every conflict as git saw it

## Qualcomm + OEM in one QSSI

- Every commit is labelled with its layer, and the report breaks carried / conflicted / dropped down per layer.
- QC commits on AOSP projects are carried by default (`policy = "carry"`).
- QC-owned projects are migrated onto Qualcomm's own new release when `[vendor]` is configured.
  - `as_target = true` (product migration): AOSP projects are rebased on Qualcomm's QSSI 17 revision.
  - `as_target = false` (Google AOSP 17 / Cuttlefish): they are rebased on AOSP 17 with the QC patches replayed, and patches Qualcomm already ported to 17 are annotated.
- `[build] exclude_paths` is only a **Cuttlefish build profile**: QC HAL/display projects can't run
  there, so they are left out of the test build. They are still in `migrated.xml`.

## Install & run

```bash
pip install -e '.[copilot]'          # Copilot SDK (package microsoft-copilot-sdk, Python >= 3.11)
python -m copilot download-runtime   # optional: pre-stage the Copilot runtime
```

Authentication uses the machine's Copilot login, or a token from the environment variable named
in `[llm] github_token_env`. For a run without AI (a deterministic baseline), add `--no-llm`.

```bash
cp examples/qssi-a16-to-a17.toml migration.toml   # edit paths/tags (VERIFY markers)
qssi-migrate -c migration.toml inventory           # what is there, which path each project takes
qssi-migrate -c migration.toml migrate             # analyze + migrate + scan + manifest + report
qssi-migrate -c migration.toml migrate --only 'frameworks/*' --force --method 'frameworks/base=squash'
```

CTS on Cuttlefish needs a Linux host with `/dev/kvm` and the `cuttlefish-base`/`cuttlefish-user` packages:

```bash
repo init -u https://android.googlesource.com/platform/manifest -b android-17.0.0_r1 && repo sync -c -j16
qssi-migrate -c migration.toml assemble --tree /src/aosp-17   # migrated projects into the tree
qssi-migrate -c migration.toml build --tree /src/aosp-17      # m dist cts, agent fix loop if enabled
qssi-migrate -c migration.toml cf-start --tree /src/aosp-17
qssi-migrate -c migration.toml cts --tree /src/aosp-17 --baseline baselines/vanilla/test_result.xml
qssi-migrate -c migration.toml cf-stop --tree /src/aosp-17
qssi-migrate -c migration.toml report
```

**Baseline:** run the same CTS modules once on a *vanilla* AOSP 17 Cuttlefish build (same lunch
target). Regressions are then exactly the tests that fail on the migrated build but pass on
vanilla, so Cuttlefish's own known failures don't count against the migration.

Other commands:

- `scan [--autofix]`
- `manifest`
- `cts-compare A.xml B.xml`
- `compare OTHER.xml --label devin`
- `push [--yes]`: pushes the migration branches. It prints the commands only, unless you pass `--yes`.

## Comparing with Devin (or any other solution)

See [docs/EVALUATION.md](docs/EVALUATION.md). In short:

1. Give both tools the same inputs.
2. Collect Devin's result as a manifest.
3. Run `qssi-migrate compare devin.xml --label devin` to get, per project, identical-tree / patch
   coverage (which downstream commits each side landed).
4. Run the same build + CTS pipeline on both trees and compare the scorecards.

## Development

```bash
pip install -e '.[dev]' && pytest -q
```

The tests build a small synthetic AOSP world (`tests/fixture.py`): upstream repos with
`android-16/17` tags, Qualcomm QSSI 16/17 releases, and a downstream tree. Together they cover
every situation above:

- clean, conflicting and empty picks
- Change-Id and patch-id upstream detection, revert pairs
- QC/OEM/Google layers
- moved, removed and new projects, vendor projects
- all six migration paths and all resolver strategies (the LLM/agent through a fake backend)
- the scan, the report, `compare`, CTS diffs
- Copilot agent confinement

**Status:** the git and migration logic is verified end to end on that fixture. The parts that
need your infrastructure have **not** been run against a real downstream QSSI tree, a live Copilot
org, or a Cuttlefish host. Those parts are AOSP builds, Cuttlefish, cts-tradefed and live Copilot
sessions: their command generation and result parsing are unit-tested, nothing more. Expect to
tune the `VERIFY` values (release tags, lunch target, FCM level) on the first real run.
