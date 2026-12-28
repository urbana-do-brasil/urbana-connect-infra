import unittest
from unittest.mock import Mock, patch

import operate


class FinanceSecretTest(unittest.TestCase):
    def load(self, *tokens):
        values = {"ASAAS_API_KEY": "$aact_hmlg_test", "ASAAS_WEBHOOK_TOKEN": "a" * 64,
                  "BRIEFING_ARCHITECT_TOKEN": "c" * 64,
                  "OPERATOR_PANEL_API_TOKEN": "b" * 64}
        rows = [dict(key=k, value=v, projectId="1") for k, v in values.items()]
        rows.extend(dict(key="URBANA_FINANCE_TOKEN", value=t, projectId="1") for t in tokens)
        token_file = Mock()
        token_file.read_text.return_value = "fixture"
        with patch.object(operate, "read_bitwarden", side_effect=[[dict(name="qa", id="1")], rows]):
            return operate.load_secrets("bws", token_file, "qa")

    def test_optional_and_exclusive(self):
        loaded = self.load()
        self.assertNotIn("URBANA_FINANCE_TOKEN", loaded)
        self.assertNotIn("OPERATOR_PANEL_API_TOKEN", loaded)
        self.assertEqual("d" * 64, self.load("d" * 64)["URBANA_FINANCE_TOKEN"])
        for tokens in [("bad",), ("c" * 64,), ("a" * 64,), ("d" * 64, "e" * 64)]:
            with self.subTest(tokens=tokens), self.assertRaises(RuntimeError):
                self.load(*tokens)
