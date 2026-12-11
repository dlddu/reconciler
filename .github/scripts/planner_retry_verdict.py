#!/usr/bin/env python3
"""reconciler-work-planner 「Run skill」의 1차 시도 뒤, 같은 세션을 한 번 이어 돌릴지 판정한다.

출력 한 줄: `<verdict> <sessionId|->`
  retryable     — mcode가 재시도 가능한 오류로 끝났다(마지막 exec.completed의 error.retryable).
  stalled       — mcode는 정상 종료(exit 0)했는데 점유한 task가 원격에서 아직 `planning`이다 = 계획을
                  하나도 남기지 못하고 턴이 끝났다. 모델이 도구 호출을 글자로 내놓아 실행기가 그것을
                  최종 답으로 받은 경우가 대표적이다(2026-12-10 run 48510004306 — 최종 메시지가
                  `]<]minimax[>[<invoke name="run_code">…`였다).
  not-retryable — 그 밖(계획이 기록됐거나, 재시도할 수 없는 오류).
  no-session    — 이어 돌릴 세션 id가 없다.

원격 status는 호출 측이 넘긴다(--remote-status) — 이 스크립트는 git을 만지지 않는다.
"""

from __future__ import annotations

import argparse
import json
import sys

TOOL_CALL_MARKERS = ("]<]minimax[>[", "<invoke name=", "</invoke>")


def read_rows(path: str) -> list[dict]:
    rows = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return rows


def session_id(rows: list[dict]) -> str | None:
    done = [r.get("result") or {} for r in rows if r.get("type") == "exec.completed"]
    sid = done[-1].get("sessionId") if done else None
    return sid or next((r["sessionId"] for r in reversed(rows) if r.get("sessionId")), None)


def final_output(rows: list[dict]) -> str:
    done = [r.get("result") or {} for r in rows if r.get("type") == "exec.completed"]
    return str(done[-1].get("output") or "") if done else ""


def looks_like_text_tool_call(text: str) -> bool:
    return any(m in text for m in TOOL_CALL_MARKERS)


def verdict(rows: list[dict], exit_code: int, remote_status: str) -> tuple[str, str]:
    """(verdict, 사유)."""
    done = [r.get("result") or {} for r in rows if r.get("type") == "exec.completed"]
    if exit_code != 0:
        if done and (done[-1].get("error") or {}).get("retryable"):
            return "retryable", "재시도 가능한 오류로 끝남"
        return "not-retryable", f"exit {exit_code}, 재시도 불가 오류"
    if remote_status != "planning":
        return "not-retryable", f"계획 기록됨(status {remote_status or '?'})"
    why = ("최종 메시지가 글자로 쓴 도구 호출" if looks_like_text_tool_call(final_output(rows))
           else "정상 종료했지만 계획이 없음")
    return "stalled", f"{why} — task가 아직 planning"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--transcript", required=True)
    p.add_argument("--exit-code", type=int, required=True)
    p.add_argument("--remote-status", default="")
    args = p.parse_args(argv)
    rows = read_rows(args.transcript)
    v, why = verdict(rows, args.exit_code, args.remote_status)
    sid = session_id(rows)
    if v in ("retryable", "stalled") and not sid:
        v = "no-session"
    print(f"{v} {sid or '-'}")
    print(why, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
