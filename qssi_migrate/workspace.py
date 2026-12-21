"""Per-project git workspaces under <workdir>/git/<path>.

The downstream checkout is never modified: each project gets its own repository that
borrows objects from the checkout (alternates) and holds three refs:

  refs/migration/downstream   downstream HEAD (e.g. an OEM QSSI on Android 16)
  refs/migration/base         AOSP base release (e.g. android-16.0.0_rN)
  refs/migration/target       AOSP target release (e.g. android-17.0.0_rN)
"""

from __future__ import annotations

import re
from pathlib import Path

from .config import Config
from .git import Git, GitError
from .inventory import ProjectPlan

DOWNSTREAM = "refs/migration/downstream"
BASE = "refs/migration/base"
TARGET = "refs/migration/target"
VENDOR_TARGET = "refs/migration/vendor-target"

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def repo_dir(cfg: Config, path: str) -> Path:
    return cfg.workdir / "git" / path


def worktree_dir(cfg: Config, path: str) -> Path:
    return cfg.workdir / "wt" / path


def _fetch(g: Git, url: str, rev: str, dest: str) -> None:
    if _SHA_RE.match(rev):
        g.run("fetch", "--no-tags", "--quiet", url, rev)
        g.run("update-ref", dest, "FETCH_HEAD")
    else:
        g.run("fetch", "--no-tags", "--quiet", "--force", url, f"{rev}:{dest}")


def _local_has(src: str, rev: str) -> bool:
    if not Path(src).exists():
        return False
    return Git(src).rev_parse(rev) is not None


def prepare(cfg: Config, plan: ProjectPlan, need_aosp: bool = True) -> Git:
    """Create/refresh the project's migration repository and fetch the three refs."""
    rd = repo_dir(cfg, plan.path)
    rd.mkdir(parents=True, exist_ok=True)
    g = Git(rd)
    if not (rd / ".git").exists():
        g.run("init", "--quiet")
        g.run("config", "rerere.enabled", "true")
        g.run("config", "rerere.autoupdate", "true")
        g.run("config", "merge.conflictStyle", "zdiff3")
        g.run("config", "gc.auto", "0")
        g.run("config", "user.name", "qssi-migrate")
        g.run("config", "user.email", "qssi-migrate@localhost")

    src = cfg.src_location(plan.src_name or plan.path, plan.path)
    if src is None:
        raise RuntimeError(f"{plan.path}: no downstream source (check [source] tree/url_template)")
    src_is_local = Path(src).exists()
    if src_is_local:
        # borrow objects from the downstream checkout instead of copying them
        common = Git(src).out("rev-parse", "--path-format=absolute", "--git-common-dir")
        alt = rd / ".git" / "objects" / "info" / "alternates"
        line = str(Path(common) / "objects")
        if not alt.exists() or line not in alt.read_text().splitlines():
            alt.parent.mkdir(parents=True, exist_ok=True)
            with open(alt, "a") as f:
                f.write(line + "\n")
        g.run("update-ref", DOWNSTREAM, Git(src).out("rev-parse", "HEAD"))
    else:
        _fetch(g, src, plan.src_revision or "HEAD", DOWNSTREAM)

    if need_aosp:
        if plan.origin == "vendor":
            up_url = cfg.vendor_url(plan.vendor_name or plan.aosp_name)
        else:
            up_url = cfg.aosp_url(plan.aosp_name)
        fetches = [(plan.base_revision or cfg.base_ref, BASE, up_url)]
        vt = plan.vendor_target_revision if plan.origin == "aosp" else None
        if vt:
            fetches.append((vt, VENDOR_TARGET, cfg.vendor_url(plan.vendor_name)))
        if vt and cfg.vendor.get("as_target"):
            fetches.append((vt, TARGET, cfg.vendor_url(plan.vendor_name)))
        else:
            fetches.append((plan.target_revision or cfg.target_ref, TARGET, up_url))
        for rev, ref, url in fetches:
            if _SHA_RE.match(rev) and g.rev_parse(ref) == rev:
                continue  # pinned sha already present
            try:
                if src_is_local and _local_has(src, rev):
                    g.run("update-ref", ref, Git(src).rev_parse(rev))
                else:
                    _fetch(g, url, rev, ref)
            except GitError as e:
                raise RuntimeError(f"{plan.path}: cannot fetch {rev} from {url}: {e}") from e
    return g
