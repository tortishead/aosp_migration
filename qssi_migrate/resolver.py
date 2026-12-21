"""Conflict resolution strategies, tried in the order given by [resolver] chain.

Every strategy is called with the cherry-pick stopped on conflicts and must either leave the
index fully resolved (return True) or leave the conflict untouched (return False).

  override      a human/agent supplied replacement patch: <overrides>/<path>/<sha>.patch
  strategies    retry the pick with other merge options (histogram diff, ignore whitespace)
  llm           the LLM backend ([llm], default GitHub Copilot SDK) resolves each conflict hunk
  agent         a Copilot agent session edits the worktree (also handles modify/delete, renames)
  command       any external command (Claude Code headless, Devin, a script...) that edits the
                files in the worktree; env: QM_WORKTREE QM_COMMIT QM_FILES QM_PATCH QM_PROJECT
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import llm
from .git import Git

MARKER_RE = re.compile(r"^(<{7}|={7}|>{7}|\|{7})( |$)", re.MULTILINE)


@dataclass
class Ctx:
    project: str
    worktree: Path
    sha: str
    subject: str
    cherry_pick_args: list[str]
    cfg_resolver: dict
    overrides_dir: Path | None
    cfg_llm: dict
    mode: str = "pick"          # pick | squash | merge
    base_sha: str | None = None  # merge mode: AOSP base, to show the downstream delta


def has_markers(path: Path) -> bool:
    try:
        return bool(MARKER_RE.search(path.read_text(errors="replace")))
    except (OSError, UnicodeDecodeError):
        return False


def unmerged_status(g: Git) -> dict[str, str]:
    """path -> two-letter porcelain status for unmerged entries (UU, AA, DU, UD, ...)."""
    res = {}
    for line in g.out("status", "--porcelain", "--untracked-files=no").splitlines():
        xy, f = line[:2], line[3:]
        if "U" in xy or xy in ("AA", "DD"):
            res[f] = xy
    return res


def finalize_index(g: Git, files: list[str]) -> bool:
    """Stage resolved files; refuse if markers remain."""
    for f in files:
        p = g.path / f
        if p.exists() and has_markers(p):
            return False
    for f in files:
        if (g.path / f).exists():
            g.run("add", "--", f)
        else:
            g.run("rm", "--quiet", "--cached", "--ignore-unmatch", "--", f)
    return not g.conflicted_files()


# ---------------------------------------------------------------------------
def strat_override(g: Git, ctx: Ctx) -> bool:
    if not ctx.overrides_dir:
        return False
    cands = [ctx.overrides_dir / ctx.project / f"{ctx.sha}.patch",
             ctx.overrides_dir / ctx.project / f"{ctx.sha[:12]}.patch"]
    patch = next((c for c in cands if c.exists()), None)
    if not patch:
        return False
    g.run("cherry-pick", "--abort")
    res = g.run("apply", "--3way", "--index", str(patch), check=False)
    if res.returncode != 0 or g.conflicted_files():
        g.run("reset", "--hard", "--quiet", "HEAD")
        _restart_pick(g, ctx)  # leave the original conflict in place for the next strategy
        return False
    # commit with the original authorship and message
    msg = g.out("log", "-1", "--format=%B", ctx.sha)
    if ctx.cherry_pick_args and "-x" in ctx.cherry_pick_args:
        msg += f"\n(cherry picked from commit {ctx.sha})"
    env_author = g.out("log", "-1", "--format=%an <%ae>", ctx.sha)
    date = g.out("log", "-1", "--format=%aD", ctx.sha)
    g.run("commit", "--quiet", "--allow-empty", f"--author={env_author}", f"--date={date}",
          "-m", msg)
    return True  # committed (caller detects committed state)


def _restart_pick(g: Git, ctx: Ctx, extra: list[str] | None = None) -> bool:
    res = g.run("cherry-pick", *ctx.cherry_pick_args, *(extra or []), ctx.sha, check=False)
    return res.returncode == 0


def strat_strategies(g: Git, ctx: Ctx) -> bool:
    for opts in (["-Xdiff-algorithm=histogram"], ["-Xignore-space-change"]):
        g.run("cherry-pick", "--abort")
        if _restart_pick(g, ctx, opts):
            return True
        if not g.conflicted_files() and g.has_staged_changes():
            return True  # rerere finished it
    return False


# ---------------------------------------------------------------------------
@dataclass
class Hunk:
    start: int   # line index of <<<<<<<
    end: int     # line index of >>>>>>>
    ours: str
    base: str | None
    theirs: str


def parse_hunks(text: str) -> list[Hunk]:
    lines = text.splitlines(keepends=True)
    hunks, i = [], 0
    while i < len(lines):
        if lines[i].startswith("<<<<<<<"):
            start, sect, buf = i, "ours", {"ours": [], "base": None, "theirs": []}
            i += 1
            while i < len(lines) and not lines[i].startswith(">>>>>>>"):
                ln = lines[i]
                if ln.startswith("|||||||") and sect == "ours":
                    sect, buf["base"] = "base", []
                elif ln.startswith("=======") and sect in ("ours", "base"):
                    sect = "theirs"
                else:
                    buf[sect].append(ln)
                i += 1
            hunks.append(Hunk(start, i, "".join(buf["ours"]),
                              None if buf["base"] is None else "".join(buf["base"]),
                              "".join(buf["theirs"])))
        i += 1
    return hunks


def apply_hunks(text: str, hunks: list[Hunk], resolved: list[str]) -> str:
    lines = text.splitlines(keepends=True)
    for h, r in sorted(zip(hunks, resolved), key=lambda x: -x[0].start):
        if r and not r.endswith("\n"):
            r += "\n"
        lines[h.start:h.end + 1] = [r] if r else []
    return "".join(lines)


SYSTEM_PROMPT = """You resolve git cherry-pick conflicts while porting a downstream Android \
platform patch (an automotive OEM / SoC vendor system image) from one AOSP release to the next.

