// Operator-started, bounded recording controls for the Feishu private-chat
// page. The board owns consent, hardware, timing, muxing and one-time upload.
(()=>{
  const slot=el("recordSlot"), statusText=el("recordStatus");
  const info=el("recordInfo"), start=el("recordStart"), stop=el("recordStop");
  const cancel=el("recordCancel"), choices=[...document.querySelectorAll("[data-record-seconds]")];
  const codes={
    backend_unavailable:"录像设备启动失败，请检查占用",
    capture_failed:"录像采集中断，未发送",
    finalize_failed:"录像封装失败，未发送",
    audio_missing:"未取得现场声音，未发送",
    video_missing:"未取得摄像头画面，未发送",
    too_large:"录像超过大小限制，未发送",
    too_short:"录像时间过短，已取消",
    invalid_duration:"录像时长无效",
    invalid_file:"录像文件校验失败，未发送",
    size_mismatch:"录像文件校验失败，未发送",
    not_permitted:"当前授权不允许带声录像",
    authorization_changed:"授权已变化，录像已取消",
    page_disconnected:"页面连接中断，录像已取消",
    closed:"查看已结束，录像已取消",
    cleanup_failed:"临时文件清理失败，请检查设备",
    cancel_failed:"录像设备未释放，请检查设备",
    unknown:"发送结果未知，未自动重试",
    failed:"录像发送失败，未自动重试",
  };
  let pollTimer, busy=false, requested=false, startHold=false, startHoldUntil=0;
  let current={available:false,active:false,state:"idle"}, seconds=15;

  function lock(locked){
    if(window.setVoiceLock) window.setVoiceLock(locked);
    el("warn").disabled=locked || !active;
    el("volDown").disabled=locked || !active;
    el("volUp").disabled=locked || !active;
  }
  function paint(value){
    current=value || current;
    const state=current.state || "idle";
    const running=state==="recording";
    const pending=state==="starting" || state==="ready" || state==="uploading";
    const holdingPreview=running || pending || state==="release_required";
    if(startHold && (holdingPreview || Date.now()>=startHoldUntil)) startHold=false;
    if(running || pending) requested=true;
    else if(["complete","failed","unknown","cancelled","release_required","cleanup_required"].includes(state))
      requested=false;
    slot.hidden=!active;
    slot.dataset.state=state;
    start.hidden=running || pending;
    stop.hidden=!running;
    cancel.hidden=!running;
    choices.forEach(button=>{
      button.disabled=running || pending || busy || !current.available;
      button.setAttribute("aria-pressed",String(Number(button.dataset.recordSeconds)===seconds));
    });
    start.disabled=running || pending || busy || !current.available;
    stop.disabled=cancel.disabled=busy || !running;
    lock(running || pending);
    if(window.setPreviewPaused) window.setPreviewPaused(startHold || holdingPreview);
    if(running){
      const remaining=Math.max(0,Math.ceil((current.remainingMs || 0)/1000));
      statusText.textContent="正在录像 · 约 "+remaining+" 秒";
      info.textContent="正在采集摄像头和现场声音。停止后封装并发送到原私聊。";
    }else if(pending){
      statusText.textContent=state==="starting"?"正在启动录像":
        state==="ready"?"正在封装":"正在上传";
      info.textContent="请保持页面在前台。发送结果以飞书平台回执为准。";
    }else if(state==="complete"){
      statusText.textContent="录像已发送";
      info.textContent="飞书平台已受理，不代表手机已经收到或播放。可重新选择时长。";
    }else if(state==="unknown" || state==="failed"){
      statusText.textContent=codes[current.code] || codes[state] || "录像未发送";
      info.textContent="为防重复，本次不会自动重试。可重新申请一段新录像。";
    }else if(state==="cancelled"){
      statusText.textContent="录像已取消";
      info.textContent="未完成的录像已删除，没有发送到飞书。";
    }else if(state==="release_required" || state==="cleanup_required"){
      statusText.textContent=codes[current.code] || "设备仍需处理";
      info.textContent="当前不能开始新录像，请结束查看并检查松果 CAM。";
    }else if(current.available){
      statusText.textContent="带现场声音 · 最长 60 秒";
      info.textContent=current.message || "只有你主动点击才开始；离开页面会取消且不发送。";
    }else{
      statusText.textContent="暂不可用";
      info.textContent=current.message || "需要待机查看，以及回图、连线、现场回话授权。";
    }
  }
  async function post(op, body){
    return fetch(op,{method:"POST",cache:"no-store",credentials:"omit",redirect:"error",
      headers:{"X-Viewer":token,"Content-Type":"text/plain"},body,
      keepalive:op==="record/cancel"});
  }
  async function refresh(){
    clearTimeout(pollTimer);
    if(!active || !token || document.hidden){slot.hidden=true;return;}
    try{
      const r=await post("record/status");
      if(!active) return;
      if(!r.ok) throw Error();
      paint(await r.json());
      const fast=current.state==="recording" || current.state==="ready" || current.state==="uploading";
      pollTimer=setTimeout(refresh,fast?350:1200);
    }catch{
      if(active){
        statusText.textContent="录像状态连接中断";
        info.textContent="正在取消本次录像；不会上传未完成文件。";
        pollTimer=setTimeout(refresh,1000);
      }
    }
  }
  async function command(op, body){
    if(busy || !active || !token || (document.hidden && op!=="record/cancel")) return;
    busy=true;paint(current);
    try{
      const r=await post(op,body);
      if(r.status===202){
        if(op==="record/start"){
          requested=true;
          statusText.textContent="正在启动录像…";
          info.textContent="正在独占摄像头和麦克风，请稍候。";
        }else if(op==="record/stop" || op==="record/cancel") requested=false;
        await refresh();
      }else if(active){
        if(op==="record/start") startHold=false;
        statusText.textContent=r.status===409?"录像状态已变化，请稍候":
          r.status===403?"当前授权不允许带声录像":"录像操作未接受";
      }
    }catch{
      if(op==="record/start") startHold=false;
      if(active) statusText.textContent="录像操作失败，请检查连接";
    }finally{busy=false;paint(current);}
  }
  choices.forEach(button=>button.onclick=()=>{
    if(busy || current.active) return;
    seconds=Number(button.dataset.recordSeconds);
    paint(current);
  });
  start.onclick=async()=>{
    if(busy || current.active || !active || !token || document.hidden) return;
    startHold=true;
    startHoldUntil=Date.now()+6000;
    if(window.setPreviewPaused) window.setPreviewPaused(true);
    if(window.stopVoiceAudio) await Promise.resolve(window.stopVoiceAudio(false));
    command("record/start",String(seconds));
  };
  stop.onclick=()=>command("record/stop");
  cancel.onclick=()=>command("record/cancel");
  window.prepareRecording=()=>{
    slot.hidden=false;
    paint(current);
    refresh();
  };
  window.stopRecordingUI=()=>{
    clearTimeout(pollTimer);
    requested=false;
    startHold=false;
    slot.hidden=true;
    slot.dataset.state="";
  };
  window.addEventListener("blur",()=>{
    if(requested || startHold || current.state==="recording") command("record/cancel");
  });
  document.addEventListener("visibilitychange",()=>{
    if(document.hidden && current.state==="recording") command("record/cancel");
  });
})();
