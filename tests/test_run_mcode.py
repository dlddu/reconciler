"""`.github/scripts/run_mcode.sh` 테스트 (python3 -m unittest discover -s tests).

PATH 앞에 가짜 `mcode`를 두고, 재시도 가능한 오류·기록 없는 종료면 같은 세션으로 최대 3번 더 돌고 아니면 멈추는지 본다.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github" / "scripts" / "run_mcode.sh"

FAKE = r"""#!/usr/bin/env bash
# 호출마다 인자·stdin을 기록하고, plan의 n번째 줄(retryable|fatal|ok|finish:<status>)대로 끝난다.
# finish:<status>는 원격 task status를 바꾼 뒤 정상 종료한다(스킬이 기록을 push한 것).
n=$(( $(cat "$FAKE_DIR/count" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$FAKE_DIR/count"
echo "$*" > "$FAKE_DIR/args-$n"; cat > "$FAKE_DIR/stdin-$n"
case "$(sed -n "${n}p" "$FAKE_DIR/plan")" in
  retryable) echo '{"type":"exec.completed","result":{"status":"failed","sessionId":"mvs_1","error":{"retryable":true}}}'; exit 4 ;;
  fatal) echo '{"type":"exec.completed","result":{"status":"failed","sessionId":"mvs_1","error":{"retryable":false}}}'; exit 4 ;;
  finish:*) s="$(sed -n "${n}p" "$FAKE_DIR/plan")"; "$FAKE_DIR/set-status" "${s#finish:}" >&2
    echo '{"type":"exec.completed","result":{"status":"succeeded","sessionId":"mvs_1"}}'; exit 0 ;;
  *) echo '{"type":"exec.completed","result":{"status":"succeeded","sessionId":"mvs_1"}}'; exit 0 ;;
esac
"""


class RunMcodeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "mcode"
        fake.write_text(FAKE)
        fake.chmod(0o755)
        self.fake_dir = self.tmp / "fake"
        self.fake_dir.mkdir()
        (self.tmp / "prompt.md").write_text("first prompt\n")
        (self.tmp / "resume.md").write_text("resume prompt\n")
        self.out = self.tmp / "out"
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_DIR": str(self.fake_dir),
                    "GITHUB_OUTPUT": str(self.tmp / "gh_out"), "MCODE_UNSET": "SECRET_X", "SECRET_X": "leak"}

    def tearDown(self):
        self._tmp.cleanup()

    def run_script(self, plan):
        (self.fake_dir / "plan").write_text("\n".join(plan) + "\n")
        proc = subprocess.run([str(SCRIPT), str(self.tmp / "prompt.md"), str(self.tmp / "resume.md"), str(self.out),
                               str(self.tmp), "4200"], env=self.env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = self.tmp / "gh_out"
        outputs = dict(line.split("=", 1) for line in out.read_text().splitlines())
        out.unlink()
        return proc, outputs

    def test_retryable_error_resumes_same_session(self):
        _, outputs = self.run_script(["retryable", "ok"])
        self.assertEqual(outputs, {"exit_code": "0", "attempts": "2"})
        self.assertNotIn("--session", (self.fake_dir / "args-1").read_text())
        self.assertIn("--session mvs_1", (self.fake_dir / "args-2").read_text())
        self.assertEqual((self.fake_dir / "stdin-2").read_text(), "resume prompt\n")
        self.assertTrue((self.out / "transcript-attempt1.jsonl").exists())
        self.assertIn("succeeded", (self.out / "transcript.jsonl").read_text())

    def test_non_retryable_error_stops(self):
        _, outputs = self.run_script(["fatal", "ok"])
        self.assertEqual(outputs, {"exit_code": "4", "attempts": "1"})
        self.assertFalse((self.fake_dir / "args-2").exists())

    def test_resumes_at_most_three_times(self):
        _, outputs = self.run_script(["retryable"] * 5)
        self.assertEqual(outputs, {"exit_code": "4", "attempts": "4"})
        self.assertFalse((self.fake_dir / "args-5").exists())
        for n in (1, 2, 3):
            self.assertTrue((self.out / f"transcript-attempt{n}.jsonl").exists())

    def stall_repo(self, status="executing"):
        """원격(bare)에 점유된 task 한 건을 둔 reconciler 체크아웃과, 원격 status를 바꾸는 스크립트."""
        def git(*args, cwd=None):
            subprocess.run(["git", *map(str, args)], cwd=cwd, check=True, capture_output=True)
        bare, repo, worker = self.tmp / "origin.git", self.tmp / "repo", self.tmp / "worker"
        git("init", "-q", "--bare", "-b", "main", bare)
        git("clone", "-q", bare, worker)
        for k, v in (("user.name", "t"), ("user.email", "t@t")):
            git("config", k, v, cwd=worker)
        git("checkout", "-q", "-B", "main", cwd=worker)
        rel = "data/reconciliation-tasks/tbm_x.json"
        setter = self.fake_dir / "set-status"
        setter.write_text(f"""#!/usr/bin/env bash
