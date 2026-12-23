from __future__ import annotations

import json
import unittest

from acp.schema import (
    AgentCapabilities,
    AgentMessageChunk,
    InitializeResponse,
    PromptCapabilities,
    SessionCapabilities,
    SessionStatusCapabilities,
    TextContentBlock,
    ToolCallStart,
)

from devin_gateway.diagnostics import (
    safe_identifier,
    summarize_acp_initialize_response,
    summarize_acp_transformation,
    summarize_acp_update,
    summarize_chat_completion_request,
    summarize_json_schema,
    summarize_user_agent,
)


class OpenAIRequestDiagnosticsTests(unittest.TestCase):
    def test_tool_names_and_schema_shapes_are_logged_without_private_values(self) -> None:
        private_user_message = "PRIVATE-USER-MESSAGE-6100"
        private_tool_description = "PRIVATE-TOOL-DESCRIPTION-6101"
        private_schema_description = "PRIVATE-SCHEMA-DESCRIPTION-6102"
        private_file_content = "PRIVATE-FILE-CONTENT-6103"
        private_enum_value = "PRIVATE-ENUM-VALUE-6104"
        body = {
            "model": "devin",
            "stream": False,
            "messages": [{"role": "user", "content": private_user_message}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "synthetic_diagnostic_tool",
                        "description": private_tool_description,
                        "strict": True,
                        "parameters": {
                            "type": "object",
                            "description": private_schema_description,
                            "properties": {
                                "path": {
                                    "type": "string",
                                    "description": "PRIVATE-PATH-DESCRIPTION-6105",
                                },
                                "contents": {
                                    "type": "string",
                                    "default": private_file_content,
                                },
                                "mode": {
                                    "type": "string",
                                    "enum": [private_enum_value, "safe-mode"],
                                },
                            },
                            "required": ["path", "contents"],
                            "additionalProperties": False,
                        },
                    },
                }
            ],
            "tool_choice": {
                "type": "function",
                "function": {"name": "synthetic_diagnostic_tool"},
            },
        }

        summary = summarize_chat_completion_request(body)
        serialized = json.dumps(summary, sort_keys=True)

        self.assertEqual(summary["stream"], {"present": True, "value": False, "value_type": "bool"})
        self.assertEqual(summary["tools"]["count"], 1)
        self.assertEqual(summary["tools"]["names"], ["synthetic_diagnostic_tool"])
        self.assertEqual(summary["tool_choice"]["function_name"], "synthetic_diagnostic_tool")
        self.assertEqual(
            summary["gateway_disposition"]["tools"],
            "present_not_forwarded",
        )
        self.assertEqual(
            summary["gateway_disposition"]["response_tool_calls"],
            "not_emitted",
        )

        properties = summary["tools"]["items"][0]["parameters"]["properties"]
        self.assertEqual([item["name"] for item in properties], ["contents", "mode", "path"])
        self.assertEqual(properties[0]["schema"]["type"], "string")
        self.assertEqual(properties[0]["schema"]["default_type"], "str")
        self.assertEqual(properties[1]["schema"]["enum"]["count"], 2)
        self.assertNotIn(private_user_message, serialized)
        self.assertNotIn(private_tool_description, serialized)
        self.assertNotIn(private_schema_description, serialized)
        self.assertNotIn(private_file_content, serialized)
        self.assertNotIn(private_enum_value, serialized)
        self.assertNotIn("safe-mode", serialized)

    def test_tool_results_and_prior_tool_calls_are_counted_without_arguments(self) -> None:
        private_arguments = (
            '{"path":"PRIVATE-PATH-6200","content":"PRIVATE-COMMAND-CONTENT-6201"}'
        )
        private_tool_result = "PRIVATE-TOOL-RESULT-6202"
        body = {
            "private_custom_top_level_key_6203": "PRIVATE-TOP-LEVEL-VALUE-6204",
            "messages": [
                {"role": "user", "content": "initial request"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-private-id",
                            "type": "function",
                            "function": {
                                "name": "synthetic_history_tool",
                                "arguments": private_arguments,
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call-private-id",
                    "content": private_tool_result,
                    "private_custom_message_key_6205": "PRIVATE-MESSAGE-FIELD-6206",
                },
            ]
        }

        summary = summarize_chat_completion_request(body)
        messages = summary["messages"]
        serialized = json.dumps(summary, sort_keys=True)

        self.assertEqual(messages["roles"], {"assistant": 1, "tool": 1, "user": 1})
        self.assertEqual(messages["tool_role_messages"], 1)
        self.assertEqual(messages["tool_results_with_ids"], 1)
        self.assertEqual(messages["assistant_messages_with_tool_calls"], 1)
        self.assertEqual(messages["assistant_tool_calls"], 1)
        self.assertEqual(messages["assistant_tool_call_names"], ["synthetic_history_tool"])
        self.assertEqual(messages["assistant_tool_call_arguments_present"], 1)
        self.assertEqual(messages["content_types"], {"null": 1, "string": 2})
        self.assertEqual(
            summary["gateway_disposition"]["assistant_tool_calls"],
            "present_rejected_before_acp",
        )
        self.assertEqual(messages["unknown_message_keys"], 1)
        self.assertEqual(summary["unknown_top_level_fields"], 1)
        self.assertNotIn("private_custom_top_level_key_6203", serialized)
        self.assertNotIn("PRIVATE-TOP-LEVEL-VALUE-6204", serialized)
        self.assertNotIn("private_custom_message_key_6205", serialized)
        self.assertNotIn("PRIVATE-MESSAGE-FIELD-6206", serialized)
        self.assertNotIn(private_arguments, serialized)
        self.assertNotIn("PRIVATE-PATH-6200", serialized)
        self.assertNotIn("PRIVATE-COMMAND-CONTENT-6201", serialized)
        self.assertNotIn(private_tool_result, serialized)
        self.assertNotIn("call-private-id", serialized)

    def test_legacy_function_contract_is_summarized_without_private_values(self) -> None:
        private_description = "PRIVATE-LEGACY-DESCRIPTION-6250"
        body = {
            "messages": [{"role": "user", "content": "hello"}],
            "parallel_tool_calls": False,
            "functions": [
                {
                    "name": "legacy_synthetic_tool",
                    "description": private_description,
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                    },
                }
            ],
            "function_call": {"name": "legacy_synthetic_tool"},
        }

        summary = summarize_chat_completion_request(body)
        related = summary["related_tool_fields"]
        serialized = json.dumps(summary, sort_keys=True)

        self.assertEqual(related["parallel_tool_calls"]["value"], False)
        self.assertEqual(related["functions"]["names"], ["legacy_synthetic_tool"])
        self.assertEqual(related["function_call"]["name"], "legacy_synthetic_tool")
        self.assertEqual(summary["tools"]["present"], False)
        self.assertEqual(
            summary["gateway_disposition"]["legacy_functions"],
            "present_not_forwarded",
        )
        self.assertEqual(
            summary["gateway_disposition"]["parallel_tool_calls"],
            "present_not_forwarded",
        )
        self.assertNotIn(private_description, serialized)

    def test_user_agent_summary_keeps_product_names_but_not_comments_or_tokens(self) -> None:
        private_comment = "PRIVATE-DEVICE-COMMENT-6260"
        token_like_user_agent_part = "xoxb-123456789012-abcdefghijkl"
        summary = summarize_user_agent(
            f"SyntheticClient/1.2 ({private_comment}) python-httpx/0.27 {token_like_user_agent_part}"
        )
        serialized = json.dumps(summary, sort_keys=True)

        self.assertTrue(summary["present"])
        self.assertEqual(
            summary["user_agent_products"],
            ["SyntheticClient/1.2", "python-httpx/0.27"],
        )
        self.assertTrue(summary["user_agent_comments_present"])
        self.assertNotIn(private_comment, serialized)
        self.assertNotIn(token_like_user_agent_part, serialized)

    def test_schema_summary_redacts_sensitive_field_names_and_never_logs_values(self) -> None:
        secret_value = "sk-test-secret-value-1234567890"
        summary = summarize_json_schema({
            "type": "object",
            "properties": {
                "api_key": {"type": "string", "default": secret_value},
                "authorization": {"type": "string"},
                "path": {"type": "string"},
            },
        })
        serialized = json.dumps(summary, sort_keys=True)
        self.assertIn("<sensitive-field>", serialized)
        self.assertIn("path", serialized)
        self.assertNotIn("api_key", serialized)
        self.assertNotIn("authorization", serialized)
        self.assertNotIn(secret_value, serialized)
        for token_like_name in (
            secret_value,
            "xoxb-123456789012-abcdefghijkl",
            "glpat-abcdefghijklmnop",
        ):
            with self.subTest(token_like_name=token_like_name[:12]):
                self.assertEqual(safe_identifier(token_like_name), "<redacted-name>")

    def test_acp_transformation_summary_records_dropped_capabilities_only(self) -> None:
        private_prompt_text = "PRIVATE-PROMPT-TEXT-6300"
        body = {
            "messages": [{"role": "user", "content": private_prompt_text}],
            "tools": [{"type": "function", "function": {"name": "synthetic_diagnostic_tool"}}],
            "tool_choice": "auto",
        }
        summary = summarize_acp_transformation(
            body,
            [{"role": "user", "content": private_prompt_text}],
            f"User:\n{private_prompt_text}",
        )
        serialized = json.dumps(summary, sort_keys=True)
        self.assertEqual(summary["prompt_format"], "plain_text_transcript")
        self.assertFalse(summary["tools_forwarded"])
        self.assertFalse(summary["tool_choice_forwarded"])
        self.assertFalse(summary["assistant_tool_calls_forwarded"])
        self.assertFalse(summary["tool_results_forwarded"])
        self.assertFalse(summary["response_tool_calls_supported"])
        self.assertEqual(summary["dropped_capabilities"], ["tools", "tool_choice"])
        self.assertNotIn(private_prompt_text, serialized)


