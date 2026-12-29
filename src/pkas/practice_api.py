"""Only the local management surface can publish/reject proposals."""

import sqlite3
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, StrictBool

from pkas.practice_seed import reference_cards
from pkas.practice_vectors import sync_practices
from pkas.practices import Kind, Opinion, Practice, PracticeLibrary, Stage
from pkas.product_examples import product_examples
from pkas.summary_routes import local_only


def library(request: Request):
    local_only(request)
    host = request.url.hostname
    if host not in {"localhost", "127.0.0.1", "::1", "testserver"}:
        raise HTTPException(403, "仅允许回环地址")
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "禁止跨站访问")
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).scheme != request.url.scheme:
        raise HTTPException(403, "来源不匹配")
    return PracticeLibrary(request.app.state.system.settings.data_root)


class PrivateRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def private(request: Request):
            try:
                response = await handler(request)
            except RequestValidationError as exc:
                raise HTTPException(422, "请核对字段长度、来源和敏感内容") from exc
            response.headers["Cache-Control"] = "no-store"
            return response

        return private


router = APIRouter(prefix="/api/practices", route_class=PrivateRoute)
local_store = Depends(library)


class Review(BaseModel):
    decision: Literal["publish", "reject", "retire"]
    reason: str = Field(min_length=1, max_length=300)


def _result(data):
    return {"status": "success", "summary": "操作完成", "data": data}


class ReportKey(BaseModel, extra="forbid"):
    principle: str = Field(pattern="^[a-z]{2,24}$")
    revision: str = Field(pattern="^[a-f0-9]{20}$")
    target: str = Field(pattern="^[a-z]{2,16}$")
    receipt: str = Field(pattern="^[a-f0-9]{64}$")


class Observation(ReportKey):
    verdict: Literal["pass", "fail", "withdraw"]


class Comparison(ReportKey):
    baseline: StrictBool
    candidate: StrictBool


@router.post("/transfer/comparisons")
def note_comparison(event: Comparison, lib: PracticeLibrary = local_store):
    """Explicit paired checks on one task, not votes or personal approval."""
    verdict = {
        (False, False): "both_fail",
        (True, True): "both_pass",
        (False, True): "gain",
        (True, False): "regression",
    }[event.baseline, event.candidate]
    return _outcome(event, lib, verdict)


@router.post("/transfer/observations")
def note_outcome(event: Observation, lib: PracticeLibrary = local_store):
    """Explicit local QA results only. A receipt hashes a test report, not a prompt."""
    return _outcome(event, lib, event.verdict)


def _outcome(event: ReportKey, lib: PracticeLibrary, verdict: str):
    from pkas.transfer import record

    try:
        return _result(record(lib, event.principle, event.revision, event.target,
                              verdict, event.receipt))
    except ValueError as exc:
        raise HTTPException(409, "请核对领域、方法版本；变更已有结果须先撤回原回执") from exc
    except (sqlite3.Error, OSError) as exc:
        raise HTTPException(503, "无法保存验收记录") from exc


@router.get("")
def entries(
    kind: Kind,
    q: str = Query("", max_length=500),
    stage: Stage = "published",
    project: str | None = None,
    restricted: bool = False,
    offset: int = Query(0, ge=0),
    store: PracticeLibrary = local_store,
):
    try:
        rows = store.search(
            kind, q, project=project, stage=stage, restricted=restricted, limit=21, offset=offset
        )
        return _result({"rows": rows[:20], "more": len(rows) > 20})
    except ValueError as exc:
        raise HTTPException(400, "查询参数无效") from exc


class Search(BaseModel):
    kind: Kind
    q: str = Field("", max_length=500)
    project: str | None = Field(None, max_length=100)
    stage: Stage = "published"
    restricted: bool = False
    offset: int = Field(0, ge=0)


@router.post("/search")
def search(query: Search, store: PracticeLibrary = local_store):
    return entries(**query.model_dump(), store=store)


@router.get("/{uid}")
def detail(uid: str, restricted: bool = False, store: PracticeLibrary = local_store):
    row = store.detail(uid, restricted=restricted, review=True)
    if not row:
        raise HTTPException(404, "未找到可见条目")
    return _result(row)


@router.post("/propose/{kind}")
def propose(kind: Kind, item: Practice, store: PracticeLibrary = local_store):
    try:
        return _result(store.propose(kind, item))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/review/{uid}")
def review(uid: str, action: Review, store: PracticeLibrary = local_store):
    try:
        return _result(store.review(uid, action.decision, action.reason))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


class Rating(BaseModel):
    state: Opinion
    revision: int = Field(ge=0)
    scope: str = Field("", max_length=200)


@router.post("/opinion/{uid}")
def rate(uid: str, action: Rating, request: Request, store: PracticeLibrary = local_store):
    # Management only: no counterpart in MCP. Browser form posts cannot set JSON.
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.url.netloc:
        raise HTTPException(403, "请在本机管理页操作")
    if request.headers.get("content-type", "").split(";")[0] != "application/json":
        raise HTTPException(415, "需要 JSON")
    try:
        return _result(store.rate(uid, **action.model_dump()))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/examples/catalog")
def examples(_: PracticeLibrary = local_store):
    return _result([{"code": k, **v.model_dump()} for k, v in product_examples().items()])


class ExampleRequest(BaseModel):
    confirm: Literal[True]


@router.post("/examples/{code}")
def stage_example(code: str, action: ExampleRequest, store: PracticeLibrary = local_store):
    item = product_examples().get(code)
    if not item:
        raise HTTPException(404, "未找到该案例")
    return _result({"added": store.propose_example(item)})


@router.post("/references/install")
def install(action: ExampleRequest, store: PracticeLibrary = local_store):
    return _result(store.install(reference_cards()))


@router.post("/vectors/sync")
def sync(request: Request, store: PracticeLibrary = local_store):
    try:
        return _result(sync_practices(request.app.state.system))
    except Exception as exc:
        raise HTTPException(
            409, "请检查本机模型及索引路径，或配置本地模型服务和 Qdrant。全文检索仍可使用。"
        ) from exc
