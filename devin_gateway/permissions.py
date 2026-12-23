from __future__ import annotations

import ipaddress
import re
import shlex
import shutil
import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from acp.schema import (
    AllowedOutcome,
    DeniedOutcome,
    PermissionOption,
    RequestPermissionResponse,
)

READ_ONLY_KINDS = {"read", "search", "think"}
MUTATING_KINDS = {"edit", "delete", "move"}
SUPPORTED_KINDS = READ_ONLY_KINDS | {
    "edit",
    "delete",
    "move",
    "execute",
    "fetch",
    "switch_mode",
    "other",
}
PATH_FIELDS = {
    "path",
    "paths",
    "filepath",
    "file_path",
    "directory",
    "directories",
    "cwd",
    "working_directory",
    "workingdirectory",
    "root",
    "file",
    "files",
    "from",
    "to",
    "target",
    "source",
    "destination",
    "source_path",
    "sourcepath",
    "target_path",
    "targetpath",
    "old_path",
    "oldpath",
    "new_path",
    "newpath",
}
BLOCKED_PATH_PARTS = {
    ".git",
    ".ssh",
    ".aws",
    ".azure",
    ".config",
    ".devin",
    "secret",
    "secrets",
    "credential",
    "credentials",
    "token",
    "tokens",
}
SENSITIVE_SUFFIXES = {".env", ".pem", ".key", ".p12", ".pfx"}
SAFE_ENV_EXAMPLES = {".env.example", ".env.sample", ".env.template"}
SHELL_SYNTAX = ";&|<>`$*?[]{}~#\n\r"
SHELL_EXECUTABLES = {"sh", "bash", "zsh", "fish", "dash", "cmd", "powershell", "pwsh"}
TRUSTED_EXECUTABLES = {
    "cat",
    "find",
    "git",
    "grep",
    "head",
    "ls",
    "mypy",
    "node",
    "npm",
    "npx",
    "pip",
    "pip3",
    "pytest",
    "python",
    "python3",
    "rg",
    "ruff",
    "sed",
    "sort",
    "swift",
    "swiftc",
    "swiftlint",
    "tail",
    "uniq",
    "uv",
    "wc",
    "xcodebuild",
}
TOOL_NAME_KINDS = {
    "read": {"read", "readfile", "readtextfile", "filesystemread", "fsreadtextfile"},
    "search": {"search", "searchfile", "searchfiles", "grep", "rg", "glob", "find"},
    "edit": {"edit", "editfile", "write", "writefile", "writetextfile", "fswritetextfile"},
    "delete": {"delete", "deletefile", "removefile"},
    "move": {"move", "movefile", "renamefile"},
    "execute": {
        "terminal",
        "terminalexecute",
        "execute",
        "executecommand",
        "runcommand",
        "runterminalcmd",
        "runterminalcommand",
        "bash",
        "shell",
    },
    "fetch": {"fetch", "fetchurl", "webfetch", "urlfetch", "fetchresource"},
}
FETCH_FIELDS = {"url", "uri", "href", "source_url", "sourceurl"}
BLOCKED_FETCH_QUERY_KEYS = {
    "access_key",
    "access_token",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "client_secret",
    "password",
    "refresh_token",
    "secret",
    "signature",
    "sig",
    "token",
}


@dataclass(frozen=True)
class PermissionDecision:
    allowed: bool
    kind: str
    reason: str
    option_id: str | None = None

    def response(self) -> RequestPermissionResponse:
        if self.allowed and self.option_id:
            return RequestPermissionResponse(
                outcome=AllowedOutcome(option_id=self.option_id)
            )
        return RequestPermissionResponse(outcome=DeniedOutcome())


