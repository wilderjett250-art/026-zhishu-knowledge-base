# Weport 1.3.3：文件传输助手的跨来源验证

这是源码工具，不随桌面安装包分发。它只验证一件事：同一天用 Weport 手动导出的
本人文字消息，能否通过受限 MCP 再次读到，并且只入库一次。不会登记计划任务、
启动 Weport、改授权、访问微信数据库、启用 HTTP API 或替换正式同步来源。

## Windows 本机操作

1. 先按[原生导出说明](scheduled-sync.md)在独立测试目录登记文件传输助手，
   再导出今天的一小段纯文本作为对照。指定完整列，不带媒体，保留同目录的清单和流水。
   准备一个只允许本人访问的空临时目录。使用已安装本仓库及锁定依赖的 Python 环境。
2. 保持已连接的 Weport 运行。仅在已有 MCP 监听于本机 5032 端口时测试。
   命令中的三个路径都要用绝对路径；先带上预检参数：

   ```powershell
   & .\.venv\Scripts\python.exe -I -B .\tools\weport_filehelper_pilot.py `
     --state '<隔离数据目录>\config\weflow-daily-import.json' `
     --scratch '<私有临时目录>' --exe '<对应程序目录>\Weport.exe' --preflight
   ```

3. 预检的 `authorization_required` 表示进程路径、监听地址、未授权请求返回 401、
   当日工作簿和发送者均通过检查，不代表取数成功。请确认程序来源可信；路径校验不是签名校验。
4. 在 Weport **设置 → 接口 → 外部客户端数据范围 → 添加客户端授权**，
   开始和结束日期都选今天（东八区），会话只选文件传输助手。勿使用管理员令牌。
   去掉预检参数重新运行，在本机隐藏输入提示处粘贴新生成的受限令牌。
   不要将其写在命令行、文件、聊天或截图中。验证完可在 Weport 撤销该客户端授权。

## 如何看结果

- `isolated_match`：在新建的临时 SQLite 里，先导入 XLSX，再导入 MCP 文字并重放；
  `overlap` 必须等于 `xlsx`，`new` 是多出的消息数，`replay_new` 必须为 0，
  所有入库行都标为 restricted。临时库和快照随正常退出删除；异常断电后需检查临时目录。
- `restricted_grant_required`、`filehelper_only` 或 `account_or_date_mismatch`：
  核对授权类型、唯一会话、日期和账号。`need_today_reference` 表示需要当日对照。
- `reference_not_recalled`：没有读到对照行，不能认作没有新消息。
  分页不全、授权变化、同一秒内同一正文重复导致无法判断身份时也会停止。

MCP 提供的是限定会话和日期的消息页，未必只含文字。工具不请求媒体文件，
收到的非文本行直接跳过；只保存本人纯文字的规范字段，不复制整页。
工具最多读取 20 页，每页 50 行。日期范围固定，令牌不保存，不是滚动授权；
通过本试验也不代表真实零点调度、跨天补导或其他会话通过验证。

接口依据：[受限工具](https://github.com/Panther114/Weport/blob/v1.3.3/electron/services/mcpService.ts)、
[授权页面](https://github.com/Panther114/Weport/blob/v1.3.3/src/components/settings/DataAccessSettings.tsx)。
