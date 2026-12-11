"""`.github/scripts/redact_secrets.py` 테스트 (python3 -m unittest discover -s tests)."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / ".github" / "scripts"))

import redact_secrets as rs  # noqa: E402

GH = "ghs_" + "A1b2C3d4" * 5
KEY = "sk-cp-" + "x9Y8z7W6" * 3
# 2026-12 설치 토큰 형식: ghs_<숫자>_<JWT 헤더>.<payload>.<서명> (run 48808299238)
GH_DOTTED = ("ghs_3728583_eyJhbGciOiJFUzI1NiIsInR5cCI6IkpXVCJ9"
             ".eyJhdWQiOiJhdXRobmQiLCJjdHgiOiJ5UzBxYWVYbTRSeFZ5" + "V1BJdXc3N2RaUmRabXJk" * 6
             + ".XKdL8ugX9XoOF-YFEk3iur005HoFRzP4go4zT0MddHiS29Uz9q_s5SPwd8hrFkFDYrxt34IlFl7rrefEygNWiA")


class RedactTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_jsonl_transcript_stays_valid_and_tokens_gone(self):
        event = {"item": {"toolCall": {"input": {"command": f"cat > t.env <<'E'\nGITHUB_TOKEN={GH}\nE"},
                                       "output": {"text": f"GITHUB_TOKEN={GH}"}}}}
        f = self.root / "logs" / "t.jsonl"
        f.parent.mkdir()
        f.write_text(json.dumps(event) + "\n" + json.dumps({"k": KEY}) + "\n")
        hits = rs.redact_dir(self.root, [])
        self.assertEqual(hits, {"logs/t.jsonl": 3})
        text = f.read_text()
        self.assertNotIn(GH, text)
        self.assertNotIn(KEY, text)
        for line in text.splitlines():
            json.loads(line)

    def test_basic_auth_url_credential_and_literal_env(self):
        b64 = "eC1hY2Nlc3MtdG9rZW46c2VjcmV0dmFsdWU="
        f = self.root / "a.log"
        f.write_text(f"AUTHORIZATION: basic {b64}\nhttps://x-access-token:supersecret1@github.com/a/b\nplain-literal-123\n")
        rs.redact_dir(self.root, ["plain-literal-123"])
        text = f.read_text()
        self.assertNotIn(b64, text)
        self.assertNotIn("supersecret1", text)
        self.assertNotIn("plain-literal-123", text)
        self.assertIn("https://x-access-token:<redacted:url-credential>@github.com", text)

    def test_other_provider_keys(self):
        anthropic = "sk-ant-api03-" + "Q1w2E3r4" * 4
        glm = "0123456789abcdef" * 2 + ".AbCdEfGhIjKlMnOp"
        sha = "0123456789abcdef0123456789abcdef01234567"  # 커밋 SHA는 가리지 않는다
        f = self.root / "k.log"
        f.write_text(f"ANTHROPIC_API_KEY={anthropic}\nGLM_API_KEY={glm}\ncommit {sha}\n")
        self.assertEqual(rs.redact_dir(self.root, []), {"k.log": 2})
        text = f.read_text()
        self.assertIn("<redacted:anthropic-key>", text)
        self.assertIn("<redacted:glm-key>", text)
        self.assertIn(sha, text)

    def test_dotted_installation_token_is_redacted_whole(self):
        text = f"# Permissions: contents=write\nGITHUB_TOKEN={GH_DOTTED}\nnext line"
        out, n = rs.redact_text(text, [])
        self.assertEqual(n, 1)
        self.assertEqual(out, "# Permissions: contents=write\nGITHUB_TOKEN=<redacted:github-token>\nnext line")
        for part in GH_DOTTED.split(".")[1:]:
            self.assertNotIn(part, out)

    def test_dotted_token_inside_json_and_shell_quotes(self):
        text = json.dumps({"cmd": f"printf '%s' '{GH_DOTTED}' > /tmp/t", "url": f"https://x-access-token:{GH_DOTTED}@github.com"})
        out, _ = rs.redact_text(text, [])
        self.assertNotIn("XKdL8ugX9XoOF", out)
        self.assertNotIn("eyJhdWQiOiJhdXRobmQi", out)
        json.loads(out)

    def test_sentence_ending_period_is_kept(self):
        out, _ = rs.redact_text(f"token {GH}. Next sentence.", [])
        self.assertEqual(out, "token <redacted:github-token>. Next sentence.")

    def test_binary_and_clean_files_untouched(self):
        (self.root / "b.bin").write_bytes(b"\0\1" + GH.encode())
        (self.root / "c.txt").write_text("nothing here")
        self.assertEqual(rs.redact_dir(self.root, []), {})


if __name__ == "__main__":
    unittest.main()
