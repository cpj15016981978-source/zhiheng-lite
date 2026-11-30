(function(){
"use strict";
const $=id=>document.getElementById(id), active=new Map();let sequence=0;
function bubble(role,text,cls){const box=document.createElement("div");box.className="msg "+role;const who=document.createElement("span");who.className="who";who.textContent=role==="user"?"你":"知衡";const body=document.createElement("div");body.className="bubble "+(cls||"");body.textContent=text||"";box.append(who,body);$("conversation").append(box);$("conversation").scrollTop=$("conversation").scrollHeight;return body;}
function updatePending(){$("pendingCount").textContent="处理中："+active.size+" 条";$("send").disabled=false;}
async function readSSE(response,target){
 if(!response.ok)throw new Error("HTTP "+response.status);
 const reader=response.body.getReader(),decoder=new TextDecoder();let buffer="";
 while(true){const part=await reader.read();if(part.done)break;buffer+=decoder.decode(part.value,{stream:true});let cut;
 while((cut=buffer.indexOf("\n\n"))>=0){const frame=buffer.slice(0,cut);buffer=buffer.slice(cut+2);let event="message",data="";
 for(const line of frame.split(/\r?\n/)){if(line.startsWith("event:"))event=line.slice(6).trim();else if(line.startsWith("data:"))data+=line.slice(5).trim();}
 if(!data)continue;let payload={};try{payload=JSON.parse(data)}catch(_){}
 if(event==="delta")target.textContent+=payload.text||"";
 else if(event==="status")target.textContent+="\n"+(payload.text||"");
 else if(event==="error")throw new Error(payload.detail||payload.error||"生成失败");
 $("conversation").scrollTop=$("conversation").scrollHeight;
 }
 }
}
async function send(){
 const input=$("message"),text=input.value.trim();if(!text)return;input.value="";
 bubble("user",text);const target=bubble("assistant","正在排队…","pending"),id=++sequence;active.set(id,true);updatePending();
 try{const response=await fetch("/api/app/chat",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({text})});
 target.textContent="";target.classList.remove("pending");await readSSE(response,target);if(!target.textContent)target.textContent="（没有返回正文）";}
 catch(e){target.classList.remove("pending");target.textContent="本条消息失败："+e.message;}
 finally{active.delete(id);updatePending();}
}
async function loadTasks(){
 try{const r=await fetch("/api/app/tasks");const d=await r.json();if(!r.ok)throw new Error(d.error||"读取失败");
 const select=$("taskSelect"),current=$("taskId").value;select.innerHTML='<option value="">选择一个后台任务…</option>';
 for(const task of (d.items||[])){const opt=document.createElement("option");opt.value=task.id;opt.textContent=(task.title||task.id)+" · "+task.status;select.append(opt);}
 if(current)select.value=current;
 }catch(e){$("taskStatus").textContent="任务列表读取失败："+e.message;}
}
async function refreshTask(){
 const id=$("taskId").value.trim();if(!id)return;
 $("taskStatus").textContent="读取中…";
 try{const r=await fetch("/api/app/tasks/"+encodeURIComponent(id));const d=await r.json();if(!r.ok)throw new Error(d.error||"读取失败");
 const t=d.task,events=d.events||[],last=events.slice(-8).map(e=>e.at+" · "+e.type+(e.payload&&e.payload.instruction?" · "+e.payload.instruction:"")).join("\n");
 $("taskStatus").textContent="任务："+t.title+"\n状态："+t.status+"\n步骤："+(t.step_index||0)+"\n结果："+(t.result||"（尚无结果）")+"\n\n最近事件：\n"+(last||"暂无事件")+"\n\n待处理补充指令："+(d.pending_instructions||[]).length;
 }catch(e){$("taskStatus").textContent="任务读取失败："+e.message;}
}
async function sendInstruction(){
 const id=$("taskId").value.trim(),instruction=$("instruction").value.trim();if(!id||!instruction)return;
 $("instructionStatus").textContent="提交中…";
 try{const r=await fetch("/api/app/tasks/"+encodeURIComponent(id)+"/instructions",{method:"POST",headers:{"Content-Type":"application/json","X-DSH-Nonce":window.__DSH_NONCE__||""},body:JSON.stringify({instruction})});const d=await r.json();if(!r.ok)throw new Error(d.error||"提交失败");
 $("instruction").value="";$("instructionStatus").textContent="已收到；等待 Worker 安全检查点消费。";await refreshTask();
 }catch(e){$("instructionStatus").textContent="提交失败："+e.message;}
}
$("send").addEventListener("click",send);$("message").addEventListener("keydown",e=>{if(e.key==="Enter"&&!e.shiftKey&&!e.isComposing){e.preventDefault();send();}});
$("refreshTask").addEventListener("click",refreshTask);$("taskSelect").addEventListener("change",()=>{$("taskId").value=$("taskSelect").value;refreshTask();});$("sendInstruction").addEventListener("click",sendInstruction);
fetch("/api/health").then(r=>r.json()).then(d=>$("connection").textContent="已连接 · "+(d.model||"模型就绪")).catch(()=>$("connection").textContent="后端未连接");
loadTasks();setInterval(()=>{loadTasks();if($("taskId").value.trim())refreshTask();},5000);
})();