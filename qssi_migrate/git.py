"""Thin, dependency-free wrapper around the git CLI."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

CHANGE_ID_RE = re.compile(r"^Change-Id:\s*(I[0-9a-f]{40})\s*$", re.MULTILINE)
REVERT_RE = re.compile(r"This reverts commit ([0-9a-f]{7,40})")


class GitError(RuntimeError):
    def __init__(self, args: list[str], code: int, out: str, err: str):
        super().__init__(f"git {' '.join(args)} failed ({code}): {err.strip() or out.strip()}")
        self.code, self.out, self.err = code, out, err


@dataclass
class Commit:
    sha: str
    author_name: str
    author_email: str
    subject: str
    body: str

    @property
    def change_id(self) -> str | None:
        m = CHANGE_ID_RE.findall(self.body)
        return m[-1] if m else None

    @property
    def reverts(self) -> str | None:
        m = REVERT_RE.search(self.body)
        return m.group(1) if m else None


_SEP = "\x1e"
_FIELD = "\x1f"
_FMT = _FIELD.join(["%H", "%an", "%ae", "%s", "%B"]) + _SEP

# Make git deterministic and non-interactive regardless of user config.
_BASE_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_EDITOR": "true",
    "GIT_MERGE_AUTOEDIT": "no",
    "LC_ALL": "C",
}


class Git:
    def __init__(self, path: str | os.PathLike, env: dict[str, str] | None = None):
        self.path = Path(path)
        self.env = {**os.environ, **_BASE_ENV, **(env or {})}

    def run(self, *args: str, check: bool = True, input: str | None = None,
            timeout: int | None = None) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            ["git", *args], cwd=self.path, env=self.env, input=input,
            capture_output=True, text=True, errors="replace", timeout=timeout,
        )
        if check and proc.returncode != 0:
            raise GitError(list(args), proc.returncode, proc.stdout, proc.stderr)
        return proc

    def out(self, *args: str, **kw) -> str:
        return self.run(*args, **kw).stdout.strip()

    # ---- queries -------------------------------------------------------
    def rev_parse(self, ref: str) -> str | None:
        p = self.run("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
        return p.stdout.strip() if p.returncode == 0 else None

    def is_ancestor(self, a: str, b: str) -> bool:
        return self.run("merge-base", "--is-ancestor", a, b, check=False).returncode == 0

    def merge_base(self, a: str, b: str) -> str | None:
        p = self.run("merge-base", a, b, check=False)
        return p.stdout.strip() or None

    def log(self, *rev_args: str) -> list[Commit]:
        raw = self.out("log", f"--format={_FMT}", *rev_args)
        commits = []
        for rec in raw.split(_SEP):
            rec = rec.strip("\n")
            if not rec:
                continue
            sha, an, ae, subj, body = rec.split(_FIELD, 4)
            commits.append(Commit(sha.strip(), an, ae, subj, body))
        return commits

    def count(self, *rev_args: str) -> int:
        return int(self.out("rev-list", "--count", *rev_args) or 0)

    def patch_ids(self, *rev_args: str) -> dict[str, str]:
        """Map commit sha -> stable patch-id for every non-merge commit in the range."""
        log = self.run("log", "-p", "--no-merges", "--format=commit %H", *rev_args).stdout
        if not log.strip():
            return {}
        p = subprocess.run(["git", "patch-id", "--stable"], cwd=self.path, env=self.env,
                           input=log, capture_output=True, text=True, errors="replace")
        res = {}
        for line in p.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2:
                pid, sha = parts
                res[sha] = pid
        return res

    def files_changed(self, sha: str) -> list[str]:
        return [f for f in self.out("diff-tree", "--no-commit-id", "--name-only", "-r",
                                    "--root", sha).splitlines() if f]

    def conflicted_files(self) -> list[str]:
        return [f for f in self.out("diff", "--name-only", "--diff-filter=U").splitlines() if f]

    def has_staged_changes(self) -> bool:
        return self.run("diff", "--cached", "--quiet", check=False).returncode != 0

    def has_worktree_changes(self) -> bool:
        return bool(self.out("status", "--porcelain", "--untracked-files=no"))

    def tag_exists(self, tag: str) -> bool:
        return self.rev_parse(f"refs/tags/{tag}") is not None
