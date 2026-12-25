#!/usr/bin/env python3
"""리뷰가 사람 승인을 요구하며 승인한 task의 승인 요청을 PocketAide에 넣는다(README 「승인 요청」).

이 스크립트는 **요청만** 한다. commit status는 사람이 앱에서 승인해야 붙는다(템플릿 pr-manual-approval P8).
모델은 관여하지 않는다 — 요청 문구도 판정기 출력·PR·task 기록에서 기계적으로 만든다.

  select  요청할 task 한 건을 골라 요청 내용(JSON)을 만든다. 읽기 전용이고 MCP 자격 증명 없이 돈다
          (대상 레포의 판정기를 실행하므로 요청 권한이 있는 job과 나눈다).
  send    요청을 넣고 그 사실을 기록 브랜치에 남긴다.

고르는 조건(모두 참, `review.reviewedAt`이 오래된 것부터 한 건):
  - 실행 단계 게이트(select_execute_target.judge)가 「승인 대기」로 본다 — approved, 준비 완료, status 아직 없음
  - PR이 열려 있고 head가 `manualApproval.sha` 그대로이며 기본 브랜치와 충돌하지 않는다
  - 같은 레포·sha·context로 요청한 기록이 없다. 새 커밋을 다시 리뷰하면 sha가 달라져 새로 요청한다
  - 최근 24시간 요청이 --daily-limit 미만이고, 최근 1시간 안에 실패한 요청이 없다

기록: `manual-approval-requests` 브랜치의 requests.json(커밋은 항상 하나). 도구는 중복을 막지 않고 PocketAide 요청은
만료되지 않으므로 이 기록이 중복을 막는 유일한 장치다. 그래서 보내기 **전에** `sending`을 먼저 push한다.
  requested  요청이 들어감
  sending·unknown  들어갔는지 알 수 없음(중단·응답 유실) — 자동으로 다시 보내지 않는다. 앱에 없으면 --force로 보낸다
  failed     서버가 거절함 — 1시간 뒤 다시 시도한다

종료 코드: 0 = 정상(요청할 것 없음 포함), 1 = 요청 실패·결과 불명, 2 = 데이터·사용법 오류
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mcp_call  # noqa: E402
import select_execute_target as sxt  # noqa: E402

TOOL = "github_commit_status_request"
STATE_BRANCH = "manual-approval-requests"
STATE_FILE = "requests.json"
JUDGE = "scripts/review-policy/judge.py"
POLICY = "docs/review-policy.md"
EXPLANATION_MAX = 2000
SENT = {"requested", "sending", "unknown"}


class RequestError(Exception):
    pass


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_time(text) -> dt.datetime | None:
    try:
        value = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def stamp(value: dt.datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def request_key(repository: str, sha: str, context: str) -> str:
    return f"{repository}@{sha}:{context}"


# ── 기록 브랜치 ──────────────────────────────────────────────────────────────


def git(repo: Path, *args, stdin: str | None = None, ok=(0,)):
    proc = subprocess.run(["git", "-C", str(repo), *args], input=stdin, capture_output=True, text=True)
    if proc.returncode not in ok:
        raise RequestError(f"git {args[0]} 실패: {proc.stderr.strip()[-300:]}")
    return proc


def read_state(repo: Path) -> tuple[dict, str]:
    """({key: 기록}, 브랜치 커밋). 브랜치가 없을 때만 빈 기록이다 — 읽지 못한 것을 없음으로 보면 중복 요청한다."""
    ref = f"refs/heads/{STATE_BRANCH}"
    if git(repo, "ls-remote", "--exit-code", "origin", ref, ok=(0, 2)).returncode == 2:
        return {}, ""
    git(repo, "fetch", "--quiet", "origin", ref)  # 커밋이 하나뿐이다. --depth를 주면 다시 push할 때 거절될 수 있다
    head = git(repo, "rev-parse", "FETCH_HEAD").stdout.strip()
    try:
        state = json.loads(git(repo, "show", f"{head}:{STATE_FILE}").stdout)
    except ValueError as exc:
        raise RequestError(f"{STATE_BRANCH}/{STATE_FILE}: {exc}") from exc
    if not isinstance(state, dict):
        raise RequestError(f"{STATE_BRANCH}/{STATE_FILE}: 객체가 아님")
    return state, head


def write_state(repo: Path, state: dict, head: str) -> str:
    """기록을 커밋 하나로 바꿔 push한다. 그 사이 브랜치가 움직였으면 실패한다."""
    text = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    blob = git(repo, "hash-object", "-w", "--stdin", stdin=text).stdout.strip()
    tree = git(repo, "mktree", stdin=f"100644 blob {blob}\t{STATE_FILE}\n").stdout.strip()
    commit = git(repo, "-c", "user.name=reconciler-bot", "-c", "user.email=reconciler@dlddu.dev",
                 "commit-tree", tree, "-m", f"manual-approval: {len(state)} requests").stdout.strip()
    ref = f"refs/heads/{STATE_BRANCH}"
    git(repo, "push", "--quiet", f"--force-with-lease={ref}:{head}", "origin", f"{commit}:{ref}")
    return commit


def hold_reason(state: dict, now: dt.datetime, daily_limit: int) -> str | None:
    """이번에는 아무것도 요청하지 않을 이유."""
    recent = [(r, parse_time(r.get("at"))) for r in state.values()]
    if any(r.get("status") == "failed" and at and now - at < dt.timedelta(hours=1) for r, at in recent):
        return "최근 1시간 안에 요청이 실패함 — 잠시 뒤 다시 시도"
    sent = sum(1 for r, at in recent if r.get("status") in SENT and at and now - at < dt.timedelta(hours=24))
    if sent >= daily_limit:
        return f"최근 24시간 요청 {sent}건 — 한도 {daily_limit}건"
    return None


# ── 대상 레포 읽기 ───────────────────────────────────────────────────────────


def fetch_text(gh: sxt.GitHub, repository: str, path: str, ref: str) -> str:
    body = gh.get(f"/repos/{repository}/contents/{path}?ref={ref}")
    if not isinstance(body, dict) or body.get("encoding") != "base64":
        raise sxt.ApprovalCheckError(f"{repository}/{path}: 파일 내용이 아님")
    return base64.b64decode(body["content"]).decode("utf-8")


def changed_files(gh: sxt.GitHub, repository: str, number: str) -> list[dict]:
    files = []
    for page in range(1, 31):
        got = gh.get(f"/repos/{repository}/pulls/{number}/files?per_page=100&page={page}")
        if not isinstance(got, list):
            raise sxt.ApprovalCheckError(f"{repository}#{number} files 응답 형식이 이상함")
        files += got
        if len(got) < 100:
            break
    return files


def run_judge(gh: sxt.GitHub, repository: str, base_ref: str, files: list[dict]) -> tuple[dict, dict, str]:
    """({케이스: [경로]}, {케이스: 대상 설명}, 문제). 워크플로와 같이 base 쪽 판정기에 변경 경로만 준다."""
    try:
        judge, policy = fetch_text(gh, repository, JUDGE, base_ref), fetch_text(gh, repository, POLICY, base_ref)
    except sxt.ApprovalCheckError:
        return {}, {}, "기본 브랜치에 판정기나 정책 문서가 없어 걸린 규칙을 확인하지 못함"
    paths = [p for f in files for p in (f.get("filename"), f.get("previous_filename")) if p]
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "judge.py").write_text(judge, encoding="utf-8")
        (Path(tmp) / "policy.md").write_text(policy, encoding="utf-8")
        try:
            # 토큰이 든 환경은 넘기지 않는다.
            proc = subprocess.run([sys.executable, "-I", "judge.py", "--policy", "policy.md"], cwd=tmp, timeout=60,
                                  input="\n".join(paths) + "\n", capture_output=True, encoding="utf-8",
                                  env={"PATH": os.environ.get("PATH", ""), "PYTHONUTF8": "1"})
        except subprocess.TimeoutExpired:
            return {}, {}, "판정기가 60초 안에 끝나지 않아 걸린 규칙을 확인하지 못함"
    if proc.returncode == 0:
        return {}, {}, "지금 판정기로는 걸리는 규칙이 없음(status가 없는 이유는 확인 필요)"
    hits: dict[str, list[str]] = {}
    for line in proc.stdout.splitlines():
        case, sep, path = line.partition("\t")
        if sep and path:
            hits.setdefault(case.strip(), []).append(path.strip())
    if proc.returncode != 1 or not hits:
        return {}, {}, f"판정기가 판정하지 못함(종료 코드 {proc.returncode}) — 걸린 규칙을 확인하지 못함"
    names = dict(re.findall(r"^\| *([A-Z]+[0-9]+) *\| *(.+?) *\|", policy, re.M))
    return hits, names, ""


def wait_mergeable(gh: sxt.GitHub, ref: dict, sleep=time.sleep):
    """GitHub는 mergeable을 뒤늦게 계산한다(null). 몇 번 다시 보고, 그래도 모르면 None."""
    pr = ref["pr"]
    for _ in range(4):
        if pr.get("mergeable") is not None:
            break
        sleep(3)
        pr = gh.get(f"/repos/{ref['owner']}/{ref['repo']}/pulls/{ref['number']}")
    return pr.get("mergeable")


# ── 요청 문구 ────────────────────────────────────────────────────────────────


def clip(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def listed(items: list[str], limit: int) -> str:
    return ", ".join(items[:limit]) + (f" 외 {len(items) - limit}개" if len(items) > limit else "")


def explain(ref: dict, attempt: dict, files: list[dict], hits: dict, names: dict, problem: str,
            behind: int | None, now: dt.datetime) -> str:
    """승인 화면에 보일 설명. 앞에서부터 중요하고, 길면 리뷰 의견이 줄어든다."""
    pr, review = ref["pr"], attempt.get("review") or {}
    lines = [f"[하려는 일] {clip(pr.get('title'), 200)}"]
    if hits:
        lines.append("[걸린 규칙]")
        # 케이스 설명은 첫 대시·코드 앞의 이름 부분이면 충분하다. 경로만 적힌 케이스는 파일 목록이 대신한다.
        for case, paths in sorted(hits.items())[:6]:
            name = clip(re.split(r" — |`", names.get(case, ""))[0], 80)
            lines.append(f"- {case}{f' {name}' if name else ''}: {listed(paths, 4)}")
    else:
        lines.append(f"[걸린 규칙] {problem}")
    add, sub = (sum(f.get(k) or 0 for f in files) for k in ("additions", "deletions"))
    lines.append(f"[변경] 파일 {len(files)}개 +{add}/-{sub}: {listed([f.get('filename', '?') for f in files], 6)}")
    lines.append(f"[위험도] {(attempt.get('plan') or {}).get('riskLevel') or '기록 없음'}")
    reviewed = parse_time(review.get("reviewedAt"))
    age = (now - reviewed).days if reviewed else None
    fresh = ["리뷰 시각 기록 없음" if age is None else f"리뷰 {age}일 전" if age > 0 else "리뷰 24시간 이내", "리뷰한 커밋 그대로", "충돌 없음"]
    if behind:
        fresh.append(f"기본 브랜치가 {behind}커밋 앞섬")
    lines.append("[신선도] " + " · ".join(fresh))
    tail = ("[승인하면] 다음 실행이 이 PR을 자동으로 머지·반영한다.\n"
            "[거절하면] status만 붙지 않고 작업은 그대로 남는다. 다시 계획시키려면 Claude에서 「정합성 작업 반려」로 사유를 남긴다.")
    reason = re.split(r"\n\s*허용한 차이", review.get("reason") or "")[0]
    head = clip_lines(lines, EXPLANATION_MAX - len(tail) - 120)
    room = EXPLANATION_MAX - len(head) - len(tail) - len("\n[리뷰 의견] \n")
    return f"{head}\n[리뷰 의견] {clip(reason, min(room, 500)) or '기록 없음'}\n{tail}"


def clip_lines(lines: list[str], limit: int) -> str:
    text = "\n".join(lines)
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


# ── select ───────────────────────────────────────────────────────────────────


def select(data: Path, state: dict, gh: sxt.GitHub, *, target: str | None, force: bool, daily_limit: int,
           now: dt.datetime, sleep=time.sleep) -> tuple[dict | None, list[str]]:
    """(요청 내용 | None, 요약 줄)."""
    notes = []
    if not force:
        hold = hold_reason(state, now, daily_limit)
        if hold:
            return None, [f"이번에는 요청하지 않음: {hold}"]
    models, tasks = sxt.load_models(data), sxt.load_tasks(data)
    candidates = sxt.resolve_explicit(target, tasks) if target else tasks
    for model_id, task in sorted(candidates, key=sxt.approval_order):
        name, attempts = f"{model_id}/{task.get('id')}", task.get("attempts")
        if task.get("status") != "approved" or not sxt.is_enabled(models.get(model_id)) or not attempts:
            continue
        attempt = attempts[-1]
        manual = (attempt.get("review") or {}).get("manualApproval")
        if not isinstance(manual, dict):
            continue
        url = str((attempt.get("preparation") or {}).get("pullRequestUrl") or "")
        m = sxt.PR_URL_RE.match(url.strip())
        repository = f"{m.group(1)}/{m.group(2)}" if m else ""
        key = request_key(repository, manual.get("sha"), manual.get("context"))
        known = (state.get(key) or {}).get("status")
        if known in SENT and not force:
            if known != "requested":
                notes.append(f"⚠️ `{name}`: 이전 요청이 들어갔는지 알 수 없음 — 앱에 없으면 force로 다시 요청 ({url})")
            continue
        try:
            verdict, why, _ = sxt.judge(task, gh)
            if verdict != sxt.WAITING:
                notes.append(f"`{name}`: {sxt.VERDICT_LABEL.get(verdict, '승인 끝남')} — {why}")
                continue
            ref, err = sxt.fetch_pr(url, gh)
            bound = err or sxt.check_pr_bound(ref, manual["sha"], "사람 승인")
            if bound:
                notes.append(f"`{name}`: {bound[1]}")
                continue
            mergeable = wait_mergeable(gh, ref, sleep)
            if not mergeable:
                notes.append(f"`{name}`: " + ("기본 브랜치와 충돌 — 승인해도 머지할 수 없어 요청하지 않음. 거부해 다시 계획해야 함"
                                              if mergeable is False else "머지 가능 여부를 아직 알 수 없음 — 다음에 다시 봄"))
                continue
            base = (ref["pr"].get("base") or {}).get("ref") or "main"
            files = changed_files(gh, repository, ref["number"])
            hits, names, problem = run_judge(gh, repository, base, files)
        except sxt.ApprovalCheckError as exc:
            notes.append(f"⚠️ `{name}`: 확인 불가 — {exc}")
            continue
        try:
            behind = gh.get(f"/repos/{repository}/compare/{base}...{manual['sha']}").get("behind_by")
        except sxt.ApprovalCheckError:
            behind = None
        owner = repository.split("/")[0]
        payload = {
            "key": key, "target": name,
            "arguments": {
                "repository": repository, "sha": manual["sha"], "context": manual["context"], "state": "success",
                "description": f"수동 승인 — {owner}", "target_url": url.strip(),
                "requester": clip(f"reconciler 승인 요청 워크플로 — {name}", 200),
                "explanation": explain(ref, attempt, files, hits, names, problem, behind, now),
            },
        }
        return payload, [f"요청 대상: `{name}` — {url}", *notes]
    return None, ["요청할 대상 없음", *notes]


# ── send ─────────────────────────────────────────────────────────────────────


def refused(exc: Exception) -> bool:
    """서버가 요청을 분명히 거절했나. 전송 오류·시간 초과는 들어갔을 수도 있다."""
    text = str(exc)
    return (isinstance(exc, mcp_call.McpError) and text.startswith((f"{TOOL}:", "tools/call:"))
            and not re.search(r"timeout|timed out|deadline|connection|EOF", text, re.I))


def send(repo: Path, payload: dict, call, *, force: bool, run_url: str, now=utcnow) -> tuple[int, str]:
    state, head = read_state(repo)
    key, target = payload["key"], payload["target"]
    if (state.get(key) or {}).get("status") in SENT and not force:
        return 0, f"이미 요청함: `{target}`"
    entry = {"target": target, "url": payload["arguments"].get("target_url"), "at": stamp(now()), "run": run_url,
             "status": "sending"}
    state[key] = entry
    head = write_state(repo, state, head)
    code, text = 0, ""
    try:
        result = call(TOOL, payload["arguments"])
        entry["status"] = "requested"
        try:
            entry["requestId"] = json.loads(result).get("id")
        except (ValueError, AttributeError):
            pass
        text = f"승인 요청을 넣음: `{target}`"
    except (mcp_call.McpError, OSError, ValueError) as exc:
        entry["status"] = "failed" if refused(exc) else "unknown"
        entry["error"] = str(exc)[:300]
        code = 1
        text = (f"요청 실패(1시간 뒤 다시 시도): `{target}` — {entry['error']}" if entry["status"] == "failed" else
                f"요청이 들어갔는지 알 수 없음(자동으로 다시 보내지 않음): `{target}` — {entry['error']}")
    write_state(repo, state, head)
    return code, text


# ── 명령 ─────────────────────────────────────────────────────────────────────


def emit(path: str | None, text: str) -> None:
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=".", help="기록 브랜치를 읽고 쓸 reconciler checkout")
    parser.add_argument("--force", action="store_true", help="이미 요청한 기록과 한도를 무시한다(--target과 함께)")
    parser.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    parser.add_argument("--summary-file", default=os.environ.get("GITHUB_STEP_SUMMARY"))
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_sel = sub.add_parser("select")
    p_sel.add_argument("--data", required=True, help="data/ 가 있는 경로(data-snapshot 체크아웃)")
    p_sel.add_argument("--target", default="", help="<tbm_id>/<rct_id>, 비우면 가장 오래 기다린 것")
    p_sel.add_argument("--daily-limit", type=int, default=5)
    p_sel.add_argument("--out", required=True, help="요청 내용을 쓸 JSON 파일")
    p_sel.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL") or sxt.DEFAULT_API)
    p_send = sub.add_parser("send")
    p_send.add_argument("--payload", required=True)
    p_send.add_argument("--url", required=True, help="MCP 주소(로컬 OIDC 프록시)")
    p_send.add_argument("--run-url", default="")
    args = parser.parse_args(argv)
    repo = Path(args.repo)

    try:
        if args.cmd == "send":
            payload = json.loads(Path(args.payload).read_text(encoding="utf-8"))
            client = mcp_call.McpClient(args.url)
            client.initialize()
            code, text = send(repo, payload, client.call_tool, force=args.force, run_url=args.run_url)
            print(("::error::" if code else "") + text)
            emit(args.summary_file, f"- {text}\n")
            return code
        target = args.target.strip() or None
        if args.force and not (target and "/" in target):
            raise RequestError("--force는 <tbm_id>/<rct_id> 지목과 함께만 쓴다")
        gh = sxt.GitHub(api=args.api_url, token=os.environ.get("GITHUB_TOKEN") or None)
        payload, notes = select(Path(args.data), read_state(repo)[0], gh, target=target, force=args.force,
                                daily_limit=args.daily_limit, now=utcnow())
    except (RequestError, sxt.SelectionError, mcp_call.McpError, OSError, ValueError) as exc:
        print(f"::error::{exc}")
        return 2
    summary = "#### 승인 요청 대상\n" + "".join(f"- {n}\n" for n in notes)
    if payload:
        Path(args.out).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        summary += f"\n```\n{payload['arguments']['explanation']}\n```\n"
    print(summary, end="")
    emit(args.summary_file, summary)
    emit(args.github_output, f"found={'true' if payload else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
