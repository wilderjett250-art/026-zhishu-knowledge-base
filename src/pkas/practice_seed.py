"""Curated public references, not executed instructions or assertions of local use."""

from pkas.practices import Practice


def reference_cards():
    return [
        (
            "solution",
            Practice(
                project="EveryInc/compound-engineering-plugin",
                title="从一次修复提取可复用的排错办法",
                problem="重复排查同一个故障，复盘写了却没人查。",
                method="先判断能否用回归测试或校验规则直接阻止复发；还需人工判断的部分再写成包含症状、根因、失败路径和修复证据的短卡。下一次按症状搜索。",
                benefit="既保护代码不退化，也让不同项目复用判断依据。",
                boundary="一次成功不等于跨项目通用。缺复现过程的解释标为推断。",
                check="换一个报错表述检索，再用不受该故障影响的项目作反例。",
                source="https://github.com/EveryInc/compound-engineering-plugin/blob/58772c33a194cf357392147c3718b82d54e2f812/docs/guides/ce-compound.md",
                version="58772c33a194cf357392147c3718b82d54e2f812",
                license="MIT",
                observation="指南将已验证的问题修复与后续规划、评审连接；这里只调研了文档。",
                tags=["复盘", "排错", "回归测试", "经验提炼"],
                basis="reference",
            ),
        ),
        (
            "solution",
            Practice(
                project="langchain-ai/langmem",
                title="拆分反馈事实和归纳出的规则",
                problem="项目反馈互相矛盾，长摘要容易把临时要求写成永久偏好。",
                method="把每次反馈拆成对象、场景、要求和来源。先找已有条目，再判断补充、并存或修订。冲突保留两边证据，不让模型自动覆盖。",
                benefit="把多条独立事实分开，便于按范围更新。",
                boundary="模型提取可能漏掉否定词或把他人意见当成用户立场；变更要复核。",
                check="输入两个项目相反的版式要求，检查是否各自保留并区分条件。",
                source="https://github.com/langchain-ai/langmem/blob/fe6d15e70d8bb0747683be4ac251f7841d8fafad/docs/docs/guides/extract_semantic_memories.md",
                version="fe6d15e70d8bb0747683be4ac251f7841d8fafad",
                license="MIT",
                observation="指南展示了对一组语义记忆的提取与更新；不是本机运行结果。",
                tags=["记忆提取", "偏好", "去重", "冲突", "LangMem"],
                basis="reference",
            ),
        ),
        (
            "solution",
            Practice(
                project="promptfoo/promptfoo",
                title="用留出问题检查检索与回答是否退化",
                problem="改过提示词或索引后，几个演示题变好，真实提问却未必变好。",
                method="先冻结独立题集、预期来源和不能命中的反例，用同一组输入对照两个版本。来源和范围用确定性断言，文字质量另做盲评。",
                benefit="保留可重放的输入、输出和判据，能定位新版本的具体退步。",
                boundary="自动判分可能偏好特定措辞；不能把关键词命中冒充事实正确。",
                check="加入无答案、旧版本、跨项目同名三类负例，按类别比较误召回。",
                source="https://github.com/promptfoo/promptfoo/blob/48d7fa5a499cc085656485c9461fc1e28ec352ba/README.md",
                version="48d7fa5a499cc085656485c9461fc1e28ec352ba",
                license="MIT",
                observation="仓库提供评测工具与配置示例；此卡是适配建议，未运行其服务。",
                tags=["评测", "留出集", "召回率", "反例", "回归", "promptfoo"],
                basis="reference",
            ),
        ),
        (
            "solution",
            Practice(
                project="Tencent/WeKnora",
                title="混合检索时把原文依据和推断分开",
                problem="文档库里找到了相似描述，回答却混淆项目或版本。",
                method="先限定资料范围，再组合关键词、语义候选；合并后回原文核查项目、版本、时间及证据。答案分别显示已证实内容和资料缺口。",
                benefit="把多种召回方式与可核对的出处放在一起。",
                boundary="接入解析、检索和模型服务会增加维护成本；不应直接照搬整套部署。",
                check="同名项目、旧报告和只有路径的资料混合检索，确认不会断言已完成。",
                source="https://github.com/Tencent/WeKnora/blob/3d8a814284a4622f48c9353df37044d3c8265142/README.md",
                version="3d8a814284a4622f48c9353df37044d3c8265142",
                license="MIT（第三方组件另核）",
                observation="仓库介绍了混合搜索和知识治理；没有把演示效果当本机指标。",
                tags=["RAG", "混合检索", "证据", "来源", "版本", "WeKnora"],
                basis="reference",
            ),
        ),
        (
            "solution",
            Practice(
                project="qdrant/qdrant",
                title="用元数据过滤缩小向量检索范围",
                problem="语义相似的片段来自不同项目，或者源文件已经撤回。",
                method="向量只附不透明条目 ID 和筛选字段；查询前限制类别及项目，"
                "再向事实库确认该 ID 仍然有效且可见。",
                benefit="语义索引可以重建，权限和版本只在事实库裁决。",
                boundary="过滤不等于权限控制。旧向量未清除时仍可能挤占候选。",
                check="撤下一个高相似条目后保留旧向量，检查搜索与详情都不可见。",
                source="https://github.com/qdrant/qdrant/blob/59dc45d1027ff33546093a6448b28a53d719544b/README.md",
                version="59dc45d1027ff33546093a6448b28a53d719544b",
                license="Apache-2.0",
                observation="仓库说明向量点可附带 payload；具体过滤策略是本项目设计。",
                tags=["Qdrant", "向量", "检索", "过滤", "失效", "数据权限"],
                basis="reference",
            ),
        ),
    ]
