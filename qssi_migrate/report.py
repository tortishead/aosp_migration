"""Aggregate everything under <workdir> into report.json / report.md / report.html."""

from __future__ import annotations

import html
import json
from pathlib import Path

from .config import Config
from .pipeline import load_inventory, load_states


def _load(p: Path):
    return json.loads(p.read_text()) if p.exists() else None


def collect(cfg: Config) -> dict:
    plans = load_inventory(cfg)
    states = load_states(cfg)
    out = cfg.workdir / "out"
    projects, layers, methods = [], {}, {}
    tot = {"patches": 0, "carry": 0, "upstreamed": 0, "cancelled": 0, "dropped": 0, "report": 0,
           "applied": 0, "resolved": 0, "empty": 0, "conflicts": 0, "not_attempted": 0,
           "errors": 0, "seconds": 0.0}
    resolved_by: dict[str, int] = {}
    for pl in plans:
        st = states.get(pl.path, {})
        stack = st.get("stack") or {}
        rp = st.get("replay") or {}
        counts = stack.get("counts", {})
        row = {"path": pl.path, "category": pl.category, "origin": pl.origin,
               "method": st.get("method", ""), "method_reason": st.get("method_reason", ""),
               "status": st.get("status", "-"), "error": st.get("error"), "note": pl.note,
               "counts": counts, "replay": {k: rp.get(k) for k in
                                            ("applied", "resolved", "empty", "conflicts", "not_attempted",
                                             "resolved_by", "conflict_files", "detail", "head")},
               "merges_in_range": stack.get("merges_in_range", 0)}
        projects.append(row)
        if st.get("method"):
            methods[st["method"]] = methods.get(st["method"], 0) + 1
        tot["errors"] += st.get("status") == "error"
        tot["seconds"] += st.get("seconds", 0)
        for p in stack.get("patches", []):
            tot["patches"] += 1
            tot[p["status"]] = tot.get(p["status"], 0) + 1
            L = layers.setdefault(p.get("layer") or "unclassified",
                                  {"patches": 0, "carry": 0, "upstreamed": 0, "cancelled": 0,
                                   "dropped": 0, "report": 0, "applied": 0, "resolved": 0,
                                   "empty": 0, "conflict": 0})
            L["patches"] += 1
            L[p["status"]] = L.get(p["status"], 0) + 1
            r = p.get("result")
            if r in ("applied", "squashed", "merged"):
                L["applied"] += 1
            elif r in ("resolved", "empty", "conflict"):
                L[r] += 1
        for k in ("applied", "resolved", "empty", "conflicts", "not_attempted"):
            tot[k] += rp.get(k) or 0
        for k, v in (rp.get("resolved_by") or {}).items():
            resolved_by[k] = resolved_by.get(k, 0) + v
    carried = tot["applied"] + tot["resolved"]
    attempted = carried + tot["conflicts"] + tot["empty"]
    metrics = {
        "projects_total": len(plans),
        "patches_total": tot["patches"],
        "patches_to_carry": tot["carry"],
        "patches_landed": carried,
        "patch_landing_rate": round(carried / attempted, 4) if attempted else None,
        "auto_resolved": tot["resolved"],
        "unresolved_conflicts": tot["conflicts"],
        "already_upstream": tot["upstreamed"] + tot["empty"],
        "project_errors": tot["errors"],
        "cpu_seconds_projects": round(tot["seconds"], 1),
    }
    build = _load(cfg.workdir / "build" / "build.json")
    cts = _load(cfg.workdir / "cts" / "cts.json")
    if build:
        metrics["build_ok"] = build.get("ok")
        metrics["build_iterations"] = len(build.get("iterations", []))
        metrics["agent_build_fixes"] = sum(len(i.get("fixes", [])) for i in build.get("iterations", []))
    if cts and cts.get("comparison"):
        metrics.update({f"cts_{k}": v for k, v in cts["comparison"]["counts"].items()})
    if cts and cts.get("summary"):
        metrics["cts_pass"] = cts["summary"].get("pass")
        metrics["cts_failed"] = cts["summary"].get("failed")
    return {
        "name": cfg.name, "base": cfg.base_ref, "target": cfg.target_ref,
        "vendor": {k: str(v) for k, v in cfg.vendor.items() if k != "name_map"},
        "metrics": metrics, "totals": tot, "resolved_by": resolved_by, "layers": layers,
        "methods": methods,
        "inventory": _load(cfg.workdir / "inventory.json")["summary"] if (cfg.workdir / "inventory.json").exists() else {},
        "manifest": _load(out / "manifest-summary.json"),
        "findings": _load(out / "findings.json") or [],
        "build": build, "cts": cts, "projects": projects,
    }


