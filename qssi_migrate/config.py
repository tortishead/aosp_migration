"""Migration configuration (TOML)."""

from __future__ import annotations

import fnmatch
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Layer:
    """A provenance layer of downstream commits (e.g. SoC vendor vs. OEM)."""
    name: str
    author_email: list[str] = field(default_factory=list)
    subject: list[str] = field(default_factory=list)
    policy: str = "carry"  # carry | drop | report

    def matches(self, email: str, subject: str) -> bool:
        return any(re.search(p, email, re.I) for p in self.author_email) or \
            any(re.search(p, subject) for p in self.subject)


METHODS = ("replay", "squash", "merge", "pin", "upstream", "drop")


@dataclass
class PathRule:
    """Per-project migration path, selected by path glob (first match wins)."""
    match: list[str]
    method: str
    note: str = ""


@dataclass
class Config:
    path: Path
    name: str
    workdir: Path
    jobs: int
    branch: str
    # downstream
    src_manifest: Path
    src_tree: Path | None
    src_url_template: str | None
    name_map: list[tuple[str, str]]
    # aosp
    base_manifest: Path
    target_manifest: Path
    base_ref: str
    target_ref: str
    aosp_url_template: str
    # policy
    layers: list[Layer]
    default_layer_policy: str
    drop_paths: list[str]
    keep_paths: list[str]
    cherry_pick_x: bool
    on_conflict: str
    downstream_remote: dict
    # SoC vendor (e.g. Qualcomm QSSI) release manifests, optional
    vendor: dict
    # migration paths
    default_method: str
    path_rules: list[PathRule]
    # resolver / llm
    resolver: dict
    llm: dict
    # rules
    rule_files: list[str]
    # build / test
    build: dict
    cuttlefish: dict
    cts: dict
    raw: dict

    # ---- helpers -------------------------------------------------------
    def aosp_name(self, name: str) -> str:
        for pat, rep in self.name_map:
            name = re.sub(pat, rep, name)
        return name

    def aosp_url(self, aosp_name: str) -> str:
        return self.aosp_url_template.format(name=aosp_name)

    def vendor_name(self, name: str) -> str:
        for pat, rep in self.vendor.get("name_map", []):
            name = re.sub(pat, rep, name)
        return name

    def vendor_url(self, vendor_name: str) -> str:
        tpl = self.vendor.get("url_template")
        if not tpl:
            raise ValueError("config: [vendor] url_template is required to fetch vendor revisions")
        return tpl.format(name=vendor_name)

    def src_location(self, name: str, path: str) -> str | None:
        if self.src_tree:
            p = self.src_tree / path
            if p.exists():
                return str(p)
        if self.src_url_template:
            return self.src_url_template.format(name=name, path=path)
        return None

    @property
    def overrides_dir(self) -> Path | None:
        v = self.resolver.get("overrides_dir")
        if not v:
            return None
        v = Path(v).expanduser()
        return v if v.is_absolute() else (self.path.parent / v).resolve()

    def method_for(self, path: str, downstream_only: bool = False) -> tuple[str, str]:
        """(method, why) for a project path."""
        for r in self.path_rules:
            if any(fnmatch.fnmatch(path, m) for m in r.match):
                return r.method, r.note or f"rule {r.match}"
        return ("pin", "downstream-only default") if downstream_only else (self.default_method, "default")

    def is_dropped(self, path: str) -> bool:
        if any(fnmatch.fnmatch(path, k) for k in self.keep_paths):
            return False
        return any(fnmatch.fnmatch(path, d) for d in self.drop_paths)

    def classify_layer(self, email: str, subject: str) -> Layer | None:
        for layer in self.layers:
            if layer.matches(email, subject):
                return layer
        return None

    def layer_policy(self, layer: Layer | None) -> str:
        return layer.policy if layer else self.default_layer_policy


def _req(d: dict, key: str, section: str):
    if key not in d:
        raise ValueError(f"config: missing [{section}] {key}")
    return d[key]


