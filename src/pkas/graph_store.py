"""Rebuildable, opt-in SQLite projection. Never writes to either source database."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path

from pkas import practice_context, project_links
from pkas.knowledge_graph import VERSION, vocabulary
from pkas.practices import practice_root

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS concept(id TEXT PRIMARY KEY, label TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS alias(label TEXT PRIMARY KEY, concept TEXT REFERENCES concept);
CREATE TABLE IF NOT EXISTS edge(child TEXT REFERENCES concept,parent TEXT REFERENCES concept,
 kind TEXT NOT NULL, PRIMARY KEY(child,parent,kind)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS processed(source TEXT PRIMARY KEY,hash TEXT,stamp TEXT,
 last_chunk TEXT,total INTEGER);
CREATE TABLE IF NOT EXISTS mention(
 topic TEXT REFERENCES concept,source TEXT REFERENCES processed ON DELETE CASCADE,
 chunk TEXT,stamp TEXT,priority INTEGER,PRIMARY KEY(topic,source,chunk)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS mention_source ON mention(source);
CREATE TABLE IF NOT EXISTS practice(
 topic TEXT REFERENCES concept,uid TEXT,digest TEXT,PRIMARY KEY(topic,uid)) WITHOUT ROWID;
"""
# Index only the approved document scope, never catalog labels, assistant history or chats.
SCOPE = """
 s.domain='work' AND c.domain='work' AND s.status='indexed'
 AND s.source_type NOT IN ('codex-turn','thread-summary','thread-journal','wechat-summary')
 AND s.source_type NOT LIKE 'wechat%' AND s.source_type NOT LIKE 'weflow%'
 AND s.privacy IN ('private','public','internal') AND c.privacy IN ('private','public','internal')
"""


def graph_path(root):
    path = practice_root(root) / "graph" / "topics.sqlite"
    if path.parent.is_symlink() or path.is_symlink() or path.resolve() != path:
        raise ValueError("图谱目录不支持重定向")
    return path


def _attach(db, file, name):
    if file.is_symlink() or file.parent.is_symlink():
        raise ValueError("图谱来源不支持链接")
    db.execute(f"ATTACH DATABASE ? AS {name}", (file.as_uri() + "?mode=ro",))


def _seed(db, vocab):
    for table in ("mention", "processed", "practice", "edge", "alias", "concept"):
        db.execute(f"DELETE FROM {table}")
    db.executemany("INSERT INTO concept VALUES(?,?)", vocab.names.items())
    db.executemany("INSERT INTO alias VALUES(?,?)", vocab.aliases.items())
    db.executemany("INSERT INTO edge VALUES(?,?,?)", sorted(vocab.edges))
    db.execute("INSERT OR REPLACE INTO meta VALUES('version',?)", (VERSION,))


def _documents(db, vocab):
    # Fixed-size metadata identifies unchanged sources without rescanning their bodies.
    db.execute(f"""CREATE TEMP TABLE active AS
        SELECT s.id source,s.content_hash hash,s.ingested_at stamp,
               max(c.created_at) last_chunk,count(*) total
          FROM facts.sources s JOIN facts.chunks c ON c.source_id=s.id
         WHERE {SCOPE} GROUP BY s.id""")
    db.execute("CREATE UNIQUE INDEX temp.source_id ON active(source)")
    db.execute("""DELETE FROM processed AS p WHERE NOT EXISTS
        (SELECT 1 FROM active a WHERE a.source=p.source AND a.hash IS p.hash
        AND a.stamp IS p.stamp AND a.total=p.total AND a.last_chunk IS p.last_chunk)""")
    db.execute("""CREATE TEMP TABLE changed AS SELECT * FROM active
        WHERE source NOT IN (SELECT source FROM processed)""")
    db.execute("INSERT INTO processed SELECT * FROM changed")
    pending = []
    for chunk, source, created, title, body in db.execute(f"""
        SELECT c.id,c.source_id,c.created_at,c.title,c.text_content
        FROM changed d JOIN facts.sources s ON d.source=s.id
        JOIN facts.chunks c ON c.source_id=s.id WHERE {SCOPE}"""):
        tags = vocab.matches(body or "")
        # A title can raise priority, never create an unsupported body match.
        if tags:
            strong = vocab.matches(title or "")
            pending.extend((key, source, chunk, created, int(key in strong)) for key in tags)
        if len(pending) >= 2000:
            db.executemany("INSERT INTO mention VALUES(?,?,?,?,?)", pending)
            pending.clear()
    db.executemany("INSERT INTO mention VALUES(?,?,?,?,?)", pending)


