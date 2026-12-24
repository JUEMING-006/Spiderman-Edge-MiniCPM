package cn.spiderman.edgewatch;

import android.Manifest;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.*;
import android.graphics.drawable.GradientDrawable;
import android.media.*;
import android.os.*;
import android.text.InputType;
import android.view.*;
import android.widget.*;
import java.io.*;
import java.nio.ByteBuffer;
import java.util.concurrent.Executors;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.RejectedExecutionException;

public final class Viewer extends Activity {
    public static final long FIRST_FRAME_TIMEOUT_MS = 12000L;
    private static final long STALL_TIMEOUT_MS = 2000L;
    private static final long WATCHDOG_MS = 200L;
    private static final String MIC_UNAVAILABLE = "已静音 · 手机麦克风不可用";
    private static final String FOCUS_UNAVAILABLE = "已静音 · 音频焦点不可用";

    private final int bg=0xff0c151f, card=0xff1b2b3b, mint=0xff6ee2c8, muted=0xffb6c7da;
    private LinearLayout body, audioPanel;
    private TextView state, stats, countdown, audioTitle, audioNow, audioHint;
    private Button open, talk;
    private EditText code;
    private ImageView image;
    private volatile Session current;
    private volatile boolean pressed;
    private volatile int turn;
    private int gesture;
    private final ExecutorService control=Executors.newSingleThreadExecutor();
    private long first,last,connectedAt;
    private int frames;
    private boolean connected, siteActive, busyNotice;
    private String muteReason;
    private volatile boolean windowFocused=true;
    private volatile boolean audioSuppressed;

    private final Object micLock=new Object();
    private AudioRecord activeRecorder;
    private final Object playbackLock=new Object();
    private AudioTrack player;
    private AudioManager audioManager;
    private AudioFocusRequest focusRequest;
    private final Object focusLock=new Object();
    private final Object focusRequestLock=new Object();
    private boolean focusHeld, focusRequested;

    private int dp(int n) { return Math.round(n*getResources().getDisplayMetrics().density); }
    private void add(View v, int h, float weight) {
        LinearLayout.LayoutParams p=new LinearLayout.LayoutParams(-1,h,weight);
        p.setMargins(0,dp(6),0,dp(6));
        body.addView(v,p);
    }
    private void style(View v,int color) {
        GradientDrawable shape=new GradientDrawable();
        shape.setColor(color);
        shape.setCornerRadius(dp(14));
        v.setBackground(shape);
    }
    private TextView label(String text,int size,int color) {
        TextView t=new TextView(this);
        t.setTextSize(size); t.setTextColor(color); t.setText(text);
        add(t,-2,0); return t;
    }
    private Button button(String text,boolean active) {
        Button b=new Button(this);
        b.setText(text); b.setTextSize(16); b.setTextColor(active?bg:Color.WHITE);
        style(b,active?mint:card); add(b,dp(52),0); return b;
    }
    public void onCreate(Bundle saved) {
        super.onCreate(saved);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        body=new LinearLayout(this);
        body.setOrientation(LinearLayout.VERTICAL); body.setBackgroundColor(bg);
        body.setPadding(dp(20),dp(32),dp(20),dp(32));
        body.setOnApplyWindowInsetsListener((v,i)->{
            v.setPadding(dp(20),dp(14)+i.getSystemWindowInsetTop(),dp(20),dp(12)+i.getSystemWindowInsetBottom());
            return i;
        });
        setContentView(body);
        label("松果现场",26,Color.WHITE).setTypeface(Typeface.DEFAULT_BOLD);
        state=label("与松果 CAM 连接同一 Wi-Fi",15,mint);
        countdown=label("",14,muted);
        countdown.setVisibility(View.GONE);
        image=new ImageView(this); image.setScaleType(ImageView.ScaleType.FIT_CENTER);
        style(image,0xff050b11); add(image,0,1);

        audioPanel=new LinearLayout(this);
        audioPanel.setOrientation(LinearLayout.VERTICAL);
        audioPanel.setGravity(Gravity.CENTER);
        audioPanel.setPadding(dp(18),dp(24),dp(18),dp(24));
        style(audioPanel,card);
        audioTitle=new TextView(this);
        audioTitle.setTextSize(28); audioTitle.setTextColor(Color.WHITE);
        audioTitle.setTypeface(Typeface.DEFAULT_BOLD); audioTitle.setGravity(Gravity.CENTER);
        audioNow=new TextView(this);
        audioNow.setTextSize(22); audioNow.setTextColor(mint); audioNow.setGravity(Gravity.CENTER);
        audioNow.setPadding(0,dp(18),0,dp(12));
        audioHint=new TextView(this);
        audioHint.setTextSize(15); audioHint.setTextColor(muted); audioHint.setGravity(Gravity.CENTER);
        audioPanel.addView(audioTitle);
        audioPanel.addView(audioNow);
        audioPanel.addView(audioHint);
        add(audioPanel,0,1);
        audioPanel.setVisibility(View.GONE);

        stats=label("在飞书点「查看现场」，将回复分享到松果现场，或复制后粘贴。",14,muted);
        code=new EditText(this); code.setHint("在这里粘贴一次性连接信息");
        code.setInputType(InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_VARIATION_PASSWORD);
        code.setSaveEnabled(false); code.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_NO);
        code.setSingleLine(); style(code,card); code.setPadding(dp(14),0,dp(14),0);
        add(code,dp(52),0);
        open=button("连接现场",true);

