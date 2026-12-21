"""Parse, flatten, diff and write `repo` manifests.

Supports <include>, <remote>, <default>, <project> (with copyfile/linkfile/annotation),
<remove-project name|path>, <extend-project> and keeps everything else verbatim.
The recommended input is `repo manifest -r -o flat.xml` but includes are resolved too.
"""

from __future__ import annotations

import copy
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Remote:
    name: str
    fetch: str
    review: str | None = None
    revision: str | None = None
    attrs: dict = field(default_factory=dict)


@dataclass
class Project:
    name: str
    path: str
    remote: str | None = None
    revision: str | None = None
    upstream: str | None = None
    dest_branch: str | None = None
    groups: str | None = None
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)  # raw ET.Elements (copyfile, linkfile, ...)

    def group_set(self) -> set[str]:
        return set((self.groups or "").replace(",", " ").split())


@dataclass
class Manifest:
    remotes: dict[str, Remote] = field(default_factory=dict)
    default: dict = field(default_factory=dict)
    projects: dict[str, Project] = field(default_factory=dict)  # keyed by path
    extra: list = field(default_factory=list)  # other top-level elements (superproject, hooks...)

    # ---- lookups -------------------------------------------------------
    def by_name(self) -> dict[str, list[Project]]:
        res: dict[str, list[Project]] = {}
        for p in self.projects.values():
            res.setdefault(p.name, []).append(p)
        return res

    def effective_revision(self, p: Project) -> str | None:
        if p.revision:
            return p.revision
        r = self.remotes.get(self.effective_remote(p) or "")
        if r and r.revision:
            return r.revision
        return self.default.get("revision")

    def effective_remote(self, p: Project) -> str | None:
        return p.remote or self.default.get("remote")

    def fetch_url(self, p: Project, manifest_url: str | None = None) -> str | None:
        rname = self.effective_remote(p)
        r = self.remotes.get(rname or "")
        if not r:
            return None
        base = r.fetch
        if base.startswith("..") and manifest_url:
            # relative to the manifest repo url, as repo does
            base = manifest_url.rstrip("/").rsplit("/", 1)[0] + "/" + base
        return base.rstrip("/") + "/" + p.name


def _attrs(el: ET.Element, *skip: str) -> dict:
    return {k: v for k, v in el.attrib.items() if k not in skip}


def parse(path: str | Path, _seen: set | None = None, _into: Manifest | None = None) -> Manifest:
    path = Path(path)
    seen = _seen if _seen is not None else set()
    if path.resolve() in seen:
        raise ValueError(f"include loop at {path}")
    seen.add(path.resolve())
    m = _into or Manifest()
    root = ET.parse(path).getroot()
    if root.tag != "manifest":
        raise ValueError(f"{path}: not a repo manifest")
    for el in root:
        tag = el.tag
        if tag == "remote":
            a = el.attrib
            m.remotes[a["name"]] = Remote(a["name"], a.get("fetch", ""), a.get("review"),
                                          a.get("revision"), _attrs(el, "name", "fetch", "review", "revision"))
        elif tag == "default":
            m.default.update(el.attrib)
        elif tag == "include":
            parse(path.parent / el.attrib["name"], seen, m)
        elif tag == "project":
            a = el.attrib
            p = Project(
                name=a["name"], path=a.get("path", a["name"]), remote=a.get("remote"),
                revision=a.get("revision"), upstream=a.get("upstream"),
                dest_branch=a.get("dest-branch"), groups=a.get("groups"),
                attrs=_attrs(el, "name", "path", "remote", "revision", "upstream", "dest-branch", "groups"),
                children=[copy.deepcopy(c) for c in el],
            )
            m.projects[p.path] = p
        elif tag == "remove-project":
            a = el.attrib
            if "path" in a:
                m.projects.pop(a["path"], None)
            else:
                for k in [k for k, p in m.projects.items() if p.name == a.get("name")]:
                    del m.projects[k]
        elif tag == "extend-project":
            a = el.attrib
            for p in m.projects.values():
                if p.name == a["name"] and ("path" not in a or p.path == a["path"]):
                    for key in ("revision", "remote", "upstream", "dest-branch"):
                        if key in a:
                            setattr(p, key.replace("-", "_"), a[key])
                    if "groups" in a:
                        p.groups = " ".join(filter(None, [p.groups, a["groups"]]))
                    p.children.extend(copy.deepcopy(c) for c in el)
        else:
            m.extra.append(copy.deepcopy(el))
    return m


def write(m: Manifest, path: str | Path, comment: str | None = None) -> None:
    root = ET.Element("manifest")
    if comment:
        root.append(ET.Comment(f" {comment} "))
    for r in m.remotes.values():
        a = {"name": r.name, "fetch": r.fetch}
        if r.review:
            a["review"] = r.review
        if r.revision:
            a["revision"] = r.revision
        a.update(r.attrs)
        ET.SubElement(root, "remote", a)
    if m.default:
        ET.SubElement(root, "default", dict(m.default))
    for el in m.extra:
        root.append(copy.deepcopy(el))
    for p in sorted(m.projects.values(), key=lambda p: p.path):
        a = {"name": p.name}
        if p.path != p.name:
            a["path"] = p.path
        for key in ("remote", "revision", "upstream", "dest_branch", "groups"):
            v = getattr(p, key)
            if v:
                a[key.replace("_", "-")] = v
        a.update(p.attrs)
        pe = ET.SubElement(root, "project", a)
        for c in p.children:
            pe.append(copy.deepcopy(c))
    ET.indent(root, space="  ")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(path, encoding="UTF-8", xml_declaration=True)


# ---------------------------------------------------------------------------
@dataclass
class ManifestDiff:
    added: list[str]      # paths only in `b`
    removed: list[str]    # paths only in `a`
    common: list[str]     # paths in both
    renamed: list[tuple[str, str]]  # (a_path, b_path) same project name, different path


def diff(a: Manifest, b: Manifest) -> ManifestDiff:
    ap, bp = set(a.projects), set(b.projects)
    added, removed = sorted(bp - ap), sorted(ap - bp)
    b_by_name = {p.name: p.path for p in b.projects.values()}
    renamed = []
    for path in list(removed):
        name = a.projects[path].name
        if name in b_by_name and b_by_name[name] in added:
            renamed.append((path, b_by_name[name]))
    for old, new in renamed:
        removed.remove(old)
        added.remove(new)
    return ManifestDiff(added, removed, sorted(ap & bp), renamed)
