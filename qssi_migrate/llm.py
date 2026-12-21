"""LLM backends used by the conflict resolver and the build-fix loop.

Default backend: GitHub Copilot through the Copilot SDK (`pip install microsoft-copilot-sdk`,
Python package `copilot`), authenticated with the enterprise Copilot login of the machine
(`copilot` CLI login, or a token in COPILOT_GITHUB_TOKEN / GH_TOKEN via [llm] github_token_env).

Two kinds of call:
  complete_json(system, prompt, schema)   one-shot structured answer, no tools
  run_agent(system, prompt, workdir)      agent session that may read/write files under
                                          `workdir` (and, if allowed, run shell commands)

`anthropic` is kept as an alternative backend; anything else can be plugged in through the
resolver's external `command` strategy.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path


class LLMError(RuntimeError):
    pass


@dataclass
class AgentResult:
    ok: bool
    summary: str


class Backend:
    def complete_json(self, system: str, prompt: str, schema: dict) -> dict:  # pragma: no cover
        raise NotImplementedError

    def run_agent(self, system: str, prompt: str, workdir: Path,
                  allow_shell: bool = False) -> AgentResult:  # pragma: no cover
        raise NotImplementedError


# ---------------------------------------------------------------------------
class _LoopThread:
    """One asyncio loop in a daemon thread, so sync worker threads can share one Copilot runtime."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True, name="copilot-loop")
        self.thread.start()

    def run(self, coro, timeout: float | None = None):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)


def _inside(path: str | None, root: Path) -> bool:
    """True if `path` (absolute, or relative to `root`) stays inside `root`."""
    if not path:
        return False
    try:
        p = Path(path)
        if not p.is_absolute():
            p = root / p
        return p.resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


class CopilotBackend(Backend):
    def __init__(self, cfg: dict):
        try:
            import copilot  # noqa: F401
        except ImportError as e:
            raise LLMError("the Copilot backend needs the Copilot SDK: "
                           "pip install 'qssi-migrate[copilot]'  (package microsoft-copilot-sdk)") from e
        self.cfg = cfg
        self.model = cfg.get("model")              # None -> the runtime / org default model
        self.effort = cfg.get("reasoning_effort")  # e.g. "high"; None -> model default
        self.timeout = float(cfg.get("timeout", 900))
        self._lt = _LoopThread()
        self._client = None
        self._alock = None  # created on the loop thread
        self._sem = None
        self._max_sessions = int(cfg.get("max_parallel_sessions", 4))

    # -- lifecycle -------------------------------------------------------
    async def _ensure_client(self):
        if self._alock is None:
            self._alock = asyncio.Lock()
        async with self._alock:
            return await self._start_client()

    async def _start_client(self):
        if self._client is None:
            from copilot import CopilotClient
            kwargs = {"mode": "coding-agent"}
            tok_env = self.cfg.get("github_token_env")
            if tok_env and os.environ.get(tok_env):
                kwargs["github"] = {"token": os.environ[tok_env]}
            self._client = CopilotClient(**kwargs)
            await self._client.start()
            self._sem = asyncio.Semaphore(self._max_sessions)
        return self._client

    def close(self):
        if self._client is not None:
            try:
                self._lt.run(self._client.stop(), timeout=30)
            except Exception:
                pass
            self._client = None

    def _session_kwargs(self, system: str) -> dict:
        kw = {"system_message": {"mode": "append", "content": system}}
        if self.model:
            kw["model"] = self.model
        if self.effort:
            kw["inference"] = {"reasoning_effort": self.effort}
        return kw

    # -- one-shot structured answer ---------------------------------------
    async def _complete_json(self, system, prompt, schema):
        client = await self._ensure_client()
        async with self._sem:
            session = await client.create_session(
                **self._session_kwargs(system),
                tools={"available_tools": []},   # pure reasoning, no tool access
            )
            async with session:
                ev = await session.send_and_wait(prompt, response_schema=schema, timeout=self.timeout)
        if ev is None or not getattr(ev.data, "content", None):
            raise LLMError("Copilot returned no answer")
        try:
            return json.loads(ev.data.content)
        except json.JSONDecodeError as e:
            raise LLMError(f"Copilot answer is not valid JSON: {e}") from e

    def complete_json(self, system: str, prompt: str, schema: dict) -> dict:
        return self._lt.run(self._complete_json(system, prompt, schema), timeout=self.timeout + 60)

    # -- agent session confined to a directory ----------------------------
    async def _run_agent(self, system, prompt, workdir: Path, allow_shell: bool):
        from copilot.rpc import PermissionDecisionApproveOnce, PermissionDecisionReject
        from copilot.session_events import PermissionRequestRead, PermissionRequestShell, PermissionRequestWrite

        def on_request(request, invocation):
            match request:
                case PermissionRequestRead() if _inside(request.resolved_path or request.path, workdir):
                    return PermissionDecisionApproveOnce()
                case PermissionRequestWrite() if _inside(request.resolved_path or request.file_name, workdir):
                    return PermissionDecisionApproveOnce()
                case PermissionRequestShell() if allow_shell:
                    return PermissionDecisionApproveOnce()
            return PermissionDecisionReject(feedback=f"not allowed in this migration step; "
                                                     f"work only inside {workdir}")

        client = await self._ensure_client()
        async with self._sem:
            session = await client.create_session(
                **self._session_kwargs(system), working_directory=str(workdir),
                permissions={"on_request": on_request},
            )
            async with session:
                ev = await session.send_and_wait(prompt, timeout=self.timeout)
        text = getattr(ev.data, "content", "") if ev is not None else ""
        return AgentResult(ok=ev is not None, summary=text or "")

    def run_agent(self, system: str, prompt: str, workdir: Path, allow_shell: bool = False) -> AgentResult:
        return self._lt.run(self._run_agent(system, prompt, Path(workdir), allow_shell),
                            timeout=self.timeout + 60)


