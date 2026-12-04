import os
import unittest
from unittest.mock import patch

import review_config as config


@patch.dict(os.environ, {}, clear=True)
class ReviewConfigTests(unittest.TestCase):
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