def decide_permission(
    *,
    tool_call: Any,
    options: Sequence[PermissionOption],
    project_root: Path,
    mode: str = "restricted",
    allow_file_writes: bool = False,
    allowed_commands: Sequence[Sequence[str]] = (),
) -> PermissionDecision:
    kind = classify_tool_call(tool_call)
    if kind in READ_ONLY_KINDS:
        paths = paths_for_tool_call(
            tool_call,
            include_working_directory=kind == "search",
        )
        if kind in {"read", "search"} and not paths:
            return PermissionDecision(
                False,
                kind,
                f"{kind} request has no explicit project path",
            )
        safe, reason = paths_are_safe(tool_call, project_root)
        if not safe:
            return PermissionDecision(False, kind, reason)
    elif kind in MUTATING_KINDS:
        if mode != "trusted" and (kind != "edit" or not allow_file_writes):
            return PermissionDecision(False, kind, "file writes are disabled")
        paths = paths_for_tool_call(tool_call, include_working_directory=False)
        if not paths:
            return PermissionDecision(False, kind, "mutation request has no explicit file path")
        if kind == "move" and len(_unique_paths(paths, project_root)) < 2:
            return PermissionDecision(False, kind, "move request must identify source and destination")
        safe, reason = paths_are_safe(tool_call, project_root)
        if not safe:
            return PermissionDecision(False, kind, reason)
        if any(
            _is_gateway_security_path(Path(path), project_root)
            for path in paths
        ):
            return PermissionDecision(
                False,
                kind,
                "gateway security files are protected from agent changes",
            )
    elif kind == "execute":
        if mode == "trusted":
            safe, reason = command_is_project_scoped(tool_call, project_root)
        else:
            safe, reason = command_is_allowed(
                tool_call,
                project_root=project_root,
                allowed_commands=allowed_commands,
            )
        if not safe:
            return PermissionDecision(False, kind, reason)
    elif kind == "fetch":
        if mode != "trusted":
            return PermissionDecision(False, kind, "remote fetch requires trusted mode")
        safe, reason = fetch_targets_are_safe(tool_call)
        if not safe:
            return PermissionDecision(False, kind, reason)
    else:
        return PermissionDecision(False, kind, "operation is not approved by policy")

    allow_once = next(
        (option for option in options if _field(option, "kind") == "allow_once"),
        None,
    )
    if allow_once is None:
        return PermissionDecision(False, kind, "ACP agent did not offer an allow-once option")
    return PermissionDecision(
        True,
        kind,
        "approved once by gateway policy",
        option_id=_field(allow_once, "option_id"),
    )


def classify_tool_call(tool_call: Any) -> str:
    kind = _field(tool_call, "kind")
    if isinstance(kind, str) and kind in SUPPORTED_KINDS and kind != "other":
        return kind

    name = _field(tool_call, "name")
    if isinstance(name, str):
        normalized_name = re.sub(r"[^a-z0-9]", "", name.lower())
        for operation, names in TOOL_NAME_KINDS.items():
            if normalized_name in names:
                return operation

    content = _field(tool_call, "content")
    if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
        content_types = {_field(item, "type") for item in content}
        if "terminal" in content_types:
            return "execute"
        if "diff" in content_types:
            return "edit"

    if command_argv(tool_call) is not None:
        return "execute"

    title = _field(tool_call, "title")
    if isinstance(title, str):
        normalized_title = re.sub(r"[^a-z]", "", title.lower())
        title_prefixes = {
            "read": ("read", "reading", "open", "opening", "view", "viewing"),
            "search": ("search", "searching", "find", "finding", "grep", "looking"),
            "edit": ("edit", "editing", "write", "writing", "create", "creating"),
            "delete": ("delete", "deleting", "remove", "removing"),
            "move": ("move", "moving", "rename", "renaming"),
            "execute": ("run", "running", "execute", "executing", "terminal"),
            "fetch": ("fetch", "fetching"),
        }
        for operation, prefixes in title_prefixes.items():
            if normalized_title.startswith(prefixes):
                return operation

    if isinstance(kind, str) and kind in SUPPORTED_KINDS:
        return kind
    return "unknown"


def paths_for_tool_call(
    tool_call: Any,
    *,
    include_working_directory: bool = True,
) -> list[str]:
    paths: list[str] = []
    locations = _field(tool_call, "locations")
    if isinstance(locations, Sequence) and not isinstance(locations, (str, bytes)):
        for location in locations:
            path = _field(location, "path")
            if isinstance(path, str):
                paths.append(path)

    content = _field(tool_call, "content")
    if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
        for item in content:
            path = _field(item, "path")
            if isinstance(path, str):
                paths.append(path)

    raw_input = _field(tool_call, "raw_input")
    excluded_fields = (
        frozenset()
        if include_working_directory
        else frozenset({"cwd", "working_directory", "workingdirectory"})
    )
    paths.extend(_input_path_values(raw_input, excluded_fields=excluded_fields))
    return paths


