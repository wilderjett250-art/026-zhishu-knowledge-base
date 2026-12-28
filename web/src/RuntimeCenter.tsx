import { useCallback, useEffect, useMemo, useState } from "react";
import { api, post } from "./api";
import { formatSyncDuration, syncTimingStages } from "./sync-timing";
import "./runtime-center.css";
import SearchMonitor from "./SearchMonitor";

type Service = { id: string; name: string; status: string; owned: boolean; controllable: boolean; detail: string };
type Operation = { channel: string; operation: string; calls: number; failures: number; warnings: number; average_ms: number };
type FailureDetail = { channel: string; operation: string; reason: string; calls: number; last_seen_at: string | null };
type RunReceipt = { recorded_at: string; status: string; counts: Record<string, number>; issues: { code: string; count: number; action: string; root_id?: string; stage?: string; error_type?: string }[] };
type ThreadJournal = {
  enabled: boolean; running: boolean; interval_days: number; last_status: string;
  last_completed_at: string | null; last_result: { summaries_written?: number; pending_files?: number; completed_files?: number } | null;
};
type State = {
  services: Service[];
  usage: {
    days: number; calls: number | null; success_rate: number | null; operations: Operation[];
    failure_count?: number; warning_count?: number; unexplained_failures?: number; failure_details?: FailureDetail[]; failure_detail_coverage?: string; coverage: string;
  };
  queues: Record<string, Record<string, number>>;
  thread_journal: ThreadJournal;
  sync_diagnostics?: Record<string, { latest: RunReceipt | null; recent_issues: RunReceipt[] }>;
  sync_root_names?: Record<string, string>;
};
type BriefState = Pick<State, "services" | "thread_journal" | "sync_diagnostics">;
type StorageUsage = {
  free_bytes: number; total_bytes: number; space_level: "ok" | "warning" | "critical";
  incomplete: boolean; cleanup_policy: string;
  categories: { id: string; label: string; bytes: number; files: number; scan_errors: number }[];
};
type ConnectionState = "checking" | "connected" | "offline";
type CachedState = { savedAt: number; data: State };

const RUNTIME_CACHE_KEY = "pkas.runtime.overview.v2";
const RUNTIME_CACHE_MAX_AGE_MS = 12 * 60 * 60 * 1000;
const serviceLabels: Record<string, string> = { running: "可用", starting: "正在启动", stopping: "正在停止", stopped: "已关闭", external: "可用", not_managed: "未开启", failed: "需要检查" };
const queueLabels: Record<string, string> = { pending: "等待处理", processing: "处理中", completed: "历史完成", failed: "失败", skipped: "无需处理" };
const apiOperationLabels: Record<string, string> = {
  "/api/capabilities/overview": "功能总览读取",
  "/api/capabilities/profiles": "功能方案读取",
  "/api/capabilities/clients/config": "客户端配置读取",
};
const mcpOperationLabels: Record<string, string> = {
  search_knowledge: "知识库检索",
  prepare_task_context: "任务知识包",
  read_document: "文档回读", search_solutions: "方案检索", search_experience: "经验检索",
  search_source_catalog: "目录检索", search_ui_assets: "素材检索", search_customer_messages: "微信检索",
  list_sync_roots: "同步范围", scan_sync_root: "资料源扫描", locate_local_files: "本机文件定位",
  get_solution_detail: "方案详情", propose_experience: "经验待审", propose_solution: "方案待审",
  list_weflow_customers: "微信会话列表", get_customer_timeline: "会话时间线",
  get_knowledge_status: "知识库状态读取",
  list_sources: "资料来源读取",
};

function operationLabel(channel: string, operation: string) {
  if (channel === "mcp") return mcpOperationLabels[operation] ?? operation;
  if (apiOperationLabels[operation]) return apiOperationLabels[operation];
  if (operation.includes("/mcp/") && operation.endsWith("/probe")) return "MCP 连通性检查";
  if (operation.startsWith("/api/capabilities/")) return "功能管理操作";
  if (operation.startsWith("/api/weflow/")) return "微信导入管理操作";
  return "本机功能调用";
}

