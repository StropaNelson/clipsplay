import unittest

from devin_gateway.openai_compat import (
    RequestError,
    find_session_id,
    parse_messages,
    task_prompt,
)


class OpenAICompatTests(unittest.TestCase):
    def test_parse_and_render_messages(self):
        messages = parse_messages({
            "messages": [
                {"role": "system", "content": "Use tests"},
                {"role": "user", "content": "Fix it"},
            ]
        })
        self.assertEqual(task_prompt(messages), "System:\nUse tests\n\nUser:\nFix it")

    def test_extract_session_marker(self):
        messages = parse_messages({
            "messages": [
                {"role": "assistant", "content": "Done\n\nACP session ID: acp-abc123"},
                {"role": "user", "content": "Continue"},
            ]
        })
        self.assertEqual(find_session_id({}, messages), "acp-abc123")

    def test_reject_invalid_session_id(self):
        messages = parse_messages({"messages": [{"role": "user", "content": "Hi"}]})
        with self.assertRaises(RequestError):
            find_session_id({"session_id": "../bad"}, messages)

    def test_reject_image_content(self):
        with self.assertRaises(RequestError):
            parse_messages({"messages": [{
                "role": "user",
                "content": [{"type": "image_url", "image_url": {"url": "https://example.test/x.png"}}],
            }]})

    def test_requires_user_message(self):
        with self.assertRaises(RequestError):
            parse_messages({"messages": [{"role": "system", "content": "Only system"}]})

    def test_tool_role_is_not_part_of_the_plain_text_contract(self):
        with self.assertRaises(RequestError):
            parse_messages({
                "messages": [
                    {"role": "user", "content": "Edit a file"},
                    {"role": "tool", "tool_call_id": "call-1", "content": "tool result"},
                ]
            })


if __name__ == "__main__":
    unittest.main()