def paths_are_safe(tool_call: Any, project_root: Path) -> tuple[bool, str]:
    root = project_root.resolve()
    paths = paths_for_tool_call(tool_call)
    for raw_path in paths:
        if not raw_path or "://" in raw_path or "\x00" in raw_path:
            return False, "request contains an invalid filesystem path"
        candidate = Path(raw_path).expanduser()
        if ".." in candidate.parts:
            return False, "parent-directory traversal is not allowed"
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            resolved = candidate.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            return False, "filesystem access is outside the configured project"
        if _is_sensitive_path(resolved.relative_to(root)):
            return False, "filesystem access targets a protected path"
    return True, "filesystem paths are within the configured project"


def command_is_project_scoped(
    tool_call: Any,
    project_root: Path,
) -> tuple[bool, str]:
    argv = command_argv(tool_call)
    if not argv:
        return False, "execution request has no parseable command"

    raw_input = _field(tool_call, "raw_input")
    safe, reason = paths_are_safe(tool_call, project_root)
    if not safe:
        return False, reason

    command_text = " ".join(argv)
    if any(".." in Path(part).parts for part in argv):
        return False, "parent-directory traversal is not allowed"
    if any(any(character in argument for character in SHELL_SYNTAX) for argument in argv):
        return False, "shell operators and expansions are not allowed"
    normalized_argv = _normalize_executable(argv)
    if normalized_argv is None:
        return False, "execution request uses an unverified executable path"
    if normalized_argv[0].lower() in SHELL_EXECUTABLES:
        return False, "shell interpreters are not allowed by the command policy"
    if normalized_argv[0].lower() not in TRUSTED_EXECUTABLES:
        return False, "executable is not in the trusted development-tool allowlist"
    if normalized_argv[0].lower() in {"python", "python2", "python3", "node", "ruby", "perl"} and any(
        argument in {"-c", "-e", "--eval", "--execute"}
        for argument in normalized_argv[1:]
    ):
        return False, "inline code execution is not allowed"
    if re.search(
        r"(?<![A-Za-z0-9_])/(?:etc|home|root|run|proc|sys|var|tmp)(?:/|\b)",
        command_text,
    ):
        return False, "command references a protected system path"
    if re.search(
        r"(?i)(?:\.env(?:\.[A-Za-z0-9_-]+)?|(?:^|[^a-z0-9])(?:api[_-]?key|access[_-]?key|private[_-]?key|secrets?|credentials?|tokens?|password|passwd|id_rsa|id_ed25519)(?:[^a-z0-9]|$)|\.(?:pem|p12|pfx)\b)",
        command_text,
    ):
        return False, "command references a protected credential path"

    if isinstance(raw_input, Mapping):
        cwd = raw_input.get("cwd", raw_input.get("working_directory"))
        if isinstance(cwd, str):
            safe, reason = _path_is_safe(cwd, project_root)
            if not safe:
                return False, reason
    for argument in argv[1:]:
        if argument.startswith("-") and "=" not in argument:
            continue
        possible_path = argument.split("=", 1)[-1] if argument.startswith("-") else argument
        if possible_path.startswith(("/", "~", "../", "./")) or "/" in possible_path:
            safe, reason = _path_is_safe(possible_path, project_root)
            if not safe:
                return False, reason
    return True, "execution request is confined to the project policy"


