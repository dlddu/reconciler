"""`.github/scripts/planner_retry_verdict.py` 테스트."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / ".github" / "scripts"))

import planner_retry_verdict as prv  # noqa: E402

TEXT_CALL = ']<]minimax[>[<invoke name="run_code">]<]minimax[>[<input>const r = 1;</input></invoke>'


def done(output="끝", error=None, sid="mvs_1"):
    result = {"type": "exec.result", "sessionId": sid, "status": "failed" if error else "succeeded", "output": output}
    if error:
        result["error"] = error
    return {"type": "exec.completed", "sessionId": sid, "result": result}


class VerdictTest(unittest.TestCase):
    def test_retryable_error(self):
        self.assertEqual(prv.verdict([done(error={"retryable": True})], 1, "planning")[0], "retryable")

    def test_non_retryable_error(self):
        self.assertEqual(prv.verdict([done(error={"retryable": False})], 1, "planning")[0], "not-retryable")

    def test_text_tool_call_with_task_still_planning_is_stalled(self):
        # 2026-12-10 run 48510004306: 최종 메시지가 글자로 쓴 도구 호출, exit 0, task는 planning
        v, why = prv.verdict([done(output=TEXT_CALL)], 0, "planning")
        self.assertEqual(v, "stalled")
        self.assertIn("도구 호출", why)

    def test_clean_exit_without_plan_is_stalled(self):
        self.assertEqual(prv.verdict([done()], 0, "planning")[0], "stalled")

    def test_executor_claim_covers_executing_and_verifying(self):
        for status in ("executing", "verifying"):
            self.assertEqual(prv.verdict([done(output=TEXT_CALL)], 0, status, "executing")[0], "stalled")
        for status in ("succeeded", "failed", "cancelled", "approved", ""):
            self.assertEqual(prv.verdict([done()], 0, status, "executing")[0], "not-retryable")

    def test_planned_task_is_not_retried(self):
        self.assertEqual(prv.verdict([done(output=TEXT_CALL)], 0, "planned")[0], "not-retryable")

    def test_unknown_remote_status_is_not_retried(self):
        self.assertEqual(prv.verdict([done()], 0, "")[0], "not-retryable")

    def test_review_claim_status(self):
        # 2026-12-16 run 49691084716: 리뷰가 글자로 쓴 도구 호출로 끝남, exit 0, task는 reviewing
        v, why = prv.verdict([done(output=TEXT_CALL)], 0, "reviewing", "reviewing")
        self.assertEqual(v, "stalled")
        self.assertIn("reviewing", why)
        self.assertIn("판정이 없음", prv.verdict([done()], 0, "reviewing", "reviewing")[1])
        for status in ("approved", "review_rejected", "cancelled", "planned", ""):
            self.assertEqual(prv.verdict([done()], 0, status, "reviewing")[0], "not-retryable", status)

    def test_main_prints_session(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "t.jsonl"
            p.write_text(json.dumps(done(output=TEXT_CALL, sid="mvs_x")) + "\nnot json\n")
            import io
            from contextlib import redirect_stdout, redirect_stderr
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                prv.main(["--transcript", str(p), "--exit-code", "0", "--remote-status", "planning"])
            self.assertEqual(out.getvalue().strip(), "stalled mvs_x")

    def test_main_without_session_is_no_session(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "t.jsonl"
            p.write_text(json.dumps({"type": "exec.completed", "result": {"output": TEXT_CALL}}) + "\n")
            import io
            from contextlib import redirect_stdout, redirect_stderr
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                prv.main(["--transcript", str(p), "--exit-code", "0", "--remote-status", "planning"])
            self.assertEqual(out.getvalue().strip(), "no-session -")


if __name__ == "__main__":
    unittest.main()
