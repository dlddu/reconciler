`reconciler-work-review` 스킬(`{{SKILL_DIR}}/SKILL.md`)을 읽고 그 절차대로 이번 리뷰 판정을 끝까지 수행하라. 스킬의 `$SKILL_DIR`은 `{{SKILL_DIR}}`이다.

- reconciler 체크아웃 경로: `{{REPO_DIR}}` (이 경로에서만 작업한다)
- 러너가 점유한 task: task_id=`{{TASK_ID}}`, model_id=`{{MODEL_ID}}`, 점유 커밋=`{{CLAIM_COMMIT}}`
- 준비된 PR: `{{PULL_REQUEST_URL}}` (비어 있으면 직접 액션)
- MCP 서버 `k3s`가 연결돼 있다. 토큰은 대상 레포 읽기용으로만 발급받는다(권한이 있는지 시험하려고 쓰기 권한을 요청하지 않는다).
- reconciler push 자격 증명은 체크아웃에 이미 설정돼 있다(`git push`만 하면 된다). reconciler용 토큰을 발급받지 않는다.

끝나면 최종 판정(status)과 근거를 짧게 보고하라.