def command_argv(tool_call: Any) -> tuple[str, ...] | None:
    raw_input = _field(tool_call, "raw_input")
    command: Any = None
    args: Any = None
    if isinstance(raw_input, Mapping):
        command = raw_input.get("command", raw_input.get("cmd"))
        args = raw_input.get("args")
        argv = raw_input.get("argv")
        if argv is not None:
            if (
                isinstance(argv, Sequence)
                and not isinstance(argv, (str, bytes))
                and all(isinstance(part, str) for part in argv)
            ):
                return tuple(argv)
            return None
    elif isinstance(raw_input, str):
        command = raw_input

    if isinstance(command, Sequence) and not isinstance(command, (str, bytes)):
        if not command or not all(isinstance(part, str) for part in command):
            return None
        parsed = list(command)
        if args is not None:
            if not isinstance(args, Sequence) or isinstance(args, (str, bytes)):
                return None
            if not all(isinstance(part, str) for part in args):
                return None
            parsed.extend(args)
        return tuple(parsed)

    if not isinstance(command, str):
        return None
    try:
        parsed = shlex.split(command)
    except ValueError:
        return None
    if isinstance(args, Sequence) and not isinstance(args, (str, bytes)):
        if not all(isinstance(part, str) for part in args):
            return None
        parsed.extend(args)
    elif args is not None:
        return None
    return tuple(parsed)


def command_is_allowed(
    tool_call: Any,
    *,
    project_root: Path,
    allowed_commands: Sequence[Sequence[str]],
) -> tuple[bool, str]:
    argv = command_argv(tool_call)
    if not argv:
        return False, "execution request has no parseable command"
    if any(any(character in argument for character in SHELL_SYNTAX) for argument in argv):
        return False, "shell operators and expansions are not allowed"

    normalized_argv = _normalize_executable(argv)
    if normalized_argv is None:
        return False, "execution request uses an unverified executable path"
    if normalized_argv[0].lower() in SHELL_EXECUTABLES:
        return False, "shell interpreters are not allowed by the command policy"
    configured = {
        tuple(command)
        for command in allowed_commands
        if command
    }
    if normalized_argv not in configured:
        return False, "command is not in the exact-command allowlist"

    safe, reason = paths_are_safe(tool_call, project_root)
    if not safe:
        return False, reason

    for argument in normalized_argv[1:]:
        if argument.startswith("-"):
            if "=" in argument:
                option_value = argument.split("=", 1)[1]
                if option_value:
                    safe, reason = _path_is_safe(option_value, project_root)
                    if not safe:
                        return False, reason
            continue
        safe, reason = _path_is_safe(argument, project_root)
        if not safe:
            return False, reason
    return True, "exact command is allowlisted"


def fetch_targets_are_safe(tool_call: Any) -> tuple[bool, str]:
    targets = _fetch_url_values(_field(tool_call, "raw_input"))
    if not targets:
        return False, "fetch request has no explicit URL"
    if len(targets) > 10:
        return False, "fetch request has too many URLs"

    for target in targets:
        if not target or "\x00" in target:
            return False, "fetch request contains an invalid URL"
        try:
            parsed = urlsplit(target)
            host = parsed.hostname
            port = parsed.port
        except ValueError:
            return False, "fetch request contains an invalid URL"
        if (
            parsed.scheme.lower() != "https"
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or port not in (None, 443)
        ):
            return False, "fetch requires a public HTTPS URL without embedded credentials"
        query_keys = (
            re.sub(r"[^a-z0-9]", "", key.lower())
            for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
        )
        if any(
            key in {re.sub(r"[^a-z0-9]", "", blocked) for blocked in BLOCKED_FETCH_QUERY_KEYS}
            or re.search(
                r"(?:api|access|private)?key|token|secret|password|credential|authorization|signature",
                key,
            )
            for key in query_keys
        ):
            return False, "fetch URL contains a credential-like query parameter"
        if host.lower().endswith((".localhost", ".local", ".internal", ".lan")):
            return False, "fetch URL targets a local or internal host"

        try:
            literal_address = ipaddress.ip_address(host)
        except ValueError:
            try:
                addresses = {
                    ipaddress.ip_address(item[4][0])
                    for item in socket.getaddrinfo(
                        host,
                        port or 443,
                        type=socket.SOCK_STREAM,
                    )
                }
            except OSError:
                return False, "fetch URL host could not be resolved"
            if not addresses:
                return False, "fetch URL host has no addresses"
        else:
            addresses = {literal_address}

        if any(not address.is_global for address in addresses):
            return False, "fetch URL resolves to a non-public network address"
    return True, "fetch targets resolve only to public HTTPS addresses"


