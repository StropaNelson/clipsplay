from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

MAX_TOOLS_LOGGED = 32
MAX_TOOL_NAMES_LOGGED = 32
MAX_SCHEMA_PROPERTIES = 32
MAX_SCHEMA_DEPTH = 5
MAX_COMPOSITE_SCHEMAS = 8
MAX_VALUE_FIELDS = 32

SAFE_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
SECRET_VALUE_PATTERN = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|"
    r"github_pat_[A-Za-z0-9_]{12,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,}|glpat-[A-Za-z0-9_-]{12,}|"
    r"(?:hf|npm)_[A-Za-z0-9]{20,}|pypi-[A-Za-z0-9_-]{20,}|"
    r"AIza[0-9A-Za-z_-]{20,}|ya29\.[0-9A-Za-z_-]{20,}|"
    r"(?:AKIA|ASIA)[0-9A-Z]{16})"
)
SENSITIVE_KEY_PATTERN = re.compile(
    r"(?i)(?:api[_-]?key|private[_-]?key|token|secret|password|credential|authorization)"
)
SCHEMA_TYPES = {"null", "boolean", "object", "array", "number", "string", "integer"}
STANDARD_MESSAGE_ROLES = {"system", "developer", "user", "assistant", "tool"}
OPENAI_TOP_LEVEL_FIELDS = {
    "model",
    "messages",
    "stream",
    "stream_options",
    "tools",
    "tool_choice",
    "functions",
    "function_call",
    "parallel_tool_calls",
    "response_format",
    "max_tokens",
    "max_completion_tokens",
    "temperature",
    "top_p",
    "n",
    "stop",
    "presence_penalty",
    "frequency_penalty",
    "logit_bias",
    "logprobs",
    "top_logprobs",
    "seed",
    "user",
    "session_id",
}
MESSAGE_FIELDS = {
    "role",
    "content",
    "name",
    "tool_calls",
    "tool_call_id",
    "refusal",
    "audio",
}


def _looks_like_secret(value: str) -> bool:
    if SECRET_VALUE_PATTERN.search(value):
        return True
    return (
        len(value) >= 32
        and not re.search(r"[_:. -]", value)
        and re.fullmatch(r"[A-Za-z0-9+/=-]+", value) is not None
    )


