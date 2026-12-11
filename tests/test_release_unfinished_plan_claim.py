"""`.github/scripts/release_unfinished_plan_claim.py` 테스트 (python3 -m unittest discover -s tests).

러너 checkout과 「다른 워커」를 같은 bare origin의 두 클론으로 두고, 계획 없이 끝난 점유(planning)가
점유 전 status로 풀리는지, 계획이 이미 기록됐으면 손대지 않는지, push 경쟁에서 조건을 다시 보는지 확인한다.
"""

import datetime as dt
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / ".github" / "scripts"))

import release_unfinished_plan_claim as rup  # noqa: E402

MID, TID = "tbm_demo", "rct_20261102-0001"
NOW = dt.datetime(2026, 12, 10, 9, 5, tzinfo=dt.timezone.utc)
REL = f"data/reconciliation-tasks/{MID}.json"


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def task(status="planning", **extra):
    t = {"id": TID, "toBeModelId": MID, "status": status, "createdAt": "2026-11-02T06:00:00Z",
         "updatedAt": "2026-12-10T09:00:24Z",
         "trigger": {"source": "version_change", "detectedAt": "2026-11-02T06:00:00Z",
                     "asIs": {"previousVersion": "v1", "currentVersion": "v2"}},
         "stateSummary": {"asIs": "a", "toBe": "b", "gap": "g", "summarizedAt": "2026-11-02T06:05:00Z"},
         "assessment": {"reason": "근거", "assessedAt": "2026-11-02T06:10:00Z"}}
    t.update(extra)
    return t


class Fixture:
    def __init__(self, tmp: Path, tasks):
        seed = tmp / "seed"
        (seed / "data" / "reconciliation-tasks").mkdir(parents=True)
        shutil.copytree(ROOT / "schemas", seed / "schemas")
        (seed / REL).write_text(json.dumps(tasks, ensure_ascii=False, indent=2) + "\n")
        git(seed, "init", "-q", "-b", "main")
        git(seed, "-c", "user.name=s", "-c", "user.email=s@x", "add", "-A")
        git(seed, "-c", "user.name=s", "-c", "user.email=s@x", "commit", "-q", "-m", "claim")
        self.origin = tmp / "origin.git"
        git(tmp, "clone", "-q", "--bare", str(seed), str(self.origin))
        self.runner = self._clone(tmp / "runner")
        self.other = self._clone(tmp / "other")

    def _clone(self, path):
        git(path.parent, "clone", "-q", str(self.origin), str(path))
        git(path, "config", "user.email", "bot@x")
        git(path, "config", "user.name", "bot")
        return path

    def other_commits(self, tasks, msg):
        git(self.other, "pull", "-q", "--rebase")
        (self.other / REL).write_text(json.dumps(tasks, ensure_ascii=False, indent=2) + "\n")
        git(self.other, "commit", "-q", "-am", msg)
        git(self.other, "push", "-q", "origin", "HEAD:main")

    def origin_tasks(self):
        git(self.runner, "fetch", "-q", "origin")
        return {t["id"]: t for t in json.loads(git(self.runner, "show", f"origin/main:{REL}"))}

    def release(self, from_status="action_required", before_push=None):
        return rup.release(self.runner, MID, TID, from_status, NOW, remote="origin", branch="main",
                           before_push=before_push)


class ReleaseUnfinishedPlanClaimTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_stalled_planning_goes_back_to_from_status(self):
        fx = Fixture(self.tmp, [task()])
        status, detail = fx.release()
        self.assertEqual(status, "released")
        t = fx.origin_tasks()[TID]
        self.assertEqual(t["status"], "action_required")
        self.assertEqual(t["updatedAt"], "2026-12-10T09:05:00Z")
        self.assertEqual(t["assessment"]["reason"], "근거")  # 다른 필드는 그대로
        self.assertEqual(git(fx.runner, "log", "-1", "--format=%s", "origin/main"),
                         f"plan({MID}/{TID}): release unfinished claim")

    def test_rework_claim_goes_back_to_review_rejected(self):
        fx = Fixture(self.tmp, [task()])
        fx.release(from_status="review_rejected")
        self.assertEqual(fx.origin_tasks()[TID]["status"], "review_rejected")

    def test_planned_task_is_left_alone(self):
        fx = Fixture(self.tmp, [task(status="planned")])
        status, detail = fx.release()
        self.assertEqual(status, "noop")
        self.assertIn("planned", detail)
        self.assertEqual(fx.origin_tasks()[TID]["status"], "planned")

    def test_missing_task_is_noop(self):
        fx = Fixture(self.tmp, [])
        self.assertEqual(fx.release()[0], "noop")

    def test_bad_from_status_is_refused(self):
        fx = Fixture(self.tmp, [task()])
        with self.assertRaises(ValueError):
            fx.release(from_status="planned")

    def test_push_race_where_plan_lands_first_is_noop(self):
        fx = Fixture(self.tmp, [task()])

        def race(attempt):
            if attempt == 1:
                fx.other_commits([task(status="planned")], "plan: planned")

        status, _ = fx.release(before_push=race)
        self.assertEqual(status, "noop")
        self.assertEqual(fx.origin_tasks()[TID]["status"], "planned")

    def test_push_race_with_unrelated_commit_retries(self):
        fx = Fixture(self.tmp, [task()])

        def race(attempt):
            if attempt == 1:
                git(fx.other, "pull", "-q", "--rebase")
                (fx.other / "README.md").write_text("x\n")
                git(fx.other, "add", "README.md")
                git(fx.other, "commit", "-q", "-m", "unrelated")
                git(fx.other, "push", "-q", "origin", "HEAD:main")

        status, _ = fx.release(before_push=race)
        self.assertEqual(status, "released")
        self.assertEqual(fx.origin_tasks()[TID]["status"], "action_required")

    def test_main_writes_summary(self):
        fx = Fixture(self.tmp, [task()])
        summary = self.tmp / "release.md"
        code = rup.main(["--repo", str(fx.runner), "--model-id", MID, "--task-id", TID,
                         "--from-status", "action_required", "--now", "2026-12-10T09:05:00Z",
                         "--summary-file", str(summary)])
        self.assertEqual(code, 0)
        self.assertIn("점유를 풀었다", summary.read_text())


if __name__ == "__main__":
    unittest.main()
