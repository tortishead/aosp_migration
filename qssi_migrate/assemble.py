"""Put the migrated projects into a repo-synced AOSP target tree for a test build.

The tree is a plain `repo init -u <aosp manifest> -b <android-17 tag> && repo sync` checkout.
[build] exclude_paths is the *test-build profile*: projects that cannot build or make no sense
on Cuttlefish (e.g. Qualcomm HAL/display/vendor projects) are left out here, while the real
migration (migrated.xml) still carries them.
"""

from __future__ import annotations

import fnmatch
import json
import subprocess
from pathlib import Path

from . import inventory as inv
from .config import Config
from .git import Git
from .pipeline import load_states
from .workspace import repo_dir


def _excluded(cfg: Config, path: str) -> bool:
    return any(fnmatch.fnmatch(path, g) for g in cfg.build.get("exclude_paths", []))


def assemble(cfg: Config, plans: list[inv.ProjectPlan], tree: Path, dry_run: bool = False,
             log=print) -> list[dict]:
    states = load_states(cfg)
    actions = []

    def act(path, what, cmds):
        actions.append({"path": path, "action": what, "commands": [" ".join(c) for c in cmds]})
        log(f"[assemble] {path}: {what}")
        if dry_run:
            return
        for c in cmds:
            subprocess.run(c, check=True, capture_output=True, text=True)

    for pl in plans:
        st = states.get(pl.path, {})
        method = st.get("method")
        if method == "drop" or st.get("status") not in ("ok", None):
            continue
        dest_rel = pl.target_path or pl.path
        if _excluded(cfg, dest_rel) or _excluded(cfg, pl.path):
            actions.append({"path": pl.path, "action": "excluded (test-build profile)", "commands": []})
            continue
        dest = tree / dest_rel
        rp = st.get("replay") or {}
        if pl.category in (inv.AOSP, inv.VENDOR) and rp.get("head"):
            src_repo = str(repo_dir(cfg, pl.path))
            if dest.exists():
                act(pl.path, f"checkout migrated {rp['head'][:12]}",
                    [["git", "-C", str(dest), "fetch", "-q", src_repo, rp["head"]],
                     ["git", "-C", str(dest), "checkout", "-q", "--detach", rp["head"]]])
            else:
                act(pl.path, f"clone migrated {rp['head'][:12]}",
                    [["git", "clone", "-q", "--shared", "--no-checkout", src_repo, str(dest)],
                     ["git", "-C", str(dest), "checkout", "-q", "--detach", rp["head"]]])
        elif pl.category in (inv.DOWNSTREAM_ONLY, inv.VENDOR) or method == "pin":
            src = cfg.src_location(pl.src_name or pl.path, pl.path)
            if not src:
                continue
            rev = Git(src).out("rev-parse", "HEAD") if Path(src).exists() else (pl.src_revision or "HEAD")
            if dest.exists():
                act(pl.path, "checkout downstream (pinned)",
                    [["git", "-C", str(dest), "fetch", "-q", src, rev],
                     ["git", "-C", str(dest), "checkout", "-q", "--detach", "FETCH_HEAD"]])
            else:
                act(pl.path, "clone downstream (pinned)",
                    [["git", "clone", "-q", src, str(dest)],
                     ["git", "-C", str(dest), "checkout", "-q", "--detach", rev]])
        elif pl.category == inv.REMOVED_DOWNSTREAM and cfg.build.get("apply_downstream_removals"):
            act(pl.path, "remove (removed downstream)", [["rm", "-rf", str(tree / dest_rel)]])

    out = cfg.workdir / "out" / "assemble.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"tree": str(tree), "dry_run": dry_run, "actions": actions}, indent=2))
    return actions
