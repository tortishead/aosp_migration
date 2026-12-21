"""qssi-migrate command line.

Typical flow:
  qssi-migrate -c migration.toml migrate                 # inventory+analyze+replay+scan+manifest+report
  qssi-migrate -c migration.toml migrate --method 'frameworks/base=squash'
  qssi-migrate -c migration.toml assemble --tree /src/a17   # into a vanilla AOSP 17 checkout
  qssi-migrate -c migration.toml build --tree /src/a17
  qssi-migrate -c migration.toml cf-start --tree /src/a17
  qssi-migrate -c migration.toml cts --tree /src/a17
  qssi-migrate -c migration.toml report
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import config as cfgmod
from . import inventory as inv
from . import llm, pipeline, report


def _cfg(a) -> cfgmod.Config:
    c = cfgmod.load(a.config)
    if getattr(a, "jobs", None):
        c.jobs = a.jobs
    cfgmod.apply_method_overrides(c, getattr(a, "method", None) or [])
    if getattr(a, "resolver_chain", None):
        c.resolver["chain"] = a.resolver_chain.split(",")
    if getattr(a, "no_llm", False):
        c.resolver["chain"] = [s for s in c.resolver["chain"] if s not in ("llm", "agent")]
    return c


def _tree(c: cfgmod.Config, a) -> Path:
    t = getattr(a, "tree", None) or c.build.get("tree")
    if not t:
        sys.exit("error: give --tree or set [build] tree (a repo-synced AOSP target checkout)")
    return Path(t).expanduser().resolve()


def _project_paths(c):
    return [p.target_path or p.path for p in pipeline.load_inventory(c)]


def cmd_inventory(a):
    c = _cfg(a)
    plans = pipeline.run_inventory(c)
    print(json.dumps(inv.summarize(plans), indent=2))
    for p in plans:
        m = pipeline.method_of(c, p)[0] if p.category in (inv.AOSP, inv.VENDOR, inv.DOWNSTREAM_ONLY) else ""
        print(f"{p.category:20} {m:9} {p.path}" + (f"  ({p.note})" if p.note else ""))


def cmd_analyze(a):
    c = _cfg(a)
    plans = pipeline.load_inventory(c) if not a.fresh_inventory else pipeline.run_inventory(c)
    pipeline.run_projects(c, plans, do_replay=False, only=a.only, force=a.force)


def cmd_replay(a):
    c = _cfg(a)
    plans = pipeline.load_inventory(c)
    pipeline.run_projects(c, plans, do_replay=True, only=a.only, force=a.force)


def cmd_scan(a):
    c = _cfg(a)
    f = pipeline.run_scan(c, pipeline.load_inventory(c), autofix=a.autofix)
    for x in f:
        print(f"{x['severity']:7} {x['rule']:22} {x['project']}/{x['file']}:{x['line']} {x['text'][:100]}")
    print(f"{len(f)} findings")


def cmd_manifest(a):
    c = _cfg(a)
    print(json.dumps(pipeline.run_manifest(c, pipeline.load_inventory(c)), indent=2))


def cmd_report(a):
    c = _cfg(a)
    r = report.write(c)
    print(json.dumps(r, indent=2))


def cmd_migrate(a):
    c = _cfg(a)
    t0 = time.time()
    try:
        plans = pipeline.run_inventory(c)
        print(f"[inventory] {inv.summarize(plans)}")
        pipeline.run_projects(c, plans, do_replay=True, only=a.only, force=a.force)
        n = len(pipeline.run_scan(c, plans))
        print(f"[scan] {n} findings")
        m = pipeline.run_manifest(c, plans)
        print(f"[manifest] {m['file']}")
    finally:
        llm.shutdown()
    r = report.write(c)
    print(f"[report] {r['md']}\n[report] {r['html']}")
    print(json.dumps(r["metrics"], indent=2))
    print(f"[done] {time.time() - t0:.1f}s")


def cmd_assemble(a):
    from . import assemble
    c = _cfg(a)
    assemble.assemble(c, pipeline.load_inventory(c), _tree(c, a), dry_run=a.dry_run)


def cmd_build(a):
    from . import build
    c = _cfg(a)
    if a.fix_iterations is not None:
        c.build["fix_iterations"] = a.fix_iterations
    try:
        r = build.build(c, _tree(c, a), _project_paths(c), dry_run=a.dry_run)
    finally:
        llm.shutdown()
    print(json.dumps(r, indent=2)[:4000])
    sys.exit(0 if r.get("ok", True) else 1)


def cmd_cf_start(a):
    from . import cuttlefish
    c = _cfg(a)
    r = cuttlefish.start(c, _tree(c, a), dry_run=a.dry_run)
    print(json.dumps(r, indent=2))
    sys.exit(0 if r.get("ok", True) else 1)


def cmd_cf_stop(a):
    from . import cuttlefish
    c = _cfg(a)
    sys.exit(cuttlefish.stop(c, _tree(c, a)))


def cmd_cts(a):
    from . import cts, cuttlefish
    c = _cfg(a)
    if a.modules:
        c.cts["modules"] = a.modules.split(",")
    if a.baseline:
        c.cts["baseline"] = str(Path(a.baseline).resolve())
    tree = Path(a.tree).resolve() if a.tree else (Path(c.build["tree"]) if c.build.get("tree") else None)
    r = cts.run(c, a.serial or cuttlefish.serial(c), tree, dry_run=a.dry_run)
    print(json.dumps({k: v for k, v in r.items() if k != "comparison"}, indent=2))
    if r.get("comparison"):
        print(json.dumps(r["comparison"]["counts"], indent=2))
    sys.exit(0 if r.get("ok", True) else 1)


def cmd_cts_compare(a):
    from . import cts
    r = cts.compare(cts.parse_result(a.baseline), cts.parse_result(a.current))
    if a.output:
        Path(a.output).write_text(json.dumps(r, indent=2))
    print(json.dumps(r["counts"], indent=2))
    for k in r["regressions"][:a.show]:
        print("REGRESSION", k, "-", r["failure_messages"].get(k, ""))


def cmd_compare(a):
    from . import compare
    c = _cfg(a)
    r = compare.compare(c, a.other_manifest, a.label)
    print(json.dumps(r, indent=2))


def cmd_push(a):
    """Push migration branches to the downstream Gerrit (explicit opt-in)."""
    from .git import Git
    from .workspace import repo_dir
    c = _cfg(a)
    tpl = c.downstream_remote.get("push_url_template")
    if not tpl:
        sys.exit("error: set [output] push_url_template, e.g. ssh://gerrit.example:29418/{name}")
    states = pipeline.load_states(c)
    for p in pipeline.load_inventory(c):
        head = (states.get(p.path, {}).get("replay") or {}).get("head")
        if not head or p.category not in (inv.AOSP, inv.VENDOR):
            continue
        url = tpl.format(name=p.src_name, path=p.path)
        cmd = ["push", url, f"{head}:refs/heads/{c.branch}"]
        print(("PUSH " if a.yes else "DRY  ") + f"git -C {repo_dir(c, p.path)} " + " ".join(cmd))
        if a.yes:
            Git(repo_dir(c, p.path)).run(*cmd)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="qssi-migrate", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default="migration.toml")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_):
        p = sub.add_parser(name, help=help_)
        p.set_defaults(fn=fn)
        return p

    def proj_opts(p):
        p.add_argument("--only", action="append", help="project path glob (repeatable)")
        p.add_argument("--force", action="store_true", help="ignore cached per-project state")
        p.add_argument("-j", "--jobs", type=int)
        p.add_argument("--method", action="append", metavar="GLOB=METHOD",
                       help="migration path per project: replay|squash|merge|pin|upstream|drop (repeatable)")
        p.add_argument("--resolver-chain", help="override [resolver] chain, e.g. override,strategies,llm,agent")
        p.add_argument("--no-llm", action="store_true", help="deterministic run: no LLM/agent strategies")

    add("inventory", cmd_inventory, "classify projects from the manifests")
    p = add("analyze", cmd_analyze, "fetch refs and classify downstream patches (no replay)")
    proj_opts(p)
    p.add_argument("--fresh-inventory", action="store_true")
    proj_opts(add("replay", cmd_replay, "migrate projects (replay/squash/merge per project)"))
    p = add("scan", cmd_scan, "static Android 17 readiness checks on downstream code")
    p.add_argument("--autofix", action="store_true")
    add("manifest", cmd_manifest, "write the migrated manifest")
    add("report", cmd_report, "write report.{json,md,html}")
    proj_opts(add("migrate", cmd_migrate, "inventory + replay + scan + manifest + report"))

    p = add("assemble", cmd_assemble, "check migrated projects out into an AOSP target tree")
    p.add_argument("--tree")
    p.add_argument("--dry-run", action="store_true")
    p = add("build", cmd_build, "build the assembled tree (optional agent fix loop)")
    p.add_argument("--tree")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--fix-iterations", type=int)
    for name, fn in (("cf-start", cmd_cf_start), ("cf-stop", cmd_cf_stop)):
        p = add(name, fn, f"{name.replace('cf-', '')} Cuttlefish")
        p.add_argument("--tree")
        if name == "cf-start":
            p.add_argument("--dry-run", action="store_true")
    p = add("cts", cmd_cts, "run CTS on the device and compare with a baseline")
    p.add_argument("--tree")
    p.add_argument("--serial")
    p.add_argument("--modules", help="comma-separated module list (overrides [cts] modules)")
    p.add_argument("--baseline", help="baseline test_result.xml (e.g. vanilla AOSP 17 Cuttlefish)")
    p.add_argument("--dry-run", action="store_true")
    p = add("cts-compare", cmd_cts_compare, "diff two test_result.xml files")
    p.add_argument("baseline")
    p.add_argument("current")
    p.add_argument("-o", "--output")
    p.add_argument("--show", type=int, default=50)
    p = add("compare", cmd_compare, "compare migrated branches with another tool's manifest (e.g. Devin)")
    p.add_argument("other_manifest")
    p.add_argument("--label", default="other")
    p = add("push", cmd_push, "push migration branches to the downstream Gerrit")
    p.add_argument("--yes", action="store_true", help="actually push (default: print commands)")

    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
