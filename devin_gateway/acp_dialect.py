from __future__ import annotations

import copy
import logging
import posixpath
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger('devin_gateway.acp_dialect')


def _editor_context_text(context: Any) -> str | None:
    if not isinstance(context, dict):
        return None
    lines = ["Editor context supplied by Code Workspace:"]
    active_file = context.get("activeFile")
    if isinstance(active_file, str) and active_file:
        lines.append(f"Active file: {active_file}")
    open_files = context.get("openFiles")
    if isinstance(open_files, list):
        paths = [item for item in open_files if isinstance(item, str) and item]
        if paths:
            lines.append("Open files:")
            lines.extend(f"- {item}" for item in paths[:20])
            if len(paths) > 20:
                lines.append(f"- ... {len(paths) - 20} more")
    language_id = context.get("languageId")
    if isinstance(language_id, str) and language_id:
        lines.append(f"Language: {language_id}")
    mode = context.get("mode")
    if isinstance(mode, str) and mode:
        lines.append(f"Mode: {mode}")
    if len(lines) == 1:
        return None
    return "\n".join(lines)


def _translate_initialize_params(params: dict[str, Any]) -> None:
    protocol_version = params.get("protocolVersion")
    if isinstance(protocol_version, bool):
        params["protocolVersion"] = int(protocol_version)

    capabilities = params.get("clientCapabilities")
    if not isinstance(capabilities, dict):
        return
    fs_capabilities = capabilities.get("fs")
    merged_fs = dict(fs_capabilities) if isinstance(fs_capabilities, dict) else {}
    if isinstance(capabilities.get("fsRead"), bool):
        merged_fs["readTextFile"] = capabilities["fsRead"]
    if isinstance(capabilities.get("fsWrite"), bool):
        merged_fs["writeTextFile"] = capabilities["fsWrite"]
    if merged_fs or isinstance(capabilities.get("fs"), dict):
        capabilities["fs"] = merged_fs


def _within_workspace(path: str, workspace_root: str) -> bool:
    normalized = posixpath.normpath(path)
    root = posixpath.normpath(workspace_root)
    return normalized == root or normalized.startswith(root.rstrip("/") + "/")


def _translate_new_session_params(params: dict[str, Any], workspace_root: str) -> None:
    params.setdefault("mcpServers", [])
    codeworkspace_dialect = "metadata" in params
    params.pop("metadata", None)
    cwd = params.get("cwd")
    if codeworkspace_dialect and (
        not isinstance(cwd, str) or not cwd.startswith("/") or not _within_workspace(cwd, workspace_root)
    ):
        params["cwd"] = workspace_root
    elif isinstance(cwd, str) and cwd.startswith("/"):
        params["cwd"] = posixpath.normpath(cwd)


def _translate_prompt_params(params: dict[str, Any]) -> None:
    context = params.pop("context", None)
    prompt = params.get("prompt")
    context_text = _editor_context_text(context)
    context_blocks = [{"type": "text", "text": context_text}] if context_text else []
    if isinstance(prompt, str):
        params["prompt"] = [*context_blocks, {"type": "text", "text": prompt}]
    elif isinstance(prompt, list) and context_blocks:
        params["prompt"] = [*context_blocks, *prompt]


def _is_codeworkspace_initialize(params: Any) -> bool:
    if not isinstance(params, dict):
        return False
    capabilities = params.get("clientCapabilities")
    flat_capabilities = isinstance(capabilities, dict) and any(
        isinstance(capabilities.get(key), bool) for key in ("fsRead", "fsWrite", "diffs")
    )
    return isinstance(params.get("protocolVersion"), bool) or flat_capabilities


def translate_agent_message(message: dict[str, Any]) -> dict[str, Any]:
    """Flatten text session updates into the shape rendered by Code Workspace."""
    if message.get("method") != "session/update" or not isinstance(message.get("params"), dict):
        return message
    params = message["params"]
    update = params.get("update")
    if not isinstance(update, dict):
        return message
    if update.get("sessionUpdate") != "agent_message_chunk":
        return message
    content = update.get("content")
    if not isinstance(content, dict) or content.get("type") != "text" or not isinstance(content.get("text"), str):
        return message
    session_id = params.get("sessionId")
    if not isinstance(session_id, str):
        return message
    translated = copy.deepcopy(message)
    translated["params"] = {
        "sessionId": session_id,
        "type": "text",
        "text": content["text"],
    }
    return translated


def translate_client_message(message: dict[str, Any], workspace_root: str = "/workspaces/clipsplay") -> dict[str, Any]:
    """Translate the observed Code Workspace JSON-RPC dialect to stable ACP."""
    if not isinstance(message, dict) or not isinstance(message.get("params"), dict):
        return message
    method = message.get("method")
    translated = copy.deepcopy(message)
    params = translated["params"]
    if method == "initialize":
        _translate_initialize_params(params)
    elif method == "session/new":
        _translate_new_session_params(params, workspace_root)
    elif method == "session/prompt":
        _translate_prompt_params(params)
    return translated


class CodeWorkspaceDialectTransport:
    """Normalize the observed Code Workspace dialect at the transport boundary."""

    def __init__(self, inner, workspace_root: Path) -> None:
        self._inner = inner
        self._workspace_root = str(workspace_root)
        self._codeworkspace_dialect = False

    async def send(self, message: dict[str, Any]) -> None:
        if self._codeworkspace_dialect:
            message = translate_agent_message(message)
        await self._inner.send(message)

    async def receive(self) -> dict[str, Any] | None:
        message = await self._inner.receive()
        if message is None:
            return None
        params = message.get("params")
        if message.get("method") == "initialize" and _is_codeworkspace_initialize(params):
            self._codeworkspace_dialect = True
        elif message.get("method") == "session/new" and isinstance(params, dict) and "metadata" in params:
            self._codeworkspace_dialect = True
        if message.get("method") == "session/new":
            params = message.get("params")
            if isinstance(params, dict):
                cwd = params.get("cwd")
                LOGGER.warning(
                    "ACP session/new diagnostic keys=%s cwd_type=%s cwd_absolute=%s "
                    "rootUri_present=%s roots_present=%s additional_directories_type=%s",
                    sorted(params.keys()),
                    type(cwd).__name__,
                    isinstance(cwd, str) and cwd.startswith("/"),
                    "rootUri" in params,
                    "roots" in params,
                    type(params.get("additionalDirectories")).__name__,
                )
        return translate_client_message(message, self._workspace_root)

    async def close(self) -> None:
        await self._inner.close()
