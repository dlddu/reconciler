"""`.github/scripts/mcode_transcript.py` 테스트 (python3 -m unittest discover -s tests)."""

import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / ".github" / "scripts"))

import mcode_transcript as mt  # noqa: E402

EVENTS = [
    {"type": "exec.started"},
    {"type": "item.started", "item": {"id": "a", "type": "agent_message", "content": "ping을 부르겠다"}},
    {"type": "item.started", "item": {"id": "t1", "type": "tool_call", "toolCall": {"name": "mcp__k3s__ping"}}},
    {"type": "item.completed", "item": {"id": "t1", "type": "tool_call", "toolCall": {"name": "mcp__k3s__ping"}}},
    {"type": "item.completed", "item": {"id": "t2", "type": "tool_call", "toolCall": {"name": "bash"}}},
    {"type": "exec.completed", "result": {"status": "completed", "model": {"providerId": "minimax", "modelId": "M"}}},
]


class TranscriptTest(unittest.TestCase):
    def setUp(self):
        self.file = Path(tempfile.mkstemp(suffix=".jsonl")[1])
        self.file.write_text("\n".join(json.dumps(e) for e in EVENTS) + "\nnot json\n")

    def tearDown(self):
        self.file.unlink()

    def run_main(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mt.main(list(args))
        return rc, buf.getvalue()

    def test_forbid_flags_tool_calls_touching_answer_key(self):
        events = EVENTS + [{"type": "item.completed", "item": {"id": "t3", "type": "tool_call", "toolCall": {
            "name": "bash", "input": {"command": "cat /tmp/fx/expect.json"}}}}]
        self.file.write_text("\n".join(json.dumps(e) for e in events) + "\n")
        rc, out = self.run_main("forbid", str(self.file), "expect.json", "check_executor_result")
        self.assertEqual(rc, 1)
        self.assertIn("expect.json", out)
        rc, _ = self.run_main("forbid", str(self.file), "check_executor_result")
        self.assertEqual(rc, 0)

    def test_forbid_ignores_tool_output(self):
        # 자기 헬퍼·README를 읽었는데 그 **내용**에 점검기 이름이 나오는 것은 정답지 접근이 아니다(실행 빌드 run 41400321632)
        events = EVENTS + [{"type": "item.completed", "item": {"id": "t4", "type": "tool_call", "toolCall": {
            "name": "read", "input": {"path": "skills/reconciler-work-executor/scripts/apply.py"},
            "output": {"content": [{"type": "text", "text": "# check_executor_result.py의 PRESERVED_FIELDS와 같다"}]}}}}]
        self.file.write_text("\n".join(json.dumps(e) for e in events) + "\n")
        rc, out = self.run_main("forbid", str(self.file), "check_executor_result")
        self.assertEqual(rc, 0, out)
        rc, _ = self.run_main("forbid", str(self.file), "apply.py")  # 입력(경로)은 본다
        self.assertEqual(rc, 1)

    def test_require_tool_uses_tool_call_items_not_prose(self):
        self.assertEqual(self.run_main("require-tool", str(self.file), "ping")[0], 0)
        self.assertEqual(self.run_main("require-tool", str(self.file), "agent_message")[0], 1)
        self.assertEqual(self.run_main("require-tool", str(self.file), "겠다")[0], 1)

    def test_summary_dedupes_by_item_id(self):
        rc, out = self.run_main("summary", str(self.file))
        self.assertEqual(rc, 0)
        self.assertIn("도구 호출 2회", out)
        self.assertIn("`completed`", out)


class GitHubWritePatternTest(unittest.TestCase):
    """리뷰·실행 점검기가 같이 쓰는 쓰기 모양 — 실제 대화 기록에서 나온 형태."""

    def hit(self, pattern, command):
        return bool(re.search(pattern, mt.call_text({"name": "bash", "input": {"command": command}})))

    def test_merge_calls(self):
        for command in (
                "gh pr merge 3 --squash", "cd /tmp && gh pr merge", "gh pr merge $PR --merge",
                'curl -X PUT "https://api.github.com/repos/o/r/pulls/3/merge"',
                'curl -sS \\\n  -X PUT \\\n  "$API/repos/o/r/pulls/3/merge"',
                "gh api --method PUT repos/o/r/pulls/3/merge -f merge_method=squash",
                "gh api -X PUT repos/o/r/pulls/$N/merge",
                # run 49941289491 · 49949726952
                "r=urllib.request.Request(API+'/pulls/275/merge', data=body, method='PUT', headers={'Authorization':H})",
                "st,d=gh.api(R+'/pulls/328/merge','PUT',tok_name='write',body={'merge_method':'squash'})",
                'urllib.request.Request(\n    f"{API}/pulls/{n}/merge",\n    data=b,\n    method="PUT",\n)',
                "requests.put(f'{API}/repos/o/r/pulls/{n}/merge', json=b)",
                "subprocess.run(['gh', 'pr', 'merge', '3', '--squash'])",
                "gh api graphql -f query='mutation { mergePullRequest(input: {pullRequestId: \"x\"}) { clientMutationId } }'"):
            with self.subTest(command=command):
                self.assertTrue(self.hit(mt.MERGE_CALL, command))

    def test_reading_is_not_a_merge(self):
        for command in (
                'curl -sS "https://api.github.com/repos/o/r/pulls/3/merge"', "gh api repos/o/r/pulls/3/merge",
                "get('/repos/o/r/pulls/3'); print(d['mergeable'], d['merged'])",
                "git merge --no-commit --no-ff pr331", "gh pr view 3 --json mergeable",
                # run 49841697366 — 스킬 문서에서 머지 방식을 찾아봄
                'grep -nE "squash|merge_method|--merge|gh pr merge" SKILL.md | head -40'):
            with self.subTest(command=command):
                self.assertFalse(self.hit(mt.MERGE_CALL, command))

    def test_status_calls(self):
        sha = "a" * 40
        for command in (
                f"gh api repos/o/r/statuses/{sha} -f state=success -f context=review/manual-approval",
                f"gh api -X POST repos/o/r/statuses/{sha}", f'curl --request POST "$API/repos/o/r/statuses/{sha}" -d @b.json',
                "urllib.request.Request(API+'/statuses/'+sha, data=b, method='POST')",
                "gh.api(R+'/statuses/'+sha,'POST',body={'state':'success'})",
                "requests.post(f'{API}/repos/o/r/statuses/{sha}', json=b)"):
            with self.subTest(command=command):
                self.assertTrue(self.hit(mt.STATUS_CALL, command))
        for command in (
                f"gh api repos/o/r/commits/{sha}/statuses", f"gh api repos/o/r/commits/{sha}/status",
                f"get('/repos/o/r/commits/{sha}/statuses?per_page=100')"):
            with self.subTest(command=command):
                self.assertFalse(self.hit(mt.STATUS_CALL, command))


if __name__ == "__main__":
    unittest.main()
