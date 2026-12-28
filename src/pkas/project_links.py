"""Evidence pointers only. A directory or a mention does not prove adoption."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path, PureWindowsPath

from pkas.knowledge_graph import normal
from pkas.practices import opinion_reader

SCHEMA = """
CREATE TABLE IF NOT EXISTS project(
 id TEXT PRIMARY KEY, label TEXT NOT NULL, anchor TEXT REFERENCES processed ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS member(
 source TEXT PRIMARY KEY REFERENCES processed ON DELETE CASCADE,
 project TEXT REFERENCES project ON DELETE CASCADE, location TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS member_project ON member(project);
CREATE TABLE IF NOT EXISTS signal(
 source TEXT REFERENCES member ON DELETE CASCADE, chunk TEXT, stamp TEXT,
 topic TEXT REFERENCES concept, relation TEXT, offset INTEGER,
 PRIMARY KEY(source,chunk,topic,relation)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS signal_topic ON signal(topic,relation);
CREATE TABLE IF NOT EXISTS history_card(
 uid TEXT PRIMARY KEY, digest TEXT, label TEXT NOT NULL);
"""

MARKERS = (
    "project_profile.md",
    "handoff.md",
    "pyproject.toml",
    "pom.xml",
    "cargo.toml",
    "settings.gradle",
    "settings.gradle.kts",
    "package.json",
    "go.mod",
    "requirements.txt",
    "readme.md",
)
IGNORE = re.compile(
    r"(?i)^(?:\.git|\.venv|\.codex|\.ssh|codex-home|memories|node_modules|"
    r"vendor|site-packages|dist|target|__pycache__|rollout_summaries|"
    r"chats?|messages?|wechat|weflow|xwechat_files|messages?\.json)$"
)
GENERIC = {
    "src",
    "source",
    "docs",
    "doc",
    "scripts",
    "tmp",
    "downloads",
    "wordspace",
    "desktop",
    "users",
    "documents",
    "projects",
    "workspace",
    "examples",
    "tests",
    "build",
}
DECISIONS = {"decision", "excluded", "proposal"}
USE = {"dependency", "import"}
PACKAGES = {
    "fastapi": "fastapi",
    "flask": "flask",
    "torch": "pytorch",
    "pytorch": "pytorch",
    "tensorflow": "tensorflow",
    "opencv-python": "opencv",
    "cv2": "opencv",
    "vue": "vue",
    "react": "reactjs",
    "typescript": "typescript",
    "sqlite3": "sqlite",
    "qdrant_client": "qdrant",
    "qdrant-client": "qdrant",
    "pymilvus": "milvus",
    "docker": "docker",
    "mcp": "mcp",
    "mysql": "mysql",
}


def fingerprint(value):
    return hashlib.sha256(value.encode("utf8")).hexdigest()


def location(uri, original):
    value = original if uri.startswith("intake-extract:") else uri
    if not value or "://" in value or "\0" in value:
        return None
    path = PureWindowsPath(value)
    if (
        not path.is_absolute()
        or not re.fullmatch("[a-zA-Z]:", path.drive)
        or ".." in path.parts
        or any(IGNORE.fullmatch(p) for p in path.parts)
    ):
        return None
    return path


def tech_keys(vocab):
    keys = {"computer_science"}
    pending = list(keys)
    while pending:
        for child in vocab.children.get(pending.pop(), ()):
            if child not in keys:
                keys.add(child)
                pending.append(child)
    return keys - {"computer_science", "application_programming_interface", "software_delivery"}


def directive(line, vocab):
    value = normal(line)
    for verb in re.finditer(
        r"(?P<no>不再使用|不采用|未采用|放弃|弃用|拒绝使用|不使用|不选用|移除)"
        r"|(?<![未不勿无拟])(?:采用|选用|改用|改为|切换到|迁移到|沿用|启用)"
        r"|(?:决定|最终|确认|已|选择|继续|我们)使用",
        value,
    ):
        if re.search(r"(?:不再|不要|不能|不应|没有|尚未|暂不|无需|请勿)$", value[: verb.start()]):
            continue
        selected = vocab.pattern.match(value[verb.end() :].lstrip(" :：\x60*"))
        if selected:
            yield vocab.aliases[selected[0]], "excluded" if verb["no"] else "decision"


def signals(body, name, vocab, keys):
    """Classify individual clauses, not the whole document. Retain conflicting pointers."""

    def terms(text):
        return vocab.matches(text) & keys

    if name == "package.json":
        try:
            obj = json.loads(body)
            for group in ("dependencies", "devDependencies"):
                deps = obj.get(group, {}) if isinstance(obj, dict) else {}
                if isinstance(deps, dict):
                    for dep in deps:
                        if dep in PACKAGES:
                            yield PACKAGES[dep], "dependency", max(0, body.find('"' + dep + '"'))
        except (ValueError, RecursionError):
            pass
    for match in re.finditer(r"[^。；;！!\n，,?？]+[?？]?", body):
        line = match[0].strip()
        if not line or len(line) > 600:
            continue
        if name.endswith(".py"):
            imp = re.match(r"^(?:from|import)\s+(\w+)", line)
            if imp and imp[1] in PACKAGES:
                yield PACKAGES[imp[1]], "import", match.start()
        if name == "requirements.txt":
            dep = re.fullmatch(r"([\w.-]+)(?:[=<>~!]+[\w.*-]+)?", line)
            if dep and dep[1].lower() in PACKAGES:
                yield PACKAGES[dep[1].lower()], "dependency", match.start()
        topics = terms(line)
        if not topics:
            continue
        relation = "mention"
        if name.endswith((".md", ".txt", ".rst")):
            if re.search(
                r"示例|假如|例如|建议|计划|考虑|拟采用|待定|是否|如果|可能|备选|[?？]"
                r"|尚未决定|没有决定|打算|可以|尝试|假设|准备|预计|后续|下一步|拟改|应当|可选",
                line,
            ):
                relation = "proposal"
            else:
                for key, kind in directive(line, vocab):
                    if key in topics:
                        yield key, kind, match.start()
                        topics.discard(key)
        for key in topics:
            yield key, relation, match.start()


def refresh_projects(db, vocab, scope, library):
    # A rule change invalidates only the secondary projection, not the source or topic graph.
    revision = "project-signals-v1"
    if db.execute("SELECT value FROM meta WHERE key='project_version'").fetchone() != (revision,):
        db.execute("DELETE FROM project")
        db.execute("INSERT OR REPLACE INTO meta VALUES('project_version',?)", (revision,))
    paths = {}
    anchors = {}
    for source, uri, original in db.execute("""
        SELECT s.id,s.original_uri,json_extract(s.metadata_json,'$.original_path')
        FROM processed p JOIN facts.sources s ON p.source=s.id ORDER BY s.id"""):
        path = location(uri, original)
        if not path:
            continue
        paths[source] = path
        name = path.name.casefold()
        parent = path.parent
        if (
            name not in MARKERS
            or not 2 <= len(parent.name) <= 100
            or parent.name.casefold() in GENERIC
        ):
            continue
        candidate = MARKERS.index(name), source
        anchors[parent] = min(anchors.get(parent, candidate), candidate)
    active = {}
    for directory, (_, anchor) in anchors.items():
        pid = fingerprint(str(directory).casefold())
        active[pid] = (directory.name, anchor)
    for pid, label, anchor in db.execute("SELECT id,label,anchor FROM project").fetchall():
        if active.get(pid) != (label, anchor):
            db.execute("DELETE FROM project WHERE id=?", (pid,))
    db.executemany(
        "INSERT OR IGNORE INTO project VALUES(?,?,?)", [(pid, *v) for pid, v in active.items()]
    )
    members = {}
    for source, path in paths.items():
        directory = next((p for p in path.parents if p in anchors), None)
        if directory:
            members[source] = (fingerprint(str(directory).casefold()), fingerprint(str(path)))
    for source, pid, loc in db.execute("SELECT * FROM member").fetchall():
        if members.get(source) == (pid, loc):
            del members[source]
        else:
            db.execute("DELETE FROM member WHERE source=?", (source,))
    db.executemany("INSERT INTO member VALUES(?,?,?)", [(s, *v) for s, v in members.items()])
    keys = tech_keys(vocab)
    if members:
        for source, chunk, stamp, body in db.execute(
            f"""
            SELECT s.id,c.id,c.created_at,c.text_content FROM json_each(?) j
            JOIN facts.sources s ON s.id=j.value JOIN facts.chunks c ON c.source_id=s.id
            WHERE {scope}""",
            (json.dumps(list(members)),),
        ):
            db.executemany(
                "INSERT OR IGNORE INTO signal VALUES(?,?,?,?,?,?)",
                (
                    (source, chunk, stamp, key, relation, pos)
                    for key, relation, pos in signals(
                        body or "", paths[source].name.casefold(), vocab, keys
                    )
                ),
            )
    # Reuse existing body-backed pointers (including pre-upgrade members).
    # Non-technical subjects are never upgraded to adoption by a nearby verb.
    subjects = set(vocab.names) - vocab.roots - keys - {
        "computer_science", "application_programming_interface", "software_delivery"
    }
    db.execute("""
        INSERT OR IGNORE INTO signal
        SELECT m.source,m.chunk,m.stamp,m.topic,'mention',NULL
        FROM mention m JOIN member p ON p.source=m.source
        WHERE m.topic IN (SELECT value FROM json_each(?))""", (json.dumps(sorted(subjects)),))
    db.execute("DELETE FROM history_card")
    if library:
        db.execute("""INSERT INTO history_card SELECT uid,digest,project FROM library.practices
          WHERE stage='published' AND privacy IN ('public','private','shared')""")
    return len(members)


INTENT = re.compile(r"项目|决策|选型|经验|技术栈|复盘|技术路线|方案|用过|依赖|为什么选|为什么用")
NOISE = re.compile(
    r"历史经验|项目经验|技术决策|技术选型|技术栈|技术路线|经验|项目|决策|选型|"
    r"为什么选择|为什么选|为什么用|我之前|过去|以前|复盘|方案|历史|用过|使用了|用了|"
    r"提到了|提到|涉及到|涉及|采用了|依赖|有哪些|哪些|相关|查找|关于|[的和与、？?，,\s]"
)


def intent(query, labels, vocab):
    text = normal(query)
    # Whole labels only. Ambiguous names yield separate paths, never merged evidence.
    for label in sorted(labels, key=lambda s: (-len(s), s)):
        normalized = normal(label)
        if not normalized or normalized not in text:
            continue
        rest = text.replace(normalized, " ", 1)
        if not NOISE.sub("", vocab.pattern.sub(" ", rest)):
            return normalized, vocab.matches(rest)
    if not NOISE.sub("", vocab.pattern.sub(" ", text)):
        return "", vocab.matches(text)
    return "", set()


def history(db, label, topics, allow_related, limit):
    links = []
    opinion = opinion_reader(db, attached=True)
    for row in db.execute("""
        SELECT p.uid,p.project AS label,p.title,p.kind,p.reviewed,p.privacy,p.digest,
               json_extract(p.payload,'$.basis') AS basis,
               group_concat(t.topic) AS tags
        FROM library.practices p
        LEFT JOIN practice t ON t.uid=p.uid AND t.digest=p.digest
        WHERE p.stage='published' AND p.privacy IN ('public','private','shared')
        GROUP BY p.uid ORDER BY p.reviewed DESC,p.uid"""):
        same = label and normal(row["label"]) == label
        shared = topics.intersection((row["tags"] or "").split(","))
        if label and not same:
            continue
        if (same and not topics) or (allow_related and topics and shared == topics):
            feedback = opinion(row["uid"], row["digest"])
            if feedback["reuse"] == "avoid" and not same:
                continue
            links.append(
                dict(
                    feedback=feedback,
                    basis=row["basis"],
                    project=row["label"],
                    card_uid=row["uid"],
                    kind=row["kind"],
                    title=row["title"],
                    topics=sorted(shared),
                    relation="recorded_history" if same else "related_reference",
                    review_status="published",
                    privacy=row["privacy"],
                    timestamp=row["reviewed"],
                )
            )
    links.sort(key=lambda r: r["relation"] != "recorded_history")
    return links[:limit]


def release_notes(root, query, vocab):
    """Only the project's own checkout, never arbitrary folders next to user data."""
    checkout = root.parent
    marker = checkout / "src/pkas/project_links.py"
    if (
        root.name != "data"
        or not (checkout / ".git").is_dir()
        or not marker.is_file()
        or marker.resolve() != marker
    ):
        return []
    if marker != Path(__file__).resolve() and (
        marker.stat().st_size > 131072
        or marker.read_text(encoding="utf8") != Path(__file__).read_text(encoding="utf8")
    ):
        return []
    index = checkout / "docs/decision-index.json"
    if not index.is_file() or index.resolve() != index or index.stat().st_size > 65536:
        return []
    catalog = json.loads(index.read_text(encoding="utf8"))
    label = catalog["project"]
    name, topics = intent(query, [label], vocab)
    if not name or re.search("用了|用过|使用了|依赖", query):
        return []
    notes = []
    for record in catalog["decisions"]:
        release = record["version"]
        if not re.fullmatch(r"\d+\.\d+\.\d+", release) or not topics <= set(record["topics"]):
            continue
        source = index.parent / "releases" / f"{release}.md"
        if not source.is_file() or source.resolve() != source or source.stat().st_size > 262144:
            continue
        content = source.read_text(encoding="utf8")
        if fingerprint(content) != record["sha256"]:
            continue
        notes.append(
            dict(
                project=label,
                version=release,
                topics=record["topics"],
                relation="release_decision",
                timestamp=record["date"],
                decision=record["decision"],
                review_status="documented",
                privacy="internal",
                original_uri=str(source),
                locator=f"line:{record['line']}",
                source_hash=record["sha256"],
            )
        )
    return notes


def navigate(db, repo, query, workspace, limit, vocab, scope, library, notes):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='project'").fetchone():
        return []
    labels = {r[0] for r in db.execute("SELECT label FROM project")}
    if library:
        # Ingestion may have updated the library before the graph snapshot.
        labels.update(r[0] for r in db.execute(
            "SELECT DISTINCT project FROM library.practices WHERE stage='published'"
            " AND privacy IN ('public','private','shared')"
        ))
    label, topics = intent(query, labels | {r["project"] for r in notes}, vocab)
    if not (label or topics) or len(topics) > 3:
        return []
    decisions = bool(re.search("决策|选型|为什么选|为什么用", query))
    experience = bool(re.search("经验|复盘|方案", query))
    used = bool(re.search("用了|用过|使用了|依赖", query))
    scope_sql, workspace_args = repo._workspace_scope_sql(workspace)
    args = []
    conditions = []
    if label:
        conditions.append("m.project IN (SELECT id FROM project WHERE project_norm(label)=?)")
        args = [*args, label]
    if topics:
        conditions.append("x.topic IN (SELECT value FROM json_each(?))")
        args = [*args, json.dumps(sorted(topics))]
    if decisions or used:
        conditions.append("x.relation IN (SELECT value FROM json_each(?))")
        args = [*args, json.dumps(sorted(DECISIONS if decisions else USE))]
    db.create_function("project_norm", 1, normal)

    def valid(uri, original, expected):
        path = location(uri, original)
        return bool(path and fingerprint(str(path)) == expected)

    db.create_function("still_here", 3, valid)
    anchor_scope = scope.replace("s.", "a.").replace("c.", "ac.")
    # Validate both the specific pointer and its naming source on every lookup.
    rows = db.execute(
        f"""
      WITH picked AS MATERIALIZED (
        SELECT x.*,pr.id,pr.label,pr.anchor,m.location
        FROM signal x JOIN member m ON m.source=x.source
        JOIN project pr ON pr.id=m.project WHERE {" AND ".join(conditions)}
      )
      SELECT x.id project_id,x.label project,x.topic,x.relation,x.offset,
             c.id chunk_id,c.document_id,c.source_id,c.locator,s.original_uri,
             s.ingested_at timestamp,'private' privacy,x.anchor anchor_source_id
      FROM picked x
      CROSS JOIN member am ON am.source=x.anchor AND am.project=x.id
      JOIN processed ap ON ap.source=x.anchor
      JOIN facts.sources a ON a.id=x.anchor
      JOIN processed p ON p.source=x.source
      JOIN facts.sources s ON s.id=x.source
      JOIN facts.chunks c ON c.id=x.chunk AND c.source_id=s.id
      WHERE {scope} AND ({scope_sql or "1"})
        AND ap.hash=a.content_hash AND ap.stamp=a.ingested_at
        AND EXISTS(SELECT 1 FROM facts.chunks ac WHERE ac.source_id=a.id AND {anchor_scope})
        AND p.hash=s.content_hash AND p.stamp=s.ingested_at AND c.created_at=x.stamp
        AND still_here(a.original_uri,json_extract(a.metadata_json,'$.original_path'),am.location)
        AND still_here(s.original_uri,json_extract(s.metadata_json,'$.original_path'),x.location)
      ORDER BY x.relation='mention',x.relation='proposal',s.ingested_at DESC,
               x.source,x.chunk,x.offset,x.topic
    """,
        [*args, *workspace_args],
    )
    links = {}
    for row in rows:
        key = row["project_id"], row["topic"], row["relation"]
        links.setdefault(key, dict(row, review_status="unreviewed", confidence="candidate"))
    if len(topics) > 1:
        covered = {pid for pid, _, _ in links if topics <= {t for p, t, _ in links if p == pid}}
        links = {key: v for key, v in links.items() if key[0] in covered}
    docs = (notes + list(links.values()))[:limit]
    if not library or workspace is not None or decisions or used:
        return docs
    related = topics or {
        t
        for x in docs
        if x["relation"] not in {"proposal", "excluded"}
        for t in (x["topics"] if "topics" in x else [x["topic"]])
    }
    cards = history(db, label, topics if label else related, True, limit)
    if experience:
        return (cards + docs)[:limit]
    return (docs[: max(1, limit - 1)] + cards)[:limit] if cards else docs
