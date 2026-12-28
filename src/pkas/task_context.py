"""Small, read-only context packs. No remote model, user writes or prompt capture."""

import json
import re
import unicodedata

from pkas.practice_context import nearest
from pkas.practices import PracticeLibrary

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


def _size(obj):
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _rank(lib, query, project, expansions, ids):
    scores, cards = {}, {}
    for i, text in enumerate([query, *expansions]):
        hits = lib.search(None, text, project=project, limit=20, vector_ids=ids if not i else ())
        for rank, item in enumerate(hits, 1):
            if item["feedback"]["reuse"] == "avoid":
                continue
            uid = item["uid"]
            cards[uid] = item
            scores[uid] = scores.get(uid, 0) + (1.1 if i else 1.0) / (5 + rank)
    return [cards[uid] for uid in sorted(cards, key=scores.get, reverse=True)]


def prepare(root, query, *, project=None, budget_chars=2400, semantic=True, limit=5):
    query = query.strip()
    if not query or len(query) > 500 or "\x00" in query or not 800 <= budget_chars <= 5000:
        raise ValueError("invalid task or budget")
    if project is not None and (not project.strip() or len(project) > 100):
        raise ValueError("invalid project")
    if not 1 <= limit <= 6:
        raise ValueError("invalid limit")
    lib = PracticeLibrary(root)
    expansions = routes(query)
    pack = dict(terms=expansions, mode="lexical_graph", skills=[], items=[], omitted=False)
    if not lib.path.is_file():
        pack["mode"] = "no_library"
        return pack
    ids = ()
    if semantic:
        try:
            ids = nearest(root, query, project)[None]
            pack["mode"] = "local_hybrid"
        except Exception:
            # Optional ONNX providers may raise backend-specific exceptions.
            pack["mode"] = "lexical_fallback"
    seen = set()
    counts = {"solution": 0, "experience": 0}
    for item in _rank(lib, query, project, expansions, ids):
        if len(pack["items"]) >= limit:
            pack["omitted"] = True
            break
        kind = item["kind"]
        identity = (item["project"], item["title"].casefold())
        if identity in seen:
            continue
        if counts[kind] >= (2 if kind == "experience" else 4):
            pack["omitted"] = True
            continue
        # Recheck the live revision after fusing separate read snapshots.
        full = lib.detail(item["uid"])
        if not full or full["feedback"] != item["feedback"]:
            continue
        card = {k: item[k] for k in ("uid", "kind", "project", "title", "version", "basis",
                                    "boundary", "check")}
        opinion = item["feedback"]
        card["reuse"] = opinion["reuse"]
        if opinion["scope"]:
            card["scope"] = opinion["scope"]
        if opinion["state"] == "approved" and len(full["method"]) <= 320:
            card["method"] = full["method"]
        tags = item["tags"]
        skills = list(pack["skills"])
        if (item["project"] == "Skill 专业方法" and kind == "solution"
                and item["basis"] == "reference" and item["reviewed"] and tags
                and re.fullmatch(r"K[0-9]{2,5}", tags[0])
                and item["version"].startswith(tags[0] + "-")
                and opinion["state"] != "partial"):
            card["key"] = tags[0]
            for name in tags[2:]:
                if len(skills) < 3 and name not in skills and re.fullmatch(r"[\w.:-]+", name):
                    skills.append(name)
                    break
        trial = dict(pack, items=[*pack["items"], card], skills=skills)
        if _size(trial) > budget_chars:
            pack["omitted"] = True
            continue
        pack = trial
        seen.add(identity)
        counts[kind] += 1
    return pack
