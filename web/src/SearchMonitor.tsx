import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api";
import "./search-monitor.css";
import FlowPanel, {type Health} from "./FlowPanel";

type Run = { at: string; ms: number; version: string; checks: Record<string, boolean> };
type Row = { name: string; found: number; empty: number; warning: number; error: number; seen: string; ms: number };
type Report = Health & { tools: Row[]; history: Run[]; signals: { rules: boolean | null; skill: boolean | null;
  assets: boolean | null; last_skill?: string; unavailable?: boolean }; version: string };
const names: Record<string,string> = {prepare_task_context: "任务知识包",search_knowledge: "文档与会话",search_experience: "开发经验",search_solutions: "方案参考",search_ui_assets: "UI 素材"};
const instructions: Record<string,[string,string]> = {
  trace:["来源回读","检查文档编号和原文关联"], fallback:["全文回退","检查语义不可用时的全文检索"],
  catalog:["目录增量","检查文件变更识别和目录边界"], chat:["消息去重与隔离","检查重复入库和访问范围"],
  files: ["文档全文","核对全文索引和文档来源编号"],
  experience: ["经验审核","检查草稿隔离与收录状态"], solution:["方案查询","检查方案索引与版本"],
  assets:["素材校验","检查清单格式和文件校验值"], visibility:["受限隔离","暂停共享，检查受限过滤规则"],
  timeout:["自检超时","检查系统负载，稍后重试"],startup:["自检未启动或中断","检查运行组件及临时目录权限"]
};
const stamp = (s?:string) => s ? new Date(s).toLocaleString("zh-CN",{hour12:false}) : "未观测";
const count = (r:Row) => r.found+r.empty+r.warning+r.error;
const url="/api/runtime/retrieval";
const advice:Record<string,string>={
  search_knowledge:"先检查资料范围和实际检索模式，向量未命中时对照全文结果。",
  prepare_task_context:"核对任务描述、项目范围和字符预算；未建向量索引时仍可用关键词。",
  search_experience:"检查条目收录状态、项目名和本机向量服务。",
  search_solutions:"核对已收录版本与索引；未同步向量时先用文字查找。",
  search_ui_assets:"检查关键词、来源配置、清单路径和文件校验值。"
};

function Result({run}:{run:Run}) {
  const checks=Object.entries(run.checks);
  return <div className="sm-result"><b>{checks.every(([,ok])=>ok)? "全部通过" : "需检查"}</b>
    <span>{stamp(run.at)} · v{run.version} · {(run.ms/1000).toFixed(1)} 秒</span>
    <div>{checks.map(([k,ok])=><span className={ok?"sm-ok":"sm-bad"} key={k}>{instructions[k]?.[0] ?? "其他"} {ok?"✓":"失败 · "+instructions[k]?.[1]}</span>)}</div>
  </div>;
}

