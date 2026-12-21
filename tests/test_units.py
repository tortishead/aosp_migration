import sys
import types
from dataclasses import dataclass
from pathlib import Path

from qssi_migrate import build, cts, manifest as mf
from qssi_migrate.resolver import apply_hunks, parse_hunks
from qssi_migrate.rules.engine import elf_min_load_align


def _xml(path, tests):
    mods = {}
    for key, r in tests.items():
        mod, tc, t = key.split("#")
        mods.setdefault(mod, {}).setdefault(tc, []).append((t, r))
    body = ""
    for mod, tcs in mods.items():
        inner = "".join(
            f'<TestCase name="{tc}">' + "".join(
                f'<Test result="{r}" name="{t}">' + ('<Failure message="boom&#10;trace"/>' if r == "fail" else "")
                + "</Test>" for t, r in ts) + "</TestCase>" for tc, ts in tcs.items())
        body += f'<Module name="{mod}" abi="x86_64" done="true" pass="1" total_tests="2">{inner}</Module>'
    Path(path).write_text(f'<?xml version="1.0"?><Result suite_plan="cts"><Build build_fingerprint="fp"/>'
                          f'<Summary pass="3" failed="1" modules_done="2" modules_total="2"/>{body}</Result>')


def test_cts_parse_and_compare(tmp_path):
    _xml(tmp_path / "base.xml", {"CtsCarTestCases#A#t1": "pass", "CtsCarTestCases#A#t2": "fail",
                                 "CtsOsTestCases#B#t3": "pass", "CtsOsTestCases#B#t4": "pass"})
    _xml(tmp_path / "cur.xml", {"CtsCarTestCases#A#t1": "fail", "CtsCarTestCases#A#t2": "pass",
                                "CtsOsTestCases#B#t3": "pass", "CtsOsTestCases#B#t9": "fail"})
    b, c = cts.parse_result(tmp_path / "base.xml"), cts.parse_result(tmp_path / "cur.xml")
    assert c.summary["build_fingerprint"] == "fp"
    r = cts.compare(b, c)
    assert r["regressions"] == ["x86_64 CtsCarTestCases#A#t1"]
    assert r["fixed"] == ["x86_64 CtsCarTestCases#A#t2"]
    assert r["new_failures"] == ["x86_64 CtsOsTestCases#B#t9"]
    assert r["missing_passes"] == ["x86_64 CtsOsTestCases#B#t4"]
    assert r["failure_messages"]["x86_64 CtsCarTestCases#A#t1"] == "boom"


def test_manifest_include_remove_extend(tmp_path):
    (tmp_path / "inc.xml").write_text('<manifest><project name="b" path="pb"/><project name="c"/></manifest>')
    (tmp_path / "m.xml").write_text(
        '<manifest><remote name="r" fetch="https://x/"/><default remote="r" revision="main"/>'
        '<project name="a" path="pa" groups="g1"><copyfile src="s" dest="d"/></project>'
        '<include name="inc.xml"/><remove-project name="c"/>'
        '<extend-project name="a" revision="dev" groups="g2"/></manifest>')
    m = mf.parse(tmp_path / "m.xml")
    assert set(m.projects) == {"pa", "pb"}
    assert m.projects["pa"].revision == "dev" and m.projects["pa"].group_set() == {"g1", "g2"}
    assert m.effective_revision(m.projects["pb"]) == "main"
    assert m.fetch_url(m.projects["pb"]) == "https://x/b"
    mf.write(m, tmp_path / "out.xml")
    m2 = mf.parse(tmp_path / "out.xml")
    assert m2.projects["pa"].children[0].tag == "copyfile"
    d = mf.diff(m, m2)
    assert d.added == d.removed == []


def test_conflict_hunks_roundtrip():
    text = "a\n<<<<<<< HEAD\nours\n||||||| base\norig\n=======\ntheirs\n>>>>>>> 123 (x)\nb\n"
    hs = parse_hunks(text)
    assert len(hs) == 1 and hs[0].ours == "ours\n" and hs[0].base == "orig\n" and hs[0].theirs == "theirs\n"
    assert apply_hunks(text, hs, ["merged"]) == "a\nmerged\nb\n"


