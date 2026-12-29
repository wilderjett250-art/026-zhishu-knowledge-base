"""Shared EXE and MCP contract; adapters never implement ranking."""

import sqlite3
import time
from dataclasses import asdict
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from pkas.evidence_guard import CitedClaim, guard
from pkas.weport_media import attach as attach_images


class UnifiedSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    workspace_path: str | None = Field(
        default=None,
        max_length=2000,
        description="项目专属检索范围；设置后拒绝其他项目来源。",
    )
    domain: Literal["work", "self", "shared", "distill"] | None = None
    scopes: list[Literal["files", "chats"]] = Field(
        default_factory=lambda: ["files"], min_length=1, max_length=2
    )
    limit: int = Field(default=10, ge=1, le=50)
    include_restricted: bool = False
    rerank_mode: Literal["auto", "never", "always"] = "auto"
    expand_parent: bool = True
    retrieval_mode: Literal["a", "b", "ab"] = "ab"
    practice_mode: Literal["auto", "on", "off"] = "auto"
    subject: str | None = Field(default=None, min_length=1, max_length=120)
    claims: list[CitedClaim] | None = Field(default=None, min_length=1, max_length=30)
    search_terms: list[str] = Field(default_factory=list, max_length=3)
    wide_candidates: bool = Field(default=False, description="仅工作文件混合复查时扩大候选池")
    product_docs: bool = False

    @field_validator("search_terms")
    @classmethod
    def validate_terms(cls, value):
        from pkas.query_expansion import terms_for

        return terms_for("", value)


