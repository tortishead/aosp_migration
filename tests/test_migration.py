import re
import subprocess
from pathlib import Path

import pytest

from qssi_migrate import config, inventory as inv, llm, manifest as mf, pipeline, report
from qssi_migrate.git import Git
from qssi_migrate.workspace import worktree_dir


def run_all(cfg, methods=None):
    if methods:
        config.apply_method_overrides(cfg, methods)
    plans = pipeline.run_inventory(cfg)
    res = pipeline.run_projects(cfg, plans, progress=lambda *a: None)
    return plans, res


def statuses(st):
    return {p["subject"]: (p["status"], p["result"]) for p in st["stack"]["patches"]}


# ---------------------------------------------------------------------------
def test_inventory_categories(cfg):
    plans = {p.path: p for p in inv.build(cfg)}
    assert plans["frameworks/base"].category == inv.AOSP
    assert plans["build/soong"].category == inv.AOSP
    assert plans["packages/services/Car"].category == inv.AOSP
    assert plans["packages/services/Car"].target_path == "packages/services/car"
    assert plans["packages/apps/Legacy"].category == inv.REMOVED_UPSTREAM
    assert plans["vendor/oem/hmi"].category == inv.DOWNSTREAM_ONLY
    assert plans["vendor/oem/unused"].category == inv.DROPPED
    v = plans["vendor/qcom/opensource/display"]
    assert v.category == inv.VENDOR and v.origin == "vendor"
    assert v.target_revision == "refs/tags/LA.QSSI.17.0.r1-01"
    assert plans["packages/apps/Browser2"].category == inv.REMOVED_DOWNSTREAM
    assert plans["packages/modules/NewThing"].category == inv.NEW_UPSTREAM


def test_patch_classification_and_default_replay(cfg):
    _, res = run_all(cfg)
    fb = res["frameworks/base"]
    assert fb["status"] == "ok", fb.get("traceback")
    s = statuses(fb)
    assert s["OEM: add car feature"] == ("carry", "applied")
    assert s["OEM: tune x"] == ("carry", "conflict")
    assert s["Backport-able upstream fix (backport)"][0] == "upstreamed"
    assert s["QCOM: display tweak"] == ("carry", "applied")
    assert s["OEM: experiment"][0] == "cancelled"
    assert s['Revert "OEM: experiment"'][0] == "cancelled"
    assert s["OEM: identical change"][0] == "upstreamed"
    assert s["OEM: tune line 18"] == ("carry", "empty")
    assert s["Google: unreleased aosp fix"][0] == "report"
    layers = {p["subject"]: p["layer"] for p in fb["stack"]["patches"]}
    assert layers["QCOM: display tweak"] == "qualcomm"
    assert layers["OEM: add car feature"] == "oem"
    # the migrated branch sits on the AOSP 17 tag and keeps provenance (-x)
    w = Git(worktree_dir(cfg, "frameworks/base"))
    assert w.is_ancestor("refs/migration/target", "HEAD")
    assert "cherry picked from commit" in w.out("log", "-1", "--format=%B")
    # untouched project: no branch, unchanged in manifest
    assert res["build/soong"]["stack"]["patches"] == []


def test_vendor_project_rebased_on_vendor_target(cfg):
    _, res = run_all(cfg)
    v = res["vendor/qcom/opensource/display"]
    assert v["status"] == "ok", v.get("traceback")
    assert v["stack"]["counts"] == {"carry": 1}
    assert v["replay"]["conflicts"] == 1  # OEM change next to a Qualcomm 17 change
    w = Git(worktree_dir(cfg, "vendor/qcom/opensource/display"))
    assert w.is_ancestor("refs/migration/target", "HEAD")


@pytest.mark.parametrize("method", ["replay", "squash", "merge", "pin", "upstream", "drop"])
def test_migration_paths(cfg, method):
    plans, res = run_all(cfg, [f"frameworks/base={method}"])
    fb = res["frameworks/base"]
    assert fb["status"] == "ok", fb.get("traceback")
    assert fb["method"] == method
    summary = pipeline.run_manifest(cfg, plans)
    m = mf.parse(summary["file"])
    if method == "drop":
        assert "frameworks/base" not in m.projects
    elif method == "upstream":
        assert m.projects["frameworks/base"].name == "platform/frameworks/base"
        assert m.projects["frameworks/base"].revision is None  # default = AOSP 17 tag
    elif method == "pin":
        assert m.projects["frameworks/base"].revision == "oem-16"
    elif method == "replay":
        assert m.projects["frameworks/base"].revision == "migration/android-17"
    else:  # squash/merge conflict without AI -> flagged failed, never silently vanilla+ok
        assert "frameworks/base" in summary["failed"]


def test_squash_reports_conflict_files(cfg):
    _, res = run_all(cfg, ["frameworks/base=squash"])
    rp = res["frameworks/base"]["replay"]
    assert rp["conflict_files"] == ["core/Foo.java"]
    assert rp["conflicts"] == 4 and rp["head"] is None  # counted in patches; no branch produced