def test_build_failure_attribution():
    log = ("[ 10% 1/10] compile\nFAILED: out/soong/.intermediates/frameworks/base/core/java/x.jar\n"
           "frameworks/base/core/java/Foo.java:12: error: cannot find symbol\n"
           "vendor/oem/hmi/src/a.cpp:3:5: error: no member named 'x'\n")
    f = {x["project"] for x in build.parse_failures(log, ["frameworks/base", "vendor/oem/hmi", "frameworks"])}
    assert f == {"frameworks/base", "vendor/oem/hmi"}


def test_elf_alignment(tmp_path):
    sys.path.insert(0, str(Path(__file__).parent))
    import fixture
    (tmp_path / "a.so").write_bytes(fixture._elf64_so(0x1000))
    (tmp_path / "b.so").write_bytes(fixture._elf64_so(0x4000))
    (tmp_path / "c.so").write_bytes(b"not elf")
    assert elf_min_load_align(tmp_path / "a.so") == 0x1000
    assert elf_min_load_align(tmp_path / "b.so") == 0x4000
    assert elf_min_load_align(tmp_path / "c.so") is None


# ---- Copilot backend against a stub of the SDK's public surface ----------
def _install_copilot_stub(record):
    @dataclass
    class PermissionRequestRead:
        path: str
        intention: str = ""
        resolved_path: str | None = None

    @dataclass
    class PermissionRequestWrite:
        file_name: str
        intention: str = ""
        diff: str = ""
        can_offer_session_approval: bool = False
        resolved_path: str | None = None

    @dataclass
    class PermissionRequestShell:
        full_command_text: str

    class Approve:
        pass

    @dataclass
    class Reject:
        feedback: str = ""

    class Data:
        def __init__(self, content):
            self.content = content

    class Event:
        def __init__(self, content):
            self.data = Data(content)

    class Session:
        def __init__(self, kw):
            self.kw = kw

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def send_and_wait(self, prompt, response_schema=None, timeout=60.0):
            record.append(("send", self.kw, response_schema is not None))
            handler = self.kw.get("permissions", {}).get("on_request")
            if handler:
                wd = self.kw["working_directory"]
                record.append(("perm", [
                    type(handler(PermissionRequestWrite(file_name="core/Foo.java"), {})).__name__,
                    type(handler(PermissionRequestWrite(file_name="/etc/passwd"), {})).__name__,
                    type(handler(PermissionRequestRead(path=wd + "/../../secret"), {})).__name__,
                    type(handler(PermissionRequestShell(full_command_text="rm -rf /"), {})).__name__]))
                return Event("done")
            return Event('{"hunks": []}')

    class CopilotClient:
        def __init__(self, **kw):
            record.append(("client", kw))

        async def start(self):
            pass

        async def stop(self):
            pass

        async def create_session(self, **kw):
            return Session(kw)

    pkg = types.ModuleType("copilot")
    pkg.CopilotClient = CopilotClient
    rpc = types.ModuleType("copilot.rpc")
    rpc.PermissionDecisionApproveOnce, rpc.PermissionDecisionReject = Approve, Reject
    ev = types.ModuleType("copilot.session_events")
    ev.PermissionRequestRead, ev.PermissionRequestWrite = PermissionRequestRead, PermissionRequestWrite
    ev.PermissionRequestShell = PermissionRequestShell
    sys.modules.update({"copilot": pkg, "copilot.rpc": rpc, "copilot.session_events": ev})


def test_copilot_backend_confines_agent(tmp_path, monkeypatch):
    record = []
    saved = {k: sys.modules.get(k) for k in ("copilot", "copilot.rpc", "copilot.session_events")}
    _install_copilot_stub(record)
    try:
        from qssi_migrate.llm import CopilotBackend
        be = CopilotBackend({"model": "some-model", "reasoning_effort": "high", "timeout": 30})
        assert be.complete_json("sys", "prompt", {"type": "object"}) == {"hunks": []}
        r = be.run_agent("sys", "fix", tmp_path)
        be.close()
        assert r.ok and r.summary == "done"
        sends = [x for x in record if x[0] == "send"]
        json_kw = sends[0][1]
        assert sends[0][2] is True  # response_schema used for structured output
        assert json_kw["tools"] == {"available_tools": []}  # no tools for hunk resolution
        assert json_kw["model"] == "some-model" and json_kw["inference"] == {"reasoning_effort": "high"}
        assert json_kw["system_message"]["mode"] == "append"
        perm = next(x for x in record if x[0] == "perm")[1]
        assert perm == ["Approve", "Reject", "Reject", "Reject"]
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