For each conflict you get: OURS (the new AOSP release, already containing upstream \
refactors), BASE (the common ancestor, when available) and THEIRS (the downstream patch \
being ported), plus surrounding code and the full original patch.

Produce the code that keeps every upstream change from OURS and re-applies the intent of the \
downstream patch on top of it. Adapt the downstream change to renamed symbols, moved code \
and new signatures in OURS instead of reverting upstream work. Never leave conflict markers. \
Output only code for the region, exactly as it should appear in the file, with the file's \
indentation. If you cannot tell how to combine the two sides safely, set confidence to \
"low" and explain why."""

RESOLUTION_SCHEMA = {
    "type": "object",
    "properties": {
        "hunks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "resolved": {"type": "string"},
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                    "explanation": {"type": "string"},
                },
                "required": ["id", "resolved", "confidence", "explanation"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["hunks"],
    "additionalProperties": False,
}


def build_prompt(file: str, text: str, hunks: list[Hunk], commit_msg: str, file_patch: str,
                 ctx_lines: int) -> str:
    lines = text.splitlines(keepends=True)
    parts = [f"File: {file}\n\nDownstream commit being ported:\n<commit>\n{commit_msg}\n</commit>\n",
             f"Original downstream patch for this file:\n<patch>\n{file_patch}\n</patch>\n"]
    for i, h in enumerate(hunks):
        before = "".join(lines[max(0, h.start - ctx_lines):h.start])
        after = "".join(lines[h.end + 1:h.end + 1 + ctx_lines])
        parts.append(
            f"<conflict id=\"{i}\">\n<context_before>\n{before}</context_before>\n"
            f"<ours>\n{h.ours}</ours>\n"
            + (f"<base>\n{h.base}</base>\n" if h.base is not None else "")
            + f"<theirs>\n{h.theirs}</theirs>\n<context_after>\n{after}</context_after>\n</conflict>\n")
    parts.append(f"Resolve all {len(hunks)} conflicts. Return one entry per conflict id.")
    return "\n".join(parts)


def _describe(g: Git, ctx: Ctx) -> str:
    if ctx.mode == "merge":
        return ("Merge of the new AOSP release into the downstream branch. The downstream side "
                "carries all OEM/SoC changes made on top of the previous AOSP release.")
    return g.out("log", "-1", "--format=%B", ctx.sha)


def _file_patch(g: Git, ctx: Ctx, f: str) -> str:
    if ctx.mode == "merge" and ctx.base_sha:
        return g.out("diff", ctx.base_sha, ctx.sha, "--", f)  # downstream delta for this file
    return g.out("show", "--format=", ctx.sha, "--", f)


def strat_llm(g: Git, ctx: Ctx) -> bool:
    """Hunk-level resolution: one structured LLM call per conflicted file."""
    status = unmerged_status(g)
    if any(xy not in ("UU", "AA") for xy in status.values()):
        ctx.cfg_resolver["_last_detail"] = "modify/delete or rename conflict - needs a human or the agent"
        return False
    backend = llm.get_backend(ctx.cfg_llm)
    min_conf = ctx.cfg_resolver.get("llm_min_confidence", "medium")
    rank = {"low": 0, "medium": 1, "high": 2}
    commit_msg = _describe(g, ctx)
    new_texts: dict[str, str] = {}
    notes = []
    for f in status:
        p = g.path / f
        if p.stat().st_size > ctx.cfg_resolver.get("max_file_bytes", 400_000):
            ctx.cfg_resolver["_last_detail"] = f"{f}: too large for hunk resolution"
            return False
        text = p.read_text(errors="replace")
        hunks = parse_hunks(text)
        if not hunks:
            return False
        file_patch = _file_patch(g, ctx, f)
        # the model always sees OURS = new AOSP, THEIRS = downstream; a merge has them reversed
        shown = [Hunk(h.start, h.end, h.theirs, h.base, h.ours) for h in hunks] \
            if ctx.mode == "merge" else hunks
        prompt = build_prompt(f, text, shown, commit_msg, file_patch,
                              int(ctx.cfg_resolver.get("max_context_lines", 60)))
        try:
            ans = backend.complete_json(SYSTEM_PROMPT, prompt, RESOLUTION_SCHEMA)
        except Exception as e:  # auth, network, refusal, bad JSON
            ctx.cfg_resolver["_last_detail"] = f"llm error: {e}"
            return False
        by_id = {h["id"]: h for h in ans.get("hunks", [])}
        if set(by_id) != set(range(len(hunks))):
            ctx.cfg_resolver["_last_detail"] = "llm answer did not cover every conflict"
            return False
        low = [by_id[i] for i in by_id if rank.get(by_id[i]["confidence"], 0) < rank[min_conf]]
        if low:
            ctx.cfg_resolver["_last_detail"] = "llm confidence below threshold: " + \
                "; ".join(h["explanation"] for h in low)
            return False
        new_texts[f] = apply_hunks(text, hunks, [by_id[i]["resolved"] for i in range(len(hunks))])
        notes += [f"{f}#{i}: {by_id[i]['explanation']}" for i in sorted(by_id)]
    for f, t in new_texts.items():
        (g.path / f).write_text(t)
    ok = finalize_index(g, list(status))
    if ok:
        ctx.cfg_resolver["_last_detail"] = " | ".join(notes)[:2000]
    return ok


AGENT_SYSTEM = SYSTEM_PROMPT + """

You are working inside a git worktree stopped in the middle of a cherry-pick. Edit only the \
conflicted files you are given. Remove every conflict marker. Do not run git commands, do not \
commit, do not touch other files. When done, reply with a short summary of what you combined."""


def strat_agent(g: Git, ctx: Ctx) -> bool:
    """Agent resolution (Copilot session confined to the worktree). Also handles
    modify/delete and rename conflicts that hunk-level resolution cannot."""
    status = unmerged_status(g)
    files = list(status)
    commit_msg = _describe(g, ctx)
    patch = "\n".join(_file_patch(g, ctx, f) for f in files) if ctx.mode == "merge" else g.out("show", ctx.sha)
    if len(patch) > 200_000:
        patch = patch[:200_000] + "\n[... patch truncated ...]"
    prompt = (
        f"Worktree: {g.path}\n"
        + (f"Merging the new AOSP release into the downstream branch (git merge in progress; "
           f"'ours' = downstream, 'theirs' = AOSP).\n<context>\n{commit_msg}\n</context>\n\n"
           if ctx.mode == "merge" else
           f"Cherry-picking downstream commit {ctx.sha}:\n<commit>\n{commit_msg}\n</commit>\n\n")
        + "Conflicted paths (git status code, UU=both modified, DU=deleted upstream/modified downstream, "
        "UD=modified upstream/deleted downstream, AA=both added):\n"
        + "\n".join(f"  {xy} {f}" for f, xy in status.items())
        + f"\n\nDownstream change(s):\n<patch>\n{patch}\n</patch>\n\n"
        "Resolve every listed path. For DU (file deleted or moved upstream): find where the code "
        "lives now in the new release and port the change there, then delete the stale file. "
        "For UD: keep the downstream deletion only if the upstream changes are irrelevant, else keep the file.")
    try:
        res = llm.get_backend(ctx.cfg_llm).run_agent(
            AGENT_SYSTEM, prompt, g.path, allow_shell=bool(ctx.cfg_resolver.get("agent_allow_shell", False)))
    except Exception as e:
        ctx.cfg_resolver["_last_detail"] = f"agent error: {e}"
        return False
    # Stage everything the agent touched (it may have ported code into moved files).
    for f in files:
        p = g.path / f
        if p.exists() and has_markers(p):
            ctx.cfg_resolver["_last_detail"] = f"agent left conflict markers in {f}"
            return False
    g.run("add", "-A")
    if g.conflicted_files():
        return False
    ctx.cfg_resolver["_last_detail"] = (res.summary or "")[:2000]
    return True


def strat_command(g: Git, ctx: Ctx) -> bool:
    cmd = ctx.cfg_resolver.get("command")
    if not cmd:
        return False
    files = list(unmerged_status(g))
    patch_file = g.path.parent / f".{g.path.name}.{ctx.sha[:12]}.patch"
    patch_file.write_text("\n".join(_file_patch(g, ctx, f) for f in files)
                          if ctx.mode == "merge" else g.out("show", ctx.sha))
    env = {**os.environ, "QM_WORKTREE": str(g.path), "QM_COMMIT": ctx.sha,
           "QM_SUBJECT": ctx.subject, "QM_FILES": "\n".join(files),
           "QM_PATCH": str(patch_file), "QM_PROJECT": ctx.project, "QM_MODE": ctx.mode}
    try:
        res = subprocess.run(cmd if isinstance(cmd, list) else shlex.split(cmd), cwd=g.path,
                             env=env, capture_output=True, text=True,
                             timeout=int(ctx.cfg_resolver.get("command_timeout", 1800)))
    finally:
        patch_file.unlink(missing_ok=True)
    if res.returncode != 0:
        ctx.cfg_resolver["_last_detail"] = f"command exit {res.returncode}: {res.stderr[-500:]}"
        return False
    return finalize_index(g, files)


STRATEGIES = {
    "override": strat_override,
    "strategies": strat_strategies,
    "ignore-space": strat_strategies,  # alias
    "llm": strat_llm,
    "agent": strat_agent,
    "command": strat_command,
}


def verify(g: Git, ctx: Ctx) -> tuple[bool, str]:
    cmd = ctx.cfg_resolver.get("verify_command")
    if not cmd:
        return True, ""
    res = subprocess.run(cmd, shell=True, cwd=g.path, capture_output=True, text=True,
                         env={**os.environ, "QM_COMMIT": ctx.sha, "QM_PROJECT": ctx.project})
    return res.returncode == 0, (res.stdout + res.stderr)[-1000:]
