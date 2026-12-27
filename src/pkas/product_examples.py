"""Read-only scenarios derived from reproducible product tests, not personal history."""
from pkas.practices import Practice


def product_examples() -> dict[str, Practice]:
    return {
        "copies": Practice(
            project="知域",
            title="同一份报价单出现在两个目录",
            problem="采购和项目组各存了一份报价单，搜索时却只看见一份正文。",
            method="核对原件内容与来源别名。内容相同就共用正文，保留每条来源路径；价格改过的版本另行核对。",
            benefit="避免两份副本被当成两条独立证据。",
            boundary="文件同名不代表内容相同，也不能据此删除副本。",
            check="复制同一份说明后接入两份，检查来源、路径别名和原件是否都在。",
            observation="两份同内容的 Markdown 产生一条来源和一条指回它的别名，两个原件均保留。",
            source=(
                "tests/test_intake.py::"
                "test_duplicate_content_keeps_each_original_path_as_provenance_alias"
            ),
            tags=["重复文件", "去重", "来源别名", "报价单"],
            version="0.1.42",
            basis="experiment",
            privacy="private",
        ),
        "changed": Practice(
            project="知域",
            title="预览后有人改了交付清单",
            problem="预览时确认的是旧版，点击执行前同事把日期改了。",
            method="停止处理变动的文件，重新预览、核对内容和范围，再确认这一批。",
            benefit="避免把未核对的新版当成已确认的旧版。",
            boundary="批次有警告不等于所有文件都失败。先查看出错项。",
            check="在预览与执行之间改写测试文件并改变长度。检查该项报错，来源表没有新增记录。",
            observation="单文件计划返回 warning，变动项为 error，来源数为零。",
            source=(
                "tests/test_intake.py::"
                "test_file_changed_since_preview"
            ),
            tags=["预览", "文件变更", "交付清单"],
            version="0.1.42",
            basis="experiment",
            privacy="private",
        ),
        "pdf": Practice(
            project="知域",
            title="合同首页可搜但附页没有文字",
            problem="能查到合同编号，却找不到附页上的签字说明。",
            method="先核对命中页和文本块。对文字稀少的页面单独查看原件，需要识别时先核实授权和处理位置。",
            benefit="把真正缺失的页面缩小到可人工核对的范围。",
            boundary="空白页也可能触发提示。低文字量不能证明有签字，更不能证明已识别。",
            check="用首张有文字、次张为空的两页 PDF，核对第一页定位与第二页质量提示。",
            observation="本地解析保留第一页的 page:1/block 定位，第二页列入需检查的页面。",
            source=(
                "tests/test_document_extraction.py::"
                "test_pdf_records_low_text_pages_and_keeps_native_provenance"
            ),
            tags=["合同", "PDF", "附页", "低文字量"],
            version="0.1.42",
            basis="experiment",
            privacy="private",
        ),
        "claim": Practice(
            project="知域",
            title="周报把未完成写成了已完成",
            problem="两份项目周报都出现“完成”二字，汇报只关注其中一个项目。",
            method="按项目限定对象，取完整原句和引文编号回查。若核验拒绝，撤下结论并打开原文。",
            benefit="防止漏掉否定词或把其他项目的进度算进来。",
            boundary="逐字通过仍要看日期；旧周报不能证明今天的状态。",
            check="对同一编号分别提交完整原句、反转表述、截短句、另一项目的状态，再加一条无出处的断言。",
            observation="测试只接受“Atlas 状态：未完成。”，其余四条均被拒绝。",
            source=(
                "tests/test_evidence_guard.py::"
                "test_original_and_after_generation_filter"
            ),
            tags=["周报", "项目进度", "否定词", "证据"],
            version="0.1.42",
            basis="experiment",
            privacy="private",
        ),
        "tech": Practice(
            project="知域",
            title="技术选型会上提过但没有采用",
            problem="准备写项目经历，需要区分计划、否决和实际决定。",
            method="先按技术名找文档，再读含主语和动作的完整句子。要写已上线，还要核对部署记录。",
            benefit="把备选方案与正式决策分开。",
            boundary="依赖声明只说明工程引用过它，不能证明某功能在生产环境中运行。",
            check="分别输入“改为 SQLite”“计划采用 SQLite？”和“未采用 SQLite”，核对关系类型。",
            observation="相应类型为决定、提议和排除；“没有决定采用”没有被判为决定。",
            source=(
                "tests/test_project_links.py::"
                "test_ambiguous_technical_language"
            ),
            tags=["技术选型", "采纳", "依赖", "决策"],
            version="0.1.42",
            basis="experiment",
            privacy="private",
        ),
        "desktop": Practice(
            project="知域",
            title="桌面端找不到助手能查到的决策",
            problem="同一句项目决策，在助手里有出处，在桌面端却是空白。",
            method="先比版本、数据目录、领域和问题。两边若只差本地盘符的长路径写法，按同一格式比较；保留不同库的隔离。",
            benefit="不用重建全库就能排除路径差异。",
            boundary="不要用文件名判断两个数据库相同，也不要绕过目录限制。",
            check="用同一测试库的两种 Windows 路径查询，再换到另一个目录中的同名库。",
            observation="同库返回相同决策；换库时项目关联为空，文档图谱返回 different_store。",
            source=(
                "tests/test_project_links.py::"
                "test_desktop_and_mcp_share_only_the_same_facts"
            ),
            tags=["Windows", "长路径", "图谱", "MCP"],
            version="0.1.42",
            basis="experiment",
            privacy="private",
        ),
        "queue": Practice(
            project="知域",
            title="向量服务中断后仍有任务未完成",
            problem="文档能按关键词搜到，改用相近说法却没有结果。",
            method="查向量任务的待处理数、尝试次数和错误码。服务恢复后核对任务是否完成，再用同义表达复查原文。",
            benefit="区分向量任务未完成与正文没有入库。",
            boundary="回到待处理只说明任务没有丢失，不能据此宣布向量已补齐。",
            check="在测试环境让向量服务报错一次，检查任务回到待处理且保留错误码。",
            observation="处理结果为警告，处理中为零，待处理至少一项，失败任务的尝试次数为一。",
            source=(
                "tests/test_index_outbox.py::"
                "test_vector_failure_requeues_claimed_events_without_losing_them"
            ),
            tags=["向量失败", "重试", "队列"],
            version="0.1.42",
            basis="experiment",
            privacy="private",
        ),
        "chat": Practice(
            project="知域",
            title="更换微信导出工具后同一天重复导入",
            problem="旧导出和新批次覆盖同一段时间，还夹着两批新消息。",
            method="用已授权的同一会话核对交叠时间窗，分开看新增与重复数，并检查下一轮起点。",
            benefit="在导出来源切换时发现漏读批次或重复入库。",
            boundary="该用例验证两种工具的表格导出，不代表任意 JSON、图片或跨账号记录都能合并。",
            check="先读一条旧消息，再提交一条重复和两条新增。再次运行时检查没有把旧批次算作新导出。",
            observation="第二轮新增两条，识别一条重复；没有更新时返回等待导出。",
            source=(
                "tests/test_weport_inbox.py::"
                "test_old_and_new_same_message_deduplicate_and_all_batches_are_imported"
            ),
            tags=["微信", "导出", "重复", "去重", "消息"],
            version="0.1.42",
            basis="experiment",
            privacy="private",
        ),
        "review": Practice(
            project="知域",
            title="只认可版式不认可整份模板",
            problem="一份模板的表头值得保留，正文措辞还要改。",
            method="收录后选择部分认可，写明只认可表头布局。换版本后重新确认适用范围。",
            benefit="避免局部意见变成长期通用偏好。",
            boundary="没有填写范围就不能保存部分认可。实验通过也不等于用户认可。",
            check="先试空范围，再写明范围。用旧修订号再次提交，最后换到新版。",
            observation="空范围和过期提交都被拒绝；新版本回到未评价。",
            source=(
                "tests/test_practice_context.py::"
                "test_opinion_is_explicit_atomic_and_version_bound"
            ),
            tags=["部分认可", "审核", "版本", "模板"],
            version="0.1.42",
            basis="experiment",
            privacy="private",
        ),
        "restore": Practice(
            project="知域",
            title="恢复失败后又提示清理目录无权限",
            problem="恢复包缺少原件，临时目录清理时又报了权限错误。",
            method="保留第一次校验失败的报告，另记清理错误。在隔离目录重新演练，并单独检查原件是否可用。",
            benefit="避免只处理文件占用，漏掉备份内容不完整的问题。",
            boundary="演练未通过时保留原库和原备份。能够打开数据库也不能替代原件核对。",
            check="在测试包中制造缺失引用，模拟清理被拒绝，检查报错是否同时保留两个原因。",
            observation="主错误仍显示缺少一份原件，清理失败作为附注保留。",
            source=(
                "tests/test_backup_manager.py::"
                "test_cleanup_failure_keeps_the_original_restore_error"
            ),
            tags=["恢复演练", "备份", "清理失败"],
            version="0.1.42",
            basis="experiment",
            privacy="private",
        ),
    }
