"""`.github/scripts/request_manual_approval.py` 테스트. GitHub는 가짜 서버, 기록 브랜치는 로컬 bare 레포로 대신한다."""

import base64
import contextlib
import datetime as dt
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / ".github" / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import mcp_call  # noqa: E402
import request_manual_approval as rma  # noqa: E402
import select_execute_target as sxt  # noqa: E402
from test_select_execute_target import CTX, SHA, SHA2, FakeGitHub, Fixture, status  # noqa: E402

NOW = dt.datetime(2026, 12, 25, 11, 0, tzinfo=dt.timezone.utc)
MANUAL = {"sha": SHA, "context": CTX}
KEY = f"dlddu/app@{SHA}:{CTX}"
JUDGE = """import os, sys
if "GITHUB_TOKEN" in os.environ: sys.exit(9)
hits = [p for p in sys.stdin.read().split() if p.startswith("docs/")]
for p in hits: print("MA1\\t" + p)
sys.exit(1 if hits else 0)
"""
POLICY = "| ID | 대상 | 이유 |\n|---|---|---|\n| MA1 | 제품 문서 — `docs/` 의 모든 변경 | 결정 원본 |\n"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.fx, self.gh = Fixture(self.tmp), FakeGitHub()
        self.addCleanup(self.gh.close)

    def pr(self, number=1, *, mergeable=True, head=SHA, files=("docs/a.md",), **kw):
        self.gh.pr("dlddu/app", number, head=head, **kw)
        body = self.gh.routes[f"/repos/dlddu/app/pulls/{number}"][1]
        body.update(mergeable=mergeable, title="문서를 고친다", base={"ref": "main"})
        self.gh.statuses("dlddu/app", head, [])
        self.gh.routes[f"/repos/dlddu/app/pulls/{number}/files?per_page=100&page=1"] = (
            200, [{"filename": f, "additions": 2, "deletions": 1} for f in files])
        self.gh.routes[f"/repos/dlddu/app/compare/main...{head}"] = (200, {"behind_by": 7})

    def judge(self, code=JUDGE):
        for path, text in ((rma.JUDGE, code), (rma.POLICY, POLICY)):
            self.gh.routes[f"/repos/dlddu/app/contents/{path}?ref=main"] = (
                200, {"encoding": "base64", "content": base64.b64encode(text.encode()).decode()})

    def select(self, state=None, **kw):
        self.fx.write()
        args = {"target": None, "force": False, "daily_limit": 5, "now": NOW, "sleep": lambda s: None, **kw}
        payload, notes = rma.select(self.fx.repo, state or {}, sxt.GitHub(api=self.gh.url), **args)
        return payload, "\n".join(notes)


