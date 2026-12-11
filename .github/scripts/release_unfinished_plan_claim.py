#!/usr/bin/env python3
"""reconciler-work-planner 워크플로의 「Release unfinished claim」 스텝 — 계획 없이 끝난 점유를 푼다.

러너가 점유(push)한 task는 스킬이 계획을 기록해야 `planning`을 벗어난다. 스킬이 계획 전에 끝나면
(mcode 타임아웃·런타임 오류·push 실패·작업 취소, 또는 모델이 도구 호출을 글자로 내놓아 턴이 「성공」으로
끝난 경우) task는 `planning`으로 남는다. 선정 규약상 그런 task는 「다른 워커가 점유 중」이라 아무도
이어받지 않는다 — 풀 수 없는 lock이다(2026-12-10 run 48510004306, rct_20261113-0001).

이 스크립트는 원격 기본 브랜치에서 그 task를 다시 읽어, 여전히 `planning`일 때만 status를 점유 전
값(from_status: action_required · review_rejected · failed)으로 되돌린다. 점유 커밋이 status·updatedAt만
바꾸므로(claim_plan_target.py) 되돌림도 그 둘만 바꾼다 — 스킬이 남긴 attempts 등은 그대로 둔다.
계획이 이미 기록됐으면(다른 status) 아무것도 하지 않는다.

커밋: `plan(<model>/<task>): release unfinished claim`. push가 거절되면 원격 상태로 다시 맞춰 조건부터 재확인한다.

종료 코드: 0 = 풀었거나 풀 것이 없음, 1 = 오류(그대로 두면 lock이 남으므로 실패로 드러낸다).
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import claim_drift_target as cdt  # noqa: E402

RELEASABLE_FROM = ("action_required", "review_rejected", "failed")


def fmt(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def plan_release(task: dict | None, from_status: str, now: dt.datetime) -> tuple[dict | None, str]:
    """(바꾼 task 또는 None, 사유). None이면 손댈 것이 없다."""
    if task is None:
        return None, "task가 원격에 없음 — 점유 커밋이 push되지 않았다"
    if task.get("status") != "planning":
        return None, f"계획 기록됨(status {task.get('status')}) — 풀 것 없음"
    updated = dict(task)
    updated["status"] = from_status
    updated["updatedAt"] = fmt(now)
    return updated, f"계획 없이 끝난 점유를 풀었다(planning → {from_status})"


def release(repo: Path, model_id: str, task_id: str, from_status: str, now: dt.datetime, *, remote: str,
            branch: str, max_push_attempts: int = 5, before_push=None) -> tuple[str, str]:
    """('released' | 'noop', 상세)."""
    if from_status not in RELEASABLE_FROM:
        raise ValueError(f"from_status {from_status!r}는 계획 점유 전 상태가 아니다({', '.join(RELEASABLE_FROM)})")
    _, task_validator = cdt.validators(repo)
    rel = f"{cdt.TASKS_DIR}/{model_id}.json"
    for attempt in range(1, max_push_attempts + 1):
        cdt.sync(repo, remote, branch)
        tasks = cdt.load(repo, rel, default=[])
        index = next((i for i, t in enumerate(tasks) if t.get("id") == task_id), None)
        updated, detail = plan_release(tasks[index] if index is not None else None, from_status, now)
        if updated is None:
            return "noop", detail
        cdt.check_valid(task_validator, updated, f"task {task_id}")
        tasks[index] = updated
        cdt.dump(repo, rel, tasks)
        cdt.git(repo, "add", rel)
        cdt.git(repo, "commit", "--quiet", "-m", f"plan({model_id}/{task_id}): release unfinished claim")
        if before_push:
            before_push(attempt)
        if cdt.push(repo, remote, branch) == "ok":
            return "released", detail
    raise cdt.ClaimError(f"push가 {max_push_attempts}회 연속 거절됨 — 원격이 계속 움직이는 중")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--model-id", required=True)
    p.add_argument("--task-id", required=True)
    p.add_argument("--from-status", required=True)
    p.add_argument("--remote", default="origin")
    p.add_argument("--branch", default="main")
    p.add_argument("--now", help="기준 시각(ISO 8601, 테스트용). 기본은 현재 UTC")
    p.add_argument("--summary-file")
    args = p.parse_args(argv)

    now = (dt.datetime.fromisoformat(args.now.replace("Z", "+00:00")) if args.now
           else dt.datetime.now(dt.timezone.utc))
    try:
        status, detail = release(args.repo, args.model_id, args.task_id, args.from_status, now,
                                 remote=args.remote, branch=args.branch)
    except (cdt.ClaimError, OSError, ValueError) as exc:
        print(f"::error::미완료 점유 해제 실패 — {args.task_id}가 planning으로 남을 수 있다: {exc}")
        return 1
    line = f"- {'🔓 점유를 풀었다' if status == 'released' else '✅ 풀 것 없음'}: `{args.task_id}` — {detail}"
    print(line)
    if status == "released":
        print(f"::warning::{args.task_id}: {detail}")
    if args.summary_file:
        Path(args.summary_file).write_text("#### Release unfinished claim\n" + line + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