def load(path: str | Path, overrides: dict | None = None) -> Config:
    path = Path(path).resolve()
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    for k, v in (overrides or {}).items():
        sec, _, key = k.partition(".")
        raw.setdefault(sec, {})[key] = v
    base = path.parent

    def p(v):
        if v is None:
            return None
        v = Path(v).expanduser()
        return v if v.is_absolute() else (base / v).resolve()

    mig = raw.get("migration", {})
    src = raw.get("source", {})
    aosp = raw.get("aosp", {})
    pol = raw.get("policy", {})
    if not src.get("tree") and not src.get("url_template"):
        raise ValueError("config: [source] needs `tree` (synced checkout) or `url_template`")
    layers = [Layer(l["name"], l.get("author_email", []), l.get("subject", []), l.get("policy", "carry"))
              for l in raw.get("layers", [])]
    for l in layers:
        if l.policy not in ("carry", "drop", "report"):
            raise ValueError(f"config: layer {l.name}: bad policy {l.policy}")
    on_conflict = pol.get("on_conflict", "skip")
    if on_conflict not in ("skip", "stop"):
        raise ValueError("config: [policy] on_conflict must be skip|stop")

    resolver = {"chain": ["override", "strategies", "llm", "agent"], "llm_min_confidence": "medium",
                "max_context_lines": 60, "max_file_bytes": 400_000, "agent_allow_shell": False,
                "command": None, "verify_command": None, "overrides_dir": None,
                **raw.get("resolver", {})}
    llm_cfg = {"backend": "copilot", "model": None, "reasoning_effort": None, "timeout": 900,
               "max_parallel_sessions": 4, "github_token_env": None, **raw.get("llm", {})}

    default_method = mig.get("default_method", "replay")
    rules = [PathRule(match=[r["match"]] if isinstance(r["match"], str) else list(r["match"]),
                      method=r["method"], note=r.get("note", "")) for r in raw.get("path", [])]
    for m in [default_method] + [r.method for r in rules]:
        if m not in METHODS:
            raise ValueError(f"config: unknown migration method {m!r} (choose: {', '.join(METHODS)})")

    vendor = dict(raw.get("vendor", {}))
    for k in ("base_manifest", "target_manifest"):
        if vendor.get(k):
            vendor[k] = p(vendor[k])
    vendor.setdefault("name", "vendor")
    vendor.setdefault("as_target", False)
    vendor["name_map"] = [(m["pattern"], m.get("replace", "")) for m in vendor.get("name_map", [])]

    return Config(
        path=path,
        vendor=vendor,
        default_method=default_method,
        path_rules=rules,
        name=mig.get("name", "migration"),
        workdir=p(mig.get("workdir", "work")),
        jobs=int(mig.get("jobs", 4)),
        branch=mig.get("branch", "migration/" + str(_req(aosp, "target_ref", "aosp"))),
        src_manifest=p(_req(src, "manifest", "source")),
        src_tree=p(src.get("tree")),
        src_url_template=src.get("url_template"),
        name_map=[(m["pattern"], m.get("replace", "")) for m in src.get("name_map", [])],
        base_manifest=p(_req(aosp, "base_manifest", "aosp")),
        target_manifest=p(_req(aosp, "target_manifest", "aosp")),
        base_ref=_req(aosp, "base_ref", "aosp"),
        target_ref=_req(aosp, "target_ref", "aosp"),
        aosp_url_template=aosp.get("url_template", "https://android.googlesource.com/{name}"),
        layers=layers,
        default_layer_policy=pol.get("default_layer_policy", "carry"),
        drop_paths=pol.get("drop_paths", []),
        keep_paths=pol.get("keep_paths", []),
        cherry_pick_x=bool(pol.get("cherry_pick_x", True)),
        on_conflict=on_conflict,
        downstream_remote=raw.get("output", {}),
        resolver=resolver,
        llm=llm_cfg,
        rule_files=raw.get("rules", {}).get("files", ["builtin:a16_to_a17"]),
        build=raw.get("build", {}),
        cuttlefish=raw.get("cuttlefish", {}),
        cts=raw.get("cts", {}),
        raw=raw,
    )


def apply_method_overrides(cfg: Config, overrides: list[str]) -> None:
    """CLI `--method GLOB=METHOD` entries take precedence over the config file."""
    for o in reversed(overrides or []):
        glob, sep, method = o.partition("=")
        if not sep or method not in METHODS:
            raise ValueError(f"--method expects GLOB=METHOD with METHOD in {METHODS}, got {o!r}")
        cfg.path_rules.insert(0, PathRule([glob], method, "command line"))