class SelectTest(Base):
    def test_payload_carries_matched_rule_and_pr(self):
        self.pr(files=("docs/a.md", "src/b.go"))
        self.judge()
        t = self.fx.task("tbm_a", "rct_1", pr="dlddu/app/pull/1", manual=MANUAL, reviewed_at="2026-12-20T00:00:00Z")
        t["attempts"][0]["plan"]["riskLevel"] = "low"
        t["attempts"][0]["review"]["reason"] = "승인한다.\n허용한 차이: 숨길 내용"
        payload, _ = self.select()
        self.assertEqual((payload["key"], payload["target"]), (KEY, "tbm_a/rct_1"))
        a = payload["arguments"]
        self.assertEqual((a["repository"], a["sha"], a["context"], a["state"]), ("dlddu/app", SHA, CTX, "success"))
        self.assertTrue(a["description"].startswith("수동 승인"))
        for text in ("문서를 고친다", "MA1 제품 문서: docs/a.md", "파일 2개 +4/-2", "[위험도] low", "리뷰 5일 전",
                     "7커밋 앞섬", "승인한다."):
            self.assertIn(text, a["explanation"])
        self.assertNotIn("숨길 내용", a["explanation"])

    def test_explanation_fits_limit(self):
        self.pr(files=tuple(f"docs/{'x' * 200}{i}.md" for i in range(90)))
        self.judge()
        t = self.fx.task("tbm_a", "rct_1", pr="dlddu/app/pull/1", manual=MANUAL)
        t["attempts"][0]["review"]["reason"] = "가" * 9000
        text = self.select()[0]["arguments"]["explanation"]
        self.assertLessEqual(len(text), rma.EXPLANATION_MAX)
        self.assertIn("[승인하면]", text)

    def test_missing_or_broken_judge_is_stated(self):
        self.pr()
        self.fx.task("tbm_a", "rct_1", pr="dlddu/app/pull/1", manual=MANUAL)
        self.assertIn("확인하지 못함", self.select()[0]["arguments"]["explanation"])
        self.judge("import sys; sys.exit(2)")
        self.assertIn("종료 코드 2", self.select()[0]["arguments"]["explanation"])

    def test_oldest_review_first(self):
        self.pr(1)
        self.pr(2, head=SHA2)
        self.fx.task("tbm_a", "rct_new", pr="dlddu/app/pull/1", manual=MANUAL, reviewed_at="2026-12-20T00:00:00Z")
        self.fx.task("tbm_b", "rct_old", pr="dlddu/app/pull/2", manual={**MANUAL, "sha": SHA2},
                     reviewed_at="2026-12-10T00:00:00Z")
        self.assertEqual(self.select()[0]["target"], "tbm_b/rct_old")

    def test_not_requestable(self):
        cases = {
            "충돌": dict(mergeable=False), "아직 알 수 없음": dict(mergeable=None),
            "바뀜": dict(head=SHA2), "머지됨": dict(merged=True), "open 아님": dict(state="closed"),
        }
        self.fx.task("tbm_a", "rct_1", pr="dlddu/app/pull/1", manual=MANUAL)
        for expected, kw in cases.items():
            with self.subTest(expected):
                self.pr(**kw)
                payload, notes = self.select()
                self.assertIsNone(payload)
                self.assertIn(expected, notes)

    def test_ignores_approved_status_other_stages_and_parked_models(self):
        self.pr()
        self.gh.statuses("dlddu/app", SHA, [status("success", "2026-12-24T00:00:00Z")])
        self.fx.task("tbm_a", "rct_1", pr="dlddu/app/pull/1", manual=MANUAL)
        self.fx.task("tbm_a", "rct_2", pr="dlddu/app/pull/1")
        self.fx.task("tbm_a", "rct_3", status="planned", pr="dlddu/app/pull/1", manual=MANUAL)
        self.fx.model("tbm_off", enabled=False)
        self.fx.task("tbm_off", "rct_4", pr="dlddu/app/pull/1", manual=MANUAL)
        self.assertIsNone(self.select()[0])

    def test_recorded_request_is_not_repeated(self):
        self.pr()
        self.fx.task("tbm_a", "rct_1", pr="dlddu/app/pull/1", manual=MANUAL)
        for recorded in ("requested", "sending", "unknown"):
            state = {KEY: {"status": recorded, "at": "2026-12-01T00:00:00Z"}}
            self.assertIsNone(self.select(state)[0], recorded)
        self.assertEqual(self.gh.requests, [])
        self.assertIsNotNone(self.select(state, target="tbm_a/rct_1", force=True)[0])
        self.assertIsNotNone(self.select({KEY: {"status": "failed", "at": "2026-12-25T09:00:00Z"}})[0])

    def test_limits(self):
        self.pr()
        self.fx.task("tbm_a", "rct_1", pr="dlddu/app/pull/1", manual=MANUAL)
        used = {str(i): {"status": "requested", "at": "2026-12-24T12:00:00Z"} for i in range(5)}
        self.assertIn("한도", self.select(used)[1])
        self.assertIsNotNone(self.select({k: {**v, "at": "2026-12-24T10:00:00Z"} for k, v in used.items()})[0])
        self.assertIn("실패", self.select({"x": {"status": "failed", "at": "2026-12-25T10:30:00Z"}})[1])

    def test_unreadable_pr_does_not_block_the_next(self):
        self.pr(2)
        self.fx.task("tbm_a", "rct_1", pr="dlddu/app/pull/9", manual=MANUAL, reviewed_at="2026-10-01T00:00:00Z")
        self.fx.task("tbm_b", "rct_2", pr="dlddu/app/pull/2", manual=MANUAL)
        payload, notes = self.select()
        self.assertEqual(payload["target"], "tbm_b/rct_2")
        self.assertIn("HTTP 404", notes)