function channelLabel(channel: string) {
  return channel === "mcp" ? "知识库 MCP" : channel === "api" ? "桌面应用" : "本机服务";
}

function formatRecordedTime(value: string | null) {
  if (!value) return "时间未记录";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "时间未记录" : date.toLocaleString();
}

function formatGiB(bytes: number) {
  return `${(bytes / (1024 ** 3)).toFixed(2)} GiB`;
}

function syncRunLabel(run: RunReceipt | null | undefined) {
  if (!run) return "未运行";
  const selected = run.counts.selected_roots;
  const disabled = run.counts.disabled_roots ?? 0;
  if (selected === 0) return "无资料源";
  if (selected > 0 && disabled === selected) return "未启用";
  if (run.status === "failed") return "未完成";
  if (disabled > 0 || run.status === "warning") return "部分完成";
  return run.status === "completed" ? "完成" : "未完成";
}

function scheduledRunLabel(run: RunReceipt | null | undefined) {
  if (!run) return "未运行";
  if (run.counts.full_sync_due && !run.counts.weflow_enabled &&
      run.counts.selected_roots === run.counts.disabled_roots) return "无任务";
  if (run.status === "completed" ||
      (run.status === "deferred" && (run.counts.weflow_imported_messages ?? 0) > 0)) return "完成";
  return run.status === "deferred" ? "本轮无需刷新" : "需检查";
}

function weflowRunLabel(run: RunReceipt | null | undefined) {
  if (!run) return "未运行";
  if (run.issues.some(item => item.code.startsWith("weflow_") || item.code.startsWith("weport_") || item.code.startsWith("worker_") || item.code.startsWith("sync_"))) return "需检查";
  if (!run.counts.weflow_enabled) return "未启用";
  if (run.counts.weflow_export_failed || run.counts.weflow_failed_sessions || run.counts.weflow_import_failed) return "需检查";
  if (run.counts.weflow_imported_messages) return `新增 ${run.counts.weflow_imported_messages} 条`;
  if (run.counts.weflow_export_skipped) return "导出跳过";
  return "无新增入库";
}

function total(states: Record<string, number> | undefined, names: string[]) {
  return names.reduce((sum, name) => sum + (states?.[name] ?? 0), 0);
}