        audioManager=(AudioManager)getSystemService(AUDIO_SERVICE);
        AudioAttributes attributes=new AudioAttributes.Builder()
            .setUsage(AudioAttributes.USAGE_MEDIA)
            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
            .build();
        focusRequest=new AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT)
            .setAudioAttributes(attributes)
            .setWillPauseWhenDucked(true)
            .setOnAudioFocusChangeListener(this::onAudioFocusChange, new Handler(Looper.getMainLooper()))
            .build();

        Intent incoming=getIntent();
        if (Intent.ACTION_SEND.equals(incoming.getAction())) {
            setIntent(new Intent());
            if (saved==null && (incoming.getFlags() & Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY)==0) {
                Session.Ticket shared=null;
                try {
                    if ("text/plain".equals(incoming.getType()))
                        shared=Session.parseTicket(incoming.getCharSequenceExtra(Intent.EXTRA_TEXT));
                } catch (RuntimeException ignored) {}
                if (shared!=null && !shared.isLoopback()) {
                    code.setText(shared.line);
                    state.setText("待连接 · "+shared.address+" · "+modeName(shared));
                    stats.setText("请确认来自已绑定的飞书机器人，再点「连接现场」。");
                } else {
                    state.setText("未识别连接信息，请分享完整的机器人回复");
                }
            }
        }
        talk=button("按住说话",false); talk.setVisibility(View.GONE); talk.setEnabled(false);
        open.setOnClickListener(v->{
            if (current!=null) { finishView("已结束查看"); return; }
            Session.Ticket ticket=Session.parseTicket(code.getText());
            code.setText("");
            if (ticket==null || ticket.isLoopback()) {
                state.setText("请使用完整且未过期的局域网连接信息"); return;
            }
            Session s=new Session(ticket);
            current=s;
            prepareView(s,ticket);
            new Thread(()->receive(s,ticket)).start();
            watchdog(s);
        });
        talk.setOnTouchListener((v,event)->{
            Session s=current;
            if (s==null || !s.canPhone()) return true;
            int a=event.getActionMasked();
            if (a==MotionEvent.ACTION_DOWN && !pressed) {
                if (siteActive || busyNotice) return true;
                if (!connected) { renderStatus(s); return true; }
                if (audioSuppressed || !windowFocused) { renderStatus(s); return true; }
                if (checkSelfPermission(Manifest.permission.RECORD_AUDIO)!=PackageManager.PERMISSION_GRANTED) {
                    requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO},1);
                } else if (holdFocus()) {
                    pressed=true; turn=0; busyNotice=false; muteReason=null;
                    final int serial=++gesture;
                    send(s,new byte[]{'T'});
                    renderStatus(s);
                    talk.postDelayed(()->{if (current==s && pressed && serial==gesture) release();},10000);
                } else {
                    muteReason=FOCUS_UNAVAILABLE;
                    renderStatus(s);
                }
            } else if (a==MotionEvent.ACTION_UP || a==MotionEvent.ACTION_CANCEL
                       || event.getY()<0 || event.getY()>v.getHeight() || event.getX()<0 || event.getX()>v.getWidth())
                release();
            return true;
        });
    }
    @Override
    public void onRequestPermissionsResult(int requestCode,String[] permissions,int[] grantResults) {
        super.onRequestPermissionsResult(requestCode,permissions,grantResults);
        if (requestCode!=1) return;
        Session s=current;
        if (s==null) return;
        if (grantResults.length>0 && grantResults[0]==PackageManager.PERMISSION_GRANTED) {
            muteReason=null;
            renderStatus(s);
        } else {
            muteReason="已静音 · 未授权麦克风";
            renderStatus(s);
        }
    }
    private static String modeName(Session.Ticket t) {
        if (t.canVideo()) return "实时查看";
        return "speak".equals(t.purpose) ? "语音喊话" : "双向对讲";
    }
    private void prepareView(Session s,Session.Ticket t) {
        first=last=connectedAt=0; frames=0;
        connected=false; siteActive=false; busyNotice=false; muteReason=null;
        audioSuppressed=false; pressed=false; turn=0; gesture++;
        code.setVisibility(View.GONE); open.setText("结束查看");
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        countdown.setVisibility(View.VISIBLE);
        long remaining=t.remainingMs(System.currentTimeMillis());
        countdown.setText("剩余 "+((remaining+999)/1000)+" 秒");
        if (t.canVideo()) {
            image.setVisibility(View.VISIBLE); image.setImageDrawable(null);
            audioPanel.setVisibility(View.GONE);
            talk.setVisibility(View.GONE); resetTalkButton(s);
            state.setText("正在验证设备…");
            stats.setText("仅本次连接有效，最长 120 秒");
        } else {
            image.setVisibility(View.GONE); image.setImageDrawable(null);
            audioPanel.setVisibility(View.VISIBLE);
            boolean speak="speak".equals(t.purpose);
            audioTitle.setText(speak?"语音喊话":"双向对讲");
            audioHint.setText(speak
                ? "仅手机向现场扬声器放音，现场不会回话。\n按住下方按钮讲话，松开即停止。"
                : "双方轮流讲话：手机按住下方按钮，现场按住板端回话。\n松开即停止，单次最多 10 秒。");
            audioNow.setText("正在连接…");
            state.setText((speak?"语音喊话":"双向对讲")+"  ·  正在连接…");
            stats.setText("仅语音  ·  未录制  ·  松开即停");
            talk.setVisibility(t.canPhone()?View.VISIBLE:View.GONE);
            resetTalkButton(s);
        }
    }
    private void watchdog(Session s) {
        if (s!=current) return;
        long remaining=s.remainingMs(System.currentTimeMillis());
        if (remaining<=0) { finishView("连接已到期，请重新获取连接信息"); return; }
        countdown.setText("剩余 "+((remaining+999)/1000)+" 秒");
        if (s.canVideo()) {
            long elapsed=SystemClock.elapsedRealtime();
            if (connected && first==0 && connectedAt>0 && elapsed-connectedAt>=FIRST_FRAME_TIMEOUT_MS) {
                finishView("未能收到现场画面，已结束"); return;
            }
            if (last>0 && elapsed-last>STALL_TIMEOUT_MS) { finishView("画面中断"); return; }
        }
        body.postDelayed(()->watchdog(s),WATCHDOG_MS);
    }
    private void send(Session s,byte[] data) {
        if (control.isShutdown()) return;
        try {
            control.execute(()->{
                try { s.send(data); } catch(IOException e) { s.close(); }
            });
        } catch (RejectedExecutionException ignored) {}
    }
    private void resetTalkButton(Session s) {
        talk.setText("按住说话"); style(talk,card);
        talk.setEnabled(s!=null && s.canPhone() && !siteActive);
    }
    private void release() {
        Session s=current;
        if (s==null) return;
        stopLocalTalk(s,true);
        renderStatus(s);
    }
    private void stopLocalTalk(Session s,boolean notifyBoard) {
        boolean wasPressed=pressed;
        pressed=false; turn=0; gesture++;
        AudioRecord recorder;
        synchronized (micLock) {
            recorder=activeRecorder; activeRecorder=null;
            if (recorder!=null) {
                try { recorder.stop(); } catch (RuntimeException ignored) {}
            }
        }
        if (notifyBoard && wasPressed && s!=null && s==current) send(s,new byte[]{'X'});
        resetTalkButton(s);
    }
    private String activityText(Session s) {
        if (audioSuppressed) return "已静音 · 音频焦点丢失";
        if (!windowFocused) return "已静音 · 页面失去焦点";
        if (busyNotice) return "对方正在讲话或占线";
        if (siteActive) return "现场正在回话";
        if (turn!=0) return "正在播放手机语音";
        if (pressed) return "正在连接语音…";
        if (muteReason!=null) return muteReason;
        return "空闲";
    }
    private void renderStatus(Session s) {
        if (s==null || s!=current) return;
        String now=activityText(s);
        if (s.canVideo()) {
            if (!connected) state.setText("正在验证设备…");
            else if (frames==0 && "空闲".equals(now)) state.setText("等待现场画面…");
            else if (frames==0) state.setText(now);
            else if (!"空闲".equals(now)) state.setText(now);
            else state.setText("实时查看  ·  未录制");
            return;
        }
        boolean speak="speak".equals(s.purpose());
        String title=speak?"语音喊话":"双向对讲";
        audioTitle.setText(title);
        if (!connected) {
            audioNow.setText("正在连接…");
            state.setText(title+"  ·  正在连接…");
            return;
        }
        audioNow.setText(now);
        state.setText(title+"  ·  "+now);
        stats.setText(speak?"仅向现场扬声器放音  ·  未录制":"双方轮流讲话  ·  未录制");
    }
    private void finishView(String msg) {
        Session s=current;
        current=null;
        connected=false; connectedAt=0; siteActive=false; busyNotice=false; muteReason=null;
        audioSuppressed=false; windowFocused=true;
        stopLocalTalk(s,false);
        releasePlayback();
        abandonFocus();
        image.setImageDrawable(null);
        if (s!=null) new Thread(s::close).start();
        getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        state.setText(msg); countdown.setText(""); countdown.setVisibility(View.GONE);
        open.setText("连接现场");
        code.setVisibility(View.VISIBLE);
        talk.setVisibility(View.GONE); talk.setEnabled(false); talk.setText("按住说话"); style(talk,card);
        image.setVisibility(View.VISIBLE); audioPanel.setVisibility(View.GONE);
        audioNow.setText("空闲");
        stats.setText("重新查看请在飞书获取新的连接信息。");
    }
    protected void onStop() {
        if (current!=null) finishView("离开页面，已清屏");
        stopLocalTalk(current,false);
        releasePlayback();
        abandonFocus();
        if (code.length()>0) {
            code.setText("");
            state.setText("已清除连接信息");
            stats.setText("请重新分享或粘贴机器人回复。");
        }
        super.onStop();
    }
    protected void onDestroy() {
        stopLocalTalk(null,false);
        releasePlayback();
        abandonFocus();
        control.shutdownNow();
        super.onDestroy();
    }
    public void onWindowFocusChanged(boolean focus) {
        super.onWindowFocusChanged(focus);
        windowFocused=focus;
        Session s=current;
        if (s==null) return;
        if (!focus) {
            stopLocalTalk(s,true);
            pauseAndFlushPlayback();
        }
        renderStatus(s);
    }
    private boolean holdFocus() {
        synchronized (focusLock) {
            if (focusHeld) return true;
        }
        int result;
        synchronized (focusRequestLock) {
            result=audioManager.requestAudioFocus(focusRequest);
        }
        if (result==AudioManager.AUDIOFOCUS_REQUEST_GRANTED) {
            synchronized (focusLock) { focusHeld=true; focusRequested=true; }
            return true;
        }
        return false;
    }
    private void abandonFocus() {
        synchronized (focusRequestLock) {
            boolean requested;
            synchronized (focusLock) {
                requested=focusRequested;
                focusRequested=false; focusHeld=false;
            }
            if (requested) audioManager.abandonAudioFocusRequest(focusRequest);
        }
    }
    private void onAudioFocusChange(int change) {
        if (change<=0) {
            synchronized (focusLock) { focusHeld=false; }
            Session s=current;
            if (s==null) return;
            audioSuppressed=true;
            stopLocalTalk(s,true);
            pauseAndFlushPlayback();
            renderStatus(s);
        } else {
            synchronized (focusLock) { focusHeld=true; }
            audioSuppressed=false;
            Session s=current;
            if (s!=null) renderStatus(s);
        }
    }
    private void pauseAndFlushPlayback() {
        synchronized (playbackLock) {
            if (player==null) return;
            try {
                if (player.getPlayState()==AudioTrack.PLAYSTATE_PLAYING) player.pause();
                player.flush();
            } catch (RuntimeException ignored) {}
        }
    }
    private void releasePlayback() {
        synchronized (playbackLock) {
            AudioTrack old=player; player=null;
            if (old==null) return;
            try {
                if (old.getPlayState()==AudioTrack.PLAYSTATE_PLAYING) old.pause();
                old.flush();
            } catch (RuntimeException ignored) {}
            try { old.release(); } catch (RuntimeException ignored) {}
        }
    }
    private void playPcm(Session s,byte[] data) throws IOException {
        if (s!=current || !s.canSite() || audioSuppressed || !windowFocused) return;
        if (!holdFocus()) {
            runOnUiThread(()->{
                if (s==current) { muteReason=FOCUS_UNAVAILABLE; pauseAndFlushPlayback(); renderStatus(s); }
            });
            return;
        }
        synchronized (playbackLock) {
            if (s!=current || audioSuppressed || !windowFocused) return;
            if (player==null) {
                int out=AudioFormat.CHANNEL_OUT_MONO, pcm=AudioFormat.ENCODING_PCM_16BIT;
                AudioTrack created=new AudioTrack(AudioManager.STREAM_MUSIC,16000,out,pcm,
                    Math.max(6400,AudioTrack.getMinBufferSize(16000,out,pcm)),AudioTrack.MODE_STREAM);
                if (created.getState()!=AudioTrack.STATE_INITIALIZED) { created.release(); throw new IOException(); }
                player=created;
                player.play();
            }
            if (player.write(data,1,data.length-1)<0) throw new IOException();
        }
    }
    private void microphone(Session s,int id) {
        AudioRecord recorder=null;
        boolean started=false;
        try {
            if (current!=s || !pressed || turn!=id) return;
            int channel=AudioFormat.CHANNEL_IN_MONO, enc=AudioFormat.ENCODING_PCM_16BIT;
            int buffer=Math.max(6400,AudioRecord.getMinBufferSize(16000,channel,enc));
            recorder=new AudioRecord(MediaRecorder.AudioSource.VOICE_COMMUNICATION,16000,channel,enc,buffer);
            if (recorder.getState()!=AudioRecord.STATE_INITIALIZED) throw new IOException();
            synchronized (micLock) {
                if (current!=s || !pressed || turn!=id || audioSuppressed || !windowFocused) return;
                activeRecorder=recorder;
                recorder.startRecording();
                started=true;
            }
            byte[] packet=new byte[1925];
            packet[0]='P'; ByteBuffer.wrap(packet).putInt(1,id);
            while (current==s && pressed && turn==id && !audioSuppressed && windowFocused) {
                int n=recorder.read(packet,5,1920);
                if (n<=0) throw new IOException();
                if (current==s && pressed && turn==id && !audioSuppressed && windowFocused)
                    s.send(java.util.Arrays.copyOf(packet,5+n));
            }
        } catch (Exception e) {
            runOnUiThread(()->{
                if (s==current && pressed && turn==id) {
                    stopLocalTalk(s,true);
                    muteReason=MIC_UNAVAILABLE;
                    renderStatus(s);
                }
            });
        } finally {
            synchronized (micLock) {
                if (activeRecorder==recorder) activeRecorder=null;
                if (started && recorder!=null) {
                    try { recorder.stop(); } catch (RuntimeException ignored) {}
                }
            }
            if (recorder!=null) recorder.release();
        }
    }
    private void receive(Session s,Session.Ticket ticket) {
        try {
            s.connect(ticket);
            runOnUiThread(()->{
                if (s!=current) return;
                connected=true; connectedAt=SystemClock.elapsedRealtime();
                renderStatus(s);
            });
            while (s==current) {
                byte[] data=s.read();
                switch (data[0]) {
                case 'K':
                    // Pure-audio heartbeat acknowledgement. It never requests a frame.
                    break;
                case 'V':
                    if (!s.canVideo()) throw new IOException();
                    BitmapFactory.Options bounds=new BitmapFactory.Options();
                    bounds.inJustDecodeBounds=true;
                    BitmapFactory.decodeByteArray(data,1,data.length-1,bounds);
                    if (bounds.outWidth!=640 || bounds.outHeight!=480) throw new IOException();
                    Bitmap frame=BitmapFactory.decodeByteArray(data,1,data.length-1);
                    if (frame==null) throw new IOException();
                    runOnUiThread(()->{
                        if (s!=current) return;
                        image.setImageBitmap(frame);
                        last=SystemClock.elapsedRealtime();
                        if (frames++==0) {
                            first=last;
                            if (s.canPhone()) talk.setVisibility(View.VISIBLE);
                            renderStatus(s);
                        }
                        stats.setText(String.format(java.util.Locale.ROOT,"640 × 480    %.1f 帧/秒    已查看 %d 秒",
                            (frames-1)*1000.0/Math.max(1,last-first),(last-first)/1000));
                        send(s,new byte[]{'N'});
                    });
                    break;
                case 'A':
                    if (data.length!=5 || !s.canPhone()) throw new IOException();
                    int id=ByteBuffer.wrap(data).getInt(1);
                    runOnUiThread(()->{
                        if (current!=s) return;
                        if (!pressed || siteActive || busyNotice || audioSuppressed || !windowFocused) {
                            send(s,new byte[]{'X'});
                            return;
                        }
                        turn=id; talk.setText("正在说话，松开结束"); style(talk,0xff006557);
                        renderStatus(s);
                        new Thread(()->microphone(s,id)).start();
                    });
                    break;
                case 'H':
                    if (!s.canSite()) throw new IOException();
                    pauseAndFlushPlayback();
                    runOnUiThread(()->{
                        if (current!=s) return;
                        siteActive=true;
                        stopLocalTalk(s,true);
                        renderStatus(s);
                    });
                    break;
                case 'S':
                    if (!s.canSite() || data.length>3201 || data.length%2!=1) throw new IOException();
                    playPcm(s,data);
                    break;
                case 'I':
                    pauseAndFlushPlayback();
                    runOnUiThread(()->{
                        if (current!=s) return;
                        siteActive=false; busyNotice=false; muteReason=null;
                        stopLocalTalk(s,false);
                        renderStatus(s);
                    });
                    break;
                case 'B':
                    runOnUiThread(()->{
                        if (current!=s) return;
                        busyNotice=true;
                        stopLocalTalk(s,false);
                        renderStatus(s);
                    });
                    break;
                default: throw new IOException();
                }
            }
        } catch(Exception e) {
            // Never log the ticket, audio, or network response.
        } finally {
            s.close();
            runOnUiThread(()->{ if (s==current) finishView("连接已结束，请核对网络与授权"); });
        }
    }
}
