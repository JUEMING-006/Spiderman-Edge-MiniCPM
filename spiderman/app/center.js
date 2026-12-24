"use strict";
const $=id=>document.getElementById(id);
const hosted=location.protocol==="https:";
const paths={
  zones:"M3 9V4h5m8 0h5v5m0 6v5h-5m-8 0H3v-5M7 8h10v8H7z",
  gear:"M9 3l.6-1h4.8L15 5l2 .9 3-1 2 4-2 2v2l2 2-2 4-3-1-2 .9-.6 3H9.6L9 19l-2-1-3 1-2-4 2-2v-2L2 9l2-4 3 1 2-1zM15.5 12a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0",
  sliders:"M3 7h3m4 0h11M3 17h11m4 0h3M10 7a2 2 0 1 1-4 0 2 2 0 1 1 4 0M18 17a2 2 0 1 1-4 0 2 2 0 1 1 4 0",
  downArrow:"M6 9l6 6 6-6",arrow:"M9 5l7 7-7 7",stop:"M3 3h18v18H3z",
  shield:"M12 2l8 3v6q0 7-8 11-8-4-8-11V5zM8 12l3 3 5-6",
  normal:"M2 12q10-16 20 0-10 16-20 0M15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0",
  camera:"M3 7h4l2-3h6l2 3h4v13H3z M16 13a4 4 0 1 1-8 0 4 4 0 1 1 8 0",
  bell:"M4 17h16l-2-4V9a6 6 0 0 0-12 0v4z M10 20q2 3 4 0",
  play:"M6 4v16l14-8z",x:"M5 5l14 14M19 5 5 19",
  mic:"M9 5a3 3 0 0 1 6 0v7a3 3 0 0 1-6 0zM5 11a7 7 0 0 0 14 0M12 18v4",
  expand:"M4 9V4h5m6 0h5v5m0 6v5h-5M9 20H4v-5",
  person:"M9 4a4 4 0 1 0 .01 0M2 21v-2a7 5 0 1 1 14 0v2M16 5q6 3 0 7m2 3q4 1 4 6",
  cover:"M3 3l18 18M10 5q7-1 12 7l-3 4M5 8l-3 4q5 8 14 6M9 10q-1 5 5 5",
  up:"M16 12a4 4 0 1 1-8 0 4 4 0 1 1 8 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1 1m12 12 1 1M5 19l1-1M18 6l1-1",
  down:"M20 15A9 9 0 0 1 9 4a9 9 0 1 0 11 11",
  fire:"M12 2C14 9 2 10 6 18c3 6 14 4 13-3l-2-6-2 4Q16 6 12 2z",
  smoke:"M3 8h13c6 0 4-6 1-4M3 12h17M3 16h12c6 0 4 6 1 4"
};
function el(tag,text,cls){
  const n=document.createElement(tag);
  if(text)n.textContent=text;
  if(cls)n.className=cls;
  return n;
}
function icon(name){
  const svg=document.createElementNS("http://www.w3.org/2000/svg","svg");
  const path=document.createElementNS(svg.namespaceURI,"path");
  for(const [k,v] of Object.entries({viewBox:"0 0 24 24",fill:"none",stroke:"currentColor",
    "stroke-width":"1.8","stroke-linecap":"round","stroke-linejoin":"round","aria-hidden":"true"}))svg.setAttribute(k,v);
  path.setAttribute("d",paths[name]);svg.append(path);return svg;
}
document.querySelectorAll("[data-icon]").forEach(n=>n.append(icon(n.dataset.icon)));
const kinds={normal:"正常",cover:"镜头遮挡",person:"两人进入",up:"光线变亮",down:"光线变暗",window:"窗边反光",fire:"疑似火焰",smoke:"疑似烟雾"};
const timeLabel=ms=>ms?new Date(ms).toLocaleTimeString("zh-CN",{hour12:false}):"—";
let session="", state, live=null, busy=false, toastTimer, filter="all";
const sheet=$("sheet"), content=$("content"),video=$("video");
function notify(text){
  const n=$("toast");
  (document.querySelector("dialog[open]")||document.body).append(n);
  n.textContent=text;n.hidden=false;clearTimeout(toastTimer);
  toastTimer=setTimeout(()=>n.hidden=true,3100);
}
function dialog(title,...nodes){
  $("title").textContent=title;
  content.replaceChildren(...nodes);
  if(!sheet.open)sheet.showModal();
  sheet.scrollTop=0;
}
$("dismiss").onclick=()=>sheet.close();
sheet.onclick=e=>{if(e.target===sheet&&e.clientY<sheet.getBoundingClientRect().top)sheet.close();};
function button(label,action,primary=false){
  const b=el("button",label,primary?"primary":""); b.onclick=action;return b;
}
function figure(url,label){
  const f=el("figure"), img=el("img");img.src=url;img.alt=label;f.append(img,el("figcaption",label));return f;
}
async function api(op,fields={}){
  const r=await fetch("/api",{method:"POST",headers:{"Content-Type":"application/json","X-Studio":session},
    body:JSON.stringify({op,...fields})});
  if(r.status===403){
    sessionStorage.removeItem("studio");finish("会话失效",false);
    $("workspace").hidden=true;sheet.close();$("zoneEditor").close();throw Error(hosted?"请重新打开飞书卡片并验证身份。":"入口已过期或已使用，请重新打开 WatchCenter.cmd。");
  }
  if(!r.ok)throw Error(r.status===409?(await r.json()).error:"操作未成功，请刷新后重试。");
  return await r.json();
}
function failure(e){
  const text=e instanceof TypeError?"本机服务不可用，请检查演练窗口。":e.message;
  if($("workspace").hidden){$("loading").hidden=true;$("simulation").close();$("preferences").close();$("error").hidden=false;$("error").textContent=text;state=null;}
  else notify(text);
}
function timeline(rows,showDate=false){
  if(!rows.length)return el("p","暂无符合条件的事件","empty");
  const box=el("div");
  for(const e of rows){
    const b=button("",()=>run("detail",{code:e.code}));b.className="event";
    const block=el("span"),thumb=el("img");
    thumb.alt="";thumb.src=e.thumbnail;
    const date=showDate?new Date(e.at).toLocaleDateString("zh-CN",{month:"2-digit",day:"2-digit"})+" ":"";
    block.append(el("strong",e.title),el("time",date+timeLabel(e.at)));
    if(showDate)block.append(el("small",e.priority+" · "+e.code));
    const level=e.phase==="仅记录"?"muted":!e.phase.startsWith("待")?"done":e.priority==="紧急"?"priority":"";
    const phase=level==="priority"?"紧急 · "+e.phase:e.phase;
    b.append(thumb,block,el("em",phase,level),icon("arrow"));box.append(b);
  }
  return box;
}
function archive(rows){
  const controls=el("div",null,"search"), results=el("div");
  const q=el("input"), day=el("input"), priority=el("select");
  q.type="search";q.placeholder="搜索事件类型或编号";q.setAttribute("aria-label",q.placeholder);
  day.type="date";day.setAttribute("aria-label","事件日期");
  priority.setAttribute("aria-label","提醒级别");
  for(const name of ["全部级别","紧急","重点","常规"])priority.add(new Option(name,name));
  function refresh(){
    const filtered=rows.filter(e=>
      (e.title+e.code).toLowerCase().includes(q.value.trim().toLowerCase())&&
      (!day.value||new Date(e.at).toLocaleDateString("sv-SE")===day.value)&&
      (!priority.selectedIndex||e.priority===priority.value));
    results.replaceChildren(timeline(filtered,true));
  }
  controls.append(q,day,priority);
  controls.oninput=refresh;controls.onchange=refresh;refresh();
  dialog("全部事件",controls,results);
}
function detail(d){
  const images=el("div",null,d.after?"compare":"");
  images.append(figure(d.original,"事件抓拍 · "+timeLabel(d.at)));
  const nodes=[el("p",d.priority+" · "+d.alert+" · "+d.code+" · 模拟抓拍"),images];
  const risk=el("div",null,"risk");
  risk.append(el("strong",d.reasons.join(" · ")),el("p",d.advice));
  if(d.blocked)risk.append(el("p",d.blocked));
  else if(d.observation){
    risk.append(el("div","MiniCPM 模拟观察 · "+d.observation,"cue"),el("p","仅针对事件抓拍，仍需人工核对。"));
  }else{
    const inspect=button("MiniCPM 二次复核",()=>run("inspect",{code:d.code}));
    inspect.id="inspect";
    const model=el("div",null,"inspectAction");
    model.append(inspect,el("small","模拟响应 · 不上传图片"));
    risk.append(model);
  }
  nodes.push(risk);
  const history=el("div",null,"history");
  for(const [at,label] of [[d.handled,"已登记处理"],[d.compared,d.comparison||"已取得对照图"],[d.reviewed,d.review]]){
    if(!at)continue;
    const row=el("div");row.append(el("time",timeLabel(at)),label);history.append(row);
  }
  if(history.childNodes.length)nodes.push(history);
  const action=el("div",null,"row");
  if(d.after){
    images.append(figure(d.after,"复查新图 · "+timeLabel(d.compared)));
    if(d.review==="待查看"){
      for(const result of ["标为误报","已查看"])action.append(button(result,()=>run("review",{code:d.code,result}),result==="已查看"));
    }else nodes.push(el("div","核对记录 · "+d.review,"note"));
  }else{
    const value=d.buttons[d.handled?1:0];
    nodes.push(el("p",d.handled?"已登记处理。申请复查会从同一设备重新拍照。":"处理后请确认，再申请复查。"));
    if(d.handled&&state.kind!=="normal"&&state.armed)action.append(button("模拟恢复正常",()=>run("scene",{kind:"normal"},d.code)));
    action.append(button(value.command,()=>run("event",{code:d.code,value}),true));
  }
  dialog(d.title,...nodes,action);
}
function setupZones(){
  const editor=$("zoneEditor"), canvas=$("zoneMap"), ctx=canvas.getContext("2d");
  const types={
    focus:["重点区","#77e2c6","命中区域的人员或局部光变升一级提醒。"],
    ignore:["忽略区","#eabc7b","仅忽略完全落在区内的局部光变，重点区优先。"],
    privacy:["隐私区","#d7dce8","遮住画面和历史图片。删除区域也无法恢复已遮住的历史像素。"]
  };
  let zones=[],kind="focus",drag=null;
  function draw(draft){
    ctx.drawImage($("preview"),0,0,canvas.width,canvas.height);
    function rect(z,label){
      const x=z.left*6.4,y=z.top*4.8,w=(z.right-z.left)*6.4,h=(z.bottom-z.top)*4.8;
      const color=types[z.kind][1];
      ctx.fillStyle=z.kind==="privacy"?"#0c1014":color+"22";
      ctx.fillRect(x,y,w,h);
      ctx.lineWidth=3;ctx.strokeStyle=color;ctx.strokeRect(x,y,w,h);
      if(!label)return;
      const tagX=Math.min(x,608),tagY=Math.min(y,448);
      ctx.fillStyle=color;ctx.fillRect(tagX,tagY,32,32);
      ctx.fillStyle="#13191e";ctx.font="bold 22px sans-serif";ctx.fillText(label,tagX+9,tagY+24);
    }
    zones.forEach((z,i)=>rect(z,String(i+1)));
    if(draft)rect(draft);
  }
  function select(key){
    kind=key;
    for(const b of $("zoneTypes").children)b.setAttribute("aria-pressed",String(b.dataset.type===kind));
    $("zoneHint").textContent="拖动画框。"+types[kind][2];
  }
  function refresh(){
    draw();
    $("zoneTotal").textContent=zones.length+" / 6 个区域";
    $("zoneList").replaceChildren(...zones.map((z,i)=>{
      const line=el("div",null,"line"), name=el("input");
      line.dataset.type=z.kind;
      name.maxLength=12;name.value=z.name;name.setAttribute("aria-label","区域 "+(i+1)+" 名称");
      name.oninput=()=>{z.name=name.value;};
      const remove=button("删除",()=>{zones.splice(i,1);refresh();});
      remove.className="link";
      line.append(el("span",(i+1)+" · "+types[z.kind][0]),name,remove);
      return line;
    }));
  }
  function add(left,top,right,bottom){
    if(zones.length>=6)return notify("最多可设 6 个区域");
    if(right-left<3||bottom-top<3)return notify("请扩大选区，宽高至少各占 3%");
    let index=1;
    while(zones.some(z=>z.name.trim()===types[kind][0]+index))index++;
    zones.push({kind,name:types[kind][0]+index,left,top,right,bottom});
    refresh();
  }
  function point(e){
    const r=canvas.getBoundingClientRect();
    const percent=n=>Math.max(0,Math.min(100,Math.round(n*100)));
    return [percent((e.clientX-r.left)/r.width),percent((e.clientY-r.top)/r.height)];
  }
  function selection(e){
    const [x,y]=point(e);
    return {kind,left:Math.min(drag.x,x),top:Math.min(drag.y,y),
      right:Math.max(drag.x,x),bottom:Math.max(drag.y,y)};
  }
  canvas.onpointerdown=e=>{
    if(drag||e.button!==0)return;
    canvas.setPointerCapture(e.pointerId);
    const [x,y]=point(e);
    drag={id:e.pointerId,x,y};
  };
  canvas.onpointermove=e=>{if(drag?.id===e.pointerId)draw(selection(e));};
  canvas.onpointerup=e=>{
    if(drag?.id!==e.pointerId)return;
    const z=selection(e);drag=null;draw();add(z.left,z.top,z.right,z.bottom);
  };
  canvas.onlostpointercapture=e=>{if(drag?.id===e.pointerId){drag=null;draw();}};
  $("coordForm").onsubmit=e=>{
    e.preventDefault();
    add(...Array.from(e.target.querySelectorAll("input"),input=>input.valueAsNumber));
  };
  for(const b of $("zoneTypes").children)b.onclick=()=>select(b.dataset.type);
  $("editZones").onclick=async()=>{
    if(busy||!state?.armed)return;
    if(live)return notify("请先结束实时查看");
    try{await $("preview").decode();}catch{return notify("快照未就绪，请稍后重试");}
    zones=state.zones.map(z=>({...z}));
    $("coords").open=false;select("focus");refresh();editor.showModal();editor.scrollTop=0;
  };
  $("saveZones").onclick=()=>run("zones",{zones});
  $("closeZones").onclick=()=>editor.close();
  editor.onclose=()=>{drag=null;zones=[];ctx.clearRect(0,0,canvas.width,canvas.height);};
}
setupZones();
function listEvents(){
  const rows=state.events.filter(e=>filter==="all"||(filter==="todo"?e.phase.startsWith("待"):
    ["已查看","标为误报"].includes(e.phase)));
  const shown=filter==="all"?rows.slice(0,5):rows;
  $("events").replaceChildren(timeline(shown));
}
for(const b of $("filters").children)b.onclick=()=>{
  filter=b.dataset.filter;
  for(const option of $("filters").children)option.setAttribute("aria-pressed",String(b===option));
  listEvents();
};
$("settings").onclick=()=>{if(state)$("simulation").showModal();};
$("closeSim").onclick=()=>$("simulation").close();
$("prefs").onclick=async()=>{
  if(!state||busy)return;
  await run("state");
  if(!state)return;
  const p=state.preferences;
  $("deviceName").value=p.name;$("cooldown").value=p.cooldown;
  $("photos").checked=p.photos;$("light").checked=p.light;
  $("deviceInfo").textContent="松果 CAM · "+state.source+" · 最近心跳 "+timeLabel(state.heartbeat);
  $("preferences").showModal();
};
$("closePrefs").onclick=()=>$("preferences").close();
$("prefsForm").onsubmit=e=>{
  e.preventDefault();
  run("settings",{preferences:{name:$("deviceName").value,cooldown:Number($("cooldown").value),
    photos:$("photos").checked,light:$("light").checked}});
};
$("logout").onclick=async()=>{
  try{
    await api("logout");
    finish("已结束查看",false);
    $("simulation").close();
    $("workspace").hidden=true;
    $("error").hidden=false;
    $("error").textContent="已退出网页会话。请从原飞书卡片重新进入。";
    state=null;
  }catch(e){failure(e);}
};
for(const [kind,label] of Object.entries(kinds)){
  const b=button(label,()=>run("scene",{kind}));b.dataset.kind=kind;$("scenarios").append(b);
}
function render(s){
  state=s;
  $("loading").hidden=true;
  $("workspace").hidden=false;
  const armed=s.armed;
  $("online").textContent=s.online?"在线":"已离线";
  $("online").classList.toggle("off",!s.online);
  $("armed").textContent=armed?"已设防":"未设防";$("armed").parentElement.classList.toggle("off",!armed);
  $("count").textContent=!armed||s.kind==="cover"?"人数未知":s.kind==="person"?"2 人":"画面无人";
  $("condition").textContent=armed?(s.kind==="normal"?"画面正常":kinds[s.kind]):"相机关闭";
  $("sceneIcon").replaceChildren(icon(s.kind==="window"?"up":s.kind));
  $("zoneCount").textContent="监控区域"+(s.zones.length?" · "+s.zones.length:"");
  $("editZones").disabled=!armed;
  $("net").textContent=s.online?"模拟断网":"恢复连接";
  $("switchText").textContent=armed?"关闭值守":"开启值守";$("switch").disabled=!s.online;
  $("switch").classList.toggle("primary",!armed);
  $("alias").textContent=s.preferences.name;
  $("alias").title=s.preferences.name;
  $("snap").disabled=!armed||!s.preferences.photos;
  $("snap").title=s.preferences.photos?"拍照回图":"请在设备与提醒中开启回图";
  if(!live){
    $("view").hidden=!armed;
    $("preview").hidden=!armed;
    if(armed&&s.preview){
      $("preview").src=s.preview;
      $("stamp").textContent=timeLabel(s.previewAt);
    }
    if(!armed){$("preview").removeAttribute("src");$("stamp").textContent="";}
    $("full").hidden=!armed;
    $("blank").hidden=armed;
    $("offline").hidden=s.online;
    if(!s.online)$("offline").textContent="已自动撤防 · 最后画面 "+timeLabel(s.last);
    $("badge").textContent=armed?"模拟快照":"";
    $("last").textContent="";
  }
  for(const b of $("scenarios").children){
    b.disabled=!armed;b.setAttribute("aria-pressed",String(armed&&b.dataset.kind===s.kind));
  }
  $("tip").textContent=!s.online?"心跳超时，已自动撤防。最后有效画面 "+timeLabel(s.last):
    !armed?"请先开启值守，再选择画面场景。":s.kind==="normal"?"选择一种异常，查看模拟提醒与抓拍。":
    ["smoke","fire"].includes(s.kind)?"视觉候选仅供核实，模拟事件不代表真实火情。":"切换回正常，可在事件中复拍并对照。";
  $("pending").textContent=s.events.filter(e=>e.phase.startsWith("待")).length;
  listEvents();
}
async function run(op,fields={},returnTo=null){
  if(busy)return;
  busy=true;
  try{
    const s=await api(op,fields);
    if(!s.armed&&live)finish("值守已结束",false);
    render(s);
    if(s.viewer)start(s.viewer,s.startedAt).catch(()=>finish("浏览器无法启动视频"));
    if(s.photo){
      if(document.fullscreenElement)await document.exitFullscreen();
      dialog("拍照回图",figure(s.photo,"模拟私聊 · 本次拍摄"));
    }
    if(s.detail)detail(s.detail);
    if(returnTo)detail((await api("detail",{code:returnTo})).detail);
    if(op==="settings"){$("preferences").close();notify("设置已保存");}
    if(op==="zones"){
      $("zoneEditor").close();content.replaceChildren();notify(s.notice);
    }
    if(op==="scene"||op==="connection"){
      $("simulation").close();
      if(s.notice&&s.notice!=="已提醒")notify(s.notice==="已在当前场景"?s.notice:"已记录 · "+s.notice);
      else if(op==="scene"&&s.kind==="normal")notify("已恢复正常场景");
      else{notify(s.notices[0].text);$("dot").hidden=false;}
    }
    if(op==="review")notify("已记录核对结果");
    if(op==="button"&&fields.value.command==="异常")archive(s.events);
  }catch(e){failure(e);}
  finally{busy=false;}
}
function command(name){
  const b=state.menu.elements.flatMap(r=>r.actions||[]).find(b=>b.value.command===name);
  if(b)run("button",{value:b.value});
}
$("snap").onclick=()=>command("拍照");
$("view").onclick=()=>live?finish("已结束查看"):command("查看现场");
$("switch").onclick=()=>command($("switchText").textContent);
$("all").onclick=()=>command("异常");
$("net").onclick=()=>run("connection",{online:!state.online});
$("inbox").onclick=()=>{
  if(!state)return;
  $("dot").hidden=true;
  dialog("模拟飞书消息",...state.notices.map(item=>{
    const n=el("div",null,"note");
    n.append(el("small",timeLabel(item.at)),el("div",item.text));
    if(item.code)n.append(button("查看事件 "+item.code+" ›",()=>run("detail",{code:item.code})));
    return n;
  }));
};
$("full").onclick=async()=>{
  try{if(document.fullscreenElement)await document.exitFullscreen();else await $("stage").requestFullscreen();}
  catch{notify("当前浏览器不支持全屏");}
};

