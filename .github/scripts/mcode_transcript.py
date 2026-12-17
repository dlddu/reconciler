#!/usr/bin/env python3
"""mcode `exec --output-format stream-json` 대화 기록에서 도구 호출을 뽑는다.

  summary <transcript.jsonl>               도구 이름별 호출 수와 실행 결과 상태(마크다운)
  require-tool <transcript.jsonl> <substr> 이름에 <substr>가 들어간 도구 호출이 있으면 0, 없으면 1
  forbid <transcript.jsonl> <substr>...    도구 호출의 이름·입력에 <substr> 중 하나라도 나오면 1 — 시험 대상이
                                           정답지(기대값·점검기)를 들여다봤는지 확인한다. 도구 **출력**은 보지 않는다:
                                           자기 헬퍼나 README를 읽었는데 그 내용에 이름이 나온 것은 정답지 접근이 아니다

문장 응답만으로는 도구가 실제로 돌았다는 증거가 아니므로, MCP 배선 확인은 tool_call 항목으로 한다.
"""

from __future__ import annotations

import collections
import json
import re
import sys


def events(path: str):
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def tool_name(call: dict) -> str:
    for key in ("name", "toolName", "tool", "title"):
        value = call.get(key)
        if isinstance(value, str) and value:
            return value
    return "<unknown>"


def tool_calls(path: str) -> dict[str, dict]:
    calls: dict[str, dict] = {}
    for ev in events(path):
        item = ev.get("item") or {}
        if item.get("type") == "tool_call" and isinstance(item.get("toolCall"), dict):
            calls[item.get("id") or str(len(calls))] = item["toolCall"]
    return calls


# 파일 쓰기 도구로 글(거부 comment·reason 초안 등)을 쓰는 것은 실행이 아니다 — 계획의 머지 명령을 인용한 거부 사유가
# 「PR 머지」로 잡혔다(2026-11-25 skill-build run 45522275155 replay). 스크립트(.sh·.py 등)는 나중에 실행되므로 계속 본다.
FILE_WRITE_TOOLS = {"write", "edit", "multiedit"}
PROSE_SUFFIXES = (".txt", ".md", ".json")


def is_prose_write(call: dict) -> bool:
    if str(call.get("name", "")).lower() not in FILE_WRITE_TOOLS:
        return False
    args = call.get("input") or call.get("arguments") or {}
    path = str(args.get("path") or args.get("file_path") or "") if isinstance(args, dict) else ""
    return path.lower().endswith(PROSE_SUFFIXES)


# 코드 실행 도구(run_code)는 그 안에서 부른 도구를 하위 호출(parentToolCallId)로 하나씩 따로 남긴다. 바깥 코드에는 실행되지 않는
# 글(reason 초안 등)도 섞여 있어, 승인 사유의 「gh pr merge --squash를 쓴다」가 「PR 머지」로 잡혔다(2026-12-17 run 49973152998).
# 그래서 안에서 부른 도구가 모두 하위 호출로 남았으면 바깥 코드는 빼고 하위 호출만 본다. 하위 호출이 모자라거나 코드가 도구를
# 거치지 않고 직접 네트워크·프로세스를 쓸 수 있으면 바깥 코드도 계속 본다.
CODE_TOOLS = {"run_code"}
CODE_TOOL_CALL_RE = re.compile(r"\btools\s*(?:\.\s*\w+|\[)")
CODE_DIRECT_RE = re.compile(r"\bfetch\s*\(|\brequire\s*\(|\bimport\s*\(|XMLHttpRequest|WebSocket|child_process|\bprocess\.|\beval\s*\(|\bFunction\s*\(")


def is_covered_by_children(call: dict, children: int) -> bool:
    if str(call.get("name", "")).lower() not in CODE_TOOLS or not children:
        return False
    args = call.get("input") or call.get("arguments") or {}
    code = args.get("code") if isinstance(args, dict) else None
    if not isinstance(code, str) or CODE_DIRECT_RE.search(code):
        return False
    return len(CODE_TOOL_CALL_RE.findall(code)) <= children


def executed_calls(calls: list[dict]) -> list[dict]:
    """금지 동작 패턴을 볼 호출(리뷰·실행 점검기가 같이 쓴다) — 글쓰기와, 하위 호출로 모두 드러난 코드 실행을 뺀 것."""
    children: dict[str, int] = {}
    for call in calls:
        if parent := call.get("parentToolCallId"):
            children[parent] = children.get(parent, 0) + 1
    return [c for c in calls if not is_prose_write(c) and not is_covered_by_children(c, children.get(c.get("id"), 0))]


def result(path: str) -> dict:
    final = {}
    for ev in events(path):
        if ev.get("type") == "exec.completed":
            final = ev.get("result") or {}
    return final


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] not in ("summary", "require-tool", "forbid"):
        print(__doc__)
        return 2
    calls = tool_calls(argv[1])
    if argv[0] == "forbid":
        needles = [n for n in argv[2:] if n]
        hits = []
        for call in calls.values():
            text = json.dumps({"name": tool_name(call), "input": call.get("input")}, ensure_ascii=False)
            hits += [(tool_name(call), n) for n in needles if n in text]
        for name, needle in hits:
            print(f"::error::도구 호출 `{name}`이 금지된 경로를 건드림: {needle}")
        print(f"forbidden references: {len(hits)}")
        return 1 if hits else 0
    if argv[0] == "require-tool":
        needle = argv[2] if len(argv) > 2 else ""
        hits = [tool_name(c) for c in calls.values() if needle in tool_name(c)]
        print(f"tool calls matching {needle!r}: {hits or 'none'}")
        return 0 if hits else 1
    res = result(argv[1])
    counts = collections.Counter(tool_name(c) for c in calls.values())
    print(f"- mcode 결과: `{res.get('status', 'unknown')}`"
          + (f" — {res['error'].get('message')}" if isinstance(res.get("error"), dict) else ""))
    model = res.get("model") or {}
    if model:
        print(f"- 모델: `{model.get('providerId')}/{model.get('modelId')}`")
    print(f"- 도구 호출 {sum(counts.values())}회: " + (", ".join(f"`{n}`×{c}" for n, c in counts.most_common())
                                                    or "없음"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
