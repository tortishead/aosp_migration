"""Static rule scan over downstream-owned code."""

from __future__ import annotations

import fnmatch
import re
import struct
import tomllib
from dataclasses import asdict, dataclass
from importlib import resources
from pathlib import Path

MAX_FILE = 2_000_000
MAX_HITS_PER_FILE = 5


@dataclass
class Rule:
    id: str
    severity: str
    files: list[str]
    message: str
    type: str = "regex"
    pattern: str | None = None
    fix_replace: str | None = None

    def __post_init__(self):
        self._re = re.compile(self.pattern, re.MULTILINE) if self.pattern else None

    def applies(self, rel: str) -> bool:
        return any(fnmatch.fnmatch(rel, g) or (g.startswith("**/") and fnmatch.fnmatch(rel, g[3:]))
                   for g in self.files)


@dataclass
class Finding:
    rule: str
    severity: str
    project: str
    file: str
    line: int
    text: str
    message: str

    def to_dict(self):
        return asdict(self)


def load_rules(specs: list[str], base: Path | None = None) -> list[Rule]:
    rules: list[Rule] = []
    for spec in specs:
        if spec.startswith("builtin:"):
            data = tomllib.loads(resources.files("qssi_migrate.rules").joinpath(
                spec.split(":", 1)[1] + ".toml").read_text())
        else:
            p = Path(spec)
            if not p.is_absolute() and base:
                p = base / p
            data = tomllib.loads(p.read_text())
        for r in data.get("rule", []):
            rules.append(Rule(**{k: v for k, v in r.items() if k in Rule.__dataclass_fields__}))
    return rules


def elf_min_load_align(path: Path) -> int | None:
    """Smallest p_align among PT_LOAD segments, or None if not an ELF file."""
    try:
        with open(path, "rb") as f:
            ident = f.read(64)
            if len(ident) < 52 or ident[:4] != b"\x7fELF":
                return None
            is64, le = ident[4] == 2, ident[5] == 1
            e = "<" if le else ">"
            if is64:
                phoff, = struct.unpack_from(e + "Q", ident, 32)
                phentsize, phnum = struct.unpack_from(e + "HH", ident, 54)
            else:
                phoff, = struct.unpack_from(e + "I", ident, 28)
                phentsize, phnum = struct.unpack_from(e + "HH", ident, 42)
            aligns = []
            for i in range(min(phnum, 64)):
                f.seek(phoff + i * phentsize)
                ph = f.read(phentsize)
                if len(ph) < phentsize:
                    break
                ptype, = struct.unpack_from(e + "I", ph, 0)
                if ptype != 1:  # PT_LOAD
                    continue
                align = struct.unpack_from(e + ("Q" if is64 else "I"), ph, 48 if is64 else 28)[0]
                aligns.append(align)
            return min(aligns) if aligns else None
    except OSError:
        return None


def scan_files(project: str, root: Path, files: list[str], rules: list[Rule],
               autofix: bool = False) -> list[Finding]:
    out: list[Finding] = []
    for rel in files:
        p = root / rel
        if not p.is_file():
            continue
        applicable = [r for r in rules if r.applies(rel)]
        if not applicable:
            continue
        text = None
        for r in applicable:
            if r.type == "exists":
                out.append(Finding(r.id, r.severity, project, rel, 0, "", r.message))
            elif r.type == "elf_alignment":
                a = elf_min_load_align(p)
                if a is not None and a < 16384:
                    out.append(Finding(r.id, r.severity, project, rel, 0, f"min PT_LOAD align {a:#x}", r.message))
            elif r._re is not None:
                if text is None:
                    if p.stat().st_size > MAX_FILE:
                        break
                    try:
                        text = p.read_text()
                    except UnicodeDecodeError:
                        break
                hits = 0
                for m in r._re.finditer(text):
                    line = text.count("\n", 0, m.start()) + 1
                    snippet = text.splitlines()[line - 1].strip()[:200] if text else ""
                    out.append(Finding(r.id, r.severity, project, rel, line, snippet, r.message))
                    hits += 1
                    if hits >= MAX_HITS_PER_FILE:
                        break
                if autofix and r.fix_replace is not None and hits:
                    text = r._re.sub(r.fix_replace, text)
                    p.write_text(text)
    return out
