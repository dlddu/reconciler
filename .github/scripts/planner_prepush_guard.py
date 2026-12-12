#!/usr/bin/env python3
"""work-planner 러너의 push 전 검사 — 점유한 task 한 건 밖을 바꾸는 push를 원격에 닿기 전에 막는다.

러너가 스킬 실행 직전 ws/reconciler 체크아웃에 git pre-push 훅으로 깔고, 실행이 끝나면 걷는다.
훅은 git이 주는 stdin(`<local ref> <local sha> <remote ref> <remote sha>` 줄)을 그대로 넘긴다.

막는 것 — 원격 끝에서 이번 push 끝까지의 순변화(원격에 이미 있는 다른 작업자의 커밋은 원격 끝에 들어 있어 빠진다):
  - data/reconciliation-tasks/<model>.json 밖의 파일 변경
  - 그 파일이 JSON 배열로 읽히지 않음
  - 점유한 task 밖의 task 추가·삭제·변경(한 글자라도)
  - 점유한 task의 보존 필드(id·toBeModelId·trigger·createdAt·stateSummary·assessment) 변경, 이전 attempts 수정·삭제
  - 원격 끝을 조상으로 두지 않는 push(강제 push·원격이 앞섬 — 규약은 pull --rebase), 원격 브랜치 삭제·새 브랜치
그리고 `--claim-commit`을 주면 이번 push의 커밋을 차례로 보며 단계 기록 규약(계획 → 준비 → 지침 → planned 전이를
단계마다 다른 커밋에 이 순서로, planned 뒤에는 그 task를 고치지 않음)도 본다 — 2026-12-12 run 48934512285가 스스로 짠
일괄 커밋 스크립트로 첫 커밋에 계획·지침·planned를 합치고 뒤 커밋에서 planning으로 되돌렸다.

왜 push 전인가: 결과 점검(check_planner_result.py)은 같은 것을 보지만 스킬이 이미 push한 뒤에 돈다 — 2026-12-12
run 48930497417은 task 파일 전체에 문자 치환을 걸어 다른 task 37건의 「§」 173개를 백틱으로 바꾼 채 main에 올렸고,
점검은 실패를 냈지만 손상은 원격에 남았다. 여기서는 그 push 자체가 거절되고, 거절 사유가 스킬에게 보이므로
스킬이 자기 커밋을 고쳐 다시 push할 수 있다. 훅을 우회하는 push(--no-verify 등)는 결과 점검이 여전히 잡는다.

종료 코드 0이면 push 진행, 1이면 거절(사유는 stderr).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

TASKS_DIR = "data/reconciliation-tasks"
PRESERVED = ("id", "toBeModelId", "trigger", "createdAt", "stateSummary", "assessment")
ZERO = "0" * 40
MAX_SHOWN = 8
# 결과 점검(check_planner_result.STAGES)과 같은 네 단계 — 새 시도 하나가 이 순서로, 단계마다 다른 커밋에 기록돼야 한다.
STAGES = (("계획", lambda t, a: bool((a.get("plan") or {}).get("steps"))),
          ("준비", lambda t, a: "preparation" in a),
          ("지침", lambda t, a: bool((a.get("plan") or {}).get("executionGuide"))),
          ("planned 전이", lambda t, a: t.get("status") == "planned"))


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=check)


def load(repo: Path, rev: str, path: str):
    """rev 시점의 path를 JSON으로. 파일이 없으면 None, 읽히지 않으면 ValueError."""
    proc = git(repo, "show", f"{rev}:{path}", check=False)
    if proc.returncode != 0:
        return None
    data = json.loads(proc.stdout)
    if not isinstance(data, list):
        raise ValueError("JSON 배열이 아님")
    return data


def by_id(items) -> dict:
    return {t.get("id"): t for t in (items or []) if isinstance(t, dict)}


def first_difference(a, b, path: str = "") -> str:
    """사람이 원인을 바로 알아보게 처음 다른 자리 하나를 짧게 보여 준다."""
    if isinstance(a, dict) and isinstance(b, dict):
        for k in list(a) + [k for k in b if k not in a]:
            if a.get(k) != b.get(k):
                return first_difference(a.get(k), b.get(k), f"{path}.{k}")
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)):
            if x != y:
                return first_difference(x, y, f"{path}[{i}]")
    if isinstance(a, str) and isinstance(b, str):
        i = next((n for n, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
        lo = max(0, i - 12)
        return f"{path or '<값>'}: …{a[lo:i + 12]!r} → …{b[lo:i + 12]!r}"
    return f"{path or '<값>'}: {str(a)[:60]!r} → {str(b)[:60]!r}"


def check_range(repo: Path, base: str, head: str, task_file: str, task_id: str,
                prior_attempts: list | None = None) -> list[str]:
    """원격 끝(base)에서 이번 push 끝(head)까지의 순변화를 본다 — 앞 커밋의 실수를 뒤 커밋이 되돌렸으면 통과한다."""
    files = [f for f in git(repo, "diff", "--name-only", base, head).stdout.splitlines() if f]
    problems = []
    outside = [f for f in files if f != task_file]
    if outside:
        problems.append(f"허용 범위 밖 파일 변경 — {', '.join(outside[:MAX_SHOWN])}")
    if task_file not in files:
        return problems
    try:
        before, after = load(repo, base, task_file), load(repo, head, task_file)
    except ValueError as e:
        return problems + [f"{task_file}가 JSON 배열로 읽히지 않음({e})"]
    if after is None:
        return problems + [f"{task_file}를 지움"]
    a, b = by_id(before), by_id(after)
    if len(after) != len(b):
        problems.append("id 없는 항목 또는 중복 id가 생김")
    others = sorted((k for k in set(a) | set(b) if k != task_id and a.get(k) != b.get(k)), key=str)
    if others:
        shown = "; ".join(
            f"{k}: " + ("추가됨" if k not in a else "삭제됨" if k not in b else first_difference(a[k], b[k]))
            for k in others[:MAX_SHOWN])
        more = f" 외 {len(others) - MAX_SHOWN}건" if len(others) > MAX_SHOWN else ""
        problems.append(f"점유한 {task_id} 밖의 task {len(others)}건이 바뀜 — {shown}{more}")
    old, new = a.get(task_id), b.get(task_id)
    if old is not None and new is None:
        problems.append(f"점유한 {task_id}를 지움")
    elif old is not None:
        altered = [k for k in PRESERVED if old.get(k) != new.get(k)]
        if altered:
            problems.append(f"{task_id}의 고치면 안 되는 필드를 바꿈 — {', '.join(altered)}")
        # 「이전」 attempts는 점유 시점의 것이다 — 이번 실행이 앞 push에서 올린 새 시도는 이어서 채워도 된다
        prev = prior_attempts if prior_attempts is not None else old.get("attempts") or []
        cur = new.get("attempts") or []
        if cur[:len(prev)] != prev:
            problems.append(f"{task_id}의 이전 attempts를 고치거나 지움(append-only)")
    return problems


def stages_of(task, n_old: int) -> set[str]:
    """task의 새 시도(attempts[n_old])에 기록된 단계 이름들."""
    attempts = (task or {}).get("attempts") or []
    if len(attempts) <= n_old:
        return set()
    return {name for name, done in STAGES if done(task, attempts[n_old])}


def check_stages(repo: Path, base: str, head: str, task_file: str, task_id: str, n_old: int) -> list[str]:
    """이번 push의 커밋을 차례로 보며 단계 기록 규약을 본다 — 이력의 문제라 뒤 커밋으로 덮을 수 없고, 아직 push하지
    않은 로컬 커밋을 다시 쌓아야 고쳐진다.
      - 한 커밋에 새 단계가 둘 이상 처음 나타남(합침)
      - 앞 단계가 없는데 뒤 단계가 나타남(순서)
      - planned로 넘긴 뒤 같은 task를 다시 고침(lock을 놓은 뒤 쓰기)"""
    def task_at(rev):
        try:
            return by_id(load(repo, rev, task_file)).get(task_id)
        except ValueError:
            return None
    order = [name for name, _ in STAGES]
    prev = task_at(base)
    seen = stages_of(prev, n_old)
    planned = "planned 전이" in seen
    problems = []
    for sha in git(repo, "rev-list", "--reverse", f"{base}..{head}").stdout.split():
        cur = task_at(sha)
        if cur == prev:
            continue
        subject = git(repo, "log", "-1", "--format=%h %s", sha).stdout.strip()
        if planned:
            problems.append(f"`{subject}`: planned로 넘긴 뒤 {task_id}를 다시 고침(lock을 놓은 뒤 쓰기)")
        now = stages_of(cur, n_old)
        new = [name for name in order if name in now and name not in seen]
        if len(new) > 1:
            problems.append(f"`{subject}`: {'·'.join(new)} 단계를 한 커밋에 합침")
        for name in new:
            missing = [m for m in order[:order.index(name)] if m not in now]
            if missing:
                problems.append(f"`{subject}`: {'·'.join(missing)} 없이 {name} 단계를 기록함(순서 위반)")
        seen |= now
        planned = planned or "planned 전이" in now
        prev = cur
    return problems


def check_push(repo: Path, model_id: str, task_id: str, lines: list[str], claim_commit: str | None = None) -> list[str]:
    task_file = f"{TASKS_DIR}/{model_id}.json"
    problems = []
    for line in lines:
        parts = line.split()
        if len(parts) != 4:
            continue
        _local_ref, local_sha, remote_ref, remote_sha = parts
        if local_sha == ZERO:
            problems.append(f"{remote_ref}: 원격 브랜치 삭제는 하지 않는다")
        elif remote_sha == ZERO:
            problems.append(f"{remote_ref}: reconciler에 새 브랜치를 만들지 않는다 — 기록은 기본 브랜치에만 올린다")
        elif git(repo, "merge-base", "--is-ancestor", remote_sha, local_sha, check=False).returncode != 0:
            problems.append(f"{remote_ref}: 원격 끝 {remote_sha[:7]}이 이번 push의 조상이 아님(원격이 앞서 있거나 강제 push) — "
                            "`git pull --rebase` 뒤 다시 push한다")
        elif claim_commit:
            prior = (by_id(load(repo, claim_commit, task_file)).get(task_id) or {}).get("attempts") or []
            problems.extend(check_range(repo, remote_sha, local_sha, task_file, task_id, prior))
            problems.extend(check_stages(repo, remote_sha, local_sha, task_file, task_id, len(prior)))
        else:
            problems.extend(check_range(repo, remote_sha, local_sha, task_file, task_id))
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--model-id", required=True)
    ap.add_argument("--task-id", required=True)
    ap.add_argument("--claim-commit", help="러너의 점유 커밋 — 주면 단계별 커밋 규약도 본다(새 시도 = 점유 시점 attempts 뒤)")
    ap.add_argument("--log", type=Path, help="판정을 덧붙여 남길 파일(아티팩트용)")
    args = ap.parse_args(argv)
    lines = sys.stdin.read().splitlines()
    problems = check_push(args.repo, args.model_id, args.task_id, lines, args.claim_commit)
    if args.log:
        with args.log.open("a", encoding="utf-8") as f:
            refs = ", ".join(f"{p[2]} {p[3][:7]}..{p[1][:7]}" for p in (l.split() for l in lines) if len(p) == 4)
            f.write(("- ❌ 거절" if problems else "- ✅ 통과") + f" · {refs or '(ref 없음)'}\n")
            f.writelines(f"  - {p}\n" for p in problems)
    if not problems:
        return 0
    print("\n[push 거절 — 러너의 push 전 검사] 이번 push는 점유한 task 한 건 밖을 바꾼다. 원격은 그대로다.", file=sys.stderr)
    for p in problems:
        print(f"  - {p}", file=sys.stderr)
    print(f"고치는 법: 잘못 바뀐 것을 원격 끝과 같게 되돌리는 커밋을 더하고(예: `git show @{{u}}:<파일>`의 그 task들을 "
          f"그대로 돌려놓기) 다시 push한다. 기록은 {args.task_id} 한 건만 reconciler_tool.py upsert로 고친다 — "
          f"파일 전체를 다시 쓰거나 파일 전체에 문자 치환을 걸지 않는다.", file=sys.stderr)
    if any("단계" in p or "planned로 넘긴 뒤" in p for p in problems):
        print("단계 기록 문제는 이력이라 커밋을 더해서는 고쳐지지 않는다: 아직 push하지 않은 로컬 커밋을 `git reset --soft @{u}`로 "
              "풀고, 계획 → 준비 → 지침 → planned 전이를 한 단계씩 따로 커밋한 뒤 다시 push한다.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
