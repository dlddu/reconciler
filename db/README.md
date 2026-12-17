# 운영 데이터 저장소 (git → DB)

`data/`의 ToBeModel·ReconciliationTask를 docstore의 SQLite DB로 옮긴다. 스키마·템플릿·워크플로·스크립트는 git에 남는다.

**상태: 준비 중.** 운영은 아직 git의 `data/`를 쓴다. 아래 「전환 전에 남은 것」이 끝나기 전에는 아무것도 바뀌지 않는다.

## 풀려는 문제

| 문제 | 전환 뒤 |
| --- | --- |
| 커밋 과다·레포 비대 (하루 150~290 커밋) | 운영 기록이 main에 커밋되지 않는다. 이력은 `change` 테이블에 바뀐 부분만 남는다(실측 평균 3.9 KB, 레코드 전체는 평균 32 KB) |
| task 파일 통째 손상 (2026-12-12 run 48930497417) | 쓰기 단위가 파일이 아니라 레코드다. push 하나가 task를 둘 이상 바꾸면 거절된다 |

## 구조

```
DB(원본) ──materialize──▶ 로컬 bare 레포 ──clone──▶ ws/reconciler (점유 스크립트·스킬·점검기)
    ▲                          │ pre-receive 훅
    └───── record_write ◀──────┘ (git push = DB 쓰기)
    └──export──▶ 스냅샷 브랜치 ──▶ 데이터 브라우저, 다음 materialize의 시작점
```

- **git은 실행 안의 작업 형식으로만 남는다.** 점유·점검 스크립트, push 전 검사, 스킬은 그대로 git을 다루고, 원격만 로컬
  bare 레포로 바뀐다. 스킬 빌드의 샌드박스와 같은 모양이다.
- **쓰기는 한 문장이다.** `record_write` 뷰에 INSERT 하면 트리거가 전제(rev) 확인 → 레코드 갱신 → 이력 기록을 함께 한다.
  감지 점유처럼 모델과 task를 함께 바꿀 때도 전부 아니면 전무다.
- **직접 UPDATE·DELETE는 트리거가 거절한다.** 이력 없는 변경을 만들 수 없고, 이력은 고치거나 지울 수 없다.
- **경쟁.** 같은 레코드가 먼저 바뀌었으면 push가 거절되고 로컬 원격이 최신 상태로 갱신된다. 점유 스크립트는 지금의
  재시도 경로로 전제를 다시 본다. 다른 레코드의 변경은 충돌하지 않는다.
- **응답 유실.** 커밋 SHA가 `write_id`다. 쓰기 응답을 잃으면 이력에서 적용 여부를 되묻는다.

| 테이블 | 내용 |
| --- | --- |
| `model` · `task` | 현재 레코드. `doc`이 JSON 원문이고 `status`·`created_at`·`updated_at`·`enabled`는 거기서 나오는 열 |
| `change` | 추가만 되는 이력. `message` = 커밋 제목, `delta` = `[{p: 경로, o: 이전, n: 이후}]` |
| `meta` | 스키마 버전 |

조회 예: `SELECT status, count(*) FROM task GROUP BY status`,
`SELECT at, message FROM change WHERE model_id = ? AND record_id = ? ORDER BY seq`

## 스냅샷

`export`가 `data/` 모양과 `data/.snapshot.json`(어디까지 담았는지)을 만든다. **커밋이 하나뿐인 전용 브랜치**에 덮어써
main의 이력을 늘리지 않는다. `--base`로 주면 그 뒤의 변경만 DB에서 받는다. 스냅샷은 읽기 전용이며 고쳐도 DB에 반영되지 않는다.

## 전환 전에 남은 것

1. docstore·`db_query`/`db_exec` 테넌시 반영 — `reconciler_db.py`의 `McpTransport`와 접속 문자열만 바뀐다.
2. 운영 워크플로 4종과 `*-claude.yml`: 점유 앞에 프록시 기동 + `materialize`, 체크아웃 교체. `contents: write` 제거.
3. 스냅샷 내보내기 워크플로, 데이터 브라우저의 읽기 위치, flux-cd-apps `reconciler-trigger`의 사전 확인.
4. 스킬 빌드 test의 샌드박스·replay 픽스처(지금은 git 이력에서 후보를 찾는다).
5. plugin-marketplace의 reconciler 스킬. 사람 세션은 셸에서 MCP에 닿지 못하므로 쓰기 SQL을 만들어 주는 헬퍼가 필요하다.

## 전환 절차

1. CronWorkflow 3개(`reconciler-trigger`)를 suspend 하고 돌고 있는 실행이 끝나기를 기다린다. 점유 중
   (`assessing`·`planning`·`reviewing`·`executing`·`verifying`) task가 남으면 풀거나 그대로 옮길지 정한다.
2. `init` → `import --message "import from git <sha>"` → `verify`. `verify`가 「일치」가 아니면 멈춘다.
3. 첫 스냅샷을 내보내고 워크플로·스킬·트리거 PR을 머지한다.
4. 단계마다 수동으로 한 번씩 돌려 확인한 뒤 주기를 켠다.
5. main에서 `data/`를 지운다(이전 이력은 git에 남는다).

**되돌리기**: 주기를 멈추고 `export` 결과를 main의 `data/`에 커밋한 뒤 워크플로·스킬 PR을 되돌린다. 전환 뒤의 변경도 함께 돌아온다.
