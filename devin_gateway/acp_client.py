from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import re
import threading
import time
import uuid
from collections import Counter, OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import Callable, cast

from acp import spawn_agent_process
from acp.schema import (
    AgentMessageChunk,
    PermissionOption,
    RequestPermissionResponse,
    TextContentBlock,
    ToolCall,
    ToolCallUpdate,
)
from acp.transports import default_environment

from .diagnostics import (
    safe_identifier,
    summarize_acp_initialize_response,
    summarize_acp_update,
)
from .permissions import PermissionDecision, classify_tool_call, decide_permission

LOGGER = logging.getLogger("devin_gateway.acp")
SENSITIVE_ENV_NAMES = {
    "AWS_SHARED_CREDENTIALS_FILE",
    "AZURE_CONFIG_DIR",
    "CLOUDSDK_CONFIG",
    "DOCKER_CONFIG",
    "GITHUB_ENV",
    "GITHUB_OUTPUT",
    "GITHUB_PATH",
    "GIT_ASKPASS",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "KUBECONFIG",
    "NETRC",
    "SSH_ASKPASS",
    "SSH_AUTH_SOCK",
}
SENSITIVE_ENV_MARKERS = (
    "ACCESS_KEY",
    "API_KEY",
    "AUTH",
    "CREDENTIAL",
    "COOKIE",
    "PASSWORD",
    "PASSWD",
    "PRIVATE_KEY",
    "SECRET",
    "TOKEN",
)


class ACPError(RuntimeError):
    pass


