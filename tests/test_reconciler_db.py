"""`.github/scripts/reconciler_db.py`·`db/schema.sql` 테스트 (python3 -m unittest discover -s tests).

DB는 임시 SQLite 파일이다(네트워크 없음). 점유 경쟁은 같은 DB에서 펼친 두 작업 복제본으로 재현한다.
"""

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / ".github" / "scripts"))

import claim_plan_target as cpt  # noqa: E402
import reconciler_db as rdb  # noqa: E402
import select_plan_target as spt  # noqa: E402

NOW = spt.parse_time("2026-12-17T00:00:00Z")


def git(cwd, *args, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True)


def model(mid):
    source = {"type": "github", "lastObservedVersion": "v1"}
    return {"id": mid, "metadata": {"name": mid}, "definition": "# 정의", "toBe": dict(source), "asIs": dict(source)}


def task(mid, tid, status="action_required", updated="2026-12-01T00:00:00Z"):
    return {"id": tid, "toBeModelId": mid, "status": status, "createdAt": "2026-11-01T00:00:00Z", "updatedAt": updated,
            "trigger": {"source": "manual", "detectedAt": "2026-11-01T00:00:00Z", "reason": "사유 §1"}}


class DbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="reconciler-db-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.spec = f"sqlite:{self.tmp}/db.sqlite"
        self.db = rdb.connect(self.spec)
        self.addCleanup(self.db.conn.close)
        self.db.execute("BEGIN;\n" + (ROOT / "db" / "schema.sql").read_text() + "\nCOMMIT;")
        self.root = self.tmp / "seed"
        self.files = {rdb.MODELS_FILE: [model("tbm_b"), model("tbm_a")],
                      f"{rdb.TASKS_DIR}/tbm_a.json": [task("tbm_a", "rct_20261101-0002"),
                                                      task("tbm_a", "rct_20261101-0001", updated="2026-12-02T00:00:00Z")],
                      f"{rdb.TASKS_DIR}/tbm_b.json": [task("tbm_b", "rct_20261101-0001", "succeeded")]}
        rdb.write_data(self.root, self.files)
        rdb.import_data(self.db, self.root, "import", "test")
        # 실제 스키마 대신 이 테스트에 필요한 만큼만 — 레코드 형태는 다른 테스트의 몫이다
        self.code = self.tmp / "code"
        (self.code / "schemas").mkdir(parents=True)
        for name, required in (("to-be-model", ["id", "definition"]), ("reconciliation-task", ["id", "status", "trigger"])):
            (self.code / "schemas" / f"{name}.schema.json").write_text(json.dumps(
                {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object", "required": required}))
        git(self.code, "init", "-q", "-b", "main")
        git(self.code, "add", "-A")
        git(self.code, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "code")

    def worker(self, name, **kw):
        work = self.tmp / name
        rdb.materialize(self.spec, self.code, self.tmp / f"{name}.git", work, kw.pop("base", None), name, "", kw.pop("max_tasks", 1))
        git(work, "config", "user.name", name)
        git(work, "config", "user.email", "t@t")
        return work

    def edit(self, work, mid, change, message="plan(x): test"):
        path = work / rdb.TASKS_DIR / f"{mid}.json"
        tasks = json.loads(path.read_text())
        change(tasks)
        path.write_text(rdb.pretty(tasks))
        git(work, "commit", "-qam", message)
        return git(work, "push", "origin", "main", check=False)

    def row(self, mid, tid):
        return self.row_(mid, tid)

    def row_(self, mid, tid):
        rows = self.db.query("SELECT rev, status, doc FROM task WHERE model_id = ? AND id = ?", [mid, tid])[0]
        return rows[0] if rows else None

    def changes(self):
        return self.db.query("SELECT count(*) FROM change")[0][0][0]


class SchemaTest(DbCase):
    def write(self, **kw):
        row = {"write_id": "w", "kind": "task", "model_id": "tbm_a", "record_id": "rct_20261101-0001", "base_rev": 1,
               "doc": rdb.compact(task("tbm_a", "rct_20261101-0001", "planning")), "message": "m", "actor": "a", **kw}
        rdb.write_rows(self.db, [row])

    def test_direct_writes_are_refused(self):
        for sql in ("UPDATE task SET doc = replace(doc, '§', '`')", "DELETE FROM task", "DELETE FROM model WHERE id='tbm_b'",
                    "UPDATE task SET rev = rev + 1", "INSERT INTO model (id,pos,rev,change_seq,doc) VALUES ('m',9,1,1,'{}')",
                    "UPDATE change SET message='x'", "DELETE FROM change"):
            with self.subTest(sql), self.assertRaises(rdb.DbError):
                self.db.execute(sql, [])

    def test_stale_rev_is_refused(self):
        self.write()
        with self.assertRaises(rdb.Stale):
            self.write(write_id="w2")
        self.assertEqual(self.row("tbm_a", "rct_20261101-0001")[:2], [2, "planning"])

    def test_create_collision_is_stale(self):
        with self.assertRaises(rdb.Stale):
            self.write(base_rev=0)

    def test_identity_and_created_at_are_protected(self):
        other = task("tbm_a", "rct_20261101-0001")
        other["createdAt"] = "2026-01-01T00:00:00Z"
        for doc in (task("tbm_a", "rct_20261101-0002"), task("tbm_b", "rct_20261101-0001"), other):
            with self.subTest(doc["id"]), self.assertRaises(rdb.DbError):
                self.write(doc=rdb.compact(doc))
        self.assertEqual(self.row("tbm_a", "rct_20261101-0001")[0], 1)

    def test_multi_row_write_is_all_or_nothing(self):
        before = self.changes()
        good = {"write_id": "w", "kind": "model", "model_id": "tbm_a", "record_id": "tbm_a", "base_rev": 1,
                "doc": rdb.compact({**model("tbm_a"), "definition": "새 정의"}), "message": "m", "actor": "a"}
        bad = {"write_id": "w", "kind": "task", "model_id": "tbm_a", "record_id": "rct_20261101-0001", "base_rev": 7,
               "doc": rdb.compact(task("tbm_a", "rct_20261101-0001")), "message": "m", "actor": "a"}
        with self.assertRaises(rdb.Stale):
            rdb.write_rows(self.db, [good, bad])
        self.assertEqual(self.changes(), before)

    def test_recreate_after_delete_continues_rev(self):
        self.write(doc=None)
        self.assertIsNone(self.row("tbm_a", "rct_20261101-0001"))
        self.write(write_id="w2", base_rev=0)
        self.assertEqual(self.row("tbm_a", "rct_20261101-0001")[0], 3)

    def test_lost_response_counts_as_written(self):
        class Flaky:
            query = self.db.query

            def execute(_, sql, params=None):
                self.db.execute(sql, params)
                raise rdb.DbError("연결 끊김")
        row = {"write_id": "w", "kind": "task", "model_id": "tbm_a", "record_id": "rct_20261101-0001", "base_rev": 1,
               "doc": rdb.compact(task("tbm_a", "rct_20261101-0001", "planning")), "message": "m", "actor": "a"}
        rdb.write_rows(Flaky(), [row])
        self.assertEqual(self.row("tbm_a", "rct_20261101-0001")[1], "planning")


class TransientTest(DbCase):
    """게이트웨이 502 같은 일시 오류: 읽기는 다시 보내고, 쓰기는 적용 여부를 확인한 뒤에만 다시 보낸다."""

    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, rdb, "RETRY_DELAYS", rdb.RETRY_DELAYS)
        rdb.RETRY_DELAYS = (0, 0)

    def flaky(self, fail_query=0, fail_exec=0, applied=False):
        db, calls = self.db, {"query": fail_query, "exec": fail_exec, "sent": 0}

        class Flaky:
            def query(_, sql, params=()):
                if calls["query"]:
                    calls["query"] -= 1
                    raise rdb.classify("HTTP 502 from MCP: upstream request failed: Remote end closed")
                return db.query(sql, params)

            def execute(_, sql, params=None):
                calls["sent"] += 1
                if calls["exec"]:
                    calls["exec"] -= 1
                    if applied:
                        db.execute(sql, params)
                    raise rdb.classify("HTTP 502 from MCP: [SSL: UNEXPECTED_EOF_WHILE_READING]")
                db.execute(sql, params)
        return Flaky(), calls

    def row(self, base=1, write_id="w"):
        return {"write_id": write_id, "kind": "task", "model_id": "tbm_a", "record_id": "rct_20261101-0001",
                "base_rev": base, "doc": rdb.compact(task("tbm_a", "rct_20261101-0001", "planning")),
                "message": "m", "actor": "a"}

    def test_classify(self):
        self.assertIsInstance(rdb.classify("HTTP 502 from MCP: x"), rdb.Transient)
        self.assertIsInstance(rdb.classify("stale: base_rev is not the current rev"), rdb.Stale)
        self.assertNotIsInstance(rdb.classify("db_exec: sql_exception: no such table"), rdb.Transient)

    def test_query_is_retried(self):
        flaky, _ = self.flaky(fail_query=2)
        self.assertEqual(rdb.retrying(lambda: flaky.query("SELECT 1"))[0], [[1]])

    def test_lost_write_is_resent_once_confirmed_not_applied(self):
        flaky, calls = self.flaky(fail_exec=2)
        rdb.write_rows(flaky, [self.row()])
        self.assertEqual((calls["sent"], self.row_of()), (3, [2, "planning"]))

    def test_applied_write_is_not_resent(self):
        flaky, calls = self.flaky(fail_exec=1, applied=True)
        rdb.write_rows(flaky, [self.row()])
        self.assertEqual((calls["sent"], self.row_of()), (1, [2, "planning"]))

    def test_gives_up_after_retries(self):
        flaky, calls = self.flaky(fail_exec=9)
        with self.assertRaises(rdb.Transient):
            rdb.write_rows(flaky, [self.row()])
        self.assertEqual((calls["sent"], self.row_of()), (3, [1, "action_required"]))

    def test_real_conflict_is_not_retried(self):
        flaky, calls = self.flaky()
        with self.assertRaises(rdb.Stale):
            rdb.write_rows(flaky, [self.row(base=7)])
        self.assertEqual(calls["sent"], 1)

    def row_of(self):
        return self.row_("tbm_a", "rct_20261101-0001")[:2]


class RoundTripTest(DbCase):
    def test_export_is_byte_identical(self):
        files, _, _ = rdb.load_state(self.db, None)
        rdb.write_data(self.tmp / "out", files)
        for rel in self.files:
            self.assertEqual((self.tmp / "out" / rel).read_bytes(), (self.root / rel).read_bytes(), rel)

    def test_import_resumes_but_never_overwrites_live_data(self):
        self.assertEqual(rdb.import_data(self.db, self.root, "import", "test"), 0)
        self.edit(self.worker("w1"), "tbm_a", lambda ts: ts[0].update(status="cancelled"))
        with self.assertRaises(rdb.DbError):
            rdb.import_data(self.db, self.root, "import", "test")

    def test_export_from_base_matches_full_export(self):
        base = self.tmp / "base"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(rdb.main(["export", "--db", self.spec, "--out", str(base)]), 0)
        work = self.worker("w1")
        self.edit(work, "tbm_a", lambda ts: ts[0].update(status="cancelled"))
        self.edit(work, "tbm_a", lambda ts: ts.pop(1))
        self.edit(work, "tbm_b", lambda ts: ts.append(task("tbm_b", "rct_20261217-0001")))
        delta, full = rdb.load_state(self.db, base), rdb.load_state(self.db, None)
        self.assertEqual(delta, full)

    def test_base_from_another_db_is_refused(self):
        base = self.tmp / "base"
        rdb.write_data(base, self.files)
        (base / rdb.CURSOR_FILE).write_text(json.dumps({"cursor": 999, "revs": {}}))
        with self.assertRaises(rdb.DbError):
            rdb.load_state(self.db, base)

    def test_diff_reverts(self):
        cases = [({"a": 1, "b": [1, 2, 3]}, {"b": [1, 9], "c": None}), ({"l": [{"x": 1}]}, {"l": [{"x": 1, "y": 2}, {"z": 3}]}),
                 ({"l": [1, 2, 3, 4]}, {"l": []}), ({"a": True}, {"a": 1}), ({"a": None}, {}), ({"a": {"b": 1}}, {"a": [1]})]
        for old, new in cases:
            with self.subTest(old=old, new=new):
                self.assertTrue(rdb.same(rdb.revert(new, rdb.diff(old, new)), old))


class GatewayTest(DbCase):
    def test_push_writes_record_and_history(self):
        result = self.edit(self.worker("w1"), "tbm_a", lambda ts: ts[0].update(status="planning"), "plan(tbm_a/…): claim")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.row("tbm_a", "rct_20261101-0002")[:2], [2, "planning"])
        last = self.db.query("SELECT op, message, actor, delta FROM change ORDER BY seq DESC LIMIT 1")[0][0]
        self.assertEqual(last[:3], ["update", "plan(tbm_a/…): claim", "w1"])
        self.assertEqual(json.loads(last[3]), [{"p": ["status"], "o": "action_required", "n": "planning"}])

    def refused(self, work, mid, change, why):
        before = self.changes()
        result = self.edit(work, mid, change)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(why, result.stderr)
        self.assertEqual(self.changes(), before)

    def test_whole_file_replacement_never_reaches_db(self):
        def mangle(ts):
            for t in ts:
                t["trigger"]["reason"] = t["trigger"]["reason"].replace("§", "`")
        self.refused(self.worker("w1"), "tbm_a", mangle, "커밋 하나가 task 2건을 바꿈")

    def test_schema_violation_is_refused(self):
        self.refused(self.worker("w1"), "tbm_a", lambda ts: ts[0].pop("trigger"), "스키마 위반")

    def test_changes_outside_data_are_refused(self):
        work = self.worker("w1")
        (work / "README.md").write_text("x")
        git(work, "add", "README.md")
        git(work, "commit", "-qm", "docs")
        self.assertIn("운영 데이터 밖", git(work, "push", "origin", "main", check=False).stderr)

    def test_commits_pushed_together_keep_one_history_row_each(self):
        work, path = self.worker("w1"), None
        for status in ("planning", "planned"):
            path = work / rdb.TASKS_DIR / "tbm_a.json"
            tasks = json.loads(path.read_text())
            tasks[0]["status"] = status
            path.write_text(rdb.pretty(tasks))
            git(work, "commit", "-qam", status)
        self.assertEqual(git(work, "push", "origin", "main", check=False).returncode, 0)
        self.assertEqual(self.db.query("SELECT message, rev FROM change ORDER BY seq DESC LIMIT 2")[0], [["planned", 3], ["planning", 2]])

    def claim(self, work, before_push=None):
        return cpt.run(work, NOW, explicit=None, remote="origin", branch="main", before_push=before_push)

    def test_claim_script_loses_race_and_takes_next(self):
        one, two = self.worker("w1"), self.worker("w2")
        raced = []

        def other_worker_first(_attempt):
            if not raced:
                raced.append(self.claim(one))
        result = self.claim(two, before_push=other_worker_first)
        self.assertEqual(raced[0].selection.target_id, "rct_20261101-0002")
        self.assertEqual([key for key, _ in result.lost], ["tbm_a/rct_20261101-0002"])
        self.assertEqual(result.selection.target_id, "rct_20261101-0001")
        self.assertEqual({self.row("tbm_a", t)[1] for t in ("rct_20261101-0001", "rct_20261101-0002")}, {"planning"})

    def test_unrelated_change_does_not_reject_push(self):
        one, two = self.worker("w1"), self.worker("w2")
        self.assertEqual(self.edit(one, "tbm_b", lambda ts: ts[0].update(status="cancelled")).returncode, 0)
        self.assertEqual(self.edit(two, "tbm_a", lambda ts: ts[0].update(status="planning")).returncode, 0)


class HumanSessionTest(DbCase):
    """open → 커밋 → submit. GitHub은 로컬 bare 레포, data-inbox.yml은 같은 명령을 부르는 함수로 대신한다."""

    def setUp(self):
        super().setUp()
        self.remote = self.tmp / "github.git"
        git(self.tmp, "clone", "-q", "--bare", str(self.code), str(self.remote))
        self.url = f"file://{self.remote}"

    def publish_snapshot(self):
        snap = self.tmp / f"snap{self.changes()}"
        with contextlib.redirect_stdout(io.StringIO()):
            rdb.main(["export", "--db", self.spec, "--out", str(snap)])
        git(snap, "init", "-q", "-b", "x")
        git(snap, "add", "-A")
        git(snap, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "snapshot")
        git(snap, "push", "-q", "--force", self.url, "HEAD:refs/heads/data-snapshot")

    def open(self, name):
        work = self.tmp / name
        return rdb.open_session(self.url, work), work

    def commit(self, work, mid, change, message="approve(x): test"):
        path = work / rdb.TASKS_DIR / f"{mid}.json"
        tasks = json.loads(path.read_text())
        change(tasks)
        path.write_text(rdb.pretty(tasks))
        git(work, "commit", "-qam", message)

    def test_before_cutover_it_is_a_plain_checkout(self):
        mode, work = self.open("w")
        self.assertEqual(mode, "git")
        self.assertFalse((work / rdb.CURSOR_FILE).exists())

    def test_commits_reach_db_one_history_row_each(self):
        self.publish_snapshot()
        mode, work = self.open("w")
        self.assertEqual(mode, "db")
        self.commit(work, "tbm_a", lambda ts: ts[0].update(status="cancelled"))
        self.commit(work, "tbm_b", lambda ts: ts[0].update(status="cancelled"))
        self.assertEqual(rdb.apply_inbox(self.db, work, "사람", ""), 2)
        self.assertEqual(self.row("tbm_b", "rct_20261101-0001")[:2], [2, "cancelled"])

    def test_record_changed_since_snapshot_is_refused(self):
        self.publish_snapshot()
        _, work = self.open("w")
        self.commit(work, "tbm_a", lambda ts: ts[0].update(status="cancelled"))
        self.edit(self.worker("robot"), "tbm_a", lambda ts: ts[0].update(status="planning"))
        with self.assertRaises(rdb.Stale):
            rdb.apply_inbox(self.db, work, "사람", "")
        self.assertEqual(self.row("tbm_a", "rct_20261101-0002")[1], "planning")

    def submit(self, work, answer):
        """push된 브랜치를 본 워크플로가 answer(브랜치)로 답한다."""
        timer = threading.Timer(0.3, lambda: answer(git(self.remote, "for-each-ref", "--format=%(refname)",
                                                        "refs/heads/data-inbox").stdout.strip()))
        timer.start()
        self.addCleanup(timer.join)
        return rdb.submit(work, timeout=20, interval=0.5)

    def test_submit_waits_for_the_answer(self):
        self.publish_snapshot()
        _, work = self.open("w")
        with self.assertRaisesRegex(rdb.DbError, "올릴 커밋이 없음"):
            rdb.submit(work, timeout=1)
        self.commit(work, "tbm_a", lambda ts: ts[0].update(status="cancelled"))
        self.submit(work, lambda ref: git(self.remote, "update-ref", "-d", ref))

        def refuse(ref):
            tree = git(self.remote, "rev-parse", f"{ref}^{{tree}}").stdout.strip()
            sha = git(self.remote, "-c", "user.name=t", "-c", "user.email=t@t", "commit-tree", tree, "-p", ref,
                      "-m", "refused: 사유").stdout.strip()
            git(self.remote, "update-ref", ref, sha)
        with self.assertRaisesRegex(rdb.DbError, "refused: 사유"):
            self.submit(work, refuse)


class SetupTest(DbCase):
    def test_init_is_idempotent_and_check_reports(self):
        self.assertEqual(rdb.init(self.db), "이미 있음")
        self.assertIn("이력 5건", rdb.check(self.db))


if __name__ == "__main__":
    unittest.main()
