#!/usr/bin/env python3
"""reconciler 운영 데이터의 DB 게이트웨이 — 설계는 db/README.md.

DB가 원본이다. 실행마다 DB 내용을 러너 로컬 bare 레포로 펼치고(materialize), 그 레포로의 push를 pre-receive 훅이
레코드 단위 compare-and-set으로 DB에 옮긴다(receive). 점유·점검 스크립트와 스킬은 지금처럼 git만 다룬다.

  init         빈 DB에 스키마를 만든다
  import       data/ 를 빈 DB에 넣는다(중단되면 이어서 넣는다)
  verify       data/ 와 DB 내용이 같은지 본다
  export       DB를 data/ 모양으로 내보낸다(--base 스냅샷이 있으면 그 뒤 변경만 받는다)
  materialize  코드 체크아웃 + DB 데이터로 로컬 bare 원격과 작업 복제본을 만든다
  receive      pre-receive 훅 본체
  check        이 신원으로 DB에 닿는지 본다
  open         사람 세션: main + data-snapshot으로 작업 복제본을 만든다(DB 접속 없음)
  submit       사람 세션: 커밋을 data-inbox/ 브랜치로 올리고 DB 반영 결과를 기다린다(DB 접속 없음)
  apply-inbox  data-inbox.yml: 올라온 커밋을 DB에 옮긴다
종료 코드: 0 = 성공, 1 = 실패·불일치·거절, 2 = 사용법
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODELS_FILE = "data/to-be-models.json"
TASKS_DIR = "data/reconciliation-tasks"
CURSOR_FILE = "data/.snapshot.json"
BRANCH = "main"
SNAPSHOT_BRANCH = "data-snapshot"
INBOX = "data-inbox/"
BATCH_BYTES = 900_000
COLUMNS = ("write_id", "kind", "model_id", "record_id", "base_rev", "doc", "delta", "message", "actor", "run_url")


class DbError(Exception):
    pass


class Stale(DbError):
    """다른 워커가 같은 레코드를 먼저 바꿨다."""


class Transient(DbError):
    """연결이 잠깐 끊겼다(게이트웨이 502·503·504, 연결 끊김). 같은 요청을 다시 보내면 된다."""


# 운영에서 homelab-k3s-mcp 앞단이 가끔 502를 돌려준다(2026-12 실측: 약 460회 중 12회). 응답이 없으면 적용 여부를 모르므로
# 읽기만 그대로 다시 보내고, 쓰기는 write_rows가 write_id로 적용 여부를 확인한 뒤에만 다시 보낸다.
TRANSIENT_MARKS = ("HTTP 502", "HTTP 503", "HTTP 504", "Remote end closed", "UNEXPECTED_EOF", "Connection reset",
                   "Connection refused", "timed out", "Bad Gateway", "status 503")
RETRY_DELAYS = (2, 5, 10)


def retrying(call):
    """Transient면 RETRY_DELAYS만큼 쉬며 다시 부른다."""
    for delay in (*RETRY_DELAYS, None):
        try:
            return call()
        except Transient as exc:
            if delay is None:
                raise
            print(f"::warning::DB 연결이 잠깐 끊김 — {delay}초 뒤 다시 시도: {str(exc)[:200]}", file=sys.stderr)
            time.sleep(delay)


# ── 전송 ─────────────────────────────────────────────────────────────────────


class SqliteTransport:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.execute("PRAGMA foreign_keys=ON")

    def query(self, sql, params=()):
        try:
            return [list(r) for r in self.conn.execute(sql, params)], False
        except sqlite3.Error as exc:
            raise DbError(str(exc)) from exc

    def execute(self, sql, params=None):
        try:
            if params is None:
                self.conn.executescript(sql)
            else:
                self.conn.execute(sql, params)
        except sqlite3.Error as exc:
            raise classify(str(exc)) from exc


class HttpTransport:
    """docstore의 /_db API를 직접 부른다(클러스터 안)."""

    def __init__(self, base: str, database: str):
        self.url = f"{base.rstrip('/')}/_db/{database}"

    def _post(self, op, body):
        req = urllib.request.Request(f"{self.url}/{op}", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            raise classify(f"HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:500]}") from exc
        except OSError as exc:
            raise Transient(f"{op}: {exc}") from exc

    def query(self, sql, params=()):
        out = retrying(lambda: self._post("_query", {"sql": sql, "params": list(params), "max_rows": 10000}))
        return out["rows"], out["truncated"]

    def execute(self, sql, params=None):
        self._post("_exec", {"sql": sql} if params is None else {"sql": sql, "params": list(params)})


class McpTransport:
    """homelab-k3s-mcp의 db_query·db_exec(GitHub Actions에서는 mcp_oidc_proxy.py를 거친다)."""

    def __init__(self, url: str, database: str):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import mcp_call
        self.error, self.database = mcp_call.McpError, database
        self.client = mcp_call.McpClient(url)
        def initialize():
            try:
                self.client.initialize()
            except (mcp_call.McpError, OSError, ValueError) as exc:
                raise classify(f"MCP 연결 실패: {exc}") from exc
        retrying(initialize)

    def _call(self, tool, args):
        try:
            return json.loads(self.client.call_tool(tool, {"database": self.database, **args}))
        except self.error as exc:
            raise classify(str(exc)) from exc
        except OSError as exc:
            raise Transient(f"{tool}: {exc}") from exc
        except ValueError as exc:
            raise DbError(f"{tool}: {exc}") from exc

    def query(self, sql, params=()):
        out = retrying(lambda: self._call("db_query", {"sql": sql, "params": list(params), "max_rows": 10000}))
        return out["rows"], out["truncated"]

    def execute(self, sql, params=None):
        self._call("db_exec", {"sql": sql} if params is None else {"sql": sql, "params": list(params)})


def classify(text: str) -> DbError:
    if "stale: base_rev" in text:
        return Stale(text)
    return Transient(text) if any(mark in text for mark in TRANSIENT_MARKS) else DbError(text)


def connect(spec: str):
    """sqlite:<파일> · http(s)://<docstore>#<db> · mcp+http(s)://<서버>/mcp#<db>"""
    if spec.startswith("sqlite:"):
        return SqliteTransport(spec[len("sqlite:"):])
    url, _, database = spec.partition("#")
    if database and url.startswith("mcp+"):
        return McpTransport(url[len("mcp+"):], database)
    if database and url.startswith(("http://", "https://")):
        return HttpTransport(url, database)
    raise DbError(f"--db 형식이 아님: {spec}")


