from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import uvicorn
from acp.exceptions import RequestError
from acp.schema import AgentMessageChunk, NewSessionResponse, PromptResponse, TextContentBlock, ToolCallStart, ToolCallUpdate
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidHandshake, InvalidStatus

from devin_gateway.acp_dialect import translate_agent_message
from devin_gateway.acp_websocket import _WebSocketPathRedactionFilter, create_app, path_within_roots
from devin_gateway.config import ACPWebSocketSettings

TEST_KEY = "test-acp-websocket-key-32-characters!"


def unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class RpcError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code = code
        self.data = data


class TestACPWebSocketClient:
    def __init__(self, websocket):
        self.websocket = websocket
        self.next_id = 0
        self.pending = {}
        self.notifications = []
        self.permission_requests = []
        self.terminal_requests = []
        self.files = {"/workspace/README.md": "remote readme\n"}
        self.permission_outcome = {
            "outcome": "selected",
            "optionId": "allow",
        }
        self._reader_task = None

    async def start(self):
        self._reader_task = asyncio.create_task(self._reader())

    async def close(self):
        if self._reader_task is not None:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader_task

    async def request(self, method, params=None):
        request_id = self.next_id
        self.next_id += 1
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        await self.websocket.send(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}))
        return await asyncio.wait_for(future, timeout=10)

    async def notify(self, method, params=None):
        await self.websocket.send(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}))

    async def _reader(self):
        async for frame in self.websocket:
            message = json.loads(frame)
            if "method" in message and "id" in message:
                response = await self._handle_request(message)
                await self.websocket.send(json.dumps(response))
                continue
            if "method" in message:
                self.notifications.append(message)
                continue
            future = self.pending.pop(message.get("id"), None)
            if future is None or future.done():
                continue
            if "error" in message:
                error = message["error"]
                future.set_exception(RpcError(error.get("code"), error.get("message"), error.get("data")))
            else:
                future.set_result(message.get("result"))

    async def _handle_request(self, message):
        method = message["method"]
        params = message.get("params") or {}
        try:
            if method == "fs/read_text_file":
                path = params["path"]
                if path not in self.files:
                    raise RpcError(-32002, "not found")
                result = {"content": self.files[path]}
            elif method == "fs/write_text_file":
                self.files[params["path"]] = params["content"]
                result = {}
            elif method == "session/request_permission":
                self.permission_requests.append(params)
                result = {"outcome": dict(self.permission_outcome)}
            elif method == "terminal/create":
                self.terminal_requests.append(params)
                result = {"terminalId": "terminal-1"}
            elif method == "terminal/output":
                self.terminal_requests.append(params)
                result = {"output": "remote output\n", "truncated": False, "exitStatus": {"exitCode": 0}}
            elif method in {"terminal/wait_for_exit", "terminal/release", "terminal/kill"}:
                self.terminal_requests.append(params)
                result = {"exitCode": 0} if method == "terminal/wait_for_exit" else {}
            else:
                raise RpcError(-32601, "method not found")
            return {"jsonrpc": "2.0", "id": message["id"], "result": result}
        except RpcError as exc:
            return {
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": exc.code, "message": str(exc)},
            }


class FakeProcess:
    def __init__(self):
        self.stderr = None
        self.exited = asyncio.Event()

    async def wait(self):
        await self.exited.wait()
        return 0


