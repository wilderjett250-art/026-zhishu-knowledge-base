import { useEffect, useState } from "react";
import { api, post } from "./api";
import ProductExamples from "./ProductExamples";
import "./practices.css";

const base = "/api/practices";
const kinds = { experience: "开发经验", solution: "方案参考" };
const opinions = { unknown: "未评价", approved: "认可", partial: "部分认可", rejected: "不认可" };
type Feedback = { state: keyof typeof opinions; scope: string; revision: number };
const stages = { published: "已收录", candidate: "待审核", retired: "已停用", rejected: "未采用" };
const basis = { experiment: "实验记录", feedback: "用户反馈", reference: "资料参考", inference: "推断" };
const confidence = { high: "高", medium: "中", low: "低" };
type Entry = {
  feedback: Feedback;
  uid: string; title: string; project: string; basis: keyof typeof basis; tags: string[];
  problem: string; method: string; benefit: string; check: string; observation: string;
  boundary: string; reason?: string; source: string; version: string; license: string;
  privacy: string; previous?: string; confidence: keyof typeof confidence; stage: keyof typeof stages;
};
type Page = { rows: Entry[]; more: boolean };

function Opinion({ entry, saved }: { entry: Entry; saved: (feedback: Feedback) => void }) {
  const [state, setState] = useState(entry.feedback.state);
  const [scope, setScope] = useState(entry.feedback.scope);
  const [pending, setPending] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const partial = state === "partial";
  const text = partial ? scope.trim() : "";
  const unchanged = state === entry.feedback.state && text === entry.feedback.scope;
  return <form className="pd-opinion" onSubmit={async e => {
    e.preventDefault();
    if (pending || unchanged) return;
    setNotice(""); setError("");
    if (partial && !text) { setError("请写明认可的部分。"); return; }
    setPending(true);
    try {
      const { data } = await post<Feedback>(base + "/opinion/" + entry.uid, {
        state, scope: text, revision: entry.feedback.revision,
      });
      saved(data); setNotice(state === "unknown" ? "已撤销评价" : "评价已保存");
    } catch (err) { setError((err as Error).message); }
    finally { setPending(false); }
  }}>
    <strong>我的评价 · {opinions[entry.feedback.state]}</strong>
    <p>{entry.feedback.state === "partial" ? "仅认可：" + entry.feedback.scope
      : entry.feedback.state === "rejected" ? "不再作为跨项目参考。"
      : "只对当前版本生效。收录不代表认可，选“未评价”可撤销。"}</p>
    <div className="pd-line">
      <select aria-label="对当前版本的评价" name="opinion" value={state} disabled={pending}
        onChange={e => {setState(e.target.value as Feedback["state"]);setNotice("");setError("");}}>
        {Object.entries(opinions).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select>
      {partial && <input required pattern=".*\S.*" name="scope" autoComplete="off"
        aria-label="仅认可的部分" placeholder="例如：仅认可筛选布局…" maxLength={200}
        value={scope} disabled={pending} onChange={e => {setScope(e.target.value);setNotice("");setError("");}}/>}
      <button disabled={pending || unchanged}>{pending ? "保存中…" : state === "unknown" ? "撤销评价" : "保存评价"}</button>
      <span role="status">{notice}</span>
    </div>
    {error && <p role="alert">{error} 请刷新列表后重试。</p>}
  </form>;
}

export default function Practices({ refreshKey }: { refreshKey: number }) {
  const [examples, setExamples] = useState(false);
  const [filter, setFilter] = useState({ kind: "experience", stage: "published", q: "", restricted: false, offset: 0 });
  const [page, setPage] = useState<Page>();
  const [loaded, setLoaded] = useState(0);
  const [picked, setPicked] = useState("");
  const [entry, setEntry] = useState<Entry>();
  const [reason, setReason] = useState("");
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  function change(next: Partial<typeof filter>) {
    setPage(undefined); setPicked(""); setEntry(undefined); setReason("");
    setFilter(prev => ({ ...prev, offset: 0, ...next }));
  }
  useEffect(() => {
    let current = true;
    setError("");
    if (examples) return;
    post<Page>(base + "/search", filter).then(({ data }) => {
      if (!current) return;
      setPage(data); setPicked(data.rows[0]?.uid || ""); setEntry(undefined);
      setLoaded(n => n + 1);
    }).catch(e => { if (current) { setError(e.message); setPage(undefined); setEntry(undefined); } });
    return () => { current = false; };
  }, [filter, refreshKey, examples]);

  useEffect(() => {
    let current = true;
    setReason(""); setEntry(undefined);
    if (picked && !examples) {
      setError("");
      api<Entry>(base + "/" + picked + "?restricted=" + filter.restricted).then(({ data }) => {
        if (current) setEntry(data);
      }).catch(e => { if (current) setError(e.message); });
    }
    return () => { current = false; };
  }, [picked, filter.restricted, loaded, examples]);

  async function act(action: string) {
    setError(""); setMessage(""); setBusy(true);
    try {
      if (action === "install") {
        const { data } = await post<{ duplicate: boolean }[]>(base + "/references/install", {confirm: true});
        setMessage("新增 " + data.filter(r => !r.duplicate).length + " 条待审核参考。已有记录保持不变，请逐条审核后收录。");
        change({ kind: "solution", stage: "candidate", q: "" });
      } else if (action === "sync") {
        const { data } = await post<number>(base + "/vectors/sync", {});
        setMessage("已同步 " + data + " 条本地向量。受限记录未参与。");
      } else {
        await post(base + "/review/" + picked, { decision: action, reason: reason.trim() });
        setMessage("审核状态已更新。"); change({ offset: filter.offset });
      }
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  }

  return <div className="practice-desk">
    <div className="pd-line">
      {Object.entries(kinds).map(([id, label]) => <button key={id} aria-pressed={!examples && filter.kind === id}
        onClick={() => {setExamples(false); change({ kind: id, q: "" });}}>{label}</button>)}
      <button aria-pressed={examples} disabled={busy} onClick={() => setExamples(true)}>使用案例</button>
      {!examples && <>
      <select aria-label="审核状态" value={filter.stage} onChange={e => change({ stage: e.target.value })}>
        {Object.entries(stages).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
      </select>
      <form className="pd-line" key={filter.kind + filter.q} onSubmit={e => {
        e.preventDefault(); change({ q: String(new FormData(e.currentTarget).get("q") || "").trim() });
      }}>
        <input name="q" type="search" aria-label="关键词" placeholder="现象、技术或项目名" maxLength={500} defaultValue={filter.q}/>
        <button>搜索</button>
      </form>
      <label><input type="checkbox" checked={filter.restricted} onChange={e => change({ restricted: e.target.checked })}/> 包含受限</label>
      </>}
    </div>
    {examples ? <ProductExamples review={title => {
      change({kind: "experience", stage: "candidate", q: title, restricted: false});
      setExamples(false);
    }}/> : <>
    {error ? <p role="alert">{error} <button onClick={() => change({})}>刷新列表</button></p>
      : message && <p role="status">{message}</p>}
    <div className="pd-grid">
      <div className="pd-list">
        {page?.rows.map(r => <button key={r.uid} aria-pressed={picked === r.uid} onClick={() => setPicked(r.uid)}>
          <small>{basis[r.basis]} · {r.project} · {opinions[r.feedback.state]}</small><strong>{r.title}</strong>
        </button>)}
        {page && !page.rows.length && <p>没有符合条件的条目。可调整搜索词或切换审核状态。</p>}
        {!page && !error && <p>正在读取本机记录…</p>}
        {(filter.offset > 0 || page?.more) && <div className="pd-line">
          <button disabled={!filter.offset} onClick={() => change({ offset: filter.offset - 20 })}>上一页</button>
          <button disabled={!page?.more} onClick={() => change({ offset: filter.offset + 20 })}>下一页</button>
        </div>}
      </div>
      <article>{entry ? <>
        <small>{entry.project} · {basis[entry.basis]} · 依据可信度：{confidence[entry.confidence]} · {stages[entry.stage]}{entry.privacy === "restricted" && " · 受限"}</small>
        <h2>{entry.title}</h2>
        {entry.reason === "指定资料首次整理" && <p role="note">旧版批量收录，没有逐条人工审核记录。可在下方停用；保留或收录不代表认可。</p>}
        <p>{entry.problem}</p>
        <div className="pd-method"><strong>原记录中的做法</strong><p>{entry.method}</p></div>
        {entry.stage === "published" && <Opinion key={entry.uid} entry={entry} saved={feedback => {
          setEntry(current => current?.uid === entry.uid ? { ...current, feedback } : current);
          setPage(current => current && ({ ...current, rows: current.rows.map(r =>
            r.uid === entry.uid ? { ...r, feedback } : r) }));
        }}/>}
        <dl>{[["预期收益", entry.benefit], ["适用限制", entry.boundary], ["如何验证", entry.check],
          ["已有依据", entry.observation], ["来源", entry.source], ["版本", entry.version],
          ["许可", entry.license], ["标签", entry.tags.join(" · ")], ["审核记录", entry.reason === "指定资料首次整理" ? "" : entry.reason]]
          .map(([label, value]) => value && <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
        {(entry.stage === "candidate" || entry.stage === "published") && <details>
          <summary>{entry.stage === "published" ? "停用此条目" : entry.previous ? "审核修订 · 收录后将替换当前版本" : "审核条目"}</summary>
          <input aria-label="审核理由" placeholder="填写审核理由，勿填敏感信息" value={reason} onChange={e => setReason(e.target.value)} maxLength={300}/>
          <div className="pd-line">
            {entry.stage === "candidate" && <button disabled={busy || !reason.trim()} onClick={() => act("publish")}>确认收录</button>}
            <button disabled={busy || !reason.trim()} onClick={() => act(entry.stage === "candidate" ? "reject" : "retire")}>
              {entry.stage === "candidate" ? "不采用" : "确认停用"}</button>
          </div>
        </details>}
      </> : <p>{picked ? "正在加载详情…" : "选择一条记录，查看做法和适用限制。"}</p>}</article>
    </div>
    <details><summary>资料与索引管理</summary>
      <p>通过 MCP 提交脱敏草稿，在「待审核」中核对来源后收录。不会自动采集对话。内置参考来自公开项目，不包含个人记录。</p>
      <div className="pd-line">
        <button disabled={busy} onClick={() => act("install")}>将 5 条开源参考加入待审核</button>
        <button disabled={busy} onClick={() => act("sync")}>同步本机向量索引</button>
      </div>
    </details>
    </>}
  </div>;
}