def _md_table(rows: list[list], head: list[str]) -> str:
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def to_markdown(d: dict) -> str:
    m = d["metrics"]
    s = [f"# Migration report: {d['name']}", "",
         f"`{d['base']}` → `{d['target']}`" + (f" · vendor: {d['vendor'].get('name')}"
                                               if d["vendor"].get("base_manifest") else ""), "",
         "## Scorecard", "", _md_table([[k, v] for k, v in m.items()], ["metric", "value"]), "",
         "## Inventory", "", _md_table([[k, v] for k, v in d["inventory"].items()], ["category", "projects"]), "",
         "## Migration paths", "", _md_table([[k, v] for k, v in d["methods"].items()], ["method", "projects"]), "",
         "## Patches by provenance layer", "",
         _md_table([[k, v["patches"], v["carry"], v["applied"], v["resolved"], v["conflict"], v["empty"],
                     v["upstreamed"], v["cancelled"], v["dropped"], v["report"]] for k, v in d["layers"].items()],
                   ["layer", "total", "carry", "applied", "auto-resolved", "conflict", "empty", "upstreamed",
                    "cancelled", "dropped", "report-only"]), "",
         "## Auto-resolution", "", _md_table([[k, v] for k, v in d["resolved_by"].items()] or [["-", 0]],
                                            ["strategy", "patches"]), ""]
    needs = [p for p in d["projects"] if (p["replay"].get("conflicts") or p["status"] == "error"
                                          or p["category"] == "removed_upstream" and p["counts"])]
    s += ["## Needs attention", ""]
    if needs:
        s.append(_md_table([[p["path"], p["category"], p["method"], p["status"], p["replay"].get("conflicts") or "",
                             ", ".join((p["replay"].get("conflict_files") or [])[:5]),
                             (p.get("error") or p["replay"].get("detail") or p["note"] or "")[:160]] for p in needs],
                           ["project", "category", "method", "status", "conflicts", "files", "detail"]))
    else:
        s.append("Nothing.")
    s += ["", "## Projects", "",
          _md_table([[p["path"], p["category"], p["method"], p["counts"].get("carry", 0),
                      p["replay"].get("applied") or 0, p["replay"].get("resolved") or 0,
                      p["replay"].get("conflicts") or 0, p["counts"].get("upstreamed", 0),
                      p["merges_in_range"] or ""] for p in d["projects"]
                     if p["category"] in ("aosp", "vendor", "downstream_only", "removed_upstream")],
                    ["project", "category", "method", "carry", "applied", "resolved", "conflicts",
                     "upstreamed", "merges⚠"]), ""]
    if d.get("manifest"):
        mm = d["manifest"]
        s += ["## Migrated manifest", "", f"`{mm.get('file')}`", "",
              _md_table([[k, len(v) if isinstance(v, list) else v] for k, v in mm.items()
                         if k not in ("file", "methods")], ["entry", "count"]), ""]
    if d["findings"]:
        by_rule: dict[str, int] = {}
        for f in d["findings"]:
            by_rule[f["rule"]] = by_rule.get(f["rule"], 0) + 1
        s += ["## Static findings (Android 17 readiness)", "",
              _md_table([[k, v] for k, v in sorted(by_rule.items(), key=lambda x: -x[1])], ["rule", "hits"]), "",
              "<details><summary>All findings</summary>", "",
              _md_table([[f["severity"], f["rule"], f"{f['project']}/{f['file']}:{f['line']}", f["text"][:100]]
                         for f in d["findings"]], ["sev", "rule", "location", "text"]), "", "</details>", ""]
    if d.get("build"):
        s += ["## Build", ""] + [f"- iteration {i['iteration']}: rc={i['rc']} ({i['seconds']}s), "
                                  f"failing projects: {', '.join(f['project'] for f in i['failures']) or '-'}"
                                  + (f", fixes: {len(i.get('fixes', []))}" if i.get("fixes") else "")
                                  for i in d["build"].get("iterations", [])] + [""]
    if d.get("cts"):
        c = d["cts"]
        s += ["## CTS", "", f"- result: `{c.get('result_dir')}`", f"- summary: {c.get('summary')}", ""]
        cmp = c.get("comparison")
        if cmp:
            s += [_md_table([[k, v] for k, v in cmp["counts"].items()], ["vs baseline", "tests"]), "",
                  _md_table([[k, v] for k, v in list(cmp["regressions_by_module"].items())[:30]],
                            ["module", "regressions"]), ""]
    return "\n".join(s)


def to_html(md_text: str, title: str) -> str:
    """Self-contained HTML: renders the markdown tables/headings without external assets."""
    body, in_table = [], False
    for line in md_text.splitlines():
        if line.startswith("|"):
            cells = [html.escape(c.strip()) for c in line.strip("|").split("|")]
            if set("".join(cells)) <= set("-"):
                continue
            if not in_table:
                body.append("<table><tr>" + "".join(f"<th>{c}</th>" for c in cells) + "</tr>")
                in_table = True
            else:
                body.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
            continue
        if in_table:
            body.append("</table>")
            in_table = False
        if line.startswith("#"):
            lvl = len(line) - len(line.lstrip("#"))
            body.append(f"<h{lvl}>{html.escape(line.lstrip('# '))}</h{lvl}>")
        elif line.startswith(("<details", "</details")):
            body.append(line)
        elif line.strip():
            body.append(f"<p>{html.escape(line)}</p>")
    if in_table:
        body.append("</table>")
    css = ("body{font:14px/1.45 system-ui,sans-serif;margin:2rem auto;max-width:1200px;padding:0 1rem;color:#1f2328}"
           "table{border-collapse:collapse;margin:.5rem 0 1.5rem}th,td{border:1px solid #d0d7de;padding:4px 8px;"
           "text-align:left;vertical-align:top}th{background:#f6f8fa}h1{font-size:1.6rem}h2{margin-top:2rem;"
           "border-bottom:1px solid #d0d7de}@media(prefers-color-scheme:dark){body{background:#0d1117;color:#e6edf3}"
           "th{background:#161b22}th,td{border-color:#30363d}}")
    return (f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{html.escape(title)}</title>"
            f"<style>{css}</style></head><body>{''.join(body)}</body></html>")


def write(cfg: Config) -> dict:
    d = collect(cfg)
    out = cfg.workdir / "out"
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(d, indent=2))
    md = to_markdown(d)
    (out / "report.md").write_text(md)
    (out / "report.html").write_text(to_html(md, f"Migration report: {d['name']}"))
    return {"json": str(out / "report.json"), "md": str(out / "report.md"),
            "html": str(out / "report.html"), "metrics": d["metrics"]}
