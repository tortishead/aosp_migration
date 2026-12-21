"""Orchestrates the per-project stages with resumable JSON state under <workdir>/state."""

from __future__ import annotations

import fnmatch
import json
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import inventory as inv
from . import manifest_gen, patches, replay, workspace
from .config import Config


def _state_file(cfg: Config, path: str) -> Path:
    return cfg.workdir / "state" / (path.replace("/", "__") + ".json")


def save_state(cfg: Config, path: str, data: dict) -> None:
    f = _state_file(cfg, path)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data, indent=2))


def load_state(cfg: Config, path: str) -> dict:
    f = _state_file(cfg, path)
    return json.loads(f.read_text()) if f.exists() else {}


def load_states(cfg: Config) -> dict[str, dict]:
    d = cfg.workdir / "state"
    out = {}
    for f in sorted(d.glob("*.json")) if d.exists() else []:
        data = json.loads(f.read_text())
        out[data["path"]] = data
    return out


def run_inventory(cfg: Config) -> list[inv.ProjectPlan]:
    plans = inv.build(cfg)
    cfg.workdir.mkdir(parents=True, exist_ok=True)
    (cfg.workdir / "inventory.json").write_text(json.dumps(
        {"summary": inv.summarize(plans), "projects": [p.to_dict() for p in plans]}, indent=2))
    return plans


def load_inventory(cfg: Config) -> list[inv.ProjectPlan]:
    f = cfg.workdir / "inventory.json"
    if not f.exists():
        return run_inventory(cfg)
    return [inv.ProjectPlan(**p) for p in json.loads(f.read_text())["projects"]]


def _select(plans, only: list[str] | None):
    if not only:
        return plans
    return [p for p in plans if any(fnmatch.fnmatch(p.path, o) for o in only)]


def method_of(cfg: Config, plan: inv.ProjectPlan) -> tuple[str, str]:
    m, why = cfg.method_for(plan.path, downstream_only=plan.category == inv.DOWNSTREAM_ONLY)
    if plan.category == inv.VENDOR and not plan.target_revision and m not in ("drop", "pin"):
        return "pin", "no vendor target revision for this project"
    return m, why


def process_project(cfg: Config, plan: inv.ProjectPlan, do_replay: bool) -> dict:
    t0 = time.time()
    method, why = method_of(cfg, plan)
    st: dict = {"path": plan.path, "category": plan.category, "plan": plan.to_dict(),
                "method": method, "method_reason": why}
    try:
        if method == "drop":
            pass  # excluded from the migrated tree; nothing to fetch
        elif plan.category == inv.AOSP or (plan.category == inv.VENDOR and method != "pin"):
            g = workspace.prepare(cfg, plan)
            stack = patches.analyze(cfg, plan.path, g)
            if do_replay and method in ("replay", "squash", "merge") and stack.carry():
                if method == "replay":
                    r = replay.replay(cfg, g, stack)
                elif method == "squash":
                    r = replay.squash(cfg, g, stack)
                else:
                    r = replay.merge(cfg, g, stack, plan.target_revision or cfg.target_ref)
                st["replay"] = r.to_dict()
            elif do_replay:
                # nothing to carry, or pin/upstream: no new branch
                st["replay"] = {"path": plan.path, "method": method, "applied": 0, "resolved": 0,
                                "empty": 0, "conflicts": 0, "not_attempted": 0, "resolved_by": {},
                                "head": None, "branch": None, "stopped": False}
            st["stack"] = stack.to_dict()
        elif plan.category == inv.REMOVED_UPSTREAM:
            # nothing to replay onto; still report what downstream carries on top of the base
            try:
                as_base = inv.ProjectPlan(**{**plan.to_dict(), "target_revision": plan.base_revision})
                g = workspace.prepare(cfg, as_base)
                st["stack"] = patches.analyze(cfg, plan.path, g).to_dict()
            except Exception as e:  # base not fetchable: only flag it
                workspace.prepare(cfg, plan, need_aosp=False)
                st["note"] = f"could not analyze: {e}"
        elif plan.category in (inv.DOWNSTREAM_ONLY, inv.VENDOR):
            workspace.prepare(cfg, plan, need_aosp=False)
        st["status"] = "ok"
    except Exception as e:
        st["status"] = "error"
        st["error"] = f"{e}"
        st["traceback"] = traceback.format_exc()[-4000:]
    st["seconds"] = round(time.time() - t0, 2)
    save_state(cfg, plan.path, st)
    return st


