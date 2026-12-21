"""Migration paths that produce a new branch for one project.

  replay   cherry-pick every carried downstream patch onto the AOSP target (default).
           Best history and review granularity; most conflict rounds.
  squash   fold the carried patches into ONE commit on top of the AOSP base, then
           cherry-pick that onto the target: a single 3-way conflict round per file.
           Good for huge, churny stacks (e.g. frameworks/base) when history is not needed.
  merge    merge the AOSP target into the downstream branch (how SoC vendors usually do
           it). Keeps downstream history and SHAs; one big merge commit to review.

(`pin`, `upstream` and `drop` need no git work; they are handled in the pipeline/manifest.)
"""

from __future__ import annotations

import shutil
from dataclasses import asdict, dataclass, field

from . import resolver as rs
from .config import Config
from .git import Git
from .patches import PatchStack
from .workspace import BASE, DOWNSTREAM, TARGET, worktree_dir

PICK_CHAIN = ("override", "strategies", "llm", "agent", "command")
WHOLE_CHAIN = ("llm", "agent", "command")  # strategies that make sense for squash/merge


@dataclass
class ReplayResult:
    path: str
    branch: str
    head: str | None
    method: str = "replay"
    applied: int = 0
    resolved: int = 0
    empty: int = 0
    conflicts: int = 0
    not_attempted: int = 0
    resolved_by: dict = field(default_factory=dict)
    stopped: bool = False
    conflict_files: list = field(default_factory=list)
    detail: str = ""

    def to_dict(self):
        return asdict(self)


def _ensure_worktree(cfg: Config, g: Git, path: str, start: str) -> Git:
    wt = worktree_dir(cfg, path)
    if wt.exists():
        g.run("worktree", "remove", "--force", str(wt), check=False)
        shutil.rmtree(wt, ignore_errors=True)
    g.run("worktree", "prune")
    wt.parent.mkdir(parents=True, exist_ok=True)
    g.run("worktree", "add", "--quiet", "--force", "-B", cfg.branch, str(wt), start)
    return Git(wt)


def _amend_trailer(w: Git, key: str, value: str) -> None:
    w.run("commit", "--quiet", "--amend", "--no-edit", "--trailer", f"{key}: {value}")


