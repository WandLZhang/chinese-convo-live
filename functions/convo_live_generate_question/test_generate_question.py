"""Unit and live tests for convo_live_generate_question/main.py.

Run from this directory (in a venv with requirements.txt installed):
    PROJECT_ID=your-gcp-project RUN_LIVE_TESTS=1 python -m unittest test_generate_question -v
"""
import os
import unittest

import flask
from google.genai.types import ThinkingLevel

import main


TOPIC_QUOTE_PAYLOAD = {
    "personalContext": "",
    "word": "栽培",
    "isOpener": True,
    "language": "mandarin",
    "contextQuote": {
        "sentDate": "2026-12-11",
        "preview": False,
        "link": None,
        "chat": "Family Chat",
        "title": "Belt test kick",
        "partner": None,
        "source": "signal",
        "messages": [
            {"sentDate": "2026-12-11", "to": None, "sender": "Alex", "text": "Belt test currently"},
            {"text": "That is a good kick!", "sentDate": "2026-12-11", "sender": "Sam", "to": None},
        ],
        "replyTo": None,
        "sender": "Sam",
        "text": "Alex: Belt test currently\nSam: That is a good kick!",
        "to": None,
    },
    "conversationContext": "",
    "alt": None,
    "today": "2026-12-13",
}


class GenerateQuestionConfigTests(unittest.TestCase):
    def test_config_leaves_headroom_for_thinking_tokens(self):
        cfg = main._gen_config("sys", main.MAX_TOKENS)
        self.assertGreaterEqual(cfg.max_output_tokens, 4096)
        self.assertIsNotNone(cfg.thinking_config)
        self.assertEqual(cfg.thinking_config.thinking_level, ThinkingLevel.LOW)

    def test_build_prompt_includes_example_sentence_anchor_mandarin_and_cantonese(self):
        prompt_m, _ = main.build_prompt(
            "沉沦", None, "mandarin", "", "", example_sentence="我在沉沦的时候暴饮暴食"
        )
        self.assertIn("我在沉沦的时候暴饮暴食", prompt_m)

        prompt_c, _ = main.build_prompt(
            "沉沦", None, "cantonese", "", "", example_sentence="唔好再沉淪落去啦"
        )
        self.assertIn("唔好再沉淪落去啦", prompt_c)

        prompt_plain, _ = main.build_prompt("沉沦", None, "mandarin", "", "")
        self.assertNotIn("参考语境", prompt_plain)
        self.assertIn("不超过30个字", prompt_plain)
        self.assertNotIn("就算要绕个弯", prompt_plain)

        prompt_c_plain, _ = main.build_prompt("沉沦", None, "cantonese", "", "", quote=TOPIC_QUOTE_PAYLOAD["contextQuote"])
        self.assertIn("唔超過30字", prompt_c_plain)
        self.assertNotIn("就算要拗個彎", prompt_c_plain)


@unittest.skipUnless(os.getenv("RUN_LIVE_TESTS") == "1", "Set RUN_LIVE_TESTS=1 to hit live Vertex AI")
class GenerateQuestionLiveTests(unittest.TestCase):
    def test_live_stream_handler_with_topic_quote_payload(self):
        app = flask.Flask(__name__)
        with app.test_request_context(json=TOPIC_QUOTE_PAYLOAD, method="POST"):
            resp = main.convo_live_generate_question(flask.request)
            self.assertEqual(resp.status_code, 200)
            body = resp.get_data(as_text=True)
        final = body.split(main.RETRY_MARK)[-1].strip()
        self.assertTrue(final, f"expected non-empty sentence, got raw={body!r}")
        self.assertTrue(main.has_target(final, "栽培"), f"missing target in {final!r}")

    def test_live_rewrite_with_non_empty_first_sentence(self):
        system, target = main.build_prompt(
            "栽培", None, "mandarin", "", "", quote=TOPIC_QUOTE_PAYLOAD["contextQuote"], today="2026-12-13"
        )
        fixed = main._gen_rewrite(system, "开始。", "你看了群里的视频吗？", target, "mandarin", main.MAX_TOKENS)
        self.assertTrue(fixed, "expected non-empty rewrite")
        self.assertTrue(main.has_target(fixed, target), f"missing target in rewrite {fixed!r}")


if __name__ == "__main__":
    unittest.main()
