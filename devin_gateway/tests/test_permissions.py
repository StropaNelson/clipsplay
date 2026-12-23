from __future__ import annotations

import asyncio
import concurrent.futures
import os
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from acp.schema import (
    AgentMessageChunk,
    AllowedOutcome,
    DeniedOutcome,
    PermissionOption,
    RequestPermissionRequest,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
    ToolCallLocation,
    ToolCallUpdate,
)

from devin_gateway.acp_client import ACPError, DevinACPClient
from devin_gateway.config import DEFAULT_PERMISSION_MODE, Settings
from devin_gateway.permissions import classify_tool_call, decide_permission


ALLOW_ONCE = PermissionOption(
    option_id="approve-once",
    name="Allow once",
    kind="allow_once",
)
ALLOW_ALWAYS = PermissionOption(
    option_id="approve-always",
    name="Allow always",
    kind="allow_always",
)


def tool_call(
    *,
    kind: str | None,
    path: str | None = None,
    name: str | None = None,
    raw_input=None,
) -> ToolCallUpdate:
    locations = [ToolCallLocation(path=path)] if path else None
    return ToolCallUpdate(
        tool_call_id="tool-call-1",
        kind=kind,
        title=None,
        name=name,
        locations=locations,
        raw_input=raw_input,
    )


class ACPPermissionPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path("/workspaces/clipsplay").resolve()

    def decide(self, call: ToolCallUpdate, **kwargs):
        return decide_permission(
            tool_call=call,
            options=kwargs.pop("options", [ALLOW_ONCE]),
            project_root=kwargs.pop("project_root", self.root),
            **kwargs,
        )

    def test_allows_read_only_project_analysis_once_when_title_is_missing(self) -> None:
        decision = self.decide(
            tool_call(kind=None, name="read_text_file", path=str(self.root / "README.md"))
        )
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.kind, "read")
        self.assertEqual(decision.option_id, "approve-once")
        self.assertIsInstance(decision.response().outcome, AllowedOutcome)

    def test_denies_reads_outside_project_root(self) -> None:
        decision = self.decide(tool_call(kind="read", path="/etc/passwd"))
        self.assertFalse(decision.allowed)
        self.assertIsInstance(decision.response().outcome, DeniedOutcome)

    def test_denies_parent_directory_traversal_even_when_it_resolves_inside(self) -> None:
        decision = self.decide(
            tool_call(kind="read", path=str(self.root / "src" / ".." / "README.md"))
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "parent-directory traversal is not allowed")

    def test_denies_sensitive_project_files(self) -> None:
        decision = self.decide(tool_call(kind="read", path=str(self.root / ".env")))
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "filesystem access targets a protected path")

    def test_trusted_read_and_search_are_project_scoped(self) -> None:
        for kind in ("read", "search"):
            with self.subTest(kind=kind):
                decision = self.decide(
                    tool_call(kind=kind, path=str(self.root / "src")),
                    mode="trusted",
                )
                self.assertTrue(decision.allowed)

    def test_read_search_and_edit_require_explicit_project_targets(self) -> None:
        for kind, raw_input in (
            ("read", {"cwd": str(self.root)}),
            ("search", {}),
            ("edit", {"cwd": str(self.root)}),
        ):
            with self.subTest(kind=kind):
                decision = self.decide(
                    tool_call(kind=kind, raw_input=raw_input),
                    mode="trusted",
                )
                self.assertFalse(decision.allowed)

    def test_denies_symlink_escape_from_project_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "project"
            outside = Path(temporary) / "outside.txt"
            root.mkdir()
            outside.write_text("not read by this test", encoding="utf-8")
            link = root / "linked.txt"
            link.symlink_to(outside)
            decision = self.decide(
                tool_call(kind="read", path=str(link)),
                project_root=root,
            )
        self.assertFalse(decision.allowed)

    def test_file_edits_require_opt_in_and_an_in_scope_path(self) -> None:
        call = tool_call(kind="edit", path=str(self.root / "src" / "new.py"))
        self.assertFalse(self.decide(call).allowed)
        allowed = self.decide(call, allow_file_writes=True)
        self.assertTrue(allowed.allowed)
        self.assertEqual(allowed.kind, "edit")

    def test_file_edits_without_paths_or_outside_root_are_denied(self) -> None:
        missing_path = self.decide(tool_call(kind="edit"), allow_file_writes=True)
        outside = self.decide(
            tool_call(kind="edit", path="/tmp/outside.py"),
            allow_file_writes=True,
        )
        self.assertFalse(missing_path.allowed)
        self.assertFalse(outside.allowed)

    def test_delete_and_move_remain_denied_even_with_write_opt_in(self) -> None:
        for kind in ("delete", "move"):
            with self.subTest(kind=kind):
                decision = self.decide(
                    tool_call(kind=kind, path=str(self.root / "src" / "file.py")),
                    allow_file_writes=True,
                )
                self.assertFalse(decision.allowed)

    def test_trusted_mode_allows_project_mutations_but_not_gateway_changes(self) -> None:
        for kind in ("edit", "delete"):
            with self.subTest(kind=kind):
                allowed = self.decide(
                    tool_call(kind=kind, path=str(self.root / "src" / "file.py")),
                    mode="trusted",
                )
                self.assertTrue(allowed.allowed)

        moved = self.decide(
            tool_call(
                kind="move",
                raw_input={
                    "source_path": str(self.root / "src" / "old.py"),
                    "target_path": str(self.root / "src" / "new.py"),
                },
            ),
            mode="trusted",
        )
        self.assertTrue(moved.allowed)
        incomplete_move = self.decide(
            tool_call(
                kind="move",
                path=str(self.root / "src" / "old.py"),
                raw_input={"source_path": str(self.root / "src" / "old.py")},
            ),
            mode="trusted",
        )
        self.assertFalse(incomplete_move.allowed)

        protected_call = tool_call(
            kind="edit",
            path=str(self.root / "devin_gateway" / "config.py"),
        )
        for mode, extra in (
            ("trusted", {}),
            ("restricted", {"allow_file_writes": True}),
        ):
            with self.subTest(mode=mode):
                protected = self.decide(
                    protected_call,
                    mode=mode,
                    **extra,
                )
                self.assertFalse(protected.allowed)
                self.assertEqual(
                    protected.reason,
                    "gateway security files are protected from agent changes",
                )

    def test_trusted_mode_allows_create_and_overwrite_targets_in_project(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "project"
            source = root / "src"
            source.mkdir(parents=True)
            existing = source / "existing.py"
            existing.write_text("before", encoding="utf-8")
            for path in (source / "new.py", existing):
                with self.subTest(path=path.name):
                    decision = self.decide(
                        tool_call(kind="edit", path=str(path)),
                        project_root=root,
                        mode="trusted",
                    )
                    self.assertTrue(decision.allowed)

    def test_trusted_mode_still_blocks_secrets_and_symlink_escapes_for_mutations(self) -> None:
        secret = self.decide(
            tool_call(kind="edit", path=str(self.root / "secrets" / "token.json")),
            mode="trusted",
        )
        external = self.decide(
            tool_call(kind="delete", path="/etc/passwd"),
            mode="trusted",
        )
        self.assertFalse(secret.allowed)
        self.assertFalse(external.allowed)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "project"
            outside = Path(temporary) / "outside.txt"
            root.mkdir()
            outside.write_text("test data", encoding="utf-8")
            link = root / "linked.txt"
            link.symlink_to(outside)
            escaped = self.decide(
                tool_call(kind="edit", path=str(link)),
                project_root=root,
                mode="trusted",
            )
        self.assertFalse(escaped.allowed)

    def test_command_requires_an_exact_allowlist_entry(self) -> None:
        call = tool_call(
            kind="execute",
            raw_input={"command": "git status --short"},
        )
        allowed = self.decide(call, allowed_commands=(("git", "status", "--short"),))
        denied = self.decide(call)
        self.assertTrue(allowed.allowed)
        self.assertFalse(denied.allowed)

    def test_command_allowlist_does_not_allow_shell_composition(self) -> None:
        call = tool_call(
            kind="execute",
            raw_input={"command": "git status --short && cat /etc/passwd"},
        )
        decision = self.decide(
            call,
            allowed_commands=(("git", "status", "--short"),),
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "shell operators and expansions are not allowed")

    def test_command_policy_never_allows_shell_interpreters(self) -> None:
        call = tool_call(
            kind="execute",
            raw_input={"command": "bash -c git status"},
        )
        decision = self.decide(
            call,
            allowed_commands=(("bash", "-c", "git status"),),
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(
            decision.reason,
            "shell interpreters are not allowed by the command policy",
        )

    def test_command_must_stay_inside_project(self) -> None:
        call = tool_call(
            kind="execute",
            raw_input={"command": "git status --short", "cwd": "/tmp"},
        )
        decision = self.decide(
            call,
            allowed_commands=(("git", "status", "--short"),),
        )
        self.assertFalse(decision.allowed)

    def test_trusted_mode_allows_development_commands_without_manual_allowlist(self) -> None:
        for command in (
            "pytest -q tests",
            "python scripts/generate.py",
            "python -m pip install -r requirements.txt",
            "npm install",
        ):
            with self.subTest(command=command):
                decision = self.decide(
                    tool_call(kind="execute", raw_input={"command": command, "cwd": str(self.root)}),
                    mode="trusted",
                )
                self.assertTrue(decision.allowed)

    def test_trusted_mode_accepts_acp_argv_command_payload(self) -> None:
        for raw_input in (
            {"argv": ["python", "-m", "pytest", "-q"]},
            {"command": ["python", "-m", "pytest", "-q"]},
        ):
            with self.subTest(raw_input=raw_input):
                decision = self.decide(
                    tool_call(kind="execute", raw_input=raw_input),
                    mode="trusted",
                )
                self.assertTrue(decision.allowed)

    def test_trusted_mode_denies_non_allowlisted_executables(self) -> None:
        for command in ("curl https://example.com", "rm -rf src"):
            with self.subTest(command=command):
                decision = self.decide(
                    tool_call(kind="execute", raw_input={"command": command}),
                    mode="trusted",
                )
                self.assertFalse(decision.allowed)
                self.assertEqual(
                    decision.reason,
                    "executable is not in the trusted development-tool allowlist",
                )

    def test_trusted_commands_cannot_escape_or_read_credentials(self) -> None:
        for command in (
            "pytest ../../outside",
            "python -c open('/home/codespace/.config/token')",
            "pytest tests && cat /etc/passwd",
        ):
            with self.subTest(command=command):
                decision = self.decide(
                    tool_call(kind="execute", raw_input={"command": command}),
                    mode="trusted",
                )
                self.assertFalse(decision.allowed)

    def test_trusted_mode_allows_public_https_fetch_only(self) -> None:
        public_dns = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ]
        call = tool_call(
            kind="fetch",
            raw_input={"url": "https://example.com/guide"},
        )
        with patch("devin_gateway.permissions.socket.getaddrinfo", return_value=public_dns):
            decision = self.decide(call, mode="trusted")
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.kind, "fetch")

        with patch("devin_gateway.permissions.socket.getaddrinfo", return_value=public_dns):
            restricted = self.decide(call, mode="restricted")
        self.assertFalse(restricted.allowed)
        self.assertEqual(restricted.reason, "remote fetch requires trusted mode")

    def test_fetch_rejects_non_https_internal_and_credential_urls(self) -> None:
        for url, resolver_result, reason in (
            (
                "http://example.com/docs",
                None,
                "fetch requires a public HTTPS URL without embedded credentials",
            ),
            (
                "https://127.0.0.1/docs",
                None,
                "fetch URL resolves to a non-public network address",
            ),
            (
                "https://example.com/docs?access_token=secret",
                None,
                "fetch URL contains a credential-like query parameter",
            ),
            (
                "https://service.internal/docs",
                None,
                "fetch URL targets a local or internal host",
            ),
        ):
            with self.subTest(url=url):
                with patch(
                    "devin_gateway.permissions.socket.getaddrinfo",
                    return_value=resolver_result or [],
                ) as resolver:
                    decision = self.decide(
                        tool_call(kind="fetch", raw_input={"url": url}),
                        mode="trusted",
                    )
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.reason, reason)
                resolver.assert_not_called()

    def test_fetch_rejects_dns_results_that_include_private_addresses(self) -> None:
        mixed_addresses = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443)),
        ]
        with patch(
            "devin_gateway.permissions.socket.getaddrinfo",
            return_value=mixed_addresses,
        ):
            decision = self.decide(
                tool_call(kind="fetch", raw_input={"url": "https://example.com/"}),
                mode="trusted",
            )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "fetch URL resolves to a non-public network address")

    def test_trusted_acp_fetch_request_uses_real_protocol_objects(self) -> None:
        client = DevinACPClient(
            model="swe-2-1-medium",
            cwd=self.root,
            permission_mode="trusted",
        )
        public_dns = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ]
        start = ToolCallStart(
            tool_call_id="fetch-tool",
            title="Fetching public documentation",
            kind="fetch",
            raw_input={"url": "https://example.com/docs"},
        )
        request = RequestPermissionRequest(
            session_id="fetch-session",
            tool_call=ToolCallUpdate(tool_call_id="fetch-tool"),
            options=[ALLOW_ONCE],
        )
        with patch("devin_gateway.permissions.socket.getaddrinfo", return_value=public_dns):
            asyncio.run(client.session_update("fetch-session", start))
            response = asyncio.run(
                client.request_permission(
                    request.session_id,
                    request.tool_call,
                    request.options,
                )
            )
        self.assertIsInstance(response.outcome, AllowedOutcome)
        self.assertEqual(response.outcome.option_id, "approve-once")

    def test_fetch_dns_timeout_fails_closed(self) -> None:
        client = DevinACPClient(
            model="swe-2-1-medium",
            cwd=self.root,
            permission_mode="trusted",
        )
        request = RequestPermissionRequest(
            session_id="fetch-session",
            tool_call=ToolCallUpdate(
                tool_call_id="fetch-timeout",
                kind="fetch",
                raw_input={"url": "https://example.com/docs"},
            ),
            options=[ALLOW_ONCE],
        )
        with patch(
            "devin_gateway.acp_client.asyncio.to_thread",
            new=AsyncMock(side_effect=TimeoutError),
        ):
            response = asyncio.run(
                client.request_permission(
                    request.session_id,
                    request.tool_call,
                    request.options,
                )
            )
        self.assertIsInstance(response.outcome, DeniedOutcome)

    def test_only_allow_once_options_can_be_selected(self) -> None:
        decision = self.decide(
            tool_call(kind="search", path=str(self.root)),
            options=[ALLOW_ALWAYS],
        )
        self.assertFalse(decision.allowed)
        self.assertIn("allow-once", decision.reason)

    def test_trusted_mode_still_never_selects_allow_always(self) -> None:
        decision = self.decide(
            tool_call(kind="search", path=str(self.root / "src")),
            mode="trusted",
            options=[ALLOW_ALWAYS],
        )
        self.assertFalse(decision.allowed)
        self.assertIsInstance(decision.response().outcome, DeniedOutcome)

    def test_unknown_operations_are_denied(self) -> None:
        decision = self.decide(tool_call(kind="other", name="custom_action"))
        self.assertFalse(decision.allowed)

    def test_acp_update_content_and_command_fields_identify_missing_kinds(self) -> None:
        terminal_call = ToolCallUpdate(
            tool_call_id="terminal-call",
            kind=None,
            title=None,
            name=None,
            content=[{"type": "terminal", "terminalId": "terminal-1"}],
            raw_input={"command": "pytest -q"},
        )
        diff_call = ToolCallUpdate(
            tool_call_id="diff-call",
            kind=None,
            title=None,
            name=None,
            content=[
                {
                    "type": "diff",
                    "path": str(self.root / "README.md"),
                    "oldText": "",
                    "newText": "content",
                }
            ],
        )
        self.assertEqual(classify_tool_call(terminal_call), "execute")
        self.assertEqual(classify_tool_call(diff_call), "edit")
        self.assertEqual(classify_tool_call(tool_call(kind=None, name="fetch_url")), "fetch")
        self.assertEqual(
            classify_tool_call(
                ToolCallUpdate(
                    tool_call_id="fetch-title",
                    kind=None,
                    title="Fetching documentation",
                )
            ),
            "fetch",
        )

    def test_protocol_unknown_kind_uses_title_and_location_metadata(self) -> None:
        acp_call = ToolCallUpdate.model_validate(
            {
                "toolCallId": "unknown-kind-call",
                "kind": "unknown",
                "title": "Reading README",
                "locations": [{"path": str(self.root / "README.md")}],
            }
        )
        self.assertIsNone(acp_call.kind)
        decision = self.decide(acp_call, mode="trusted")
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.kind, "read")

    def test_session_update_cache_recovers_missing_permission_metadata(self) -> None:
        client = DevinACPClient(
            model="swe-2-1-medium",
            cwd=self.root,
            permission_mode="trusted",
        )
        asyncio.run(
            client.session_update(
                "acp-session",
                tool_call(
                    kind="read",
                    name="read_text_file",
                    path=str(self.root / "README.md"),
                ),
            )
        )
        sparse_call = ToolCallUpdate(
            tool_call_id="tool-call-1",
            kind=None,
            title=None,
            name=None,
        )
        response = asyncio.run(
            client.request_permission("acp-session", sparse_call, [ALLOW_ONCE])
        )
        self.assertIsInstance(response.outcome, AllowedOutcome)
        self.assertEqual(response.outcome.option_id, "approve-once")

    def test_tool_call_start_metadata_is_correlated_with_permission_request(self) -> None:
        client = DevinACPClient(
            model="swe-2-1-medium",
            cwd=self.root,
            permission_mode="trusted",
        )
        start = ToolCallStart(
            tool_call_id="tool-call-start",
            title="Reading README",
            name="read_text_file",
            raw_input={
                "path": str(self.root / "README.md"),
                "contents": "do-not-log-this-file-content",
            },
        )
        progress = ToolCallProgress(
            tool_call_id="tool-call-start",
            status="in_progress",
        )
        permission = RequestPermissionRequest(
            session_id="acp-session",
            tool_call=ToolCallUpdate(tool_call_id="tool-call-start"),
            options=[ALLOW_ONCE],
        )
        with self.assertLogs("devin_gateway.acp", level="INFO") as captured:
            asyncio.run(client.session_update("acp-session", start))
            asyncio.run(client.session_update("acp-session", progress))
            response = asyncio.run(
                client.request_permission(
                    permission.session_id,
                    permission.tool_call,
                    permission.options,
                )
            )
        diagnostic_log = "\n".join(captured.output)
        self.assertIn("ToolCallStart", diagnostic_log)
        self.assertIn('"raw_input_fields": ["contents", "path"]', diagnostic_log)
        self.assertIn('"correlated": true', diagnostic_log)
        self.assertIn(
            "ACP permission decision=allow_once mode=trusted session=acp-session kind=read tool=read",
            diagnostic_log,
        )
        self.assertNotIn("do-not-log-this-file-content", diagnostic_log)

        self.assertIsInstance(response.outcome, AllowedOutcome)
        self.assertEqual(response.outcome.option_id, "approve-once")

    def test_trusted_callback_recognizes_operations_from_real_tool_call_starts(self) -> None:
        client = DevinACPClient(
            model="swe-2-1-medium",
            cwd=self.root,
            permission_mode="trusted",
        )
        operations = (
            ("Reading README", "read_text_file", {"path": str(self.root / "README.md")}, "read"),
            ("Searching source", "search_files", {"path": str(self.root / "src")}, "search"),
            ("Creating file", None, {"path": str(self.root / "src" / "new.py")}, "edit"),
            ("Writing file", "write_text_file", {"path": str(self.root / "src" / "existing.py")}, "edit"),
            ("Deleting file", "delete_file", {"path": str(self.root / "src" / "old.py")}, "delete"),
            (
                "Moving file",
                "move_file",
                {
                    "source_path": str(self.root / "src" / "old.py"),
                    "target_path": str(self.root / "src" / "new.py"),
                },
                "move",
            ),
            (
                "Running tests",
                "run_command",
                {"command": "pytest -q", "cwd": str(self.root)},
                "execute",
            ),
        )
        with self.assertLogs("devin_gateway.acp", level="INFO") as captured:
            for index, (title, name, raw_input, expected_kind) in enumerate(operations):
                tool_call_id = f"trusted-tool-{index}"
                asyncio.run(
                    client.session_update(
                        "trusted-session",
                        ToolCallStart(
                            tool_call_id=tool_call_id,
                            title=title,
                            name=name,
                            raw_input=raw_input,
                        ),
                    )
                )
                asyncio.run(
                    client.session_update(
                        "trusted-session",
                        ToolCallProgress(
                            tool_call_id=tool_call_id,
                            status="in_progress",
                        ),
                    )
                )
                request = RequestPermissionRequest(
                    session_id="trusted-session",
                    tool_call=ToolCallUpdate(tool_call_id=tool_call_id),
                    options=[ALLOW_ONCE],
                )
                response = asyncio.run(
                    client.request_permission(
                        request.session_id,
                        request.tool_call,
                        request.options,
                    )
                )
                with self.subTest(operation=expected_kind, title=title):
                    self.assertIsInstance(response.outcome, AllowedOutcome)

            unknown_id = "trusted-unknown-tool"
            asyncio.run(
                client.session_update(
                    "trusted-session",
                    ToolCallStart(
                        tool_call_id=unknown_id,
                        title="Performing an unknown operation",
                        name="custom_action",
                    ),
                )
            )
            unknown_response = asyncio.run(
                client.request_permission(
                    "trusted-session",
                    ToolCallUpdate(tool_call_id=unknown_id),
                    [ALLOW_ONCE],
                )
            )
            self.assertIsInstance(unknown_response.outcome, DeniedOutcome)

        diagnostic_log = "\n".join(captured.output)
        for _, _, _, expected_kind in operations:
            with self.subTest(expected_kind=expected_kind):
                self.assertIn(f"kind={expected_kind}", diagnostic_log)

    def test_unexpected_subprocess_exit_logs_code_and_redacted_stderr(self) -> None:
        client = DevinACPClient(model="swe-2-1-medium", cwd=self.root)

        async def monitor_child() -> None:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('DEVIN_API_KEY=secret-value "
                "AWS_ACCESS_KEY_ID=aws-key-value'); sys.exit(23)",
                stderr=asyncio.subprocess.PIPE,
                env={},
            )
            client._process = process
            client._stderr_task = asyncio.create_task(
                client._capture_stderr(process.stderr)
            )
            await client._monitor_process()

        with self.assertLogs("devin_gateway.acp", level="WARNING") as captured:
            asyncio.run(monitor_child())
        process_log = "\n".join(captured.output)
        self.assertIn("exit_code=23", process_log)
        self.assertIn("DEVIN_API_KEY=[REDACTED]", process_log)
        self.assertIn("AWS_ACCESS_KEY_ID=[REDACTED]", process_log)
        self.assertNotIn("secret-value", process_log)
        self.assertNotIn("aws-key-value", process_log)

    def test_acp_callback_returns_protocol_allow_once_response(self) -> None:
        client = DevinACPClient(model="swe-2-1-medium", cwd=self.root)
        response = asyncio.run(
            client.request_permission(
                "natural-scar",
                tool_call(kind="search", path=str(self.root), name="rg"),
                [ALLOW_ONCE, ALLOW_ALWAYS],
            )
        )
        self.assertIsInstance(response.outcome, AllowedOutcome)
        self.assertEqual(response.outcome.option_id, "approve-once")

    def test_agent_environment_excludes_gateway_and_devin_keys(self) -> None:
        with patch(
            "devin_gateway.acp_client.default_environment",
            return_value={
                "PATH": "/usr/bin",
                "GATEWAY_API_KEY": "gateway-secret",
                "DEVIN_API_KEY": "devin-secret",
                "GITHUB_TOKEN": "codespaces-secret",
                "AWS_ACCESS_KEY_ID": "aws-access-key",
                "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
            },
        ):
            env = DevinACPClient._agent_environment()
        self.assertEqual(
            env,
            {
                "PATH": "/usr/bin",
                "GATEWAY_API_KEY": "",
                "DEVIN_API_KEY": "",
                "GITHUB_TOKEN": "",
                "AWS_ACCESS_KEY_ID": "",
                "SSH_AUTH_SOCK": "",
            },
        )
        self.assertNotIn("gateway-secret", repr(env))
        self.assertNotIn("devin-secret", repr(env))

    def test_prompt_logs_acp_event_type_summary_without_sensitive_arguments(self) -> None:
        client = DevinACPClient(model="swe-2-1-medium", cwd=self.root)
        client._started = True
        client._sessions.add("acp-public")
        client._locks["acp-public"] = threading.Lock()
        client._session_map = {"acp-public": "acp-real"}
        client._process = SimpleNamespace(returncode=None)

        private_path = "/private/PRIVATE-ACP-PATH-7400.txt"
        private_contents = "PRIVATE-ACP-CONTENTS-7401"
        private_title = "PRIVATE-ACP-TITLE-7402"
        private_answer = "PRIVATE-ACP-ANSWER-7403"

        async def fake_acp_prompt() -> None:
            await client.session_update(
                "acp-real",
                ToolCallStart(
                    tool_call_id="private-tool-call-7404",
                    title=private_title,
                    name="write_text_file",
                    kind="edit",
                    raw_input={
                        "path": private_path,
                        "contents": private_contents,
                    },
                ),
            )
            await client.session_update(
                "acp-real",
                AgentMessageChunk(content=TextContentBlock(text=private_answer)),
            )

        client._connection = SimpleNamespace(
            _disconnected=False,
            prompt=lambda **kwargs: fake_acp_prompt(),
        )

        def submit(coroutine):
            future = concurrent.futures.Future()
            try:
                result = asyncio.run(coroutine)
            except Exception as exc:
                future.set_exception(exc)
            else:
                future.set_result(result)
            return future

        client._submit = submit
        with self.assertLogs("devin_gateway.acp", level="INFO") as captured:
            answer = client.prompt("acp-public", "PRIVATE-PROMPT-7405")

        self.assertEqual(answer, private_answer)
        diagnostic_log = "\n".join(captured.output)
        self.assertIn("ACP session events", diagnostic_log)
        self.assertIn('"tool_call": 1', diagnostic_log)
        self.assertIn('"agent_message_chunk": 1', diagnostic_log)
        self.assertIn("write_text_file", diagnostic_log)
        self.assertNotIn(private_path, diagnostic_log)
        self.assertNotIn(private_contents, diagnostic_log)
        self.assertNotIn(private_title, diagnostic_log)
        self.assertNotIn(private_answer, diagnostic_log)
        self.assertNotIn("private-tool-call-7404", diagnostic_log)
        self.assertNotIn("PRIVATE-PROMPT-7405", diagnostic_log)

    def test_prompt_reports_acp_process_exit_and_interrupted_connection(self) -> None:
        for reason, process, connection in (
            (
                "process exit",
                SimpleNamespace(returncode=17),
                SimpleNamespace(_disconnected=False),
            ),
            (
                "connection interruption",
                SimpleNamespace(returncode=None),
                SimpleNamespace(_disconnected=True),
            ),
        ):
            with self.subTest(reason=reason):
                client = DevinACPClient(model="swe-2-1-medium", cwd=self.root)
                client._started = True
                client._sessions.add("acp-public")
                client._locks["acp-public"] = threading.Lock()
                client._session_map = {"acp-public": "acp-real"}
                client._process = process
                client._connection = SimpleNamespace(
                    _disconnected=connection._disconnected,
                    prompt=AsyncMock(),
                )

                def submit(coroutine):
                    coroutine.close()
                    return concurrent.futures.Future()

                client._submit = submit
                with self.assertRaises(ACPError):
                    client.prompt("acp-public", "test")

    def test_prompt_timeout_cancels_pending_acp_request(self) -> None:
        client = DevinACPClient(
            model="swe-2-1-medium",
            cwd=self.root,
            request_timeout_seconds=1,
        )
        client._request_timeout_seconds = 0
        client._started = True
        client._sessions.add("acp-public")
        client._locks["acp-public"] = threading.Lock()
        client._session_map = {"acp-public": "acp-real"}
        client._process = SimpleNamespace(returncode=None)
        client._connection = SimpleNamespace(
            _disconnected=False,
            prompt=AsyncMock(),
        )
        pending = concurrent.futures.Future()

        def submit(coroutine):
            coroutine.close()
            return pending

        client._submit = submit
        with self.assertRaisesRegex(ACPError, "prompt timed out"):
            client.prompt("acp-public", "slow request")
        self.assertTrue(pending.cancelled())

    def test_subprocess_broken_pipe_is_returned_as_controlled_acp_error(self) -> None:
        client = DevinACPClient(model="swe-2-1-medium", cwd=self.root)
        client._started = True
        client._sessions.add("acp-public")
        client._locks["acp-public"] = threading.Lock()
        client._session_map = {"acp-public": "acp-real"}
        client._process = SimpleNamespace(returncode=None)
        client._connection = SimpleNamespace(
            _disconnected=False,
            prompt=AsyncMock(side_effect=BrokenPipeError("pipe closed")),
        )

        def submit(coroutine):
            future = concurrent.futures.Future()
            try:
                asyncio.run(coroutine)
            except Exception as exc:
                future.set_exception(exc)
            else:
                future.set_result(None)
            return future

        client._submit = submit
        with self.assertRaisesRegex(ACPError, "BrokenPipeError"):
            client.prompt("acp-public", "request after subprocess exit")