def _op_in_progress(w: Git) -> str | None:
    for ref in ("CHERRY_PICK_HEAD", "MERGE_HEAD"):
        if w.run("rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0:
            return ref
    return None


def _continue(w: Git) -> None:
    op = _op_in_progress(w)
    if op == "CHERRY_PICK_HEAD":
        w.run("-c", "core.editor=true", "cherry-pick", "--continue")
    elif op == "MERGE_HEAD":
        w.run("commit", "--quiet", "--no-edit")


def _save_conflict(cfg: Config, w: Git, path: str, name: str, header: str) -> None:
    d = cfg.workdir / "conflicts" / path
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.diff").write_text(header + w.out("diff"))


def run_chain(cfg: Config, w: Git, ctx: rs.Ctx, allowed: tuple[str, ...]) -> str | None:
    """Try the configured resolver chain; returns the winning strategy or None.
    On success the operation (pick/merge) is concluded with a commit."""
    before = w.rev_parse("HEAD")
    for name in cfg.resolver.get("chain", []):
        fn = rs.STRATEGIES.get(name)
        if fn is None or name not in allowed:
            continue
        try:
            ok = fn(w, ctx)
        except Exception as e:  # a broken strategy must not kill the run
            ctx.cfg_resolver["_last_detail"] = f"{name} crashed: {e}"
            ok = False
        if ok:
            if _op_in_progress(w):
                good, log = rs.verify(w, ctx)
                if not good:
                    ctx.cfg_resolver["_last_detail"] = f"{name} resolution failed verify: {log}"
                    w.run("checkout", "--merge", "--", ".", check=False)
                    continue
                _continue(w)
            return name
        if not _op_in_progress(w) and w.rev_parse("HEAD") == before and ctx.mode != "merge":
            rs._restart_pick(w, ctx)  # strategy aborted the pick: restore it for the next one
    return None


def _abort(w: Git, before: str) -> None:
    op = _op_in_progress(w)
    if op == "CHERRY_PICK_HEAD":
        w.run("cherry-pick", "--abort", check=False)
    elif op == "MERGE_HEAD":
        w.run("merge", "--abort", check=False)
    w.run("reset", "--hard", "--quiet", before)


def _ctx(cfg: Config, w: Git, path: str, sha: str, subject: str, mode: str,
         pick_args: list[str], base_sha: str | None = None) -> rs.Ctx:
    return rs.Ctx(project=path, worktree=w.path, sha=sha, subject=subject,
                  cherry_pick_args=pick_args, cfg_resolver=dict(cfg.resolver),
                  overrides_dir=cfg.overrides_dir, cfg_llm=cfg.llm, mode=mode, base_sha=base_sha)


# ---------------------------------------------------------------------------
def replay(cfg: Config, g: Git, stack: PatchStack) -> ReplayResult:
    w = _ensure_worktree(cfg, g, stack.path, TARGET)
    res = ReplayResult(path=stack.path, branch=cfg.branch, head=None, method="replay")
    pick_args = ["-x"] if cfg.cherry_pick_x else []
    shutil.rmtree(cfg.workdir / "conflicts" / stack.path, ignore_errors=True)

    for idx, p in enumerate(stack.carry()):
        if res.stopped:
            p.result, res.not_attempted = "not_attempted", res.not_attempted + 1
            continue
        before = w.rev_parse("HEAD")
        if w.run("cherry-pick", *pick_args, p.sha, check=False).returncode == 0:
            p.result, p.new_sha = "applied", w.rev_parse("HEAD")
            res.applied += 1
            continue
        conflicts = w.conflicted_files()
        if not conflicts and not w.has_staged_changes():
            w.run("cherry-pick", "--skip", check=False)  # already present in the target
            p.result, p.detail = "empty", "no changes left after applying onto target"
            res.empty += 1
            continue
        winner = None
        if not conflicts:  # rerere replayed a recorded resolution
            _continue(w)
            winner = "rerere"
        else:
            p.conflict_files = conflicts
            _save_conflict(cfg, w, stack.path, f"{idx:04d}-{p.sha[:12]}",
                           f"# {p.sha} {p.subject}\n# conflicts: {' '.join(conflicts)}\n")
            ctx = _ctx(cfg, w, stack.path, p.sha, p.subject, "pick", pick_args)
            winner = run_chain(cfg, w, ctx, PICK_CHAIN)
            p.detail = ctx.cfg_resolver.get("_last_detail", "" if winner else "no strategy could resolve")
        if winner:
            _amend_trailer(w, "Migration-Resolved-By", winner)
            p.result, p.resolved_by, p.new_sha = "resolved", winner, w.rev_parse("HEAD")
            res.resolved += 1
            res.resolved_by[winner] = res.resolved_by.get(winner, 0) + 1
            continue
        p.result = "conflict"
        res.conflicts += 1
        res.conflict_files += conflicts
        if cfg.on_conflict == "stop":
            res.stopped = True  # leave the conflict in the worktree for a human
        else:
            _abort(w, before)
    res.head = w.rev_parse("HEAD")
    return res


# ---------------------------------------------------------------------------
def squash(cfg: Config, g: Git, stack: PatchStack) -> ReplayResult:
    res = ReplayResult(path=stack.path, branch=cfg.branch, head=None, method="squash")
    carry = stack.carry()
    shutil.rmtree(cfg.workdir / "conflicts" / stack.path, ignore_errors=True)
    # 1. build the squashed commit on top of the AOSP base, from the carried patches only
    w = _ensure_worktree(cfg, g, stack.path, BASE)
    folded, note = 0, ""
    for p in carry:
        if w.run("cherry-pick", "--no-commit", p.sha, check=False).returncode != 0 or w.conflicted_files():
            folded = -1
            break
        folded += 1
    if folded < 0 or not w.has_staged_changes():
        # carried patches do not apply on the configured base (downstream is based on another
        # tag): fall back to the full downstream delta against the base
        w.run("reset", "--hard", "--quiet", BASE)
        w.run("checkout", stack.downstream, "--", ".")
        w.run("add", "-A")
        note = "carried patches do not apply on the AOSP base; squashed the full downstream delta " \
               "(includes dropped/upstreamed/report commits)"
    msg = (f"[migration] squashed downstream delta of {stack.path}\n\n"
           f"{len(carry)} downstream commits folded into one for the AOSP target:\n"
           + "".join(f"  {p.sha[:12]} {p.subject}\n" for p in carry))
    if not w.has_staged_changes():
        res.head = stack.target
        res.detail = "nothing to squash"
        _ensure_worktree(cfg, g, stack.path, TARGET)
        return res
    w.run("commit", "--quiet", "-m", msg)
    squashed = w.rev_parse("HEAD")
    g.run("update-ref", "refs/migration/squashed", squashed)
    # 2. cherry-pick the squashed commit onto the target (3-way, base = AOSP base)
    w = _ensure_worktree(cfg, g, stack.path, TARGET)
    before = w.rev_parse("HEAD")
    res.detail = note
    if w.run("cherry-pick", squashed, check=False).returncode == 0:
        res.applied = len(carry)
    elif not w.conflicted_files() and not w.has_staged_changes():
        w.run("cherry-pick", "--skip", check=False)
        res.empty = len(carry)
    else:
        conflicts = w.conflicted_files()
        res.conflict_files = conflicts
        _save_conflict(cfg, w, stack.path, "squashed", f"# squashed delta\n# conflicts: {' '.join(conflicts)}\n")
        ctx = _ctx(cfg, w, stack.path, squashed, "squashed downstream delta", "squash", [])
        winner = run_chain(cfg, w, ctx, WHOLE_CHAIN)
        res.detail = " ".join(filter(None, [note, ctx.cfg_resolver.get("_last_detail", "")]))
        if winner:
            _amend_trailer(w, "Migration-Resolved-By", winner)
            res.resolved, res.resolved_by = len(carry), {winner: 1}
        else:
            res.conflicts = len(carry)  # counters are in patches, comparable across methods
            if cfg.on_conflict == "stop":
                res.stopped = True
            else:
                _abort(w, before)
    outcome = "squashed" if (res.applied or res.resolved) else ("conflict" if res.conflicts else "empty")
    for p in carry:
        p.result = outcome
    # an aborted squash produces no usable branch
    res.head = None if (res.conflicts and not res.stopped) else w.rev_parse("HEAD")
    return res


# ---------------------------------------------------------------------------
def merge(cfg: Config, g: Git, stack: PatchStack, target_label: str) -> ReplayResult:
    res = ReplayResult(path=stack.path, branch=cfg.branch, head=None, method="merge")
    shutil.rmtree(cfg.workdir / "conflicts" / stack.path, ignore_errors=True)
    w = _ensure_worktree(cfg, g, stack.path, DOWNSTREAM)
    before = w.rev_parse("HEAD")
    r = w.run("merge", "--no-ff", "--no-edit", "-m", f"Merge AOSP {target_label} into {stack.path}",
              TARGET, check=False)
    carry = stack.carry()
    if r.returncode == 0:
        res.applied = len(carry)
    else:
        conflicts = w.conflicted_files()
        if not conflicts and _op_in_progress(w):  # rerere resolved everything
            _continue(w)
            res.resolved, res.resolved_by = len(carry), {"rerere": 1}
        else:
            res.conflict_files = conflicts
            _save_conflict(cfg, w, stack.path, "merge", f"# merge {target_label}\n# conflicts: {' '.join(conflicts)}\n")
            ctx = _ctx(cfg, w, stack.path, stack.downstream, "merge", "merge", [], base_sha=stack.base)
            winner = run_chain(cfg, w, ctx, WHOLE_CHAIN)
            res.detail = ctx.cfg_resolver.get("_last_detail", "")
            if winner:
                _amend_trailer(w, "Migration-Resolved-By", winner)
                res.resolved, res.resolved_by = len(carry), {winner: 1}
            else:
                res.conflicts = len(carry)  # counters are in patches, comparable across methods
                if cfg.on_conflict == "stop":
                    res.stopped = True
                else:
                    _abort(w, before)
    for p in carry:
        p.result = "merged" if (res.applied or res.resolved) else "conflict"
    # a failed, aborted merge produces no usable branch
    res.head = None if (res.conflicts and not res.stopped) else w.rev_parse("HEAD")
    return res