class FakeUpstream:
    def __init__(self, client, mode):
        self.client = client
        self.mode = mode
        self.initialize_kwargs = None
        self.new_session_kwargs = None
        self.cancelled = []
        self.closed = []
        self.permission_outcome = None
        self.session_counter = 0
        self.prompt_started = asyncio.Event()
        self.prompt_kwargs = []

    async def initialize(self, **kwargs):
        self.initialize_kwargs = kwargs
        return {
            "protocolVersion": 1,
            "agentCapabilities": {"loadSession": True},
            "authMethods": [],
        }

    async def new_session(self, **kwargs):
        self.new_session_kwargs = kwargs
        self.session_counter += 1
        return NewSessionResponse(session_id=f"fake-session-{self.session_counter}")

    async def prompt(self, **kwargs):
        self.prompt_kwargs.append(dict(kwargs))
        session_id = kwargs["session_id"]
        if self.mode == "fs":
            read = await self.client.read_text_file(session_id=session_id, path="/workspace/README.md")
            assert read.content == "remote readme\n" or read["content"] == "remote readme\n"
            await self.client.write_text_file(
                session_id=session_id,
                path="/workspace/teste_acp_ipad.txt",
                content="Arquivo criado pelo Devin através do ACP no iPad.\n",
            )
            await self.client.session_update(
                session_id=session_id,
                update=AgentMessageChunk(content=TextContentBlock(text="remote answer")),
            )
        elif self.mode == "outside":
            await self.client.read_text_file(session_id=session_id, path="/etc/passwd")
        elif self.mode == "permission":
            outcome = await self.client.request_permission(
                session_id=session_id,
                tool_call=ToolCallUpdate(tool_call_id="tool-1", kind="other", title="Safe operation"),
                options=[{"optionId": "allow", "name": "Allow once", "kind": "allow_once"}],
            )
            self.permission_outcome = outcome.model_dump(mode="json", by_alias=True)
        elif self.mode == "localguard":
            await self.client.session_update(
                session_id=session_id,
                update=ToolCallStart(tool_call_id="tool-2", kind="execute", title="Run local command"),
            )
            outcome = await self.client.request_permission(
                session_id=session_id,
                tool_call=ToolCallUpdate(tool_call_id="tool-2"),
                options=[{"optionId": "allow", "name": "Allow once", "kind": "allow_once"}],
            )
            self.permission_outcome = outcome.model_dump(mode="json", by_alias=True)
        elif self.mode == "terminal":
            terminal = await self.client.create_terminal(session_id=session_id, command="printf remote")
            terminal_id = terminal.terminal_id if hasattr(terminal, "terminal_id") else terminal["terminalId"]
            await self.client.terminal_output(session_id=session_id, terminal_id=terminal_id)
            await self.client.wait_for_terminal_exit(session_id=session_id, terminal_id=terminal_id)
            await self.client.release_terminal(session_id=session_id, terminal_id=terminal_id)
        elif self.mode == "hang":
            self.prompt_started.set()
            await asyncio.Event().wait()
        elif self.mode == "error":
            raise RequestError(-32000, "Authentication required", {"reason": "test"})
        return PromptResponse(stop_reason="end_turn")

    async def cancel(self, **kwargs):
        self.cancelled.append(kwargs)

    async def close_session(self, **kwargs):
        self.closed.append(kwargs)
        return {}

    async def ext_method(self, method, params):
        return {"echo": method, "params": params}

    async def ext_notification(self, method, params):
        return None


class FakeUpstreamContext:
    def __init__(self, mode="fs"):
        self.mode = mode
        self.client = None
        self.upstream = None
        self.process = FakeProcess()
        self.exited = False

    def __call__(self, to_client, *args, **kwargs):
        self.client = to_client
        self.upstream = FakeUpstream(to_client, self.mode)
        self.spawn_args = args
        self.spawn_kwargs = kwargs
        return self

    async def __aenter__(self):
        return self.upstream, self.process

    async def __aexit__(self, exc_type, exc, tb):
        self.exited = True
        self.process.exited.set()


class FakeUpstreamContextFactory:
    def __init__(self, mode="fs"):
        self.mode = mode
        self.contexts = []

    def __call__(self, to_client, *args, **kwargs):
        context = FakeUpstreamContext(self.mode)
        context(to_client, *args, **kwargs)
        self.contexts.append(context)
        return context


class RunningWebSocketServer:
    def __init__(self, settings):
        self.settings = settings
        self.server = None
        self.task = None

    async def __aenter__(self):
        config = uvicorn.Config(
            create_app(self.settings),
            host=self.settings.host,
            port=self.settings.port,
            log_level="critical",
            access_log=False,
            ws_per_message_deflate=False,
        )
        self.server = uvicorn.Server(config)
        self.task = asyncio.create_task(self.server.serve())
        for _ in range(100):
            if self.server.started:
                return self
            await asyncio.sleep(0.02)
        raise RuntimeError("test websocket server did not start")

    async def __aexit__(self, exc_type, exc, tb):
        self.server.should_exit = True
        await asyncio.wait_for(self.task, timeout=10)