set -e; cd '{worker}'; mkdir -p data/reconciliation-tasks
echo '[{{"id":"rct_other","status":"approved"}},{{"id":"rct_1","status":"'"$1"'"}}]' > {rel}
git add {rel}; git commit -qm "$1"; git push -q origin HEAD:main
""")
        setter.chmod(0o755)
        subprocess.run([str(setter), status], check=True, capture_output=True)
        git("clone", "-q", bare, repo)
        self.env.update(STALL_REPO=str(repo), TASK_ID="rct_1", MODEL_ID="tbm_x", DEFAULT_BRANCH="main")

    def test_clean_exit_without_record_is_resumed(self):
        # 2026-12-17 run 49939208753: 머지 명령이 글자로 나가 exit 0, task는 executing
        self.stall_repo()
        proc, outputs = self.run_script(["ok", "finish:succeeded", "ok"])
        self.assertEqual(outputs, {"exit_code": "0", "attempts": "2"})
        self.assertIn("--session mvs_1", (self.fake_dir / "args-2").read_text())
        self.assertEqual((self.fake_dir / "stdin-2").read_text(), "resume prompt\n")
        self.assertIn("stalled", proc.stdout)

    def test_verifying_is_still_unfinished(self):
        self.stall_repo("verifying")
        _, outputs = self.run_script(["ok", "finish:failed"])
        self.assertEqual(outputs["attempts"], "2")

    def test_finished_task_is_not_resumed(self):
        for status in ("succeeded", "failed", "cancelled"):
            with self.subTest(status=status):
                for path in ("origin.git", "repo", "worker"):
                    subprocess.run(["rm", "-rf", str(self.tmp / path)], check=True)
                (self.fake_dir / "count").unlink(missing_ok=True)
                self.stall_repo()
                _, outputs = self.run_script([f"finish:{status}", "ok"])
                self.assertEqual(outputs["attempts"], "1")

    def test_unreadable_remote_is_not_resumed(self):
        self.stall_repo()
        subprocess.run(["rm", "-rf", str(self.tmp / "origin.git")], check=True)
        _, outputs = self.run_script(["ok", "ok"])
        self.assertEqual(outputs["attempts"], "1")

    def test_without_stall_repo_clean_exit_stops(self):
        _, outputs = self.run_script(["ok", "ok"])
        self.assertEqual(outputs["attempts"], "1")

    def test_effort_is_passed_on_every_attempt(self):
        self.env["EFFORT"] = "max"
        self.run_script(["retryable", "ok"])
        self.assertIn("--effort max", (self.fake_dir / "args-1").read_text())
        self.assertIn("--effort max", (self.fake_dir / "args-2").read_text())

    def test_effort_none_or_unset_is_not_passed(self):
        for value in ("none", None):
            with self.subTest(effort=value):
                self.env.pop("EFFORT", None)
                if value:
                    self.env["EFFORT"] = value
                (self.fake_dir / "count").unlink(missing_ok=True)
                self.run_script(["ok"])
                self.assertNotIn("--effort", (self.fake_dir / "args-1").read_text())

    def test_unset_env_is_removed_from_mcode(self):
        (self.fake_dir / "plan").write_text("ok\n")
        probe = self.tmp / "bin" / "mcode"
        probe.write_text('#!/usr/bin/env bash\necho "SECRET_X=${SECRET_X:-unset}" > "$FAKE_DIR/env"; cat >/dev/null\n'
                         'echo \'{"type":"exec.completed","result":{"status":"succeeded"}}\'\n')
        subprocess.run([str(SCRIPT), str(self.tmp / "prompt.md"), str(self.tmp / "resume.md"), str(self.out),
                        str(self.tmp)], env=self.env, check=True, capture_output=True)
        self.assertEqual((self.fake_dir / "env").read_text().strip(), "SECRET_X=unset")


if __name__ == "__main__":
    unittest.main()
