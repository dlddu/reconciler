-- reconciler 운영 데이터 저장소(SQLite). 설계와 규약은 db/README.md.
-- 쓰기는 record_write 뷰에 INSERT 하는 한 길뿐이다. 한 문장이 전제(rev) 확인·레코드 갱신·이력 기록을 함께 한다.

CREATE TABLE meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
) STRICT;

CREATE TABLE change (
  seq       INTEGER PRIMARY KEY AUTOINCREMENT,
  at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
  write_id  TEXT NOT NULL,
  kind      TEXT NOT NULL CHECK (kind IN ('model', 'task')),
  model_id  TEXT NOT NULL,
  record_id TEXT NOT NULL,
  rev       INTEGER NOT NULL,
  op        TEXT NOT NULL CHECK (op IN ('create', 'update', 'delete')),
  delta     TEXT CHECK (delta IS NULL OR json_valid(delta)),
  message   TEXT NOT NULL CHECK (message <> ''),
  actor     TEXT NOT NULL CHECK (actor <> ''),
  run_url   TEXT,
  UNIQUE (kind, model_id, record_id, rev),
  UNIQUE (write_id, kind, model_id, record_id)
) STRICT;

CREATE TABLE model (
  id         TEXT PRIMARY KEY,
  pos        INTEGER NOT NULL,
  rev        INTEGER NOT NULL,
  change_seq INTEGER NOT NULL REFERENCES change (seq),
  doc        TEXT NOT NULL CHECK (json_valid(doc)),
  enabled    INTEGER GENERATED ALWAYS AS (json_extract(doc, '$.checkPolicy.enabled') IS NOT 0) STORED
) STRICT;

CREATE TABLE task (
  model_id   TEXT NOT NULL REFERENCES model (id),
  id         TEXT NOT NULL,
  pos        INTEGER NOT NULL,
  rev        INTEGER NOT NULL,
  change_seq INTEGER NOT NULL REFERENCES change (seq),
  doc        TEXT NOT NULL CHECK (json_valid(doc)),
  status     TEXT GENERATED ALWAYS AS (json_extract(doc, '$.status')) STORED,
  created_at TEXT GENERATED ALWAYS AS (json_extract(doc, '$.createdAt')) STORED,
  updated_at TEXT GENERATED ALWAYS AS (json_extract(doc, '$.updatedAt')) STORED,
  PRIMARY KEY (model_id, id)
) STRICT;

CREATE INDEX model_change_seq ON model (change_seq);
CREATE INDEX task_change_seq ON task (change_seq);
CREATE INDEX task_status ON task (status, updated_at);

-- base_rev 0 = 생성, doc NULL = 삭제, 그 밖 = 갱신. 전제가 어긋나면 'stale'로 문장 전체가 취소된다.
CREATE VIEW record_write (write_id, kind, model_id, record_id, base_rev, doc, delta, message, actor, run_url) AS
  SELECT NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL WHERE 0;

CREATE TRIGGER record_write_apply INSTEAD OF INSERT ON record_write
BEGIN
  SELECT RAISE(ABORT, 'stale: base_rev is not the current rev')
   WHERE NEW.base_rev IS NOT coalesce(
           CASE NEW.kind WHEN 'model' THEN (SELECT rev FROM model WHERE id = NEW.record_id)
                         WHEN 'task' THEN (SELECT rev FROM task WHERE model_id = NEW.model_id AND id = NEW.record_id) END, 0);
  SELECT RAISE(ABORT, 'invalid: a model row needs model_id = record_id')
   WHERE NEW.kind = 'model' AND NEW.model_id IS NOT NEW.record_id;
  SELECT RAISE(ABORT, 'invalid: doc identity does not match the row')
   WHERE NEW.doc IS NOT NULL
     AND (json_extract(NEW.doc, '$.id') IS NOT NEW.record_id
          OR (NEW.kind = 'task' AND json_extract(NEW.doc, '$.toBeModelId') IS NOT NEW.model_id));
  SELECT RAISE(ABORT, 'invalid: nothing to delete')
   WHERE NEW.doc IS NULL AND NEW.base_rev = 0;

  INSERT INTO change (write_id, kind, model_id, record_id, rev, op, delta, message, actor, run_url)
  VALUES (NEW.write_id, NEW.kind, NEW.model_id, NEW.record_id,
          1 + coalesce((SELECT max(rev) FROM change
                         WHERE kind = NEW.kind AND model_id = NEW.model_id AND record_id = NEW.record_id), 0),
          CASE WHEN NEW.doc IS NULL THEN 'delete' WHEN NEW.base_rev = 0 THEN 'create' ELSE 'update' END,
          NEW.delta, NEW.message, NEW.actor, NEW.run_url);

  INSERT INTO model (id, pos, rev, change_seq, doc)
  SELECT NEW.record_id, 1 + coalesce((SELECT max(pos) FROM model), 0), c.rev, c.seq, NEW.doc
    FROM change c
   WHERE c.seq = (SELECT max(seq) FROM change) AND NEW.kind = 'model' AND c.op = 'create';
  INSERT INTO task (model_id, id, pos, rev, change_seq, doc)
  SELECT NEW.model_id, NEW.record_id,
         1 + coalesce((SELECT max(pos) FROM task WHERE model_id = NEW.model_id), 0), c.rev, c.seq, NEW.doc
    FROM change c
   WHERE c.seq = (SELECT max(seq) FROM change) AND NEW.kind = 'task' AND c.op = 'create';

  UPDATE model SET doc = NEW.doc, rev = rev + 1, change_seq = (SELECT max(seq) FROM change)
   WHERE NEW.kind = 'model' AND NEW.base_rev > 0 AND NEW.doc IS NOT NULL AND id = NEW.record_id;
  UPDATE task SET doc = NEW.doc, rev = rev + 1, change_seq = (SELECT max(seq) FROM change)
   WHERE NEW.kind = 'task' AND NEW.base_rev > 0 AND NEW.doc IS NOT NULL
     AND model_id = NEW.model_id AND id = NEW.record_id;

  DELETE FROM model WHERE NEW.kind = 'model' AND NEW.doc IS NULL AND id = NEW.record_id;
  DELETE FROM task WHERE NEW.kind = 'task' AND NEW.doc IS NULL AND model_id = NEW.model_id AND id = NEW.record_id;
