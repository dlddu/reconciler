#!/usr/bin/env bash
# mcode exec를 돌리고, 끝내지 못하고 멈추면 같은 세션을 이어서 최대 3번 더 돌린다.
# (reconciler-work-planner.yml·reconciler-work-review.yml의 Run skill과 같은 규칙 — 실행 단계 운영·리허설이 같이 쓴다.)
#
#   run_mcode.sh <prompt> <resume-prompt> <out-dir> <cwd> [budget-seconds]
#
#   - 이어 돌리는 경우(planner_retry_verdict.py가 판정, 세션 id가 있을 때만):
#       retryable  마지막 exec.completed의 error.retryable이 참(제공자 upstream 500 등).
#       stalled    정상 종료(exit 0)했는데 점유한 task가 원격에서 아직 executing·verifying이다. 대표 원인은 모델이 도구
#                  호출을 글자로 내놓아 턴이 「성공」으로 끝나는 것이다(2026-12-17 run 49939208753). STALL_REPO가 있을 때만 본다.
#     다음 시도는 --session <id>로 <resume-prompt>를 준다(끊긴 지점의 도구 호출이 끝났는지 모르므로 현재 상태부터 다시
#     확인하게 하는 프롬프트).
#   - 모든 시도의 합계가 budget(기본 4200초 = 70분)을 넘지 않게 다음 --timeout을 남은 예산으로 준다. 남은 예산이 300초
#     미만이면 이어 돌리지 않는다.
#   - 대화 기록: <out-dir>/transcript.jsonl(마지막 시도), 앞 시도는 transcript-attempt<n>.jsonl로 옮긴다.
#   - 환경: MODEL(선택, --model), EFFORT(선택, --effort — none이면 넘기지 않는다), MCODE_UNSET(공백 구분 — mcode 환경에서 뺄 변수).
#     STALL_REPO(선택, reconciler 체크아웃) + TASK_ID·MODEL_ID·DEFAULT_BRANCH — 원격의 task status를 읽는다(fetch만, 쓰지 않는다).
#   - GITHUB_OUTPUT이 있으면 exit_code·attempts를 쓴다. 종료 코드는 항상 0(결과 점검이 판정한다).
set -uo pipefail

prompt=$1 resume=$2 out=$3 cwd=$4 budget=${5:-4200}
min_resume=300
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
mkdir -p "$out"
base_args=(exec --input - --cwd "$cwd" --permission full --output-format stream-json
           --output-last-message "$out/final-message.md" --diagnostics-dir "$out/diagnostics")
[ -n "${MODEL:-}" ] && base_args+=(--model "$MODEL")
[ -n "${EFFORT:-}" ] && [ "$EFFORT" != none ] && base_args+=(--effort "$EFFORT")
unset_args=()
for v in ${MCODE_UNSET:-}; do unset_args+=(-u "$v"); done

# 원격 기본 브랜치에 있는 점유한 task의 status. 읽지 못하면 빈 값 — 이어 돌리지 않고 결과 점검에 맡긴다.
remote_status() {
  [ -n "${STALL_REPO:-}" ] || return 0
  git -C "$STALL_REPO" fetch --quiet origin "$DEFAULT_BRANCH" 2>/dev/null || return 0
  git -C "$STALL_REPO" show "origin/$DEFAULT_BRANCH:data/reconciliation-tasks/$MODEL_ID.json" 2>/dev/null \
    | python3 -c 'import json,os,sys; print(next((t.get("status","") for t in json.load(sys.stdin) if t.get("id")==os.environ["TASK_ID"]),""))' 2>/dev/null \
    || true
}

max_resumes=3
remain=$budget
current=$prompt
session_args=()
code=0
for attempt in $(seq 1 $(( max_resumes + 1 ))); do
  started=$(date +%s)
  env "${unset_args[@]}" mcode "${base_args[@]}" --timeout "${remain}s" "${session_args[@]}" \
    < "$current" > "$out/transcript.jsonl" 2> "$out/stderr.log"
  code=$?
  remain=$(( remain - ($(date +%s) - started) ))
  tail -n 5 "$out/stderr.log" || true
  [ "$attempt" -le "$max_resumes" ] || break
  read -r verdict session_id < <(python3 "$here/planner_retry_verdict.py" --claim-status executing \
    --transcript "$out/transcript.jsonl" --exit-code "$code" --remote-status "$(remote_status)" \
    2>>"$out/retry-verdict.log" || echo "unknown -")
  [ "$code" -eq 0 ] && [ "$verdict" != stalled ] && break
  if [ "$verdict" != retryable ] && [ "$verdict" != stalled ]; then
    echo "재시도 안 함 — 판정: $verdict"; break
  fi
  if [ "$remain" -lt "$min_resume" ]; then
    echo "재시도 안 함 — 남은 mcode 예산 ${remain}s(< ${min_resume}s)"; break
  fi
  echo "::warning::mcode ${attempt}차가 $verdict($(tail -n 1 "$out/retry-verdict.log" 2>/dev/null)) — 세션 $session_id 를 이어서 다시 돌린다($(( attempt + 1 ))차, 남은 예산 ${remain}s)"
  mv "$out/transcript.jsonl" "$out/transcript-attempt${attempt}.jsonl"
  mv "$out/stderr.log" "$out/stderr-attempt${attempt}.log"
  [ -d "$out/diagnostics" ] && mv "$out/diagnostics" "$out/diagnostics-attempt${attempt}"
  current=$resume
  session_args=(--session "$session_id")
done
if [ -n "${GITHUB_OUTPUT:-}" ]; then
  { echo "exit_code=$code"; echo "attempts=$attempt"; } >> "$GITHUB_OUTPUT"
fi
[ "$code" -eq 0 ] || echo "::warning::mcode가 exit $code로 끝남 — 결과 점검은 계속한다"
exit 0
