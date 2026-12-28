"""Bounded local query expansion. Terms are retrieval hints, never facts or ACLs."""

from __future__ import annotations

import re
import unicodedata

from pkas.knowledge_graph import normal, vocabulary

# A caller may suggest terms, never SQL/FTS expressions, paths or provider settings.
WORD = re.compile(r"[\w+#.\- ]{2,64}")
LOCK = re.compile(
    r"(?i)\d|不含|排除|除了|不要|不包括|只有|仅限|不是|未采用|[“”\"/\\@]|"
    r"\b(?:not|except|without)\b|[\w-]+\.[a-z]{1,8}\b"
)


def terms_for(query: str, values: list[str] | None) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > 3:
        raise ValueError("最多提供三组检索词")
    result = []
    seen = {normal(query)}
    for raw in values:
        if not isinstance(raw, str):
            raise ValueError("需要文本检索词")
        word = " ".join(unicodedata.normalize("NFKC", raw).split())
        if (not WORD.fullmatch(word) or not any(c.isalpha() for c in word)
                or len(word.split()) > 8 or ".." in word):
            raise ValueError("每组提供 2–64 字的专业名词或同义短语")
        key = normal(word)
        if key not in seen:
            result.append(word)
            seen.add(key)
    return result


def alternatives(query):
    """Equivalences only: never recursively follow related or broader topics."""
    vocab = vocabulary()
    text = normal(query)
    result = []
    for match in vocab.pattern.finditer(text):
        key = vocab.aliases[match[0]]
        if key in vocab.roots:
            continue
        for label in (vocab.names[key], key.replace("_", " ")):
            if normal(label) not in text and label not in result and 2 <= len(label) <= 64:
                result.append(label)
                break
        if len(result) == 2:
            break
    return result


# Both the subject and a symptom are required. These are concepts, not card IDs.
_INTENTS = (
    (r"文档|需求书|白皮书|甲方|合同|交付稿|报告|招标书",
     r"签字|盖章|聊天|问句|口语|不正式|专业点|随意", "正式文档 技术写作 标题 规则"),
    (r"清单|报表|排班|表格|excel|工作簿|台账|明细表",
     r"色|灰|底纹|红黄|打印|分不清|看不出|高亮", "表格 配色 颜色 状态"),
    (r"界面|页面|首页|网站|app|新手|用户|导航",
     r"茫然|愣|找不到|不会用|下一步|太乱|不知道|从哪|看不懂|怎么操作", "界面 首屏 主操作"),
    (r"动效|动画|切页|跳转|转场|点进去|加载|切换页面",
     r"中断|闪|退|跳|卡住|取消|返回|两次|重复|往回|打断", "动效 中断 状态"),
    (r"支付|下单|付款|提交|扣款|转账|请求|买单|订单|发起|扣钱",
     r"两次|第二次|重复|重发|再点|再试|超时|白屏|没反应|无响应|没收到|没回|重试|转圈",
     "接口 重试 幂等 回执"),
    (r"监控|仪表盘|看板|服务|告警|大盘|健康检查|绿灯",
     r"全绿|没进|没来|一条也没|没到|没更新|没同步|没数据|没跑|没变化|无数据|停了|不更新|为零|空的|没收到",
     "业务监控 数据 服务状态"),
    (r"画面|镜头|剪辑|视频|分镜|剪接|穿帮",
     r"前后|切过|不连|对不上|位置|不一样|跳变|消失|没了|变了|衔接|穿帮", "视频 镜头 连续性 衔接"),
    (r"备份|归档|快照|灾备", r"恢复|打开|还原|可用|解压|救回", "迁移 可恢复 验证"),
    (r"周报|演示|幻灯|ppt|汇报", r"重点|结论|塞满|太多|一页|太挤", "演示 一页 判断"),
    (r"导入|同步|导出|增量|采集", r"重复|去重|重了|多一份|两份", "增量同步 业务去重"),
    (r"简历|履历|求职", r"贡献|职责|分工|个人|团队|我做的", "简历 个人贡献 项目规模"),
)


def routes(query):
    text = unicodedata.normalize("NFKC", query).lower()
    return [terms for subject, symptom, terms in _INTENTS
            if re.search(subject, text) and re.search(symptom, text)][:2]


def retry_keys(query: str) -> list[str]:
    # Decompose only visible identifiers and registered concepts, not guessed facts.
    if vocabulary().plan(query):
        # Concept-only requests belong to the verified graph snapshot.
        return []
    words = re.findall(r"[A-Za-z][\w.+#-]*", query, flags=re.ASCII)
    identifiers = [w for w in words if len(w) >= 3 and ("_" in w or not w.islower())]
    # Do not drop a project/name when resolving a partial concept.
    # Do not use an OR of unrelated aliases after a miss.
    hints = []
    for group in routes(query):
        keys = group.split()
        if any(len(key) >= 3 for key in keys):
            hints.append(group)
        else:
            hints.extend(a + b for a, b in zip(keys, keys[1:], strict=False))
    return list(dict.fromkeys([*identifiers, *hints]))[:3]


def fuse_sources(base, extra):
    """One vote per source per channel; preserve the original evidence unit."""
    def key(row):
        return row.get("source_id") or row.get("document_id") or row.get("chunk_id")

    if not extra:
        return base
    merged = {key(row): row for row in base}
    scores = {key(row): 1 / (5 + rank) for rank, row in enumerate(base, 1)}
    seen = set()
    for row in extra:
        sid = key(row)
        if not sid or sid in seen:
            continue
        seen.add(sid)
        rank = len(seen)
        item = merged.setdefault(sid, row)
        item["retrieval_channels"] = sorted(set(item.get("retrieval_channels", ())) | {"rewrite"})
        item.setdefault("channel_ranks", {})["rewrite"] = rank
        item["rewrite_chunk_id"] = row.get("chunk_id")
        scores[sid] = scores.get(sid, 0) + 0.82 / (5 + rank)
    # Never let a rewrite displace a direct top hit.
    first = key(base[0]) if base else None
    return [merged[k] for k in sorted(scores, key=lambda k: (k != first, -scores[k]))]
