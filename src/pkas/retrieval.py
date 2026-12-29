import re
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Literal

from pkas.code_recall import CodeRecall
from pkas.graph_store import refresh, search_documents, search_projects
from pkas.repository import Repository
from pkas.reranker import Reranker, RerankError
from pkas.vector_index import QdrantVectorIndex, VectorIndexError

RerankMode = Literal["auto", "never", "always"]
RetrievalMode = Literal["a", "b", "ab"]
RerankStatus = Literal["not_needed", "disabled", "applied", "degraded"]
QueryIntent = Literal["precise_lookup", "cross_source_synthesis", "exploration"]


@dataclass(slots=True)
class QueryPlan:
    """A local, inspectable retrieval decision; it never rewrites user input."""

    intent: QueryIntent
    candidate_limit: int
    prefer_source_diversity: bool
    reasons: list[str]


@dataclass(slots=True)
class RetrievalHealth:
    sufficiency: Literal["sufficient", "partial", "insufficient"]
    reasons: list[str]
    channels: dict[str, int]
    candidate_count: int
    result_count: int
    source_count: int
    vector_coverage: float
    rerank_status: RerankStatus
    rerank_model: str | None = None
    rerank_candidate_count: int = 0
    rerank_input_chars: int = 0
    fusion_weights: dict[str, float] = field(default_factory=dict)
    query_plan: dict[str, Any] = field(default_factory=dict)
    workspace_state: str = "unscoped"
    vector_state: str = "not_requested"
    graph_state: str = "not_requested"
    graph_candidates: int = 0


@dataclass(slots=True)
class RetrievalResponse:
    results: list[dict[str, Any]]
    mode: str
    warnings: list[str] = field(default_factory=list)
    health: RetrievalHealth | None = None
    project_links: list[dict[str, Any]] = field(default_factory=list)
    expansion: dict[str, Any] = field(default_factory=dict)


