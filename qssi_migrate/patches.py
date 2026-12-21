"""Extract and classify the downstream patch stack of one project.

Downstream commits = non-merge commits reachable from the downstream HEAD but not from the
AOSP base or AOSP target release. Each one is then classified:

  carry        replay it onto the target
  upstreamed   already in the target (same Gerrit Change-Id or identical patch-id)
  cancelled    reverted later in the same stack (revert pair)
  dropped      its provenance layer has policy "drop"
  report       its provenance layer has policy "report" (not replayed, listed for review)
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

from .config import Config
from .git import Git
from .workspace import BASE, DOWNSTREAM, TARGET, VENDOR_TARGET


@dataclass
class Patch:
    sha: str
    subject: str
    author: str
    email: str
    change_id: str | None
    layer: str | None
    status: str = "carry"
    reason: str = ""
    files: list[str] = field(default_factory=list)
    # filled by replay
    result: str | None = None          # applied | resolved | empty | conflict | skipped
    resolved_by: str | None = None
    new_sha: str | None = None
    conflict_files: list[str] = field(default_factory=list)
    detail: str = ""

    def to_dict(self):
        return asdict(self)


@dataclass
class PatchStack:
    path: str
    downstream: str
    base: str
    target: str
    merges_in_range: int
    patches: list[Patch]
    upstream_commits: int

    def carry(self) -> list[Patch]:
        return [p for p in self.patches if p.status == "carry"]

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for p in self.patches:
            out[p.status] = out.get(p.status, 0) + 1
        return out

    def to_dict(self):
        d = asdict(self)
        d["counts"] = self.counts()
        return d


def analyze(cfg: Config, path: str, g: Git) -> PatchStack:
    d, b, t = (g.rev_parse(r) for r in (DOWNSTREAM, BASE, TARGET))
    if not (d and b and t):
        raise RuntimeError(f"{path}: workspace refs missing (run analyze after prepare)")
    rng = [d, f"^{b}", f"^{t}"]
    commits = g.log("--no-merges", "--topo-order", "--reverse", *rng)
    merges = g.count("--merges", *rng)
    upstream_range = [t, f"^{b}"]
    upstream_count = g.count(*upstream_range)

    patches: list[Patch] = []
    for c in commits:
        layer = cfg.classify_layer(c.author_email, c.subject)
        patches.append(Patch(sha=c.sha, subject=c.subject, author=c.author_name,
                             email=c.author_email, change_id=c.change_id,
                             layer=layer.name if layer else None,
                             files=g.files_changed(c.sha)))
    by_sha = {p.sha: p for p in patches}

    # 1. revert pairs inside the stack
    for c in commits:
        rv = c.reverts
        if not rv:
            continue
        target_sha = next((s for s in by_sha if s.startswith(rv)), None)
        if target_sha and by_sha[target_sha].status == "carry" and by_sha[c.sha].status == "carry":
            by_sha[target_sha].status = by_sha[c.sha].status = "cancelled"
            by_sha[target_sha].reason = f"reverted by {c.sha[:12]}"
            by_sha[c.sha].reason = f"reverts {target_sha[:12]}"

    # 2. already upstream: Change-Id match (cheap), then patch-id on the touched files only
    pending = [p for p in patches if p.status == "carry"]
    if pending and upstream_count:
        up_change_ids = {}
        for uc in g.log(*upstream_range):
            if uc.change_id:
                up_change_ids.setdefault(uc.change_id, uc.sha)
        for p in pending:
            if p.change_id and p.change_id in up_change_ids:
                p.status, p.reason = "upstreamed", f"Change-Id in target ({up_change_ids[p.change_id][:12]})"
        pending = [p for p in pending if p.status == "carry"]
        if pending:
            touched = sorted({f for p in pending for f in p.files})
            up_pids = {}
            if touched:
                for sha, pid in g.patch_ids(*upstream_range, "--", *touched).items():
                    up_pids.setdefault(pid, sha)
            if up_pids:
                own = g.patch_ids("--no-walk=unsorted", *[p.sha for p in pending])
                for p in pending:
                    pid = own.get(p.sha)
                    if pid and pid in up_pids:
                        p.status, p.reason = "upstreamed", f"identical patch in target ({up_pids[pid][:12]})"

    # 3. informational: carried commits the SoC vendor already ported to its new release
    vt = g.rev_parse(VENDOR_TARGET)
    if vt and vt != t:
        v_ids = {uc.change_id: uc.sha for uc in g.log(vt, f"^{b}") if uc.change_id}
        for p in patches:
            if p.status == "carry" and p.change_id in v_ids:
                p.reason = f"also in {cfg.vendor.get('name', 'vendor')} target ({v_ids[p.change_id][:12]})"

    # 4. layer policy
    for p in patches:
        if p.status != "carry":
            continue
        layer = next((l for l in cfg.layers if l.name == p.layer), None)
        pol = cfg.layer_policy(layer)
        if pol == "drop":
            p.status, p.reason = "dropped", f"layer {p.layer} policy=drop"
        elif pol == "report":
            p.status, p.reason = "report", f"layer {p.layer or 'unclassified'} policy=report"

    return PatchStack(path=path, downstream=d, base=b, target=t, merges_in_range=merges,
                      patches=patches, upstream_commits=upstream_count)
