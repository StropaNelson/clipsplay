from __future__ import annotations

import json
import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MODEL = "swe-2-1-medium"
DEFAULT_PERMISSION_MODE = "restricted"
DEFAULT_ACP_REQUEST_TIMEOUT = 1800
PERMISSION_MODES = {"restricted", "trusted"}
TRUSTED_PROJECT_ROOT = Path("/workspaces/clipsplay").resolve()


@dataclass(frozen=True)
class Settings:
    gateway_api_key: str
    host: str
    port: int
    model: str
    project_root: Path
    acp_permission_mode: str = DEFAULT_PERMISSION_MODE
    acp_allow_file_writes: bool = False
    acp_allowed_commands: tuple[tuple[str, ...], ...] = ()
    acp_request_timeout_seconds: int = DEFAULT_ACP_REQUEST_TIMEOUT

    @classmethod
    def from_env(cls) -> "Settings":
        key = os.environ.get("GATEWAY_API_KEY", "").strip()
        if not key:
            raise ValueError("GATEWAY_API_KEY must be configured")
        if len(key) < 32:
            raise ValueError("GATEWAY_API_KEY must be at least 32 characters")

        try:
            port = int(os.environ.get("PORT", "8000"))
        except ValueError as exc:
            raise ValueError("PORT must be an integer") from exc
        if not 1 <= port <= 65535:
            raise ValueError("PORT must be between 1 and 65535")

        root = Path(os.environ.get("DEVIN_PROJECT_ROOT", os.getcwd())).resolve()
        if not root.is_dir():
            raise ValueError("DEVIN_PROJECT_ROOT must be an existing directory")

        model = os.environ.get("DEVIN_MODEL", DEFAULT_MODEL).strip()
        if not model:
            raise ValueError("DEVIN_MODEL must not be empty")

        try:
            request_timeout = int(
                os.environ.get(
                    "DEVIN_ACP_REQUEST_TIMEOUT",
                    str(DEFAULT_ACP_REQUEST_TIMEOUT),
                )
            )
        except ValueError as exc:
            raise ValueError("DEVIN_ACP_REQUEST_TIMEOUT must be an integer") from exc
        if not 1 <= request_timeout <= 86400:
            raise ValueError("DEVIN_ACP_REQUEST_TIMEOUT must be between 1 and 86400 seconds")

        permission_mode = os.environ.get(
            "DEVIN_ACP_PERMISSION_MODE",
            DEFAULT_PERMISSION_MODE,
        ).strip().lower()
        if permission_mode not in PERMISSION_MODES:
            raise ValueError(
                "DEVIN_ACP_PERMISSION_MODE must be 'restricted' or 'trusted'"
            )
        if permission_mode == "trusted" and root != TRUSTED_PROJECT_ROOT:
            raise ValueError(
                "trusted mode is restricted to /workspaces/clipsplay"
            )

        allow_writes_value = os.environ.get("DEVIN_ACP_ALLOW_FILE_WRITES", "false").strip().lower()
        if allow_writes_value not in {"true", "false"}:
            raise ValueError("DEVIN_ACP_ALLOW_FILE_WRITES must be 'true' or 'false'")

        allowed_commands_value = os.environ.get("DEVIN_ACP_ALLOWED_COMMANDS", "[]")
        try:
            allowed_commands_data = json.loads(allowed_commands_value)
        except json.JSONDecodeError as exc:
            raise ValueError("DEVIN_ACP_ALLOWED_COMMANDS must be a JSON array of commands") from exc
        if not isinstance(allowed_commands_data, list) or not all(
            isinstance(command, str) and command.strip()
            for command in allowed_commands_data
        ):
            raise ValueError("DEVIN_ACP_ALLOWED_COMMANDS must be a JSON array of commands")
        allowed_commands: list[tuple[str, ...]] = []
        for command in allowed_commands_data:
            try:
                argv = tuple(shlex.split(command))
            except ValueError as exc:
                raise ValueError("Each allowed command must be valid shell-quoted text") from exc
            if not argv or any(_contains_shell_syntax(argument) for argument in argv):
                raise ValueError("Allowed commands must not contain shell operators or expansions")
            if Path(argv[0]).name.lower() in {
                "sh",
                "bash",
                "zsh",
                "fish",
                "dash",
                "cmd",
                "powershell",
                "pwsh",
            }:
                raise ValueError("Shell interpreters cannot be added to the command allowlist")
            allowed_commands.append((Path(argv[0]).name, *argv[1:]))

        return cls(
            gateway_api_key=key,
            host=os.environ.get("GATEWAY_HOST", "127.0.0.1").strip(),
            port=port,
            model=model,
            project_root=root,
            acp_permission_mode=permission_mode,
            acp_allow_file_writes=allow_writes_value == "true",
            acp_allowed_commands=tuple(allowed_commands),
            acp_request_timeout_seconds=request_timeout,
        )


