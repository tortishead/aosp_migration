"""Classify every project of the downstream tree against the AOSP base and target manifests."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from . import manifest as mf
from .config import Config

# categories
AOSP = "aosp"                          # AOSP project present downstream, exists in target
DOWNSTREAM_ONLY = "downstream_only"    # project not in AOSP base (vendor/oem/soc additions)
REMOVED_DOWNSTREAM = "removed_downstream"  # in AOSP base, removed by downstream
REMOVED_UPSTREAM = "removed_upstream"  # used downstream, gone in AOSP target
NEW_UPSTREAM = "new_upstream"          # new in AOSP target
DROPPED = "dropped"                    # excluded by policy (drop_paths)
VENDOR = "vendor"                      # SoC vendor project (e.g. vendor/qcom/*) found in the vendor
                                       # base manifest: OEM delta is migrated onto the vendor target


@dataclass
class ProjectPlan:
    path: str                 # downstream path (or target path for new_upstream)
    category: str
    src_name: str | None = None
    aosp_name: str | None = None
    src_revision: str | None = None
    base_revision: str | None = None
    target_path: str | None = None
    target_revision: str | None = None
    origin: str = "aosp"          # where base/target come from: aosp | vendor
    vendor_name: str | None = None
    vendor_target_revision: str | None = None  # vendor's new revision of an AOSP project (QSSI drop)
    note: str = ""

    def to_dict(self):
        return asdict(self)


def build(cfg: Config, src: mf.Manifest | None = None, base: mf.Manifest | None = None,
          target: mf.Manifest | None = None) -> list[ProjectPlan]:
    src = src or mf.parse(cfg.src_manifest)
    base = base or mf.parse(cfg.base_manifest)
    target = target or mf.parse(cfg.target_manifest)

    vbase = vtarget = None
    if cfg.vendor.get("base_manifest"):
        vbase = mf.parse(cfg.vendor["base_manifest"])
    if cfg.vendor.get("target_manifest"):
        vtarget = mf.parse(cfg.vendor["target_manifest"])
    vbase_by_name = {p.name: p for p in vbase.projects.values()} if vbase else {}
    vtarget_by_name = {p.name: p for p in vtarget.projects.values()} if vtarget else {}

    def vendor_lookup(man, by_name, path, vname):
        if man is None:
            return None
        return man.projects.get(path) or by_name.get(vname)

    base_by_name = {p.name: p for p in base.projects.values()}
    target_by_name = {p.name: p for p in target.projects.values()}
    plans: list[ProjectPlan] = []
    matched_base: set[str] = set()

    for path, sp in sorted(src.projects.items()):
        aname = cfg.aosp_name(sp.name)
        bp = base.projects.get(path) or base_by_name.get(aname)
        plan = ProjectPlan(path=path, category="", src_name=sp.name,
                           src_revision=src.effective_revision(sp))
        vname = cfg.vendor_name(sp.name)
        vbp = vendor_lookup(vbase, vbase_by_name, path, vname)
        vtp = vendor_lookup(vtarget, vtarget_by_name, path, vname)
        if bp is None:
            if cfg.is_dropped(path):
                plan.category = DROPPED
            elif vbp is not None:
                plan.category, plan.origin, plan.vendor_name = VENDOR, "vendor", vbp.name
                plan.aosp_name = vbp.name
                plan.base_revision = vbase.effective_revision(vbp)
                if vtp is not None:
                    plan.target_path = vtp.path
                    plan.target_revision = vtarget.effective_revision(vtp)
                else:
                    plan.note = f"{cfg.vendor['name']} target manifest missing or lacks this project"
            else:
                plan.category = DOWNSTREAM_ONLY
            plans.append(plan)
            continue
        if vtp is not None:
            plan.vendor_name = vtp.name
            plan.vendor_target_revision = vtarget.effective_revision(vtp)
        matched_base.add(bp.path)
        plan.aosp_name = bp.name
        plan.base_revision = base.effective_revision(bp) or cfg.base_ref
        tp = target_by_name.get(bp.name) or target.projects.get(bp.path)
        if cfg.is_dropped(path):
            plan.category = DROPPED
        elif tp is None:
            plan.category = REMOVED_UPSTREAM
            plan.note = "project no longer exists in the AOSP target manifest"
        else:
            plan.category = AOSP
            plan.target_path = tp.path
            plan.target_revision = target.effective_revision(tp) or cfg.target_ref
            if tp.path != path:
                plan.note = f"moved upstream: {path} -> {tp.path}"
        plans.append(plan)

    target_names_used = {pl.aosp_name for pl in plans if pl.aosp_name}
    for path, bp in sorted(base.projects.items()):
        if path in matched_base:
            continue
        tp = target_by_name.get(bp.name)
        plans.append(ProjectPlan(
            path=path, category=REMOVED_DOWNSTREAM, aosp_name=bp.name,
            base_revision=base.effective_revision(bp),
            target_path=tp.path if tp else None,
            note="" if tp else "also removed upstream"))
        target_names_used.add(bp.name)

    for path, tp in sorted(target.projects.items()):
        if tp.name in target_names_used or tp.name in base_by_name:
            continue
        plans.append(ProjectPlan(path=path, category=NEW_UPSTREAM, aosp_name=tp.name,
                                 target_path=path, target_revision=target.effective_revision(tp)))
    return plans


def summarize(plans: list[ProjectPlan]) -> dict[str, int]:
    out: dict[str, int] = {}
    for p in plans:
        out[p.category] = out.get(p.category, 0) + 1
    return dict(sorted(out.items()))
