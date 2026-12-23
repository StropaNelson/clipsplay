from __future__ import annotations

import json
import os
import socket
import struct
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from devin_gateway.acp_client import ACPError
from devin_gateway.config import DEFAULT_MODEL, Settings
from devin_gateway.server import create_handler, serve


GATEWAY_KEY = "gateway-test-key-1234567890123456"


class FakeACPClient:
    def __init__(self) -> None:
        self.sessions: set[str] = set()
        self.prompts: list[tuple[str, str]] = []
        self.next_session_id = "acp-test-session"
        self.prompt_error: Exception | None = None

    def create_session(self) -> str:
        self.sessions.add(self.next_session_id)
        return self.next_session_id

    def has_session(self, session_id: str) -> bool:
        return session_id in self.sessions

    def prompt(self, session_id: str, text: str, emit=None) -> str:
        self.prompts.append((session_id, text))
        if self.prompt_error:
            raise self.prompt_error
        if emit:
            emit("Local ")
            emit("ACP answer")
        return "Local ACP answer"


class ACPGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = Settings(
            gateway_api_key=GATEWAY_KEY,
            host="127.0.0.1",
            port=0,
            model=DEFAULT_MODEL,
            project_root=Path.cwd(),
        )
        self.client = FakeACPClient()
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            create_handler(self.settings, self.client),
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.connection = HTTPConnection("127.0.0.1", self.server.server_port)

    def tearDown(self) -> None:
        self.connection.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        key: str | None = GATEWAY_KEY,
        extra_headers: dict | None = None,
    ) -> tuple[int, dict]:
        headers = dict(extra_headers or {})
        if key is not None:
            headers["Authorization"] = f"Bearer {key}"
        payload = json.dumps(body) if body is not None else None
        if payload is not None:
            headers["Content-Type"] = "application/json"
        self.connection.request(method, path, body=payload, headers=headers)
        response = self.connection.getresponse()
        return response.status, json.loads(response.read())

    def _stream_request(self, body: dict) -> tuple[int, str, str]:
        self.connection.request(
            "POST",
            "/v1/chat/completions",
            body=json.dumps(body),
            headers={
                "Authorization": f"Bearer {GATEWAY_KEY}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
            },
        )
        response = self.connection.getresponse()
        return (
            response.status,
            response.getheader("Content-Type", ""),
            response.read().decode("utf-8"),
        )

    def _logged_summary(self, captured, marker: str) -> dict:
        for line in captured.output:
            if marker in line and " summary=" in line:
                return json.loads(line.split(" summary=", 1)[1])
        self.fail(f"No diagnostic summary containing {marker!r} was logged")

    def test_gateway_requires_its_own_bearer_key(self) -> None:
        status, response = self._request("GET", "/v1/models", key=None)
        self.assertEqual(status, 401)
        self.assertEqual(response["error"]["type"], "authentication_error")

    def test_non_streaming_request_uses_local_acp_session(self) -> None:
        status, response = self._request(
            "POST",
            "/v1/chat/completions",
            {
                "model": "devin",
                "messages": [
                    {"role": "system", "content": "Use local tools"},
                    {"role": "user", "content": "Explain the project"},
                ],
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(response["session_id"], "acp-test-session")
        self.assertEqual(
            self.client.prompts,
            [
                (
                    "acp-test-session",
                    "System:\nUse local tools\n\nUser:\nExplain the project",
                )
            ],
        )
        self.assertIn("ACP session ID: acp-test-session", response["choices"][0]["message"]["content"])
        self.assertNotIn("tool_calls", response["choices"][0]["message"])

    def test_chat_only_request_logs_absent_tool_capabilities_without_message_content(self) -> None:
        private_message = "PRIVATE-CHAT-ONLY-MESSAGE-7000"
        with self.assertLogs("devin_gateway", level="INFO") as captured:
            status, response = self._request(
                "POST",
                "/v1/chat/completions",
                {
                    "model": "devin",
                    "messages": [
                        {"role": "system", "content": "PRIVATE-SYSTEM-MESSAGE-7001"},
                        {"role": "user", "content": private_message},
                    ],
                },
                extra_headers={
                    "User-Agent": "SyntheticClient/1.2 (PRIVATE-DEVICE-COMMENT-7002)"
                },
            )

        self.assertEqual(status, 200)
        capabilities = self._logged_summary(captured, "OpenAI chat completion capabilities")
        transformation = self._logged_summary(captured, "OpenAI to ACP transformation")
        self.assertFalse(capabilities["stream"]["present"])
        self.assertFalse(capabilities["tools"]["present"])
        self.assertFalse(capabilities["tool_choice"]["present"])
        self.assertEqual(capabilities["messages"]["tool_role_messages"], 0)
        self.assertEqual(capabilities["messages"]["roles"], {"system": 1, "user": 1})
        self.assertEqual(
            capabilities["client"]["user_agent_products"],
            ["SyntheticClient/1.2"],
        )
        self.assertEqual(capabilities["gateway_disposition"]["tools"], "absent")
        self.assertFalse(transformation["tools_forwarded"])
        self.assertFalse(transformation["response_tool_calls_supported"])
        self.assertNotIn("tool_calls", response["choices"][0]["message"])
        diagnostic_log = "\n".join(captured.output)
        self.assertNotIn(private_message, diagnostic_log)
        self.assertNotIn("PRIVATE-SYSTEM-MESSAGE-7001", diagnostic_log)
        self.assertNotIn("PRIVATE-DEVICE-COMMENT-7002", diagnostic_log)

    def test_tools_are_logged_safely_dropped_from_acp_prompt_and_not_invented(self) -> None:
        private_message = "PRIVATE-TOOLS-USER-MESSAGE-7100"
        private_description = "PRIVATE-TOOLS-DESCRIPTION-7101"
        private_default = "PRIVATE-TOOLS-DEFAULT-7102"
        private_enum = "PRIVATE-TOOLS-ENUM-7103"
        body = {
            "model": "devin",
            "stream": False,
            "messages": [{"role": "user", "content": private_message}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "synthetic_diagnostic_tool",
                        "description": private_description,
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string"},
                                "contents": {
                                    "type": "string",
                                    "default": private_default,
                                },
                                "mode": {"type": "string", "enum": [private_enum]},
                            },
                            "required": ["path", "contents"],
                        },
                    },
                }
            ],
            "tool_choice": {
                "type": "function",
                "function": {"name": "synthetic_diagnostic_tool"},
            },
        }

        with self.assertLogs("devin_gateway", level="INFO") as captured:
            status, response = self._request("POST", "/v1/chat/completions", body)

        self.assertEqual(status, 200)
        capabilities = self._logged_summary(captured, "OpenAI chat completion capabilities")
        transformation = self._logged_summary(captured, "OpenAI to ACP transformation")
        self.assertEqual(capabilities["stream"]["value"], False)
        self.assertEqual(capabilities["tools"]["count"], 1)
        self.assertEqual(capabilities["tools"]["names"], ["synthetic_diagnostic_tool"])
        self.assertEqual(capabilities["tool_choice"]["function_name"], "synthetic_diagnostic_tool")
        properties = capabilities["tools"]["items"][0]["parameters"]["properties"]
        self.assertEqual([item["name"] for item in properties], ["contents", "mode", "path"])
        self.assertEqual(capabilities["gateway_disposition"]["tools"], "present_not_forwarded")
        self.assertEqual(
            capabilities["gateway_disposition"]["tool_choice"],
            "present_not_forwarded",
        )
        self.assertFalse(transformation["tools_forwarded"])
        self.assertFalse(transformation["tool_choice_forwarded"])
        self.assertFalse(transformation["response_tool_calls_supported"])
        self.assertEqual(transformation["dropped_capabilities"], ["tools", "tool_choice"])

        self.assertEqual(self.client.prompts, [("acp-test-session", f"User:\n{private_message}")])
        message = response["choices"][0]["message"]
        self.assertIn("content", message)
        self.assertNotIn("tool_calls", message)

        diagnostic_log = "\n".join(captured.output)
        self.assertIn("synthetic_diagnostic_tool", diagnostic_log)
        self.assertNotIn(private_message, diagnostic_log)
        self.assertNotIn(private_description, diagnostic_log)
        self.assertNotIn(private_default, diagnostic_log)
        self.assertNotIn(private_enum, diagnostic_log)
        self.assertNotIn(GATEWAY_KEY, diagnostic_log)

    def test_tool_role_messages_are_counted_but_currently_rejected_before_acp(self) -> None:
        private_tool_result = "PRIVATE-TOOL-RESULT-7200"
        body = {
            "model": "devin",
            "messages": [
                {"role": "user", "content": "PRIVATE-TOOL-USER-7201"},
                {
                    "role": "tool",
                    "tool_call_id": "call-private-7202",
                    "content": private_tool_result,
                },
            ],
        }

        with self.assertLogs("devin_gateway", level="INFO") as captured:
            status, response = self._request("POST", "/v1/chat/completions", body)

        self.assertEqual(status, 400)
        self.assertEqual(response["error"]["type"], "invalid_request_error")
        self.assertEqual(self.client.prompts, [])
        capabilities = self._logged_summary(captured, "OpenAI chat completion capabilities")
        self.assertEqual(capabilities["messages"]["tool_role_messages"], 1)
        self.assertEqual(capabilities["messages"]["tool_results_with_ids"], 1)
        self.assertEqual(
            capabilities["gateway_disposition"]["tool_role_messages"],
            "present_rejected_before_acp",
        )
        diagnostic_log = "\n".join(captured.output)
        self.assertNotIn(private_tool_result, diagnostic_log)
        self.assertNotIn("PRIVATE-TOOL-USER-7201", diagnostic_log)
        self.assertNotIn("call-private-7202", diagnostic_log)

    def test_null_content_assistant_tool_calls_are_counted_and_rejected(self) -> None:
        private_arguments = '{"path":"PRIVATE-PATH-7250","contents":"PRIVATE-CONTENTS-7251"}'
        body = {
            "model": "devin",
            "messages": [
                {"role": "user", "content": "PRIVATE-NULL-USER-7252"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-private-7253",
                            "type": "function",
                            "function": {
                                "name": "synthetic_history_tool",
                                "arguments": private_arguments,
                            },
                        }
                    ],
                },
                {"role": "user", "content": "PRIVATE-NULL-CONTINUE-7254"},
            ],
        }

        with self.assertLogs("devin_gateway", level="INFO") as captured:
            status, response = self._request("POST", "/v1/chat/completions", body)

        self.assertEqual(status, 400)
        self.assertEqual(response["error"]["type"], "invalid_request_error")
        self.assertEqual(self.client.prompts, [])
        capabilities = self._logged_summary(captured, "OpenAI chat completion capabilities")
        self.assertEqual(capabilities["messages"]["assistant_tool_calls"], 1)
        self.assertEqual(
            capabilities["gateway_disposition"]["assistant_tool_calls"],
            "present_rejected_before_acp",
        )
        diagnostic_log = "\n".join(captured.output)
        self.assertIn("synthetic_history_tool", diagnostic_log)
        self.assertNotIn(private_arguments, diagnostic_log)
        self.assertNotIn("PRIVATE-PATH-7250", diagnostic_log)
        self.assertNotIn("PRIVATE-CONTENTS-7251", diagnostic_log)
        self.assertNotIn("PRIVATE-NULL-USER-7252", diagnostic_log)
        self.assertNotIn("PRIVATE-NULL-CONTINUE-7254", diagnostic_log)
        self.assertNotIn("call-private-7253", diagnostic_log)

    def test_prior_assistant_tool_calls_are_detected_dropped_and_never_echoed(self) -> None:
        private_arguments = '{"path":"PRIVATE-PATH-7300","contents":"PRIVATE-CONTENTS-7301"}'
        body = {
            "model": "devin",
            "messages": [
                {"role": "user", "content": "PRIVATE-FIRST-USER-7302"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-private-7303",
                            "type": "function",
                            "function": {
                                "name": "synthetic_history_tool",
                                "arguments": private_arguments,
                            },
                        }
                    ],
                },
                {"role": "user", "content": "PRIVATE-SECOND-USER-7304"},
            ],
        }

        with self.assertLogs("devin_gateway", level="INFO") as captured:
            status, response = self._request("POST", "/v1/chat/completions", body)

        self.assertEqual(status, 200)
        capabilities = self._logged_summary(captured, "OpenAI chat completion capabilities")
        transformation = self._logged_summary(captured, "OpenAI to ACP transformation")
        self.assertEqual(capabilities["messages"]["assistant_messages_with_tool_calls"], 1)
        self.assertEqual(capabilities["messages"]["assistant_tool_calls"], 1)
        self.assertEqual(capabilities["messages"]["assistant_tool_call_names"], ["synthetic_history_tool"])
        self.assertEqual(capabilities["messages"]["assistant_tool_call_arguments_present"], 1)
        self.assertEqual(
            capabilities["gateway_disposition"]["assistant_tool_calls"],
            "present_not_forwarded",
        )
        self.assertFalse(transformation["assistant_tool_calls_forwarded"])
        self.assertFalse(transformation["response_tool_calls_supported"])
        self.assertIn("assistant_tool_calls", transformation["dropped_capabilities"])

        self.assertEqual(len(self.client.prompts), 1)
        forwarded_prompt = self.client.prompts[0][1]
        self.assertNotIn("synthetic_history_tool", forwarded_prompt)
        self.assertNotIn(private_arguments, forwarded_prompt)
        self.assertNotIn("tool_calls", response["choices"][0]["message"])

        diagnostic_log = "\n".join(captured.output)
        self.assertIn("synthetic_history_tool", diagnostic_log)
        self.assertNotIn(private_arguments, diagnostic_log)
        self.assertNotIn("PRIVATE-PATH-7300", diagnostic_log)
        self.assertNotIn("PRIVATE-CONTENTS-7301", diagnostic_log)
        self.assertNotIn("PRIVATE-FIRST-USER-7302", diagnostic_log)
        self.assertNotIn("PRIVATE-SECOND-USER-7304", diagnostic_log)
        self.assertNotIn("call-private-7303", diagnostic_log)

    def test_diagnostic_failure_does_not_break_chat_only_compatibility(self) -> None:
        with (
            patch(
                "devin_gateway.server.summarize_chat_completion_request",
                side_effect=Exception("PRIVATE-CAPABILITY-DIAGNOSTIC-ERROR-7350"),
            ),
            patch(
                "devin_gateway.server.summarize_acp_transformation",
                side_effect=Exception("PRIVATE-TRANSFORMATION-DIAGNOSTIC-ERROR-7351"),
            ),
            self.assertLogs("devin_gateway", level="INFO") as captured,
        ):
            status, response = self._request(
                "POST",
                "/v1/chat/completions",
                {
                    "model": "devin",
                    "messages": [{"role": "user", "content": "Plain chat still works"}],
                },
            )

        self.assertEqual(status, 200)
        self.assertEqual(len(self.client.prompts), 1)
        self.assertNotIn("tool_calls", response["choices"][0]["message"])
        diagnostic_log = "\n".join(captured.output)
        self.assertIn("OpenAI capability diagnostics failed", diagnostic_log)
        self.assertIn("OpenAI transformation diagnostics failed", diagnostic_log)
        self.assertNotIn("PRIVATE-CAPABILITY-DIAGNOSTIC-ERROR-7350", diagnostic_log)
        self.assertNotIn("PRIVATE-TRANSFORMATION-DIAGNOSTIC-ERROR-7351", diagnostic_log)

    def test_streaming_tools_request_logs_stream_and_never_emits_tool_calls(self) -> None:
        body = {
            "model": "devin",
            "stream": True,
            "messages": [{"role": "user", "content": "PRIVATE-STREAM-TOOLS-7400"}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "synthetic_diagnostic_tool",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
            "tool_choice": "auto",
            "parallel_tool_calls": False,
        }
        with self.assertLogs("devin_gateway", level="INFO") as captured:
            status, content_type, response_body = self._stream_request(body)

        self.assertEqual(status, 200)
        self.assertTrue(content_type.startswith("text/event-stream"))
        capabilities = self._logged_summary(captured, "OpenAI chat completion capabilities")
        self.assertEqual(capabilities["stream"]["value"], True)
        self.assertEqual(capabilities["tools"]["names"], ["synthetic_diagnostic_tool"])
        self.assertEqual(capabilities["tool_choice"]["value"], "auto")
        self.assertEqual(
            capabilities["related_tool_fields"]["parallel_tool_calls"]["value"],
            False,
        )
        chunks = [
            json.loads(event.removeprefix("data: ").strip())
            for event in response_body.strip().split("\n\n")
            if event.startswith("data: {")
        ]
        self.assertTrue(
            all("tool_calls" not in chunk["choices"][0]["delta"] for chunk in chunks)
        )
        self.assertNotIn("PRIVATE-STREAM-TOOLS-7400", "\n".join(captured.output))

    def test_streaming_returns_acp_text_and_session_marker(self) -> None:
        status, content_type, body = self._stream_request(
            {
                "model": "devin",
                "stream": True,
                "messages": [{"role": "user", "content": "Do a local task"}],
            }
        )
        self.assertEqual(status, 200)
        self.assertTrue(content_type.startswith("text/event-stream"))
        chunks = [
            json.loads(event.removeprefix("data: ").strip())
            for event in body.strip().split("\n\n")
            if event.startswith("data: {")
        ]
        streamed_text = "".join(
            chunk["choices"][0]["delta"].get("content", "") for chunk in chunks
        )
        self.assertIn("Local ACP answer", streamed_text)
        self.assertIn("ACP session ID: acp-test-session", streamed_text)
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "stop")
        self.assertTrue(
            all("tool_calls" not in chunk["choices"][0]["delta"] for chunk in chunks)
        )
        self.assertTrue(body.endswith("data: [DONE]\n\n"))

    def test_streaming_failure_is_an_error_not_a_success_completion(self) -> None:
        self.client.prompt_error = ACPError("sensitive prompt data")
        with self.assertLogs("devin_gateway", level="WARNING") as captured:
            status, _, body = self._stream_request(
                {
                    "model": "devin",
                    "stream": True,
                    "messages": [{"role": "user", "content": "Do a local task"}],
                }
            )
        self.assertEqual(status, 200)
        self.assertIn('"type": "acp_error"', body)
        self.assertNotIn('"finish_reason": "stop"', body)
        self.assertTrue(body.endswith("data: [DONE]\n\n"))
        self.assertNotIn("sensitive prompt data", "\n".join(captured.output))

    def test_streaming_client_disconnect_is_handled_without_second_write(self) -> None:
        prompt_started = threading.Event()
        allow_emission = threading.Event()
        prompt_finished = threading.Event()

        def delayed_prompt(session_id: str, text: str, emit=None) -> str:
            self.client.prompts.append((session_id, text))
            prompt_started.set()
            self.assertTrue(allow_emission.wait(timeout=3))
            if emit:
                emit("x" * (8 * 1024 * 1024))
                emit("second delayed chunk")
            prompt_finished.set()
            raise ACPError("failure after HTTP disconnect")

        self.client.prompt = delayed_prompt
        self.connection.request(
            "POST",
            "/v1/chat/completions",
            body=json.dumps({
                "model": "devin",
                "stream": True,
                "messages": [{"role": "user", "content": "Disconnect test"}],
            }),
            headers={
                "Authorization": f"Bearer {GATEWAY_KEY}",
                "Content-Type": "application/json",
            },
        )
        client_socket = self.connection.sock
        response = self.connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertTrue(response.readline().startswith(b"data: "))
        self.assertTrue(prompt_started.wait(timeout=2))

        self.assertIsNotNone(client_socket)
        client_socket.setsockopt(
            socket.SOL_SOCKET,
            socket.SO_LINGER,
            struct.pack("ii", 1, 0),
        )
        client_socket.shutdown(socket.SHUT_RDWR)
        client_socket.close()
        response.close()
        time.sleep(0.1)
        with self.assertLogs("devin_gateway", level="INFO") as captured:
            allow_emission.set()
            self.assertTrue(prompt_finished.wait(timeout=3))
            for _ in range(100):
                if any("Streaming ACP request failed" in line for line in captured.output):
                    break
                time.sleep(0.01)

        self.assertTrue(
            any("HTTP client disconnected during SSE response" in line for line in captured.output)
        )
        self.assertTrue(any("Streaming ACP request failed" in line for line in captured.output))

    def test_session_status_comes_from_local_session_registry(self) -> None:
        self.client.sessions.add("acp-existing")
        status, response = self._request("GET", "/v1/sessions/acp-existing")
        self.assertEqual(status, 200)
        self.assertEqual(response["status"], "active")

    def test_gateway_startup_closes_acp_client_after_server_shutdown(self) -> None:
        lifecycle: list[str] = []

        class StartupClient:
            def __init__(self, **kwargs) -> None:
                del kwargs

            def start(self) -> None:
                lifecycle.append("client-start")

            def close(self) -> None:
                lifecycle.append("client-close")

        class StartupServer:
            def __init__(self, address, handler) -> None:
                del address, handler

            def serve_forever(self) -> None:
                lifecycle.append("serve")
                raise KeyboardInterrupt

            def server_close(self) -> None:
                lifecycle.append("server-close")

        with (
            patch("devin_gateway.server.DevinACPClient", StartupClient),
            patch("devin_gateway.server.ThreadingHTTPServer", StartupServer),
        ):
            serve(self.settings)
        self.assertEqual(
            lifecycle,
            ["client-start", "serve", "server-close", "client-close"],
        )


class SettingsTests(unittest.TestCase):
    def test_default_model_is_swe_2_1_medium(self) -> None:
        with patch.dict(
            os.environ,
            {"GATEWAY_API_KEY": GATEWAY_KEY},
            clear=True,
        ):
            settings = Settings.from_env()
        self.assertEqual(settings.model, "swe-2-1-medium")
        self.assertEqual(DEFAULT_MODEL, "swe-2-1-medium")

    def test_devins_model_environment_value_is_used(self) -> None:
        with patch.dict(
            os.environ,
            {"GATEWAY_API_KEY": GATEWAY_KEY, "DEVIN_MODEL": "swe-2-1-medium"},
            clear=True,
        ):
            settings = Settings.from_env()
        self.assertEqual(settings.model, "swe-2-1-medium")


if __name__ == "__main__":
    unittest.main()
