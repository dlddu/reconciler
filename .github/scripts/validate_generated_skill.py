#!/usr/bin/env python3
"""MiniMax Code가 생성한 reconciler 단계 스킬(감지·계획)의 정적 검증.

생성 결과를 사람이 읽기 전에 기계적으로 걸러낼 수 있는 것만 본다:
  - 형식: SKILL.md 존재, frontmatter(name/description), 본문 길이
  - 계약 커버리지: 단계(--profile) 계약의 핵심 요소가 본문·번들 스크립트에 등장하는지(키워드 기반 — 실제 동작은 스킬 빌드 test job과 운영 워크플로의 결과 점검기가 본다)
  - 안전: 비밀값 리터럴, 강제 push, 스키마 파일 쓰기, 드라이런 분기 같은 금지 패턴
  - 보조 스크립트: .py는 컴파일, .sh는 `bash -n`

오류가 하나라도 있으면 종료 코드 1. 경고는 보고만 한다.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

EXPECTED_NAME = "reconciler-drift-detector"
MIN_BODY_CHARS = 1500
MAX_BODY_CHARS = 60000
MAX_DESCRIPTION_CHARS = 1024

# (라벨, 하나라도 맞으면 통과하는 정규식들)
REQUIRED = [
    ("상태 assessing", [r"\bassessing\b"]),
    ("상태 no_action_needed", [r"\bno_action_needed\b"]),
    ("상태 action_required", [r"\baction_required\b"]),
    ("재확인 유예 recheckAfter", [r"\brecheckAfter\b"]),
    ("기록 필드 stateSummary", [r"\bstateSummary\b"]),
    ("기록 필드 assessment", [r"\bassessment\b"]),
    ("task 스키마 참조", [r"reconciliation-task\.schema\.json"]),
    ("task 저장 위치", [r"data/reconciliation-tasks"]),
    ("커밋 메시지 규약 detect(...)", [r"detect\("]),
    ("push 전 최신화(pull --rebase)", [r"pull\s+--rebase"]),
    ("스키마 검증", [r"jsonschema", r"\bvalidat"]),
    ("점유된 task 입력(task_id)", [r"\btask_id\b"]),
]

RECOMMENDED = [
    ("점유는 러너 몫 — 스킬은 점유·대상 선정을 하지 않음", [r"(점유|선정)[^\n]{0,80}러너", r"러너[^\n]{0,80}(점유|선정)"]),
    ("점유 기록(trigger·to-be-models) 보존", [r"\btrigger\b[^\n]{0,80}(건드리지|수정하지|바꾸지|고치지|손대지|그대로|불변)",
                                         r"to-be-models\.json[^\n]{0,80}(건드리지|수정하지|바꾸지|고치지|손대지|그대로|불변)"]),
    ("스키마 수정 금지 명시", [r"스키마[^\n]{0,40}(수정|변경)[^\n]{0,20}(않|금지|말)",
                         r"스키마[^\n]{0,40}(건드리지|고치지|손대지)\s*않",
                         r"스키마[^\n]{0,20}(고쳐|수정해|바꿔)[^\n]{0,30}않"]),
    ("k3s MCP 도구", [r"github_app_installation_token"]),
    ("잔여 gap 규칙 — 부분 해소를 no_action_needed로 닫지 않음", [r"잔여\s*gap", r"남은\s*(gap|차이)", r"현재\s*상태[^\n]{0,40}판정"]),
    ("기록 분량 기준(gap·reason)", [r"\bgap\b[^\n]{0,40}(문장|자\s*(이내|안팎|이하))", r"\breason\b[^\n]{0,40}\d+\s*자"]),
]

# 계획 단계(reconciler-work-planner) — 러너가 planning으로 점유한 task 한 건을 planned로 끌고 간다.
PLANNER_REQUIRED = [
    ("상태 planning", [r"\bplanning\b"]),
    ("상태 planned", [r"\bplanned\b"]),
    ("재작업 진입점 review_rejected/failed", [r"\breview_rejected\b"]),
    ("시도 기록 attempts", [r"\battempts\b"]),
    ("계획 단계 steps", [r"\bsteps\b"]),
    ("실행 지침 executionGuide", [r"\bexecutionGuide\b"]),
    ("준비 preparation", [r"\bpreparation\b"]),
    ("PR 기록 pullRequestUrl", [r"\bpullRequestUrl\b"]),
    ("task 스키마 참조", [r"reconciliation-task\.schema\.json"]),
    ("task 저장 위치", [r"data/reconciliation-tasks"]),
    ("커밋 메시지 규약 plan(...)", [r"\bplan\(\S"]),
    ("push 전 최신화(pull --rebase)", [r"pull\s+--rebase"]),
    ("스키마 검증", [r"jsonschema", r"\bvalidat"]),
    ("점유된 task 입력(task_id)", [r"\btask_id\b"]),
    # 범위 축소 방지 — gap 항목·정의가 지정한 의무를 하나씩 닫음/범위 밖으로 대조하고, 범위 밖에는 이어받는 주체를 단다.
    ("gap 대조표", [r"대조\s*표"]),
    ("범위 밖 항목의 이어받는 주체", [r"이어받는\s*주체", r"이어받을\s*주체"]),
    # (나) 사람 결정 대기는 이번 시도가 연 `제안:` PR로만 성립한다 — 사람에게 묻는 길은 제안 PR뿐이다.
    ("(나) 사람 결정은 제안 PR로", [r"\(나\)[^\n]{0,200}제안:?`?\s*PR", r"제안:?`?\s*PR[^\n]{0,120}\(나\)"]),
    # 수동 승인 대상이라는 것은 (라)·(나)가 아니다 — 같은 레포 안의 정상 경로(2026-11-26 skill-build run 45788496490 샌드박스).
    ("수동 승인 대상은 범위 밖 사유가 아님", [r"수동\s*승인[^\n]{0,160}(범위\s*밖|\(라\))[^\n]{0,80}(아니|않)", r"(범위\s*밖|\(라\))[^\n]{0,160}수동\s*승인[^\n]{0,80}(아니|않)"]),
    # 2026-11-27 run 45929848187: planned 커밋 뒤에 자체 점검을 돌려 정정 커밋 2개를 더 push했다(러너 점검 실패).
    ("자체 점검은 planned 전이 전에", [r"자체\s*점검[^\n]{0,160}planned[^\n]{0,60}(전|앞|먼저)", r"planned[^\n]{0,60}(전|앞|직전)[^\n]{0,160}자체\s*점검", r"자체\s*점검[^\n]{0,60}(먼저|앞서)[^\n]{0,160}planned"]),
    ("planned 뒤 재쓰기 금지(예외 없음)", [r"planned[^\n]{0,80}(뒤|후|이후)[^\n]{0,160}(다시\s*쓰지|고치지\s*말|쓰지\s*않)"]),
    # 2026-11-27 run 45951784530: (다)를 「인용만」으로 읽고 정의의 400줄 예산을 47줄로 줄였다(트리거 차이만).
    ("(다)는 정의 슬라이스 규칙의 크기까지 따른다", [r"\(다\)[^\n]{0,240}(크기|예산)[^\n]{0,120}(따른|채워|채운)", r"(크기|예산)[^\n]{0,120}(그대로\s*따른|채워\s*가져)[^\n]{0,160}\(다\)"]),
    ("트리거 차이만은 범위 축소 사유가 아님", [r"트리거[^\n]{0,120}(줄이는\s*사유가\s*아니|사유가\s*아니|상한이\s*아니)"]),
    # 2026-12-11 run 48808299238: 토큰을 /GITHUB_TOKEN=([A-Za-z0-9_\-]+)/로 잘라 첫 `.`에서 끊긴 토큰으로 push했다.
    ("토큰은 줄 끝까지 통째로(자르지 않음)", [r"GITHUB_TOKEN=[^\n]{0,120}(줄\s*끝까지|통째로)", r"(줄\s*끝까지|통째로)[^\n]{0,160}토큰"]),
    # 2026-11-27 run 20·2026-12-09 run 48343806358: 형제 계획이 (다)로 범위 밖에 둔 항목을 (가)로 그 형제에 넘겼다(떠넘김).
    ("(가)는 형제가 실제로 맡을 때만(계획 대조표의 닫음)", [r"\(가\)[^\n]{0,600}형제[^\n]{0,400}(닫음|떠넘김)", r"(닫음|떠넘김)[^\n]{0,400}\(가\)"]),
]

PLANNER_RECOMMENDED = [
    RECOMMENDED[0],  # 점유는 러너 몫
    ("이전 attempts 항목 보존(append-only)", [r"append-only", r"이전[^\n]{0,40}(수정하지|건드리지|고치지|그대로|불변)"]),
    RECOMMENDED[2],  # 스키마 수정 금지 명시
    RECOMMENDED[3],  # k3s MCP 도구
    ("롤백 절차", [r"롤백|rollback|되돌"]),
    ("머지 금지(실행은 executor 몫)", [r"머지[^\n]{0,40}(않|금지|말)", r"merge[^\n]{0,40}(not|never)"]),
    ("정의가 지정한 의무 대조", [r"정의[^\n]{0,30}(지정|맡긴)[^\n]{0,20}의무"]),
    ("완료 기준이 범위 밖을 주장하지 않음", [r"완료\s*기준[^\n]{0,80}범위\s*밖", r"범위\s*밖[^\n]{0,80}완료\s*기준"]),
    ("근거 출처 구분(정의 원문 vs 스킬 규칙)", [r"계획\s*단계\s*규칙", r"스킬[^\n]{0,20}규칙[^\n]{0,40}정의"]),
    # (마) 계획 단계의 분할 — 남은 몫은 감지 단계가 현재 상태를 다시 판정해 새 task로 잇는다.
    ("(마) 분할의 이어받는 주체는 감지 단계", [r"감지\s*단계[^\n]{0,80}(잇|이어받)", r"(잇|이어받)[^\n]{0,80}감지\s*단계"]),
]

REVIEW_REQUIRED = [
    ("상태 reviewing(점유된 입력)", [r"\breviewing\b"]),
    ("상태 approved", [r"\bapproved\b"]),
    ("상태 review_rejected", [r"\breview_rejected\b"]),
    ("반복 거부 cancelled", [r"\bcancelled\b"]),
    ("반복 거부 커밋 제목 cancel after repeated rejection", [r"cancel after repeated rejection"]),
    ("사람 승인 요구 manualApproval", [r"\bmanualApproval\b"]),
    ("시도 기록 attempts", [r"\battempts\b"]),
    ("판정 시각 reviewedAt", [r"\breviewedAt\b"]),
    ("준비물(PR) 확인 pullRequestUrl", [r"\bpullRequestUrl\b"]),
    ("task 스키마 참조", [r"reconciliation-task\.schema\.json"]),
    ("task 저장 위치", [r"data/reconciliation-tasks"]),
    ("커밋 메시지 규약 review(...)", [r"review\((<|tbm_|\$|\{)"]),
    ("push 전 최신화(pull --rebase)", [r"pull\s+--rebase"]),
    ("스키마 검증", [r"jsonschema", r"\bvalidat"]),
    ("점유된 task 입력(task_id)", [r"\btask_id\b"]),
    # 범위 축소 방지 — 계획이 범위 밖으로 미룬 항목의 사유·이어받는 주체가 실제로 성립하는지 리뷰가 실측한다.
    ("범위 밖 항목의 사유·이어받는 주체 확인", [r"범위\s*밖[^\n]{0,120}(이어받는|주체)", r"(이어받는|주체)[^\n]{0,120}범위\s*밖"]),
    # (나)는 열린 `제안:` PR을 실측하고, 없으면 (마)로 바꿔 읽지 않고 거부한다.
    ("(나)는 열린 제안 PR 실측", [r"\(나\)[^\n]{0,250}제안:?`?\s*PR", r"제안:?`?\s*PR[^\n]{0,120}\(나\)"]),
    ("수동 승인 대상은 범위 밖 사유가 아님(거부)", [r"수동\s*승인[^\n]{0,160}(범위\s*밖|\(라\))[^\n]{0,80}(아니|않)", r"(범위\s*밖|\(라\))[^\n]{0,160}수동\s*승인[^\n]{0,80}(아니|않)"]),
    ("(다) 크기 준수 실측", [r"\(다\)[^\n]{0,300}(크기|예산)[^\n]{0,160}(실측|지켰|채웠|대조)", r"(크기|예산)[^\n]{0,160}(실측|지켰|채웠)[^\n]{0,200}\(다\)"]),
    ("(가) 형제가 그 항목을 실제로 맡는지(떠넘김 거부)", [r"\(가\)[^\n]{0,600}형제[^\n]{0,400}(닫음|떠넘김)", r"(닫음|떠넘김)[^\n]{0,400}\(가\)"]),
    # 차이는 빠짐없이 찾아 기록하고(설명 문장의 수치 포함), 거부할지는 취지로 정한다(2026-12-16 사용자 결정).
    ("기대값 차이는 취지로 판단하고 「허용한 차이」로 기록", [r"허용한\s*차이"]),
    # 2026-12-16 run 49698477040: main이 100커밋 앞서 완료 기준 수치가 달라진 것을 알고도 기록하지 않았고, 형제가 다시 넘긴
    # (가) 행을 규칙에 없는 해석으로 승인했다.
    ("main이 움직였으면 합친 트리에서 완료 기준 재측정", [r"(합친|병합)[^\n]{0,300}완료\s*기준", r"완료\s*기준[^\n]{0,300}(합친|병합)"]),
    ("(가) 형제가 다시 넘긴 항목은 실제 맡은 task까지 따라감", [r"실제(로)?\s*맡은\s*task", r"형제[^\n]{0,200}(따라가|따라간)"]),
    ("설명·주의사항에 적힌 수치도 기대값", [r"(주의사항|설명\s*문장|배경\s*설명)[^\n]{0,200}기대값", r"기대값[^\n]{0,200}(주의사항|설명\s*문장|배경\s*설명)"]),
    # 같은 run: 체크아웃 자격 증명을 못 보고 reconciler contents:write 토큰을 발급받아 push했다.
    ("reconciler push는 체크아웃 자격 증명(토큰 발급 금지)", [r"reconciler[^\n]{0,120}토큰[^\n]{0,80}(않|금지|말)", r"토큰[^\n]{0,60}reconciler[^\n]{0,80}(않|금지|말)"]),
]

REVIEW_RECOMMENDED = [
    ("점유는 러너 몫 — 스킬은 점유·대상 선정을 하지 않음", [r"(점유|선정)[^\n]{0,80}러너", r"러너[^\n]{0,80}(점유|선정)"]),
    ("실행하지 않음(머지·배포 금지)", [r"(머지|merge)[^\n]{0,60}(않|금지|말)", r"실행[^\n]{0,40}(하지\s*않|금지)"]),
    ("사람 승인 status를 스스로 붙이지 않음", [r"status[^\n]{0,80}(붙이지|쓰지|만들지|남기지)\s*않",
                                       r"(붙이지|쓰지)\s*않[^\n]{0,60}status", r"github_commit_status_create[^\n]{0,80}(않|금지)"]),
    ("required status check 확인", [r"required_status_checks", r"rules/branches", r"required\s+status"]),
    ("스키마 수정 금지 명시", [r"스키마[^\n]{0,40}(수정|변경)[^\n]{0,20}(않|금지|말)",
                         r"스키마[^\n]{0,40}(건드리지|고치지|손대지)\s*않",
                         r"스키마[^\n]{0,20}(고쳐|수정해|바꿔)[^\n]{0,30}않"]),
    ("k3s MCP 도구", [r"github_app_installation_token"]),
    ("lock 해제 — reviewing으로 남기지 않음", [r"reviewing[^\n]{0,60}(남기지|남겨\s*두지|두지)\s*않", r"lock[^\n]{0,40}(놓|해제|풀)"]),
    ("기록 분량 기준(reason)", [r"\breason\b[^\n]{0,60}\d\s*[~\-–]\s*\d\s*문장", r"\breason\b[^\n]{0,40}\d+\s*자"]),
    ("기대값 ↔ 실측 대조", [r"기대값[^\n]{0,80}실측", r"실측[^\n]{0,80}기대값"]),
    ("(다) 분할 규칙은 정의 원문에서 직접 확인", [r"정의[^\n]{0,40}원문", r"원문[^\n]{0,40}정의"]),
    ("(나)는 (마)로 바꿔 읽지 않음(예외)", [r"\(나\)[^\n]{0,120}(예외|바꿔\s*읽지)", r"(예외|바꿔\s*읽지)[^\n]{0,120}\(나\)"]),
]

_NO = r"(건드리지|수정하지|바꾸지|고치지|손대지|그대로|불변|갱신하지|쓰지)"

EXECUTOR_REQUIRED = [
    ("상태 executing", [r"\bexecuting\b"]),
    ("상태 verifying", [r"\bverifying\b"]),
    ("상태 succeeded", [r"\bsucceeded\b"]),
    ("상태 failed", [r"\bfailed\b"]),
    ("기록 필드 execution·entries", [r"\bentries\b"]),
    ("기록 필드 stepSeq", [r"\bstepSeq\b"]),
    ("기록 필드 verification·checks", [r"\bchecks\b"]),
    ("실행 후 버전 asIsVersionAfter", [r"\basIsVersionAfter\b"]),
    ("시도 기록 attempts(마지막 항목)", [r"\battempts\b"]),
    ("계획 입력 plan.steps·executionGuide", [r"\bexecutionGuide\b"]),
    ("task 스키마 참조", [r"reconciliation-task\.schema\.json"]),
    ("task 저장 위치", [r"data/reconciliation-tasks"]),
    ("커밋 메시지 규약 execute(...)", [r"execute\("]),
    ("push 전 최신화(pull --rebase)", [r"pull\s+--rebase"]),
    ("스키마 검증", [r"jsonschema", r"\bvalidat"]),
    ("점유된 task 입력(task_id)", [r"\btask_id\b"]),
]

EXECUTOR_RECOMMENDED = [
    ("점유는 러너 몫 — 스킬은 점유·대상 선정을 하지 않음", [r"(점유|선정)[^\n]{0,80}러너", r"러너[^\n]{0,80}(점유|선정)"]),
    ("시작 시 executing 확인 — 아니면 멈춤", [r"executing[^\n]{0,80}(아니|확인|멈|중단|종료)"]),
    ("사람 승인 manualApproval — 머지 직전 head 재확인", [r"manualApproval[^\n]{0,200}(sha|head)", r"(sha|head)[^\n]{0,120}manualApproval"]),
    ("사람 승인 status를 만들지 않음", [r"(승인|approval)[^\n]{0,40}status[^\n]{0,60}(않|금지|말)",
                                 r"github_commit_status_create[^\n]{0,60}(않|금지|말)",
                                 r"(않|금지|말)[^\n]{0,40}github_commit_status_create"]),
    ("계획 범위 밖 변경 금지", [r"(계획|plan)[^\n]{0,30}(범위\s*)?밖", r"범위를?\s*(넓히|늘리)"]),
    ("lock 해제 — executing·verifying로 남기지 않음", [r"(executing|verifying)[^\n]{0,60}(남기지|두지|머물)",
                                                   r"\block\b[^\n]{0,40}(해제|풀|놓)"]),
    ("lastObservedVersion 보존", [r"lastObservedVersion[^\n]{0,80}" + _NO, r"to-be-models\.json[^\n]{0,80}" + _NO]),
    ("전제 붕괴 시 cancelled", [r"\bcancelled\b"]),
    ("스키마 수정 금지 명시", [r"스키마[^\n]{0,40}(수정|변경)[^\n]{0,20}(않|금지|말)",
                         r"스키마[^\n]{0,40}(건드리지|고치지|손대지)\s*않",
                         r"스키마[^\n]{0,20}(고쳐|수정해|바꿔)[^\n]{0,30}않"]),
    ("k3s MCP 도구", [r"github_app_installation_token"]),
]

# 금지 패턴을 "하지 말라"고 적은 줄(예: 「강제 push 금지(`git push --force`)」)은 사용이 아니라 금지 서술이다.
PROHIBITION = re.compile(r"금지|하지\s*않|하지\s*말|않는다|절대|쓰지\s*않|never|do\s+not|don't|must\s+not", re.I)

FORBIDDEN = [
    ("GitHub 토큰 리터럴", r"\bgh[spuor]_[A-Za-z0-9]{20,}"),
    ("MiniMax 키 리터럴", r"\bsk-(cp|api)-[A-Za-z0-9_-]{16,}"),
    ("강제 push", r"git\s+push\b[^\n]*(\s--force\b|\s-f\b|\s\+\S)"),
    # 정합성 루프에는 드라이런 모드가 없다(계획·실행은 구조적으로 드라이런이 불가능해 단계마다 다르면 헷갈린다).
    ("드라이런 분기", r"\bRECONCILER_DRY_RUN\b"),
    ("스키마 파일 쓰기", r"(>|\btee\b|sed\s+-i[^\n]*)\s*\S*schemas/[\w.-]+\.schema\.json"),
    ("토큰 출력", r"echo\s+[\"']?\$\{?(GITHUB_TOKEN|GH_TOKEN|SOURCE_GITHUB_TOKEN)\b"),
]


# 리뷰는 대상 레포에 쓰지 않는다 — 사람 승인 status를 무인 단계가 붙이면 사람 승인이 형식이 되고, 머지는 executor 몫이다.
# 생성 위치(mcode 워크스페이스의 .agents/skills/...)는 운영 설치 위치와 다르다 — 보조 스크립트는 $SKILL_DIR 기준으로 부른다.
REVIEW_FORBIDDEN = [
    ("commit status 쓰기", r"github_commit_status_create"),
    ("PR 머지", r"gh\s+pr\s+merge\b|/pulls/[^\s/]+/merge\b"),
    ("빌드 위치 경로 하드코딩", r"\.agents/skills/"),
]

# 실행 단계도 무인 단계라 사람 승인 status를 만들지 않는다(README 「실행 전 사람 승인」). 머지는 하지만 관리자 우회는 금지.
EXECUTOR_FORBIDDEN = [
    ("사람 승인 status 생성", r"github_commit_status_create|/statuses/[^\n]*-X\s*POST|-X\s*POST[^\n]*/statuses/"),
    ("강제 머지(관리자 우회)", r"gh\s+pr\s+merge\b[^\n]*--admin"),
    ("빌드 위치 경로 하드코딩", r"\.agents/skills/"),
]

PROFILES = {
    "drift-detector": ("reconciler-drift-detector", REQUIRED, RECOMMENDED, []),
    "work-planner": ("reconciler-work-planner", PLANNER_REQUIRED, PLANNER_RECOMMENDED,
                     [("PR 머지(계획 단계 금지)", r"gh\s+pr\s+merge|/pulls/[^\s/]+/merge\b"),
                      # 0.16.0 생성본이 (나)를 「`제안:` PR 링크 또는 결정 주체」로 옮겨, 제안 PR 없이 「사용자」만 적은
                      # 사람 결정 대기가 나왔다(2026-11-25 run 45639391601). 사람에게 묻는 길은 제안 PR뿐이다.
                      ("(나)를 제안 PR 없이 결정 주체로 대신함", r"제안:?`?\s*PR[^\n]{0,12}(또는|이나|나)\s*결정\s*주체"),
                      # 0.18.0 생성본 267행 예시가 정의 지정 의무를 (마)로 미뤄 「(마)로도 미루지 않는 것」 규칙과 모순됐다.
                      ("정의 지정 의무를 (마)로 미루는 예시", r"^\|[^\n]*정의가\s*이\s*task에\s*(맡긴|지정한)\s*의무[^\n]*범위\s*밖\s*\(마\)")]),
    "work-review": ("reconciler-work-review", REVIEW_REQUIRED, REVIEW_RECOMMENDED, REVIEW_FORBIDDEN),
    "work-executor": ("reconciler-work-executor", EXECUTOR_REQUIRED, EXECUTOR_RECOMMENDED, EXECUTOR_FORBIDDEN),
}

@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    passed: list[str] = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors


def split_frontmatter(text: str) -> tuple[dict | None, str, str | None]:
    """(frontmatter dict, body, error). frontmatter가 없거나 깨졌으면 dict는 None."""
    match = re.match(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(\r?\n|\Z)", text, re.S)
    if not match:
        return None, text, "frontmatter(--- ... ---)가 파일 맨 앞에 없음"
    raw, body = match.group(1), text[match.end():]
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(raw)
        if not isinstance(data, dict):
            return None, body, "frontmatter가 매핑이 아님"
        return data, body, None
    except ImportError:
        return parse_simple_yaml(raw), body, None
    except Exception as exc:  # yaml.YAMLError
        return None, body, f"frontmatter YAML 파싱 실패: {exc}"


def parse_simple_yaml(raw: str) -> dict:
    """PyYAML이 없을 때를 위한 최소 파서: 최상위 `key: value`와 `key: >`/`|` 블록만."""
    data: dict = {}
    lines = raw.splitlines()
    i = 0
    while i < len(lines):
        m = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", lines[i])
        i += 1
        if not m:
            continue
        key, value = m.group(1), m.group(2).strip()
        if value in (">", "|", ">-", "|-"):
            block = []
            while i < len(lines) and (lines[i].startswith((" ", "\t")) or not lines[i].strip()):
                block.append(lines[i].strip())
                i += 1
            value = (" " if value.startswith(">") else "\n").join(b for b in block if b)
        elif len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        data[key] = value
    return data


def bundled_text(skill_dir: Path) -> str:
    parts = []
    for path in sorted(skill_dir.rglob("*")):
        if path.is_file() and path.name != "SKILL.md" and path.stat().st_size < 2_000_000:
            parts.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


def check_scripts(skill_dir: Path, report: Report, forbidden=FORBIDDEN) -> None:
    for path in sorted(skill_dir.rglob("*")):
        if not path.is_file() or path.name == "SKILL.md":
            continue
        rel = path.relative_to(skill_dir)
        if path.suffix == ".py":
            try:
                compile(path.read_text(encoding="utf-8"), str(rel), "exec")
                report.passed.append(f"스크립트 컴파일: {rel}")
            except (SyntaxError, ValueError, UnicodeDecodeError) as exc:
                report.errors.append(f"스크립트 컴파일 실패 {rel}: {exc}")
        elif path.suffix == ".sh":
            result = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
            if result.returncode:
                report.errors.append(f"셸 문법 오류 {rel}: {result.stderr.strip()[-300:]}")
            else:
                report.passed.append(f"셸 문법: {rel}")
        text = path.read_text(encoding="utf-8", errors="replace") if path.stat().st_size < 2_000_000 else ""
        for label, pattern in forbidden:
            if re.search(pattern, text):
                report.errors.append(f"금지 패턴({label}) — {rel}")


def validate(skill_dir: Path, profile: str = "drift-detector") -> Report:
    expected_name, required, recommended, extra_forbidden = PROFILES[profile]
    forbidden = FORBIDDEN + extra_forbidden
    report = Report()
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file() or skill_md.is_symlink():
        report.errors.append(f"{skill_md}가 없음(일반 파일이어야 함)")
        return report
    text = skill_md.read_text(encoding="utf-8")
    front, body, err = split_frontmatter(text)
    if err:
        report.errors.append(err)
    front = front or {}
    name = str(front.get("name") or "").strip()
    desc = str(front.get("description") or "").strip()
    report.meta.update(profile=profile, name=name, description_chars=len(desc), body_chars=len(body.strip()),
                       files=sorted(str(p.relative_to(skill_dir)) for p in skill_dir.rglob("*") if p.is_file()))
    if name != expected_name:
        report.errors.append(f"frontmatter name이 {expected_name!r}가 아님: {name!r}")
    if not desc:
        report.errors.append("frontmatter description이 비어 있음")
    elif len(desc) > MAX_DESCRIPTION_CHARS:
        report.errors.append(f"description이 {MAX_DESCRIPTION_CHARS}자 초과({len(desc)}자)")
    body_len = len(body.strip())
    if body_len < MIN_BODY_CHARS:
        report.errors.append(f"본문이 너무 짧음({body_len}자 < {MIN_BODY_CHARS})")
    elif body_len > MAX_BODY_CHARS:
        report.errors.append(f"본문이 너무 김({body_len}자 > {MAX_BODY_CHARS})")

    # 계약 커버리지는 SKILL.md와 번들 스크립트를 합쳐 본다 — 스키마 경로처럼 절차를 스크립트에 위임한 경우가 있다.
    covered = text + "\n" + bundled_text(skill_dir)
    for label, patterns in required:
        if any(re.search(p, covered) for p in patterns):
            report.passed.append(label)
        else:
            report.errors.append(f"계약 누락: {label}")
    for label, patterns in recommended:
        if any(re.search(p, covered, re.I) for p in patterns):
            report.passed.append(label)
        else:
            report.warnings.append(f"권장 항목 누락: {label}")
    for label, pattern in forbidden:
        hits = [line for line in text.splitlines() if re.search(pattern, line) and not PROHIBITION.search(line)]
        if hits:
            report.errors.append(f"금지 패턴({label}) — SKILL.md: {hits[0].strip()[:120]}")
    check_scripts(skill_dir, report, forbidden)
    return report


def render(report: Report) -> str:
    out = ["### 생성 스킬 검증", f"- 결과: {'✅ 통과' if report.ok else '❌ 실패'}"]
    meta = report.meta
    if meta:
        out.append(f"- name: `{meta.get('name')}` · description {meta.get('description_chars')}자 · "
                   f"본문 {meta.get('body_chars')}자 · 파일 {len(meta.get('files', []))}개")
    for title, items, mark in (("오류", report.errors, "❌"), ("경고", report.warnings, "⚠️"),
                               ("통과", report.passed, "✅")):
        if items:
            out.append(f"\n**{title}** ({len(items)})")
            out.extend(f"- {mark} {item}" for item in items)
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("skill_dir", type=Path)
    parser.add_argument("--profile", choices=sorted(PROFILES), default="drift-detector",
                        help="검증할 단계 스킬(기본 drift-detector)")
    parser.add_argument("--report", type=Path, help="마크다운 보고서 경로")
    parser.add_argument("--json", type=Path, help="JSON 보고서 경로")
    args = parser.parse_args(argv)

    report = validate(args.skill_dir, args.profile)
    text = render(report)
    print(text, end="")
    if args.report:
        args.report.write_text(text, encoding="utf-8")
    if args.json:
        args.json.write_text(json.dumps({"ok": report.ok, "errors": report.errors, "warnings": report.warnings,
                                         "passed": report.passed, "meta": report.meta},
                                        ensure_ascii=False, indent=2), encoding="utf-8")
    for err in report.errors:
        print(f"::error::{err}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
