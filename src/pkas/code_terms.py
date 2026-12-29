"""Small local vocabulary for identifiers, not a query-to-result table."""

import re

# Independent actions and objects; no paths, projects, method names or answer text.
# Use canonical labels only for indexing. Never present them as code or citations.
_LEXICON = """
创建|新建|新增 create new add insert
删除|移除 delete remove drop
清理|清空|淘汰 prune cleanup purge evict clear
保存|写入|存储 save store write persist
加载|读取|读入 load read fetch
更新|刷新|修改 update refresh edit modify
导入 import ingest ingestion
导出 export
转换 convert transform
解析|解码 parse parser decode
编码|序列化 encode serialize
备份 backup snapshot
恢复|还原 restore recover
同步 sync synchronize
查找|检索|搜索 search lookup find retrieval retrieve
查询 query
查看|检查|探测 inspect inspection check probe
校验|验证 verify validation validate
比较|对比|比对 compare comparison diff
计算|统计 calculate compute count counts stats
排序|排名 rank sort order
重排|重新排序 rerank reranker
去重 dedup deduplicate
申请|获取|加锁 acquire obtain
释放|解锁 release unlock
锁定|文件锁|独占锁 lock
启动|开启|启用 start enable launch
关闭|停用|禁用 close stop disable
取消 cancel
执行|运行 run execute
重试 retry
超时 timeout
缓存|复用 cache cached caching
限制|上限 limit quota bound
过期 expire expired expiry ttl
失败|异常|出错 error failure exception failed
日志 log logging
警告|告警 warning alert
调度|定时 schedule scheduler
进度 progress
状态 status state
配置|设置 config settings configure
默认 default
权限 permission permissions auth
隐私|受限 privacy restricted
用户 user users
客户 customer client
任务 task job
记录 record records history
消息 message messages
聊天|会话 chat conversation session
名称 name
文档 document documents doc
文件 file files
文件夹|目录 directory folder
路径 path
项目 project
工作区 workspace
范围 scope range
知识 knowledge
图谱 graph
概念 concept
素材|资源 asset assets resource resources
图片|图像 image images
数据库 database db
索引 index indexing
表格|工作簿 table csv excel sheet spreadsheet xlsx
行号|数据行 row line
列表 list
格式 format
文本 text
内容 content
策略|规则 policy rule
优先级 priority
候选 candidate candidates
分块|分片 chunk chunks split
向量 vector vectors embedding embeddings
模型 model
分类 classify classification
请求 request
响应|回复 response reply
网络 network
连接 connection connect
服务 service server
进程 process
线程 thread
队列 queue
版本 version
分支 branch
提交 commit submit
评测|评估 eval evaluation benchmark
报告 report
样本|抽样 sample
结构化 structured
时间 time date
预览 preview
分页 page pagination
下载 download
上传 upload
权限验证 authentication
""".strip()
_GROUPS = [
    (zh.split("|"), frozenset(en.split()))
    for zh, en in (r.split(" ", 1) for r in _LEXICON.splitlines())
]
_PART = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")


def tokens(symbol):
    return {p.lower() for p in _PART.findall(symbol) if len(p) > 1}


def concepts(query):
    groups = [words for labels, words in _GROUPS if any(z in query for z in labels)]
    groups.extend(frozenset({w}) for w in sorted(tokens(query)) if len(w) > 2)
    return groups[:12]


def symbol_label(locator):
    fields = locator.split(":")
    if len(fields) < 5 or fields[1] != "symbol":
        return ""
    name = fields[3][:160]
    parts = tokens(name)
    aliases = [zh[0] for zh, words in _GROUPS if words & parts]
    return " ".join([name, *sorted(parts), *aliases])[:320]


_CODE_REQUEST = re.compile(
    r"代码|源码|函数|方法|怎么实现|哪个实现|实现在哪|哪段|哪儿|在哪里|在哪|入口|接口|逻辑"
    r"|(?i:\b(?:function|method|class|implementation)\b)"
)
_DECLARATION = re.compile(
    r"(?m)^[ \t]*(?:(?:export|public|private|static|protected|async|final)[ \t]+)*"
    r"(?:(?:def|function|class|void|boolean|int|String|long)[ \t]+([A-Za-z_]\w*)"
    r"|(?:const|let|var)[ \t]+([A-Za-z_]\w*)[ \t]*=[^\n;]{0,100}=>)"
)