export default function SearchMonitor(){
  const [days,setDays]=useState(7);
  const [report,setReport]=useState<Report>();
  const [error,setError]=useState("");
  const [loading,setLoading]=useState(false);
  const [testing,setTesting]=useState(false);
  const [updated,setUpdated]=useState("");
  const current=useRef(0);
  const active=useRef(false);
  const load=useCallback(async()=>{
    const id=++current.current;
    setLoading(true);
    try {
      const res=await api<Report>(url+"?days="+days,{signal:AbortSignal.timeout(8000)});
      if(id===current.current){setReport(res.data);setUpdated(new Date().toISOString());setError("");}
    }catch{
      if(id===current.current)setError("监控数据暂不可用，请检查本机服务后刷新。");
    }finally{if(id===current.current)setLoading(false);}
  },[days]);
  useEffect(()=>{
    void load();
    const timer=setInterval(()=>{if(!document.hidden && !active.current)void load();},60000);
    return ()=>{clearInterval(timer);current.current++;};
  },[load]);
  async function check(){
    if(active.current)return;
    active.current=true;
    current.current++;
    setTesting(true);setLoading(false);setError("");
    try{
      await api<Run>(url+"/check",{method:"POST",body:"{}",signal:AbortSignal.timeout(45000)});
      await load();
    }catch(e){setError(e instanceof Error?e.message:"自检中断，请刷新查看记录");}
    finally{active.current=false;setTesting(false);}
  }
  const rows=report?.tools??[];
  const calls=rows.reduce((sum,r)=>sum+count(r),0);
  const issues=rows.reduce((sum,r)=>sum+r.error+r.warning,0);
  const s=report?.signals;
  const runs=report?.history??[];
  const flag=(value:boolean|null)=>value===null?"未配置":value?"已检测":"需检查";
  return <section className="sm-panel" aria-label="检索监控">
    <header><div><h2>检索监控</h2><span>{report?"v"+report.version+" · "+stamp(updated)+" 更新":"仅统计本机知域 MCP"}</span></div>
      <div className="sm-buttons"><select aria-label="统计周期" disabled={testing} value={days} onChange={e=>{setReport(undefined);setDays(Number(e.target.value));}}>
        {[1,7,30].map(d=><option key={d} value={d}>近 {d} 天</option>)}</select>
        <button disabled={testing||loading} onClick={()=>void load()}>{loading?"读取中…":"刷新"}</button>
        <button className="sm-primary" disabled={testing} onClick={()=>void check()}>{testing?"自检中…":"运行自检"}</button>
      </div>
    </header>
    {error&&<p className="sm-bad" role="alert">{error}{report?" 下方为上次读取结果。":""}</p>}
    {s&&<div className="sm-signals"><span>规则文件 · {flag(s.rules)}</span><span>检索 Skill · {flag(s.skill)}</span><span>素材清单 · {flag(s.assets)}</span><span>最近加载 Skill · {stamp(s.last_skill)}</span></div>}
    {s?.unavailable&&<p className="sm-bad">部分配置不可读，请检查本机来源配置。</p>}
    {report&&<>
      <FlowPanel health={report} />
      <div className="sm-summary"><b>{calls.toLocaleString()}</b> 次检索
        <span>空结果 {rows.reduce((n,r)=>n+r.empty,0)}</span>
        <span className={rows.some(r=>r.warning)?"sm-warn":""}>告警 {rows.reduce((n,r)=>n+r.warning,0)}</span>
        <span className={rows.some(r=>r.error)?"sm-bad":""}>失败 {rows.reduce((n,r)=>n+r.error,0)}</span>
      </div>
      <div className="sm-scroll"><table aria-label="检索结果分布"><thead><tr>{["检索工具","有结果","空结果","告警","失败","平均耗时","上次调用"].map(h=><th key={h}>{h}</th>)}</tr></thead>
      <tbody>{rows.map(r=><tr key={r.name}><td>{names[r.name]}</td><td className="sm-ok">{r.found}</td><td>{r.empty}</td><td className={r.warning?"sm-warn":""}>{r.warning}</td><td className={r.error?"sm-bad":""}>{r.error}</td><td>{count(r)?Math.round(r.ms/count(r))+" ms":"—"}</td><td>{stamp(r.seen)}</td></tr>)}</tbody></table></div>
      <p>{calls?"按调用状态互斥计数，告警可能带有结果。":"本周期未观测到新版工具调用。"}有结果不代表答案正确。规则与 Skill 可见不代表每次都执行。</p>
    </>}
    {issues>0&&<details className="sm-help"><summary>查看异常分布与排查建议</summary>
      {rows.filter(r=>r.warning+r.error>0).map(r=><p key={r.name}><b>{names[r.name]}</b> · {r.warning} 次告警，{r.error} 次失败。{advice[r.name]}</p>)}
    </details>}
    <div className="sm-tests" aria-live="polite">
      {testing?<div role="status">正在隔离目录验证检索与权限…<i /></div>:runs[0]?<Result run={runs[0]}/>:report?"尚未运行自检":null}
      <p>仅用模拟资料检查本地功能，不连接微信或外部模型，不计入调用量。保留最近 10 次记录。</p>
      {runs.length>1&&<details><summary>查看此前 {runs.length-1} 次自检</summary>{runs.slice(1).map(r=><Result key={r.at} run={r}/>)}</details>}
    </div>
  </section>;
}
