import {useCallback, useEffect, useRef, useState} from "react";
import {api} from "./api";
import "./search-monitor.css";

type Replay = {
  state: "idle" | "running" | "failed" | "complete";
  total: number; done: number; hits: number; first: number; empty: number; supported: number;
  excluded: number; errors: number; gold: number; mrr: number; recall: number;
  p95_ms: number; elapsed_ms: number; at: string; changed: boolean;
};
const url = "/api/runtime/retrieval/replay";

export default function QualityPanel(){
  const [run,setRun]=useState<Replay>();
  const [error,setError]=useState(false);
  const [busy,setBusy]=useState(false);
  const version=useRef(0);
  const refresh=useCallback(async (start=false)=>{
    const id=++version.current;
    setBusy(true);
    try {
      const res=await api<Replay>(url,{
        method:start?"POST":"GET", signal:AbortSignal.timeout(8000)
      });
      if (version.current===id){
        setRun(res.data);
        setError(false);
      }
    } catch {
      if(version.current===id)setError(true);
    } finally {
      if(version.current===id)setBusy(false);
    }
  },[]);
  useEffect(()=>{
    void refresh();
    return ()=>{version.current++;};
  },[refresh]);
  const running=run?.state==="running";
  useEffect(()=>{
    if(!running || busy || error)return;
    const timer=setTimeout(()=>void refresh(),1500);
    return ()=>clearTimeout(timer);
  },[running,busy,error,refresh]);
  const complete=run?.state==="complete";
  return <section className="sm-panel qa-panel" aria-label="本地全文复测">
    <header><div><h2>本地全文复测</h2>
      <span>使用现有题库 · 不调用外部模型 · 不修改资料或人工标注</span></div>
      {error?<button onClick={()=>void refresh()} disabled={busy}>重新读取进度</button>:
      <button className="sm-primary" disabled={!run||busy||running} onClick={()=>void refresh(true)}>
        {running?"复测中…":complete?"重新复测":"开始复测"}</button>}
    </header>
    {error&&<p role="alert" className="sm-warn">暂时无法确认任务状态，请先读取进度，避免重复启动。</p>}
    {run?.state==="failed"&&<p role="alert" className="sm-bad">复测未完成。请检查数据库可读性和题库格式。</p>}
    {running&&<div role="status">已检查 {run.done} / {run.total??"…"} 题
      <progress value={run.done} max={run.total||1}/></div>}
    {complete && (run.total>0?<div aria-live="polite">
      <div className="sm-stages">
        <div>首条命中<strong>{run.first} / {run.total}</strong></div>
        <div>前五命中<strong>{(100*run.hits/run.total).toFixed(1)}%</strong>{run.hits} 题</div>
        <div>目标来源有引文<strong>{run.supported} 题</strong></div>
        <div>未找到目标来源<strong>{run.total-run.hits-run.errors} 题</strong>含空结果 {run.empty} 题</div>
      </div>
      <p>{new Date(run.at).toLocaleString("zh-CN")} · 耗时 {(run.elapsed_ms/1000).toFixed(1)} 秒 · P95 {run.p95_ms} ms · 来源召回 {(run.recall*100).toFixed(1)}% · MRR {run.mrr.toFixed(3)} · 满足人工标准 {run.gold} 题 · 已排除 {run.excluded} 题</p>
      {run.changed&&<p className="sm-warn">复测期间库有变化，请在同步结束后再对照。</p>}
      {run.errors>0&&<p className="sm-bad">{run.errors} 题执行失败，仍计入总题数，不能当作正常未命中。</p>}
    </div>:<p>没有适用题目。请先在下方添加带目标来源的非受限题目。</p>)}
    <p>只查文档正文及其索引，不查聊天、实时文件目录或向量。前五条中包含任一预先标注的来源即算命中。含草稿，不能当作回答正确率。结果只保留到本次服务退出。</p>
  </section>;
}
