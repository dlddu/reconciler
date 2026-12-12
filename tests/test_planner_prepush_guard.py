"""`.github/scripts/planner_prepush_guard.py` 테스트 (python3 -m unittest discover -s tests).

러너 체크아웃과 「다른 워커」를 같은 bare origin의 두 클론으로 두고, 러너 체크아웃에 워크플로와 같은 모양의
pre-push 훅을 건 뒤 실제 `git push`로 확인한다 — 점유한 task 한 건 밖을 바꾸는 push는 원격에 닿지 않아야 하고,
정상 기록·다른 워커 커밋 위에 rebase한 기록·실수를 되돌린 기록은 통과해야 한다.
"""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUARD = ROOT / ".github" / "scripts" / "planner_prepush_guard.py"
WORKFLOW = ROOT / ".github" / "workflows" / "reconciler-work-planner.yml"
sys.path.insert(0, str(GUARD.parent))

import planner_prepush_guard as guard  # noqa: E402

MID, TID, OTHER = "tbm_demo", "rct_20261121-0001", "rct_20261004-0001"
REL = f"data/reconciliation-tasks/{MID}.json"


def git(cwd, *args, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True)


def task(tid, status, **extra):
    t = {"id": tid, "toBeModelId": MID, "status": status, "createdAt": "2026-11-21T06:00:00Z",
         "updatedAt": "2026-12-12T03:00:00Z",
         "trigger": {"source": "version_change", "detectedAt": "2026-11-21T06:00:00Z"},
         "stateSummary": {"asIs": "a", "toBe": "b", "gap": "g"},
         "assessment": {"reason": "근거"}}
    t.update(extra)
    return t


def seed_tasks():
    old_attempt = {"plan": {"summary": "이전 시도", "executionGuide": "지침 §0-3 의 정지 규칙을 따른다"}}
    return [task(OTHER, "succeeded", attempts=[old_attempt]),
            task(TID, "planning", attempts=[{"plan": {"summary": "첫 시도"}, "review": {"status": "rejected"}}])]


def dump(tasks):
    return json.dumps(tasks, ensure_ascii=False, indent=2) + "\n"


class Fixture:
    def __init__(self, tmp: Path):
        seed = tmp / "seed"
        (seed / "data" / "reconciliation-tasks").mkdir(parents=True)
        (seed / REL).write_text(dump(seed_tasks()), encoding="utf-8")
        (seed / "README.md").write_text("readme\n")
        git(seed, "init", "-q", "-b", "main")
        git(seed, "-c", "user.name=s", "-c", "user.email=s@x", "add", "-A")
        git(seed, "-c", "user.name=s", "-c", "user.email=s@x", "commit", "-q", "-m", "claim")
        self.origin = tmp / "origin.git"
        git(tmp, "clone", "-q", "--bare", str(seed), str(self.origin))
        self.runner = self._clone(tmp / "runner")
        self.other = self._clone(tmp / "other")
        self.log = tmp / "prepush-guard.md"
        hook = Path(git(self.runner, "rev-parse", "--absolute-git-dir").stdout.strip()) / "hooks" / "pre-push"
        hook.parent.mkdir(parents=True, exist_ok=True)
        self.claim = git(self.runner, "rev-parse", "HEAD").stdout.strip()
        hook.write_text(f"#!/bin/sh\nexec {sys.executable} '{GUARD}' --repo \"$(git rev-parse --show-toplevel)\" "
                        f"--model-id '{MID}' --task-id '{TID}' --claim-commit '{self.claim}' --log '{self.log}'\n")
        hook.chmod(0o755)

    def _clone(self, path):
        git(path.parent, "clone", "-q", str(self.origin), str(path))
        git(path, "config", "user.email", "bot@x")
        git(path, "config", "user.name", "bot")
        return path

    def tasks(self, repo=None):
        return json.loads(((repo or self.runner) / REL).read_text(encoding="utf-8"))

    def commit(self, tasks=None, msg="plan(tbm_demo/rct_20261121-0001): plan", text=None, repo=None):
        repo = repo or self.runner
        (repo / REL).write_text(text if text is not None else dump(tasks), encoding="utf-8")
        git(repo, "commit", "-q", "-am", msg)

    def push(self, *extra):
        return git(self.runner, "push", "origin", *extra, check=False)

    def origin_head(self):
        return git(self.origin, "rev-parse", "main").stdout.strip()


def planned(tasks):
    """네 단계를 한 번에 기록한 모양 — 단계별 커밋 규약 위반(한 커밋에 합침)."""
    for t in tasks:
        if t["id"] == TID:
            t["status"] = "planned"
            t["attempts"].append({"plan": {"summary": "새 계획", "steps": [{"seq": 1}], "executionGuide": "지침 §1"},
                                  "preparation": {"notes": "준비"}})
    return tasks


