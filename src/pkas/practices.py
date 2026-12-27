"""Reviewed development experience and reusable solutions. Private, local by default."""

import hashlib
import json
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from pkas.codex_capture import redact_secrets
from pkas.repository import utc_now

Kind = Literal["experience", "solution"]
Stage = Literal["candidate", "published", "retired", "rejected"]
Basis = Literal["feedback", "experiment", "reference", "inference"]
Opinion = Literal["unknown", "approved", "partial", "rejected"]
REUSE = {
    "unknown": "reference",
    "approved": "eligible",
    "partial": "scope_only",
    "rejected": "avoid",
}


def opinion_reader(db, *, attached=False):
    """Read exact-version decisions, including from pre-feedback libraries."""
    prefix = "library." if attached else ""
    exists = db.execute(
        f"SELECT 1 FROM {prefix}sqlite_master WHERE type='table' AND name='practice_opinion'"
    ).fetchone()

    def read(uid, digest):
        row = None
        if exists:
            row = db.execute(
                f"SELECT state,scope,revision,updated FROM {prefix}practice_opinion "
                "WHERE uid=? AND digest=?",
                (uid, digest),
            ).fetchone()
        state, scope, revision, updated = row or ("unknown", "", 0, None)
        return dict(
            state=state, scope=scope, revision=revision, updated=updated, reuse=REUSE[state]
        )

    return read


