"""AOSP build with an optional agent fix loop.

The fix loop is deliberately narrow: for each failing project it opens an agent session
confined to that project's directory, hands it the error excerpt, commits whatever it changed
as a separate, labelled commit ("[migration] build fix"), and rebuilds. Every agent fix is
therefore a reviewable commit on top of the migrated branch.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

from . import llm
from .config import Config

FAILED_RE = re.compile(r"^FAILED: (.*)$", re.MULTILINE)
ERROR_RE = re.compile(r"^(?P<file>[\w./+-]+):(?P<line>\d+):(\d+:)? (fatal )?error:.*$|^error: .*$", re.MULTILINE)


def env_prefix(cfg: Config, tree: Path) -> str:
    lunch = cfg.build.get("lunch", "aosp_cf_x86_64_auto-trunk_staging-userdebug")
    pre = "\n".join(cfg.build.get("pre_commands", []))
    return (f"cd {shlex.quote(str(tree))}\nsource build/envsetup.sh >/dev/null\n"
            f"lunch {shlex.quote(lunch)}\n{pre}\n")


def build_script(cfg: Config, tree: Path) -> str:
    jobs = cfg.build.get("jobs") or os.cpu_count()
    targets = " ".join(cfg.build.get("targets", ["dist"]))
    return f"#!/bin/bash\nset -o pipefail\n{env_prefix(cfg, tree)}m -j{jobs} {targets}\n"


def run_script(script: str, log: Path, timeout: int | None = None) -> int:
    log.parent.mkdir(parents=True, exist_ok=True)
    sh = log.with_suffix(".sh")
    sh.write_text(script)
    with open(log, "w") as f:
        p = subprocess.run(["bash", str(sh)], stdout=f, stderr=subprocess.STDOUT, timeout=timeout)
    return p.returncode


def parse_failures(log_text: str, project_paths: list[str]) -> list[dict]:
    """Group ninja failures and compiler errors by owning project (longest path prefix)."""
    paths = sorted(project_paths, key=len, reverse=True)
    fails: dict[str, dict] = {}

    def owner(s: str) -> str | None:
        for p in paths:
            if p + "/" in s or s.startswith(p + "/"):
                return p
        return None

    lines = log_text.splitlines()
    for i, ln in enumerate(lines):
        m = FAILED_RE.match(ln) or ERROR_RE.match(ln)
        if not m:
            continue
        excerpt = "\n".join(lines[i:i + 40])
        proj = owner(ln) or owner(excerpt) or "(unknown)"
        f = fails.setdefault(proj, {"project": proj, "excerpts": []})
        if len(f["excerpts"]) < 5:
            f["excerpts"].append(excerpt)
    return list(fails.values())


FIX_SYSTEM = """You fix Android platform build breakages after a downstream (automotive OEM + \
SoC vendor QSSI) project was migrated from AOSP 16 to AOSP 17. You only see one project's \
directory. Make the smallest change that adapts the downstream code to the new AOSP APIs and \
build rules. Never delete functionality to make the build pass, never disable warnings-as-errors \
or tests, and do not touch files unrelated to the error. Reply with a short summary of the fix \
and anything a reviewer must double-check."""


def _commit_fix(proj_dir: Path, summary: str, who: str) -> str | None:
    def git(*a):
        return subprocess.run(["git", "-C", str(proj_dir), *a], capture_output=True, text=True)
    git("add", "-A")
    if git("diff", "--cached", "--quiet").returncode == 0:
        return None
    msg = f"[migration] build fix\n\n{summary.strip()[:3000]}\n\nMigration-Fixed-By: {who}"
    git("-c", "user.name=qssi-migrate", "-c", "user.email=qssi-migrate@localhost", "commit", "-q", "-m", msg)
    return git("rev-parse", "HEAD").stdout.strip()


def build(cfg: Config, tree: Path, project_paths: list[str], dry_run: bool = False, log=print) -> dict:
    out = cfg.workdir / "build"
    script = build_script(cfg, tree)
    if dry_run:
        (out / "build.sh").parent.mkdir(parents=True, exist_ok=True)
        (out / "build.sh").write_text(script)
        return {"dry_run": True, "script": str(out / "build.sh")}
    iterations = int(cfg.build.get("fix_iterations", 0))
    fixer = cfg.build.get("fixer", "agent")  # agent | command
    history = []
    for it in range(iterations + 1):
        t0 = time.time()
        logf = out / f"build-{it}.log"
        log(f"[build] iteration {it}: {cfg.build.get('lunch')} -> {logf}")
        rc = run_script(script, logf, timeout=cfg.build.get("timeout"))
        text = logf.read_text(errors="replace")
        fails = parse_failures(text, project_paths) if rc else []
        history.append({"iteration": it, "rc": rc, "seconds": round(time.time() - t0),
                        "log": str(logf), "failures": [
                            {"project": f["project"], "first_error": f["excerpts"][0][:2000]} for f in fails]})
        if rc == 0 or it == iterations:
            break
        fixed_any = False
        for f in fails:
            if f["project"] == "(unknown)":
                continue
            proj_dir = tree / f["project"]
            prompt = (f"Build target: {cfg.build.get('lunch')}\nProject: {f['project']}\n\n"
                      "Build errors:\n<errors>\n" + "\n---\n".join(f["excerpts"]) + "\n</errors>\n"
                      "Fix them in this project.")
            try:
                if fixer == "command" and cfg.build.get("fix_command"):
                    p = subprocess.run(cfg.build["fix_command"], shell=True, cwd=proj_dir, text=True,
                                       capture_output=True, input=prompt,
                                       env={**os.environ, "QM_PROJECT": f["project"], "QM_BUILD_LOG": str(logf)})
                    summary, ok = p.stdout[-3000:], p.returncode == 0
                else:
                    r = llm.get_backend(cfg.llm).run_agent(FIX_SYSTEM, prompt, proj_dir,
                                                           allow_shell=bool(cfg.build.get("agent_allow_shell")))
                    summary, ok = r.summary, r.ok
            except Exception as e:
                log(f"[build] fixer failed for {f['project']}: {e}")
                continue
            sha = _commit_fix(proj_dir, summary, fixer) if ok else None
            if sha:
                fixed_any = True
                history[-1].setdefault("fixes", []).append({"project": f["project"], "commit": sha,
                                                            "summary": summary[:1000]})
                log(f"[build] {fixer} fix committed in {f['project']}: {sha[:12]}")
        if not fixed_any:
            break
    res = {"ok": history[-1]["rc"] == 0, "iterations": history}
    (out / "build.json").write_text(json.dumps(res, indent=2))
    return res