def _practices(db, vocab, path):
    db.execute("DELETE FROM practice")
    if path.is_file():
        _attach(db, path, "library")
        for uid, digest, text in db.execute("""
            SELECT uid,digest,title||' '||terms||' '||body FROM library.practices
            WHERE stage='published' AND privacy IN ('public','private','shared')"""):
            db.executemany(
                "INSERT INTO practice VALUES(?,?,?)",
                [(key, uid, digest) for key in vocab.matches(text)],
            )


def refresh(root):
    root = practice_root(root)
    path = graph_path(root)
    vocab = vocabulary()
    path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rwc", uri=True, timeout=5)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.executescript(SCHEMA + project_links.SCHEMA + practice_context.SCHEMA)
        _attach(db, root / "index/pkas.sqlite", "facts")
        with db:
            # Serialize writers on the projection only. A failed build rolls back all links.
            db.execute("BEGIN")
            db.execute(
                "INSERT OR REPLACE INTO meta VALUES('updated',?)", (datetime.now(UTC).isoformat(),)
            )
            if db.execute("SELECT value FROM meta WHERE key='version'").fetchone() != (VERSION,):
                _seed(db, vocab)
            _documents(db, vocab)
            library = root / "practices/library.sqlite"
            _practices(db, vocab, library)
            project_changes = project_links.refresh_projects(db, vocab, SCOPE, library.is_file())
            db.execute("SAVEPOINT local_vectors")
            try:
                state, encoded = practice_context.refresh_vectors(db, root, library.is_file())
            except Exception:
                db.execute("ROLLBACK TO local_vectors")
                state, encoded = "failed", 0
            db.execute("RELEASE local_vectors")
            if db.execute("PRAGMA main.foreign_key_check").fetchone():
                raise ValueError("Dangling graph edge")
            stats = {
                table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in (
                    "concept",
                    "alias",
                    "edge",
                    "processed",
                    "changed",
                    "mention",
                    "practice",
                    "project",
                    "member",
                    "signal",
                    "history_card",
                    "practice_vector",
                )
            }
            stats["project_changes"] = project_changes
            stats["practice_vector_state"] = state
            stats["practice_encoded"] = encoded
            stats["linked_sources"] = db.execute(
                "SELECT count(distinct source) FROM mention"
            ).fetchone()[0]
            stats["linked_cards"] = db.execute(
                "SELECT count(distinct uid) FROM practice"
            ).fetchone()[0]
            stats["chunks"] = db.execute("SELECT coalesce(sum(total),0) FROM processed").fetchone()[
                0
            ]
            return stats


def _reader(root):
    db = sqlite3.connect(graph_path(root).as_uri() + "?mode=ro", uri=True, timeout=0.25)
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("SELECT value FROM meta WHERE key='version'").fetchone() != (VERSION,):
            raise ValueError("Graph revision mismatch")
        db.row_factory = sqlite3.Row
        return db
    except Exception:
        db.close()
        raise


def _paths(plan):
    # Collapse overlapping paths per requested concept and per evidence unit.
    rows = [
        (wanted, tag, distance)
        for wanted, neighbors in plan.items()
        for tag, distance in neighbors.items()
    ]
    return ",".join("(?,?,?)" for _ in rows), [x for row in rows for x in row]


def _same_facts(repo, expected: Path) -> bool:
    # Tauri may pass a verbatim Windows drive path; SQLite URIs use plain
    # drive paths. Compare in the same namespace, without resolving links.
    actual = getattr(repo.database, "path", None)
    if not isinstance(actual, Path) or not actual.is_absolute():
        return False
    try:
        return practice_root(actual) == expected
    except ValueError:
        return False


