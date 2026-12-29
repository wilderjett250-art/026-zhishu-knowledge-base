"""Version-pinned, local product material. Not an import or a personal data source."""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path

from pkas import __version__

ROOT = Path(__file__).resolve().parents[2]
# SHA-256 after UTF-8 BOM and CRLF normalization. Release inputs, never a glob.
DIGESTS = {
    "docs/architecture.md": "2ed4d56f130c75754363d026e82a57d038aafcc958ee760ba89220d3422c1fe6",
    "docs/scheduled-sync.md": "195da650faa3ee5cbaf3fbfe95356faac7110ea08f5811fdc845f20c4993ff94",
    "docs/incremental-sync-diagnostics.md": (
        "83f5db7b5fe8d8e76e0a494ee4f090c1c1eb1e1a3fdb28f26b8409e755788907"
    ),
    "docs/knowledge-graph-design.md": (
        "bd27eac0760f11f570f008ad1782f8ae246cc8620dbe128e1829f39f9dc98bb5"
    ),
    "docs/method-review.md": "29eeab99c02e5b4c5e7214879275643948dc9aa08ccc51d7c13c5e2d155f3c7d",
    "docs/retrieval-comparison.md": (
        "087535c961c858c88241ef55ec81063bc45ba9e78ad5fdb378a138348f582e76"
    ),
    "docs/windows-replication.md": (
        "7648c2abe26277e87b0610cf554e45481bc1ae9cca20283ce0c05c05b09bf425"
    ),
    "docs/chatlab-wechat-format-v1.md": (
        "a6c527c5bf1191bdb9d7e8eb22b736aa212ae7a3067689149b7ddcd057435a90"
    ),
    "docs/data-model.md": "d0ccd1802ee5477d0459932853ddc5f32354d94fb5196741f62c94174af8a533",
    "docs/import-provider-contract.md": (
        "261b1f6b12ea5e1db7c242d6cf814ae541b8a6f0dfe64e62d925d29e5ee839f7"
    ),
    "docs/rpa-loopback-bridge.md": (
        "6ad1c05605caa30bd68ec373f59fa8e12c7517b7010b5f21c97d828fc3548667"
    ),
    "docs/RAG_EVALUATION.md": "dee9c8ef68c14fd4fe4517b5867b508292d79c431cc86a6586e2744c22fb5d24",
    "docs/weport-filehelper-pilot.md": (
        "85c1a25df3ff9a2db94fb068d9cd2c06f6b9989dac00097032fa863824bfc6ba"
    ),
    "docs/releases/0.1.49.md": "99c9f8354c1d150fa066a3db251d5262ab8957646208a5af487a79e0222ba7ad",
    "docs/releases/0.1.47.md": "e8b53c65ade530c325a284c654e7e5c134da717a6ef443e9faeaecaf2982db3b",
    "docs/releases/0.1.44.md": "c436c5a0d418410f74806d0679b834408c6dbfc6c31431d584ba21ad92007d7c",
    "src/pkas/backup_manager.py": (
        "b42a7523d554d88492258f7a219856bbbe674d8dfae106cdaf3742d09afd4e19"
    ),
    "src/pkas/customer_repository.py": (
        "8325af2964884f839406a404633e3943e77b2256c039adc1373fd345bceb3c02"
    ),
    "src/pkas/retrieval.py": "54d9f8d01e04345cfa4c138da8f335116b13091a8ac2240336108dfcf082c62d",
    "src/pkas/weport_local.py": "4caab4c9d32bc11c4e869d7329520ab5bd56f851aa87a03bf65ebf57f2f955d1",
    "src/pkas/weflow.py": "ef48cd338904664649bfa6b8e471f9e0aba126bdad0d746a2e1780ea9c5348a0",
    "src/pkas/ingest.py": "8d4be32513b7bf14d20aee573e8794fb53f86e459df4696f4acf313f6aa525dd",
    "src/pkas/scheduled_sync_worker.py": (
        "766cd19a78f9dce1f94db016fc14cb60a0fab39d427b61a8fc3ae501f534d7d4"
    ),
    "src/pkas/query_expansion.py": (
        "f5d38164fee9a9752b829911aafc2e7801c008b804eab2d319c2406824f0a13d"
    ),
    "src/pkas/transfer.py": "6310feb24087db459ff24673360d4ba2f6c93958cf6b805108e5362f007f30a2",
    "src/pkas/practice_vectors.py": (
        "c8d1968f68d41c58a059614d815db5dc644c87daca8c3d3a8dfa11e55bf5ab9c"
    ),
    "src/pkas/evidence_guard.py": (
        "93e010b7d3de455366af39f3a380ba9064512efa2badb238aea7582e126efc6a"
    ),
}


def documents():
    approved = {}
    for name, expected in DIGESTS.items():
        path = ROOT / name
        try:
            if path.resolve(strict=True) != path or path.stat().st_size > 512 * 1024:
                continue
            body = path.read_bytes().decode("utf-8-sig").replace("\r\n", "\n")
        except (UnicodeError, OSError, RuntimeError):
            continue
        if hashlib.sha256(body.encode()).hexdigest() == expected:
            approved[name] = body
    return approved


