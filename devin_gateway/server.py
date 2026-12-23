from __future__ import annotations

import errno
import hmac
import json
import logging
import re
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from .acp_client import ACPError, DevinACPClient
from .config import Settings
from .diagnostics import summarize_acp_transformation, summarize_chat_completion_request
from .openai_compat import RequestError, completion, find_session_id, parse_messages, task_prompt

LOGGER = logging.getLogger("devin_gateway")
SESSION_PATH = re.compile(r"^/v1/sessions/(acp-[A-Za-z0-9_-]+)$")
CLIENT_DISCONNECT_ERRNOS = {
    errno.EBADF,
    errno.ECONNABORTED,
    errno.ECONNRESET,
    errno.EHOSTUNREACH,
    errno.ENETRESET,
    errno.EPIPE,
    errno.ENOTCONN,
    errno.ETIMEDOUT,
}


def create_handler(settings: Settings, client: DevinACPClient):
    class GatewayHandler(BaseHTTPRequestHandler):
        server_version = "DevinACPGateway/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            LOGGER.info("%s - %s", self.client_address[0], fmt % args)

        def _log_client_disconnect(self, response_kind: str) -> None:
            if not getattr(self, "_client_disconnected", False):
                self._client_disconnected = True
                LOGGER.info("HTTP client disconnected during %s response", response_kind)

        def _is_client_disconnect(self, error: OSError | ValueError) -> bool:
            return self.wfile.closed or (
                isinstance(error, OSError)
                and error.errno in CLIENT_DISCONNECT_ERRNOS
            )

        def _json(self, status: int, data: dict[str, Any]) -> None:
            payload = json.dumps(data).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()
            except (OSError, ValueError) as exc:
                if not self._is_client_disconnect(exc):
                    raise
                self._log_client_disconnect("JSON")

        def _start_sse_response(self) -> bool:
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-transform")
                self.send_header("Connection", "close")
                self.end_headers()
                return True
            except (OSError, ValueError) as exc:
                if not self._is_client_disconnect(exc):
                    raise
                self._log_client_disconnect("SSE")
                return False

        def _write_sse(self, payload: bytes) -> bool:
            if getattr(self, "_client_disconnected", False):
                return False
            try:
                self.wfile.write(payload)
                self.wfile.flush()
                return True
            except (OSError, ValueError) as exc:
                if not self._is_client_disconnect(exc):
                    raise
                self._log_client_disconnect("SSE")
                return False

        def _authorized(self) -> bool:
            scheme, sep, supplied = self.headers.get("Authorization", "").partition(" ")
            valid = sep == " " and scheme.lower() == "bearer" and hmac.compare_digest(
                supplied.encode(), settings.gateway_api_key.encode()
            )
            if not valid:
                self._error(401, "Missing or invalid gateway API key", "authentication_error")
            return valid

        def _error(self, status: int, message: str, error_type: str = "invalid_request_error") -> None:
            self._json(status, {"error": {"message": message, "type": error_type}})

        def _body(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise RequestError(400, "Invalid Content-Length") from None
            if not 0 < length <= 1_000_000:
                raise RequestError(400, "Request body must be between 1 byte and 1 MB")
            try:
                data = json.loads(self.rfile.read(length))
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise RequestError(400, "Request body must be valid JSON") from None
            if not isinstance(data, dict):
                raise RequestError(400, "Request body must be a JSON object")
            return data

        def do_GET(self) -> None:
            if not self._authorized():
                return
            path = urlsplit(self.path).path
            if path == "/health":
                self._json(200, {"status": "ok", "agent": "devin-acp", "model": settings.model})
                return
            if path == "/v1/models":
                self._json(200, {"object": "list", "data": [{
                    "id": "devin", "object": "model", "created": 0, "owned_by": "devin"
                }]})
                return
            match = SESSION_PATH.fullmatch(path)
            if match:
                self._json(200, {
                    "session_id": match.group(1),
                    "status": "active" if client.has_session(match.group(1)) else "unknown",
                })
                return
            self._error(404, "Route not found", "not_found_error")

        def do_POST(self) -> None:
            if not self._authorized():
                return
            if urlsplit(self.path).path != "/v1/chat/completions":
                self._error(404, "Route not found", "not_found_error")
                return
            try:
                body = self._body()
                self._chat(body)
            except RequestError as exc:
                self._error(exc.status, str(exc))
            except ACPError as exc:
                LOGGER.warning("ACP request failed (%s)", type(exc).__name__)
                self._error(502, "The local Devin ACP agent could not complete the request", "acp_error")

        def _chat(self, body: dict[str, Any]) -> None:
            request_id = uuid.uuid4().hex[:12]
            try:
                capabilities = summarize_chat_completion_request(
                    body,
                    user_agent=self.headers.get("User-Agent"),
                )
                LOGGER.info(
                    "OpenAI chat completion capabilities request_id=%s summary=%s",
                    request_id,
                    json.dumps(capabilities, sort_keys=True, separators=(",", ":")),
                )
            except Exception as exc:
                LOGGER.warning(
                    "OpenAI capability diagnostics failed request_id=%s error_type=%s",
                    request_id,
                    type(exc).__name__,
                )

            stream = body.get("stream", False)
            if not isinstance(stream, bool):
                raise RequestError(400, "stream must be a boolean")
            if body.get("model", "devin") != "devin":
                raise RequestError(400, "model must be 'devin'")

            messages = parse_messages(body)
            session_id = find_session_id(body, messages)
            latest_user = next(item["content"] for item in reversed(messages) if item["role"] == "user")

            if session_id:
                if not client.has_session(session_id):
                    raise ACPError("Unknown or expired session")
            else:
                session_id = client.create_session()

            prompt = latest_user if session_id and len(messages) > 1 and find_session_id(body, messages) else task_prompt(messages)
            try:
                transformation = summarize_acp_transformation(body, messages, prompt)
                LOGGER.info(
                    "OpenAI to ACP transformation request_id=%s summary=%s",
                    request_id,
                    json.dumps(transformation, sort_keys=True, separators=(",", ":")),
                )
            except Exception as exc:
                LOGGER.warning(
                    "OpenAI transformation diagnostics failed request_id=%s error_type=%s",
                    request_id,
                    type(exc).__name__,
                )

            if not stream:
                answer = client.prompt(session_id, prompt)
                self._json(200, completion(answer, session_id))
                return

            result_id = f"chatcmpl-{uuid.uuid4().hex}"
            created = int(time.time())
            if not self._start_sse_response():
                return

            def send_chunk(delta: dict[str, Any], finish: str | None = None) -> bool:
                chunk = {
                    "id": result_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": "devin",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }
                return self._write_sse(f"data: {json.dumps(chunk)}\n\n".encode())

            try:
                if not send_chunk({"role": "assistant"}):
                    return
                client.prompt(session_id, prompt, emit=lambda piece: send_chunk({"content": piece}))
                send_chunk({"content": f"\n\nACP session ID: {session_id}"})
                send_chunk({}, "stop")
                self._write_sse(b"data: [DONE]\n\n")
            except ACPError as exc:
                LOGGER.warning("Streaming ACP request failed (%s)", type(exc).__name__)
                error = {
                    "error": {
                        "message": "The local Devin ACP agent could not complete the request",
                        "type": "acp_error",
                    }
                }
                self._write_sse(f"data: {json.dumps(error)}\n\n".encode())
                self._write_sse(b"data: [DONE]\n\n")

    return GatewayHandler


def serve(settings: Settings) -> None:
    client = DevinACPClient(
        model=settings.model,
        cwd=settings.project_root,
        permission_mode=settings.acp_permission_mode,
        allow_file_writes=settings.acp_allow_file_writes,
        allowed_commands=settings.acp_allowed_commands,
        request_timeout_seconds=settings.acp_request_timeout_seconds,
    )
    server = ThreadingHTTPServer((settings.host, settings.port), create_handler(settings, client))
    try:
        client.start()
        LOGGER.info(
            "Gateway listening on %s:%s; model=%s; ACP local; request_timeout=%ss",
            settings.host,
            settings.port,
            settings.model,
            settings.acp_request_timeout_seconds,
        )
        server.serve_forever()
    except KeyboardInterrupt:
        LOGGER.info("Shutting down gateway")
    finally:
        server.server_close()
        client.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        settings = Settings.from_env()
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    serve(settings)


if __name__ == "__main__":
    main()