def stage(tasks, n):
    """새 시도의 앞 n단계(1 계획 · 2 준비 · 3 지침 · 4 planned 전이)까지 기록한 모양."""
    for t in tasks:
        if t["id"] == TID:
            attempts = t["attempts"][:1]
            a = {"plan": {"summary": "새 계획", "steps": [{"seq": 1}]}}
            if n >= 2:
                a["preparation"] = {"notes": "준비"}
            if n >= 3:
                a["plan"]["executionGuide"] = "지침 §1"
            t["attempts"] = attempts + [a]
            t["status"] = "planned" if n >= 4 else "planning"
    return tasks


def commit_stages(fx, upto=4, start=1):
    names = {1: "plan", 2: "preparation", 3: "executionGuide", 4: "planned"}
    for n in range(start, upto + 1):
        fx.commit(stage(fx.tasks(), n), msg=f"plan(tbm_demo/rct_20261121-0001): {names[n]}")


class PrepushGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.fx = Fixture(self.tmp)
        self.base = self.fx.origin_head()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def assertRejected(self, proc, *needles):
        self.assertNotEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.fx.origin_head(), self.base, "거절된 push가 원격을 바꿨다")
        self.assertIn("push 거절", proc.stderr)
        for n in needles:
            self.assertIn(n, proc.stderr)
        self.assertIn("❌ 거절", self.fx.log.read_text(encoding="utf-8"))

    def test_claimed_task_only_passes(self):
        commit_stages(self.fx)
        proc = self.fx.push("HEAD:main")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotEqual(self.fx.origin_head(), self.base)
        self.assertIn("✅ 통과", self.fx.log.read_text(encoding="utf-8"))

    def test_whole_file_char_replace_is_rejected(self):
        # run 48930497417 재현: 자기 기록을 쓰며 파일 전체에 .replace('§', '`')를 걸었다
        text = dump(planned(self.fx.tasks())).replace("§", "`")
        self.fx.commit(text=text)
        proc = self.fx.push("HEAD:main")
        self.assertRejected(proc, "밖의 task 1건", OTHER, "§0-3", "`0-3")

    def test_mistake_then_restore_passes_on_net_change(self):
        commit_stages(self.fx, upto=3)
        self.fx.commit(text=dump(stage(self.fx.tasks(), 4)).replace("§", "`"),
                       msg="plan(tbm_demo/rct_20261121-0001): planned")
        fixed = self.fx.tasks()
        original = {t["id"]: t for t in seed_tasks()}
        fixed = [original[OTHER] if t["id"] == OTHER else t for t in fixed]
        # 자기 task는 그대로 두고 다른 task만 되돌린다(planned 뒤 자기 task를 다시 고치면 그건 단계 규약 위반)
        mine = {t["id"]: t for t in self.fx.tasks()}[TID]
        fixed = [mine if t["id"] == TID else t for t in fixed]
        self.fx.commit(fixed, msg="plan(tbm_demo/rct_20261121-0001): restore other tasks")
        proc = self.fx.push("HEAD:main")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_other_file_is_rejected(self):
        (self.fx.runner / "README.md").write_text("changed\n")
        self.fx.commit(planned(self.fx.tasks()))
        self.assertRejected(self.fx.push("HEAD:main"), "허용 범위 밖 파일 변경", "README.md")

    def test_preserved_field_is_rejected(self):
        tasks = planned(self.fx.tasks())
        tasks[1]["assessment"] = {"reason": "고쳐 씀"}
        self.fx.commit(tasks)
        self.assertRejected(self.fx.push("HEAD:main"), "고치면 안 되는 필드", "assessment")

    def test_previous_attempt_edit_is_rejected(self):
        tasks = planned(self.fx.tasks())
        tasks[1]["attempts"][0]["review"]["status"] = "approved"
        self.fx.commit(tasks)
        self.assertRejected(self.fx.push("HEAD:main"), "append-only")

    def test_invalid_json_is_rejected(self):
        self.fx.commit(text="{not json")
        self.assertRejected(self.fx.push("HEAD:main"), "JSON")

    def test_deleting_other_task_is_rejected(self):
        self.fx.commit([t for t in planned(self.fx.tasks()) if t["id"] != OTHER])
        self.assertRejected(self.fx.push("HEAD:main"), "삭제됨")

    def test_foreign_commit_after_rebase_passes(self):
        # 다른 워커가 같은 파일의 다른 task를 바꿔 먼저 올렸다 — rebase 뒤 push는 자기 변화만 본다
        other = self.fx.tasks(self.fx.other)
        other[0]["status"] = "cancelled"
        self.fx.commit(other, msg="detect(tbm_demo/rct_20261004-0001): x", repo=self.fx.other)
        git(self.fx.other, "push", "-q", "origin", "HEAD:main")
        self.base = self.fx.origin_head()
        commit_stages(self.fx)
        self.assertNotEqual(self.fx.push("HEAD:main").returncode, 0)  # 원격이 앞섬 — 거절
        self.assertEqual(self.fx.origin_head(), self.base)
        git(self.fx.runner, "pull", "-q", "--rebase")
        proc = self.fx.push("HEAD:main")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        final = {t["id"]: t for t in json.loads(git(self.fx.origin, "show", f"main:{REL}").stdout)}
        self.assertEqual(final[OTHER]["status"], "cancelled")
        self.assertEqual(final[TID]["status"], "planned")

    def test_new_branch_is_rejected(self):
        commit_stages(self.fx)
        proc = self.fx.push("HEAD:refs/heads/scratch")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("새 브랜치", proc.stderr)
        self.assertNotIn("scratch", git(self.fx.origin, "branch").stdout)

    def test_stages_merged_in_one_commit_are_rejected(self):
        # run 48934512285 재현: 첫 커밋에 계획·지침·planned가 함께 들어감
        self.fx.commit(planned(self.fx.tasks()))
        proc = self.fx.push("HEAD:main")
        self.assertRejected(proc, "한 커밋에 합침", "git reset --soft @{u}")

    def test_stage_out_of_order_is_rejected(self):
        tasks = stage(self.fx.tasks(), 1)
        tasks[1]["attempts"][1]["plan"]["executionGuide"] = "지침 먼저"
        self.fx.commit(tasks, msg="plan(tbm_demo/rct_20261121-0001): plan+guide")
        self.assertRejected(self.fx.push("HEAD:main"), "순서 위반")

    def test_write_after_planned_is_rejected(self):
        commit_stages(self.fx)
        tasks = self.fx.tasks()
        tasks[1]["status"] = "planning"
        self.fx.commit(tasks, msg="plan(tbm_demo/rct_20261121-0001): back to planning")
        self.assertRejected(self.fx.push("HEAD:main"), "planned로 넘긴 뒤")

    def test_stages_across_several_pushes_pass(self):
        # 단계마다 push해도(앞 단계는 이미 원격에 있음) 이어서 본다
        for n, name in ((1, "plan"), (2, "preparation"), (3, "executionGuide"), (4, "planned")):
            self.fx.commit(stage(self.fx.tasks(), n), msg=f"plan(tbm_demo/rct_20261121-0001): {name}")
            proc = self.fx.push("HEAD:main")
            self.assertEqual(proc.returncode, 0, proc.stderr)
        # 원격에 planned가 이미 있으면 그 뒤 쓰기는 다음 push에서 거절
        self.base = self.fx.origin_head()
        tasks = self.fx.tasks()
        tasks[1]["updatedAt"] = "2026-12-12T09:00:00Z"
        self.fx.commit(tasks, msg="plan(tbm_demo/rct_20261121-0001): touch")
        self.assertRejected(self.fx.push("HEAD:main"), "planned로 넘긴 뒤")

    def test_reset_and_recommit_in_stages_passes(self):
        # 거절 안내대로 로컬 커밋을 풀고 단계별로 다시 쌓으면 통과
        self.fx.commit(planned(self.fx.tasks()))
        self.assertNotEqual(self.fx.push("HEAD:main").returncode, 0)
        git(self.fx.runner, "reset", "-q", "--hard", "@{u}")
        commit_stages(self.fx)
        proc = self.fx.push("HEAD:main")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_release_without_attempt_passes(self):
        # 완주하지 못해 시도 없이 점유 전 status로 lock을 푸는 것은 계약상 허용
        tasks = self.fx.tasks()
        tasks[1]["status"] = "review_rejected"
        self.fx.commit(tasks, msg="plan(tbm_demo/rct_20261121-0001): release")
        proc = self.fx.push("HEAD:main")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_stage_names_match_result_check(self):
        import check_planner_result as cpr
        self.assertEqual([n for n, _ in guard.STAGES], [n for n, _ in cpr.STAGES])
        t, a = {"status": "planned"}, {"plan": {"steps": [1], "executionGuide": "g"}, "preparation": {}}
        self.assertEqual([f(t, a) for _, f in guard.STAGES], [f(t, a) for _, f in cpr.STAGES])

    def test_first_difference_points_at_changed_char(self):
        a = {"plan": {"executionGuide": "지침 §0-3 의 정지 규칙"}}
        b = {"plan": {"executionGuide": "지침 `0-3 의 정지 규칙"}}
        msg = guard.first_difference(a, b)
        self.assertIn(".plan.executionGuide", msg)
        self.assertIn("§", msg)
        self.assertIn("`", msg)


class WorkflowWiringTest(unittest.TestCase):
    def test_run_skill_installs_and_removes_hook(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        run = text[text.index("- name: Run skill"):text.index("- name: Check result")]
        install = run.index('cat > "$hooks_dir/pre-push"')
        loop = run.index("for attempt in")
        remove = run.index('rm -f "$hooks_dir/pre-push"')
        self.assertLess(install, loop, "훅은 mcode 실행 전에 걸어야 한다")
        self.assertLess(loop, remove, "훅은 모든 시도가 끝난 뒤 걷어야 한다")
        self.assertIn("planner_prepush_guard.py", run)
        self.assertIn("--model-id '$MODEL_ID' --task-id '$TASK_ID' --claim-commit '$CLAIM_COMMIT'", run)
        self.assertIn("prepush-guard.md", run)


if __name__ == "__main__":
    unittest.main()
