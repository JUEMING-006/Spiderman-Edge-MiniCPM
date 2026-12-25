// Only included for the explicitly requested, locally authorized H5 speaker.
(()=>{
  const mode=document.querySelector("[data-voice-mode]"), host=el("voiceSlot");
  mode.textContent="飞书网页语音已授权";
  mode.hidden=false;
  el("note").textContent="仅在受控私网使用。点击「开始说话」打开麦克风，再次点击「暂停说话」停止；单次最多 60 秒。";
  const button=document.createElement("button"), info=document.createElement("p");
  button.type="button";
  button.textContent="开始说话";
  button.hidden=button.disabled=info.hidden=true;
  info.setAttribute("role","status");
  host.append(button,info);
  host.hidden=false;
  let recorder,recording=false,stopping=false,starting=false,sending=false,queue=[],turn=0,seq=0,limit,controller,ended=false;
  const failed=msg=>{if(!ended) info.textContent=msg;};
  function send(op,body,signal){
    return fetch(op,{method:"POST",cache:"no-store",credentials:"omit",redirect:"error",
      headers:{"X-Viewer":token,"X-Turn":String(turn),"X-After":String(seq)},
      signal,body,keepalive:op==="mute"});
  }
  function stop(final=false){
    if(final){
      ended=true;
      info.hidden=button.hidden=true;
      host.hidden=true;
      el("note").textContent="";
    }
    if(!recording && !starting) return;
    clearTimeout(limit);
    starting=false;
    queue=[];
    if(controller){const c=controller;controller=null;c.abort();}
    if(token) send("mute").catch(()=>{});
    if(recording){
      stopping=true;
      button.textContent="正在暂停…";
      try{recorder.stop();}catch{
        recording=false;stopping=false;button.disabled=false;
        failed("请结束查看后重试");
      }
    }else{
      button.disabled=false;
      button.textContent="开始说话";
      delete button.dataset.state;
      failed("已暂停 · 已发送 "+seq+" 个音频片段");
    }
  }
  window.stopSpeaking=stop;
  async function start(){
    if(recording || starting || !active || ended || button.disabled || document.hidden) return;
    const id=++turn;
    seq=0;starting=true;sending=false;queue=[];stopping=false;
    controller=new AbortController();
    button.textContent="准备中…";
    button.dataset.state="starting";
    info.textContent="首次使用请允许飞书使用麦克风。";
    limit=setTimeout(()=>stop(),60000);
    try{
      const r=await send("talk",undefined,controller.signal);
      if(id!==turn || ended || !starting) return;
      if(!r.ok || document.hidden) throw Error();
      starting=false;recording=true;
      recorder.start({duration:60000,sampleRate:16000,numberOfChannels:1,format:"wav",frameSize:2});
    }catch{
      if(id===turn && !ended && !stopping){
        starting=false;recording=false;clearTimeout(limit);button.disabled=false;button.textContent="开始说话";
        delete button.dataset.state;
        failed("未能开启说话，请核对连接与授权。");
      }
    }
  }
  async function pump(id){
    if(sending) return;
    sending=true;
    try{
      while(queue.length && id===turn && recording && !stopping && !ended && active && !document.hidden){
        const bytes=queue.shift();
        const r=await send("pcm",bytes,controller.signal);
        if(id!==turn || !recording) return;
        if(!r.ok){
          stop();failed("音频中断 · "+r.status+" · "+bytes.byteLength+" 字节");
          return;
        }
        seq++;
        if(seq===1 || seq%8===0) info.textContent="正在传音 · 已接收 "+seq+" 段";
      }
    }catch{
      if(recording && turn===id && !stopping){stop();failed("语音连接中断");}
    }finally{
      sending=false;
      if(queue.length && id===turn && recording && !stopping && !ended && active && !document.hidden){
        pump(id);
      }
    }
  }
  function ready(){
    if(ended || recorder) return;
    try{
      recorder=window.tt.getRecorderManager();
      recorder.onStart(()=>{
        if(!recording || stopping || ended || document.hidden){try{recorder.stop();}catch{}return;}
        button.textContent="暂停说话";
        button.dataset.state="speaking";
        info.textContent="正在说话 · 再次点击暂停";
      });
      recorder.onFrameRecorded(res=>{
        if(!recording || stopping || ended || !active || document.hidden) return;
        const bytes=res.frameBuffer;
        if(!bytes || !bytes.byteLength) return;
        if(queue.length>=64){
          stop();failed("网络较慢，语音已暂停，请稍后重试");
          return;
        }
        queue.push(bytes);
        pump(turn);
      });
      recorder.onStop(()=>{
        recording=false;stopping=false;
        if(!ended){button.disabled=false;button.textContent="开始说话";delete button.dataset.state;info.textContent="已暂停 · 点击「开始说话」继续";}
      });
      recorder.onError(()=>{
        recording=false;stopping=false;starting=false;queue=[];clearTimeout(limit);
        if(controller){const c=controller;controller=null;c.abort();}
        if(!ended){button.disabled=false;button.textContent="开始说话";delete button.dataset.state;}
        if(token) send("mute").catch(()=>{});
        failed("飞书未能采音，请核对手机麦克风权限。");
      });
      button.disabled=false;
      button.textContent="开始说话";
      delete button.dataset.state;
      info.textContent="点击开始说话，再次点击暂停 · 单次最多 60 秒";
    }catch{failed("当前飞书客户端未提供网页录音接口");}
  }
  button.onclick=()=>{if(recording || starting) stop();else start();};
  button.oncontextmenu=e=>e.preventDefault();
  window.addEventListener("blur",()=>{if(recording || starting) stop();});
  window.prepareVoice=async()=>{
    if(ended) return;
    button.hidden=info.hidden=false;
    info.textContent="正在验证飞书网页录音权限…";
    let stage="读取板端录音组件";
    try{
      if(location.search) history.replaceState(null,"",location.pathname);
      if(!window.h5sdk || typeof window.h5sdk.config!=="function"){
        const sdk=document.createElement("script");
        sdk.src="h5-sdk.js";
        sdk.integrity="sha384-luCqj4GTsz9CSeBaA0JhzgduqYlKPhfonLYtC7j5/psrnsd3Jwo6J26grVTGRSDX";
        sdk.crossOrigin="anonymous";
        await new Promise((ok,fail)=>{sdk.onload=ok;sdk.onerror=fail;document.head.append(sdk);});
      }
      if(!window.h5sdk || typeof window.h5sdk.config!=="function") return failed("飞书录音组件未初始化");
      stage="获取网页签名";
      let r;
      for(let i=0;i<25 && !ended;i++){
        r=await send("config");
        if(r.status!==202) break;
        await new Promise(ok=>setTimeout(ok,400));
      }
      if(ended) return;
      if(r.status!==200) return failed("板端未取得飞书网页票据，请检查应用配置。");
      const config=await r.json();
      if(ended) return;
      stage="调用飞书鉴权";
      const fail=e=>{
        const code=Number(e && (e.errno || e.errorCode)) || "";
        failed("请核对 H5 可信域名 "+location.host+" "+code);
      };
      if(typeof window.h5sdk.error==="function") window.h5sdk.error(fail);
      window.h5sdk.config({...config,jsApiList:["getRecorderManager"],onSuccess:ready,onFail:fail});
      setTimeout(()=>{if(!recorder && info.textContent.includes("正在验证")) fail();},7000);
    }catch{failed(stage+"失败，请结束查看后重试。");}
  };
})();