def _terms(text):
    for term in re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]+", text.casefold()):
        if term.isascii():
            if len(term) > 1:
                yield term
        else:
            for n in (2, 3):
                for i in range(len(term) - n + 1):
                    yield term[i : i + n]


@lru_cache(maxsize=1)
def _index(snapshot):
    rows, counts = [], Counter()
    for name, body in snapshot:
        section = ""
        lines = body.splitlines()
        for i, line in enumerate(lines):
            if line.startswith("#") or re.match(r"^\s*(class |def |async def )", line):
                section = line.strip("# ").strip()[:100]
            if not line.strip() or len(line.strip()) < 4:
                continue
            tokens = set(_terms(line))
            counts.update(tokens)
            rows.append((name, section, i, tokens))
    return rows, {t: math.log1p(len(rows) / cnt) for t, cnt in counts.items()}


def search(query, terms, limit):
    docs = documents()
    rows, idf = _index(tuple(docs.items()))
    raw = set(_terms(query))
    extra = set(_terms(" ".join(terms))) - raw
    headings, ranked = {}, []
    for name, section, i, words in rows:
        key = (name, section)
        if key not in headings:
            headings[key] = set(_terms(section))
        overlap = words & (raw | extra)
        if not overlap:
            continue
        if not words & raw and not headings[key] & raw:
            continue
        if (
            not any(len(k) >= 3 or k.isascii() for k in overlap)
            and len(overlap) < 2
            and len(raw) > 1
        ):
            continue
        score = sum(idf[t] * (1 if t in raw else 0.7) for t in sorted(overlap))
        score += 0.35 * sum(idf.get(t, 0) for t in sorted(headings[key] & (raw | extra)))
        ranked.append((score, name, section, i))
    hits, used = [], set()
    for _, name, section, i in sorted(ranked, reverse=True):
        if (name, i) in used:
            continue
        lines = docs[name].splitlines()
        size = len(lines[i])
        start, end = i, i + 1
        radius = 5 if name.endswith(".py") else 1
        for offset in range(1, radius + 1):
            for j in (i - offset, i + offset):
                if (
                    j in (start - 1, end)
                    and 0 <= j < len(lines)
                    and size + len(lines[j]) < 1100
                    and (name, j) not in used
                ):
                    size += len(lines[j]) + 1
                    start, end = min(start, j), max(end, j + 1)
        used.update((name, j) for j in range(start, end))
        sid = "product:" + name
        did = sid + ":" + DIGESTS[name][:16]
        hits.append(
            dict(
                source_id=sid,
                document_id=did,
                chunk_id=f"{did}:{start + 1}:{end}",
                original_uri=f"product://{__version__}/{name}",
                title=section or name,
                locator=f"{name}:L{start + 1}-L{end}",
                source_type="product-reference",
                text="\n".join(lines[start:end]),
                retrieval_channels=["product_reference"],
            )
        )
        if len(hits) == limit:
            break
    return hits, len(docs)


def applicable(request):
    if (
        request.scopes != ["files"]
        or request.domain not in (None, "work")
        or request.retrieval_mode == "b"
        or request.include_restricted
    ):
        return False
    if request.workspace_path is None:
        return request.product_docs
    return Path(request.workspace_path) == ROOT


def response(request):
    """Only verified local release files contribute quotes. No provider calls."""
    from pkas.evidence_guard import check_originals

    hits, verified = search(request.query, request.search_terms, request.limit)
    originals = []
    for hit in hits:
        ref = {
            k: hit[k] for k in ("source_id", "document_id", "chunk_id", "original_uri", "locator")
        }
        originals.append((ref, hit["text"], 4000))
    grounding = check_originals(originals, request.subject, request.claims)
    warnings = []
    if verified != len(DIGESTS):
        warnings.append("有版本资料缺失或内容变更，已跳过未通过校验的文件。")
    if not request.product_docs:
        warnings.append("该目录没有已索引来源，仅查询随版本发布的知域公开资料。")
    if not grounding["evidence"]:
        warnings.append("未找到可引用的产品原文。")
    if grounding["status"] == "conflict" or (
        request.claims and grounding["verification"]["rejected"]
    ):
        warnings.append("有证据冲突或未核实的引文，不据此作结论。")
    mode = "product_reference"
    return dict(
        contract="pkas.search.v1",
        mode=mode,
        results=hits,
        grounding=grounding,
        groups={"files": dict(status="ok", results=hits, mode=mode)},
        scopes=["files"],
        include_restricted=False,
        task_records_included=False,
        project_links=[],
        practice_links=[],
        practice_state="not_requested",
        expansion={},
        health=dict(
            vector_state="not_requested",
            channels={mode: len(hits)},
            release=__version__,
            verified_files=verified,
            expected_files=len(DIGESTS),
        ),
        parameters=request.model_dump(exclude={"claims"}),
        warnings=warnings,
        note="知域公开版本资料，不代表当前设备状态或用户偏好。",
    )
