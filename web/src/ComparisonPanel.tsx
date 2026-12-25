import { useRef, useState } from "react";
import type { ChangeEvent } from "react";
import "./comparison.css";

const labels = { a: "全文", b: "向量", ab: "混合", rr: "混合 + 重排" };
type Lane = keyof typeof labels;
const lanes = Object.keys(labels) as Lane[];
const metrics = { hits: "前五命中", first: "首条命中", supported: "命中且有引文" };
type Metric = keyof typeof metrics;
type Score = {
  hits: number; first: number; supported: number;
  absent: number; below: number; errors: number; mrr: number; recall: number;
};
type Comparison = {
  schema: "zhiyu.sources.v1"; total: number; gold: number; at: string;
  modes: Record<Lane, Score>; stable: boolean;
};

function parse(raw: string): Comparison {
  const obj = JSON.parse(raw);
  const n = obj?.total;
  const count = (v: unknown) => typeof v === "number" && Number.isSafeInteger(v) && v >= 0 && v <= n;
  const rate = (v: unknown) => typeof v === "number" && v >= 0 && v <= 1;
  if (obj?.schema !== "zhiyu.sources.v1" || obj.top_k !== 5 || !count(n) || !n || !count(obj.gold)
      || typeof obj.stable !== "boolean" || typeof obj.at !== "string" || !Number.isFinite(Date.parse(obj.at))) {
    throw new Error("schema");
  }
  for (const lane of lanes) {
    const v = obj.modes?.[lane];
    if (!v || ![v.hits, v.first, v.supported, v.absent, v.below, v.errors].every(count)
        || !rate(v.mrr) || !rate(v.recall) || v.first > v.hits || v.supported > v.hits
        || v.hits + v.below + v.absent + v.errors !== n) throw new Error("counts");
  }
  return obj;
}

const pct = new Intl.NumberFormat("zh-CN", { style: "percent", minimumFractionDigits: 1, maximumFractionDigits: 1 });
export default function ComparisonPanel() {
  const [report, show] = useState<Comparison>();
  const [problem, warn] = useState(false);
  const [loading, setLoading] = useState(false);
  const [metric, select] = useState<Metric>("hits");
  const [lane, choose] = useState<Lane>("ab");
  const picker = useRef<HTMLInputElement>(null);
  async function open(ev: ChangeEvent<HTMLInputElement>) {
    const file = ev.target.files?.[0];
    ev.target.value = "";
    if (!file) return;
    setLoading(true);
    warn(false);
    show(undefined);
    try {
      if (file.size > 65536) throw new Error("size");
      show(parse(await file.text()));
      select("hits");
      choose("ab");
    } catch { warn(true); }
    finally { setLoading(false); }
  }
  const row = report?.modes[lane];
  const delta = report ? report.modes.rr[metric] - report.modes.ab[metric] : 0;
  const incomplete = report && (!report.stable || lanes.some(k => report.modes[k].errors));
  return <section className="sm-panel bench" aria-label="四路检索对照">
    <header>
      <div><h2>四路检索对照</h2>
        <span>{report ? new Date(report.at).toLocaleString("zh-CN") + " · " + report.total + " 题 · 人工金标 " + report.gold + " 题"
          : "打开本机评测报告，对照全文、向量、混合与重排。文件只在当前页面读取。"}</span>
      </div>
      <input type="file" accept=".json,application/json" ref={picker} onChange={open} hidden aria-label="选择对照报告"/>
      <button type="button" className={report ? "" : "sm-primary"} disabled={loading} onClick={()=>picker.current?.click()}>
        {loading ? "正在读取…" : report ? "更换报告" : "打开对照报告"}</button>
    </header>
    {problem && <p role="alert" className="sm-warn">无法核对报告。请选择四路评测生成的 comparison.json（不超过 64 KB），不要选择原始题库。</p>}
    {report && row && <>
      <div className="bench-tabs" role="group" aria-label="比较指标">
        {(Object.keys(metrics) as Metric[]).map(k=><button key={k} aria-pressed={k===metric}
          onClick={()=>select(k)}>{metrics[k]}</button>)}
      </div>
      <div role="status" className={incomplete ? "sm-warn" : "bench-summary"}>
        {incomplete ? "有未执行的模式或数据发生变化，请核查后再比较。" :
          metrics[metric] + " · 重排比混合" + (delta === 0 ? "命中题数相同" : (delta>0?"多":"少") + Math.abs(delta) + " 题")}
      </div>
      <div className="bench-grid">
        <div role="group" aria-label="选择检索模式查看原因" className="bench-list">
          {lanes.map(k=>{
            const n = report.modes[k][metric], ratio = n / report.total;
            return <button className="bench-line" key={k} aria-pressed={k===lane} onClick={()=>choose(k)}>
              <span>{labels[k]}</span>
              <span className="bench-track" aria-hidden="true"><i style={{transform:"scaleX("+ratio+")"}}/></span>
              <strong>{pct.format(ratio)}</strong><span>{n} 题</span>
            </button>;
          })}
        </div>
        <div className="bench-detail" aria-live="polite">
          <h3>{labels[lane]} · 前五未命中 {report.total - row.hits} 题</h3>
          <dl>
            <div><dt>目标未进候选</dt><dd>{row.absent}</dd></div>
            <div><dt>在候选中，排在第五名后</dt><dd>{row.below}</dd></div>
            <div><dt>出错或模式未生效</dt><dd>{row.errors}</dd></div>
          </dl>
          <p>{row.errors ? "先核对服务状态和本次实际使用的模式。" : row.absent > row.below
            ? "优先核对资料范围、分块和索引。重排无法补回缺失的候选。"
            : row.below ? "优先检查候选名次和同名资料的区分依据。" : "前五条均含目标来源，仍需复核引文。"}</p>
        </div>
      </div>
      <details><summary>查看评分口径与更多指标</summary>
        <p>前五条含任一预设来源即算命中。引文须来自命中的目标。执行失败仍计入总数。资料命中不代表回答正确。</p>
        <p>{labels[lane]} · 来源召回率 {pct.format(row.recall)} · 平均倒数排名 {row.mrr.toFixed(3)}。多目标题按找回的目标比例计算召回；首个正确来源排名越靠前，倒数排名越高。均只计前五条。</p>
      </details>
    </>}
  </section>;
}
