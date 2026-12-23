from __future__ import annotations

import asyncio
import hmac
import json
import logging
import posixpath
import re
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any

import uvicorn
from acp.agent.connection import AgentSideConnection
from acp import spawn_agent_process
from acp.exceptions import RequestError
from acp.meta import CLIENT_METHODS
from acp.schema import ClientCapabilities, DeniedOutcome, RequestPermissionResponse, ToolCall, ToolCallUpdate
from acp.ws.server import _WebSocketTransport
from acp.http.protocol import CONNECTION_ID_HEADER
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket

from .acp_client import DevinACPClient
from .acp_dialect import CodeWorkspaceDialectTransport
from .config import ACPWebSocketSettings
from .permissions import classify_tool_call
from .diagnostics import (
    summarize_acp_initialize_response,
    summarize_acp_update,
    summarize_capability_tree,
    summarize_user_agent,
)

LOGGER = logging.getLogger("devin_gateway.acp_ws")
LOCAL_AGENT_TOOL_KINDS = {"edit", "delete", "move", "execute"}
STARTUP_TIMEOUT_SECONDS = 60


class _WebSocketPathRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        redacted = re.sub(r'"WebSocket [^"]+"', '"WebSocket [redacted]"', message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


def _install_websocket_path_redaction() -> None:
    for logger_name in ("uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(logger_name)
        if not any(isinstance(existing, _WebSocketPathRedactionFilter) for existing in logger.filters):
            logger.addFilter(_WebSocketPathRedactionFilter())


def _valid_absolute_posix_path(value: Any) -> bool:
    return isinstance(value, str) and len(value) >= 1 and value.startswith("/") and "\x00" not in value


def path_within_roots(path: str, roots: tuple[str, ...]) -> bool:
    """Lexically confine a POSIX absolute path to the ACP session root set.

    This is a second-layer guard only. The client remains responsible for
    resolving symlinks and enforcing the real workspace boundary on the iPad.
    """
    if not _valid_absolute_posix_path(path):
        return False
    normalized = posixpath.normpath(path)
    for root in roots:
        if not _valid_absolute_posix_path(root):
            continue
        normalized_root = posixpath.normpath(root)
        if normalized_root == "/":
            return True
        prefix = normalized_root.rstrip("/") + "/"
        if normalized == normalized_root or normalized.startswith(prefix):
            return True
    return False



def validate_session_roots(cwd: Any, additional_directories: list[str] | None) -> tuple[str, ...]:
    roots = [cwd]
    if additional_directories:
        roots.extend(additional_directories)
    if any(not _valid_absolute_posix_path(root) for root in roots):
        raise RequestError(-32602, "ACP session roots must be absolute POSIX paths")
    return tuple(posixpath.normpath(root) for root in roots)

def _missing_fs_capabilities(capabilities: ClientCapabilities | None) -> list[str]:
    fs = getattr(capabilities, "fs", None)
    missing = []
    if not getattr(fs, "read_text_file", False):
        missing.append("fs.readTextFile")
    if not getattr(fs, "write_text_file", False):
        missing.append("fs.writeTextFile")
    return missing


class UpstreamClient:
    """ACP client presented to the local Devin agent.

    Calls made by the upstream agent are forwarded to the downstream ACP
    client connected through WebSocket. No file contents or command arguments
    are logged here.
    """

    def __init__(self, bridge: "DevinWebSocketBridge") -> None:
        self._bridge = bridge
        self._tool_call_updates: OrderedDict[tuple[str, str], ToolCall | ToolCallUpdate] = OrderedDict()

    def on_connect(self, conn) -> None:
        self._agent = conn

    async def session_update(self, session_id: str, update, **kwargs: Any) -> None:
        try:
            LOGGER.info(
                "ACP WS session update session=%s summary=%s",
                session_id,
                json.dumps(summarize_acp_update(update), sort_keys=True),
            )
        except Exception as exc:
            LOGGER.warning("ACP WS update diagnostics failed error_type=%s", type(exc).__name__)
        if isinstance(update, (ToolCall, ToolCallUpdate)):
            self._remember_tool_update(session_id, update)
        await self._bridge.downstream().session_update(session_id=session_id, update=update, **kwargs)

    def _remember_tool_update(self, session_id: str, update) -> None:
        tool_call_id = getattr(update, "tool_call_id", None)
        if not isinstance(tool_call_id, str):
            return
        key = (session_id, tool_call_id)
        if getattr(update, "status", None) in {"completed", "failed"}:
            self._tool_call_updates.pop(key, None)
            return
        previous = self._tool_call_updates.get(key)
        merged = update
        if previous is not None:
            changes = {
                field: getattr(update, field)
                if getattr(update, field, None) is not None
                else getattr(previous, field, None)
                for field in ("kind", "status", "title", "name", "content", "locations", "raw_input", "raw_output")
            }
            merged = previous.model_copy(update=changes)
        self._tool_call_updates[key] = merged
        self._tool_call_updates.move_to_end(key)
        while len(self._tool_call_updates) > 256:
            self._tool_call_updates.popitem(last=False)

    def _correlate_permission_tool_call(self, session_id: str, tool_call):
        tool_call_id = getattr(tool_call, "tool_call_id", None)
        if not isinstance(tool_call_id, str):
            return tool_call
        previous = self._tool_call_updates.get((session_id, tool_call_id))
        if previous is None:
            return tool_call
        changes = {
            field: getattr(tool_call, field)
            if getattr(tool_call, field, None) is not None
            else getattr(previous, field, None)
            for field in ("kind", "status", "title", "name", "content", "locations", "raw_input", "raw_output")
        }
        return tool_call.model_copy(update=changes)

    async def request_permission(self, session_id: str, tool_call, options, **kwargs: Any):
        tool_call = self._correlate_permission_tool_call(session_id, tool_call)
        kind = classify_tool_call(tool_call)
        if kind in LOCAL_AGENT_TOOL_KINDS and not self._bridge.settings.allow_local_agent_tools:
            LOGGER.warning(
                "ACP WS local agent tool denied session=%s kind=%s reason=remote_workspace_guard",
                session_id,
                kind,
            )
            return RequestPermissionResponse(outcome=DeniedOutcome())
        LOGGER.info("ACP WS forwarding permission request session=%s kind=%s", session_id, kind)
        return await self._bridge.downstream().request_permission(
            session_id=session_id,
            tool_call=tool_call,
            options=options,
            **kwargs,
        )

    async def read_text_file(self, session_id: str, path: str, line: int | None = None, limit: int | None = None, **kwargs: Any):
        self._bridge.ensure_fs_request(session_id, path, write=False)
        LOGGER.info("ACP WS forwarding fs read session=%s path_length=%d", session_id, len(path))
        return await self._bridge.downstream().read_text_file(
            session_id=session_id,
            path=path,
            line=line,
            limit=limit,
            **kwargs,
        )

    async def write_text_file(self, session_id: str, path: str, content: str, **kwargs: Any):
        self._bridge.ensure_fs_request(session_id, path, write=True)
        LOGGER.info(
            "ACP WS forwarding fs write session=%s path_length=%d content_length=%d",
            session_id,
            len(path),
            len(content),
        )
        return await self._bridge.downstream().write_text_file(
            session_id=session_id,
            path=path,
            content=content,
            **kwargs,
        )

    async def create_terminal(self, session_id: str, command: str, **kwargs: Any):
        self._bridge.ensure_terminal_request("terminal_create")
        LOGGER.info("ACP WS forwarding terminal create session=%s", session_id)
        return await self._bridge.downstream().create_terminal(session_id=session_id, command=command, **kwargs)

    async def terminal_output(self, session_id: str, terminal_id: str, **kwargs: Any):
        self._bridge.ensure_terminal_request("terminal_output")
        return await self._bridge.downstream().terminal_output(
            session_id=session_id,
            terminal_id=terminal_id,
            **kwargs,
        )

    async def release_terminal(self, session_id: str, terminal_id: str, **kwargs: Any):
        self._bridge.ensure_terminal_request("terminal_release")
        return await self._bridge.downstream().release_terminal(
            session_id=session_id,
            terminal_id=terminal_id,
            **kwargs,
        )

    async def wait_for_terminal_exit(self, session_id: str, terminal_id: str, **kwargs: Any):
        self._bridge.ensure_terminal_request("terminal_wait_for_exit")
        return await self._bridge.downstream().wait_for_terminal_exit(
            session_id=session_id,
            terminal_id=terminal_id,
            **kwargs,
        )

    async def kill_terminal(self, session_id: str, terminal_id: str, **kwargs: Any):
        self._bridge.ensure_terminal_request("terminal_kill")
        return await self._bridge.downstream().kill_terminal(
            session_id=session_id,
            terminal_id=terminal_id,
            **kwargs,
        )

    async def create_elicitation(self, message: str, mode, **kwargs: Any):
        return await self._bridge.downstream().create_elicitation(message=message, mode=mode, **kwargs)

    async def complete_elicitation(self, elicitation_id: str, **kwargs: Any) -> None:
        await self._bridge.downstream().complete_elicitation(elicitation_id=elicitation_id, **kwargs)

    async def auth_status_update(self, state, accounts=None, **kwargs: Any) -> None:
        await self._bridge.downstream().auth_status_update(state=state, accounts=accounts, **kwargs)

    async def mcp_message(self, **kwargs: Any):
        return await self._bridge.downstream().mcp_message(**kwargs)

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return await self._bridge.downstream().ext_method(method, params)

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        await self._bridge.downstream().ext_notification(method, params)


class DevinWebSocketBridge:
    """Semantic ACP bridge: downstream agent facade to upstream Devin client."""

    def __init__(self, settings: ACPWebSocketSettings) -> None:
        self.settings = settings
        self._downstream = None
        self._upstream = None
        self._upstream_context = None
        self._process = None
        self._stderr_task: asyncio.Task | None = None
        self._monitor_task: asyncio.Task | None = None
        self._startup_lock = asyncio.Lock()
        self._closing = False
        self._initialized = False
        self._client_capabilities: ClientCapabilities | None = None
        self._session_roots: dict[str, tuple[str, ...]] = {}
        self._upstream_client = UpstreamClient(self)
        self._control_cwd = settings.control_root / uuid.uuid4().hex

    def on_connect(self, conn) -> None:
        self._downstream = conn

    def downstream(self):
        if self._downstream is None:
            raise ConnectionError("Downstream ACP connection is not ready")
        return self._downstream

    async def _ensure_upstream(self):
        if self._upstream is not None:
            return self._upstream
        async with self._startup_lock:
            if self._upstream is not None:
                return self._upstream
            if self._closing:
                raise ConnectionError("ACP bridge is closing")
            self._control_cwd.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._upstream_context = spawn_agent_process(
                self._upstream_client,
                "devin",
                "acp",
                "--model",
                self.settings.model,
                "--process-model",
                "in-process",
                env=DevinACPClient._agent_environment(),
                cwd=str(self._control_cwd),
                use_unstable_protocol=True,
            )
            try:
                self._upstream, self._process = await asyncio.wait_for(
                    self._upstream_context.__aenter__(),
                    timeout=STARTUP_TIMEOUT_SECONDS,
                )
            except Exception:
                self._upstream_context = None
                raise
            if self._process.stderr is not None:
                self._stderr_task = asyncio.create_task(self._drain_stderr(self._process.stderr))
            self._monitor_task = asyncio.create_task(self._monitor_process())
            LOGGER.info("ACP WS upstream Devin process started model=%s", self.settings.model)
            return self._upstream

    async def _drain_stderr(self, stream) -> None:
        byte_count = 0
        while chunk := await stream.read(4096):
            byte_count += len(chunk)
        if byte_count:
            LOGGER.info("ACP WS upstream stderr drained bytes=%d", byte_count)

    async def _monitor_process(self) -> None:
        process = self._process
        if process is None:
            return
        return_code = await process.wait()
        if not self._closing:
            LOGGER.warning("ACP WS upstream Devin process exited unexpectedly exit_code=%s", return_code)

    async def _require_upstream(self):
        if not self._initialized or self._upstream is None:
            raise RequestError(-32600, "initialize must complete before other ACP methods")
        return self._upstream

    def _register_session(self, session_id: str, cwd: str, additional_directories: list[str] | None) -> None:
        roots = validate_session_roots(cwd, additional_directories)
        self._session_roots[session_id] = roots
        LOGGER.info(
            "ACP WS session registered session=%s root_count=%d",
            session_id,
            len(roots),
        )

    def _check_required_client_fs(self) -> None:
        if not self.settings.require_client_fs:
            return
        missing = _missing_fs_capabilities(self._client_capabilities)
        if missing:
            raise RequestError(
                -32602,
                "The ACP client does not advertise the filesystem capabilities required for remote workspace editing",
                {"missing_capabilities": missing},
            )

    def ensure_fs_request(self, session_id: str, path: str, *, write: bool) -> None:
        capability = "fs_write_text_file" if write else "fs_read_text_file"
        fs = getattr(self._client_capabilities, "fs", None)
        supported = getattr(fs, "write_text_file" if write else "read_text_file", False)
        if not supported:
            raise RequestError.method_not_found(CLIENT_METHODS[capability])
        roots = self._session_roots.get(session_id)
        if roots is None:
            raise RequestError(-32002, "Unknown ACP filesystem session", {"reason": "unknown_session"})
        if not path_within_roots(path, roots):
            LOGGER.warning(
                "ACP WS blocked filesystem path outside roots session=%s write=%s path_length=%d",
                session_id,
                write,
                len(path) if isinstance(path, str) else 0,
            )
            raise RequestError(-32602, "Filesystem path is outside the ACP session roots")

    def ensure_terminal_request(self, method_key: str) -> None:
        if not self.settings.allow_client_terminal or not getattr(self._client_capabilities, "terminal", False):
            raise RequestError.method_not_found(CLIENT_METHODS[method_key])

    async def initialize(self, **kwargs: Any):
        upstream = await self._ensure_upstream()
        client_capabilities = kwargs.get("client_capabilities")
        self._client_capabilities = client_capabilities or ClientCapabilities()
        try:
            LOGGER.info(
                "ACP WS client capabilities summary=%s user_agent=%s",
                json.dumps(summarize_capability_tree(self._client_capabilities), sort_keys=True),
                json.dumps(summarize_user_agent(self._user_agent), sort_keys=True),
            )
        except Exception as exc:
            LOGGER.warning("ACP WS capability diagnostics failed error_type=%s", type(exc).__name__)

        upstream_capabilities = self._client_capabilities
        if not self.settings.allow_client_terminal and getattr(upstream_capabilities, "terminal", False):
            upstream_capabilities = upstream_capabilities.model_copy(update={"terminal": False})
            LOGGER.info("ACP WS client terminal capability withheld from upstream by configuration")

        forward_kwargs = dict(kwargs)
        forward_kwargs["client_capabilities"] = upstream_capabilities
        response = await upstream.initialize(**forward_kwargs)
        self._initialized = True
        try:
            LOGGER.info(
                "ACP WS upstream capabilities summary=%s",
                json.dumps(summarize_acp_initialize_response(response), sort_keys=True),
            )
        except Exception as exc:
            LOGGER.warning("ACP WS upstream capability diagnostics failed error_type=%s", type(exc).__name__)
        return response

    async def new_session(self, **kwargs: Any):
        self._check_required_client_fs()
        validate_session_roots(kwargs.get("cwd"), kwargs.get("additional_directories"))
        response = await (await self._require_upstream()).new_session(**kwargs)
        self._register_session(response.session_id, kwargs["cwd"], kwargs.get("additional_directories"))
        return response

    async def load_session(self, **kwargs: Any):
        self._check_required_client_fs()
        validate_session_roots(kwargs.get("cwd"), kwargs.get("additional_directories"))
        response = await (await self._require_upstream()).load_session(**kwargs)
        if response is not None:
            self._register_session(kwargs["session_id"], kwargs["cwd"], kwargs.get("additional_directories"))
        return response

    async def resume_session(self, **kwargs: Any):
        self._check_required_client_fs()
        validate_session_roots(kwargs.get("cwd"), kwargs.get("additional_directories"))
        response = await (await self._require_upstream()).resume_session(**kwargs)
        self._register_session(kwargs["session_id"], kwargs["cwd"], kwargs.get("additional_directories"))
        return response

    async def fork_session(self, **kwargs: Any):
        validate_session_roots(kwargs.get("cwd"), kwargs.get("additional_directories"))
        response = await (await self._require_upstream()).fork_session(**kwargs)
        self._register_session(response.session_id, kwargs["cwd"], kwargs.get("additional_directories"))
        return response

    async def prompt(self, **kwargs: Any):
        return await (await self._require_upstream()).prompt(**kwargs)

    async def cancel(self, **kwargs: Any) -> None:
        await (await self._require_upstream()).cancel(**kwargs)

    async def close_session(self, **kwargs: Any):
        response = await (await self._require_upstream()).close_session(**kwargs)
        self._session_roots.pop(kwargs["session_id"], None)
        return response

    async def delete_session(self, **kwargs: Any):
        response = await (await self._require_upstream()).delete_session(**kwargs)
        self._session_roots.pop(kwargs["session_id"], None)
        return response

    async def session_options(self, **kwargs: Any):
        validate_session_roots(kwargs.get("cwd"), kwargs.get("additional_directories"))
        response = await (await self._require_upstream()).session_options(**kwargs)
        session_id = kwargs.get("session_id")
        if session_id and kwargs.get("cwd"):
            self._register_session(session_id, kwargs["cwd"], kwargs.get("additional_directories"))
        return response

    async def authenticate(self, **kwargs: Any):
        return await (await self._require_upstream()).authenticate(**kwargs)

    async def auth_status(self, **kwargs: Any):
        return await (await self._require_upstream()).auth_status(**kwargs)

    async def logout(self, **kwargs: Any):
        return await (await self._require_upstream()).logout(**kwargs)

    async def list_providers(self, **kwargs: Any):
        return await (await self._require_upstream()).list_providers(**kwargs)

    async def set_provider(self, **kwargs: Any):
        return await (await self._require_upstream()).set_provider(**kwargs)

    async def disable_provider(self, **kwargs: Any):
        return await (await self._require_upstream()).disable_provider(**kwargs)

    async def list_sessions(self, **kwargs: Any):
        return await (await self._require_upstream()).list_sessions(**kwargs)

    async def set_session_mode(self, **kwargs: Any):
        return await (await self._require_upstream()).set_session_mode(**kwargs)

    async def set_config_option(self, **kwargs: Any):
        return await (await self._require_upstream()).set_config_option(**kwargs)

    async def set_session_title(self, **kwargs: Any):
        return await (await self._require_upstream()).set_session_title(**kwargs)

    async def session_status(self, **kwargs: Any):
        return await (await self._require_upstream()).session_status(**kwargs)

    async def archive_session(self, **kwargs: Any):
        return await (await self._require_upstream()).archive_session(**kwargs)

    async def unarchive_session(self, **kwargs: Any):
        return await (await self._require_upstream()).unarchive_session(**kwargs)

    async def notify_mcp(self, **kwargs: Any) -> None:
        await (await self._require_upstream()).notify_mcp(**kwargs)

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return await (await self._require_upstream()).ext_method(method, params)

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        await (await self._require_upstream()).ext_notification(method, params)

    async def close(self) -> None:
        self._closing = True
        context = self._upstream_context
        self._upstream_context = None
        if context is not None and self._upstream is not None:
            try:
                await context.__aexit__(None, None, None)
            except Exception as exc:
                LOGGER.warning("ACP WS upstream shutdown failed error_type=%s", type(exc).__name__)
        if self._monitor_task is not None:
            try:
                await asyncio.wait_for(self._monitor_task, timeout=3)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._monitor_task.cancel()
        if self._stderr_task is not None:
            try:
                await asyncio.wait_for(self._stderr_task, timeout=3)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._stderr_task.cancel()
        self._upstream = None
        self._process = None
        try:
            self._control_cwd.rmdir()
        except FileNotFoundError:
            pass
        except OSError:
            LOGGER.warning("ACP WS control directory was not empty; leaving it for inspection")

    @property
    def _user_agent(self) -> str | None:
        return getattr(self, "user_agent", None)


async def handle_bridge_websocket(bridge: DevinWebSocketBridge, websocket: WebSocket) -> None:
    """Run one semantic bridge for the lifetime of one WebSocket."""
    await websocket.accept(headers=[(CONNECTION_ID_HEADER.lower().encode(), uuid.uuid4().hex.encode())])
    conn = AgentSideConnection(
        bridge,
        CodeWorkspaceDialectTransport(_WebSocketTransport(websocket), bridge.settings.workspace_root),
        listening=False,
        use_unstable_protocol=True,
    )
    try:
        await conn.listen()
    finally:
        await conn.close()


def _bearer_valid(header_value: str | None, expected: str) -> bool:
    scheme, separator, supplied = (header_value or "").partition(" ")
    return (
        separator == " "
        and scheme.lower() == "bearer"
        and hmac.compare_digest(supplied.encode(), expected.encode())
    )


def _credentials_valid(headers, expected: str) -> bool:
    if _bearer_valid(headers.get("authorization"), expected):
        return True
    supplied = headers.get("x-api-key")
    return bool(supplied) and hmac.compare_digest(supplied.encode(), expected.encode())


def _path_credential_valid(websocket: WebSocket, settings: ACPWebSocketSettings) -> bool:
    expected = settings.path_auth_token
    if not expected:
        return False
    supplied = websocket.path_params.get("path_auth_token")
    return isinstance(supplied, str) and hmac.compare_digest(supplied.encode(), expected.encode())


def _websocket_credentials_valid(websocket: WebSocket, settings: ACPWebSocketSettings) -> bool:
    return _credentials_valid(websocket.headers, settings.api_key) or _path_credential_valid(websocket, settings)


def _origin_allowed(websocket: WebSocket, settings: ACPWebSocketSettings) -> bool:
    origin = websocket.headers.get("origin")
    if origin is None:
        return True
    return origin in settings.allowed_origins


def create_app(settings: ACPWebSocketSettings) -> Starlette:
    active_connections = 0

    async def acp_endpoint(websocket: WebSocket) -> None:
        nonlocal active_connections
        if websocket.url.query:
            LOGGER.warning("ACP WS connection rejected reason=query_string")
            await websocket.close(code=1008)
            return
        if not _websocket_credentials_valid(websocket, settings):
            LOGGER.warning("ACP WS connection rejected reason=authentication")
            await websocket.close(code=1008)
            return
        if not _origin_allowed(websocket, settings):
            LOGGER.warning("ACP WS connection rejected reason=origin")
            await websocket.close(code=1008)
            return
        if active_connections >= settings.max_connections:
            LOGGER.warning("ACP WS connection rejected reason=connection_limit")
            await websocket.close(code=1013)
            return
        active_connections += 1
        bridge = DevinWebSocketBridge(settings)
        bridge.user_agent = websocket.headers.get("user-agent")
        try:
            await handle_bridge_websocket(bridge, websocket)
        finally:
            await bridge.close()
            active_connections -= 1
            LOGGER.info("ACP WS connection closed")

    async def health(request: Request) -> JSONResponse:
        if not _credentials_valid(request.headers, settings.api_key):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return JSONResponse({"status": "ok", "transport": "acp-websocket"})

    return Starlette(
        routes=[
            WebSocketRoute(settings.path, acp_endpoint),
            WebSocketRoute(f"{settings.path}/{{path_auth_token}}", acp_endpoint),
            Route("/health", health, methods=["GET"]),
        ]
    )


async def serve_async(settings: ACPWebSocketSettings) -> None:
    settings.control_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    app = create_app(settings)
    config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        log_level="info",
        access_log=False,
        ws_ping_interval=20,
        ws_ping_timeout=20,
        ws_per_message_deflate=False,
    )
    _install_websocket_path_redaction()
    server = uvicorn.Server(config)
    LOGGER.info(
        "ACP WebSocket gateway listening on %s:%s path=%s model=%s",
        settings.host,
        settings.port,
        settings.path,
        settings.model,
    )
    await server.serve()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        settings = ACPWebSocketSettings.from_env()
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    try:
        asyncio.run(serve_async(settings))
    except KeyboardInterrupt:
        LOGGER.info("Shutting down ACP WebSocket gateway")


if __name__ == "__main__":
    main()