def _contains_shell_syntax(value: str) -> bool:
    return any(character in value for character in ";&|<>`$*?[]{}~#\n\r")


@dataclass(frozen=True)
class ACPWebSocketSettings:
    api_key: str
    host: str
    port: int
    path: str
    model: str
    control_root: Path
    allowed_origins: tuple[str, ...] = ()
    require_client_fs: bool = True
    allow_client_terminal: bool = False
    allow_local_agent_tools: bool = False
    max_connections: int = 4
    path_auth_token: str | None = None
    workspace_root: Path = TRUSTED_PROJECT_ROOT

    @classmethod
    def from_env(cls) -> "ACPWebSocketSettings":
        key = os.environ.get("ACP_WS_API_KEY", "").strip() or os.environ.get("GATEWAY_API_KEY", "").strip()
        if not key:
            raise ValueError("ACP_WS_API_KEY or GATEWAY_API_KEY must be configured")
        if len(key) < 32:
            raise ValueError("ACP WebSocket API key must be at least 32 characters")

        try:
            port = int(os.environ.get("ACP_WS_PORT", "8001"))
        except ValueError as exc:
            raise ValueError("ACP_WS_PORT must be an integer") from exc
        if not 1 <= port <= 65535:
            raise ValueError("ACP_WS_PORT must be between 1 and 65535")

        path = os.environ.get("ACP_WS_PATH", "/acp").strip() or "/acp"
        if not path.startswith("/") or "?" in path or "#" in path or len(path) > 128:
            raise ValueError("ACP_WS_PATH must be an absolute URL path without query or fragment")

        model = os.environ.get("DEVIN_MODEL", DEFAULT_MODEL).strip()
        if not model:
            raise ValueError("DEVIN_MODEL must not be empty")

        control_root = Path(
            os.environ.get(
                "ACP_WS_CONTROL_ROOT",
                str(Path.home() / ".cache" / "devin_gateway" / "acp_ws_control"),
            )
        ).expanduser().resolve()

        origins_value = os.environ.get("ACP_WS_ALLOWED_ORIGINS", "")
        allowed_origins = tuple(
            origin.strip()
            for origin in origins_value.split(",")
            if origin.strip()
        )
        if any(not origin.startswith(("https://", "http://")) for origin in allowed_origins):
            raise ValueError("ACP_WS_ALLOWED_ORIGINS must be a comma-separated list of http(s) origins")

        path_auth_token = os.environ.get("ACP_WS_PATH_AUTH_TOKEN", "").strip() or None
        if path_auth_token is not None and len(path_auth_token) < 32:
            raise ValueError("ACP_WS_PATH_AUTH_TOKEN must be at least 32 characters when configured")
        if path_auth_token is not None and not re.fullmatch(r"[A-Za-z0-9._~-]+", path_auth_token):
            raise ValueError("ACP_WS_PATH_AUTH_TOKEN must use only unreserved URL path characters")
        if path_auth_token is not None and len(path_auth_token) > 128:
            raise ValueError("ACP_WS_PATH_AUTH_TOKEN must be at most 128 characters")
        if path_auth_token is not None and path_auth_token == key:
            raise ValueError("ACP_WS_PATH_AUTH_TOKEN must be independent from the header API key")

        try:
            max_connections = int(os.environ.get("ACP_WS_MAX_CONNECTIONS", "4"))
        except ValueError as exc:
            raise ValueError("ACP_WS_MAX_CONNECTIONS must be an integer") from exc
        if not 1 <= max_connections <= 64:
            raise ValueError("ACP_WS_MAX_CONNECTIONS must be between 1 and 64")

        workspace_root = Path(os.environ.get("ACP_WS_WORKSPACE_ROOT", str(TRUSTED_PROJECT_ROOT))).expanduser().resolve()
        if not workspace_root.is_dir():
            raise ValueError("ACP_WS_WORKSPACE_ROOT must be an existing directory")

        return cls(
            api_key=key,
            host=os.environ.get("ACP_WS_HOST", "0.0.0.0").strip(),
            port=port,
            path=path,
            model=model,
            control_root=control_root,
            allowed_origins=allowed_origins,
            require_client_fs=_env_bool("ACP_WS_REQUIRE_CLIENT_FS", True),
            allow_client_terminal=_env_bool("ACP_WS_ALLOW_CLIENT_TERMINAL", False),
            allow_local_agent_tools=_env_bool("ACP_WS_ALLOW_LOCAL_AGENT_TOOLS", False),
            max_connections=max_connections,
            path_auth_token=path_auth_token,
            workspace_root=workspace_root,
        )


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name, "true" if default else "false").strip().lower()
    if value not in {"true", "false"}:
        raise ValueError(f"{name} must be 'true' or 'false'")
    return value == "true"
