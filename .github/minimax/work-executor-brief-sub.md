# 서브 지침 — 어떻게 할 것인가, 무엇을 하지 말 것인가

메인 지침의 핵심 규칙을 지키되, 아래는 결과물의 품질을 위한 보조 규칙이다. 스킬 본문과 보조 스크립트에 반영하라. 메인 지침과 어긋나면 메인 지침이 우선한다.

## 실행 품질
- 첫 step 전에 plan의 전제를 다시 관측한다(대상 브랜치·PR의 존재와 head, 충돌 여부, 필요한 CI 결과). 전제가 어긋나면 아무것도 바꾸지 않고 종료 규칙(메인 3)으로 간다.
- 명령은 plan·executionGuide에 적힌 것을 기준으로 한다. 실패를 우회하려고 명령·대상·범위를 늘리지 않는다(충돌 해소, 코드 수정, 새 브랜치·PR 생성, 강제 머지 금지).
- 이미 준비 단계에서 끝난 step은 다시 하지 않는다 — 그 사실과 근거(커밋 SHA 등)를 log에 남기고 `succeeded` 또는 `skipped`로 적는다.
- 머지·적용처럼 되돌리기 어려운 동작 직후에는 결과(머지 커밋 SHA, 적용된 리비전)를 바로 기록해 둔다.

## 검증 품질
- check마다 실제로 실행한 명령과 관측값을 `detail`에 적는다. 실행하지 않은 결과, 추정한 결과를 적지 않는다.
- 첫 step 전에 마지막 attempt의 `review.reason`에서 「허용한 차이」를 모두 뽑아, 어느 step·check의 기대값을 바꾸는지 적어 두고 시작한다.
- 관측에 실패한 check는 `passed`로 두지 않는다. 재시도로 해결되지 않으면 `failed`와 그 사유를 남긴다.
- `asIsVersionAfter`는 러너와 같은 계약으로 잰다(`.github/scripts/select_drift_target.py`의 `script_env`·`VersionComputer`): 허용목록 환경만 넘기고, 데이터 소스의 새 체크아웃에서 돌린다. 재지 못하면 `null`로 두고 이유를 check detail에 적는다.

## 기록 분량과 표현
- 이 기록은 다음 단계(재감지·재계획)와 사람이 다시 읽는다. 길수록 낫지 않다.
- `entries[].log`는 step당 **300자 안팎** — 실행한 명령의 요지, exit code, 핵심 결과(SHA·개수·상태). 출력 전문을 붙이지 않는다.
- `checks[].detail`은 한두 줄. 기대값과 관측값을 함께 적는다.
- 실패·취소로 끝나면 원인을 한 곳(`verification.checks` 또는 실패한 entry의 `log`)에 분명히 남긴다. 다음 시도의 planner가 읽고 같은 범위를 다시 계획한다.

## 보조 스크립트로 쓰기를 맡길 때
- 디스크의 기존 파일이 아니라 **패치를 적용한 결과 레코드**를 검증한 뒤에만 쓴다.
- `attempts`는 배열이라 통째로 다시 쓰게 된다 — 마지막 항목의 `execution`·`verification` 말고는 바뀌지 않았는지(이전 항목, `plan`·`preparation`·`review`) 비교해 확인한다.
- `format: date-time`은 jsonschema 기본 FormatChecker가 선택 의존성(`rfc3339-validator`) 없이는 조용히 건너뛴다. 직접 검사한다(시간대 필수).
- 상태 전이는 `executing → verifying → succeeded|failed`, 전제 붕괴는 `executing → cancelled|failed`만 허용한다. 그 밖의 전이는 거부한다.
- 다른 task에 이미 있던 스키마 오류가 이번 task 쓰기를 막지 않게 한다(경고만).
- 스크립트를 썼다면 일부러 틀린 패치(필수 필드 누락·형식 위반·허용되지 않은 전이·plan 변경)로 쓰기가 실제로 거부되는지 돌려 확인한다.

## 하지 말 것
- 스키마 파일·`templates/`를 고치지 않는다. 검증에 실패하면 스키마를 바꿔 통과시키지 않는다.
- 사람 승인 status를 쓰지 않는다(`github_commit_status_create` 포함). 승인 판정을 다시 하거나 뒤집지 않는다.
- 재계획·재리뷰·재감지를 하지 않는다. 후속 task를 만들지 않는다. 다른 reconciler 단계 스킬로 넘어가지 않는다.
- 강제 push(`--force`, `--force-with-lease`)를 쓰지 않는다 — reconciler에도, 대상 레포에도. rebase 충돌이 나면 `rebase --abort` 후 중단·보고한다.
- `git add -A`/`git add .`를 쓰지 않는다. task 파일 경로만 스테이징한다.
- 토큰 값을 echo·로그·커밋 메시지·task 기록에 남기지 않는다. MCP 토큰 응답 원문도 남기지 않는다.
- 쓰기 권한이 있는 토큰으로 대상 레포를 읽지 않는다. write 토큰은 머지 직전에 받아 그 동작에만 쓴다.

## 마무리 점검
- SKILL.md가 메인 지침의 핵심 규칙을 빠짐없이 다루는지 점검한다.
- 본문을 한 번 다시 읽고 표기 오류(영어 단어가 섞인 깨진 문장, 빈 체크박스, 중복 어구)를 고친다.
