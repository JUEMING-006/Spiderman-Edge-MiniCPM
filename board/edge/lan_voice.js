// Explicitly requested Feishu H5 audio. Current transport is half-duplex:
// phone-to-site and site-to-phone are mutually exclusive. The server exposes
// h5-audio-v2 capability headers so a later full-duplex transport can be
// negotiated without changing the page entry or permission model.
(()=>{
  const mode=document.querySelector("[data-voice-mode]"), host=el("voiceSlot");
  const info=el("voiceInfo"), listenButton=el("listenButton"), speakButton=el("speakButton");
  const AUDIO_TRANSPORT="h5-audio-v2";
  let capabilities={speak:false,listen:false,fullDuplex:false};
  let recorder,recording=false,stopping=false,startingSpeak=false,sending=false,queue=[];
  const BATCH_BYTES=8192,FLUSH_MS=160,MAX_BATCHES=8;
  let pendingFrames=[],pendingBytes=0,flushTimer=0,slowDrops=false;
  let turn=0,speakTurn=0,listenTurn=0,uplinkSeq=0,downlinkSeq=0;
  let direction="idle",limit,controller,ended=false,audioContext,playUntil=0,talkReady=false;
  let playbackStarted=false,sources=new Set();
  let recordingLock=false;
  let frameTimer=0,blurTimer=0;
  mode.textContent="现场音频已授权 · 半双工";
  mode.hidden=false;
  el("note").textContent="受控私网连接 · 听现场与说话互斥 · 录像需主动开始";
  const failed=message=>{if(!ended) info.textContent=message;};
  function send(op,body,signal,id=turn,after=0){
    return fetch(op,{method:"POST",cache:"no-store",credentials:"omit",redirect:"error",
      headers:{"X-Viewer":token,"X-Turn":String(id),"X-After":String(after)},
      signal,body,keepalive:op==="mute"});
  }
  function pcmFromFrame(input){
    const bytes=input instanceof Uint8Array?input:new Uint8Array(input);
    if(bytes.byteLength<12 || bytes[0]!==82 || bytes[1]!==73 || bytes[2]!==70
          || bytes[3]!==70 || bytes[8]!==87 || bytes[9]!==65 || bytes[10]!==86
          || bytes[11]!==69) return bytes;
    const view=new DataView(bytes.buffer,bytes.byteOffset,bytes.byteLength);
    let offset=12;
    while(offset+8<=bytes.byteLength){
      const id=String.fromCharCode(bytes[offset],bytes[offset+1],bytes[offset+2],bytes[offset+3]);
      const size=view.getUint32(offset+4,true);
      if(id==="data"){
        const start=offset+8;
        const end=size===0||size===0xffffffff
          ?bytes.byteLength:Math.min(bytes.byteLength,start+size);
        return bytes.subarray(start,end);
      }
      offset+=8+size+(size&1);
    }
    return new Uint8Array(0);
  }
  function clearPending(){
    clearTimeout(flushTimer);
    pendingFrames=[];pendingBytes=0;slowDrops=false;
  }
  function flushSpeechFrames(){
    clearTimeout(flushTimer);
    if(!pendingBytes || !recording || direction!=="phone" || !talkReady) return;
    const joined=new Uint8Array(pendingBytes);
    let offset=0;
    for(const frame of pendingFrames){joined.set(frame,offset);offset+=frame.byteLength;}
    pendingFrames=[];pendingBytes=0;
    for(let start=0;start<joined.byteLength;start+=BATCH_BYTES){
      let part=joined.subarray(start,Math.min(joined.byteLength,start+BATCH_BYTES));
      if(part.byteLength&1) part=part.subarray(0,part.byteLength-1);
      if(!part.byteLength) continue;
      if(queue.length>=MAX_BATCHES){
        queue.shift();
        slowDrops=true;
      }
      queue.push(part.slice());
    }
    if(slowDrops) info.textContent="网络较慢，已丢弃过期语音并保持实时";
    pump(speakTurn);
  }
  function armFrameTimer(id,ms,message){
    clearTimeout(frameTimer);
    frameTimer=setTimeout(()=>{
      if(speakTurn!==id || !recording || uplinkSeq>0) return;
      stopSpeaking();
      failed(message);
    },ms);
  }
  function resetSpeakButton(){
    clearTimeout(frameTimer);
    startingSpeak=sending=false;
    const stoppingNow=recording||stopping;
    speakButton.disabled=stoppingNow || recordingLock || !capabilities.speak;
    speakButton.textContent=stoppingNow?"正在停止…":"开始说话";
    if(stoppingNow) speakButton.dataset.state="stopping";
    else delete speakButton.dataset.state;
  }
  function resetListenButton(){
    listenButton.disabled=recordingLock || !capabilities.listen;
    listenButton.textContent="听现场";
    delete listenButton.dataset.state;
  }
  function stopSpeaking(final=false){
    const id=speakTurn;
    let muted=Promise.resolve();
    speakTurn=0;
    clearTimeout(limit);
    clearTimeout(frameTimer);
    queue=[];
    clearPending();
    talkReady=false;
    if(controller){const old=controller;controller=null;old.abort();}
    if(id && token) muted=send("mute",undefined,undefined,id).catch(()=>{});
    let stopFailed=false;
    if(recording){
      stopping=true;
      try{recorder.stop();}catch{
        recording=false;stopping=false;stopFailed=true;
      }
    }
    resetSpeakButton();
    if(direction==="phone") direction="idle";
    if(stopFailed){
      if(!final && !listenTurn && !ended) failed("未能暂停手机录音，请重试。");
    }else if(!final && !listenTurn && !ended) failed("已暂停说话");
    return muted;
  }
  function stopListening(final=false){
    const id=listenTurn;
    let muted=Promise.resolve();
    listenTurn=0;
    if(id && token) muted=send("mute",undefined,undefined,id).catch(()=>{});
    if(controller){const old=controller;controller=null;old.abort();}
    stopSources();
    if(audioContext){const old=audioContext;audioContext=null;old.close().catch(()=>{});}
    playbackStarted=false;
    resetListenButton();
    if(direction==="site") direction="idle";
    if(!final && !speakTurn && !ended) failed("已停止听现场");
    return muted;
  }
  function stopVoiceAudio(final=false){
    const muted=[stopSpeaking(final),stopListening(final)];
    if(final){
      clearTimeout(blurTimer);
      ended=true;
      info.hidden=listenButton.hidden=speakButton.hidden=host.hidden=true;
      el("note").textContent="";
    }
    return Promise.all(muted);
  }
  window.stopVoiceAudio=stopVoiceAudio;
  window.setVoiceLock=locked=>{
    recordingLock=!!locked;
    if(recordingLock) stopVoiceAudio(false);
    speakButton.disabled=recordingLock || recording || stopping || !capabilities.speak;
    listenButton.disabled=recordingLock || !capabilities.listen;
    if(!recordingLock && !ended && !speakTurn && !listenTurn
          && (capabilities.listen || capabilities.speak))
      info.textContent="听现场与说话互斥，点击即可开始";
  };
  async function pump(id){
    if(sending) return;
    sending=true;
    try{
      while(queue.length && id===speakTurn && recording && talkReady && direction==="phone"
            && !ended && active && !document.hidden){
        const bytes=queue.shift();
        const r=await send("pcm",bytes,controller.signal,id,uplinkSeq+1);
        if(id!==speakTurn || !recording) return;
        if(!r.ok){
          stopSpeaking();
          failed("音频中断 · "+r.status+" · "+bytes.byteLength+" 字节");
          return;
        }
        uplinkSeq++;
        if(uplinkSeq===1 || uplinkSeq%8===0) info.textContent="正在说话 · 已发送 "+uplinkSeq+" 段";
      }
    }catch{
      if(recording && speakTurn===id){stopSpeaking();failed("语音连接中断");}
    }finally{
      sending=false;
      if(queue.length && speakTurn===id && recording && talkReady && direction==="phone"
            && !ended && active && !document.hidden) pump(id);
    }
  }
  async function startSpeaking(){
    if(!capabilities.speak || startingSpeak || recording || stopping || direction==="phone"
          || recordingLock || !active || ended || document.hidden) return;
    if(listenTurn) stopListening();
    const id=++turn;
    speakTurn=id;
    direction="phone";
    uplinkSeq=0;
    queue=[];
    clearPending();
    talkReady=false;
    controller=new AbortController();
    startingSpeak=true;
    speakButton.textContent="准备中…";
    speakButton.dataset.state="speaking";
    info.textContent="首次使用请允许飞书使用麦克风。";
    limit=setTimeout(()=>{if(speakTurn===id) stopSpeaking();},60000);
    try{
      recording=true;
      recorder.start({duration:60000,sampleRate:16000,numberOfChannels:1,format:"wav",frameSize:2});
      armFrameTimer(id,15000,"等待手机麦克风授权或启动超时。请允许麦克风后重试。");
    }catch(e){
      if(id===speakTurn && !ended){
        clearTimeout(limit);
        stopSpeaking();
        const code=Number(e && (e.errno || e.errorCode)) || "";
        failed("未能开启说话"+(code?" · "+code:"")+"，请核对连接、授权与麦克风权限。");
      }
    }
  }
  function stopSources(){
    for(const source of sources){try{source.stop();}catch{}}
    sources.clear();
    playUntil=0;
  }
  function playPcm(buffer){
    if(!audioContext || !buffer || buffer.byteLength<2) return;
    const samples=Math.floor(buffer.byteLength/2);
    const decoded=audioContext.createBuffer(1,samples,16000);
    const target=decoded.getChannelData(0);
    const view=new DataView(buffer);
    for(let i=0;i<samples;i++) target[i]=view.getInt16(i*2,true)/32768;
    const now=audioContext.currentTime;
    if(!playbackStarted){
      playUntil=now+0.5;
      playbackStarted=true;
    }else if(playUntil<now+0.05){
      // One late frame must not insert another half-second pause.
      stopSources();
      playUntil=now+0.15;
    }else if(playUntil>now+1.6){
      // Too much backlog: jump back to live instead of drifting forever.
      stopSources();
      playUntil=now+0.25;
    }
    const source=audioContext.createBufferSource();
    source.buffer=decoded;
    source.connect(audioContext.destination);
    sources.add(source);
    source.onended=()=>sources.delete(source);
    source.start(playUntil);
    playUntil+=decoded.duration;
  }
  async function pollListening(id){
    while(listenTurn===id && direction==="site" && active && !ended && !document.hidden){
      let r;
      try{r=await send("ear",undefined,controller.signal,id,downlinkSeq);}
      catch{
        if(listenTurn===id && !ended){stopListening();failed("听现场连接中断");}
        return;
      }
      if(listenTurn!==id || ended) return;
      if(r.status===204){
        await new Promise(ok=>setTimeout(ok,30));
        continue;
      }
      if(!r.ok){
        stopListening();
        failed("听现场已停止 · "+r.status);
        return;
      }
      const seq=Number(r.headers.get("X-Audio")) || downlinkSeq+1;
      const bytes=await r.arrayBuffer();
      if(listenTurn!==id || seq<=downlinkSeq) continue;
      downlinkSeq=seq;
      playPcm(bytes);
      if(downlinkSeq===1 || downlinkSeq%16===0)
        info.textContent="正在听现场 · 已接收 "+downlinkSeq+" 段";
    }
  }
  async function startListening(){
    if(!capabilities.listen || listenTurn || direction==="site" || recordingLock
          || !active || ended || document.hidden) return;
    if(speakTurn || startingSpeak || recording || stopping) stopSpeaking();
    const AudioCtor=window.AudioContext || window.webkitAudioContext;
    if(!AudioCtor){failed("当前飞书客户端不支持现场音频播放");return;}
    try{
      audioContext=new AudioCtor();
      await audioContext.resume();
    }catch{failed("当前客户端未允许播放音频");audioContext=null;return;}
    const id=++turn;
    listenTurn=id;
    direction="site";
    downlinkSeq=0;
    playUntil=0;
    controller=new AbortController();
    listenButton.textContent="正在连接…";
    listenButton.dataset.state="listening";
    info.textContent="正在请求听现场…";
    let r;
    try{r=await send("listen",undefined,controller.signal,id);}
    catch{
      if(listenTurn===id){stopListening();failed("未能开启听现场");}
      return;
    }
    if(listenTurn!==id || ended) return;
    if(!r.ok){
      stopListening();
      failed("未能开启听现场，请核对授权与连接。");
      return;
    }
    listenButton.textContent="停止听现场";
    info.textContent="正在听现场";
    pollListening(id);
  }
  function initRecorder(){
    if(ended || recorder) return;
    try{
      recorder=window.tt.getRecorderManager();
      recorder.onStart(()=>{
        if(!recording || direction!=="phone" || ended || document.hidden){
          try{recorder.stop();}catch{}
          return;
        }
        const id=speakTurn;
        startingSpeak=false;
        speakButton.textContent="暂停说话";
        speakButton.dataset.state="speaking";
        info.textContent="正在连接板端扬声器…";
        armFrameTimer(id,6000,"飞书录音已启动，但未收到手机音频帧。请核对麦克风权限后重试。");
        send("talk",undefined,controller.signal,id).then(r=>{
          if(id!==speakTurn || !recording) return;
          if(!r.ok) throw Error();
          talkReady=true;
          info.textContent="正在说话 · 等待手机音频…";
          armFrameTimer(id,6000,"飞书录音已启动，但未收到手机音频帧。请核对麦克风权限后重试。");
          flushSpeechFrames();
        }).catch(()=>{
          if(id===speakTurn && recording){
            stopSpeaking();
            failed("未能开启说话，请核对连接与授权。");
          }
        });
      });
      recorder.onFrameRecorded(res=>{
        if(!recording || direction!=="phone" || ended || !active || document.hidden) return;
        if(!res || !res.frameBuffer || !res.frameBuffer.byteLength) return;
        clearTimeout(frameTimer);
        // Native recorders may reuse frameBuffer after the callback returns.
        const frame=pcmFromFrame(res.frameBuffer).slice();
        if(!frame.byteLength) return;
        pendingFrames.push(frame);
        pendingBytes+=frame.byteLength;
        while(pendingBytes>96000 && pendingFrames.length>1){
          pendingBytes-=pendingFrames.shift().byteLength;
        }
        if(pendingBytes>=BATCH_BYTES) flushSpeechFrames();
        else{
          clearTimeout(flushTimer);
          flushTimer=setTimeout(flushSpeechFrames,FLUSH_MS);
        }
      });
      recorder.onStop(()=>{
        recording=false;
        stopping=false;
        clearPending();
        if(speakTurn && direction==="phone"){
          const id=speakTurn;
          speakTurn=0;
          direction="idle";
          clearTimeout(limit);
          clearTimeout(frameTimer);
          queue=[];
          if(controller){const old=controller;controller=null;old.abort();}
          if(id && token) send("mute",undefined,undefined,id).catch(()=>{});
          if(!ended) info.textContent="已停止说话";
        }
        resetSpeakButton();
      });
      recorder.onError(res=>{
        if(speakTurn) stopSpeaking();
        const code=Number(res && (res.errno || res.errorCode)) || "";
        const detail=res && typeof res.errString==="string" ? " · "+res.errString.slice(0,60) : "";
        failed("飞书未能采音"+(code?" · "+code:"")+detail+"，请核对手机麦克风权限。");
      });
      resetSpeakButton();
    }catch{
      capabilities.speak=false;
      speakButton.hidden=true;
      if(capabilities.listen) info.textContent="点击「听现场」接收板端声音";
    }
  }
  function showCapabilities(){
    listenButton.hidden=!capabilities.listen;
    speakButton.hidden=!capabilities.speak;
    resetListenButton();
    resetSpeakButton();
    info.hidden=!(capabilities.listen || capabilities.speak);
    host.hidden=!(capabilities.listen || capabilities.speak);
    mode.textContent=capabilities.fullDuplex?"现场音频已授权 · 全双工":"现场音频已授权 · 半双工";
    if(capabilities.listen || capabilities.speak) info.textContent="听现场与说话互斥，点击即可开始";
  }
  listenButton.onclick=()=>{if(listenTurn) stopListening();else startListening();};
  speakButton.onclick=()=>{if(speakTurn) stopSpeaking();else startSpeaking();};
  listenButton.oncontextmenu=speakButton.oncontextmenu=e=>e.preventDefault();
  // A microphone permission sheet blurs the webview for as long as the user
  // needs. Only a really hidden page stops audio here; visibilitychange and
  // the server heartbeat still end a real background switch immediately.
  window.addEventListener("blur",()=>{
    clearTimeout(blurTimer);
    blurTimer=setTimeout(()=>{
      if(document.hidden) stopVoiceAudio(false);
    },1500);
  });
  window.addEventListener("focus",()=>clearTimeout(blurTimer));
  document.addEventListener("visibilitychange",()=>{if(document.hidden) stopVoiceAudio(false);});
  window.prepareVoice=async()=>{
    if(ended) return;
    host.hidden=false;
    info.hidden=false;
    info.textContent="正在验证飞书网页音频权限…";
    let stage="读取板端音频组件";
    try{
      if(location.search) history.replaceState(null,"",location.pathname);
      if(!window.h5sdk || typeof window.h5sdk.config!=="function"){
        const sdk=document.createElement("script");
        sdk.src="h5-sdk.js";
        sdk.integrity="sha384-luCqj4GTsz9CSeBaA0JhzgduqYlKPhfonLYtC7j5/psrnsd3Jwo6J26grVTGRSDX";
        sdk.crossOrigin="anonymous";
        await new Promise((ok,fail)=>{sdk.onload=ok;sdk.onerror=fail;document.head.append(sdk);});
      }
      if(!window.h5sdk || typeof window.h5sdk.config!=="function") return failed("飞书网页组件未初始化");
      stage="获取网页签名";
      let r;
      for(let i=0;i<25 && !ended;i++){
        r=await send("config");
        if(r.status!==202) break;
        await new Promise(ok=>setTimeout(ok,400));
      }
      if(ended) return;
      if(r.status!==200) return failed("板端未取得飞书网页票据，请检查应用配置。");
      capabilities={
        speak:r.headers.get("X-Speak")==="1",
        listen:r.headers.get("X-Listen")==="1",
        fullDuplex:r.headers.get("X-Full-Duplex")==="1"
      };
      if(r.headers.get("X-Audio-Transport")!==AUDIO_TRANSPORT)
        return failed("当前客户端与板端音频协议不一致");
      showCapabilities();
      if(!capabilities.speak) return;
      const config=await r.json();
      if(ended) return;
      stage="调用飞书鉴权";
      const fail=e=>{
        const code=Number(e && (e.errno || e.errorCode)) || "";
        capabilities.speak=false;
        speakButton.hidden=true;
        if(capabilities.listen) info.textContent="飞书录音不可用，仍可点击「听现场」";
        else failed("请核对 H5 可信域名 "+location.host+" "+code);
      };
      if(typeof window.h5sdk.error==="function") window.h5sdk.error(fail);
      window.h5sdk.config({...config,jsApiList:["getRecorderManager"],onSuccess:initRecorder,onFail:fail});
      setTimeout(()=>{if(!recorder && capabilities.speak) fail();},7000);
    }catch{failed(stage+"失败，请结束查看后重试。");}
  };
})();
