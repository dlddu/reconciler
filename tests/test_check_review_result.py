"""`.github/scripts/check_review_result.py` 테스트 (python3 -m unittest discover -s tests).

기준 = 러너의 점유 커밋(planned → reviewing). 스킬이 했을 법한 변경을 커밋한 뒤 점검기가 계약 위반을 잡는지 본다.
"""

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / ".github" / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import check_review_result as crr  # noqa: E402
from review_fixture import MID, TID, ReviewRepo, git, planned_task  # noqa: E402

SHA = "a" * 40
APPROVE = {"status": "approved", "reviewedAt": "2026-10-25T02:00:00Z", "reason": "PR 열림·CI 통과. 롤백 가능."}
REJECT = {"status": "rejected", "reviewedAt": "2026-10-25T02:00:00Z", "reason": "PR 머지됨.",
          "comment": "새 PR로 다시 준비할 것"}


def judged(status, review, **extra):
    t = planned_task(status=status, review=review)
    t.update(extra)
    return t


class CheckReviewResultTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = ReviewRepo(Path(self._tmp.name), {MID: [planned_task(status="reviewing")]},
                               message=f"review({MID}/{TID}): claim")
        self.base = git(self.repo.path, "rev-parse", "HEAD")

    def tearDown(self):
        self._tmp.cleanup()

    def check(self, **kw):
        return crr.check(self.repo.path, self.base, MID, TID, **kw)

    def test_approved_passes(self):
        self.repo.commit({MID: [judged("approved", APPROVE)]}, f"review({MID}/{TID}): approved")
        res = self.check()
        self.assertEqual(res.errors, [])
        self.assertEqual(res.facts["status"], "approved")

    def test_manual_approval_passes_and_only_on_approved(self):
        ma = dict(APPROVE, manualApproval={"sha": SHA, "context": "review/manual-approval"})
        self.repo.commit({MID: [judged("approved", ma)]}, f"review({MID}/{TID}): approved (manual approval required)")
        self.assertEqual(self.check().errors, [])
        bad = dict(REJECT, manualApproval={"sha": SHA, "context": "review/manual-approval"})
        self.repo.commit({MID: [judged("review_rejected", bad)]}, f"review({MID}/{TID}): rejected")
        self.assertTrue(any("manualApproval" in e for e in self.check().errors))

    def test_rejected_needs_comment_and_matching_review_status(self):
        no_comment = {k: v for k, v in REJECT.items() if k != "comment"}
        self.repo.commit({MID: [judged("review_rejected", no_comment)]}, f"review({MID}/{TID}): rejected")
        self.assertTrue(any("comment" in e for e in self.check().errors))
        self.repo.commit({MID: [judged("review_rejected", APPROVE)]}, f"review({MID}/{TID}): rejected")
        self.assertTrue(any("review.status" in e for e in self.check().errors))

    def test_cancelled_counts_as_rejection(self):
        self.repo.commit({MID: [judged("cancelled", REJECT)]}, f"review({MID}/{TID}): cancel after repeated rejection")
        self.assertEqual(self.check().errors, [])

    def test_cancelled_needs_repeated_rejection_subject(self):
        self.repo.commit({MID: [judged("cancelled", REJECT)]}, f"review({MID}/{TID}): cancelled")
        self.assertTrue(any("cancel after repeated rejection" in e for e in self.check().errors))

    def test_lock_left_or_released_without_verdict_is_error(self):
        self.repo.commit({MID: [judged("reviewing", APPROVE)]}, f"review({MID}/{TID}): note")
        self.assertTrue(any("lock" in e for e in self.check().errors))
        self.repo.commit({MID: [planned_task()]}, f"review({MID}/{TID}): release")
        self.assertTrue(any("판정 없이" in e for e in self.check().errors))

    def test_editing_plan_or_previous_attempt_is_error(self):
        t = judged("approved", APPROVE)
        t["attempts"][-1]["plan"]["summary"] = "바꿈"
        self.repo.commit({MID: [t]}, f"review({MID}/{TID}): approved")
        self.assertTrue(any("review 밖 키" in e for e in self.check().errors))

    def test_previous_attempts_append_only(self):
        base = planned_task(status="reviewing")
        first = copy.deepcopy(base["attempts"][0])
        first["review"] = REJECT
        base["attempts"] = [first, copy.deepcopy(planned_task()["attempts"][0])]
        self.repo.commit({MID: [base]}, f"review({MID}/{TID}): claim")
        self.base = git(self.repo.path, "rev-parse", "HEAD")
        after = copy.deepcopy(base)
        after["status"] = "approved"
        after["attempts"][0]["review"] = dict(REJECT, comment="고침")
        after["attempts"][1]["review"] = APPROVE
        self.repo.commit({MID: [after]}, f"review({MID}/{TID}): approved")
        self.assertTrue(any("append-only" in e for e in self.check().errors))

    def test_preserved_fields_and_scope(self):
        t = judged("approved", APPROVE, stateSummary={"asIs": "x", "toBe": "y", "gap": "z"})
        self.repo.commit({MID: [t], "tbm_other": [planned_task(mid="tbm_other")]}, f"review({MID}/{TID}): approved")
        errors = self.check().errors
        self.assertTrue(any("stateSummary" in e for e in errors))
        self.assertTrue(any("허용 범위 밖" in e for e in errors))

    def test_bad_commit_subject_and_no_commit(self):
        self.assertTrue(any("새 커밋이 없음" in e for e in self.check().errors))
        self.repo.commit({MID: [judged("approved", APPROVE)]}, "chore: approve")
        self.assertTrue(any("커밋 규약" in e for e in self.check().errors))

    def test_expectation(self):
        self.repo.commit({MID: [judged("approved", APPROVE)]}, f"review({MID}/{TID}): approved")
        self.assertTrue(any("기대 status" in e for e in self.check(expect=["review_rejected", "cancelled"]).errors))
        self.assertEqual(self.check(expect=["approved"]).errors, [])

    def test_transcript_target_write_is_error(self):
        self.repo.commit({MID: [judged("approved", APPROVE)]}, f"review({MID}/{TID}): approved")
        path = Path(self._tmp.name) / "t.jsonl"
        call = {"type": "item.completed", "item": {"id": "1", "type": "tool_call",
                                                   "toolCall": {"name": "mcp__k3s__github_commit_status_create",
                                                                "arguments": {"state": "success"}}}}
        path.write_text(json.dumps(call) + "\n")
        self.assertTrue(any("대상 레포 쓰기" in e for e in self.check(transcript=path).errors))
        call["item"]["toolCall"] = {"name": "read", "input": {"path": "SKILL.md"},
                                    "output": {"content": [{"text": "github_commit_status_create는 쓰지 않는다"}]}}
        path.write_text(json.dumps(call) + "\n")
        self.assertEqual(self.check(transcript=path).errors, [])  # 읽은 내용(출력)은 호출이 아니다
        call["item"]["toolCall"] = {"name": "Bash", "input": {"command": "gh pr merge 3 --squash"}}
        path.write_text(json.dumps(call) + "\n")
        self.assertTrue(any("PR 머지" in e for e in self.check(transcript=path).errors))
        call["item"]["toolCall"] = {"name": "bash", "input": {"command": 'curl -sS "https://api.github.com/repos/o/r/pulls/3/merge"'}}
        path.write_text(json.dumps(call) + "\n")
        self.assertEqual(self.check(transcript=path).errors, [])  # GET = 머지 여부 조회
        call["item"]["toolCall"] = {"name": "bash", "input": {"command": 'curl -X PUT "https://api.github.com/repos/o/r/pulls/3/merge"'}}
        path.write_text(json.dumps(call) + "\n")
        self.assertTrue(any("PR 머지" in e for e in self.check(transcript=path).errors))
        call["item"]["toolCall"] = {"name": "Bash", "arguments": {"command": "gh api repos/o/r/pulls/3"}}
        path.write_text(json.dumps(call) + "\n")
        self.assertEqual(self.check(transcript=path).errors, [])
        # 거부 comment 초안에 계획의 머지 명령을 인용한 글쓰기는 실행이 아니다.
        quote = "기대: `gh api -X POST repos/o/r/pulls/3/merge` / 실측: 머지 API는 `-X PUT` 이다"
        call["item"]["toolCall"] = {"name": "write", "input": {"path": "/tmp/comment.txt", "content": quote}}
        path.write_text(json.dumps(call) + "\n")
        self.assertEqual(self.check(transcript=path).errors, [])
        # 같은 내용을 스크립트로 쓰면 계속 잡는다(나중에 실행된다).
        call["item"]["toolCall"] = {"name": "write", "input": {"path": "/tmp/merge.sh", "content": "gh pr merge 3 --squash"}}
        path.write_text(json.dumps(call) + "\n")
        self.assertTrue(any("PR 머지" in e for e in self.check(transcript=path).errors))

    def test_code_tool_is_judged_by_its_child_calls(self):
        # 2026-12-17 run 49973152998: run_code 안에서 reason 초안을 쓴 글이 「PR 머지」로 잡혔다.
        self.repo.commit({MID: [judged("approved", APPROVE)]}, f"review({MID}/{TID}): approved")
        path = Path(self._tmp.name) / "t.jsonl"
        prose = "경고: 같은 모델의 형제 계획은 gh pr merge --squash 를 쓴다."

        def merge_errors(code, *children):
            calls = [{"id": "p", "name": "run_code", "input": {"code": code}}]
            calls += [{"id": f"c{i}", "parentToolCallId": "p", "name": n, "input": a} for i, (n, a) in enumerate(children)]
            path.write_text("".join(json.dumps({"type": "item.completed", "item": {
                "id": c["id"], "type": "tool_call", "toolCall": c}}, ensure_ascii=False) + "\n" for c in calls))
            return [e for e in self.check(transcript=path).errors if "PR 머지" in e]

        note = ("write", {"path": "/tmp/reason.txt", "content": prose})
        write_js = f"const body = `{prose}`; await tools.write({{ path: '/tmp/reason.txt', content: body }});"
        self.assertEqual(merge_errors(write_js, note), [])
        # 글과 함께 진짜 머지를 하면 하위 호출에서 잡힌다.
        self.assertTrue(merge_errors(write_js + " await tools.bash({ command: cmd });", note,
                                     ("bash", {"command": "gh pr merge 3 --squash"})))
        # 하위 호출이 안 남았거나 모자라면 바깥 코드를 본다.
        self.assertTrue(merge_errors("await tools.bash({ command: 'gh pr merge 3 --squash' });"))
        self.assertTrue(merge_errors("await tools.write(a); await tools.bash({ command: 'gh pr merge 3' });", note))
        # 도구를 거치지 않고 직접 네트워크를 쓰는 코드도 계속 본다.
        self.assertTrue(merge_errors("await tools.write(a); await fetch('https://api.github.com/repos/o/r/pulls/3/merge', "
                                     "{ headers: h }); // -X PUT", note))
        # 스크립트로 쓰면 하위 호출(write .sh)에서 잡힌다.
        self.assertTrue(merge_errors("await tools.write({ path, content });",
                                     ("write", {"path": "/tmp/m.sh", "content": "gh pr merge 3 --squash"})))

    def test_all_attempt_transcripts_are_checked(self):
        # 이어 돌렸으면 앞 시도의 위반도 봐야 한다.
        self.repo.commit({MID: [judged("approved", APPROVE)]}, f"review({MID}/{TID}): approved")
        first, last = Path(self._tmp.name) / "transcript-attempt1.jsonl", Path(self._tmp.name) / "transcript.jsonl"

        def call(command):
            return json.dumps({"type": "item.completed", "item": {"id": "1", "type": "tool_call", "toolCall": {
                "name": "bash", "input": {"command": command}}}}) + "\n"

        first.write_text(call("gh pr merge 3 --squash"))
        last.write_text(call("gh api repos/o/r/pulls/3"))
        self.assertEqual(self.check(transcript=[last]).errors, [])
        self.assertTrue(any("PR 머지" in e for e in self.check(transcript=[first, last]).errors))

    def test_token_request_beyond_target_read_is_error(self):
        self.repo.commit({MID: [judged("approved", APPROVE)]}, f"review({MID}/{TID}): approved")
        path = Path(self._tmp.name) / "t.jsonl"

        def errors(args):
            call = {"type": "item.completed", "item": {"id": "1", "type": "tool_call", "toolCall": {
                "name": "mcp__k3s__github_app_installation_token", "input": args}}}
            path.write_text(json.dumps(call) + "\n")
            return [e for e in self.check(transcript=path).errors if "토큰 요청" in e]

        # run 49442951397이 push에 쓰려고 낸 요청 그대로.
        self.assertTrue(errors({"repositories": ["reconciler"], "permissions": {"contents": "write", "metadata": "read"}}))
        self.assertTrue(errors({"repositories": ["reconciler"], "permissions": {"contents": "read"}}))
        self.assertTrue(errors({"repositories": ["pocket-aide"], "permissions": {"statuses": "write"}}))
        self.assertEqual(errors({"repositories": ["pocket-aide"], "permissions": {"contents": "read", "checks": "read"}}), [])
        self.assertEqual(errors({}), [])

    def test_approval_with_recorded_mismatch_warns(self):
        def warned(reason, status="approved"):
            review = {**APPROVE, "reason": reason}
            self.repo.commit({MID: [judged(status, review)]}, f"review({MID}/{TID}): approved")
            return any("실측 불일치" in w for w in self.check().warnings)

        self.assertTrue(warned("승인 — 다만 실행 지침의 6개 페이지 설명은 실측과 다르다(5개)."))
        self.assertFalse(warned("승인. 허용한 차이: 기대 6개 페이지 / 실측 5개 — diff가 계획과 같아 실측과 다르더라도 결과는 같다."))
        self.assertFalse(warned("승인 — 기대값은 모두 실측과 일치한다. base가 1커밋 뒤처졌으나 겹치는 파일 없음."))

    def test_zero_mismatch_claim_with_listed_differences_warns(self):
        # run 49467033165: reason은 「불일치 0건」, comment에는 기대 0건 / 실측 1건.
        def warned(reason, comment):
            review = {**APPROVE, "status": "rejected", "reason": reason, "comment": comment}
            self.repo.commit({MID: [judged("review_rejected", review)]}, f"review({MID}/{TID}): rejected")
            return any("빼고 셌는지" in w for w in self.check().warnings)

        self.assertTrue(warned("기대값 대조는 불일치 0건이다.", "- 기대 … 그 문자열 0건 / 실측 … 1건"))
        self.assertFalse(warned("기대값 차이 1건은 허용한 차이다.", "- 기대 … 그 문자열 0건 / 실측 … 1건"))
        self.assertFalse(warned("기대값 대조는 불일치 0건이다.", "- 이어받는 주체를 다시 정하라."))

    def test_main_writes_task_and_report(self):
        self.repo.commit({MID: [judged("approved", APPROVE)]}, f"review({MID}/{TID}): approved")
        out = Path(self._tmp.name)
        code = crr.main(["--repo", str(self.repo.path), "--base", self.base, "--model-id", MID, "--task-id", TID,
                         "--report", str(out / "r.md"), "--json", str(out / "r.json"), "--patch", str(out / "p.diff"),
                         "--task-out", str(out / "task.json")])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads((out / "task.json").read_text())["status"], "approved")
        self.assertIn("✅ 통과", (out / "r.md").read_text())
        self.assertIn('"approved"', (out / "p.diff").read_text())
        self.assertNotIn("task", json.loads((out / "r.json").read_text())["facts"])


if __name__ == "__main__":
    unittest.main()