# ── 레코드 ───────────────────────────────────────────────────────────────────


def compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def pretty(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def same(a, b) -> bool:
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def diff(old, new, path=()) -> list:
    """[{p: 경로, o: 이전, n: 이후}] — o가 없으면 추가, n이 없으면 삭제. 배열은 자리로 비교한다."""
    if isinstance(old, dict) and isinstance(new, dict):
        out = []
        for k in [*old, *(k for k in new if k not in old)]:
            if k not in new:
                out.append({"p": [*path, k], "o": old[k]})
            elif k not in old:
                out.append({"p": [*path, k], "n": new[k]})
            else:
                out += diff(old[k], new[k], (*path, k))
        return out
    if isinstance(old, list) and isinstance(new, list):
        n = min(len(old), len(new))
        out = [op for i in range(n) for op in diff(old[i], new[i], (*path, i))]
        out += [{"p": [*path, i], "n": new[i]} for i in range(n, len(new))]
        out += [{"p": [*path, i], "o": old[i]} for i in range(len(old) - 1, n - 1, -1)]
        return out
    return [] if same(old, new) else [{"p": list(path), "o": old, "n": new}]


def revert(new, delta: list):
    """delta를 거꾸로 적용해 이전 문서를 되살린다."""
    doc = json.loads(json.dumps(new))
    for op in reversed(delta):
        if not op["p"]:
            doc = op["o"]
            continue
        target = doc
        for key in op["p"][:-1]:
            target = target[key]
        last = op["p"][-1]
        if "o" not in op:
            del target[last]
        elif "n" not in op and isinstance(target, list):
            target.insert(last, op["o"])
        else:
            target[last] = op["o"]
    return doc


def split_files(files: dict) -> dict:
    """{파일: 배열} → {(kind, model_id, record_id): 레코드}, 파일 순서 유지."""
    out = {}
    for rel, records in sorted(files.items(), key=lambda kv: (kv[0] != MODELS_FILE, kv[0])):
        if not isinstance(records, list):
            raise DbError(f"{rel}: JSON 배열이 아님")
        for rec in records:
            rid = rec.get("id") if isinstance(rec, dict) else None
            if not rid:
                raise DbError(f"{rel}: id 없는 항목")
            if rel == MODELS_FILE:
                key = ("model", rid, rid)
            else:
                key = ("task", Path(rel).stem, rid)
                if rec.get("toBeModelId") != Path(rel).stem:
                    raise DbError(f"{rel}: {rid}의 toBeModelId가 파일 이름과 다름")
            if key in out:
                raise DbError(f"{rel}: id 중복 {rid}")
            out[key] = rec
    return out


def is_data_file(rel: str) -> bool:
    return rel == MODELS_FILE or (rel.startswith(TASKS_DIR + "/") and rel.endswith(".json") and rel.count("/") == 2)


def read_data(root: Path) -> dict:
    paths = [root / MODELS_FILE, *sorted((root / TASKS_DIR).glob("*.json"))]
    return {str(p.relative_to(root)): json.loads(p.read_text(encoding="utf-8")) for p in paths if p.exists()}


def write_data(root: Path, files: dict) -> None:
    for rel, records in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(pretty(records), encoding="utf-8")


# ── DB 읽기·쓰기 ─────────────────────────────────────────────────────────────


def query_all(db, sql: str, page: int = 5000) -> list:
    """정렬이 정해진 조회를 끝까지 읽는다(docstore는 한 번에 10000행·약 1 MiB까지만 준다)."""
    rows = []
    while True:
        got, truncated = db.query(f"{sql} LIMIT ? OFFSET ?", [page, len(rows)])
        rows += got
        if len(got) < page and not truncated:
            return rows


def fetch_changes(db, cursor: int):
    """cursor 뒤에 바뀐 것: ([(key, rev, doc | None)], 새 cursor). doc None은 삭제."""
    # change_seq 순서로 끊어 읽으므로 도중에 다시 바뀐 레코드는 더 큰 번호로 뒤 페이지에 나온다.
    rows_out, at = [], cursor
    while True:
        rows, truncated = db.query(
            "SELECT kind, model_id, record_id, rev, change_seq, doc FROM ("
            " SELECT 'model' AS kind, id AS model_id, id AS record_id, rev, change_seq, doc FROM model WHERE change_seq > ?1"
            " UNION ALL SELECT 'task', model_id, id, rev, change_seq, doc FROM task WHERE change_seq > ?1"
            " UNION ALL SELECT kind, model_id, record_id, rev, seq, NULL FROM change WHERE op = 'delete' AND seq > ?1"
            ") ORDER BY change_seq", [at])
        for kind, mid, rid, rev, seq, doc in rows:
            rows_out.append(((kind, mid, rid), rev, None if doc is None else json.loads(doc)))
            at = seq
        if not truncated:
            return rows_out, at
        if not rows:
            raise DbError("한 행이 조회 한도를 넘음")


def apply_changes(files: dict, revs: dict, changes) -> set:
    """files·revs를 제자리에서 갱신하고 바뀐 파일을 돌려준다."""
    touched = set()
    for (kind, mid, rid), rev, doc in changes:
        rel = MODELS_FILE if kind == "model" else f"{TASKS_DIR}/{mid}.json"
        records = files.setdefault(rel, [])
        i = next((i for i, r in enumerate(records) if r["id"] == rid), None)
        name = f"{kind}:{mid}:{rid}"
        if doc is None:
            revs.pop(name, None)
            if i is not None:
                del records[i]
        else:
            revs[name] = rev
            if i is None:
                records.append(doc)
            else:
                records[i] = doc
        touched.add(rel)
    return touched


def insert_sql(n: int) -> str:
    row = "(" + ",".join("?" * len(COLUMNS)) + ")"
    return f"INSERT INTO record_write ({', '.join(COLUMNS)}) VALUES " + ",".join([row] * n)


def write_rows(db, rows: list[dict]) -> None:
    """한 문장으로 쓴다(전부 아니면 전무). 응답을 잃었으면 write_id로 적용 여부를 되묻는다.

    연결이 잠깐 끊긴 것이면, 적용되지 않았음을 확인한 뒤에만 다시 보낸다 — 이미 적용된 쓰기를 다시 보내면
    자기 자신과 경쟁해 stale로 거절된다."""
    params = [r.get(c) for r in rows for c in COLUMNS]
    last = rows[-1]

    def written() -> bool:
        found, _ = db.query("SELECT count(*) FROM change WHERE write_id = ? AND kind = ? AND model_id = ? AND record_id = ?",
                            [last["write_id"], last["kind"], last["model_id"], last["record_id"]])
        return bool(found[0][0])

    for delay in (*RETRY_DELAYS, None):
        try:
            db.execute(insert_sql(len(rows)), params)
            return
        except DbError as exc:
            try:
                if written():
                    return
            except DbError:
                raise exc from None
            if not isinstance(exc, Transient) or delay is None:
                raise
            print(f"::warning::DB 쓰기 응답을 잃음(적용 안 됨 확인) — {delay}초 뒤 다시 보냄: {str(exc)[:200]}", file=sys.stderr)
            time.sleep(delay)


def load_state(db, base: Path | None):
    """(files, revs, cursor). base 스냅샷이 있으면 그 뒤 변경만 받는다."""
    files, revs, cursor = {}, {}, 0
    if base:
        meta = json.loads((base / CURSOR_FILE).read_text(encoding="utf-8"))
        files, revs, cursor = read_data(base), meta["revs"], meta["cursor"]
        head = db.query("SELECT coalesce(max(seq), 0) FROM change")[0][0][0]
        if cursor > head:
            raise DbError(f"스냅샷 cursor {cursor}가 DB의 {head}보다 앞섬 — 다른 DB의 스냅샷")
    changes, cursor = fetch_changes(db, cursor)
    apply_changes(files, revs, changes)
    if not files.get(MODELS_FILE):
        raise DbError("DB에 모델이 없음 — 이관 전이거나 잘못된 DB")
    restore_order(db, files)
    return files, revs, cursor


def restore_order(db, files: dict) -> None:
    """파일 안 순서는 pos(생성 순서)다 — 변경 순으로 받은 것을 되돌린다."""
    pos = {(m, i): p for m, i, p in query_all(
        db, "SELECT '' AS m, id, pos FROM model UNION ALL SELECT model_id, id, pos FROM task ORDER BY 1, 2")}
    for rel, records in files.items():
        mid = "" if rel == MODELS_FILE else Path(rel).stem
        records.sort(key=lambda r: pos.get((mid, r["id"]), 1 << 60))


# ── 이관 ─────────────────────────────────────────────────────────────────────


def import_data(db, root: Path, message: str, actor: str) -> int:
    existing = {(k, m, r) for k, m, r in query_all(
        db, "SELECT 'model', id, id FROM model UNION ALL SELECT 'task', model_id, id FROM task ORDER BY 1, 2, 3")}
    others = db.query("SELECT count(*) FROM change WHERE write_id <> 'import'")[0][0][0]
    if others:
        raise DbError(f"이관 뒤의 변경 {others}건이 이미 있음 — import는 빈 DB에만 한다")
    batch, size, count = [], 0, 0
    for (kind, mid, rid), rec in split_files(read_data(root)).items():
        if (kind, mid, rid) in existing:
            continue
        doc = compact(rec)
        if batch and size + len(doc.encode()) > BATCH_BYTES:
            write_rows(db, batch)
            batch, size = [], 0
        batch.append({"write_id": "import", "kind": kind, "model_id": mid, "record_id": rid, "base_rev": 0,
                      "doc": doc, "message": message, "actor": actor})
        size += len(doc.encode())
        count += 1
    if batch:
        write_rows(db, batch)
    return count


def compare(files_a: dict, files_b: dict) -> list[str]:
    a, b = split_files(files_a), split_files(files_b)
    out = [f"{'/'.join(k)}: {'DB에 없음' if k not in b else 'data/에 없음' if k not in a else '내용이 다름'}"
           for k in {**a, **b} if k not in a or k not in b or not same(a[k], b[k])]
    if not out and list(a) != list(b):
        out.append("레코드 순서가 다름")
    return out


# ── 로컬 원격 ────────────────────────────────────────────────────────────────


def git(repo: Path, *args, env=None, stdin=None, check=True):
    proc = subprocess.run(["git", "-C", str(repo), *args], input=stdin, capture_output=True, env=env)
    if check and proc.returncode:
        raise DbError(f"git {' '.join(args[:3])} 실패: {proc.stderr.decode('utf-8', 'replace').strip()[-400:]}")
    return proc


def out(repo: Path, *args, env=None) -> str:
    return git(repo, *args, env=env).stdout.decode("utf-8").strip()


def materialize(db_spec: str, code: Path, bare: Path, work: Path, base: Path | None, actor: str,
                run_url: str, max_tasks: int) -> dict:
    files, revs, cursor = load_state(connect(db_spec), base)
    work.mkdir(parents=True)
    archive = git(code, "archive", "--format=tar", "HEAD").stdout
    subprocess.run(["tar", "-x", "-C", str(work)], input=archive, check=True)
    shutil.rmtree(work / "data", ignore_errors=True)
    write_data(work, files)
    git(work, "init", "--quiet", "-b", BRANCH)
    ident = ["-c", "user.name=reconciler-bot", "-c", "user.email=reconciler@dlddu.dev"]
    git(work, "add", "-A", "-f")
    git(work, *ident, "commit", "--quiet", "-m", f"db: materialize seq {cursor}")
    subprocess.run(["git", "init", "--quiet", "--bare", "-b", BRANCH, str(bare)], check=True)
    git(work, "remote", "add", "origin", str(bare.resolve()))
    git(work, "push", "--quiet", "-u", "origin", BRANCH)
    save_state(bare, {"db": db_spec, "actor": actor, "run_url": run_url, "max_tasks": max_tasks,
                      "cursor": cursor, "revs": revs})
    hook = bare / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{Path(__file__).resolve()}" receive --bare "$(pwd)"\n')
    hook.chmod(0o755)
    return {"cursor": cursor, "models": len(files[MODELS_FILE]), "tasks": len(revs) - len(files[MODELS_FILE])}


def state_path(bare: Path) -> Path:
    return bare / "reconciler-db.json"


def save_state(bare: Path, state: dict) -> None:
    tmp = state_path(bare).with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(state_path(bare))


def validators(bare: Path, rev: str) -> dict:
    import jsonschema
    made = {}
    for kind, name in (("model", "to-be-model"), ("task", "reconciliation-task")):
        schema = json.loads(git(bare, "show", f"{rev}:schemas/{name}.schema.json").stdout)
        cls = jsonschema.validators.validator_for(schema)
        made[kind] = cls(schema, format_checker=cls.FORMAT_CHECKER)
    return made


def blob(bare: Path, rev: str, rel: str) -> list:
    proc = git(bare, "show", f"{rev}:{rel}", check=False)
    if proc.returncode:
        return []
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise DbError(f"{rel}가 JSON으로 읽히지 않음({exc})") from exc


def rows_for_push(bare: Path, old: str, new: str, state: dict) -> list[dict]:
    """push된 커밋을 차례로 record_write 행으로 바꾼다. 커밋 하나 = write_id 하나, 커밋 제목 = message."""
    revs, checks, rows = dict(state["revs"]), validators(bare, old), []
    for sha in out(bare, "rev-list", "--reverse", f"{old}..{new}").split():
        parents = out(bare, "rev-list", "--parents", "-n", "1", sha).split()[1:]
        if len(parents) != 1:
            raise DbError(f"{sha[:9]}: 머지 커밋은 받지 않는다")
        changed = [f for f in git(bare, "diff", "--name-only", "-z", parents[0], sha).stdout.decode().split("\0") if f]
        outside = [f for f in changed if not is_data_file(f)]
        if outside:
            raise DbError(f"{sha[:9]}: 운영 데이터 밖의 파일 변경 — {', '.join(outside[:5])}")
        before = split_files({f: blob(bare, parents[0], f) for f in changed})
        after = split_files({f: blob(bare, sha, f) for f in changed})
        subject = out(bare, "log", "-1", "--format=%s", sha)
        touched = set()
        for key in {**before, **after}:
            a, b = before.get(key), after.get(key)
            if a is not None and b is not None and same(a, b):
                continue
            kind, mid, rid = key
            touched.add(key)
            if b is not None:
                err = next(iter(checks[kind].iter_errors(b)), None)
                if err:
                    raise DbError(f"{sha[:9]}: {rid} 스키마 위반 — {'/'.join(map(str, err.absolute_path))}: {err.message[:200]}")
            name = f"{kind}:{mid}:{rid}"
            base_rev = revs.get(name, 0) if a is not None else 0
            rows.append({"write_id": sha, "kind": kind, "model_id": mid, "record_id": rid, "base_rev": base_rev,
                         "doc": None if b is None else compact(b),
                         "delta": None if a is None else compact(diff(a, b) if b is not None else [{"p": [], "o": a}]),
                         "message": subject, "actor": state["actor"], "run_url": state["run_url"] or None})
            if b is None:
                revs.pop(name, None)
            else:
                revs[name] = base_rev + 1
        tasks = sorted(f"{mid}/{rid}" for kind, mid, rid in touched if kind == "task")
        if state["max_tasks"] and len(tasks) > state["max_tasks"]:
            raise DbError(f"{sha[:9]}: 커밋 하나가 task {len(tasks)}건을 바꿈(한도 {state['max_tasks']}) — {', '.join(tasks[:8])}")
        models = sorted({mid for _, mid, _ in touched})
        if state["max_tasks"] and len(models) > 1:
            raise DbError(f"{sha[:9]}: 커밋 하나가 모델 {len(models)}개를 바꿈 — {', '.join(models[:8])}")
    state["next_revs"] = revs
    return rows


def refresh(bare: Path, state: dict, db) -> None:
    """DB의 최신 내용을 로컬 원격 끝에 커밋으로 얹는다 — 진 쪽이 fetch하면 새 상태에서 전제를 다시 볼 수 있다."""
    # 훅 안에서는 push된 객체가 격리돼 있고 ref를 바꿀 수 없다. 새 커밋은 그 객체를 쓰지 않으므로 격리 밖에서 만든다.
    env = {k: v for k, v in os.environ.items()
           if k not in ("GIT_QUARANTINE_PATH", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")}
    changes, cursor = fetch_changes(db, state["cursor"])
    rels = {MODELS_FILE if k[0] == "model" else f"{TASKS_DIR}/{k[1]}.json" for k, _, _ in changes}
    files = {rel: blob(bare, BRANCH, rel) for rel in rels}
    revs = state["revs"]
    touched = apply_changes(files, revs, changes)
    with tempfile.TemporaryDirectory() as tmp:
        env["GIT_INDEX_FILE"] = str(Path(tmp) / "index")
        git(bare, "read-tree", BRANCH, env=env)
        for rel in touched:
            oid = git(bare, "hash-object", "-w", "--stdin", env=env, stdin=pretty(files[rel]).encode()).stdout.decode().strip()
            git(bare, "update-index", "--add", "--cacheinfo", f"100644,{oid},{rel}", env=env)
        tree = out(bare, "write-tree", env=env)
    if tree != out(bare, "rev-parse", f"{BRANCH}^{{tree}}", env=env):
        ident = {f"GIT_{who}_{what}": v for who in ("AUTHOR", "COMMITTER")
                 for what, v in (("NAME", "reconciler-bot"), ("EMAIL", "reconciler@dlddu.dev"))}
        commit = out(bare, "commit-tree", tree, "-p", BRANCH, "-m", f"db: refresh seq {cursor}", env={**env, **ident})
        git(bare, "update-ref", f"refs/heads/{BRANCH}", commit, env=env)
    state["cursor"] = cursor
    save_state(bare, state)


def receive(bare: Path, lines: list[str]) -> int:
    state = json.loads(state_path(bare).read_text(encoding="utf-8"))
    try:
        for line in lines:
            old, new, ref = line.split()
            if ref != f"refs/heads/{BRANCH}" or not int(new, 16) or not int(old, 16):
                raise DbError(f"{ref}: 기본 브랜치에 더하는 push만 받는다")
            if git(bare, "merge-base", "--is-ancestor", old, new, check=False).returncode:
                raise DbError("강제 push는 받지 않는다")
            rows = rows_for_push(bare, old, new, state)
            if not rows:
                continue
            db = connect(state["db"])
            try:
                write_rows(db, rows)
            except Stale:
                refresh(bare, state, db)
                # 점유 스크립트의 push()가 이 낱말로 「원격이 앞섬」을 알아보고 새 상태에서 다시 시도한다.
                print("fetch first — DB의 같은 레코드가 먼저 바뀌었다. `git pull --rebase` 뒤 전제를 다시 확인한다", file=sys.stderr)
                return 1
            state["revs"] = state.pop("next_revs")
            save_state(bare, state)
    except DbError as exc:
        print(f"reconciler DB 기록 거절: {exc}", file=sys.stderr)
        return 1
    return 0


# ── 사람 세션 ────────────────────────────────────────────────────────────────
# 사람 세션의 셸은 DB에 닿지 못한다. 커밋을 브랜치로 올리면 data-inbox.yml이 받아 DB에 옮긴다.


def has_remote_branch(repo: Path, branch: str) -> bool:
    return bool(out(repo, "ls-remote", "--heads", "origin", f"refs/heads/{branch}"))


def open_session(url: str, work: Path) -> str:
    """'db' | 'git'. 스냅샷 브랜치가 없으면 전환 전이므로 main 체크아웃 그대로 둔다."""
    proc = subprocess.run(["git", "clone", "--quiet", "--depth", "1", "--branch", BRANCH, url, str(work)],
                          capture_output=True, text=True)
    if proc.returncode:
        raise DbError(f"클론 실패: {proc.stderr.strip()[-300:]}")
    if not has_remote_branch(work, SNAPSHOT_BRANCH):
        return "git"
    git(work, "fetch", "--quiet", "--depth", "1", "origin", f"{SNAPSHOT_BRANCH}:refs/remotes/origin/{SNAPSHOT_BRANCH}")
    git(work, "rm", "-r", "--quiet", "--ignore-unmatch", "data")
    git(work, "checkout", f"origin/{SNAPSHOT_BRANCH}", "--", "data")
    cursor = json.loads((work / CURSOR_FILE).read_text(encoding="utf-8"))["cursor"]
    for key, value in (("user.name", "reconciler-bot"), ("user.email", "reconciler@dlddu.dev")):
        git(work, "config", key, value)
    git(work, "commit", "--quiet", "--allow-empty", "-m", f"db: base seq {cursor}")
    return "db"


def session_base(repo: Path, tip: str = "HEAD") -> str:
    base = out(repo, "log", "-1", "--format=%H", tip, "--", CURSOR_FILE)
    if not base:
        raise DbError(f"{CURSOR_FILE}를 담은 기준 커밋이 없음 — open으로 만든 복제본이 아님")
    return base


def submit(repo: Path, timeout: int, interval: float = 5.0) -> str:
    """DB에 반영되면 data-inbox.yml이 브랜치를 지운다. 거절되면 사유를 제목에 적은 커밋을 얹는다."""
    if out(repo, "status", "--porcelain"):
        raise DbError("커밋하지 않은 변경이 있음")
    base, tip = session_base(repo), out(repo, "rev-parse", "HEAD")
    if base == tip:
        raise DbError("올릴 커밋이 없음")
    branch = f"{INBOX}{tip[:12]}"
    git(repo, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(interval)
        line = out(repo, "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
        if not line:
            return branch
        if line.split()[0] != tip:
            git(repo, "fetch", "--quiet", "--depth", "1", "origin", branch)
            raise DbError(out(repo, "log", "-1", "--format=%s", "FETCH_HEAD"))
    raise DbError(f"{timeout}초 안에 결과가 나오지 않음 — 반영 여부를 모른다. Actions의 「Data Inbox」에서 {branch}를 확인한다")


def apply_inbox(db, repo: Path, actor: str, run_url: str) -> int:
    base = session_base(repo)
    revs = json.loads(git(repo, "show", f"{base}:{CURSOR_FILE}").stdout)["revs"]
    rows = rows_for_push(repo, base, "HEAD", {"revs": revs, "max_tasks": 1, "actor": actor, "run_url": run_url})
    if not rows:
        raise DbError("바뀐 레코드가 없음")
    try:
        write_rows(db, rows)
    except Stale as exc:
        raise Stale("스냅샷을 받은 뒤 같은 레코드가 바뀌었다. open부터 다시 한다") from exc
    return len(rows)


def check(db) -> str:
    try:
        version = db.query("SELECT value FROM meta WHERE key = 'schema_version'")[0]
    except DbError as exc:
        if "database_not_found_exception" in str(exc):
            return "접속됨 — DB는 아직 없음(이관 전)"
        raise
    return f"접속됨 — 스키마 {version[0][0]}, 이력 {db.query('SELECT count(*) FROM change')[0][0][0]}건"


def init(db) -> str:
    if not check_missing(db):
        return "이미 있음"
    db.execute("BEGIN;\n" + (ROOT / "db" / "schema.sql").read_text(encoding="utf-8") + "\nCOMMIT;")
    return "만듦"


def check_missing(db) -> bool:
    try:
        return not db.query("SELECT 1 FROM sqlite_master WHERE name = 'record_write'")[0]
    except DbError as exc:
        if "database_not_found_exception" in str(exc):
            return True
        raise


# ── CLI ──────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    env_db = os.environ.get("RECONCILER_DB")

    def add(name, *, db=True):
        p = sub.add_parser(name)
        if db:
            p.add_argument("--db", default=env_db, required=not env_db, help=connect.__doc__)
        return p

    add("init")
    p = add("import")
    p.add_argument("--root", type=Path, default=ROOT)
    p.add_argument("--message", required=True)
    p.add_argument("--actor", default="reconciler-import")
    p = add("verify")
    p.add_argument("--root", type=Path, default=ROOT)
    p = add("export")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--base", type=Path)
    p = add("materialize")
    p.add_argument("--code", type=Path, default=ROOT)
    p.add_argument("--bare", type=Path, required=True)
    p.add_argument("--work", type=Path, required=True)
    p.add_argument("--base", type=Path)
    p.add_argument("--actor", required=True)
    p.add_argument("--run-url", default="")
    p.add_argument("--max-tasks", type=int, default=1, help="커밋 하나가 바꿀 수 있는 task 수(0 = 제한 없음)")
    p = add("receive", db=False)
    p.add_argument("--bare", type=Path, required=True)
    add("check")
    p = add("open", db=False)
    p.add_argument("--url", default="https://github.com/dlddu/reconciler.git")
    p.add_argument("--work", type=Path, required=True)
    p = add("submit", db=False)
    p.add_argument("--work", type=Path, required=True)
    p.add_argument("--timeout", type=int, default=420, help="결과를 기다릴 초")
    p = add("apply-inbox")
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--actor", required=True)
    p.add_argument("--run-url", default="")
    args = ap.parse_args(argv)

    try:
        if args.cmd == "receive":
            return receive(args.bare, sys.stdin.read().splitlines())
        if args.cmd == "materialize":
            print(compact(materialize(args.db, args.code, args.bare, args.work, args.base, args.actor,
                                      args.run_url, args.max_tasks)))
            return 0
        if args.cmd == "open":
            mode = open_session(args.url, args.work)
            print(f"{mode}: " + ("커밋한 뒤 submit으로 올린다" if mode == "db" else "전환 전 — 커밋을 main에 바로 push한다"))
            return 0
        if args.cmd == "submit":
            print(f"DB에 반영됨 ({submit(args.work, args.timeout)})")
            return 0
        db = connect(args.db)
        if args.cmd == "init":
            print(init(db))
        elif args.cmd == "check":
            print(check(db))
        elif args.cmd == "apply-inbox":
            print(f"레코드 변경 {apply_inbox(db, args.repo, args.actor, args.run_url)}건 반영")
        elif args.cmd == "import":
            print(f"{import_data(db, args.root, args.message, args.actor)}건 이관")
        elif args.cmd == "verify":
            problems = compare(read_data(args.root), load_state(db, None)[0])
            print("\n".join(problems[:40]) or "일치")
            return 1 if problems else 0
        elif args.cmd == "export":
            files, revs, cursor = load_state(db, args.base)
            write_data(args.out, files)
            stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            (args.out / CURSOR_FILE).write_text(json.dumps({"cursor": cursor, "exportedAt": stamp, "revs": revs}) + "\n")
            print(f"cursor {cursor} · 레코드 {len(revs)}건")
    except DbError as exc:
        print(f"::error::{exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