# ---- AI / external resolution ---------------------------------------------
class FakeBackend(llm.Backend):
    """Resolves the fixture conflicts the way a good model would."""
    ANSWERS = {"core/Foo.java": "long x = 2L; // oem",
               "display.cpp": "int fps = 120;\nint mode = 2; // cluster"}

    def __init__(self):
        self.prompts = []

    def complete_json(self, system, prompt, schema):
        self.prompts.append(prompt)
        f = re.search(r"^File: (.+)$", prompt, re.M).group(1)
        n = len(re.findall(r'<conflict id="\d+">', prompt))
        return {"hunks": [{"id": i, "resolved": self.ANSWERS[f], "confidence": "high",
                           "explanation": "kept upstream type change, re-applied downstream value"}
                          for i in range(n)]}

    def run_agent(self, system, prompt, workdir, allow_shell=False):
        for f, ans in self.ANSWERS.items():
            p = Path(workdir) / f
            if p.exists() and "<<<<<<<" in p.read_text():
                text = p.read_text()
                text = re.sub(r"<<<<<<<.*?>>>>>>>[^\n]*\n", ans + "\n", text, flags=re.S)
                p.write_text(text)
        return llm.AgentResult(True, "ported")


@pytest.mark.parametrize("strategy", ["llm", "agent"])
def test_ai_resolution(cfg, strategy):
    fake = FakeBackend()
    llm.set_backend(fake)
    cfg.resolver["chain"] = ["override", "strategies", strategy]
    plans, res = run_all(cfg)
    fb = res["frameworks/base"]
    assert statuses(fb)["OEM: tune x"] == ("carry", "resolved")
    assert fb["replay"]["resolved_by"] == {strategy: 1}
    w = Git(worktree_dir(cfg, "frameworks/base"))
    assert "long x = 2L; // oem" in (w.path / "core/Foo.java").read_text()
    assert "<<<<<<<" not in (w.path / "core/Foo.java").read_text()
    log = w.out("log", "--format=%B", "refs/migration/target..HEAD")
    assert f"Migration-Resolved-By: {strategy}" in log
    v = res["vendor/qcom/opensource/display"]
    assert v["replay"]["resolved"] == 1
    disp = (worktree_dir(cfg, "vendor/qcom/opensource/display") / "display.cpp").read_text()
    assert disp == "int fps = 120;\nint mode = 2; // cluster\n"
    if strategy == "llm":  # the model saw upstream as OURS and the downstream patch
        assert "<ours>\nlong x = 1L;" in fake.prompts[0] and "int x = 2; // oem" in fake.prompts[0]
    r = report.write(cfg)
    assert r["metrics"]["auto_resolved"] >= 2


def test_llm_low_confidence_is_rejected(cfg):
    class Unsure(FakeBackend):
        def complete_json(self, system, prompt, schema):
            out = super().complete_json(system, prompt, schema)
            for h in out["hunks"]:
                h["confidence"] = "low"
            return out
    llm.set_backend(Unsure())
    cfg.resolver["chain"] = ["llm"]
    _, res = run_all(cfg)
    p = next(p for p in res["frameworks/base"]["stack"]["patches"] if p["subject"] == "OEM: tune x")
    assert p["result"] == "conflict" and "confidence" in p["detail"]


def test_merge_mode_swaps_sides_for_model(cfg):
    fake = FakeBackend()
    llm.set_backend(fake)
    cfg.resolver["chain"] = ["llm"]
    _, res = run_all(cfg, ["frameworks/base=merge"])
    fb = res["frameworks/base"]
    assert fb["replay"]["method"] == "merge" and fb["replay"]["resolved"] > 0, fb["replay"]
    # in a merge git's "ours" is downstream; the model must still see AOSP as <ours>
    prompt = next(p for p in fake.prompts if "core/Foo.java" in p)
    assert "<ours>\nlong x = 1L;" in prompt
    w = Git(worktree_dir(cfg, "frameworks/base"))
    assert len(w.out("log", "-1", "--format=%P").split()) == 2  # merge commit
    assert w.is_ancestor("refs/migration/target", "HEAD")
    assert w.is_ancestor("refs/migration/downstream", "HEAD")


def test_command_resolver(cfg, world):
    script = world / "resolve.py"
    script.write_text(
        "import os, pathlib, re\n"
        "for f in os.environ['QM_FILES'].splitlines():\n"
        "    p = pathlib.Path(os.environ['QM_WORKTREE']) / f\n"
        "    t = p.read_text()\n"
        "    p.write_text(re.sub(r'<<<<<<<.*?>>>>>>>[^\\n]*\\n', 'long x = 2L; // oem\\n', t, flags=re.S))\n")
    cfg.resolver["chain"] = ["command"]
    cfg.resolver["command"] = f"python3 {script}"
    _, res = run_all(cfg)
    assert res["frameworks/base"]["replay"]["resolved_by"] == {"command": 1}


