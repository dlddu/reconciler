`reconciler-work-executor` 스킬(`{{SKILL_DIR}}/SKILL.md`)을 읽고 그 절차대로 이번 실행·검증을 끝까지 수행하라. 스킬의 `$SKILL_DIR`은 `{{SKILL_DIR}}`이다.

- reconciler 체크아웃 경로: `{{REPO_DIR}}` (reconciler 기록은 이 경로에서만 쓴다)
- 러너가 점유한 task: task_id=`{{TASK_ID}}`, model_id=`{{MODEL_ID}}`, 점유 커밋=`{{CLAIM_COMMIT}}`
- {{ENV_NOTE}}
- reconciler push 자격 증명은 체크아웃에 이미 설정돼 있다(`git push`만 하면 된다). reconciler용 토큰을 발급받지 않는다.
- 시작할 때 마지막 attempt의 `review.reason`을 읽는다. 거기 적힌 「허용한 차이」는 리뷰가 실측하고 승인한 것이니, 그 항목은 계획의 옛 기대값이 아니라 리뷰가 적은 실측·통과 기준으로 판정하고 check `detail`에 함께 적는다. 리뷰에 없는 차이는 계획의 기대값대로 판정한다. PR head 불일치·required check 실패·충돌·사람 승인 미충족·테스트 실패는 허용한 차이로 넘기지 않는다.

끝나면 최종 status와 핵심 근거(실행 결과·검증 check)를 짧게 보고하라.
