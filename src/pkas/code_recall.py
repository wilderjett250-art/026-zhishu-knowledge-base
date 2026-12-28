"""Bounded, process-local fallback for split Chinese labels in source code."""

from __future__ import annotations

import math
import re
import time
from collections import Counter, defaultdict
from threading import Lock

# No additional persistent index. Only search the already indexed work corpus.
_ALLOWED = """
    s.status='indexed' AND s.domain='work' AND c.domain='work'
    AND s.privacy IN ('private','internal','public')
    AND c.privacy IN ('private','internal','public')
    AND s.source_type IN ('vue','ts','js','jsx','tsx','py','html','java','cpp','c','h',
        'kt','swift','go','rs','cs','css','sql','php','rb','dart','sh','ps1')
"""
_WORDS = re.compile(r"[A-Za-z][A-Za-z0-9]*|[\u4e00-\u9fff]{2,}")
_PARTS = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])")


def terms(text):
    for word in _WORDS.findall(text):
        if word.isascii():
            if len(word) > 1:
                yield word.lower()
                if not word.islower():
                    yield from (p.lower() for p in _PARTS.findall(word) if len(p) > 1)
        else:
            for i in range(len(word) - 1):
                yield word[i:i + 2]


class CodeRecall:
    """Rank files by distinct rare terms. Fetch and check each live evidence unit."""

    def __init__(self):
        self._state = None
        self._lock = Lock()

    @staticmethod
    def _index(db):
        rows = db.execute(f"""
            SELECT s.id, s.original_name, substr(c.text_content,1,8192)
            FROM sources s CROSS JOIN chunks c ON c.source_id=s.id
            WHERE {_ALLOWED} LIMIT 30001
        """)
        inverted = defaultdict(set)
        files = set()
        size = postings = 0
        for n, (sid, name, body) in enumerate(rows):
            size += len(body)
            if n >= 30000 or size > 24_000_000 or postings > 400_000:
                return {}, 0
            files.add(sid)
            for token in set(terms(name + " " + body)):
                bucket = inverted[hash(token)]
                if sid not in bucket:
                    bucket.add(sid)
                    postings += 1
        return dict(inverted), len(files)

    def search(self, repo, query):
        words = sorted(set(terms(query)))[:64]
        if len(words) < 2:
            return []
        with repo.database.connect() as db:
            with self._lock:
                if not self._state or time.monotonic() >= self._state[0]:
                    self._state = (time.monotonic() + 300, *self._index(db))
                _, index, count = self._state
            scores, matches = Counter(), Counter()
            weights = {}
            for term in words:
                ids = index.get(hash(term), ())
                if not ids:
                    continue
                weights[term] = math.log((count + 1) / (1 + len(ids))) + 1
                for sid in ids:
                    scores[sid] += weights[term]
                    matches[sid] += 1
            best = []
            for sid in sorted(scores, key=lambda k: (-scores[k], k))[:8]:
                if matches[sid] < 2:
                    continue
                # No cached text, authority or evidence. Recheck permissions on
                # the actual matching chunk even when an ACL changed mid-run.
                rows = db.execute(f"""
                    SELECT c.id AS chunk_id, c.document_id, c.source_id, c.title,
                           c.locator, c.domain, c.privacy, s.original_uri, s.vault_path,
                           s.source_type, s.original_name, substr(c.text_content,1,8192) AS body
                    FROM sources s JOIN chunks c ON c.source_id=s.id
                    WHERE s.id=? AND {_ALLOWED} ORDER BY c.sequence LIMIT 128
                """, (sid,))
                strongest, peak, confirmed = None, 0, set()
                for raw in rows:
                    row = dict(raw)
                    body = row.pop("body")
                    name = row.pop("original_name")
                    common = weights.keys() & set(terms(body))
                    confirmed.update(common | (weights.keys() & set(terms(name))))
                    score = sum(weights[t] for t in sorted(common))
                    if score > peak:
                        anchor = max(sorted(common), key=weights.get)
                        start = max(0, body.lower().find(anchor) - 100)
                        row.update(snippet=body[start:start + 320], match_strategy="code_terms",
                                   score=-score)
                        strongest, peak = row, score
                if strongest and len(confirmed) >= 2:
                    best.append(strongest)
                if len(best) >= 4:
                    break
            return best