def declaration_names(locator, body):
    fields = locator.split(":")
    if len(fields) >= 5 and fields[1] == "symbol":
        return [fields[3]]
    # Legacy chunks cover a range of lines. Return only visible declarations;
    # do not invent an enclosing method or a precise line from a partial body.
    return [m[1] or m[2] for m in _DECLARATION.finditer(body)]


def matched_concepts(groups, ident):
    parts = tokens(ident)
    return sum(bool(words & parts) for words in groups)


def search_symbols(repo, query, workspace_path):
    """Return one strong, scoped declaration per source. No persisted translation index."""
    from pkas.code_recall import _ALLOWED

    if not _CODE_REQUEST.search(query):
        return []
    groups = concepts(query)
    if len(groups) < 2:
        return []
    scope, params = repo._workspace_scope_sql(workspace_path)
    extra = " AND " + scope if scope else ""
    best = {}
    with repo.database.connect() as db:
        rows = db.execute(
            f"""
            SELECT c.id AS chunk_id, c.document_id, c.source_id, c.title,
                   c.locator, c.domain, c.privacy, s.original_uri, s.vault_path,
                   s.source_type, s.original_name, c.sequence, c.chunk_kind,
                   substr(c.text_content,1,3000) AS body
            FROM sources s CROSS JOIN chunks c ON s.id=c.source_id
            WHERE {_ALLOWED} {extra}
            LIMIT 30001
        """,
            params,
        )
        size = 0
        for n, row in enumerate(rows):
            body = row["body"]
            size += len(body)
            if n >= 30000 or size > 24_000_000:
                return []
            for ident in declaration_names(row["locator"] or "", body):
                direct = matched_concepts(groups, ident.split(".")[-1])
                if not direct:
                    continue
                context = ident + " " + row["original_name"]
                total = matched_concepts(groups, context)
                if total < 2:
                    continue
                score = (direct + total, direct, -row["sequence"])
                sid = row["source_id"]
                if sid in best and score <= best[sid][0]:
                    continue
                item = dict(row)
                offset = max(0, body.find(ident.split(".")[-1]) - 100)
                item.pop("body")
                item.update(
                    snippet=body[offset : offset + 500],
                    score=-score[0],
                    match_strategy="symbol",
                    symbol_match=ident[:160],
                )
                repo._annotate_evidence_status(item)
                best[sid] = score, item
    return [item for _, item in sorted(best.values(), key=lambda p: p[0], reverse=True)[:12]]


def prefer_declarations(rows, query):
    """Select the passage within each file, never its position among other files."""
    from pkas.query_expansion import LOCK

    if LOCK.search(query):
        return
    groups = concepts(query)
    if not groups:
        return
    by_file = {}
    for i, row in enumerate(rows):
        if row.get("source_type") in {"py", "java", "js", "ts", "jsx", "tsx"}:
            by_file.setdefault(row["source_id"], []).append(i)
    for positions in by_file.values():
        first = positions[0]
        if len(positions) == 1 or rows[first].get("match_strategy") == "exact_source":
            continue

        def score(i, first=first):
            row = rows[i]
            fields = str(row.get("locator") or "").split(":")
            rank = row["channel_ranks"].get("vector")
            # One vote from the closest semantic passages; fades with rank.
            semantic = 0 if rank is None else 6 / (5 + rank)
            name = 0
            if len(fields) >= 5 and fields[1] == "symbol" and fields[2] != "class":
                name = matched_concepts(groups, fields[3].split(".")[-1])
            return name + semantic + (0.4 if i == first else 0)

        best = max(positions, key=score)
        if best != first:
            # Preserve the original chunk identity and text when swapping evidence.
            rows[first], rows[best] = rows[best], rows[first]
