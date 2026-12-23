from __future__ import annotations

import re
import time
import uuid
from typing import Any

SESSION_ID_PATTERN = re.compile(r"\bacp-[A-Za-z0-9_-]+\b")
SESSION_MARKER = re.compile(r"ACP session ID:\s*(acp-[A-Za-z0-9_-]+)")


class RequestError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "text" or not isinstance(item.get("text"), str):
                raise RequestError(400, "Only text content blocks are supported")
            parts.append(item["text"])
        return "\n".join(parts)
    raise RequestError(400, "Each message content must be text")


def parse_messages(body: dict[str, Any]) -> list[dict[str, str]]:
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise RequestError(400, "messages must be a non-empty array")
    parsed: list[dict[str, str]] = []
    for item in messages:
        if not isinstance(item, dict) or item.get("role") not in {"system", "developer", "user", "assistant"}:
            raise RequestError(400, "Each message must have a supported role")
        parsed.append({"role": item["role"], "content": _content_text(item.get("content"))})
    if not any(item["role"] == "user" for item in parsed):
        raise RequestError(400, "messages must contain at least one user message")
    return parsed


def find_session_id(body: dict[str, Any], messages: list[dict[str, str]]) -> str | None:
    explicit = body.get("session_id")
    if explicit is not None:
        if not isinstance(explicit, str) or not SESSION_ID_PATTERN.fullmatch(explicit):
            raise RequestError(400, "session_id must be an ACP session ID")
        return explicit
    for item in reversed(messages):
        if item["role"] == "assistant":
            match = SESSION_MARKER.search(item["content"])
            if match:
                return match.group(1)
    return None


def task_prompt(messages: list[dict[str, str]]) -> str:
    return "\n\n".join(f"{item['role'].capitalize()}:\n{item['content']}" for item in messages)


def completion(content: str, session_id: str) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": "devin",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": f"{content}\n\nACP session ID: {session_id}"},
            "finish_reason": "stop",
        }],
        "session_id": session_id,
    }