def safe_identifier(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if len(value) > 128 or SAFE_IDENTIFIER.fullmatch(value) is None:
        return "<invalid-name>"
    if _looks_like_secret(value):
        return "<redacted-name>"
    return value


def safe_key(value: Any) -> str:
    identifier = safe_identifier(value)
    if identifier is None:
        return "<non-string-key>"
    if identifier.startswith("<"):
        return identifier
    if SENSITIVE_KEY_PATTERN.search(identifier):
        return "<sensitive-field>"
    return identifier


def _schema_type(value: Any) -> str:
    if isinstance(value, str):
        return value if value in SCHEMA_TYPES else "<custom-type>"
    return "<invalid-type>"


def summarize_value_shape(value: Any, *, depth: int = 0) -> dict[str, Any]:
    if depth >= 4:
        return {"type": "truncated"}
    if isinstance(value, Mapping):
        fields: list[str] = []
        field_types: dict[str, str] = {}
        truncated = False
        for index, (key, child) in enumerate(value.items()):
            if index >= MAX_VALUE_FIELDS:
                truncated = True
                break
            key_label = safe_key(key)
            fields.append(key_label)
            field_types[key_label] = type(child).__name__
        result: dict[str, Any] = {
            "type": "object",
            "field_count": len(value),
            "fields": sorted(fields),
            "field_types": field_types,
        }
        if truncated:
            result["truncated"] = True
        return result
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        item_types = sorted({type(item).__name__ for item in list(value)[:64]})
        return {
            "type": "array",
            "length": len(value),
            "item_types": item_types,
        }
    return {"type": type(value).__name__}


def summarize_json_schema(schema: Any, *, depth: int = 0) -> dict[str, Any]:
    if depth > MAX_SCHEMA_DEPTH:
        return {"truncated": True}
    if isinstance(schema, bool):
        return {"kind": "boolean-schema"}
    if not isinstance(schema, Mapping):
        return {"kind": type(schema).__name__}

    summary: dict[str, Any] = {
        "kind": "object",
        "keywords": sorted(safe_key(key) for key in schema.keys()),
    }
    schema_type = schema.get("type")
    if isinstance(schema_type, str):
        summary["type"] = _schema_type(schema_type)
    elif isinstance(schema_type, Sequence) and not isinstance(schema_type, (str, bytes)):
        summary["type"] = [_schema_type(item) for item in schema_type[:8]]

    if "description" in schema:
        summary["description_present"] = isinstance(schema.get("description"), str)

    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        items = sorted(properties.items(), key=lambda item: str(item[0]))
        summarized_properties = []
        for name, child in items[:MAX_SCHEMA_PROPERTIES]:
            summarized_properties.append({
                "name": safe_key(name),
                "schema": summarize_json_schema(child, depth=depth + 1),
            })
        summary["properties"] = summarized_properties
        summary["property_count"] = len(properties)
        if len(properties) > MAX_SCHEMA_PROPERTIES:
            summary["properties_truncated"] = True

    required = schema.get("required")
    if isinstance(required, Sequence) and not isinstance(required, (str, bytes)):
        summary["required"] = sorted(
            safe_key(item) for item in required if isinstance(item, str)
        )
        summary["required_count"] = len(required)

    if "items" in schema:
        items = schema["items"]
        if isinstance(items, Sequence) and not isinstance(items, (str, bytes, bytearray, Mapping)):
            summary["items"] = [
                summarize_json_schema(item, depth=depth + 1)
                for item in items[:MAX_COMPOSITE_SCHEMAS]
            ]
        else:
            summary["items"] = summarize_json_schema(items, depth=depth + 1)

    additional = schema.get("additionalProperties")
    if isinstance(additional, bool):
        summary["additionalProperties"] = additional
    elif isinstance(additional, Mapping):
        summary["additionalProperties"] = summarize_json_schema(additional, depth=depth + 1)

    for composite_key in ("anyOf", "oneOf", "allOf"):
        composite = schema.get(composite_key)
        if isinstance(composite, Sequence) and not isinstance(composite, (str, bytes)):
            summary[composite_key] = {
                "count": len(composite),
                "items": [
                    summarize_json_schema(item, depth=depth + 1)
                    for item in composite[:MAX_COMPOSITE_SCHEMAS]
                ],
            }

    enum = schema.get("enum")
    if isinstance(enum, Sequence) and not isinstance(enum, (str, bytes)):
        summary["enum"] = {
            "count": len(enum),
            "value_types": sorted({type(item).__name__ for item in enum}),
        }
    if "const" in schema:
        summary["const_type"] = type(schema["const"]).__name__
    if "default" in schema:
        summary["default_type"] = type(schema["default"]).__name__
    examples = schema.get("examples")
    if isinstance(examples, Sequence) and not isinstance(examples, (str, bytes)):
        summary["examples_count"] = len(examples)
    if "$ref" in schema:
        summary["ref_present"] = True
    return summary


def summarize_openai_tool(tool: Any) -> dict[str, Any]:
    if not isinstance(tool, Mapping):
        return {"value_type": type(tool).__name__}

    summary: dict[str, Any] = {
        "value_type": "object",
        "keys": sorted(safe_key(key) for key in tool.keys()),
    }
    tool_type = safe_identifier(tool.get("type"))
    if tool_type is not None:
        summary["type"] = tool_type

    function = tool.get("function")
    source: Mapping[str, Any] = tool
    if isinstance(function, Mapping):
        source = function
        summary["container"] = "function"
        summary["function_keys"] = sorted(safe_key(key) for key in function.keys())
    elif "function" in tool:
        summary["container"] = "invalid-function"

    name = safe_identifier(source.get("name"))
    if name is not None:
        summary["name"] = name
    elif isinstance(source.get("name"), str):
        summary["name"] = "<invalid-name>"

    if isinstance(source.get("description"), str):
        summary["description_present"] = True
    strict = source.get("strict")
    if isinstance(strict, bool):
        summary["strict"] = strict
    elif strict is not None:
        summary["strict_type"] = type(strict).__name__

    for schema_key in ("parameters", "input_schema", "schema"):
        if schema_key in source:
            summary["parameters"] = summarize_json_schema(source[schema_key])
            summary["parameters_key"] = schema_key
            break
    return summary


def summarize_tools(body: Mapping[str, Any]) -> dict[str, Any]:
    present = "tools" in body
    tools = body.get("tools")
    summary: dict[str, Any] = {
        "present": present,
        "value_type": type(tools).__name__ if present else "absent",
    }
    if not isinstance(tools, list):
        return summary

    items = [summarize_openai_tool(tool) for tool in tools[:MAX_TOOLS_LOGGED]]
    names = sorted({
        item["name"]
        for item in items
        if isinstance(item.get("name"), str)
    })
    summary.update({
        "count": len(tools),
        "items": items,
        "names": names[:MAX_TOOL_NAMES_LOGGED],
    })
    if len(tools) > MAX_TOOLS_LOGGED:
        summary["truncated"] = True
    if len(names) > MAX_TOOL_NAMES_LOGGED:
        summary["names_truncated"] = True
    return summary


def summarize_legacy_function_call(value: Any) -> dict[str, Any]:
    summary: dict[str, Any] = {"present": True, "value_type": type(value).__name__}
    if isinstance(value, str):
        if value in {"auto", "none"}:
            summary["value"] = value
        else:
            summary["value"] = "<custom-string>"
            summary["length"] = len(value)
    elif isinstance(value, Mapping):
        summary["keys"] = sorted(safe_key(key) for key in value.keys())
        name = safe_identifier(value.get("name"))
        if name is not None:
            summary["name"] = name
    return summary


def summarize_related_tool_fields(body: Mapping[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    if "parallel_tool_calls" in body:
        value = body.get("parallel_tool_calls")
        field: dict[str, Any] = {
            "present": True,
            "value_type": type(value).__name__,
        }
        if isinstance(value, bool):
            field["value"] = value
        summary["parallel_tool_calls"] = field

    if "functions" in body:
        value = body.get("functions")
        field = {
            "present": True,
            "value_type": type(value).__name__,
        }
        if isinstance(value, list):
            items = [summarize_openai_tool(tool) for tool in value[:MAX_TOOLS_LOGGED]]
            names = sorted({
                item["name"]
                for item in items
                if isinstance(item.get("name"), str)
            })
            field.update({
                "count": len(value),
                "items": items,
                "names": names[:MAX_TOOL_NAMES_LOGGED],
            })
            if len(value) > MAX_TOOLS_LOGGED:
                field["truncated"] = True
        summary["functions"] = field

    if "function_call" in body:
        summary["function_call"] = summarize_legacy_function_call(
            body.get("function_call")
        )
    return summary


def summarize_tool_choice(body: Mapping[str, Any]) -> dict[str, Any]:
    if "tool_choice" not in body:
        return {"present": False}
    value = body.get("tool_choice")
    summary: dict[str, Any] = {"present": True, "value_type": type(value).__name__}
    if isinstance(value, str):
        if value in {"auto", "none", "required"}:
            summary["value"] = value
        else:
            summary["value"] = "<custom-string>"
            summary["length"] = len(value)
    elif isinstance(value, Mapping):
        summary["keys"] = sorted(safe_key(key) for key in value.keys())
        choice_type = safe_identifier(value.get("type"))
        if choice_type is not None:
            summary["type"] = choice_type
        function = value.get("function")
        if isinstance(function, Mapping):
            function_name = safe_identifier(function.get("name"))
            if function_name is not None:
                summary["function_name"] = function_name
    return summary


def _content_block_type(item: Any) -> str:
    if not isinstance(item, Mapping):
        return "<non-object>"
    block_type = item.get("type")
    return safe_identifier(block_type) or ("<missing>" if block_type is None else "<invalid-type>")


def summarize_messages(messages: Any) -> dict[str, Any]:
    if not isinstance(messages, list):
        return {"value_type": type(messages).__name__}

    roles: Counter[str] = Counter()
    message_keys: Counter[str] = Counter()
    content_types: Counter[str] = Counter()
    content_block_types: Counter[str] = Counter()
    assistant_tool_names: set[str] = set()
    assistant_tool_call_count = 0
    assistant_tool_call_arguments = 0
    assistant_messages_with_tool_calls = 0
    tool_results_with_ids = 0
    unknown_message_keys = 0

    missing_content = object()
    for item in messages:
        if not isinstance(item, Mapping):
            roles["<non-object>"] += 1
            continue
        role = item.get("role")
        role_label = (
            role
            if isinstance(role, str) and role in STANDARD_MESSAGE_ROLES
            else "<other>"
        )
        roles[role_label] += 1
        for key in item.keys():
            if isinstance(key, str) and key in MESSAGE_FIELDS:
                message_keys[key] += 1
            else:
                unknown_message_keys += 1

        content = item.get("content", missing_content)
        if content is missing_content:
            content_types["<missing>"] += 1
        elif content is None:
            content_types["null"] += 1
        elif isinstance(content, str):
            content_types["string"] += 1
        elif isinstance(content, list):
            content_types["array"] += 1
            for block in content:
                content_block_types[_content_block_type(block)] += 1
        else:
            content_types[type(content).__name__] += 1

        if role == "tool" and isinstance(item.get("tool_call_id"), str):
            tool_results_with_ids += 1

        if role != "assistant":
            continue
        tool_calls = item.get("tool_calls")
        if not isinstance(tool_calls, list):
            continue
        assistant_messages_with_tool_calls += 1
        assistant_tool_call_count += len(tool_calls)
        for tool_call in tool_calls:
            if not isinstance(tool_call, Mapping):
                continue
            function = tool_call.get("function")
            source = function if isinstance(function, Mapping) else tool_call
            name = safe_identifier(source.get("name"))
            if name is not None:
                assistant_tool_names.add(name)
            if "arguments" in source and source.get("arguments") is not None:
                assistant_tool_call_arguments += 1

    return {
        "value_type": "array",
        "count": len(messages),
        "roles": dict(sorted(roles.items())),
        "tool_role_messages": roles.get("tool", 0),
        "tool_results_with_ids": tool_results_with_ids,
        "message_keys": sorted(message_keys),
        "unknown_message_keys": unknown_message_keys,
        "content_types": dict(sorted(content_types.items())),
        "content_block_types": dict(sorted(content_block_types.items())),
        "assistant_messages_with_tool_calls": assistant_messages_with_tool_calls,
        "assistant_tool_calls": assistant_tool_call_count,
        "assistant_tool_call_names": sorted(assistant_tool_names)[:MAX_TOOL_NAMES_LOGGED],
        "assistant_tool_call_arguments_present": assistant_tool_call_arguments,
    }


def _plain_text_content_supported(content: Any) -> bool:
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        return all(
            isinstance(item, Mapping)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
            for item in content
        )
    return False


def summarize_gateway_disposition(body: Mapping[str, Any]) -> dict[str, str]:
    messages = body.get("messages")
    message_list = messages if isinstance(messages, list) else []
    has_tool_role = any(
        isinstance(item, Mapping) and item.get("role") == "tool"
        for item in message_list
    )
    assistant_tool_messages = [
        item
        for item in message_list
        if isinstance(item, Mapping)
        and item.get("role") == "assistant"
        and isinstance(item.get("tool_calls"), list)
        and bool(item.get("tool_calls"))
    ]
    has_assistant_tool_calls = bool(assistant_tool_messages)
    assistant_tool_calls_rejected = any(
        not _plain_text_content_supported(item.get("content"))
        for item in assistant_tool_messages
    )
    return {
        "acp_prompt_format": "plain_text_transcript",
        "tools": "present_not_forwarded" if "tools" in body else "absent",
        "tool_choice": "present_not_forwarded" if "tool_choice" in body else "absent",
        "legacy_functions": "present_not_forwarded" if "functions" in body else "absent",
        "function_call": "present_not_forwarded" if "function_call" in body else "absent",
        "parallel_tool_calls": (
            "present_not_forwarded" if "parallel_tool_calls" in body else "absent"
        ),
        "assistant_tool_calls": (
            "present_rejected_before_acp"
            if assistant_tool_calls_rejected
            else "present_not_forwarded"
            if has_assistant_tool_calls
            else "absent"
        ),
        "tool_role_messages": (
            "present_rejected_before_acp" if has_tool_role else "absent"
        ),
        "response_content": "emitted",
        "response_tool_calls": "not_emitted",
    }


def summarize_user_agent(value: Any) -> dict[str, Any]:
    if not isinstance(value, str) or not value.strip():
        return {"present": False}
    without_comments = re.sub(r"\([^)]*\)", " ", value)
    products: list[str] = []
    for raw_token in without_comments.split():
        if len(products) >= 4:
            break
        product, separator, version = raw_token.partition("/")
        product_label = safe_identifier(product)
        if product_label is None or product_label.startswith("<"):
            continue
        if separator:
            version_label = safe_identifier(version)
            if version_label is not None and not version_label.startswith("<"):
                products.append(f"{product_label}/{version_label}")
                continue
        products.append(product_label)
    return {
        "present": True,
        "user_agent_products": products,
        "user_agent_comments_present": "(" in value and ")" in value,
    }


def summarize_chat_completion_request(
    body: Mapping[str, Any],
    *,
    user_agent: Any = None,
) -> dict[str, Any]:
    stream = body.get("stream")
    stream_summary: dict[str, Any] = {
        "present": "stream" in body,
        "value_type": type(stream).__name__ if "stream" in body else "absent",
    }
    if isinstance(stream, bool):
        stream_summary["value"] = stream
    top_level_keys = sorted(
        key for key in body.keys() if isinstance(key, str) and key in OPENAI_TOP_LEVEL_FIELDS
    )
    return {
        "schema_version": 1,
        "top_level_keys": top_level_keys,
        "unknown_top_level_fields": len(body) - len(top_level_keys),
        "client": summarize_user_agent(user_agent),
        "stream": stream_summary,
        "tools": summarize_tools(body),
        "tool_choice": summarize_tool_choice(body),
        "related_tool_fields": summarize_related_tool_fields(body),
        "messages": {
            "present": "messages" in body,
            **summarize_messages(body.get("messages")),
        },
        "gateway_disposition": summarize_gateway_disposition(body),
    }


def summarize_acp_transformation(
    body: Mapping[str, Any],
    messages: Sequence[Mapping[str, str]],
    prompt: str,
) -> dict[str, Any]:
    roles = Counter(item.get("role", "<missing>") for item in messages)
    dropped = []
    for capability in (
        "tools",
        "tool_choice",
        "functions",
        "function_call",
        "parallel_tool_calls",
    ):
        if capability in body:
            dropped.append(capability)
    if summarize_messages(list(body.get("messages") or [])).get("assistant_tool_calls"):
        dropped.append("assistant_tool_calls")
    return {
        "prompt_format": "plain_text_transcript",
        "prompt_chars": len(prompt),
        "messages_in_prompt": len(messages),
        "roles_in_prompt": dict(sorted(roles.items())),
        "tools_forwarded": False,
        "tool_choice_forwarded": False,
        "assistant_tool_calls_forwarded": False,
        "tool_results_forwarded": False,
        "response_tool_calls_supported": False,
        "dropped_capabilities": dropped,
    }


def summarize_capability_tree(value: Any, *, depth: int = 0) -> dict[str, Any]:
    if depth > 5:
        return {"truncated": True}
    result: dict[str, Any] = {"present": True}
    if isinstance(value, Mapping):
        items = value.items()
    else:
        fields = getattr(type(value), "model_fields", {})
        items = ((field, getattr(value, field, None)) for field in fields)
    for key, child in items:
        if key == "field_meta" or str(key).startswith("_"):
            continue
        key_label = safe_key(key)
        if child is None or isinstance(child, bool):
            result[key_label] = child
        elif isinstance(child, Mapping) or getattr(type(child), "model_fields", None):
            result[key_label] = summarize_capability_tree(child, depth=depth + 1)
        elif isinstance(child, Sequence) and not isinstance(child, (str, bytes, bytearray)):
            result[key_label] = {"type": "array", "length": len(child)}
        else:
            result[key_label] = {"type": type(child).__name__}
    return result


def summarize_acp_initialize_response(response: Any) -> dict[str, Any]:
    capabilities = getattr(response, "agent_capabilities", None)
    auth_methods = getattr(response, "auth_methods", None)
    protocol_version = getattr(response, "protocol_version", None)
    return {
        "protocol_version": protocol_version if isinstance(protocol_version, int) else None,
        "agent_info_present": getattr(response, "agent_info", None) is not None,
        "auth_method_count": len(auth_methods) if isinstance(auth_methods, list) else 0,
        "agent_capabilities": (
            summarize_capability_tree(capabilities)
            if capabilities is not None
            else None
        ),
    }


def acp_event_name(update: Any) -> str:
    event = safe_identifier(getattr(update, "session_update", None))
    return event or type(update).__name__


def summarize_acp_update(update: Any) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "event": acp_event_name(update),
        "class": type(update).__name__,
    }
    fields = getattr(update, "model_fields_set", ())
    if fields:
        summary["fields"] = sorted(
            safe_key(field) for field in fields if isinstance(field, str)
        )
    for attribute in ("kind", "status", "type", "stop_reason", "severity"):
        value = getattr(update, attribute, None)
        if isinstance(value, str):
            summary[attribute] = safe_identifier(value) or "<invalid-value>"
    name = getattr(update, "name", None)
    if isinstance(name, str):
        summary["name"] = safe_identifier(name) or "<invalid-name>"

    content = getattr(update, "content", None)
    if isinstance(content, list):
        content_types = []
        for item in content:
            if isinstance(item, Mapping):
                item_type = item.get("type")
            else:
                item_type = getattr(item, "type", None)
            content_types.append(safe_identifier(item_type) or type(item).__name__)
        summary["content_types"] = sorted(set(content_types))
    elif content is not None:
        if isinstance(content, Mapping):
            content_type = content.get("type")
            text = content.get("text")
        else:
            content_type = getattr(content, "type", None)
            text = getattr(content, "text", None)
        summary["content_type"] = safe_identifier(content_type) or type(content).__name__
        if isinstance(text, str):
            summary["content_length"] = len(text)

    for attribute in ("raw_input", "raw_output"):
        value = getattr(update, attribute, None)
        if value is not None:
            summary[f"{attribute}_shape"] = summarize_value_shape(value)
    return summary
