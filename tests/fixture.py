"""Builds a miniature AOSP + downstream world with every migration situation in it.

Layout under `root`:
  aosp/<name>.git          upstream bare repos with tags android-16.0.0_r1 / android-17.0.0_r1
  src/<path>               downstream checkouts (the "QSSI Android 16" tree)
  manifests/*.xml          AOSP 16, AOSP 17 and downstream manifests
  migration.toml           a ready config

frameworks/base downstream stack (in order):
  P1 oem   add Car.java                       -> applied cleanly
  P2 oem   edit a line refactored upstream    -> conflict (LLM / command / override resolve it)
  P3 oem   backport with upstream Change-Id   -> upstreamed (Change-Id)
  P4 qcom     touch Display.java                 -> carried (layer qualcomm)
  P5 oem   tweak, P6 reverts it               -> both cancelled
  P7 oem   identical to an A17 commit         -> upstreamed (patch-id)
  P8 oem   subset of a bigger A17 change      -> empty on replay
  P9 google   AOSP commit not in A17             -> report (layer policy)
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ENV = {**os.environ, "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
       "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z", "LC_ALL": "C"}

OEM = ("Dev Oem", "dev@oem.example")
QCOM = ("Dev Qcom", "dev@quicinc.com")
GOOGLE = ("Dev Google", "dev@google.com")
AOSP_DEV = ("AOSP Dev", "dev@android.com")


def git(cwd, *args, author=AOSP_DEV, check=True):
    env = {**ENV, "GIT_AUTHOR_NAME": author[0], "GIT_AUTHOR_EMAIL": author[1],
           "GIT_COMMITTER_NAME": author[0], "GIT_COMMITTER_EMAIL": author[1]}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=check,
                          capture_output=True, text=True).stdout.strip()


def write(repo: Path, rel: str, content: str):
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)


def commit(repo: Path, msg: str, files: dict[str, str | None], author=AOSP_DEV, change_id=None):
    for rel, content in files.items():
        if content is None:
            git(repo, "rm", "-q", rel)
        else:
            write(repo, rel, content)
            git(repo, "add", rel)
    if change_id:
        msg += f"\n\nChange-Id: {change_id}"
    git(repo, "commit", "-q", "-m", msg, author=author)
    return git(repo, "rev-parse", "HEAD")


def cid(n: int) -> str:
    return "I" + f"{n:040x}"


FOO = "".join(f"line {i}\n" for i in range(1, 21))


def _lines(base: str, changes: dict[int, str]) -> str:
    ls = base.splitlines(keepends=True)
    for i, v in changes.items():
        ls[i - 1] = v + "\n"
    return "".join(ls)


def build(root: Path) -> Path:
    root = Path(root)
    aosp, src, work = root / "aosp", root / "src", root / "scratch"
    for d in (aosp, src, work, root / "manifests"):
        d.mkdir(parents=True, exist_ok=True)

    def new_upstream(name: str) -> Path:
        bare = aosp / f"{name}.git"
        bare.mkdir(parents=True)
        git(bare, "init", "-q", "--bare")
        w = work / name
        w.mkdir(parents=True)
        git(w, "init", "-q", "-b", "main")
        git(w, "remote", "add", "origin", str(bare))
        return w

    def push(w: Path):
        git(w, "push", "-q", "origin", "--all")
        git(w, "push", "-q", "origin", "--tags")

    # ---- frameworks/base -------------------------------------------------
    w = new_upstream("platform/frameworks/base")
    root_sha = commit(w, "Initial", {"core/Foo.java": FOO, "core/Display.java": "display v1\n",
                                     "core/Util.java": "util a\nutil b\nutil c\n"})
    # android16 release branch
    git(w, "checkout", "-q", "-b", "android16-release")
    commit(w, "Fix crash on boot", {"core/Util.java": "util a\nutil b fixed\nutil c\n"},
           change_id=cid(1))
    git(w, "tag", "android-16.0.0_r1")
    # main -> android17
    git(w, "checkout", "-q", "main")
    commit(w, "Refactor Foo to long", {"core/Foo.java": _lines(FOO, {5: "long x = 1L;"})})
    commit(w, "Fix crash on boot", {"core/Util.java": "util a\nutil b fixed\nutil c\n"},
           change_id=cid(1))
    commit(w, "Backport-able upstream fix", {"core/Foo.java": _lines(FOO, {5: "long x = 1L;", 12: "line 12 upstream fix"})},
           change_id=cid(3))
    commit(w, "Identical change", {"core/Ident.java": "identical\n"}, change_id=cid(70))
    commit(w, "Big change", {"core/Foo.java": _lines(FOO, {5: "long x = 1L;", 12: "line 12 upstream fix",
                                                            10: "line 10 big", 18: "line 18 tuned"})},
           change_id=cid(80))
    git(w, "tag", "android-17.0.0_r1")
    push(w)

    # downstream tree: clone A16 and add the stack
    d = src / "frameworks/base"
    git(root, "clone", "-q", str(aosp / "platform/frameworks/base.git"), str(d))
    git(d, "checkout", "-q", "-b", "oem-16", "android-16.0.0_r1")
    commit(d, "OEM: add car feature", {"core/Car.java": "car\n"}, OEM, cid(101))
    commit(d, "OEM: tune x", {"core/Foo.java": _lines(FOO, {5: "int x = 2; // oem"})}, OEM, cid(102))
    commit(d, "Backport-able upstream fix (backport)",
           {"core/Foo.java": _lines(FOO, {5: "int x = 2; // oem", 12: "line 12 upstream fix"})},
           OEM, cid(3))
    commit(d, "QCOM: display tweak", {"core/Display.java": "display v1 qcom\n"}, QCOM, cid(104))
    p5 = commit(d, "OEM: experiment", {"core/Exp.java": "exp\n"}, OEM, cid(105))
    commit(d, f'Revert "OEM: experiment"\n\nThis reverts commit {p5}.', {"core/Exp.java": None},
           OEM, cid(106))
    commit(d, "OEM: identical change", {"core/Ident.java": "identical\n"}, OEM, cid(107))
    commit(d, "OEM: tune line 18",
           {"core/Foo.java": _lines(FOO, {5: "int x = 2; // oem", 12: "line 12 upstream fix",
                                         18: "line 18 tuned"})}, OEM, cid(108))
    commit(d, "Google: unreleased aosp fix", {"core/G.java": "g\n"}, GOOGLE, cid(109))

    # ---- build/soong: untouched -------------------------------------------
    w = new_upstream("platform/build/soong")
    commit(w, "soong init", {"Android.bp": "// soong\n"})
    git(w, "tag", "android-16.0.0_r1")
    commit(w, "soong a17", {"Android.bp": "// soong 17\n"})
    git(w, "tag", "android-17.0.0_r1")
    push(w)
    git(root, "clone", "-q", "-b", "android-16.0.0_r1", str(aosp / "platform/build/soong.git"),
        str(src / "build/soong"))

    # ---- packages/apps/Legacy: removed upstream in 17, patched downstream --
    w = new_upstream("platform/packages/apps/Legacy")
    commit(w, "legacy", {"Legacy.java": "legacy\n"})
    git(w, "tag", "android-16.0.0_r1")
    git(w, "tag", "android-17.0.0_r1")
    push(w)
    d = src / "packages/apps/Legacy"
    git(root, "clone", "-q", "-b", "android-16.0.0_r1", str(aosp / "platform/packages/apps/Legacy.git"), str(d))
    git(d, "checkout", "-q", "-b", "oem-16")
    commit(d, "OEM: legacy tweak", {"Legacy.java": "legacy oem\n"}, OEM, cid(201))

    # ---- packages/services/Car: moved path upstream, clean patch -----------
    w = new_upstream("platform/packages/services/Car")
    commit(w, "car svc", {"service/CarService.java": "svc\n", "AndroidManifest.xml":
                          '<manifest android:targetSdkVersion="36"/>\n'})
    git(w, "tag", "android-16.0.0_r1")
    commit(w, "car svc 17", {"service/Other.java": "other\n"})
    git(w, "tag", "android-17.0.0_r1")
    push(w)
    d = src / "packages/services/Car"
    git(root, "clone", "-q", "-b", "android-16.0.0_r1", str(aosp / "platform/packages/services/Car.git"), str(d))
    git(d, "checkout", "-q", "-b", "oem-16")
    commit(d, "OEM: car service hook", {"service/CarService.java": "svc\noem hook\n",
                                           "Android.bp": 'android_app { name: "x", target_sdk_version: "36", java_version: "1.8" }\n'},
           OEM, cid(301))

    # ---- Qualcomm vendor project: in QC QSSI 16 and 17 releases, OEM patch on top
    qc = root / "qcom"
    qc.mkdir(exist_ok=True)
    w = new_upstream("qc-tmp")  # helper repo, re-pointed below
    git(w, "remote", "set-url", "origin", str(_bare(qc / "platform/vendor/qcom-opensource/display.git")))
    commit(w, "qc display", {"display.cpp": "int fps = 60;\nint mode = 0;\n"}, QCOM)
    git(w, "tag", "LA.QSSI.16.0.r1-01")
    commit(w, "qc display 17", {"display.cpp": "int fps = 120;\nint mode = 0;\n"}, QCOM)
    git(w, "tag", "LA.QSSI.17.0.r1-01")
    push(w)
    d = src / "vendor/qcom/opensource/display"
    git(root, "clone", "-q", "-b", "LA.QSSI.16.0.r1-01", str(qc / "platform/vendor/qcom-opensource/display.git"), str(d))
    git(d, "checkout", "-q", "-b", "oem-16")
    commit(d, "OEM: display mode for cluster", {"display.cpp": "int fps = 60;\nint mode = 2; // cluster\n"},
           OEM, cid(401))

    # ---- downstream-only projects -----------------------------------------
    for path, files in {
        "vendor/oem/hmi": {"Android.mk": "include $(CLEAR_VARS)\nLOCAL_MODULE := hmi\n",
                              "hal/Android.bp": 'hidl_interface { name: "vendor.oem.hmi@1.0" }\n',
                              "lib/libhmi.so": None},
        "vendor/oem/unused": {"README": "unused\n"},
    }.items():
        d = src / path
        d.mkdir(parents=True)
        git(d, "init", "-q", "-b", "main")
        for rel, content in files.items():
            if content is None:
                (d / rel).parent.mkdir(parents=True, exist_ok=True)
                (d / rel).write_bytes(_elf64_so(align=0x1000))
                git(d, "add", rel)
            else:
                write(d, rel, content)
                git(d, "add", rel)
        git(d, "commit", "-q", "-m", "init", author=OEM)

    # ---- removed downstream / new upstream (manifest only) -----------------
    for name, tags in (("platform/packages/apps/Browser2", ("android-16.0.0_r1", "android-17.0.0_r1")),
                       ("platform/packages/modules/NewThing", ("android-17.0.0_r1",))):
        w = new_upstream(name)
        commit(w, "init", {"README": name + "\n"})
        for t in tags:
            git(w, "tag", t)
        push(w)

    # ---- manifests ---------------------------------------------------------
    def man(default_rev, projects, remotes='<remote name="aosp" fetch=".."/>', default_remote="aosp"):
        body = "\n".join(f'  <project {p}/>' for p in projects)
        return (f'<?xml version="1.0" encoding="UTF-8"?>\n<manifest>\n  {remotes}\n'
                f'  <default remote="{default_remote}" revision="{default_rev}"/>\n{body}\n</manifest>\n')

    common16 = ['name="platform/frameworks/base" path="frameworks/base"',
                'name="platform/build/soong" path="build/soong"',
                'name="platform/packages/apps/Legacy" path="packages/apps/Legacy"',
                'name="platform/packages/services/Car" path="packages/services/Car"',
                'name="platform/packages/apps/Browser2" path="packages/apps/Browser2"']
    (root / "manifests/aosp-16.xml").write_text(man("refs/tags/android-16.0.0_r1", common16))
    (root / "manifests/aosp-17.xml").write_text(man("refs/tags/android-17.0.0_r1", [
        'name="platform/frameworks/base" path="frameworks/base"',
        'name="platform/build/soong" path="build/soong"',
        'name="platform/packages/services/Car" path="packages/services/car"',
        'name="platform/packages/apps/Browser2" path="packages/apps/Browser2"',
        'name="platform/packages/modules/NewThing" path="packages/modules/NewThing"']))
    (root / "manifests/oem-16.xml").write_text(man("oem-16", [
        'name="oem/platform/frameworks/base" path="frameworks/base"',
        'name="oem/platform/build/soong" path="build/soong" revision="refs/tags/android-16.0.0_r1"',
        'name="oem/platform/packages/apps/Legacy" path="packages/apps/Legacy"',
        'name="oem/platform/packages/services/Car" path="packages/services/Car"',
        'name="oem/vendor/oem/hmi" path="vendor/oem/hmi" revision="main"',
        'name="qcom/vendor/qcom/opensource/display" path="vendor/qcom/opensource/display"',
        'name="oem/vendor/oem/unused" path="vendor/oem/unused" revision="main"'],
        remotes='<remote name="oem" fetch="ssh://gerrit.example.invalid"/>', default_remote="oem"))

    qc_proj = 'name="platform/vendor/qcom-opensource/display" path="vendor/qcom/opensource/display"'
    (root / "manifests/qssi-16.xml").write_text(man("refs/tags/LA.QSSI.16.0.r1-01", [qc_proj]))
    (root / "manifests/qssi-17.xml").write_text(man("refs/tags/LA.QSSI.17.0.r1-01", [qc_proj]))

    cfg = root / "migration.toml"
    cfg.write_text(f'''
[migration]
name = "fixture"
workdir = "work"
jobs = 2
branch = "migration/android-17"

[source]
manifest = "manifests/oem-16.xml"
tree = "src"
name_map = [{{ pattern = "^oem/", replace = "" }}]

[aosp]
base_manifest = "manifests/aosp-16.xml"
target_manifest = "manifests/aosp-17.xml"
base_ref = "refs/tags/android-16.0.0_r1"
target_ref = "refs/tags/android-17.0.0_r1"
url_template = "{aosp}/{{name}}.git"

[[layers]]
name = "qualcomm"
author_email = ['@quicinc\\.com$', '@qti\\.qualcomm\\.com$']
policy = "carry"

[[layers]]
name = "google"
author_email = ['@google\\.com$', '@android\\.com$']
policy = "report"

[[layers]]
name = "oem"
author_email = ['@oem\\.example$']
policy = "carry"

[vendor]
name = "qualcomm"
base_manifest = "manifests/qssi-16.xml"
target_manifest = "manifests/qssi-17.xml"
url_template = "{qc}/{{name}}.git"
name_map = [{{ pattern = "^qcom/vendor/qcom/opensource/", replace = "platform/vendor/qcom-opensource/" }}]

[policy]
drop_paths = ["vendor/oem/unused"]

[resolver]
chain = ["override", "strategies"]
overrides_dir = "overrides"

[output]
remote_name = "oem"
fetch = "ssh://gerrit.example.invalid"
''')
    return cfg


def _bare(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "--bare")
    return path


def _elf64_so(align: int) -> bytes:
    """Minimal little-endian ELF64 shared object header with one PT_LOAD of the given alignment."""
    import struct
    ehdr = struct.pack("<16sHHIQQQIHHHHHH", b"\x7fELF\x02\x01\x01" + b"\0" * 9, 3, 62, 1, 0,
                       64, 0, 0, 64, 56, 1, 64, 0, 0)
    phdr = struct.pack("<IIQQQQQQ", 1, 5, 0, 0, 0, 0x100, 0x100, align)
    return ehdr + phdr
