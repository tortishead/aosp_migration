# Evaluating Devin against qssi-migrate (and other solutions)

Goal: a fair, repeatable comparison on the real task. The task is to migrate the OEM QSSI
(AOSP 16 + Qualcomm + OEM) to Google AOSP 17, so that it builds for Cuttlefish and passes CTS
with no regressions against vanilla AOSP 17.

## 1. Same inputs for every contender

Freeze these and hand the identical set to each tool. Record their hashes.

| input | example |
|---|---|
| downstream tree | `repo manifest -r` of the OEM QSSI 16 tree (pinned SHAs) |
| AOSP base / target | AOSP 16 release manifest the QSSI is based on, AOSP 17 release manifest |
| Qualcomm releases | LA.QSSI.16.x manifest (and the 17.x one if available) |
| policy | which layers to carry (QC + OEM), which projects to drop |
| test definition | lunch target, CTS module list, vanilla-AOSP-17 baseline `test_result.xml` |
| budget | wall-clock limit, compute, LLM/ACU spend limit, allowed human interventions |

Tell Devin the policy in plain words: carry all Qualcomm and OEM changes, keep one commit per
downstream change where possible, don't rewrite upstream code, and produce a manifest.

## 2. Deliverable from each contender

- One branch per migrated project, pushed to a scratch Gerrit/Git server.
- A manifest (`repo manifest` format) that points at those branches.

`qssi-migrate` writes `work/out/migrated.xml` and pushes with `qssi-migrate push --yes`.

## 3. Measure

Run everything below with the same scripts for every contender, so that the harness itself is
not a variable.

```bash
# patch-level correctness, per project (needs this tool's analysis of the inputs)
qssi-migrate -c migration.toml compare devin.xml --label devin     # -> work/out/compare-devin.json

# build + CTS on each contender's tree (assemble from its manifest, or repo sync it)
repo init -u <scratch>/manifest -b devin && repo sync     # contender tree
qssi-migrate -c migration.toml build --tree <tree> --fix-iterations 0
qssi-migrate -c migration.toml cf-start --tree <tree>
qssi-migrate -c migration.toml cts --tree <tree> --baseline baselines/vanilla/test_result.xml
qssi-migrate cts-compare baselines/vanilla/test_result.xml <tree-results>/test_result.xml
```

### Scorecard

| metric | source | better |
|---|---|---|
| patches to carry (ground truth) | `report.json` metrics.patches_to_carry | – |
| **patch coverage**: carried commits that landed | `compare-*.json` *_patches_landed / patches_to_carry | higher |
| false carries: upstreamed/reverted commits re-applied | diff the landed sets against `upstreamed`/`cancelled` | lower |
| unresolved conflicts / projects needing a human | report "needs attention" | lower |
| **builds** (first try / after fix loop) | `build.json` | yes |
| **CTS regressions vs vanilla AOSP 17** | `cts.json` comparison.counts.regressions | lower |
| CTS incomplete modules | comparison.counts.incomplete_modules | lower |
| review size: AI-written lines and commits | `git log --grep Migration-Resolved-By` / diffstat | lower, for the same coverage |
| wall-clock, compute, LLM/ACU cost | your logs and billing | lower |
| reproducibility: rerun gives the same trees | run twice, `compare` run1 vs run2 | identical |
| human interventions | count manual steps | lower |

Patch coverage and CTS regressions are the two headline numbers. Use the rest to explain them.

## 4. Make it fair

- Run `qssi-migrate` in two modes: `--no-llm` (deterministic floor), then the full chain.
  The difference between them is what the AI layer is worth.
- The `command` resolver strategy and the `fixer = "command"` build hook can call **any** agent.
  This lets you put Devin, or another agent, at exactly the same decision points: same pipeline,
  only the resolver differs. That gives a clean A/B on conflict-resolution quality, which is the
  part that actually needs intelligence.
- Use a "golden subset" for a fast loop. Take ~10 projects with known-hard stacks: `frameworks/base`,
  `packages/services/Car`, `system/sepolicy`, `frameworks/av`, a `vendor/qcom/*` HAL, and
  `device/<oem>/qssi`. Have a human produce a reference migration for them once, then score each
  contender's result against the reference (tree diff + build + CTS for the affected modules).
- Score the full tree only at the end. It costs hours of build and CTS time per contender.

## 5. Things to watch in the results

- Merge commits in the downstream history (`merges⚠` column) can hide "evil merge" conflict
  fixes. Neither cherry-picks nor agents see them unless they look.
- `removed_upstream` projects need a product decision. Don't count them as tool failures.
- Changes to the vendor interface (FCM level, sepolicy API level, HIDL→AIDL) are product
  decisions too. The scan lists them; check whether a contender "fixed" them by silently bumping
  levels.