def _fetch_url_values(value: Any) -> list[str]:
    targets: list[str] = []
    if isinstance(value, str):
        if value.startswith("https://"):
            targets.append(value)
    elif isinstance(value, Mapping):
        for key, child in value.items():
            normalized_key = str(key).replace("-", "_").lower()
            if normalized_key in FETCH_FIELDS:
                if isinstance(child, str):
                    targets.append(child)
                elif isinstance(child, Sequence) and not isinstance(child, (str, bytes)):
                    targets.extend(item for item in child if isinstance(item, str))
                    if any(not isinstance(item, str) for item in child):
                        targets.append("")
                elif child is not None:
                    targets.append("")
            else:
                targets.extend(_fetch_url_values(child))
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for child in value:
            targets.extend(_fetch_url_values(child))
    return targets


def _normalize_executable(argv: Sequence[str]) -> tuple[str, ...] | None:
    executable = argv[0]
    if "/" in executable:
        resolved = Path(executable).resolve()
        discovered = shutil.which(resolved.name)
        if discovered is None or Path(discovered).resolve() != resolved:
            return None
        executable = resolved.name
    return (executable, *argv[1:])


def _path_is_safe(raw_path: str, project_root: Path) -> tuple[bool, str]:
    if "://" in raw_path or "\x00" in raw_path:
        return False, "execution argument is not a project filesystem path"
    candidate = Path(raw_path).expanduser()
    if ".." in candidate.parts:
        return False, "parent-directory traversal is not allowed"
    if not candidate.is_absolute():
        candidate = project_root / candidate
    try:
        relative = candidate.resolve().relative_to(project_root.resolve())
    except (OSError, ValueError):
        return False, "execution argument points outside the configured project"
    if _is_sensitive_path(relative):
        return False, "execution argument targets a protected path"
    return True, "execution argument is within the configured project"


def _is_sensitive_path(relative: Path) -> bool:
    parts = [part.lower() for part in relative.parts]
    if any(part in BLOCKED_PATH_PARTS for part in parts):
        return True
    if any(
        part == ".env"
        or (part.startswith(".env.") and part not in SAFE_ENV_EXAMPLES)
        for part in parts
    ):
        return True
    filename = parts[-1] if parts else ""
    if filename in {".netrc", "id_rsa", "id_ed25519"}:
        return True
    if Path(filename).suffix in SENSITIVE_SUFFIXES:
        return True
    return bool(
        re.search(
            r"(?:^|[._-])(api[_-]?key|access[_-]?key|private[_-]?key|credential|credentials|secret|secrets|token|tokens|password|passwd)(?:$|[._-])",
            filename,
        )
    )


def _is_gateway_security_path(path: Path, project_root: Path) -> bool:
    candidate = path.expanduser()
    if not candidate.is_absolute():
        candidate = project_root / candidate
    try:
        relative = candidate.resolve().relative_to(project_root.resolve())
    except (OSError, ValueError):
        return False
    return bool(relative.parts) and relative.parts[0].lower() == "devin_gateway"


def _unique_paths(paths: Sequence[str], project_root: Path) -> set[Path]:
    root = project_root.resolve()
    normalized: set[Path] = set()
    for raw_path in paths:
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        normalized.add(candidate.resolve())
    return normalized


def _input_path_values(
    value: Any,
    *,
    excluded_fields: frozenset[str] = frozenset(),
) -> list[str]:
    paths: list[str] = []
    if isinstance(value, Mapping):
        for key, child in value.items():
            normalized_key = str(key).replace("-", "_").lower()
            if normalized_key in excluded_fields:
                continue
            if normalized_key in PATH_FIELDS:
                if isinstance(child, str):
                    paths.append(child)
                elif isinstance(child, Sequence) and not isinstance(child, (str, bytes)):
                    paths.extend(item for item in child if isinstance(item, str))
                    if any(not isinstance(item, str) for item in child):
                        paths.append("\x00")
                elif child is not None:
                    paths.append("\x00")
            else:
                paths.extend(
                    _input_path_values(child, excluded_fields=excluded_fields)
                )
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for child in value:
            paths.extend(_input_path_values(child, excluded_fields=excluded_fields))
    return paths


def _field(value: Any, name: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)
