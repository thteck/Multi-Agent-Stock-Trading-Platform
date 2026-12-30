import os
import unittest
from unittest.mock import patch

import review_config as config


@patch.dict(os.environ, {}, clear=True)
class ReviewConfigTests(unittest.TestCase):
    @patch("review_config.ENV")
    def test_langfuse_file_and_process_precedence(self, env):
        env.read_text.return_value = (
            'export LANGFUSE_PUBLIC_KEY="pk-test" # local\n'
            "LANGFUSE_SECRET_KEY='sk-test'\n"
            "LANGFUSE_BASE_URL=https://example.org/\nBROKER_MODE=live")
        self.assertEqual(config.langfuse_settings(), ("https://example.org", "pk-test", "sk-test"))
        self.assertNotIn("BROKER_MODE", os.environ)
        os.environ.update(LANGFUSE_HOST="https://localhost:443", LANGFUSE_PUBLIC_KEY="override")
        self.assertEqual(config.langfuse_settings(), ("https://localhost:443", "override", "sk-test"))
        os.environ["LANGFUSE_BASE_URL"] = ""
        self.assertIsNone(config.langfuse_settings())

    @patch("review_config.ENV")
    def test_langfuse_opt_out_and_incomplete_keys(self, env):
        env.read_text.return_value = "LANGFUSE_HOST=https://example.org\nLANGFUSE_TRACING_ENABLED=false"
        os.environ.update(LANGFUSE_PUBLIC_KEY="pk-test", LANGFUSE_SECRET_KEY="sk-test")
        self.assertIsNone(config.langfuse_settings())
        os.environ["LANGFUSE_TRACING_ENABLED"] = "true"
        self.assertIsNotNone(config.langfuse_settings())
        for key in ("", "$(echo dummy)", "abc:def", "value\nextra"):
            os.environ["LANGFUSE_SECRET_KEY"] = key
            self.assertIsNone(config.langfuse_settings())

    @patch("review_config.ENV")
    def test_langfuse_requires_explicit_https_origin(self, env):
        env.read_text.side_effect = FileNotFoundError
        os.environ.update(LANGFUSE_PUBLIC_KEY="pk-test", LANGFUSE_SECRET_KEY="sk-test")
        self.assertIsNone(config.langfuse_settings())
        os.environ["LANGFUSE_HOST"] = "https://example.org"
        self.assertIsNotNone(config.langfuse_settings())
        for url in ("http://example.org", "https://user@example.org", "https://example.org/path",
                    "https://example.org?q", "https://example.org#frag", "https://example.org:99999"):
            with self.subTest(url=url):
                os.environ["LANGFUSE_HOST"] = url
                self.assertIsNone(config.langfuse_settings())

    @patch("review_config.ENV")
    def test_trace_opt_out_and_precedence(self, env):
        env.read_text.return_value = ""
        self.assertTrue(config.tracing_enabled())
        env.read_text.return_value = "export OPENAI_AGENTS_DISABLE_TRACING='1' # local"
        self.assertFalse(config.tracing_enabled())
        os.environ["OPENAI_AGENTS_DISABLE_TRACING"] = "0"
        self.assertTrue(config.tracing_enabled())
        os.environ["OPENAI_AGENTS_DISABLE_TRACING"] = "unexpected"
        self.assertFalse(config.tracing_enabled())

    @patch("review_config.ENV")
    def test_export_quotes_and_environment_precedence(self, env):
        env.read_text.return_value = 'export OPENAI_API_KEY="dummy" # comment\nBROKER_MODE=live'
        self.assertEqual(config.settings(), ("dummy", config.DEFAULT_MODEL))
        self.assertNotIn("BROKER_MODE", os.environ)
        os.environ["OPENAI_API_KEY"] = ""
        self.assertFalse(config.settings()[0])

    @patch("review_config.ENV")
    def test_no_shell_expansion_or_key_as_model(self, env):
        env.read_text.return_value = 'OPENAI_API_KEY=$(echo dummy)'
        self.assertFalse(config.settings()[0])
        env.read_text.return_value = 'OPENAI_API_KEY=dummy\nOPENAI_MODEL=sk-secret'
        self.assertEqual(config.settings(), ("", config.DEFAULT_MODEL))