class ACPEventDiagnosticsTests(unittest.TestCase):
    def test_initialize_capability_summary_records_presence_and_booleans_only(self) -> None:
        response = InitializeResponse(
            protocol_version=1,
            agent_capabilities=AgentCapabilities(
                load_session=False,
                prompt_capabilities=PromptCapabilities(
                    image=False,
                    audio=False,
                    embedded_context=True,
                ),
                session_capabilities=SessionCapabilities(
                    status=SessionStatusCapabilities(),
                ),
            ),
        )

        summary = summarize_acp_initialize_response(response)
        capabilities = summary["agent_capabilities"]

        self.assertEqual(summary["protocol_version"], 1)
        self.assertEqual(summary["auth_method_count"], 0)
        self.assertFalse(capabilities["load_session"])
        self.assertTrue(capabilities["prompt_capabilities"]["present"])
        self.assertFalse(capabilities["prompt_capabilities"]["image"])
        self.assertTrue(capabilities["prompt_capabilities"]["embedded_context"])
        self.assertTrue(capabilities["session_capabilities"]["status"]["present"])
        self.assertNotIn("field_meta", json.dumps(summary, sort_keys=True))

    def test_tool_event_summary_has_type_kind_name_and_field_shape_without_arguments(self) -> None:
        private_file_content = "PRIVATE-ACP-FILE-CONTENT-6400"
        private_path = "/private/project/PRIVATE-FILE-6401.txt"
        update = ToolCallStart(
            tool_call_id="private-tool-call-id",
            title="PRIVATE TITLE 6402",
            name="write_text_file",
            kind="edit",
            status="pending",
            raw_input={
                "path": private_path,
                "contents": private_file_content,
                "token": "PRIVATE-TOKEN-VALUE-6403",
            },
        )

        summary = summarize_acp_update(update)
        serialized = json.dumps(summary, sort_keys=True)

        self.assertEqual(summary["event"], "tool_call")
        self.assertEqual(summary["class"], "ToolCallStart")
        self.assertEqual(summary["kind"], "edit")
        self.assertEqual(summary["status"], "pending")
        self.assertEqual(summary["name"], "write_text_file")
        self.assertIn("raw_input_shape", summary)
        self.assertNotIn(private_file_content, serialized)
        self.assertNotIn(private_path, serialized)
        self.assertNotIn("PRIVATE-TOKEN-VALUE-6403", serialized)
        self.assertNotIn("private-tool-call-id", serialized)
        self.assertNotIn("PRIVATE TITLE 6402", serialized)

    def test_agent_message_event_summary_has_type_and_length_without_text(self) -> None:
        private_text = "PRIVATE-AGENT-MESSAGE-6500"
        update = AgentMessageChunk(content=TextContentBlock(text=private_text))
        summary = summarize_acp_update(update)
        serialized = json.dumps(summary, sort_keys=True)

        self.assertEqual(summary["event"], "agent_message_chunk")
        self.assertEqual(summary["content_type"], "text")
        self.assertEqual(summary["content_length"], len(private_text))
        self.assertNotIn(private_text, serialized)


if __name__ == "__main__":
    unittest.main()