function finish(reason,tell=true){
  const c=live;if(!c)return;
  live=null;
  clearInterval(c.timer);clearInterval(c.send);clearTimeout(c.limit);
  if(c.channel.readyState==="open")c.channel.send("end");
  c.channel.close();c.peer.close();if(c.sound)c.sound.close();
  if(document.fullscreenElement)document.exitFullscreen().catch(()=>{});
  video.srcObject=null;video.hidden=true;
  $("stage").classList.remove("live");$("view").replaceChildren(icon("play"),"实时查看");
  $("media").hidden=$("full").hidden=true;$("fps").textContent="";
  $("talk").classList.remove("active");
  render(state);notify(reason);
  if(tell)run("end");
}
function ready(c){
  const valid=live===c&&c.frames>0&&c.channel.readyState==="open";
  $("talk").disabled=$("reply").disabled=!valid;
  if(valid)$("audio").textContent="已连接 · 模拟对讲";
}
function release(){
  const c=live;if(!c?.holding)return;
  c.holding=false;c.turn=0;
  clearInterval(c.send);clearTimeout(c.limit);
  $("talk").classList.remove("active");
  if(c.channel.readyState==="open")c.channel.send("release");
}
function hold(){
  const c=live;if(!c||c.holding||$("talk").disabled)return;
  c.holding=true;c.channel.send("talk");c.limit=setTimeout(release,10000);
}
$("talk").onpointerdown=e=>{
  if(e.button!==0)return;
  e.preventDefault();$("talk").setPointerCapture(e.pointerId);hold();
};
$("talk").onkeydown=e=>{if(e.key===" "||e.key==="Enter"){e.preventDefault();if(!e.repeat)hold();}};
$("talk").onkeyup=e=>{if(e.key===" "||e.key==="Enter")release();};
$("talk").onblur=release;
$("talk").oncontextmenu=e=>e.preventDefault();
for(const k of ["pointerup","pointercancel","lostpointercapture"])$("talk").addEventListener(k,release);
$("reply").onclick=()=>{
  const c=live;if(!c||c.holding)return;
  if(!c.muted){
    c.sound??=new AudioContext({sampleRate:16000});
    c.sound.resume();
  }
  c.channel.send("simulate-reply");
};
$("mute").onclick=()=>{
  if(!live)return;
  live.muted=!live.muted;$("mute").textContent=live.muted?"取消静音":"静音";
  if(live.muted&&live.sound){live.sound.close();live.sound=null;live.next=0;}
};
function audioMessage(c,data){
  if(live!==c)return;
  if(data instanceof ArrayBuffer){
    if(!c.sound||c.muted)return;
    const samples=new Int16Array(data),buf=c.sound.createBuffer(1,samples.length,16000);
    buf.copyToChannel(Float32Array.from(samples,x=>x/32768),0);
    const node=c.sound.createBufferSource();node.buffer=buf;node.connect(c.sound.destination);
    c.next=Math.max(c.next,c.sound.currentTime);node.start(c.next);c.next+=buf.duration;
  }else if(data.startsWith("talk:")&&c.holding){
    c.turn=Number(data.slice(5));$("audio").textContent="测试音发送中 · 松开停止";
    $("talk").classList.add("active");$("reply").disabled=true;
    const packet=new ArrayBuffer(644);
    new DataView(packet).setUint32(0,c.turn);
    new Int16Array(packet,4).set(Int16Array.from({length:320},(_,i)=>1600*Math.sin(i*Math.PI/20)));
    c.send=setInterval(()=>{if(c.channel.readyState==="open"&&c.channel.bufferedAmount<6400)c.channel.send(packet);},20);
  }else if(data.startsWith("samples:")){
    $("meter").textContent="模拟扬声器累计接收 "+(Number(data.slice(8))/16000).toFixed(2)+" 秒";
  }else if(data==="reply"){
    $("talk").disabled=$("reply").disabled=true;$("audio").textContent="模拟现场回话中";
  }else if(data==="idle"||data==="busy"){release();ready(c);}
}
async function start(ticket,startedAt){
  const started=performance.now();
  if(!window.RTCPeerConnection||!video.requestVideoFrameCallback){
    notify("此浏览器不支持视频演练，请使用新版浏览器或备用应用");return;
  }
  const peer=new RTCPeerConnection({iceServers:[]});
  peer.addTransceiver("video",{direction:"recvonly"});
  const channel=peer.createDataChannel("intercom-v1");channel.binaryType="arraybuffer";
  const c=live={peer,channel,frames:0,last:performance.now(),next:0,muted:false};
  const end=msg=>{if(live===c)finish(msg);};
  $("preview").hidden=true;video.hidden=false;$("stage").classList.add("live");
  $("media").hidden=$("full").hidden=false;
  $("view").replaceChildren(icon("stop"),"结束查看");$("badge").textContent="模拟视频";
  $("stamp").textContent="";
  $("audio").textContent="正在连接…";$("mute").textContent="静音";
  $("meter").textContent="只使用合成音，不开启麦克风";$("last").textContent="等待视频";
  ready(c);
  channel.onmessage=e=>audioMessage(c,e.data);
  channel.onopen=()=>{if(live===c)ready(c);};
  channel.onclose=()=>end("连接已结束，请重新查看");
  peer.ontrack=e=>{
    if(live!==c)return;
    video.srcObject=new MediaStream([e.track]);
    e.track.onended=()=>end("画面已中断");
    let first=0,base=0;
    const frame=()=>{
      if(live!==c)return;
      c.last=performance.now();c.frames++;
      if(c.frames===1){ready(c);first=c.last;base=c.frames;}
      if(c.last-first>1200){
        $("fps").textContent=((c.frames-base)*1000/(c.last-first)).toFixed(1)+" 帧/秒";
        first=c.last;base=c.frames;
      }
      $("stamp").textContent=timeLabel(startedAt+c.last-started);
      $("last").textContent=c.frames+" 帧";
      video.requestVideoFrameCallback(frame);
    };
    video.requestVideoFrameCallback(frame);
  };
  peer.onconnectionstatechange=()=>{if(["failed","disconnected","closed"].includes(peer.connectionState))end("连接中断");};
  c.timer=setInterval(()=>{if(performance.now()-c.last>(c.frames?2000:15000))end("未收到新帧，已停止");},200);
  try{
    await peer.setLocalDescription(await peer.createOffer());
    if(peer.iceGatheringState!=="complete")await new Promise(resolve=>{
      peer.onicegatheringstatechange=()=>{if(peer.iceGatheringState==="complete")resolve();};
      setTimeout(resolve,2500);
    });
    if(live!==c)return;
    const r=await fetch("/offer",{method:"POST",headers:{"Content-Type":"application/json",
      Authorization:"Bearer "+ticket,"X-Studio":session},body:JSON.stringify(peer.localDescription)});
    if(!r.ok)throw Error();
    await peer.setRemoteDescription(await r.json());
  }catch{end("观看授权失效或连接失败，请重试");}
}
window.onblur=release;
document.onvisibilitychange=()=>{if(document.hidden)finish("页面已隐藏，观看结束");};
window.onpagehide=()=>finish("页面已退出",false);
window.onoffline=()=>finish("网络已断开");
(async()=>{
  const ticket=location.hash.slice(1);
  history.replaceState(null,"","/");
  if(!hosted){
    session=ticket?(await api("enter",{ticket})).session:sessionStorage.getItem("studio")||"";
    sessionStorage.setItem("studio",session);
  }else{
    document.querySelector("footer").textContent="飞书授权演练 · 合成画面和测试音，未连接真机";
    $("logout").hidden=false;
  }
  await run("state");
})().catch(failure);