END;

-- record_write 를 거치지 않은 직접 쓰기를 막는다: 방금 남긴 이력 행과 짝이 맞아야 한다.
CREATE TRIGGER model_insert_guard BEFORE INSERT ON model
WHEN NOT EXISTS (SELECT 1 FROM change WHERE seq = NEW.change_seq AND seq = (SELECT max(seq) FROM change)
                  AND kind = 'model' AND record_id = NEW.id AND rev = NEW.rev AND op = 'create')
BEGIN SELECT RAISE(ABORT, 'direct write refused: insert into record_write'); END;

CREATE TRIGGER task_insert_guard BEFORE INSERT ON task
WHEN NOT EXISTS (SELECT 1 FROM change WHERE seq = NEW.change_seq AND seq = (SELECT max(seq) FROM change)
                  AND kind = 'task' AND model_id = NEW.model_id AND record_id = NEW.id AND rev = NEW.rev AND op = 'create')
BEGIN SELECT RAISE(ABORT, 'direct write refused: insert into record_write'); END;

CREATE TRIGGER model_update_guard BEFORE UPDATE ON model
WHEN NEW.id IS NOT OLD.id OR NEW.pos IS NOT OLD.pos OR NEW.rev IS NOT OLD.rev + 1
  OR NOT EXISTS (SELECT 1 FROM change WHERE seq = NEW.change_seq AND seq = (SELECT max(seq) FROM change)
                  AND kind = 'model' AND record_id = NEW.id AND rev = NEW.rev AND op = 'update')
BEGIN SELECT RAISE(ABORT, 'direct write refused: insert into record_write'); END;

CREATE TRIGGER task_update_guard BEFORE UPDATE ON task
WHEN NEW.model_id IS NOT OLD.model_id OR NEW.id IS NOT OLD.id OR NEW.pos IS NOT OLD.pos OR NEW.rev IS NOT OLD.rev + 1
  OR NOT EXISTS (SELECT 1 FROM change WHERE seq = NEW.change_seq AND seq = (SELECT max(seq) FROM change)
                  AND kind = 'task' AND model_id = NEW.model_id AND record_id = NEW.id AND rev = NEW.rev AND op = 'update')
BEGIN SELECT RAISE(ABORT, 'direct write refused: insert into record_write'); END;

CREATE TRIGGER task_created_at_guard BEFORE UPDATE ON task
WHEN json_extract(NEW.doc, '$.createdAt') IS NOT json_extract(OLD.doc, '$.createdAt')
BEGIN SELECT RAISE(ABORT, 'invalid: createdAt is immutable'); END;

CREATE TRIGGER model_delete_guard BEFORE DELETE ON model
WHEN NOT EXISTS (SELECT 1 FROM change WHERE seq = (SELECT max(seq) FROM change)
                  AND kind = 'model' AND record_id = OLD.id AND op = 'delete')
BEGIN SELECT RAISE(ABORT, 'direct write refused: insert into record_write'); END;

CREATE TRIGGER task_delete_guard BEFORE DELETE ON task
WHEN NOT EXISTS (SELECT 1 FROM change WHERE seq = (SELECT max(seq) FROM change)
                  AND kind = 'task' AND model_id = OLD.model_id AND record_id = OLD.id AND op = 'delete')
BEGIN SELECT RAISE(ABORT, 'direct write refused: insert into record_write'); END;

CREATE TRIGGER change_no_update BEFORE UPDATE ON change
BEGIN SELECT RAISE(ABORT, 'change is append-only'); END;
CREATE TRIGGER change_no_delete BEFORE DELETE ON change
BEGIN SELECT RAISE(ABORT, 'change is append-only'); END;

INSERT INTO meta (key, value) VALUES ('schema_version', '1');