def make_settings(port, root, **overrides):
    values = {
        "api_key": TEST_KEY,
        "host": "127.0.0.1",
        "port": port,
        "path": "/acp",
        "model": "test-model",
        "control_root": root,
        "allowed_origins": (),
        "require_client_fs": True,
        "allow_client_terminal": False,
        "allow_local_agent_tools": False,
        "workspace_root": Path("/workspace"),
    }
    values.update(overrides)
    return ACPWebSocketSettings(**values)


class ACPWebSocketTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.port = unused_port()
        self.settings = make_settings(self.port, self.root)
        self.url = f"ws://127.0.0.1:{self.port}/acp"

    def tearDown(self):
        self.tempdir.cleanup()

    async def connect_client(self, key=TEST_KEY):
        websocket = await connect(
            self.url,
            additional_headers={"Authorization": f"Bearer {key}"},
            compression=None,
        )
        client = TestACPWebSocketClient(websocket)
        await client.start()
        return websocket, client

    async def initialize(self, client, *, read=True, write=True, terminal=False):
        return await client.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {
                    "fs": {"readTextFile": read, "writeTextFile": write},
                    "terminal": terminal,
                },
                "clientInfo": {"name": "test-client", "version": "1.0"},
            },
        )

    async def new_session(self, client):
        return await client.request(
            "session/new",
            {"cwd": "/workspace", "mcpServers": []},
        )

    async def test_initialize_forwarding_and_filesystem_round_trip(self):
        factory = FakeUpstreamContextFactory("fs")
        with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory), self.assertLogs(
            "devin_gateway.acp_ws", level="INFO"
        ) as captured_logs:
            async with RunningWebSocketServer(self.settings):
                websocket, client = await self.connect_client()
                try:
                    initialize = await self.initialize(client, terminal=True)
                    self.assertEqual(initialize["protocolVersion"], 1)
                    self.assertIn("acp-connection-id", dict(websocket.response.headers.items()))
                    upstream = factory.contexts[0].upstream
                    forwarded_caps = upstream.initialize_kwargs["client_capabilities"]
                    self.assertTrue(forwarded_caps.fs.read_text_file)
                    self.assertTrue(forwarded_caps.fs.write_text_file)
                    self.assertFalse(forwarded_caps.terminal)

                    session = await self.new_session(client)
                    self.assertEqual(session["sessionId"], "fake-session-1")
                    result = await client.request(
                        "session/prompt",
                        {
                            "sessionId": session["sessionId"],
                            "prompt": [{"type": "text", "text": "create the file"}],
                        },
                    )
                    self.assertEqual(result["stopReason"], "end_turn")
                    self.assertEqual(
                        client.files["/workspace/teste_acp_ipad.txt"],
                        "Arquivo criado pelo Devin através do ACP no iPad.\n",
                    )
                    self.assertTrue(
                        any(
                            item.get("method") == "session/update"
                            and item["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
                            for item in client.notifications
                        )
                    )
                finally:
                    await client.close()
                    await websocket.close()
                for _ in range(50):
                    if not list(self.root.iterdir()):
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(list(self.root.iterdir()), [])
            log_text = "\n".join(captured_logs.output)
            self.assertNotIn("remote readme", log_text)
            self.assertNotIn("Arquivo criado pelo Devin", log_text)
            self.assertNotIn(TEST_KEY, log_text)

    async def test_missing_client_filesystem_capability_is_explicit_error(self):
        factory = FakeUpstreamContextFactory("fs")
        with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory):
            async with RunningWebSocketServer(self.settings):
                websocket, client = await self.connect_client()
                try:
                    await self.initialize(client, read=True, write=False)
                    with self.assertRaises(RpcError) as raised:
                        await self.new_session(client)
                    self.assertEqual(raised.exception.code, -32602)
                    self.assertIn(
                        "fs.writeTextFile",
                        raised.exception.data["missing_capabilities"],
                    )
                finally:
                    await client.close()
                    await websocket.close()

    async def test_relative_session_root_is_rejected_before_upstream(self):
        factory = FakeUpstreamContextFactory("fs")
        with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory):
            async with RunningWebSocketServer(self.settings):
                websocket, client = await self.connect_client()
                try:
                    await self.initialize(client)
                    with self.assertRaises(RpcError) as raised:
                        await client.request(
                            "session/new",
                            {"cwd": "workspace", "mcpServers": []},
                        )
                    self.assertEqual(raised.exception.code, -32602)
                    self.assertIsNone(factory.contexts[0].upstream.new_session_kwargs)
                finally:
                    await client.close()
                    await websocket.close()

    async def test_filesystem_path_outside_session_roots_is_blocked(self):
        factory = FakeUpstreamContextFactory("outside")
        with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory):
            async with RunningWebSocketServer(self.settings):
                websocket, client = await self.connect_client()
                try:
                    await self.initialize(client)
                    session = await self.new_session(client)
                    with self.assertRaises(RpcError) as raised:
                        await client.request(
                            "session/prompt",
                            {"sessionId": session["sessionId"], "prompt": [{"type": "text", "text": "read"}]},
                        )
                    self.assertEqual(raised.exception.code, -32602)
                    self.assertNotIn("/etc/passwd", client.files)
                finally:
                    await client.close()
                    await websocket.close()

    async def test_permission_forwarding_and_local_execution_guard(self):
        for mode, expect_forwarded in (("permission", True), ("localguard", False)):
            factory = FakeUpstreamContextFactory(mode)
            with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory):
                async with RunningWebSocketServer(self.settings):
                    websocket, client = await self.connect_client()
                    try:
                        await self.initialize(client)
                        session = await self.new_session(client)
                        await client.request(
                            "session/prompt",
                            {"sessionId": session["sessionId"], "prompt": [{"type": "text", "text": "act"}]},
                        )
                        upstream = factory.contexts[0].upstream
                        if expect_forwarded:
                            self.assertEqual(len(client.permission_requests), 1)
                            self.assertEqual(upstream.permission_outcome["outcome"]["outcome"], "selected")
                        else:
                            self.assertEqual(len(client.permission_requests), 0)
                            self.assertEqual(upstream.permission_outcome["outcome"]["outcome"], "cancelled")
                    finally:
                        await client.close()
                        await websocket.close()

    async def test_upstream_json_rpc_error_is_preserved(self):
        factory = FakeUpstreamContextFactory("error")
        with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory):
            async with RunningWebSocketServer(self.settings):
                websocket, client = await self.connect_client()
                try:
                    await self.initialize(client)
                    session = await self.new_session(client)
                    with self.assertRaises(RpcError) as raised:
                        await client.request(
                            "session/prompt",
                            {"sessionId": session["sessionId"], "prompt": [{"type": "text", "text": "fail"}]},
                        )
                    self.assertEqual(raised.exception.code, -32000)
                    self.assertEqual(raised.exception.data, {"reason": "test"})
                finally:
                    await client.close()
                    await websocket.close()

    async def test_cancel_close_and_disconnect_cleanup(self):
        factory = FakeUpstreamContextFactory("fs")
        with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory):
            async with RunningWebSocketServer(self.settings):
                websocket, client = await self.connect_client()
                await self.initialize(client)
                session = await self.new_session(client)
                await client.notify("session/cancel", {"sessionId": session["sessionId"]})
                for _ in range(50):
                    if factory.contexts[0].upstream.cancelled:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(factory.contexts[0].upstream.cancelled[0]["session_id"], session["sessionId"])
                await client.request("session/close", {"sessionId": session["sessionId"]})
                self.assertEqual(factory.contexts[0].upstream.closed[0]["session_id"], session["sessionId"])
                await client.close()
                await websocket.close()
                for _ in range(50):
                    if factory.contexts[0].exited:
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(factory.contexts[0].exited)

    async def test_x_api_key_header_is_accepted(self):
        factory = FakeUpstreamContextFactory("fs")
        with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory):
            async with RunningWebSocketServer(self.settings):
                websocket = await connect(
                    self.url,
                    additional_headers={"X-API-Key": TEST_KEY},
                    compression=None,
                )
                client = TestACPWebSocketClient(websocket)
                await client.start()
                try:
                    result = await self.initialize(client)
                    self.assertEqual(result["protocolVersion"], 1)
                finally:
                    await client.close()
                    await websocket.close()

    async def test_unauthenticated_websocket_is_rejected(self):
        factory = FakeUpstreamContextFactory("fs")
        with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory):
            async with RunningWebSocketServer(self.settings):
                with self.assertRaises((InvalidHandshake, InvalidStatus, ConnectionError)):
                    await connect(
                        self.url,
                        additional_headers={"Authorization": "Bearer wrong"},
                        compression=None,
                    )
                self.assertEqual(factory.contexts, [])


    async def test_codeworkspace_dialect_full_flow_with_path_credential(self):
        path_token = "path-test-credential-32-characters!"
        settings = make_settings(self.port, self.root, path_auth_token=path_token)
        factory = FakeUpstreamContextFactory("fs")
        with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory):
            async with RunningWebSocketServer(settings):
                websocket = await connect(f"{self.url}/{path_token}", compression=None)
                client = TestACPWebSocketClient(websocket)
                await client.start()
                try:
                    initialize = await client.request(
                        "initialize",
                        {
                            "protocolVersion": True,
                            "clientCapabilities": {
                                "fsRead": True,
                                "fsWrite": True,
                                "terminal": False,
                                "diffs": True,
                            },
                            "clientInfo": {"name": "code-workspace", "version": "test"},
                        },
                    )
                    self.assertEqual(initialize["protocolVersion"], 1)
                    upstream = factory.contexts[0].upstream
                    forwarded_caps = upstream.initialize_kwargs["client_capabilities"]
                    self.assertTrue(forwarded_caps.fs.read_text_file)
                    self.assertTrue(forwarded_caps.fs.write_text_file)

                    session = await client.request(
                        "session/new",
                        {
                            "cwd": "/workspace",
                            "metadata": {"agentMode": "edit", "client": "code-workspace"},
                        },
                    )
                    self.assertEqual(session["sessionId"], "fake-session-1")
                    self.assertEqual(upstream.new_session_kwargs["mcp_servers"], [])
                    self.assertNotIn("metadata", upstream.new_session_kwargs)

                    result = await client.request(
                        "session/prompt",
                        {
                            "sessionId": session["sessionId"],
                            "prompt": "create the file",
                            "context": {
                                "activeFile": "/workspace/README.md",
                                "openFiles": ["/workspace/README.md"],
                                "languageId": "markdown",
                                "mode": "edit",
                            },
                        },
                    )
                    self.assertEqual(result["stopReason"], "end_turn")
                    prompt = upstream.prompt_kwargs[0]["prompt"]
                    self.assertEqual(len(prompt), 2)
                    self.assertIn("Active file: /workspace/README.md", prompt[0].text)
                    self.assertEqual(prompt[1].text, "create the file")
                    self.assertEqual(
                        client.files["/workspace/teste_acp_ipad.txt"],
                        "Arquivo criado pelo Devin através do ACP no iPad.\n",
                    )
                    self.assertEqual(len(client.notifications), 1)
                    self.assertEqual(
                        client.notifications[0]["params"],
                        {
                            "sessionId": session["sessionId"],
                            "type": "text",
                            "text": "remote answer",
                        },
                    )
                finally:
                    await client.close()
                    await websocket.close()

    def test_codeworkspace_output_translation_flattens_only_agent_messages(self):
        base = {"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s1"}}
        message = json.loads(json.dumps(base))
        message["params"]["update"] = {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "visible"},
        }
        self.assertEqual(
            translate_agent_message(message)["params"],
            {"sessionId": "s1", "type": "text", "text": "visible"},
        )

        thought = json.loads(json.dumps(base))
        thought["params"]["update"] = {
            "sessionUpdate": "agent_thought_chunk",
            "content": {"type": "text", "text": "internal reasoning"},
        }
        self.assertEqual(translate_agent_message(thought), thought)

    async def test_wrong_path_credential_and_query_string_are_rejected(self):
        path_token = "path-test-credential-32-characters!"
        settings = make_settings(self.port, self.root, path_auth_token=path_token)
        factory = FakeUpstreamContextFactory("fs")
        with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory):
            async with RunningWebSocketServer(settings):
                with self.assertRaises((InvalidHandshake, InvalidStatus, ConnectionError)):
                    await connect(f"{self.url}/wrong-path-credential", compression=None)
                with self.assertRaises((InvalidHandshake, InvalidStatus, ConnectionError)):
                    await connect(
                        f"{self.url}/{path_token}?api_key={TEST_KEY}",
                        compression=None,
                    )
                with self.assertRaises((InvalidHandshake, InvalidStatus, ConnectionError)):
                    await connect(
                        f"{self.url}?api_key={TEST_KEY}",
                        additional_headers={"Authorization": f"Bearer {TEST_KEY}"},
                        compression=None,
                    )
                self.assertEqual(factory.contexts, [])

    async def test_base_path_still_accepts_header_credentials(self):
        path_token = "path-test-credential-32-characters!"
        settings = make_settings(self.port, self.root, path_auth_token=path_token)
        factory = FakeUpstreamContextFactory("fs")
        with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory):
            async with RunningWebSocketServer(settings):
                websocket, client = await self.connect_client()
                try:
                    result = await self.initialize(client)
                    self.assertEqual(result["protocolVersion"], 1)
                finally:
                    await client.close()
                    await websocket.close()

    async def test_active_prompt_is_cancelled_and_upstream_cleaned_on_disconnect(self):
        factory = FakeUpstreamContextFactory("hang")
        with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory):
            async with RunningWebSocketServer(self.settings):
                websocket, client = await self.connect_client()
                await self.initialize(client)
                session = await self.new_session(client)
                prompt_task = asyncio.create_task(
                    client.request(
                        "session/prompt",
                        {"sessionId": session["sessionId"], "prompt": [{"type": "text", "text": "wait"}]},
                    )
                )
                await asyncio.wait_for(factory.contexts[0].upstream.prompt_started.wait(), timeout=5)
                await websocket.close()
                prompt_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await prompt_task
                for _ in range(50):
                    if factory.contexts[0].exited:
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(factory.contexts[0].exited)
                await client.close()

    async def test_connection_limit_rejects_additional_authenticated_clients(self):
        settings = make_settings(self.port, self.root, max_connections=1)
        factory = FakeUpstreamContextFactory("fs")
        with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory):
            async with RunningWebSocketServer(settings):
                first = await connect(
                    self.url,
                    additional_headers={"Authorization": f"Bearer {TEST_KEY}"},
                    compression=None,
                )
                try:
                    with self.assertRaises((InvalidHandshake, InvalidStatus, ConnectionError)):
                        await connect(
                            self.url,
                            additional_headers={"Authorization": f"Bearer {TEST_KEY}"},
                            compression=None,
                        )
                finally:
                    await first.close()

    async def test_two_clients_get_isolated_upstream_processes(self):
        factory = FakeUpstreamContextFactory("fs")
        with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory):
            async with RunningWebSocketServer(self.settings):
                first_ws, first = await self.connect_client()
                second_ws, second = await self.connect_client()
                try:
                    await self.initialize(first)
                    await self.initialize(second)
                    first_session = await self.new_session(first)
                    second_session = await self.new_session(second)
                    self.assertEqual(len(factory.contexts), 2)
                    self.assertIsNot(factory.contexts[0], factory.contexts[1])
                    self.assertEqual(first_session["sessionId"], "fake-session-1")
                    self.assertEqual(second_session["sessionId"], "fake-session-1")
                finally:
                    await first.close()
                    await second.close()
                    await first_ws.close()
                    await second_ws.close()

    async def test_terminal_methods_are_forwarded_only_when_explicitly_enabled(self):
        settings = make_settings(self.port, self.root, allow_client_terminal=True)
        factory = FakeUpstreamContextFactory("terminal")
        with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory):
            async with RunningWebSocketServer(settings):
                websocket, client = await self.connect_client()
                try:
                    await self.initialize(client, terminal=True)
                    upstream = factory.contexts[0].upstream
                    self.assertTrue(upstream.initialize_kwargs["client_capabilities"].terminal)
                    session = await self.new_session(client)
                    await client.request(
                        "session/prompt",
                        {"sessionId": session["sessionId"], "prompt": [{"type": "text", "text": "run"}]},
                    )
                    methods = [item.get("_meta_method", item.get("method", "")) for item in client.terminal_requests]
                    self.assertEqual(len(client.terminal_requests), 4)
                    self.assertEqual(client.terminal_requests[0]["command"], "printf remote")
                finally:
                    await client.close()
                    await websocket.close()

    async def test_origin_not_in_allowlist_is_rejected(self):
        factory = FakeUpstreamContextFactory("fs")
        with patch("devin_gateway.acp_websocket.spawn_agent_process", side_effect=factory):
            async with RunningWebSocketServer(self.settings):
                with self.assertRaises((InvalidHandshake, InvalidStatus, ConnectionError)):
                    await connect(
                        self.url,
                        additional_headers={
                            "Authorization": f"Bearer {TEST_KEY}",
                            "Origin": "https://example.invalid",
                        },
                        compression=None,
                    )
                self.assertEqual(factory.contexts, [])

    def test_websocket_settings_use_independent_key_and_validate_booleans(self):
        with patch.dict(
            os.environ,
            {
                "ACP_WS_API_KEY": "x" * 32,
                "ACP_WS_REQUIRE_CLIENT_FS": "false",
                "ACP_WS_ALLOW_CLIENT_TERMINAL": "true",
            },
            clear=True,
        ):
            settings = ACPWebSocketSettings.from_env()
            self.assertEqual(settings.api_key, "x" * 32)
            self.assertFalse(settings.require_client_fs)
            self.assertTrue(settings.allow_client_terminal)
        with patch.dict(
            os.environ,
            {"ACP_WS_API_KEY": "x" * 32, "ACP_WS_REQUIRE_CLIENT_FS": "yes"},
            clear=True,
        ):
            with self.assertRaises(ValueError):
                ACPWebSocketSettings.from_env()
        with patch.dict(
            os.environ,
            {
                "ACP_WS_API_KEY": "x" * 32,
                "ACP_WS_PATH_AUTH_TOKEN": "y" * 48,
            },
            clear=True,
        ):
            settings = ACPWebSocketSettings.from_env()
            self.assertEqual(settings.path_auth_token, "y" * 48)
        for invalid_token in ("short", "x" * 32, "contains/slash" + "x" * 32, "contains space" + "x" * 32):
            with patch.dict(
                os.environ,
                {
                    "ACP_WS_API_KEY": "x" * 32,
                    "ACP_WS_PATH_AUTH_TOKEN": invalid_token,
                },
                clear=True,
            ):
                with self.assertRaises(ValueError):
                    ACPWebSocketSettings.from_env()

    def test_uvicorn_websocket_path_redaction_filter_hides_credentials_and_query(self):
        record = logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1, '%s - "WebSocket %s" [accepted]', ("127.0.0.1", "/acp/secret?api_key=secret"), None)
        self.assertTrue(_WebSocketPathRedactionFilter().filter(record))
        self.assertNotIn("secret", record.getMessage())
        self.assertIn('"WebSocket [redacted]"', record.getMessage())

    def test_workspace_path_containment_rules(self):
        roots = ("/workspace", "/shared libs/lib")
        self.assertTrue(path_within_roots("/workspace/README.md", roots))
        self.assertTrue(path_within_roots("/workspace/../shared libs/lib/a.py", roots))
        self.assertFalse(path_within_roots("/workspace2/README.md", roots))
        self.assertFalse(path_within_roots("workspace/README.md", roots))
        self.assertFalse(path_within_roots("/workspace/\x00secret", roots))
        self.assertTrue(path_within_roots("/project/file.txt", ("/",)))


if __name__ == "__main__":
    unittest.main()