class SendTest(unittest.TestCase):
    PAYLOAD = {"key": KEY, "target": "tbm_a/rct_1", "arguments": {"target_url": "https://github.com/dlddu/app/pull/1"}}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bare, self.repo = Path(tmp.name) / "origin.git", Path(tmp.name) / "work"
        # 운영과 같이 이력이 잘린 checkout에서 쓴다.
        seed, ident = Path(tmp.name) / "seed", ["-c", "user.name=t", "-c", "user.email=t@t"]
        for args in (["init", "-q", "--bare", "-b", "main", str(self.bare)], ["clone", "-q", str(self.bare), str(seed)],
                     *(["-C", str(seed), *ident, "commit", "-q", "--allow-empty", "-m", str(i)] for i in range(3)),
                     ["-C", str(seed), "push", "-q", "origin", "HEAD:main"],
                     ["clone", "-q", "--depth", "1", f"file://{self.bare}", str(self.repo)]):
            subprocess.run(["git", *args], check=True, capture_output=True)
        self.calls = []

    def send(self, result='{"id":"req1"}', force=False):
        def call(name, args):
            self.calls.append(name)
            self.seen = rma.read_state(self.repo)[0][KEY]["status"]
            if isinstance(result, Exception):
                raise result
            return result
        code, _ = rma.send(self.repo, self.PAYLOAD, call, force=force, run_url="u", now=lambda: NOW)
        return code, rma.read_state(self.repo)[0][KEY]

    def test_records_before_and_after(self):
        self.assertEqual(rma.read_state(self.repo), ({}, ""))
        code, entry = self.send()
        self.assertEqual((code, self.seen, entry["status"], entry["requestId"]), (0, "sending", "requested", "req1"))
        log = subprocess.run(["git", "-C", str(self.bare), "rev-list", "--count", rma.STATE_BRANCH],
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(log.strip(), "1")

    def test_not_sent_twice(self):
        self.send()
        self.send()
        self.assertEqual(self.calls, [rma.TOOL])
        self.send(force=True)
        self.assertEqual(len(self.calls), 2)

    def test_refusal_is_retryable_lost_answer_is_not(self):
        code, entry = self.send(mcp_call.McpError(f"{rma.TOOL}: context not allowed"))
        self.assertEqual((code, entry["status"]), (1, "failed"))
        for exc in (OSError("reset"), mcp_call.McpError("HTTP 502 from MCP: x"),
                    mcp_call.McpError(f"{rma.TOOL}: context deadline exceeded")):
            _, entry = self.send(exc, force=True)
            self.assertEqual(entry["status"], "unknown", exc)
        self.assertEqual(self.send()[1]["status"], "unknown")

    def test_concurrent_writer_stops_before_calling(self):
        state, head = rma.read_state(self.repo)
        rma.write_state(self.repo, {"other": {}}, head)
        with self.assertRaises(rma.RequestError):
            rma.write_state(self.repo, state, head)

    def test_unreachable_state_is_an_error_not_empty(self):
        subprocess.run(["git", "-C", str(self.repo), "remote", "set-url", "origin", "/nonexistent"], check=True)
        with self.assertRaises(rma.RequestError):
            rma.read_state(self.repo)

    def test_force_needs_exact_target(self):
        with contextlib.redirect_stdout(io.StringIO()):
            code = rma.main(["--repo", str(self.repo), "--force", "select", "--data", ".", "--out", "x"])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