def test_override_patch(cfg, world):
    # a human (or another agent) supplies the ported version of the conflicting commit once
    _, res = run_all(cfg)
    p2 = next(p for p in res["frameworks/base"]["stack"]["patches"] if p["subject"] == "OEM: tune x")
    w = Git(worktree_dir(cfg, "frameworks/base"))
    f = w.path / "core/Foo.java"
    f.write_text(f.read_text().replace("long x = 1L;", "long x = 2L; // oem"))
    patch = w.out("diff")
    w.run("checkout", "--", ".")
    od = world / "overrides" / "frameworks/base"
    od.mkdir(parents=True)
    (od / f"{p2['sha']}.patch").write_text(patch + "\n")
    pipeline.run_projects(cfg, pipeline.load_inventory(cfg), force=True, progress=lambda *a: None)
    st = pipeline.load_state(cfg, "frameworks/base")
    assert statuses(st)["OEM: tune x"] == ("carry", "resolved")
    assert st["replay"]["resolved_by"] == {"override": 1}
    log = Git(worktree_dir(cfg, "frameworks/base")).out("log", "--format=%an %s", "-5")
    assert "Dev Oem OEM: tune x" in log  # authorship preserved


# ---- scan / report / compare ----------------------------------------------
def test_scan_only_downstream_code(cfg):
    plans, _ = run_all(cfg)
    f = pipeline.run_scan(cfg, plans)
    rules = {(x["rule"], x["project"], x["file"]) for x in f}
    assert ("sdk-level-pin", "packages/services/Car", "Android.bp") in rules
    assert ("java-version-pin", "packages/services/Car", "Android.bp") in rules
    assert ("android-mk", "vendor/oem/hmi", "Android.mk") in rules
    assert ("hidl-interface", "vendor/oem/hmi", "hal/Android.bp") in rules
    assert ("elf-16k-alignment", "vendor/oem/hmi", "lib/libhmi.so") in rules
    # upstream-owned AndroidManifest.xml (targetSdk 36) is not downstream code
    assert not any(x["file"] == "AndroidManifest.xml" for x in f)


def test_report_files(cfg):
    run_all(cfg)
    pipeline.run_manifest(cfg, pipeline.load_inventory(cfg))
    r = report.write(cfg)
    md = Path(r["md"]).read_text()
    assert "## Patches by provenance layer" in md and "| qualcomm |" in md
    assert Path(r["html"]).read_text().startswith("<!DOCTYPE html>")
    assert r["metrics"]["patches_total"] == 12


def test_compare_with_other_solution(cfg, world):
    plans, res = run_all(cfg)
    # "other tool": carried Car perfectly (same commit), left frameworks/base vanilla
    car_repo = cfg.workdir / "git" / "packages/services/Car"
    fb_repo = cfg.workdir / "git" / "frameworks/base"
    car_head = res["packages/services/Car"]["replay"]["head"]
    other = world / "other.xml"
    other.write_text(f'''<manifest><remote name="r" fetch="{cfg.workdir / 'git'}"/>
      <default remote="r"/>
      <project name="packages/services/Car" path="packages/services/car" revision="{car_head}"/>
      <project name="frameworks/base" path="frameworks/base" revision="refs/migration/target"/>
    </manifest>''')
    assert car_repo.exists() and fb_repo.exists()
    from qssi_migrate import compare
    r = compare.compare(cfg, str(other), "devin", log=lambda *a: None)
    rows = {x["path"]: x for x in __import__("json").loads(Path(r["file"]).read_text())["projects"]}
    assert rows["packages/services/Car"]["identical_tree"] is True
    assert rows["frameworks/base"]["identical_tree"] is False
    assert rows["frameworks/base"]["other_coverage"]["landed"] == 0
    assert rows["frameworks/base"]["ours_coverage"]["landed"] >= 2


def test_cli_migrate_and_dry_runs(world):
    env_py = ["python3", "-m", "qssi_migrate", "-c", str(world / "migration.toml")]
    root = Path(__file__).parent.parent
    run = lambda *a: subprocess.run([*env_py, *a], cwd=world, capture_output=True, text=True,
                                    env={**__import__("os").environ, "PYTHONPATH": str(root)})
    r = run("migrate", "--no-llm", "--method", "frameworks/base=replay")
    assert r.returncode == 0, r.stderr
    assert "[report]" in r.stdout
    tree = world / "a17"
    tree.mkdir()
    for cmd in (["assemble", "--tree", str(tree), "--dry-run"], ["build", "--tree", str(tree), "--dry-run"],
                ["cf-start", "--tree", str(tree), "--dry-run"], ["cts", "--tree", str(tree), "--dry-run",
                                                                 "--modules", "CtsCarTestCases"]):
        r = run(*cmd)
        assert r.returncode == 0, (cmd, r.stderr)
    assert "lunch" in (world / "work/build/build.sh").read_text()
    assert "launch_cvd --daemon" in (world / "work/cuttlefish/start.sh").read_text()
    assert "--include-filter CtsCarTestCases" in (world / "work/cts/cts.sh").read_text()