def run_projects(cfg: Config, plans: list[inv.ProjectPlan], do_replay: bool = True,
                 only: list[str] | None = None, force: bool = False, progress=print) -> dict[str, dict]:
    todo = [p for p in _select(plans, only)
            if p.category in (inv.AOSP, inv.VENDOR, inv.DOWNSTREAM_ONLY, inv.REMOVED_UPSTREAM)]
    results: dict[str, dict] = {}
    pending = []
    for p in todo:
        old = load_state(cfg, p.path)
        if not force and old.get("status") == "ok" and old.get("method") == method_of(cfg, p)[0] \
                and (not do_replay or "replay" in old or p.category not in (inv.AOSP, inv.VENDOR)):
            results[p.path] = old
        else:
            pending.append(p)
    progress(f"[projects] {len(pending)} to process, {len(results)} cached, jobs={cfg.jobs}")
    with ThreadPoolExecutor(max_workers=max(1, cfg.jobs)) as ex:
        futs = {ex.submit(process_project, cfg, p, do_replay): p for p in pending}
        for n, f in enumerate(as_completed(futs), 1):
            st = f.result()
            results[st["path"]] = st
            rp = st.get("replay", {})
            progress(f"[{n}/{len(pending)}] {st['path']} ({st.get('method')}): {st['status']}"
                     + (f" applied={rp.get('applied')} resolved={rp.get('resolved')} "
                        f"conflicts={rp.get('conflicts')}" if rp else "")
                     + (f" ({st.get('error')})" if st["status"] == "error" else ""))
    return results


def run_manifest(cfg: Config, plans: list[inv.ProjectPlan]) -> dict:
    out = cfg.workdir / "out" / "migrated.xml"
    summary = manifest_gen.generate(cfg, plans, load_states(cfg), out)
    summary["file"] = str(out)
    (cfg.workdir / "out" / "manifest-summary.json").write_text(json.dumps(summary, indent=2))
    return summary


def run_scan(cfg: Config, plans: list[inv.ProjectPlan], autofix: bool = False) -> list[dict]:
    """Scan downstream-owned code: files touched by carried patches in migrated worktrees,
    and whole downstream-only / pinned projects."""
    from .git import Git
    from .rules import engine

    rules = engine.load_rules(cfg.rule_files, cfg.path.parent)
    states = load_states(cfg)
    findings = []
    for pl in plans:
        st = states.get(pl.path)
        if not st or st.get("status") != "ok" or st.get("method") == "drop":
            continue
        wt = workspace.worktree_dir(cfg, pl.path)
        rp = st.get("replay") or {}
        if pl.category in (inv.AOSP, inv.VENDOR) and wt.exists() and rp.get("head"):
            root = wt
            files = sorted({f for p in st.get("stack", {}).get("patches", [])
                            if p["status"] == "carry" and p.get("result") not in ("conflict", "empty",
                                                                                   "not_attempted")
                            for f in p["files"]})
        elif pl.category in (inv.DOWNSTREAM_ONLY, inv.VENDOR) or st.get("method") == "pin":
            src = cfg.src_location(pl.src_name or pl.path, pl.path)
            if not src or not Path(src).exists():
                continue
            root = Path(src)
            files = Git(root).out("ls-files").splitlines()
        else:
            continue
        findings += [f.to_dict() for f in engine.scan_files(pl.path, root, files, rules, autofix)]
    out = cfg.workdir / "out" / "findings.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(findings, indent=2))
    return findings
