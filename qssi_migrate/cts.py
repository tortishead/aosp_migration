"""Run CTS (cts-tradefed) against a device, parse test_result.xml, diff against a baseline.

Recommended baseline: the same CTS run on *vanilla* AOSP 17 Cuttlefish (same lunch target,
no downstream changes). A test failing on the migrated build but passing on vanilla is a
regression caused by the downstream code or the migration, not by Cuttlefish itself.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import Config

PASS = "pass"
FAIL = "fail"


@dataclass
class CtsResult:
    source: str
    summary: dict
    modules: dict = field(default_factory=dict)   # "abi module" -> {"done": bool, "pass": int, "total": int}
    tests: dict = field(default_factory=dict)     # "abi module#Class#test" -> result
    failures: dict = field(default_factory=dict)  # key -> first line of failure message

    def to_dict(self):
        return asdict(self)


def parse_result(path: str | Path) -> CtsResult:
    root = ET.parse(path).getroot()
    summ = root.find("Summary")
    summary = dict(summ.attrib) if summ is not None else {}
    summary.update({k: root.attrib[k] for k in ("suite_version", "suite_plan", "start_display",
                                                 "end_display", "devices") if k in root.attrib})
    build = root.find("Build")
    if build is not None:
        summary["build_fingerprint"] = build.attrib.get("build_fingerprint", "")
    res = CtsResult(source=str(path), summary=summary)
    for mod in root.iter("Module"):
        mkey = f"{mod.attrib.get('abi', '')} {mod.attrib['name']}".strip()
        res.modules[mkey] = {"done": mod.attrib.get("done", "true") == "true",
                             "pass": int(mod.attrib.get("pass", 0)),
                             "total": int(mod.attrib.get("total_tests", 0))}
        for tc in mod.iter("TestCase"):
            for t in tc.iter("Test"):
                key = f"{mkey}#{tc.attrib['name']}#{t.attrib['name']}"
                r = t.attrib.get("result", "")
                res.tests[key] = r
                if r == FAIL:
                    fl = t.find("Failure")
                    msg = (fl.attrib.get("message", "") if fl is not None else "").splitlines()
                    res.failures[key] = msg[0][:300] if msg else ""
    return res


def compare(baseline: CtsResult, current: CtsResult) -> dict:
    """Regressions = fail now, pass in baseline. New failures = fail now, absent in baseline."""
    reg, fixed, new_fail, missing = [], [], [], []
    for k, r in current.tests.items():
        b = baseline.tests.get(k)
        if r == FAIL and b == PASS:
            reg.append(k)
        elif r == FAIL and b is None:
            new_fail.append(k)
        elif r == PASS and b == FAIL:
            fixed.append(k)
    for k, b in baseline.tests.items():
        if b == PASS and k not in current.tests:
            missing.append(k)
    incomplete = [m for m, v in current.modules.items() if not v["done"]
                  and baseline.modules.get(m, {}).get("done", False)]

    def by_module(keys):
        out: dict[str, int] = {}
        for k in keys:
            m = k.split("#", 1)[0]
            out[m] = out.get(m, 0) + 1
        return dict(sorted(out.items(), key=lambda x: -x[1]))

    return {
        "baseline": baseline.source, "current": current.source,
        "counts": {"regressions": len(reg), "new_failures": len(new_fail), "fixed": len(fixed),
                   "missing_passes": len(missing), "incomplete_modules": len(incomplete)},
        "regressions": sorted(reg), "regressions_by_module": by_module(reg),
        "new_failures": sorted(new_fail), "fixed": sorted(fixed),
        "missing_passes": sorted(missing)[:2000], "incomplete_modules": sorted(incomplete),
        "failure_messages": {k: current.failures.get(k, "") for k in reg + new_fail},
    }


def tradefed_path(cfg: Config, tree: Path | None) -> Path:
    if cfg.cts.get("tradefed"):
        p = Path(cfg.cts["tradefed"]).expanduser()
        return p if p.is_absolute() else (cfg.path.parent / p)
    if tree is None:
        raise ValueError("[cts] tradefed not set and no tree given")
    return tree / "out/host/linux-x86/cts/android-cts/tools/cts-tradefed"


def command(cfg: Config, tradefed: Path, dev: str) -> list[str]:
    c = cfg.cts
    cmd = [str(tradefed), "run", "commandAndExit", c.get("plan", "cts"), "-s", dev]
    for m in c.get("modules", []):
        cmd += ["--include-filter", m]
    for x in c.get("exclude", []):
        cmd += ["--exclude-filter", x]
    if int(c.get("shards", 1)) > 1:
        cmd += ["--shard-count", str(c["shards"])]
    cmd += [str(a) for a in c.get("extra_args", [])]
    return cmd


def run(cfg: Config, dev: str, tree: Path | None = None, dry_run: bool = False, log=print) -> dict:
    tf = tradefed_path(cfg, tree)
    cmd = command(cfg, tf, dev)
    out = cfg.workdir / "cts"
    out.mkdir(parents=True, exist_ok=True)
    if dry_run:
        (out / "cts.sh").write_text("#!/bin/bash\n" + shlex.join(cmd) + "\n")
        return {"dry_run": True, "command": shlex.join(cmd)}
    results_dir = tf.parent.parent / "results"
    t0 = time.time()
    log(f"[cts] {shlex.join(cmd)}")
    with open(out / "tradefed.log", "w") as f:
        p = subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT, env={**os.environ},
                           timeout=cfg.cts.get("timeout"))
    newest = None
    if results_dir.exists():
        cands = [d for d in results_dir.iterdir() if d.is_dir() and (d / "test_result.xml").exists()
                 and d.stat().st_mtime >= t0 - 5]
        newest = max(cands, key=lambda d: d.stat().st_mtime, default=None)
    if newest is None:
        return {"ok": False, "rc": p.returncode, "log": str(out / "tradefed.log"),
                "error": "no test_result.xml produced"}
    res = parse_result(newest / "test_result.xml")
    data = {"ok": True, "rc": p.returncode, "result_dir": str(newest), "summary": res.summary}
    if cfg.cts.get("baseline"):
        base = Path(cfg.cts["baseline"]).expanduser()
        base = base if base.is_absolute() else cfg.path.parent / base
        data["comparison"] = compare(parse_result(base), res)
    (out / "cts.json").write_text(json.dumps(data, indent=2))
    return data