class PermissionSettingsTests(unittest.TestCase):
    def test_permission_mode_defaults_to_restricted(self) -> None:
        with patch.dict(
            os.environ,
            {"GATEWAY_API_KEY": "gateway-test-key-1234567890123456"},
            clear=True,
        ):
            settings = Settings.from_env()
        self.assertEqual(settings.acp_permission_mode, DEFAULT_PERMISSION_MODE)
        self.assertEqual(DEFAULT_PERMISSION_MODE, "restricted")

    def test_permission_mode_accepts_trusted_and_rejects_unknown_values(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GATEWAY_API_KEY": "gateway-test-key-1234567890123456",
                "DEVIN_ACP_PERMISSION_MODE": "trusted",
            },
            clear=True,
        ):
            settings = Settings.from_env()
        self.assertEqual(settings.acp_permission_mode, "trusted")

        with patch.dict(
            os.environ,
            {
                "GATEWAY_API_KEY": "gateway-test-key-1234567890123456",
                "DEVIN_ACP_PERMISSION_MODE": "unrestricted",
            },
            clear=True,
        ):
            with self.assertRaisesRegex(ValueError, "must be 'restricted' or 'trusted'"):
                Settings.from_env()

    def test_trusted_mode_rejects_project_roots_outside_clipsplay(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GATEWAY_API_KEY": "gateway-test-key-1234567890123456",
                "DEVIN_ACP_PERMISSION_MODE": "trusted",
                "DEVIN_PROJECT_ROOT": "/tmp",
            },
            clear=True,
        ):
            with self.assertRaisesRegex(
                ValueError,
                "trusted mode is restricted to /workspaces/clipsplay",
            ):
                Settings.from_env()

    def test_environment_parses_write_gate_and_exact_command_allowlist(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GATEWAY_API_KEY": "gateway-test-key-1234567890123456",
                "DEVIN_ACP_ALLOW_FILE_WRITES": "true",
                "DEVIN_ACP_ALLOWED_COMMANDS": '["git status --short", "rg --files"]',
            },
            clear=True,
        ):
            settings = Settings.from_env()
        self.assertTrue(settings.acp_allow_file_writes)
        self.assertEqual(
            settings.acp_allowed_commands,
            (("git", "status", "--short"), ("rg", "--files")),
        )

    def test_environment_rejects_shell_operators_in_allowlist(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GATEWAY_API_KEY": "gateway-test-key-1234567890123456",
                "DEVIN_ACP_ALLOWED_COMMANDS": '["git status && cat /etc/passwd"]',
            },
            clear=True,
        ):
            with self.assertRaisesRegex(ValueError, "must not contain shell operators"):
                Settings.from_env()

    def test_environment_rejects_shell_interpreters_in_allowlist(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GATEWAY_API_KEY": "gateway-test-key-1234567890123456",
                "DEVIN_ACP_ALLOWED_COMMANDS": '["bash -c git status"]',
            },
            clear=True,
        ):
            with self.assertRaisesRegex(ValueError, "Shell interpreters cannot"):
                Settings.from_env()

    def test_environment_rejects_invalid_write_gate_value(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GATEWAY_API_KEY": "gateway-test-key-1234567890123456",
                "DEVIN_ACP_ALLOW_FILE_WRITES": "sometimes",
            },
            clear=True,
        ):
            with self.assertRaisesRegex(ValueError, "must be 'true' or 'false'"):
                Settings.from_env()

    def test_request_timeout_is_configurable_and_bounded(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GATEWAY_API_KEY": "gateway-test-key-1234567890123456",
                "DEVIN_ACP_REQUEST_TIMEOUT": "120",
            },
            clear=True,
        ):
            settings = Settings.from_env()
        self.assertEqual(settings.acp_request_timeout_seconds, 120)

        with patch.dict(
            os.environ,
            {
                "GATEWAY_API_KEY": "gateway-test-key-1234567890123456",
                "DEVIN_ACP_REQUEST_TIMEOUT": "0",
            },
            clear=True,
        ):
            with self.assertRaisesRegex(ValueError, "between 1 and 86400"):
                Settings.from_env()


if __name__ == "__main__":
    unittest.main()
