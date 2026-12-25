type Snapshot = {at:string; status:string; counts:Record<string,number>};
export type Health = {
  flow?:Record<string,number>;
  activity?:{api?:number;mcp?:number}|null;
  snapshots?:{continuity?: Snapshot; "scheduled-sync"?: Snapshot; unavailable?: boolean};
};
const num=(n?:number)=>n===undefined?"—":n.toLocaleString();
const stamp=(s?:Snapshot)=>s?new Date(s.at).toLocaleString("zh-CN",{hour12:false}):"无回执";
const status=(s?:Snapshot)=>s?({completed:"完成",warning:"告警",failed:"失败",deferred:"已推迟"} as Record<string,string>)[s.status]??"待确认":"未观测";
const signal=(n?:number)=>n===1?"正常":n===0?"需检查":"未观测";

export default function FlowPanel({health}:{health: Health}){
  const {flow:f,activity:a,snapshots}=health;
  const check=snapshots?.continuity;
  const sync=snapshots?.["scheduled-sync"];
  const stale=check&&Date.now()-Date.parse(check.at)>40*60000;
  const c=check?.counts,s=sync?.counts;
  return <>
    <div className="sm-stages" aria-label="数据流与服务概览">
      <div>最近同步<strong className={sync?.status==="completed"?"sm-ok":"sm-warn"}>{status(sync)}</strong>
        目录 {num(s?.selected_roots)} · 失败 {num(s?.failed_roots)}<br/>
        消息新增 {num(s?.weflow_imported_messages)} · 去重 {num(s?.weflow_duplicates)}</div>
      <div>最近巡检<strong className={stale||check?.status!=="completed"?"sm-warn":"sm-ok"}>{stale?"记录过期":status(check)}</strong>
        Weport {signal(c?.weport_ready)}<br/>向量服务 {signal(c?.qdrant_ready)}</div>
      <div>文档向量点<strong>{num(c?.doc_vectors)}</strong>
        待处理 {num(c?.doc_pending)}<br/>聊天记录 {num(c?.messages)}</div>
      <div>本周期 MCP 调用<strong>{a?num(a.mcp??0):"—"}</strong>
        API 请求 {a?num(a.api??0):"—"}<br/>不含监控轮询</div>
    </div>
    <p>同步 {stamp(sync)} · 巡检 {stamp(check)} · 快照不随统计周期切换。{snapshots?.unavailable?"回执读取异常。":""}
      {!a?"调用总数暂无记录或暂不可读。":""}</p>
    <h3>文档与会话检索</h3>
    {f?.measured ? <>
      <div className="sm-flow" aria-label="检索至引文">
        {([["有效观测", f.measured],["返回候选",f.candidate],["返回引文",f.quoted]] as const).map(([key,n])=>
          <div key={key}><span>{key}</span><strong>{num(n)}</strong>
            <div><i style={{transform: "scaleX(" + n/f.measured + ")"}}/></div></div>)}
      </div>
      <p>仅文档 {f.files} · 仅会话 {f.chats} · 联合 {f.combined} · 限定项目 {f.workspace}。只统计新版 search_knowledge 的完整回执，含告警；有引文不等于回答正确。</p>
      <div className="sm-observations">
        {f.no_index>0&&<p>项目无可用正文索引 <b>{f.no_index}</b> 次。核对项目目录和正文接入范围，路径台账不含正文。</p>}
        {f.no_result>0&&<p>其他空结果 <b>{f.no_result}</b> 次。先检查调用告警，再核对范围和关键词。</p>}
        {f.no_quote>0&&<p>有候选但无引文 <b>{f.no_quote}</b> 次。检查是否只有摘要或原文不符合对象限定。</p>}
        {f.conflict>0&&<p>引文有冲突 <b>{f.conflict}</b> 次。请核对来源及时间。</p>}
      </div>
      <p>文档向量：返回候选 {f.vector_found} · 无候选 {f.vector_empty} · 未启用 {f.vector_disabled} · 无适用资料 {f.vector_not_eligible} · 待索引 {f.vector_pending} · <span className={f.vector_failed?"sm-bad":""}>请求失败 {f.vector_failed}</span></p>
    </>:<p>尚未观测到新版文档与会话检索的完整回执。更新后请重新连接 MCP；历史调用不推算引文数量。</p>}
    <h3>四项检索工具</h3>
  </>;
}