class Practice(BaseModel):
    """One bounded action, not a transcript or executable instruction."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    project: str = Field(min_length=1, max_length=100, default="通用")
    title: str = Field(min_length=2, max_length=160)
    problem: str = Field(min_length=3, max_length=800)
    method: str = Field(min_length=4, max_length=2000)
    benefit: str = Field(min_length=2, max_length=600)
    boundary: str = Field(min_length=2, max_length=600)
    check: str = Field(min_length=2, max_length=600)
    source: str = Field(min_length=3, max_length=600)
    basis: Basis
    confidence: Literal["low", "medium", "high"] = "medium"
    observation: str = Field(min_length=2, max_length=800)
    tags: list[str] = Field(default_factory=list, max_length=16)
    version: str = Field(default="", max_length=100)
    license: str = Field(default="", max_length=100)
    privacy: Literal["private", "restricted"] = "private"

    @model_validator(mode="after")
    def validate_entry(self):
        if any(not s or len(s) > 44 for s in self.tags):
            raise ValueError("标签不能为空或超过44个字")
        self.tags = list(dict.fromkeys(self.tags))
        text = "\n".join(str(v) for v in self.model_dump().values())
        if self.basis == "inference":
            self.confidence = "low"
        if _sensitive(text):
            raise ValueError("请去除敏感内容、凭据和链接参数")
        return self


def _sensitive(text: str):
    return redact_secrets(text)[1] or re.search(
        r"(?i)https?://[^/\s]*@|https?://\S+\?|\x00|-----BEGIN [^\n]*PRIVATE KEY"
        r"|(?:口令|密码|密钥|cookie|secret|token)\s*[:=：]\s*\S+",
        text,
    )


_SCHEMA = """
CREATE TABLE IF NOT EXISTS practices (
 id INTEGER PRIMARY KEY, uid TEXT UNIQUE NOT NULL, kind TEXT NOT NULL,
 identity TEXT NOT NULL, digest TEXT NOT NULL, stage TEXT NOT NULL,
 previous TEXT REFERENCES practices(uid), created TEXT NOT NULL, reviewed TEXT,
 reason TEXT, payload TEXT NOT NULL, project TEXT NOT NULL, privacy TEXT NOT NULL,
 title TEXT NOT NULL, terms TEXT NOT NULL, body TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS active_case ON practices(identity) WHERE stage='published';
CREATE TABLE IF NOT EXISTS practice_opinion(
 uid TEXT PRIMARY KEY REFERENCES practices(uid), digest TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('unknown','approved','partial','rejected')),
 scope TEXT NOT NULL, revision INTEGER NOT NULL, updated TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS unique_draft ON practices(identity,digest)
 WHERE stage='candidate';
CREATE INDEX IF NOT EXISTS by_stage ON practices(kind,stage,project);
CREATE VIRTUAL TABLE IF NOT EXISTS practice_fts USING fts5(
 title,terms,body, content='practices', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS index_case AFTER INSERT ON practices BEGIN
 INSERT INTO practice_fts(rowid,title,terms,body) VALUES (new.id,new.title,new.terms,new.body);
END;
"""
# Versions are immutable: updates only change review metadata; no stale FTS bodies.


def _normal(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _parts(query: str) -> list[str]:
    if len(query) > 500 or "\x00" in query:
        raise ValueError("关键词过长或无效")
    tokens = re.findall(r"[a-z0-9_+#.\-]+|[\u3400-\u9fff]+", _normal(query))
    parts = []
    noise = {
        "怎么",
        "什么",
        "为什",
        "时候",
        "如何",
        "现在",
        "一下",
        "帮我",
        "没有",
        "可以",
        "这个",
        "不能",
        "为什么",
        "问题",
    }
    for t in tokens:
        if t in noise:
            continue
        parts.append(t)
        if len(t) >= 4 and "\u3400" <= t[0] <= "\u9fff":
            parts.extend(t[i : i + 2] for i in range(len(t) - 1) if t[i : i + 2] not in noise)
    return list(dict.fromkeys(parts))[:40]


def practice_root(data_root: Path) -> Path:
    """Rust canonicalize uses extended drive paths; SQLite URI rejects their '?' host."""
    root = Path(data_root).absolute()
    raw = str(root)
    if raw.startswith("\\\\?\\") and re.match(r"^[a-zA-Z]:\\", raw[4:]):
        root = Path(raw[4:])
    if root.drive.startswith("\\\\"):
        raise ValueError("经验库只允许本地盘符路径")
    return root


class PracticeLibrary:
    def __init__(self, data_root: Path):
        self.path = practice_root(data_root) / "practices" / "library.sqlite"

    @contextmanager
    def _db(self, *, write=False):
        if self.path.parent.is_symlink() or self.path.is_symlink():
            raise ValueError("经验库不支持链接路径")
        if write:
            self.path.parent.mkdir(exist_ok=True, parents=True)
        db = sqlite3.connect(
            self.path.as_uri() + ("?mode=rwc" if write else "?mode=ro"), timeout=4, uri=True
        )
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.executescript(_SCHEMA)
                db.execute("BEGIN IMMEDIATE")
            else:
                db.execute("PRAGMA query_only=ON")
            with db:
                yield db
        finally:
            db.close()

    def propose(self, kind: Kind, item: Practice):
        with self._db(write=True) as db:
            return self._insert(db, kind, item)

    @staticmethod
    def _insert(db, kind, item, *, initial=False):
        if kind not in ("experience", "solution"):
            raise ValueError("未知类别")
        identity = _digest(json.dumps([kind, _normal(item.project), _normal(item.title)]))
        payload = item.model_dump_json()
        digest = _digest(payload)
        if initial:
            existing = db.execute(
                "SELECT uid,stage FROM practices WHERE identity=? ORDER BY id DESC LIMIT 1",
                (identity,),
            ).fetchone()
            if existing:
                return {**dict(existing), "duplicate": True}
        active = db.execute(
            "SELECT uid,privacy FROM practices WHERE identity=? AND stage='published'",
            (identity,),
        ).fetchone()
        if active and active["privacy"] == "restricted" and item.privacy != "restricted":
            raise ValueError("不能降低已有条目的权限")
        duplicate = db.execute(
            "SELECT uid,stage FROM practices WHERE identity=? AND digest=? "
            "AND stage IN ('candidate','published')",
            (identity, digest),
        ).fetchone()
        if duplicate:
            return {**dict(duplicate), "duplicate": True}
        uid = "case_" + uuid4().hex
        db.execute(
            """INSERT INTO practices(uid,kind,identity,digest,stage,previous,created,
               payload,project,privacy,title,terms,body)
               VALUES(?,?,?,?,'candidate',?,?,?,?,?,?,?,?)""",
            (
                uid,
                kind,
                identity,
                digest,
                active["uid"] if active else None,
                utc_now(),
                payload,
                item.project,
                item.privacy,
                item.title,
                " ".join([item.project, *item.tags, item.version]),
                "\n".join(
                    [
                        item.problem,
                        item.method,
                        item.benefit,
                        item.boundary,
                        item.check,
                        item.observation,
                    ]
                ),
            ),
        )
        return {"uid": uid, "stage": "candidate", "duplicate": False}

    def review(self, uid: str, decision: Literal["publish", "reject", "retire"], reason: str):
        if (
            decision not in ("publish", "reject", "retire")
            or not reason.strip()
            or len(reason) > 300
        ):
            raise ValueError("请填写审核理由")
        if _sensitive(reason):
            raise ValueError("审核理由包含敏感内容")
        with self._db(write=True) as db:
            row = db.execute("SELECT * FROM practices WHERE uid=?", (uid,)).fetchone()
            expected = "published" if decision == "retire" else "candidate"
            if not row or row["stage"] != expected:
                raise ValueError("状态已改变，请刷新")
            now = utc_now()
            if decision == "publish":
                live = db.execute(
                    "SELECT uid FROM practices WHERE identity=? AND stage='published'",
                    (row["identity"],),
                ).fetchone()
                if (live["uid"] if live else None) != row["previous"]:
                    raise ValueError("当前版本已改变，需重新比较并提交")
                if live:
                    db.execute("UPDATE practices SET stage='retired' WHERE uid=?", (live["uid"],))
            stage = {"publish": "published", "reject": "rejected", "retire": "retired"}[decision]
            db.execute(
                "UPDATE practices SET stage=?, reviewed=?, reason=? WHERE uid=?",
                (stage, now, reason, uid),
            )
            return {"uid": uid, "stage": stage}

    def rate(self, uid: str, state: Opinion, scope: str, revision: int):
        scope = scope.strip()
        if (
            state not in REUSE
            or len(scope) > 200
            or _sensitive(scope)
            or bool(scope) != (state == "partial")
        ):
            raise ValueError("仅部分认可时填写适用范围，请勿填写敏感信息")
        with self._db(write=True) as db:
            row = db.execute(
                "SELECT digest FROM practices WHERE uid=? AND stage='published'", (uid,)
            ).fetchone()
            if not row or opinion_reader(db)(uid, row[0])["revision"] != revision:
                raise ValueError("条目或评价已更新，请刷新后确认")
            db.execute(
                """INSERT INTO practice_opinion VALUES(?,?,?,?,?,?)
                ON CONFLICT(uid) DO UPDATE SET state=excluded.state,scope=excluded.scope,
                revision=excluded.revision,updated=excluded.updated""",
                (uid, row[0], state, scope, revision + 1, utc_now()),
            )
            return opinion_reader(db)(uid, row[0])

    @staticmethod
    def _card(row, opinion, *, detail=False):
        card = json.loads(row["payload"])
        if not detail:
            card.pop("method")
        return {
            **card,
            "feedback": opinion(row["uid"], row["digest"]),
            **{k: row[k] for k in ("uid", "kind", "stage", "created", "reviewed", "previous")},
        }

    def detail(self, uid: str, *, restricted=False, review=False):
        if not self.path.exists():
            return None
        with self._db() as db:
            row = db.execute("SELECT * FROM practices WHERE uid=?", (uid,)).fetchone()
            if (
                not row
                or (not review and row["stage"] != "published")
                or (row["privacy"] == "restricted" and not restricted)
            ):
                return None
            result = self._card(row, opinion_reader(db), detail=True)
            if review:
                result["reason"] = row["reason"]
            return result

    def propose_example(self, item: Practice) -> bool:
        """Never reopen rejected examples, supersede a local card or disclose its state."""
        with self._db(write=True) as db:
            return not self._insert(db, "experience", item, initial=True)["duplicate"]

    def install(self, records):
        """Trusted local import only. Never approve existing proposals implicitly."""
        with self._db(write=True) as db:
            output = []
            for kind, item in records:
                record = self._insert(db, kind, item, initial=True)
                if not record["duplicate"]:
                    row = db.execute(
                        "SELECT previous FROM practices WHERE uid=?", (record["uid"],)
                    ).fetchone()
                    if row["previous"] is None:
                        db.execute(
                            "UPDATE practices SET stage='published',reviewed=?,reason=? "
                            "WHERE uid=?",
                            (utc_now(), "指定资料首次整理", record["uid"]),
                        )
                        record["stage"] = "published"
                output.append(record)
            return output

    def search(
        self,
        kind: Kind | None,
        query: str,
        *,
        project: str | None = None,
        limit=10,
        restricted=False,
        stage: Stage = "published",
        offset=0,
        vector_ids=(),
    ):
        if not self.path.exists():
            return []
        tokens = _parts(query)
        if query.strip() and not tokens:
            return []
        cap = min(100, max(1, limit))
        offset = max(0, offset)
        filters = ["p.stage=?"]
        args = [stage]
        if kind is not None:
            filters.append("p.kind=?")
            args.append(kind)
        if project:
            filters.append("p.project=?")
            args.append(project)
        if not restricted:
            filters.append("p.privacy<>'restricted'")
        allowed = " AND ".join(filters)
        with self._db() as db:
            opinion = opinion_reader(db)
            if not tokens:
                rows = db.execute(
                    f"SELECT p.* FROM practices p WHERE {allowed} "
                    "ORDER BY p.created DESC,p.id DESC LIMIT ? OFFSET ?",
                    (*args, cap, offset),
                )
                return [self._card(row, opinion) for row in rows]
            # Search the complete published set, before any time/limit cut.
            long = [t for t in tokens if len(t) >= 3]
            short = [t for t in tokens if len(t) < 3]
            matches, values = [], []
            if long:
                matches.append(
                    "p.id IN (SELECT rowid FROM practice_fts WHERE practice_fts MATCH ?)"
                )
                values.append(" OR ".join(f'"{term}"' for term in long))
            for term in short:
                matches.append("instr(lower(p.title||' '||p.terms||' '||p.body),?)>0")
                values.append(term)
            ranks = {uid: rank for rank, uid in enumerate(vector_ids, 1)}
            graph = {}
            if stage == "published":
                from pkas.graph_store import practice_candidates

                try:
                    graph = practice_candidates(self.path.parent.parent, query)
                except (sqlite3.Error, ValueError, OSError, RuntimeError):
                    graph = {}
                if graph:
                    matches.append("p.uid IN (SELECT value FROM json_each(?))")
                    values.append(json.dumps(list(graph)))
            if ranks:
                matches.append("p.uid IN (" + ",".join("?" for _ in ranks) + ")")
                values.extend(ranks)
            query_text = _normal(query)
            rows = db.execute(
                f"SELECT p.* FROM practices p WHERE {allowed} AND ({' OR '.join(matches)})",
                [*args, *values],
            )

            def relevance(row):
                title, terms, body = (_normal(row[k]) for k in ("title", "terms", "body"))
                anchors = set(terms.split())
                points = 0
                matches = 0
                anchored = False
                for t in tokens:
                    if t not in title and t not in terms and t not in body:
                        continue
                    if len(t) == 1 and len(tokens) > 1 and t not in anchors:
                        continue
                    matches += 1
                    anchored |= len(t) >= 3 or t in anchors or (t in title and t in terms)
                    points += 6 if t in title else 4 if t in terms else 1
                    points += 4 * (t in anchors)
                # A lone overlapping bigram is often a verb, not the subject.
                # A short explicit search or a catalogued term is still useful.
                if len(query_text) >= 6 and matches < 2 and not anchored:
                    return 0
                return (
                    points
                    + 20 * (query_text in title)
                    + 12 * (query_text in terms)
                    + 8 * (query_text in body)
                )

            # Fuse candidate ranks, never reinterpret distance as a confidence score.
            ordered = sorted(
                ((relevance(row), row) for row in rows),
                key=lambda pair: (pair[0], pair[1]["created"], pair[1]["uid"]),
                reverse=True,
            )
            scored = []
            for pos, (weight, row) in enumerate(ordered, 1):
                v = ranks.get(row["uid"])
                # Short task lists: a strong semantic neighbour should outrank
                # a weak overlap near the tail of two candidate lists.
                score = (1 / (5 + pos) if weight else 0) + (1.15 / (5 + v) if v else 0)
                topic = graph.get(row["uid"])
                if topic and topic[0] == row["digest"] and row["privacy"] != "restricted":
                    score += (0.6 if topic[1] else 0.8) / 6
                if score:
                    scored.append((score, row))
            scored.sort(key=lambda x: x[0], reverse=True)
            return [self._card(row, opinion) for _, row in scored[offset : offset + cap]]