def search_documents(root, repo, query, domain, workspace, limit, candidates):
    if domain not in (None, "work") or not graph_path(root).is_file():
        return [], "off"
    plan = vocabulary().plan(query)
    constrained = not plan
    if constrained:
        anchors = vocabulary().matches(query) - vocabulary().roots
        if not candidates or not 1 <= len(anchors) <= 3:
            return [], "not_applicable"
        # Long question: the entity, time and other qualifiers belong to the
        # original search. Never introduce another source or even another chunk.
        plan = {key: {key: 0} for key in sorted(anchors)}
    path = practice_root(root) / "index/pkas.sqlite"
    if not _same_facts(repo, path):
        return [], "different_store"
    where, args = repo._workspace_scope_sql(workspace)
    values, params = _paths(plan)
    extra = ""
    if constrained:
        ids = [x["chunk_id"] for x in candidates if x.get("chunk_id")]
        if not ids:
            return [], "not_applicable"
        # Seek (topic,source,chunk) instead of scanning every mention of a
        # popular topic when only already-ranked chunks can be annotated.
        extra = """ AND m.source IN (SELECT value FROM json_each(?))
                    AND m.chunk IN (SELECT value FROM json_each(?))"""
        sources = [x["source_id"] for x in candidates if x.get("source_id")]
        args = [*args, json.dumps(sources), json.dumps(ids)]
    with closing(_reader(root)) as db:
        _attach(db, path, "facts")
        rows = db.execute(
            f"""
        WITH target(wanted,topic,hops) AS (VALUES {values}),
        eligible AS (
          SELECT m.chunk,m.source,t.wanted,min(t.hops) distance,max(m.priority) priority,
                 min(c.sequence) seq
          FROM target t JOIN mention m ON m.topic=t.topic
          JOIN processed p ON p.source=m.source
          JOIN facts.sources s ON s.id=m.source
          JOIN facts.chunks c ON c.id=m.chunk AND c.source_id=s.id
          WHERE {SCOPE} AND p.hash IS s.content_hash AND p.stamp IS s.ingested_at
            AND c.created_at IS m.stamp AND ({where or "1"}) {extra}
          GROUP BY m.chunk,m.source,t.wanted
        ), covered AS (
          SELECT chunk,source,sum(distance) hops,max(priority) strong,min(seq) pos
          FROM eligible GROUP BY chunk,source HAVING count(*)=?
        ), ranked AS (
          SELECT *,row_number() OVER (
               PARTITION BY source ORDER BY hops,strong DESC,pos,chunk
          ) rn FROM covered
        )
        SELECT c.id chunk_id,c.document_id,c.source_id,c.title,c.locator,c.domain,c.privacy,
               s.original_uri,s.vault_path,s.source_type,substr(c.text_content,1,500) snippet,r.hops
        FROM ranked r JOIN facts.chunks c ON c.id=r.chunk
        JOIN facts.sources s ON s.id=r.source
        WHERE r.rn=1 ORDER BY r.hops,r.strong DESC,r.pos,r.source LIMIT ?
        """,
            [*params, *args, len(plan), limit],
        ).fetchall()
    results = []
    for row in rows:
        item = dict(row)
        hops = item.pop("hops")
        item.update(
            match_strategy="topic_graph",
            graph_topics=list(plan),
            graph_hops=hops,
            graph_constrained=constrained,
            score=0.0,
        )
        results.append(item)
    return results, "found" if results else "empty"


def search_projects(root, repo, query, domain, workspace, limit):
    if domain not in (None, "work") or not project_links.INTENT.search(query):
        return []
    path = practice_root(root) / "index/pkas.sqlite"
    if not _same_facts(repo, path) or not graph_path(root).is_file():
        return []
    library = practice_root(root) / "practices/library.sqlite"
    with closing(_reader(root)) as db:
        _attach(db, path, "facts")
        cards = workspace is None and library.is_file()
        if cards:
            _attach(db, library, "library")
        notes = []
        if workspace is None:
            with suppress(KeyError, TypeError, OSError, ValueError):
                notes = project_links.release_notes(practice_root(root), query, vocabulary())
        return project_links.navigate(
            db, repo, query, workspace, limit, vocabulary(), SCOPE, cards, notes
        )


def practice_candidates(root, query):
    if not graph_path(root).is_file():
        return {}
    plan = vocabulary().plan(query)
    if not plan:
        return {}
    values, params = _paths(plan)
    with closing(_reader(root)) as db:
        return {
            uid: (digest, hops)
            for uid, digest, hops in db.execute(
                f"""
            WITH target(wanted,topic,hops) AS (VALUES {values}),
            unique_paths AS (
                SELECT uid,digest,wanted,min(hops) distance
                  FROM practice JOIN target USING(topic)
                 GROUP BY uid,digest,wanted
            )
            SELECT uid,digest,sum(distance) FROM unique_paths
            GROUP BY uid,digest HAVING count(*)=?
        """,
                [*params, len(plan)],
            )
        }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="仅关联工作域非受限正文、已发布非受限经验和方案")
    parser.add_argument("--data-root", type=Path, required=True)
    print(json.dumps(refresh(parser.parse_args().data_root)))