# ---------------------------------------------------------------------------
class AnthropicBackend(Backend):
    """Alternative backend: Claude through the Anthropic SDK (`pip install anthropic`)."""

    def __init__(self, cfg: dict):
        try:
            import anthropic
        except ImportError as e:
            raise LLMError("backend 'anthropic' needs: pip install 'qssi-migrate[anthropic]'") from e
        self.client = anthropic.Anthropic()
        self.model = cfg.get("model") or "claude-opus-5-5"
        self.effort = cfg.get("reasoning_effort") or "high"

    def complete_json(self, system: str, prompt: str, schema: dict) -> dict:
        with self.client.beta.messages.stream(
            model=self.model, max_tokens=64000, system=system,
            output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": schema}},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            messages=[{"role": "user", "content": prompt}],
        ) as stream:
            msg = stream.get_final_message()
        if msg.stop_reason in ("refusal", "max_tokens"):
            raise LLMError(f"model stopped: {msg.stop_reason}")
        return json.loads(next(b.text for b in msg.content if b.type == "text"))

    def run_agent(self, system, prompt, workdir, allow_shell=False):
        raise LLMError("agent mode is only implemented for the Copilot backend; "
                       "use the resolver 'command' strategy for other agents")


# ---------------------------------------------------------------------------
_BACKENDS = {"copilot": CopilotBackend, "anthropic": AnthropicBackend}
_instance: Backend | None = None
_inst_lock = threading.Lock()


def get_backend(cfg: dict) -> Backend:
    global _instance
    with _inst_lock:
        if _instance is None:
            name = cfg.get("backend", "copilot")
            if name not in _BACKENDS:
                raise LLMError(f"unknown [llm] backend {name!r} (choose: {', '.join(_BACKENDS)})")
            _instance = _BACKENDS[name](cfg)
        return _instance


def set_backend(backend: Backend | None) -> None:
    """Inject a backend (tests, or a custom gateway)."""
    global _instance
    with _inst_lock:
        _instance = backend


def shutdown() -> None:
    global _instance
    with _inst_lock:
        if _instance is not None and hasattr(_instance, "close"):
            _instance.close()
        _instance = None