class RetrievalService:
    def __init__(
        self,
        repository: Repository,
        vector_index: QdrantVectorIndex,
        reranker: Reranker | None = None,
        machine_catalog: Any | None = None,
    ) -> None:
        self.repository = repository
        self.code_recall = CodeRecall()
        self.vector_index = vector_index
        self.reranker = reranker
        self.machine_catalog = machine_catalog
        self.graph_root = getattr(getattr(vector_index,"settings",None), "data_root", None)

    def refresh_graph(self):
        return refresh(self.graph_root)

    @staticmethod
    def _merge_graph(candidates, matches):
        # Fuse once per source, after remote reranking. New graph snippets never
        # leave this device. Preserve the original channel order on ties.
        if not matches:
            return candidates
        scored = {}
        for rank, item in enumerate(candidates, 1):
            key = item.get("source_id") or item.get("document_id") or ("base",rank)
            scored[key] = (1 / (12 + rank), item)
        for rank, match in enumerate(matches, 1):
            key = match["source_id"]
            prior, item = scored.get(key, (0.0,match))
            item["graph_topics"] = match["graph_topics"]
            item["graph_hops"] = match["graph_hops"]
            item["graph_chunk_id"] = match["chunk_id"]
            item["retrieval_channels"] = sorted(set(item.get("retrieval_channels", [])) | {"graph"})
            item.setdefault("channel_ranks", {})["graph"] = rank
            if not prior:
                item["supporting_chunk_ids"] = [match["chunk_id"]]
                item["source_evidence_count"] = 1
            elif match["chunk_id"] not in item.get("supporting_chunk_ids", []):
                item.setdefault("supporting_chunk_ids", []).append(match["chunk_id"])
            weight = .42 if match["graph_hops"] else .8
            # Long questions carry qualifiers beyond the topic. A mention
            # alone cannot override the original ranking for those questions.
            score = prior if match["graph_constrained"] else prior + weight / (12 + rank)
            item["graph_fusion_score"] = score
            item.setdefault("hybrid_score",score)
            scored[key] = (score,item)
        return [item for _,item in sorted(scored.values(),key=lambda x:-x[0])]

    @staticmethod
    def _query_terms(query: str) -> list[str]:
        latin = re.findall(r"[A-Za-z0-9_.:/\\-]{2,}", query.lower())
        chinese = re.findall(r"[\u4e00-\u9fff]{2,}", query)
        return list(dict.fromkeys(latin + chinese))[:24]

    @staticmethod
    def _bounded_source_hint(item: dict[str, Any], *, max_parts: int = 5) -> str:
        """Return a useful code/document locator without exposing an absolute root."""
        raw_uri = str(item.get("original_uri") or "").strip().replace("\\", "/")
        if not raw_uri:
            return ""
        parts = [part for part in PurePosixPath(raw_uri).parts if part not in {"/", "."}]
        if parts and re.fullmatch(r"[A-Za-z]:", parts[0]):
            parts = parts[1:]
        return "/".join(parts[-max_parts:])

    @classmethod
    def _local_tiebreaker(cls, query: str, item: dict[str, Any]) -> float:
        text = re.sub(
            r"\s+",
            "",
            (
                f"{item.get('title', '')}\n{cls._bounded_source_hint(item)}\n"
                f"{item.get('snippet', '')}"
            ).lower(),
        )
        score = 0.0
        for term in cls._query_terms(query):
            normalized = re.sub(r"\s+", "", term.lower())
            if normalized and normalized in text:
                score += 1.0
                if normalized in str(item.get("title", "")).lower():
                    score += 0.5
        return score

    @staticmethod
    def _should_rerank(query: str, candidate_count: int, mode: RerankMode) -> bool:
        if mode == "never":
            return False
        if mode == "always":
            return candidate_count >= 2
        markers = (
            "比较",
            "对比",
            "结合",
            "综合",
            "分别",
            "差异",
            "为什么",
            "如何选择",
            "哪些资料",
            "哪些",
            "多个",
        )
        return candidate_count >= 8 and (
            len(query) >= 18 or sum(marker in query for marker in markers) >= 1
        )

    @staticmethod
    def _plan_query(query: str, limit: int) -> QueryPlan:
        """Choose retrieval depth from visible query features, not an opaque model call.

        This borrows the useful part of enterprise RAG query planning while keeping
        the user query verbatim.  It is deliberately deterministic: the console
        and MCP can show exactly why more candidates were requested.
        """
        clean = query.strip()
        synthesis_markers = (
            "比较",
            "对比",
            "结合",
            "综合",
            "分别",
            "差异",
            "怎么选",
            "如何选择",
            "多个",
            "所有资料",
            "跨文档",
        )
        has_synthesis_marker = any(marker in clean for marker in synthesis_markers)
        path_or_identifier_pattern = (
            r"(?:[A-Za-z]:[\\/]|[\\/]|\.[A-Za-z0-9]{1,8}\b|\b[A-Za-z_][\w-]{2,}\b)"
        )
        has_path_or_identifier = bool(re.search(path_or_identifier_pattern, clean))
        has_exact_marker = any(
            marker in clean
            for marker in ("文件", "路径", "目录", "函数", "类", "接口", "报错", "配置")
        )
        if has_synthesis_marker:
            return QueryPlan(
                intent="cross_source_synthesis",
                candidate_limit=min(100, max(100, limit * 16)),
                prefer_source_diversity=True,
                reasons=["检测到跨资料比较或综合意图，扩大候选并按来源折叠。"],
            )
        if has_path_or_identifier or has_exact_marker:
            return QueryPlan(
                intent="precise_lookup",
                candidate_limit=min(100, max(48, limit * 6)),
                prefer_source_diversity=False,
                reasons=["检测到文件、路径、标识符或精确定位意图，优先精确全文和目录命中。"],
            )
        return QueryPlan(
            intent="exploration",
            candidate_limit=min(100, max(80, limit * 12)),
            prefer_source_diversity=True,
            reasons=["普通探索问题使用全文与语义的默认候选深度。"],
        )

    def _rerank_limit(self, query: str, candidate_count: int) -> int:
        deep_markers = ("比较", "对比", "综合", "结合", "分别", "差异", "跨文档", "所有")
        is_deep = len(query) >= 32 or sum(marker in query for marker in deep_markers) >= 2
        configured = (
            self.vector_index.settings.rerank_complex_candidate_limit
            if is_deep
            else self.vector_index.settings.rerank_candidate_limit
        )
        return min(candidate_count, max(2, configured))

    def _search_lexical(
        self,
        query: str,
        *,
        warnings: list[str],
        domain: str | None,
        workspace_path: str | None,
        candidate_limit: int,
        include_restricted: bool,
        include_unverified_claims: bool,
        include_task_records: bool,
    ) -> list[dict[str, Any]]:
        lexical = self.repository.search(
            query,
            domain=domain,
            workspace_path=workspace_path,
            limit=candidate_limit,
            include_restricted=include_restricted,
            include_unverified_claims=include_unverified_claims,
            include_task_records=include_task_records,
        )
        if domain is None and workspace_path is None and self.machine_catalog is not None:
            locate = getattr(self.machine_catalog, "locate", None)
            if locate is None:
                lexical.extend(self.machine_catalog.search(query, candidate_limit))
            else:
                paths, note = locate(query, candidate_limit, explicit=False)
                lexical.extend(paths)
                if note:
                    warnings.append(note)
        return lexical

    @staticmethod
    def _preserve_precision_head(rows, depth, weights):
        """Only the first lexical/semantic window may nominate the top hit.

        Lower lexical ranks can supply corroboration for a source-code chunk
        whose identifiers differ from the query. They should not replace a
        direct lead. Vector retrieval already overfetches to 100 points.
        """
        def core(i):
            item = rows[i]
            votes = item["channel_ranks"]
            score = sum(
                weights[k] / (60 + rank) for k, rank in votes.items()
                if k in weights and (k == "vector" or (
                    rank <= depth and item.get("lexical_chunk_rank", rank) <= depth
                ))
            )
            return score, item["local_tiebreaker"], item.get("vector_score", 0.0)

        first = max(range(len(rows)), key=core)
        if first:
            rows.insert(0, rows.pop(first))

    @staticmethod
    def _collapse_sources(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        grouped: dict[str, dict[str, Any]] = {}
        for item in items:
            source_id = str(item.get("source_id") or item.get("document_id") or "unknown")
            representative = grouped.get(source_id)
            if representative is None:
                representative = dict(item)
                representative["supporting_chunk_ids"] = []
                grouped[source_id] = representative
            chunk_id = str(item.get("chunk_id") or "")
            supporting = representative["supporting_chunk_ids"]
            if chunk_id and chunk_id not in supporting and len(supporting) < 3:
                supporting.append(chunk_id)
            channels = set(representative.get("retrieval_channels", []))
            channels.update(item.get("retrieval_channels", []))
            representative["retrieval_channels"] = sorted(channels)
            ranks = dict(representative.get("channel_ranks", {}))
            for channel, rank in item.get("channel_ranks", {}).items():
                ranks[channel] = min(int(rank), int(ranks.get(channel, rank)))
            representative["channel_ranks"] = ranks
            representative["source_evidence_count"] = (
                int(representative.get("source_evidence_count", 0)) + 1
            )
        return list(grouped.values())



    def _apply_rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], RerankStatus, str | None, int, int]:
        if any(item.get("provider") == "everything" for item in candidates):
            return candidates, "disabled", "实时文件路径仅在本机排序。", 0, 0
        if any(item.get("privacy") == "restricted" for item in candidates):
            return (
                candidates,
                "disabled",
                "restricted 候选未发送到云端 Rerank，已保留本地 RRF 顺序。",
                0,
                0,
            )
        if not self.reranker or not self.reranker.enabled:
            return candidates, "disabled", None, 0, 0
        limit = self._rerank_limit(query, len(candidates))
        rerank_candidates = candidates[:limit]
        all_chunk_ids = [
            str(chunk_id)
            for item in rerank_candidates
            for chunk_id in item.get("supporting_chunk_ids", [])
        ]
        hydrated = self.repository.hydrate_chunks(all_chunk_ids)
        documents = []
        remaining_chars = self.vector_index.settings.rerank_total_char_budget
        for item in rerank_candidates:
            if remaining_chars <= 0:
                break
            hydrated_items = [
                hydrated.get(str(chunk_id), {}) for chunk_id in item.get("supporting_chunk_ids", [])
            ]
            source_hint = self._bounded_source_hint(
                next((value for value in hydrated_items if value), item)
            )
            header_parts = [
                f"Source path: {source_hint}" if source_hint else "",
                f"Title: {item.get('title')}" if item.get("title") else "",
            ]
            pieces = [
                "\n".join(
                    part
                    for part in (
                        f"Section: {value.get('title')}" if value.get("title") else "",
                        f"Locator: {value.get('locator')}" if value.get("locator") else "",
                        str(value.get("ranking_text") or ""),
                    )
                    if part
                )
                for value in hydrated_items
            ]
            combined = "\n".join(part for part in header_parts if part)
            if pieces:
                combined = f"{combined}\n\n" if combined else ""
                combined += "\n\n".join(piece for piece in pieces if piece)
            combined = (combined or str(item.get("snippet") or ""))[
                : min(self.vector_index.settings.rerank_document_char_limit, remaining_chars)
            ]
            documents.append(combined)
            remaining_chars -= len(combined)
        rerank_candidates = rerank_candidates[: len(documents)]
        input_chars = sum(len(document) for document in documents)
        if len(documents) < 2 or any(not document for document in documents):
            return (
                candidates,
                "degraded",
                "可重排正文不足两条或存在空候选，已保留 RRF 顺序。",
                len(documents),
                input_chars,
            )
        try:
            response = self.reranker.rerank(query, documents, top_n=len(documents))
            indices = [index for index, _ in response.scores]
            if sorted(indices) != list(range(len(documents))):
                raise RerankError("重排名次缺失、重复或越界。")
        except RerankError as exc:
            return (
                candidates,
                "degraded",
                str(exc) + " 已保留 RRF 顺序。",
                len(documents),
                input_chars,
            )
        reranked: list[dict[str, Any]] = []
        used: set[int] = set()
        # Treat the cross-encoder as a second ranking signal, not as an oracle.
        # Equal reciprocal-rank fusion preserves strong local evidence while still
        # allowing semantically better candidates to move up.
        rerank_weight = 0.50
        local_weight = 1.0 - rerank_weight
        for rerank_rank, (index, score) in enumerate(response.scores, start=1):
            item = dict(rerank_candidates[index])
            item["rerank_score"] = score
            item["rerank_rank"] = rerank_rank
            item["rerank_fusion_score"] = rerank_weight / (10 + rerank_rank) + local_weight / (
                10 + index + 1
            )
            item["retrieval_channels"] = sorted(
                set(item.get("retrieval_channels", [])) | {"rerank"}
            )
            reranked.append(item)
            used.add(index)
        reranked.sort(
            key=lambda item: float(item.get("rerank_fusion_score", 0.0)),
            reverse=True,
        )
        reranked.extend(item for index, item in enumerate(rerank_candidates) if index not in used)
        # The character budget can stop well before the nominal candidate limit.
        reranked.extend(candidates[len(documents):])
        return reranked, "applied", None, len(documents), input_chars

    def _health(
        self,
        results: list[dict[str, Any]],
        *,
        candidate_count: int,
        rerank_status: RerankStatus,
        rerank_warning: str | None,
        coverage: float,
        rerank_candidate_count: int,
        rerank_input_chars: int,
        query_plan: QueryPlan,
    ) -> RetrievalHealth:
        channels: Counter[str] = Counter()
        for item in results:
            channels.update(item.get("retrieval_channels", []))
        source_count = len(
            {
                str(item.get("source_id") or item.get("document_id") or "")
                for item in results
                if item.get("source_id") or item.get("document_id")
            }
        )
        reasons: list[str] = []
        sufficiency: Literal["sufficient", "partial", "insufficient"] = "sufficient"
        if not results:
            sufficiency = "insufficient"
            reasons.append("没有找到允许访问且可定位的证据。")
        else:
            top = results[0]
            top_channels = set(top.get("retrieval_channels", []))
            if top_channels == {"rewrite"}:
                sufficiency = "partial"
                reasons.append("首条仅由补充词命中；请核对原问题的条件和原文。")
            elif top.get("rerank_score") is not None and float(top["rerank_score"]) < 0.15:
                sufficiency = "insufficient"
                reasons.append("重排模型认为最高候选的相关度仍然很低。")
            elif (
                top_channels == {"vector"}
                and top.get("vector_score") is not None
                and float(top["vector_score"]) < 0.3
            ):
                sufficiency = "partial"
                reasons.append("当前只有低相似度语义证据，没有精确全文命中。")
        if coverage < 0.95:
            sufficiency = "partial" if sufficiency == "sufficient" else sufficiency
            reasons.append(f"语义索引覆盖率只有 {coverage:.1%}，结果可能遗漏资料。")
        if rerank_warning:
            reasons.append(rerank_warning)
        return RetrievalHealth(
            sufficiency=sufficiency,
            reasons=list(dict.fromkeys(reasons)),
            channels=dict(channels),
            candidate_count=candidate_count,
            result_count=len(results),
            source_count=source_count,
            vector_coverage=coverage,
            rerank_status=rerank_status,
            rerank_model=self.reranker.model_name if self.reranker else None,
            rerank_candidate_count=rerank_candidate_count,
            rerank_input_chars=rerank_input_chars,
            fusion_weights={
                "fts": self.vector_index.settings.fusion_fts_weight,
                "catalog": self.vector_index.settings.fusion_fts_weight,
                "vector": self.vector_index.settings.fusion_vector_weight,
            },
            query_plan={
                "intent": query_plan.intent,
                "candidate_limit": query_plan.candidate_limit,
                "prefer_source_diversity": query_plan.prefer_source_diversity,
                "reasons": query_plan.reasons,
            },
        )

    def search(
        self,
        query: str,
        *,
        domain: str | None = None,
        workspace_path: str | None = None,
        limit: int = 10,
        include_restricted: bool = False,
        include_unverified_claims: bool = False,
        rerank_mode: RerankMode = "auto",
        expand_parent: bool = True,
        include_task_records: bool = False,
        retrieval_mode: RetrievalMode = "ab",
        verify_graph: bool = False,
        search_terms: list[str] | None = None,
        disable_retry: bool = False,
        wide_candidates: bool = False,
    ) -> RetrievalResponse:
        query_plan = self._plan_query(query, limit)
        candidate_limit = query_plan.candidate_limit
        lexical: list[dict[str, Any]] = []
        warnings: list[str] = []
        semantic_items: list[dict[str, Any]] = []
        vector_coverage: dict[str, Any] | None = None
        semantic_allowed = retrieval_mode in {"b", "ab"} and self.vector_index.enabled
        scoped_source_ids = (
            self.repository.source_ids_for_workspace(
                workspace_path, domain=domain, include_restricted=include_restricted
            )
            if workspace_path is not None
            else None
        )
        vector_state = "not_requested" if retrieval_mode == "a" else "disabled"
        if workspace_path is not None and not scoped_source_ids:
            warnings.append("当前项目范围没有已索引资料，已阻止跨项目召回。")
            if retrieval_mode != "a":
                vector_state = "no_index"
            semantic_allowed = False
        if semantic_allowed:
            # Do the cheap SQLite eligibility check before opening embedded
            # Qdrant or spending an Embedding request.  In the normal L3-only
            # mode, zero eligible chunks means semantic retrieval is not
            # applicable, not a reason to load an old/stale collection.
            vector_coverage = self.vector_index.coverage()
            if not vector_coverage["eligible"]:
                vector_state = "not_eligible"
                semantic_allowed = False
            elif not vector_coverage["indexed"]:
                vector_state = "pending"
                semantic_allowed = False
                warnings.append("已选择语义资料，但向量索引尚未完成；本次先使用全文检索。")

        # Both channels are read-only.  Run them concurrently only when the
        # caller requested hybrid retrieval; the merge and ranking below remain
        # unchanged, so this reduces wall-clock time without changing results.
        head_depth = 0
        if semantic_allowed and retrieval_mode == "ab" and wide_candidates:
            # Use a stable overlap window independent of requested display size.
            # Keep the best direct match from the original precision window.
            head_depth = self._plan_query(query, 5).candidate_limit
            candidate_limit = query_plan.candidate_limit = 100
        if semantic_allowed:
            vector_state = "empty"
        if retrieval_mode == "ab" and semantic_allowed:
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix="pkas-search") as pool:
                lexical_future = pool.submit(
                    self._search_lexical,
                    query,
                    warnings=warnings,
                    domain=domain,
                    workspace_path=workspace_path,
                    candidate_limit=candidate_limit,
                    include_restricted=include_restricted,
                    include_unverified_claims=include_unverified_claims,
                    include_task_records=include_task_records,
                )
                semantic_future = pool.submit(
                    self.vector_index.search,
                    query,
                    domain=domain,
                    limit=candidate_limit,
                    include_restricted=include_restricted,
                    source_ids=scoped_source_ids,
                )
                lexical = lexical_future.result()
                try:
                    semantic = semantic_future.result()
                except VectorIndexError as exc:
                    vector_state = "failed"
                    warnings.append(str(exc))
                else:
                    semantic_items = semantic.items
                    if semantic.warning:
                        if not semantic_items and semantic.status == "warning":
                            vector_state = "failed"
                        warnings.append(semantic.warning)
        else:
            if retrieval_mode in {"a", "ab"}:
                lexical = self._search_lexical(
                    query,
                    warnings=warnings,
                    domain=domain,
                    workspace_path=workspace_path,
                    candidate_limit=candidate_limit,
                    include_restricted=include_restricted,
                    include_unverified_claims=include_unverified_claims,
                    include_task_records=include_task_records,
                )
            if semantic_allowed:
                try:
                    semantic = self.vector_index.search(
                        query,
                        domain=domain,
                        limit=candidate_limit,
                        include_restricted=include_restricted,
                        source_ids=scoped_source_ids,
                    )
                except VectorIndexError as exc:
                    vector_state = "failed"
                    warnings.append(str(exc))
                else:
                    semantic_items = semantic.items
                    if semantic.warning:
                        if not semantic_items and semantic.status == "warning":
                            vector_state = "failed"
                        warnings.append(semantic.warning)

        semantic_items = [
            item
            for item in semantic_items
            if item.get("source_type") not in {"thread-summary", "thread-journal"}
            and (include_task_records or item.get("source_type") != "codex-turn")
        ]
        merged: dict[str, dict[str, Any]] = {}
        channel_weights = {
            "fts": max(0.0, self.vector_index.settings.fusion_fts_weight),
            "catalog": max(0.0, self.vector_index.settings.fusion_fts_weight),
            "vector": max(0.0, self.vector_index.settings.fusion_vector_weight),
        }
        lexical_channels = [
            ("catalog" if item.get("source_type") == "filesystem-catalog" else "fts", item)
            for item in lexical
        ]
        streams: list[tuple[str, list[dict[str, Any]]]] = []
        for channel in ("fts", "catalog"):
            streams.append(
                (
                    channel,
                    [item for item_channel, item in lexical_channels if item_channel == channel],
                )
            )
        streams.append(("vector", semantic_items))
        symbol_failed = False
        if (retrieval_mode == "ab" and domain in (None, "work") and not include_restricted
                and not verify_graph and not disable_retry and not include_task_records
                and isinstance(self.repository, Repository)):
            from pkas.code_terms import search_symbols
            from pkas.query_expansion import LOCK

            if not LOCK.search(query):
                try:
                    symbols = search_symbols(self.repository, query, workspace_path)
                    if symbols:
                        channel_weights["symbol"] = channel_weights["fts"]
                        streams.append(("symbol", symbols))
                except (sqlite3.Error, OSError, ValueError):
                    symbol_failed = True
                    warnings.append("源码符号查询失败，已保留其他检索结果。")
        for channel, items in streams:
            for rank, item in enumerate(items, start=1):
                key = str(item.get("chunk_id") or item.get("source_id") or item.get("document_id"))
                if not key:
                    continue
                target = merged.setdefault(key, dict(item))
                target["hybrid_score"] = float(target.get("hybrid_score", 0.0)) + (
                    channel_weights[channel] / (60 + rank)
                )
                channel_ranks = dict(target.get("channel_ranks", {}))
                channel_ranks[channel] = min(rank, int(channel_ranks.get(channel, rank)))
                target["channel_ranks"] = channel_ranks
                channels = set(target.get("retrieval_channels", []))
                channels.add(channel)
                target["retrieval_channels"] = sorted(channels)
                if channel == "fts":
                    vector_score = target.get("vector_score")
                    target.update(item)
                    if vector_score is not None:
                        target["vector_score"] = vector_score
                elif channel == "symbol":
                    target["symbol_match"] = item["symbol_match"]
                elif "vector_score" in item:
                    target["vector_score"] = item["vector_score"]
        candidates = list(merged.values())
        for item in candidates:
            item["local_tiebreaker"] = self._local_tiebreaker(query, item)
        candidates.sort(
            key=lambda item: (
                float(item.get("hybrid_score", 0.0)),
                float(item.get("local_tiebreaker", 0.0)),
                float(item.get("vector_score", 0.0)),
            ),
            reverse=True,
        )
        if semantic_items and 0 < head_depth < candidate_limit and candidates:
            self._preserve_precision_head(candidates, head_depth, channel_weights)
        if (retrieval_mode == "ab" and not verify_graph and not disable_retry
                and not include_restricted and not include_task_records
                and domain in (None, "work")):
            from pkas.code_terms import prefer_declarations

            prefer_declarations(candidates, query)
        chunk_candidate_count = len(candidates)
        candidates = self._collapse_sources(candidates)

        rerank_status: RerankStatus = "not_needed"
        rerank_warning = None
        rerank_candidate_count = 0
        rerank_input_chars = 0
        if retrieval_mode == "ab" and self._should_rerank(query, len(candidates), rerank_mode):
            (
                candidates,
                rerank_status,
                rerank_warning,
                rerank_candidate_count,
                rerank_input_chars,
            ) = self._apply_rerank(query, candidates)
        graph_state = "not_requested"
        graph_items = []
        if (retrieval_mode == "ab" or verify_graph) and self.graph_root is not None:
            try:
                graph_items, graph_state = search_documents(
                    self.graph_root,self.repository,query,domain,workspace_path,candidate_limit,candidates
                )
                chunk_candidate_count += sum(row["chunk_id"] not in merged for row in graph_items)
                candidates = self._merge_graph(candidates, graph_items)
            except (sqlite3.Error,OSError,ValueError,RuntimeError):
                graph_state = "failed"
                warnings.append("本地知识图谱不可用，已保留原检索结果。")
        project_links = []
        if retrieval_mode == "ab" and self.graph_root is not None and not verify_graph:
            try:
                project_links = search_projects(
                    self.graph_root, self.repository, query, domain, workspace_path, limit
                )
            except (sqlite3.Error, OSError, ValueError, RuntimeError):
                warnings.append("项目关联暂不可用，已保留原检索结果。")
        expansion = {}
        if (retrieval_mode == "ab" and not verify_graph and not disable_retry
                and not include_restricted and not include_task_records
                and domain in (None, "work")):
            from pkas.query_expansion import LOCK, fuse_sources, retry_keys, terms_for

            hints = terms_for(query, search_terms)
            if LOCK.search(query):
                if hints:
                    expansion = {"state": "qualified", "hits": 0}
            else:
                keys = hints or (retry_keys(query) if not candidates else [])
                if keys:
                    try:
                        extra = self.repository.search_hint_chunks(
                            keys, domain=domain, workspace_path=workspace_path,
                            limit=min(30, candidate_limit),
                        )
                        chunk_candidate_count += len({
                            x["chunk_id"] for x in extra if x["chunk_id"] not in merged
                        })
                        candidates = fuse_sources(candidates, extra)
                        expansion = {"state": "suggested" if hints else "retry",
                                     "hits": len(extra), "terms": len(keys)}
                    except (sqlite3.Error, OSError, ValueError):
                        expansion = {"state": "failed", "hits": 0}
                        warnings.append("本机补查失败，已保留原检索结果。")
                elif (workspace_path is None
                      and isinstance(self.repository, Repository) and candidates
                      and candidates[0].get("match_strategy") == "broad_local"
                      and all(row.get("graph_constrained") for row in graph_items)
                      and rerank_status != "applied"
                      and re.search(r"[\u4e00-\u9fff]{2}", query)):
                    try:
                        extra = self.code_recall.search(self.repository, query)
                        chunk_candidate_count += sum(x["chunk_id"] not in merged for x in extra)
                        candidates = fuse_sources(candidates, extra)
                        expansion = {"state": "code_terms", "hits": len(extra)}
                    except (sqlite3.Error, OSError, ValueError):
                        expansion = {"state": "failed", "hits": 0}
                        warnings.append("源码补查失败，已保留原检索结果。")
        if symbol_failed:
            expansion["state"] = "failed"
        results = candidates[:limit]
        if expand_parent:
            for item in results:
                chunk_id = str(item.get("chunk_id") or "")
                if chunk_id:
                    item["parent_context"] = self.repository.expand_chunk_context(
                        chunk_id,
                        radius=1,
                        max_chars=4000,
                    )
        if retrieval_mode in {"b", "ab"} and self.vector_index.enabled:
            if vector_coverage is None:
                vector_coverage = self.vector_index.coverage()
            coverage = vector_coverage["coverage"]
            # A query can still be healthy when no material has been selected
            # for semantic indexing; that is an applicability state, not a miss.
            coverage = 1.0 if coverage is None else coverage
        else:
            coverage = 1.0
        health = self._health(
            results,
            candidate_count=chunk_candidate_count,
            rerank_status=rerank_status,
            rerank_warning=rerank_warning,
            coverage=coverage,
            rerank_candidate_count=rerank_candidate_count,
            rerank_input_chars=rerank_input_chars,
            query_plan=query_plan,
        )
        if workspace_path is not None:
            health.workspace_state = "scoped" if scoped_source_ids else "no_index"
        health.vector_state = "found" if semantic_items else vector_state
        health.graph_state = graph_state
        health.graph_candidates = len(graph_items)
        warnings.extend(health.reasons)
        mode = {
            "a": "a_lexical_catalog",
            "b": "b_vector",
            "ab": "hybrid" if semantic_items else "fts_only",
        }[retrieval_mode]
        if rerank_status == "applied":
            mode += "_rerank"
        if health.channels.get("graph"):
            mode += "_graph"
        return RetrievalResponse(
            results=results,
            mode=mode,
            warnings=list(dict.fromkeys(warnings)),
            health=health,
            project_links=project_links,
            expansion=expansion,
        )

    def sync_vector_index(self, *, max_chunks: int | None = None) -> dict[str, Any]:
        try:
            return self.vector_index.sync(max_chunks=max_chunks)
        except VectorIndexError as exc:
            return {"status": "warning", "indexed": 0, "warning": str(exc)}
