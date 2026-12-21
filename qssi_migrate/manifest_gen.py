"""Generate the migrated manifest: AOSP target manifest + downstream overrides."""

from __future__ import annotations

import copy
from pathlib import Path

from . import inventory as inv
from . import manifest as mf
from .config import Config


def generate(cfg: Config, plans: list[inv.ProjectPlan], stacks: dict[str, dict],
             out: Path) -> dict:
    """stacks: path -> state dict (has 'stack' with counts, 'replay'). Returns a summary."""
    src = mf.parse(cfg.src_manifest)
    target = mf.parse(cfg.target_manifest)
    m = copy.deepcopy(target)

    o = cfg.downstream_remote
    ds_remote = o.get("remote_name", "downstream")
    ds_fetch = o.get("fetch")
    if ds_fetch:
        m.remotes[ds_remote] = mf.Remote(ds_remote, ds_fetch, o.get("review"))
    summary = {"overridden": [], "unchanged": 0, "added": [], "removed": [], "omitted": []}

    def copy_src_remote(sp: mf.Project) -> str | None:
        rname = src.effective_remote(sp)
        if rname and rname not in m.remotes and rname in src.remotes:
            m.remotes[rname] = copy.deepcopy(src.remotes[rname])
        return rname

    summary["failed"] = []
    summary["partial"] = []
    summary["pinned"] = []
    summary["methods"] = {}

    def use_downstream(tp: mf.Project, sp: mf.Project, revision: str, upstream: str | None):
        tp.name = sp.name
        tp.remote = ds_remote if ds_fetch else copy_src_remote(sp)
        tp.revision = revision
        tp.upstream = upstream

    for pl in plans:
        st = stacks.get(pl.path, {})
        method = st.get("method") or cfg.method_for(pl.path, pl.category == inv.DOWNSTREAM_ONLY)[0]
        if pl.category in (inv.AOSP, inv.VENDOR, inv.DOWNSTREAM_ONLY):
            summary["methods"][method] = summary["methods"].get(method, 0) + 1
        if pl.category == inv.VENDOR:
            # vendor project: not in the AOSP manifest; take the downstream entry and point it at
            # the migrated branch (or keep the downstream revision when pinned/failed)
            if method == "drop":
                summary["omitted"].append(pl.path)
                continue
            sp = copy.deepcopy(src.projects[pl.path])
            sp.remote = ds_remote if ds_fetch else copy_src_remote(sp)
            rp = st.get("replay", {})
            if method in ("replay", "squash", "merge") and rp.get("head") and \
                    rp.get("applied", 0) + rp.get("resolved", 0) > 0:
                sp.revision, sp.upstream = cfg.branch, pl.target_revision
                if pl.target_path:
                    sp.path = pl.target_path
                summary["overridden"].append(sp.path)
            else:
                sp.revision = src.effective_revision(sp)
                failed = method in ("replay", "squash", "merge") and rp.get("conflicts")
                summary["failed" if failed else "pinned"].append(sp.path)
            m.projects[sp.path] = sp
            continue
        if pl.category == inv.AOSP:
            tp = m.projects.get(pl.target_path)
            if tp is None:
                continue
            rp = st.get("replay", {})
            landed = rp.get("applied", 0) + rp.get("resolved", 0)
            if method == "drop":
                m.projects.pop(pl.target_path)
                summary["omitted"].append(pl.target_path)
            elif method == "upstream":
                summary["unchanged"] += 1
            elif method == "pin":
                sp = src.projects[pl.path]
                use_downstream(tp, sp, src.effective_revision(sp), None)
                if pl.target_path != pl.path:
                    tp.path = pl.target_path
                summary["pinned"].append(pl.target_path)
            elif rp.get("conflicts") and (rp.get("head") is None or not landed):
                # nothing landed (or merge/squash aborted): vanilla AOSP in the manifest until
                # fixed, and reported as failed so no downstream change is lost silently
                summary["failed"].append(pl.target_path)
            elif landed:
                use_downstream(tp, src.projects[pl.path], cfg.branch, pl.target_revision)
                summary["overridden"].append(pl.target_path)
                if rp.get("conflicts"):
                    summary["partial"].append(pl.target_path)
            else:
                summary["unchanged"] += 1
        elif pl.category == inv.DOWNSTREAM_ONLY:
            if method == "drop":
                summary["omitted"].append(pl.path)
                continue
            sp = copy.deepcopy(src.projects[pl.path])
            sp.remote = copy_src_remote(sp)
            sp.revision = src.effective_revision(sp)
            m.projects[sp.path] = sp
            summary["added"].append(sp.path)
        elif pl.category == inv.REMOVED_DOWNSTREAM and pl.target_path:
            if o.get("keep_downstream_removals", True):
                m.projects.pop(pl.target_path, None)
                summary["removed"].append(pl.target_path)
        elif pl.category in (inv.DROPPED, inv.REMOVED_UPSTREAM):
            summary["omitted"].append(pl.path)

    mf.write(m, out, comment=f"generated by qssi-migrate: {cfg.name} "
                             f"({cfg.base_ref} -> {cfg.target_ref})")
    return summary
