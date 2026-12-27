import { useEffect, useState } from "react";
import { api, post } from "./api";

type Example = {
  code: string; title: string; problem: string; method: string; benefit: string;
  boundary: string; check: string; observation: string; source: string; tags: string[];
};
const base = "/api/practices/examples/";

export default function ProductExamples({ review }: { review: (title: string) => void }) {
  const [items, setItems] = useState<Example[]>([]);
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [selected, select] = useState("");
  const [result, setResult] = useState<boolean>();
  const [filter, setFilter] = useState("");
  useEffect(() => {
    let current = true;
    setError("");
    api<Example[]>(base + "catalog").then(({data}) => {
      if (current) setItems(data);
    }).catch(() => { if (current) setError("案例暂时无法读取，请检查本机服务。"); });
    return () => { current = false; };
  }, [revision]);

  const visible = items.filter(x =>
    [x.title, x.problem, ...x.tags].join(" ").toLowerCase().includes(filter.trim().toLowerCase()));
  const card = visible.find(x => x.code === selected) ?? visible[0];

  function choose(code: string) {
    select(code); setResult(undefined); setError("");
  }
  async function stage() {
    if (!card || busy) return;
    setBusy(true); setError("");
    try {
      const {data} = await post<{added: boolean}>(base + card.code, {confirm: true});
      setResult(data.added);
    } catch {
      setError("未收到保存确认。可先查看待审核记录，再重试；同名案例不会重复添加。");
    } finally { setBusy(false); }
  }

  if (!items.length) return error
    ? <p role="alert">{error} <button onClick={() => setRevision(r => r + 1)}>重新加载</button></p>
    : <p role="status">正在读取案例…</p>;
  return <>
    <div className="pd-line">
      <input aria-label="查找使用案例" name="scenario" autoComplete="off" type="search"
        placeholder="例如：合同、去重、向量…" value={filter} disabled={busy}
        onChange={e => { setFilter(e.target.value); choose(""); }}/>
      <small role="status">{visible.length} / {items.length} 个案例 · 浏览不会写入个人库</small>
    </div>
    {card ? <div className="pd-grid">
      <div className="pd-list">{visible.map(x =>
        <button key={x.code} aria-pressed={x.code === card.code} disabled={busy}
          onClick={() => choose(x.code)}>{x.title}</button>)}</div>
      <article key={card.code} className="pd-example">
        <small>知域 · 隔离测试案例</small>
        <h2>{card.title}</h2><p>{card.problem}</p>
        <div className="pd-method"><strong>处理方法</strong><p>{card.method}</p></div>
        <dl>{[["作用",card.benefit],["适用限制",card.boundary],["复核步骤",card.check],
          ["试验结果",card.observation],["测试位置",card.source]].map(([label, text]) =>
          <div key={label}><dt>{label}</dt><dd>{text}</dd></div>)}</dl>
        <div className="pd-line">
          {result === undefined
            ? <button disabled={busy} onClick={stage}>{busy ? "正在提交…" : "加入待审核"}</button>
            : <span role="status">{result ? "已加入开发经验，尚未收录。" : "已有同名记录，未重复添加。"}</span>}
          {result && <button onClick={() => review(card.title)}>查看待审核记录</button>}
          {error && <span role="alert">{error}</span>}
        </div>
      </article>
    </div> : <p>没有匹配的案例。<button onClick={() => setFilter("")}>显示全部案例</button></p>}
  </>;
}