function readCachedState(): CachedState | null {
  try {
    const raw = window.sessionStorage.getItem(RUNTIME_CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as CachedState;
    if (!parsed?.data || !Number.isFinite(parsed.savedAt) || Date.now() - parsed.savedAt > RUNTIME_CACHE_MAX_AGE_MS) return null;
    return parsed;
  } catch {
    return null;
  }
}

function writeCachedState(data: State) {
  try {
    window.sessionStorage.setItem(RUNTIME_CACHE_KEY, JSON.stringify({ savedAt: Date.now(), data }));
  } catch {
    // Cache is only a responsiveness enhancement. A blocked storage policy must not block the page.
  }
}

function requestSignal(signal: AbortSignal | undefined, milliseconds: number) {
  const timeout = AbortSignal.timeout(milliseconds);
  return signal ? AbortSignal.any([signal, timeout]) : timeout;
}

export default function RuntimeCenter() {
  const initialCache = useMemo(readCachedState, []);
  const [data, setData] = useState<State | null>(initialCache?.data ?? null);
  const [brief, setBrief] = useState<BriefState | null>(null);
  const [connection, setConnection] = useState<ConnectionState>("checking");
  const [connectionError, setConnectionError] = useState("");
  const [detailError, setDetailError] = useState("");
  const [detailsLoading, setDetailsLoading] = useState(true);
  const [storageUsage, setStorageUsage] = useState<StorageUsage | null>(null);
  const [storageError, setStorageError] = useState("");
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState<{ id: string; action: string } | null>(null);

  const load = useCallback(async (signal?: AbortSignal) => {
    setConnection("checking");
    setConnectionError("");
    setDetailError("");
    setDetailsLoading(true);
    setStorageError("");
    setStorageUsage(null);

    // Start both calls together. The small endpoint gives an immediate usable state;
    // the historical queue query is intentionally allowed to finish later.
    const briefRequest = api<BriefState>("/api/runtime/brief", { signal: requestSignal(signal, 3000) });
    const overviewRequest = api<State>("/api/runtime/overview", { signal: requestSignal(signal, 120000) });
    void api<StorageUsage>("/api/runtime/storage/usage", { signal: requestSignal(signal, 25000) })
      .then(result => { if (!signal?.aborted) setStorageUsage(result.data); })
      .catch(exception => { if (!signal?.aborted) setStorageError(exception instanceof Error ? exception.message : "占用统计暂不可用"); });

    try {
      const result = await briefRequest;
      if (!signal?.aborted) {
        setBrief(result.data);
        setConnection("connected");
      }
    } catch (exception) {
      if (!signal?.aborted) {
        setConnection("offline");
        setConnectionError(exception instanceof Error ? exception.message : "无法连接本机知识服务");
      }
    }

    try {
      const result = await overviewRequest;
      if (!signal?.aborted) {
        setData(result.data);
        setBrief(result.data);
        setConnection("connected");
        setConnectionError("");
        writeCachedState(result.data);
      }
    } catch (exception) {
      if (!signal?.aborted) {
        setDetailError(exception instanceof Error ? exception.message : "资料处理详情暂时无法读取");
      }
    } finally {
      if (!signal?.aborted) setDetailsLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const serviceState = brief ?? data;
  const services = useMemo(
    () => Object.fromEntries((serviceState?.services ?? []).map((service) => [service.id, service])),
    [serviceState],
  );
  const semanticReady = ["running", "external"].includes(services.qdrant?.status);
  const indexRunning = ["running", "starting", "stopping"].includes(services.indexer?.status);
  const vectorQueue = data?.queues.index_outbox_actionable;
  const queueUnknown = !vectorQueue || Boolean(detailError);
  const backgroundQueue = data?.queues.index_outbox_background;
  const waiting = total(vectorQueue, ["pending", "processing"]);
  const failed = total(vectorQueue, ["failed"]);
  const backgroundPending = total(backgroundQueue, ["pending", "processing", "failed"]);
  const usageFailureCount = data?.usage.failure_count ?? data?.usage.operations.reduce((sum, item) => sum + item.failures, 0) ?? 0;
  const warningCount = data?.usage.warning_count ?? data?.usage.operations.reduce((sum,item) => sum + item.warnings, 0) ?? 0;
  const usageFailureDetails = data?.usage.failure_details ?? [];
  const latestSync = serviceState?.sync_diagnostics?.sync?.latest;
  const latestScheduled = serviceState?.sync_diagnostics?.["scheduled-sync"]?.latest;
  const continuity = serviceState?.sync_diagnostics?.continuity?.latest;
  const overdue = continuity && (Date.now() - Date.parse(continuity.recorded_at) > 40 * 60000);
  const syncTimings = syncTimingStages(latestScheduled?.counts);
  const recentSyncIssues = [
    ...(serviceState?.sync_diagnostics?.sync?.recent_issues ?? []),
    ...(serviceState?.sync_diagnostics?.["scheduled-sync"]?.recent_issues ?? []),
    ...(serviceState?.sync_diagnostics?.continuity?.recent_issues ?? []),
  ].flatMap(run => run.issues.map(item => ({ ...item, recorded_at: run.recorded_at })))
    .sort((a, b) => b.recorded_at.localeCompare(a.recorded_at)).slice(0, 8);
  const threadJournal = serviceState?.thread_journal;
  const systemState = connection === "offline" ? "本机服务需要检查" : connection === "connected" ? (detailsLoading ? "本机服务已连接" : "知识库状态已更新") : "正在连接本机服务";
  const systemDescription = connection === "offline"
    ? "没有改动资料或后台进程。请检查本机知识服务后再重试。"
    : connection === "connected" && detailsLoading
      ? "基础服务已连接；资料处理进度和历史统计正在后台读取。"
      : semanticReady
        ? "全文检索与语义检索均已就绪。"
        : "全文检索可用；需要按相近含义搜索时，再开启语义搜索。";

  async function act() {
    if (!confirm) return;
    setBusy(true);
    try {
      await post(`/api/runtime/services/${confirm.id}`, { action: confirm.action, confirmed: true, confirm_cloud: confirm.id === "indexer" });
      setConfirm(null);
      await load();
    } catch (exception) {
      setDetailError(exception instanceof Error ? exception.message : "操作失败");
    } finally {
      setBusy(false);
    }
  }

  async function refreshJournal() {
    setBusy(true);
    try {
      await post("/api/thread-journal/refresh", {});
      await load();
    } catch (exception) {
      setDetailError(exception instanceof Error ? exception.message : "会话整理检查失败");
    } finally {
      setBusy(false);
    }
  }

  return <div className="runtime-center">
    <section className={`runtime-hero ${connection === "offline" ? "warning" : "ready"}`}>
      <div className="runtime-hero-copy">
        <small>本机服务</small>
        <h2>{systemState}</h2>
        <p>{systemDescription}</p>
        <span className={`runtime-state-chip ${connection}`}><i />{connection === "connected" ? "服务已响应" : connection === "offline" ? "需要检查" : "连接中"}</span>
      </div>
      <button className="quiet-button" disabled={busy} onClick={() => void load()}>刷新状态</button>
    </section>

    <SearchMonitor />
    {connectionError && <p className="runtime-error" role="alert">{connectionError}</p>}
    {detailError && <p className="runtime-detail-warning" role="status">{detailError}；基础服务状态仍可使用。</p>}

    {!serviceState && connection !== "offline" && <section className="runtime-connect-panel" role="status"><i /><div><strong>正在连接本机知识服务</strong><span>不会扫描资料、导入聊天或启动语义处理。</span></div></section>}

    {serviceState && <>
      <section className="runtime-actions" aria-label="常用运行操作">
        <article className={`runtime-action ${connection === "connected" ? "ready" : "optional"}`}><span>01</span><div><small>基础服务</small><h3>{connection === "connected" ? "已连接" : "等待连接"}</h3><p>{connection === "connected" ? "本机知识服务已经响应；详细状态会在下方自动更新。" : "服务没有连接前，不会尝试启动资料处理任务。"}</p></div><b>{connection === "connected" ? "正常" : "等待中"}</b></article>
        <article className={`runtime-action ${semanticReady ? "ready" : "optional"}`}><span>02</span><div><small>语义搜索</small><h3>{semanticReady ? "已开启" : "按需要开启"}</h3><p>{semanticReady ? "可以查找意思相近、措辞不同的资料。" : "普通关键词搜索不受影响；复杂问题再开启即可。"}</p></div>{services.qdrant?.controllable ? <button disabled={busy} onClick={() => setConfirm({ id: "qdrant", action: services.qdrant.owned ? "stop" : "start" })}>{services.qdrant.owned ? "关闭" : "开启"}</button> : <b>{serviceLabels[services.qdrant?.status] ?? "读取中"}</b>}</article>
        <article className={`runtime-action ${queueUnknown || waiting || failed ? "attention" : "ready"}`}><span>03</span><div><small>资料语义处理</small><h3>{queueUnknown ? (detailsLoading ? "正在读取处理进度" : "队列状态未知") : waiting ? `${waiting} 项等待处理` : failed ? `${failed} 项需要检查` : "当前没有待处理资料"}</h3><p>{queueUnknown ? (detailsLoading ? "统计与队列在后台加载，不影响服务连接。" : "请刷新状态重试；同步回执单独显示。") : waiting ? "只处理已确认进入正式资料库的内容；可能调用 Embedding API。" : backgroundPending ? `正式资料已完成。另有 ${backgroundPending} 项历史或隔离事件仅保留在技术详情。` : "只有新资料进入正式向量队列时才需要操作。"}</p></div>{!queueUnknown && waiting > 0 && !indexRunning ? <button disabled={busy || !semanticReady} title={!semanticReady ? "请先开启语义搜索" : ""} onClick={() => setConfirm({ id: "indexer", action: "start" })}>开始处理</button> : indexRunning ? <button disabled={busy} onClick={() => setConfirm({ id: "indexer", action: "stop" })}>停止</button> : <b>{queueUnknown ? (detailsLoading ? "加载中" : "待核对") : "无需操作"}</b>}</article>
        <article className={`runtime-action ${threadJournal?.last_status === "failed" ? "attention" : "ready"}`}><span>04</span><div><small>会话整理</small><h3>{threadJournal?.running ? "正在后台检查" : threadJournal?.last_result?.pending_files ? `首次整理还剩 ${threadJournal.last_result.pending_files} 个` : threadJournal?.last_completed_at ? "本轮已完成" : "等待首次检查"}</h3><p>{threadJournal?.last_completed_at ? `最近检查 ${new Date(threadJournal.last_completed_at).toLocaleString()}；每 ${threadJournal.interval_days || 7} 天只复查有变化的会话文件。` : "首次登记会话状态；以后只处理新增或改动的会话文件。"}</p></div><button disabled={busy || Boolean(threadJournal?.running)} onClick={() => void refreshJournal()}>检查更新</button></article>
      </section>

      {detailsLoading && !data && <div className="runtime-detail-loading" role="status"><i />正在读取资料处理统计与历史任务…</div>}

      {serviceState && <>
        <section className="runtime-usage runtime-storage" aria-label="知识库磁盘占用">
          <header><div><small>本机空间</small><h2>资料库与恢复点占用</h2></div><p>只读统计；不会自动清理恢复点，也不读取资料内容。</p></header>
          {storageUsage ? <>
            <div className="runtime-metrics"><article className={storageUsage.space_level !== "ok" ? "attention" : ""}><strong>{formatGiB(storageUsage.free_bytes)}</strong><span>所在磁盘剩余空间</span></article><article><strong>{formatGiB(storageUsage.categories.filter(item => item.id.endsWith("recovery")).reduce((sum, item) => sum + item.bytes, 0))}</strong><span>旧恢复点</span></article><article><strong>{formatGiB(storageUsage.categories.find(item => item.id === "historical_backups")?.bytes ?? 0)}</strong><span>历史备份</span></article><article><strong>{formatGiB(storageUsage.categories.find(item => item.id === "weflow_copies")?.bytes ?? 0)}</strong><span>微信原文快照</span></article></div>
            {storageUsage.space_level !== "ok" && <p className="runtime-storage-warning" role="status">{storageUsage.space_level === "critical" ? "磁盘空间紧张：请先核实并迁移旧恢复点，避免资料同步写满磁盘。" : "磁盘空间偏低：建议检查旧恢复点和历史备份。"}</p>}
            <details><summary>查看分类占用与文件数</summary><table><thead><tr><th>用途</th><th>文件数</th><th>占用</th></tr></thead><tbody>{storageUsage.categories.map(item => <tr key={item.id}><td>{item.label}{item.scan_errors ? "（部分文件无法统计）" : ""}</td><td>{item.files.toLocaleString()}</td><td>{formatGiB(item.bytes)}</td></tr>)}</tbody></table><p className="runtime-footnote">{storageUsage.cleanup_policy}{storageUsage.incomplete ? " 部分目录统计不完整。" : ""}以上仅涵盖列出的知域数据目录；其它盘上的受管导出副本和恢复点不在这里，并非整盘占用。</p></details>
          </> : <p className="runtime-footnote">{storageError ? `占用统计失败：${storageError}` : "正在统计本应用管理的目录…"}</p>}
        </section>
        <section className="runtime-usage" aria-label="资料同步与故障摘要">
          <header><div><small>自动任务与资料源</small><h2>同步与恢复</h2></div>
            <p>{continuity ? `上次检查：${formatRecordedTime(continuity.recorded_at)}` : "尚无自动恢复检查记录"}</p></header>
          {continuity && <>
            <div className="runtime-metrics">
              <article><strong>{overdue ? "检查已过期" : continuity.status === "completed" ? "正常" : continuity.status === "deferred" ? "等待本轮完成" : "需检查"}</strong><span>自动恢复</span></article>
              <article><strong>{continuity.counts.weport_ready ? "已连接" : "需检查"}</strong><span>Weport 本机接口</span></article>
              <article><strong>{continuity.counts.qdrant_ready ? continuity.counts.doc_vectors.toLocaleString() : "需检查"}</strong><span>文档向量</span></article>
              <article><strong>{continuity.counts.chat_vectors?.toLocaleString() ?? "待核对"}</strong><span>近期聊天向量 · 本机</span></article>
            </div>
            <p className="runtime-footnote">MCP 配置：{continuity.counts.mcp_enabled ? "已启用" : "需检查"} · 最近成功同步：{continuity.counts.last_sync ? new Date(continuity.counts.last_sync).toLocaleString() : "暂无记录"}</p>
            {continuity.issues.map(item => <p className="runtime-storage-warning" role="status" key={item.code}>{item.action}</p>)}
          </>}
          {latestScheduled?.counts.weflow_duplicates != null && <p className="runtime-footnote">本轮检查 {latestScheduled.counts.weflow_candidate_sessions} 个会话 · 新增 {latestScheduled.counts.weflow_imported_messages} 条 · 跳过重复 {latestScheduled.counts.weflow_duplicates} 条</p>}
          <div className="runtime-metrics"><article><strong>{syncRunLabel(latestSync)}</strong><span>资料源同步</span></article><article><strong>{scheduledRunLabel(latestScheduled)}</strong><span>定时任务</span></article><article><strong>{weflowRunLabel(latestScheduled)}</strong><span>微信聊天</span></article></div>
          {latestScheduled && <div className="runtime-sync-timing" aria-label="同步阶段耗时">
            <h3>本轮处理用时</h3>
            {syncTimings.length ? <>
              <div className="runtime-metrics">{syncTimings.map(stage => <article key={stage.id}><strong>{stage.value}</strong><span>{stage.label}</span></article>)}</div>
              <p className="runtime-footnote">后台处理：{formatSyncDuration(latestScheduled.counts.worker_total_ms)}。包含准备、聊天入库及资料刷新，不含前面的导出等待；这几项不要相加。</p>
            </> : <p className="runtime-footnote">这条旧回执没有记录分阶段耗时；升级后下一轮同步会显示，不推算历史用时。</p>}
          </div>}
          {!!latestScheduled?.counts.reused_roots && <p className="runtime-footnote">本轮复用 {latestScheduled.counts.reused_roots} 个已完成目录，仅重试未完成或已变更的范围。</p>}
          <p className="runtime-footnote">资料源最近回执：{formatRecordedTime(latestSync?.recorded_at ?? null)}；定时任务最近回执：{formatRecordedTime(latestScheduled?.recorded_at ?? null)}。成功回执不代表新增文件都完成 AI 分类。</p>
          {recentSyncIssues.length > 0 && <details><summary>查看同步异常与处理建议</summary><div className="runtime-failure-list">{recentSyncIssues.map((item, index) => <article key={`${item.recorded_at}:${index}`}><div><strong>{item.root_id ? (data?.sync_root_names?.[item.root_id] ?? "本机资料源") : (item.stage ?? "后台增量处理")}</strong><span>{formatRecordedTime(item.recorded_at)} · {item.code}{item.error_type ? ` · ${item.error_type}` : ""}</span></div><p>{item.action}</p><b>{item.count} 项</b></article>)}</div></details>}
        </section>
      </>}
      {data && <>
        <section className="runtime-usage">
          <header><div><small>最近 {data.usage.days ?? 7} 天</small><h2>使用情况</h2></div><p>这里只表示系统调用是否成功，不代表回答一定准确。</p></header>
          <div className="runtime-metrics">
            <article><strong>{data.usage.calls ?? "—"}</strong><span>已观测调用</span></article>
            <article><strong>{data.usage.success_rate === null ? "—" : `${(data.usage.success_rate * 100).toFixed(1)}%`}</strong><span>无告警成功率</span></article>
            <article className={warningCount ? "attention" : ""}><strong>{data.usage.calls == null ? "—" : warningCount}</strong><span>告警</span></article>
            <article className={usageFailureCount ? "attention" : ""}><strong>{data.usage.calls == null ? "—" : usageFailureCount}</strong><span>失败</span></article>
          </div>
          {usageFailureCount > 0 && <section className="runtime-failure-summary" aria-label="最近失败原因">
            <header><div><small>失败说明</small><h3>失败原因 · {usageFailureCount} 次</h3>
              <p>只记录失败类别，不保存请求或异常原文。</p></div>
              <span>{data.usage.unexplained_failures ? `${data.usage.unexplained_failures} 次缺少明细` : usageFailureDetails.length ? "已记录原因" : "历史记录"}</span>
            </header>
            {usageFailureDetails.length ? <div className="runtime-failure-list">{usageFailureDetails.slice(0, 5).map((item) => <article key={`${item.channel}:${item.operation}:${item.reason}`}><div><strong>{operationLabel(item.channel, item.operation)}</strong><span>{channelLabel(item.channel)} · 最近 {formatRecordedTime(item.last_seen_at)}</span></div><p>{item.reason}</p><b>{item.calls} 次</b></article>)}</div> : <div className="runtime-failure-legacy"><strong>这些是旧版汇总记录</strong><p>{data.usage.failure_detail_coverage ?? "旧记录尚未保存原因；新的失败会自动按安全类别归纳。"}</p></div>}
            <details><summary>查看完整失败明细</summary>{usageFailureDetails.length ? <table><thead><tr><th>功能</th><th>记录来源</th><th>原因</th><th>次数</th><th>最近一次</th></tr></thead><tbody>{usageFailureDetails.map((item) => <tr key={`${item.channel}:${item.operation}:${item.reason}:all`}><td>{operationLabel(item.channel, item.operation)}</td><td>{channelLabel(item.channel)}</td><td>{item.reason}</td><td>{item.calls}</td><td>{formatRecordedTime(item.last_seen_at)}</td></tr>)}</tbody></table> : <p>没有可追溯的历史原因；从本次升级后的新失败开始记录。</p>}</details>
          </section>}
          <details><summary>查看调用明细（{data.usage.operations.length} 项功能）</summary>{data.usage.operations.length ? <table><thead><tr><th>功能</th><th>次数</th><th>告警</th><th>失败</th><th>平均耗时</th></tr></thead><tbody>{data.usage.operations.map((item) => <tr key={item.channel + item.operation}><td>{operationLabel(item.channel, item.operation)}<small>{channelLabel(item.channel)}</small></td><td>{item.calls}</td><td>{item.warnings}</td><td>{item.failures}</td><td>{item.average_ms} ms</td></tr>)}</tbody></table> : <p>还没有可显示的使用记录。</p>}<p className="runtime-footnote">{data.usage.coverage}</p></details>
        </section>
        <details className="runtime-advanced"><summary>技术详情与历史任务</summary>
          <div className="runtime-service-list">{data.services.map((service) => <article key={service.id}><div><strong>{service.name}</strong><span>{serviceLabels[service.status] ?? service.status}</span></div><p>{service.detail}</p></article>)}</div>
          <div className="runtime-queue-list">{Object.entries(data.queues).map(([name, states]) => <article key={name}><strong>{({ index_outbox: "全部索引事件（诊断）", index_outbox_actionable: "正式资料待语义化", index_outbox_background: "历史/隔离事件", agent_jobs: "历史遗留任务（已停用）", workflow_runs: "历史工作流" } as Record<string, string>)[name] ?? name}</strong><p>{Object.entries(states).map(([status, count]) => `${queueLabels[status] ?? status} ${count}`).join(" · ") || "无记录"}</p></article>)}</div>
        </details>
      </>}
    </>}

    {confirm && <section className="runtime-confirm" role="dialog" aria-label="确认运行操作">
      <small>确认操作</small><h3>{confirm.id === "qdrant" ? (confirm.action === "start" ? "开启语义搜索？" : "关闭语义搜索？") : (confirm.action === "start" ? "处理待索引资料？" : "停止处理资料？")}</h3>
      <p>{confirm.id === "indexer" ? "只处理已经进入队列的资料，可能调用 Embedding API；不会同步微信，也不会触发历史兼容模块。" : "关闭后仍能按关键词搜索，但暂时不能按相近含义搜索。"}</p>
      <footer><button disabled={busy} onClick={() => setConfirm(null)}>取消</button><button className="primary" disabled={busy} onClick={() => void act()}>确认</button></footer>
    </section>}
  </div>;
}