class DevinACPClient:
    """Owns one persistent local Devin ACP subprocess and its ACP sessions."""

    def __init__(
        self,
        *,
        model: str,
        cwd: Path,
        permission_mode: str = "restricted",
        allow_file_writes: bool = False,
        allowed_commands: tuple[tuple[str, ...], ...] = (),
        request_timeout_seconds: int = 1800,
    ):
        self.model = model
        self.cwd = str(cwd.resolve())
        self.permission_mode = permission_mode
        self._allow_file_writes = allow_file_writes
        self._allowed_commands = allowed_commands
        self._request_timeout_seconds = request_timeout_seconds
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="devin-acp-loop", daemon=True)
        self._started = False
        self._context = None
        self._connection = None
        self._process = None
        self._stderr_task: asyncio.Task | None = None
        self._process_monitor_task: asyncio.Task | None = None
        self._stderr_tail = bytearray()
        self._stderr_lock = threading.Lock()
        self._queues: dict[str, queue.Queue[str]] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._sessions: set[str] = set()
        self._state_lock = threading.RLock()
        self._tool_call_updates: OrderedDict[
            tuple[str, str], ToolCall | ToolCallUpdate
        ] = OrderedDict()
        self._event_stats: dict[str, dict[str, object]] = {}

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def start(self) -> None:
        if self._started:
            return
        self._thread.start()
        try:
            self._submit(self._start_async()).result(timeout=60)
        except Exception:
            self.close()
            raise
        self._started = True

    def _submit(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop)

    async def _start_async(self) -> None:
        # Intentionally omit --cloud: this launches the local CLI agent.
        self._context = spawn_agent_process(
            self,
            "devin",
            "acp",
            "--model",
            self.model,
            "--process-model",
            "in-process",
            env=self._agent_environment(),
            cwd=self.cwd,
        )
        self._connection, self._process = await self._context.__aenter__()
        if self._process.stderr is not None:
            self._stderr_task = asyncio.create_task(
                self._capture_stderr(self._process.stderr)
            )
        self._process_monitor_task = asyncio.create_task(self._monitor_process())
        initialize_response = await self._connection.initialize(protocol_version=1)
        try:
            LOGGER.info(
                "Devin ACP capabilities summary=%s",
                json.dumps(summarize_acp_initialize_response(initialize_response), sort_keys=True),
            )
        except Exception as exc:
            LOGGER.warning("Devin ACP capability diagnostics failed error_type=%s", type(exc).__name__)
        LOGGER.info(
            "Devin ACP initialized with model=%s cwd=%s permission_mode=%s",
            self.model,
            self.cwd,
            self.permission_mode,
        )

    @staticmethod
    def _agent_environment() -> dict[str, str]:
        env = default_environment()
        for key in env:
            normalized = key.upper()
            if (
                normalized in SENSITIVE_ENV_NAMES
                or any(marker in normalized for marker in SENSITIVE_ENV_MARKERS)
            ):
                # spawn_stdio_transport merges this mapping over the process
                # environment, so blank values must override inherited secrets.
                env[key] = ""
        return env

    async def _capture_stderr(self, stream) -> None:
        while chunk := await stream.read(4096):
            with self._stderr_lock:
                self._stderr_tail.extend(chunk)
                del self._stderr_tail[:-8192]

    async def _monitor_process(self) -> None:
        process = self._process
        if process is None:
            return
        return_code = await process.wait()
        if self._stderr_task is not None:
            await self._stderr_task
        stderr = self._redacted_stderr()
        log = LOGGER.warning if return_code else LOGGER.info
        log(
            "Devin ACP process exited exit_code=%s stderr_tail=%s",
            return_code,
            stderr or "(empty)",
        )

    def _redacted_stderr(self) -> str:
        with self._stderr_lock:
            text = bytes(self._stderr_tail).decode("utf-8", errors="replace")
        for key, value in os.environ.items():
            normalized = key.upper()
            if (
                value
                and (
                    normalized in SENSITIVE_ENV_NAMES
                    or any(marker in normalized for marker in SENSITIVE_ENV_MARKERS)
                )
            ):
                text = text.replace(value, "[REDACTED]")
        text = re.sub(
            r"(?i)\b((?:[A-Z0-9_-]*(?:API[_-]?KEY|ACCESS[_-]?KEY|PRIVATE[_-]?KEY|"
            r"TOKEN|SECRET|PASSWORD|CREDENTIAL)(?:[_-][A-Z0-9]+)*|AUTHORIZATION)"
            r"\s*[:=]\s*)([^\s,;]+)",
            r"\1[REDACTED]",
            text,
        )
        text = re.sub(
            r"(?i)\b(?:bearer\s+)[A-Za-z0-9._~+/-]+=*",
            "Bearer [REDACTED]",
            text,
        )
        text = re.sub(
            r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
            r"sk-[A-Za-z0-9_-]{20,})\b",
            "[REDACTED]",
            text,
        )
        return text[-2000:]

    @staticmethod
    def _new_event_stats() -> dict[str, object]:
        return {
            "events": Counter(),
            "classes": Counter(),
            "tool_kinds": Counter(),
            "tool_statuses": Counter(),
            "tool_names": set(),
            "content_types": Counter(),
        }

    def _record_session_event(self, session_id: str, update) -> None:
        metadata = summarize_acp_update(update)
        with self._state_lock:
            stats = self._event_stats.setdefault(session_id, self._new_event_stats())
            while len(self._event_stats) > 128:
                self._event_stats.pop(next(iter(self._event_stats)))

            events = cast(Counter[str], stats["events"])
            classes = cast(Counter[str], stats["classes"])
            tool_kinds = cast(Counter[str], stats["tool_kinds"])
            tool_statuses = cast(Counter[str], stats["tool_statuses"])
            tool_names = cast(set[str], stats["tool_names"])
            content_types = cast(Counter[str], stats["content_types"])

            events[str(metadata["event"])] += 1
            classes[str(metadata["class"])] += 1
            if isinstance(update, (ToolCall, ToolCallUpdate)):
                tool_kinds[str(metadata.get("kind") or "unspecified")] += 1
                tool_statuses[str(metadata.get("status") or "unspecified")] += 1
                name = metadata.get("name")
                if isinstance(name, str):
                    tool_names.add(name)
            for content_type in metadata.get("content_types", []):
                content_types[str(content_type)] += 1
            content_type = metadata.get("content_type")
            if isinstance(content_type, str):
                content_types[content_type] += 1

    @staticmethod
    def _event_stats_payload(stats: dict[str, object] | None) -> dict[str, object]:
        if stats is None:
            stats = DevinACPClient._new_event_stats()
        tool_names = cast(set[str], stats["tool_names"])
        return {
            "events": dict(sorted(cast(Counter[str], stats["events"]).items())),
            "classes": dict(sorted(cast(Counter[str], stats["classes"]).items())),
            "tool_kinds": dict(sorted(cast(Counter[str], stats["tool_kinds"]).items())),
            "tool_statuses": dict(sorted(cast(Counter[str], stats["tool_statuses"]).items())),
            "tool_names": sorted(tool_names)[:32],
            "tool_name_count": len(tool_names),
            "content_types": dict(sorted(cast(Counter[str], stats["content_types"]).items())),
        }

    @staticmethod
    def _payload_shape(tool_call) -> dict[str, object]:
        fields = getattr(tool_call, "model_fields_set", ())
        raw_input = getattr(tool_call, "raw_input", None)
        raw_fields: list[str] = []
        raw_types: dict[str, str] = {}
        if isinstance(raw_input, Mapping):
            for key, value in raw_input.items():
                safe_name = (
                    isinstance(key, str)
                    and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", key)
                    and not re.search(
                        r"(?i)(?:api[_-]?key|private[_-]?key|token|secret|password|credential)",
                        key,
                    )
                )
                safe_key = (
                    key[:80]
                    if safe_name
                    else "<other>"
                )
                raw_fields.append(safe_key)
                raw_types[safe_key] = type(value).__name__
        locations = getattr(tool_call, "locations", None)
        content = getattr(tool_call, "content", None)
        kind = getattr(tool_call, "kind", None)
        name = getattr(tool_call, "name", None)
        return {
            "type": type(tool_call).__name__,
            "fields": sorted(field for field in fields if isinstance(field, str)),
            "kind": kind if isinstance(kind, str) else None,
            "name": safe_identifier(name) if isinstance(name, str) else None,
            "name_present": isinstance(name, str),
            "raw_input_fields": sorted(raw_fields),
            "raw_input_value_types": raw_types,
            "locations_count": len(locations) if isinstance(locations, list) else 0,
            "content_types": (
                [type(item).__name__ for item in content]
                if isinstance(content, list)
                else []
            ),
        }

    def on_connect(self, conn) -> None:
        self._agent = conn

    async def session_update(self, session_id, update, **kwargs) -> None:
        del kwargs
        try:
            self._record_session_event(session_id, update)
        except Exception as exc:
            LOGGER.warning("ACP event diagnostics failed error_type=%s", type(exc).__name__)
        if isinstance(update, (ToolCall, ToolCallUpdate)):
            LOGGER.log(
                logging.INFO if isinstance(update, ToolCall) else logging.DEBUG,
                "ACP tool update shape=%s",
                json.dumps(self._payload_shape(update), sort_keys=True),
            )
            key = (session_id, update.tool_call_id)
            with self._state_lock:
                previous = self._tool_call_updates.get(key)
                if update.status in {"completed", "failed"}:
                    self._tool_call_updates.pop(key, None)
                else:
                    merged = update
                    if previous is not None:
                        changes = {
                            field: getattr(update, field)
                            if getattr(update, field) is not None
                            else getattr(previous, field)
                            for field in (
                                "kind",
                                "status",
                                "title",
                                "name",
                                "content",
                                "locations",
                                "raw_input",
                                "raw_output",
                            )
                        }
                        merged = previous.model_copy(update=changes)
                    self._tool_call_updates[key] = merged
                    self._tool_call_updates.move_to_end(key)
                    while len(self._tool_call_updates) > 512:
                        self._tool_call_updates.popitem(last=False)
            return

        if isinstance(update, AgentMessageChunk):
            content = update.content
            if isinstance(content, TextContentBlock):
                with self._state_lock:
                    target = self._queues.get(session_id)
                if target is not None:
                    target.put(content.text)

    async def request_permission(
        self,
        session_id: str,
        tool_call,
        options: list[PermissionOption],
        **kwargs,
    ) -> RequestPermissionResponse:
        del kwargs
        tool_call_id = getattr(tool_call, "tool_call_id", None)
        cached_update = None
        if isinstance(tool_call_id, str):
            with self._state_lock:
                previous = self._tool_call_updates.get((session_id, tool_call_id))
            if previous is not None:
                cached_update = previous
                changes = {
                    field: getattr(tool_call, field)
                    if getattr(tool_call, field, None) is not None
                    else getattr(previous, field)
                    for field in (
                        "kind",
                        "status",
                        "title",
                        "name",
                        "content",
                        "locations",
                        "raw_input",
                        "raw_output",
                    )
                }
                tool_call = previous.model_copy(update=changes)

        LOGGER.info(
            "ACP permission request event=permission_request shape=%s",
            json.dumps(
                {
                    "request": self._payload_shape(tool_call),
                    "cached_update": (
                        self._payload_shape(cached_update)
                        if cached_update is not None
                        else None
                    ),
                    "options": [
                        getattr(option, "kind", None)
                        for option in options
                    ],
                    "correlated": cached_update is not None,
                },
                sort_keys=True,
            ),
        )
        if self.permission_mode == "trusted" and classify_tool_call(tool_call) == "fetch":
            try:
                decision = await asyncio.wait_for(
                    asyncio.to_thread(
                        decide_permission,
                        tool_call=tool_call,
                        options=options,
                        project_root=Path(self.cwd),
                        mode=self.permission_mode,
                        allow_file_writes=self._allow_file_writes,
                        allowed_commands=self._allowed_commands,
                    ),
                    timeout=5,
                )
            except TimeoutError:
                decision = PermissionDecision(
                    False,
                    "fetch",
                    "fetch host validation timed out",
                )
        else:
            decision = decide_permission(
                tool_call=tool_call,
                options=options,
                project_root=Path(self.cwd),
                mode=self.permission_mode,
                allow_file_writes=self._allow_file_writes,
                allowed_commands=self._allowed_commands,
            )
        tool_name = safe_identifier(getattr(tool_call, "name", None)) or "<unnamed>"
        LOGGER.info(
            "ACP permission decision=%s mode=%s session=%s kind=%s tool=%s tool_name=%s reason=%s",
            "allow_once" if decision.allowed else "deny",
            self.permission_mode,
            session_id,
            decision.kind,
            decision.kind,
            tool_name,
            decision.reason,
        )
        return decision.response()

    def create_session(self) -> str:
        self._ensure_running()
        future = self._submit(self._connection.new_session(cwd=self.cwd))
        try:
            response = future.result(timeout=60)
        except Exception as exc:
            future.cancel()
            raise ACPError(
                f"Devin ACP could not create a session: {type(exc).__name__}"
            ) from None
        public_id = f"acp-{uuid.uuid4().hex}"
        with self._state_lock:
            self._sessions.add(public_id)
            self._locks[public_id] = threading.Lock()
            # Public IDs map to the actual ACP session IDs.
            if not hasattr(self, "_session_map"):
                self._session_map = {}
            self._session_map[public_id] = response.session_id
        return public_id

    def _ensure_running(self) -> None:
        if not self._started or self._connection is None:
            raise ACPError("Devin ACP is not running")
        return_code = getattr(self._process, "returncode", None)
        if return_code is not None:
            raise ACPError(f"Devin ACP process exited with status {return_code}")
        if getattr(self._connection, "_disconnected", False):
            raise ACPError("Devin ACP connection was interrupted")

    def has_session(self, public_id: str) -> bool:
        with self._state_lock:
            return public_id in self._sessions

    def prompt(self, public_id: str, text: str, emit: Callable[[str], None] | None = None) -> str:
        self._ensure_running()
        if not self.has_session(public_id):
            raise ACPError("Unknown ACP session. The Codespace may have restarted; start a new conversation.")
        lock = self._locks[public_id]
        with lock:
            actual_id = self._session_map[public_id]
            events: queue.Queue[str] = queue.Queue()
            with self._state_lock:
                self._queues[actual_id] = events
                self._event_stats.setdefault(actual_id, self._new_event_stats())

            future = self._submit(
                self._connection.prompt(
                    session_id=actual_id,
                    prompt=[TextContentBlock(text=text)],
                )
            )
            deadline = time.monotonic() + self._request_timeout_seconds
            pieces: list[str] = []
            try:
                while not future.done() or not events.empty():
                    if not future.done() and time.monotonic() >= deadline:
                        future.cancel()
                        raise ACPError(
                            "Devin ACP prompt timed out after "
                            f"{self._request_timeout_seconds} seconds"
                        )
                    if not future.done():
                        return_code = getattr(self._process, "returncode", None)
                        if return_code is not None:
                            future.cancel()
                            raise ACPError(
                                f"Devin ACP process exited before completing the request (status {return_code})"
                            )
                        if getattr(self._connection, "_disconnected", False):
                            future.cancel()
                            raise ACPError("Devin ACP connection was interrupted")
                    try:
                        piece = events.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    pieces.append(piece)
                    if emit is not None:
                        emit(piece)
                future.result()
            except ACPError:
                raise
            except Exception as exc:
                raise ACPError(f"Devin ACP prompt failed: {type(exc).__name__}: {exc}") from None
            finally:
                with self._state_lock:
                    self._queues.pop(actual_id, None)
                    event_stats = self._event_stats.pop(actual_id, None)
                try:
                    LOGGER.info(
                        "ACP session events session=%s summary=%s",
                        public_id,
                        json.dumps(
                            self._event_stats_payload(event_stats),
                            sort_keys=True,
                        ),
                    )
                except Exception as exc:
                    LOGGER.warning(
                        "ACP event summary diagnostics failed error_type=%s",
                        type(exc).__name__,
                    )
            answer = "".join(pieces).strip()
            if not answer:
                answer = "O agente encerrou a execução sem retornar texto."
            return answer

    def close(self) -> None:
        if not self._thread.is_alive() and self._context is None:
            return
        try:
            self._submit(self._close_async()).result(timeout=18)
        except Exception as exc:
            LOGGER.warning("Devin ACP shutdown encountered %s", type(exc).__name__)
        finally:
            if self._thread.is_alive():
                self._loop.call_soon_threadsafe(self._loop.stop)
                self._thread.join(timeout=5)
            self._started = False
            self._context = None
            self._connection = None
            self._process = None
            self._stderr_task = None
            self._process_monitor_task = None
            with self._state_lock:
                self._tool_call_updates.clear()
                self._event_stats.clear()

    async def _close_async(self) -> None:
        try:
            if self._context is not None:
                try:
                    await asyncio.wait_for(
                        self._context.__aexit__(None, None, None),
                        timeout=15,
                    )
                except TimeoutError:
                    process = self._process
                    if process is not None and process.returncode is None:
                        LOGGER.error("Devin ACP shutdown timed out; terminating subprocess")
                        process.terminate()
                        try:
                            await asyncio.wait_for(process.wait(), timeout=3)
                        except TimeoutError:
                            process.kill()
                            await process.wait()
                    raise
        finally:
            monitor = self._process_monitor_task
            if monitor is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(monitor), timeout=3)
                except TimeoutError:
                    monitor.cancel()
            if self._stderr_task is not None and not self._stderr_task.done():
                self._stderr_task.cancel()
            await asyncio.gather(
                *(
                    task
                    for task in (self._stderr_task, self._process_monitor_task)
                    if task is not None
                ),
                return_exceptions=True,
            )
