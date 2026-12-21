"""Compare this tool's migrated branches with another solution's result (e.g. Devin's).

Input for the other side: the manifest it produced (project name/path -> remote + revision).
For each project both sides migrated:
  * tree identity           (git diff --shortstat ours theirs)
  * downstream patch coverage: which carried downstream commits (by Change-Id, else subject)
    each side contains on top of the AOSP target
That gives an objective, per-project view of who carried what, independent of build/CTS.
"""

from __future__ import annotations

import json
import re

from . import inventory as inv
from . import manifest as mf
from .config import Config
from .git import Git
from .pipeline import load_inventory, load_states
from .workspace import TARGET, repo_dir

OTHER = "refs/migration/other"


def _landed_ids(g: Git, head: str, target: str) -> tuple[set[str], set[str]]:
    ids, subjects = set(), set()
    for c in g.log(head, f"^{target}"):
        if c.change_id:
            ids.add(c.change_id)
        subjects.add(re.sub(r"^\[migration\]\s*", "", c.subject))
        for m in re.finditer(r"^\s+([0-9a-f]{12}) (.+)$", c.body, re.MULTILINE):  # squash bodies
            subjects.add(m.group(2))
    return ids, subjects


def compare(cfg: Config, other_manifest: str, label: str = "other", log=print) -> dict:
    plans = load_inventory(cfg)
    states = load_states(cfg)
    other = mf.parse(other_manifest)
    other_by_name = {p.name: p for p in other.projects.values()}
    rows = []
    for pl in plans:
        if pl.category not in (inv.AOSP, inv.VENDOR):
            continue
        st = states.get(pl.path, {})
        ours = (st.get("replay") or {}).get("head")
        op = other.projects.get(pl.target_path or pl.path) or other_by_name.get(pl.src_name or "")
        if not ours and op is None:
            continue
        g = Git(repo_dir(cfg, pl.path))
        row = {"path": pl.path, "ours": ours, "other": None}
        carry = [p for p in (st.get("stack") or {}).get("patches", []) if p["status"] == "carry"]
        if op is not None:
            url = other.fetch_url(op)
            rev = other.effective_revision(op)
            try:
                g.run("fetch", "--no-tags", "--quiet", "--force", url, f"{rev}:{OTHER}")
                row["other"] = g.rev_parse(OTHER)
            except Exception as e:
                row["error"] = f"cannot fetch {label}: {e}"
        target = g.rev_parse(TARGET)
        for side in ("ours", "other"):
            head = row[side]
            if not head or not target:
                row[f"{side}_coverage"] = None
                continue
            ids, subjects = _landed_ids(g, head, target)
            landed = [p for p in carry if (p["change_id"] in ids) or p["subject"] in subjects]
            row[f"{side}_coverage"] = {"landed": len(landed), "of": len(carry),
                                       "missing": [p["subject"] for p in carry if p not in landed][:50]}
        if row["ours"] and row["other"]:
            stat = g.out("diff", "--shortstat", row["ours"], row["other"])
            row["identical_tree"] = stat == ""
            row["tree_diff"] = stat
            row["files_differ"] = g.out("diff", "--name-only", row["ours"], row["other"]).splitlines()[:100]
        rows.append(row)
        oc, tc = row.get("ours_coverage") or {}, row.get("other_coverage") or {}
        log(f"[compare] {pl.path}: identical={row.get('identical_tree')} "
            f"ours={oc.get('landed')}/{oc.get('of')} {label}={tc.get('landed')}/{tc.get('of')}")
    summary = {
        "projects": len(rows),
        "identical_trees": sum(1 for r in rows if r.get("identical_tree")),
        "ours_patches_landed": sum((r.get("ours_coverage") or {}).get("landed", 0) for r in rows),
        f"{label}_patches_landed": sum((r.get("other_coverage") or {}).get("landed", 0) for r in rows),
        "patches_to_carry": sum((r.get("ours_coverage") or r.get("other_coverage") or {}).get("of", 0) for r in rows),
    }
    out = cfg.workdir / "out" / f"compare-{label}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"label": label, "summary": summary, "projects": rows}, indent=2))
    return {"file": str(out), "summary": summary}