def unified_search(system, request: UnifiedSearchRequest) -> dict:
    if not request.query.strip():
        raise ValueError("请输入有效关键词")
    from pkas import product_reference

    if request.product_docs and not product_reference.applicable(request):
        raise ValueError("版本资料仅用于知域本项目的非受限工作文件查询")
    if product_reference.applicable(request) and (
        request.product_docs or not system.repository.source_ids_for_workspace(
            request.workspace_path, domain=request.domain, include_restricted=False
        )
    ):
        began = time.monotonic()
        doc_result = product_reference.response(request)
        doc_result["elapsed_ms"] = round((time.monotonic() - began)*1000)
        return doc_result
    if request.claims is not None:
        # Verification always obtains its own evidence; never transmit the draft.
        request = request.model_copy(update={"retrieval_mode": "a", "rerank_mode": "never"})
    started = time.monotonic()
    groups, warnings, results = {}, [], []
    mode, health = "chat_fts_only", None
    if "files" in request.scopes:
        response = system.retrieval.search(
            request.query,
            domain=request.domain,
            workspace_path=request.workspace_path,
            limit=request.limit,
            include_restricted=request.include_restricted,
            rerank_mode=request.rerank_mode,
            expand_parent=request.expand_parent,
            include_task_records=False,
            retrieval_mode=request.retrieval_mode,
            **({"verify_graph": True} if request.claims else {}),
            **({"wide_candidates": True} if request.wide_candidates
               and request.scopes == ["files"] and not request.subject and not request.claims
               and not request.include_restricted and request.domain == "work"
               and request.retrieval_mode == "ab" else {}),
            **({"search_terms": request.search_terms} if request.search_terms
               and request.scopes == ["files"] and not request.subject and not request.claims
               and not request.include_restricted and request.domain in (None, "work")
               and request.retrieval_mode == "ab" else {}),
            **({"disable_retry": True} if request.subject or request.scopes != ["files"] else {}),
        )
        mode = response.mode
        health = asdict(response.health) if response.health else None
        warnings.extend(response.warnings)
        if request.retrieval_mode in {"b", "ab"} and not (
            health and health.get("channels", {}).get("vector")
        ):
            vector_state = (health or {}).get("vector_state")
            note = {
                "no_index": "请核对项目路径及正文索引；仅登记目录不能检索正文。",
                "disabled": "本次没有向量命中：语义检索未启用。",
                "pending": "本次没有向量命中：索引尚未完成。",
                "not_eligible": "本次没有向量命中：尚无符合语义索引条件的资料。",
                "failed": "本次没有向量命中：向量请求失败，请检查语义服务。",
                "empty": "本次没有向量命中：向量检索未返回可用候选。",
                "found": "向量候选未进入本次返回结果。",
            }.get(vector_state, "本次没有向量命中。")
            warnings.append(note)
        groups["files"] = {"status": "ok", "results": response.results, "mode": mode}
        results.extend(response.results)
    if "chats" in request.scopes:
        if request.domain or request.workspace_path:
            groups["chats"] = {"status": "error", "results": []}
            warnings.append("聊天暂不支持领域过滤或项目路径限制，未执行聊天查询。")
        else:
            try:
                chats = system.customers.search_messages(
                    request.query,
                    limit=request.limit,
                    include_candidates=True,
                    include_restricted=request.include_restricted,
                )
                if request.include_restricted:
                    try:
                        attach_images(system.settings.database_path.parent, chats)
                    except (OSError, ValueError, sqlite3.Error):
                        warnings.append("部分本地图片或索引不可用，本次仍保留聊天原文。")
                semantic = []
                semantic_mode = "not_requested"
                if request.include_restricted and request.retrieval_mode != "a":
                    semantic_response = system.customer_semantic.search(
                        request.query, limit=request.limit
                    )
                    semantic = semantic_response.items
                    semantic_mode = semantic_response.status
                    if semantic_response.warning:
                        warnings.append(semantic_response.warning)
                    elif semantic_mode != "local_extract":
                        warnings.append(
                            "聊天原文仍留在本机；本次语义检索使用受限的会话摘要向量，"
                            "查询词会发送到已配置的 Embedding 服务。"
                        )
                elif not request.include_restricted:
                    warnings.append(
                        "聊天语义摘要属于受限资料；未明确包含受限内容时，本次只使用本地全文检索。"
                    )
                chat_mode = "chat_hybrid" if semantic else "fts_only"
                groups["chats"] = {
                    "status": "ok",
                    "results": chats,
                    "semantic_results": semantic,
                    "mode": chat_mode,
                    "semantic_status": semantic_mode,
                }
                results.extend(chats)
                results.extend(semantic)
            except sqlite3.Error:
                groups["chats"] = {"status": "error", "results": []}
                warnings.append("聊天索引读取失败，不能视为没有资料。")
        if not request.include_restricted:
            warnings.append("未包含受限聊天，需要时请明确选择本机可见范围。")
    grounding = guard(
        system, groups, restricted=request.include_restricted,
        subject=request.subject, claims=request.claims,
    )
    if grounding["status"] == "conflict":
        warnings.append("原文中存在不一致的说法，请并列核对来源和时间。")
    elif results and not grounding["evidence"]:
        warnings.append("候选未提供可引用原文。请核对来源、正文与对象限定，勿据此断言。")
    if request.claims and grounding["verification"]["rejected"]:
        warnings.append("已移除无原文支持或存在冲突的断言。")
    projects = (getattr(response, "project_links", []) if "files" in request.scopes
                and not request.subject and not request.claims else [])
    if (request.practice_mode == "off" or request.scopes != ["files"]
            or request.include_restricted or request.workspace_path is not None):
        projects = [row for row in projects if "card_uid" not in row]
    from pkas.practice_context import related
    links, state = [], "not_requested"
    root = getattr(getattr(system, "settings", None), "data_root", None)
    if root is not None:
        try:
            links, state = related(root, request, projects)
        except (sqlite3.Error, OSError, RuntimeError, ValueError, KeyError):
            state = "failed"
            warnings.append("经验关联暂不可用，已保留原文结果。")
    return {
        "grounding": grounding,
        "project_links": projects,
        "practice_links": links,
        "practice_state": state,
        "expansion": getattr(response, "expansion", {}) if "files" in request.scopes else {},
        "contract": "pkas.search.v1",
        "mode": mode,
        "health": health,
        "results": results,
        "groups": groups,
        "warnings": list(dict.fromkeys(warnings)),
        "parameters": request.model_dump(exclude={"claims"}),
        "scopes": request.scopes,
        "include_restricted": request.include_restricted,
        "task_records_included": False,
        "elapsed_ms": round((time.monotonic() - started) * 1000),
        "note": "A=目录/全文，B=正文向量，AB=混合检索并按需融合本地概念图谱；与MCP共用入口。",
    }
