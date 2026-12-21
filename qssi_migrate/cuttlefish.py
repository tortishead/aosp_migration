"""Start/stop a Cuttlefish device from a built tree and wait for boot.

Host requirements (checked by `preflight`): x86_64/arm64 Linux with /dev/kvm, the
cuttlefish-base / cuttlefish-user host packages, user in groups kvm, cvdnetwork, render.
"""

from __future__ import annotations

import grp
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

from .build import env_prefix, run_script
from .config import Config


def serial(cfg: Config) -> str:
    inst = int(cfg.cuttlefish.get("instance", 1))
    return cfg.cuttlefish.get("serial", f"0.0.0.0:{6520 + inst - 1}")


def preflight() -> list[str]:
    problems = []
    if not os.path.exists("/dev/kvm"):
        problems.append("/dev/kvm missing: Cuttlefish needs hardware virtualization (bare metal or nested-virt VM)")
    elif not os.access("/dev/kvm", os.R_OK | os.W_OK):
        problems.append("/dev/kvm not accessible: add the user to group 'kvm'")
    try:
        groups = {grp.getgrgid(g).gr_name for g in os.getgroups()}
        for need in ("cvdnetwork", "kvm"):
            if need not in groups:
                problems.append(f"user not in group '{need}' (install cuttlefish-base, then usermod -aG)")
    except KeyError:
        pass
    if not shutil.which("adb"):
        problems.append("adb not on PATH (it is after `lunch` in a built tree)")
    return problems


def start_script(cfg: Config, tree: Path) -> str:
    c = cfg.cuttlefish
    args = " ".join(shlex.quote(a) for a in c.get("args", ["--cpus=8", "--memory_mb=16384"]))
    inst = int(c.get("instance", 1))
    if c.get("launcher", "launch_cvd") == "cvd":
        cmd = (f"cvd create --host_path=\"$ANDROID_HOST_OUT\" --product_path=\"$ANDROID_PRODUCT_OUT\" "
               f"--num_instances=1 --base_instance_num={inst} {args}")
    else:
        cmd = (f"launch_cvd --daemon --report_anonymous_usage_stats=n --base_instance_num={inst} "
               f"--resume=false {args}")
    return f"#!/bin/bash\nset -o pipefail\n{env_prefix(cfg, tree)}{cmd}\n"


def stop_script(cfg: Config, tree: Path) -> str:
    c = cfg.cuttlefish
    cmd = c.get("stop_command") or ("cvd stop" if c.get("launcher") == "cvd" else "stop_cvd")
    return f"#!/bin/bash\n{env_prefix(cfg, tree)}{cmd}\n"


def wait_boot(dev: str, timeout: int = 900) -> bool:
    deadline = time.time() + timeout
    subprocess.run(["adb", "connect", dev], capture_output=True)
    while time.time() < deadline:
        p = subprocess.run(["adb", "-s", dev, "shell", "getprop", "sys.boot_completed"],
                           capture_output=True, text=True)
        if p.stdout.strip() == "1":
            return True
        time.sleep(5)
    return False


def start(cfg: Config, tree: Path, dry_run: bool = False, log=print) -> dict:
    out = cfg.workdir / "cuttlefish"
    script = start_script(cfg, tree)
    if dry_run:
        out.mkdir(parents=True, exist_ok=True)
        (out / "start.sh").write_text(script)
        return {"dry_run": True, "script": str(out / "start.sh"), "serial": serial(cfg)}
    problems = preflight()
    if problems and not cfg.cuttlefish.get("skip_preflight"):
        return {"ok": False, "problems": problems}
    rc = run_script(script, out / "start.log")
    if rc != 0:
        return {"ok": False, "log": str(out / "start.log"), "rc": rc}
    dev = serial(cfg)
    booted = wait_boot(dev, int(cfg.cuttlefish.get("boot_timeout", 900)))
    log(f"[cuttlefish] {dev} boot_completed={booted}")
    return {"ok": booted, "serial": dev, "log": str(out / "start.log")}


def stop(cfg: Config, tree: Path) -> int:
    return run_script(stop_script(cfg, tree), cfg.workdir / "cuttlefish" / "stop.log")
