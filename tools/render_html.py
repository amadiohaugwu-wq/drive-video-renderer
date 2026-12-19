#!/usr/bin/env python3
"""Deterministic HTML -> MP4 renderer for the handoff job.  Needs: python3, playwright (chromium), ffmpeg, ffprobe.
  python3 tools/render_html.py render --html html/X.html --audio audio.mp3 --out out/X.mp4 [--w 1920 --h 1080 --fps 30 --workers N --settle raf2 --codec h265|h264 --crf 22 --maxrate 8M --music-vol 0.9 --no-soundtrack --no-duck --no-loudnorm --lufs -16]
  --workers defaults to your CPU count (max 6); never use more workers than CPU cores. --settle none skips the wait for browser animation frames after each seek: 3-5x faster, and safe only when window.__seekTo draws synchronously (check that stills match the default).
  Default encoding is H.265/HEVC (hvc1) with a bitrate cap, so an 8 minute 1080p video is a few hundred MB at most, not gigabytes.
  Audio: music is ducked under the narration, the final mix is loudness-normalized (two-pass, linear) with a true-peak limiter. The narration file itself is never modified.
  python3 tools/render_html.py stills --html html/X.html --out qa/stills --at 0.5,5,10   (or --every 10 --duration 120)
The page must expose a seek hook: window.__seekTo(t) (also tried: _seekTo, seekTo). If the page also exposes
sfx.json (--sfx-json) -> sound effects are built in Python (tools/sfx_mixer.py) and mixed UNDER the untouched original narration.
window.__soundtrack(durationSeconds) -> base64 WAV (older pages), used only when there is no sfx.json.
Capture: the element #stage (else the first canvas, else the page) is screenshotted and scaled to --w x --h; #playBtn, #dbg, buttons and sliders are hidden.
preflight: python3 tools/render_html.py preflight --html animation.html --audio audio.mp3 [--sfx-json sfx.json]  (fails fast with plain-English problems)."""
import argparse,base64,json,os,re,subprocess,sys,tempfile,shutil,time
from multiprocessing import Pool,Value
HOOK="(()=>window.__seekTo||window._seekTo||window.seekTo||null)()"
def dur(p):
    return float(subprocess.check_output(["ffprobe","-v","error","-show_entries","format=duration","-of","csv=p=0",p]).decode().strip())
def open_page(pw,html,w,h):
    b=pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required","--hide-scrollbars","--force-device-scale-factor=1","--disable-gpu-vsync"])
    pg=b.new_page(viewport={"width":w,"height":h},device_scale_factor=1)
    logs=[]
    pg.on("console",lambda m:logs.append(m.type+": "+m.text) if m.type in("error","warning") else None)
    pg.on("pageerror",lambda e:logs.append("pageerror: "+str(e)))
    pg.on("requestfailed",lambda r:logs.append("requestfailed: "+r.url))
    pg.goto("file://"+os.path.abspath(html)); pg.wait_for_load_state("load"); pg.add_style_tag(content=HIDE_CSS); pg.wait_for_timeout(800)
    return b,pg,logs
HIDE_CSS="#playBtn,#dbg,#progress,#bar,.controls,.progress,button,input[type=range]{visibility:hidden!important}"
_TGT={}
def grab(pg,path=None):
    k=id(pg)
    if k not in _TGT:
        sel=None
        for s in ("#stage","canvas","svg#stage"):
            el=pg.query_selector(s)
            if el:
                bb=el.bounding_box()
                if bb and bb["width"]>50 and bb["height"]>50:sel=s;break
        _TGT[k]=sel
    sel=_TGT[k]
    if sel:return pg.locator(sel).first.screenshot(type="png",path=path)
    return pg.screenshot(type="png",path=path)
def seek(pg,t):
    pg.evaluate("t=>{const f=window.__seekTo||window._seekTo||window.seekTo;f(t)}",t)
    s=os.environ.get("RENDER_SETTLE","raf2")
    if s=="none":return
    n=1 if s=="raf" else 2
    pg.evaluate("n=>new Promise(r=>{let k=n;const s=()=>--k<=0?r():requestAnimationFrame(s);requestAnimationFrame(s)})",n)
def venc_args(a):
    g=str(max(1,int(a.fps)*2))
    if a.codec=="h264":
        crf=a.crf if a.crf is not None else 20
        return ["-c:v","libx264","-preset",a.preset,"-crf",str(crf),"-maxrate",a.maxrate,"-bufsize",str(int(float(a.maxrate.rstrip("MmKk"))*2))+a.maxrate[-1],"-g",g,"-pix_fmt","yuv420p"]
    crf=a.crf if a.crf is not None else 22
    return ["-c:v","libx265","-preset",a.preset,"-crf",str(crf),"-tag:v","hvc1","-pix_fmt","yuv420p","-g",g,"-x265-params","log-level=error:vbv-maxrate=%d:vbv-bufsize=%d"%(int(float(a.maxrate.rstrip("MmKk"))*(1000 if a.maxrate[-1] in "Mm" else 1)),int(float(a.maxrate.rstrip("MmKk"))*(2000 if a.maxrate[-1] in "Mm" else 2)))]
_PG={}
def _init_prog(counter,total,t0,every):
    _PG.update(c=counter,total=total,t0=t0,every=every)
def prog_line(done,total,t0):
    el=max(time.time()-t0,0.001);fps=done/el;eta=(total-done)/fps if fps>0 else 0
    return f"PROGRESS frames={done}/{total} pct={100.0*done/max(total,1):.1f} elapsed={int(el)}s fps={fps:.1f} eta={int(eta)}s"
def tick():
    c=_PG.get("c")
    if c is None:return
    with c.get_lock():
        c.value+=1;n=c.value
    if n%_PG["every"]==0 or n==_PG["total"]:print(prog_line(n,_PG["total"],_PG["t0"]),flush=True)
def stage(name):print("STAGE "+name,flush=True)
def seg(a):
    html,w,h,fps,i0,i1,out,venc=a
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b,pg,logs=open_page(pw,html,w,h)
        if not pg.evaluate("()=>!!(window.__seekTo||window._seekTo||window.seekTo)"):
            print("NO_SEEK_HOOK",file=sys.stderr);sys.exit(3)
        ff=subprocess.Popen(["ffmpeg","-y","-loglevel","error","-f","image2pipe","-framerate",str(fps),"-i","-","-vf",f"scale={w}:{h}:flags=lanczos"]+venc+["-r",str(fps),out],stdin=subprocess.PIPE)
        for i in range(i0,i1):
            seek(pg,i/fps); ff.stdin.write(grab(pg)); tick()
        ff.stdin.close(); ff.wait(); b.close()
    return logs
def cmd_render(a):
    os.environ["RENDER_SETTLE"]=a.settle
    from playwright.sync_api import sync_playwright
    d=dur(a.audio); n=int(d*a.fps+0.5); tmp=tempfile.mkdtemp(prefix="render_"); VENC=venc_args(a)
    sw=os.path.join(tmp,"soundtrack.wav")
    with sync_playwright() as pw:
        b,pg,logs=open_page(pw,a.html,a.w,a.h)
        if not pg.evaluate("()=>!!(window.__seekTo||window._seekTo||window.seekTo)"):
            print("ERROR: no seek hook (__seekTo/_seekTo/seekTo). Add one to the HTML copy, then re-run.");sys.exit(3)
        have_snd=(not a.no_soundtrack) and pg.evaluate("()=>typeof window.__soundtrack==='function'")
        using_sfx=False;sfx_info=None
        if (not a.no_soundtrack) and a.sfx_json and os.path.exists(a.sfx_json):
            sys.path.insert(0,os.path.dirname(os.path.abspath(__file__)));import sfx_mixer
            rep=sfx_mixer.build(a.sfx_json,d,sw,a.sfx_gain)
            if not rep["ok"]:print("ERROR: sfx.json problem:",rep["fatal"] or rep["problems"][:5]);sys.exit(4)
            sfx_info=rep["summary"];using_sfx=sfx_info["placed"]>0;have_snd=using_sfx
            if a.sfx_report:
                os.makedirs(os.path.dirname(os.path.abspath(a.sfx_report)),exist_ok=True);json.dump(rep,open(a.sfx_report,"w"),indent=1)
        elif have_snd:
            open(sw,"wb").write(base64.b64decode(pg.evaluate("d=>window.__soundtrack(d)",d)))
        print("page logs:",logs[:10]); b.close()
    W=max(1,a.workers); per=(n+W-1)//W; jobs=[]
    for k in range(W):
        i0,i1=k*per,min(n,(k+1)*per)
        if i0<i1: jobs.append((a.html,a.w,a.h,a.fps,i0,i1,os.path.join(tmp,f"seg{k:02d}.mp4"),VENC))
    stage("rendering frames");counter=Value("i",0);t0=time.time()
    print(prog_line(0,n,t0),flush=True)
    with Pool(len(jobs),initializer=_init_prog,initargs=(counter,n,t0,max(1,a.progress_every))) as p: p.map(seg,jobs)
    stage("joining video segments")
    lst=os.path.join(tmp,"list.txt"); open(lst,"w").write("".join(f"file '{j[6]}'\n" for j in jobs))
    vid=os.path.join(tmp,"video.mp4")
    subprocess.check_call(["ffmpeg","-y","-loglevel","error","-f","concat","-safe","0","-i",lst,"-c","copy",vid])
    os.makedirs(os.path.dirname(os.path.abspath(a.out)),exist_ok=True)
    stage("mixing audio")
    # ---- audio: duck music under the narration, mix, then loudness-normalize the OUTPUT mix (source MP3 is never touched)
    mix=os.path.join(tmp,"mix.wav")
    cmd=["ffmpeg","-y","-loglevel","error","-i",a.audio]
    if have_snd:
        cmd+=["-i",sw]
        vol=1.0 if using_sfx else a.music_vol
        if a.no_duck or using_sfx: fc=f"[0:a]aresample=48000[n];[1:a]aresample=48000,volume={vol}[m];[n][m]amix=inputs=2:normalize=0:duration=first,alimiter=limit=0.97[a]"
        else: fc=f"[0:a]aresample=48000,asplit=2[n1][n2];[1:a]aresample=48000,highpass=f=40,volume={vol}[m0];[m0][n1]sidechaincompress=threshold=0.03:ratio=6:attack=15:release=400[m];[n2][m]amix=inputs=2:normalize=0:duration=first,alimiter=limit=0.97[a]"
        cmd+=["-filter_complex",fc,"-map","[a]"]
    else: cmd+=["-af","aresample=48000"]
    cmd+=["-t",f"{d:.3f}","-c:a","pcm_f32le",mix]; subprocess.check_call(cmd)
    final=mix; norm=None
    if not a.no_loudnorm:
        tgt=f"I={a.lufs}:TP=-1.5:LRA=11"
        p1=subprocess.run(["ffmpeg","-nostats","-i",mix,"-af",f"loudnorm={tgt}:print_format=json","-f","null","-"],capture_output=True,text=True).stderr
        mm=re.search(r"\{[^{}]*\"input_i\"[^{}]*\}",p1,re.S)
        try:
            ms=json.loads(mm.group(0)); float(ms["input_i"])
            f2=f"loudnorm={tgt}:measured_I={ms['input_i']}:measured_TP={ms['input_tp']}:measured_LRA={ms['input_lra']}:measured_thresh={ms['input_thresh']}:offset={ms['target_offset']}:linear=true,aresample=48000,alimiter=limit=0.89"
            final=os.path.join(tmp,"final.wav")
            subprocess.check_call(["ffmpeg","-y","-loglevel","error","-i",mix,"-af",f2,"-c:a","pcm_f32le",final]); norm={"before_lufs":float(ms["input_i"]),"target_lufs":a.lufs}
        except Exception as e: print("loudnorm skipped:",e)
    stage("finalizing mp4")
    cmd=["ffmpeg","-y","-loglevel","error","-i",vid,"-i",final,"-map","0:v","-map","1:a","-c:v","copy"]+(["-tag:v","hvc1"] if a.codec=="h265" else [])
    cmd+=["-c:a","aac","-b:a",a.audio_bitrate,"-t",f"{d:.3f}","-movflags","+faststart",a.out]
    subprocess.check_call(cmd); shutil.rmtree(tmp,ignore_errors=True)
    mb=os.path.getsize(a.out)/1e6
    print(json.dumps({"out":a.out,"frames":n,"fps":a.fps,"duration":d,"soundtrack_mixed":bool(have_snd),"sfx":sfx_info,"codec":a.codec,"size_mb":round(mb,1),"mb_per_min":round(mb/(d/60),1),"loudness_normalized":norm}))
def cmd_stills(a):
    os.environ["RENDER_SETTLE"]=a.settle
    from playwright.sync_api import sync_playwright
    os.makedirs(a.out,exist_ok=True)
    ts=[float(x) for x in a.at.split(",")] if a.at else [i*a.every for i in range(int(a.duration//a.every)+1)]
    with sync_playwright() as pw:
        b,pg,logs=open_page(pw,a.html,a.w,a.h)
        for t in ts:
            seek(pg,t); grab(pg,os.path.join(a.out,f"t{t:08.2f}.png"))
        print("page logs:",logs[:10]); b.close()
    print(json.dumps({"stills":len(ts),"dir":a.out}))
def cmd_preflight(a):
    """Load the page, check the hooks and a few frames, check sfx.json. Prints JSON, exit 1 on any fail."""
    os.environ["RENDER_SETTLE"]=a.settle
    from playwright.sync_api import sync_playwright
    import numpy as np,io
    P=[];info={}
    def bad(sev,msg):P.append({"severity":sev,"problem":msg})
    d=dur(a.audio) if a.audio and os.path.exists(a.audio) else None;info["audio_seconds"]=d
    with sync_playwright() as pw:
        b,pg,logs=open_page(pw,a.html,a.w,a.h)
        if not pg.evaluate("()=>!!(window.__seekTo||window._seekTo||window.seekTo)"):
            bad("fail","the page has no window.__seekTo(t) function, so it cannot be rendered frame by frame");b.close();return finish_pre(P,info,logs)
        sel=None
        for s in ("#stage","canvas"):
            if pg.query_selector(s):sel=s;break
        info["capture_target"]=sel or "whole page"
        if not sel:bad("warn","no #stage or canvas found: the whole page is captured, so anything else on the page will be in the video")
        def frame(t):
            seek(pg,t);im=grab(pg);from PIL import Image
            return np.asarray(Image.open(io.BytesIO(im)).convert("L").resize((96,54)),dtype=np.int16)
        try:
            T=d or 30.0;ts=[0.5,T*0.33,T*0.66,max(0.6,T-0.5)];fr=[frame(t) for t in ts]
            for t,f in zip(ts,fr):
                if float(f.std())<2.0:bad("fail",f"the picture at {t:.1f}s is blank (nothing drawn)")
            if float(np.abs(fr[1]-fr[2]).mean())<0.3:bad("fail","the picture does not change between 33% and 66% of the video: __seekTo is not driving the animation")
            a1=frame(ts[1]);frame(ts[0]);a2=frame(ts[1])
            if float(np.abs(a1-a2).mean())>0.05:bad("warn","the same time gives a different picture each time (random or frame-count based effects): frames will shimmer. Use time-based, seeded randomness")
        except Exception as e:bad("fail","could not capture frames: "+str(e)[:200])
        try:
            dr=pg.evaluate("()=>{try{return (typeof DIRECTOR!=='undefined'&&DIRECTOR.scenes)?DIRECTOR.scenes.map(s=>[s.start,s.end]):null}catch(e){return null}}")
            if dr and d:
                last=max(x[1] for x in dr);info["scenes"]=len(dr);info["last_scene_end"]=last
                if abs(last-d)>2.0:bad("warn",f"the last scene ends at {last:.1f}s but the audio is {d:.1f}s")
        except Exception:pass
        errs=[l for l in logs if l.startswith("pageerror")]
        if errs:bad("fail","JavaScript errors on the page: "+"; ".join(errs[:3])[:300])
        b.close()
    if a.sfx_json:
        if not os.path.exists(a.sfx_json):bad("fail","sfx.json is named but the file is missing")
        elif d:
            sys.path.insert(0,os.path.dirname(os.path.abspath(__file__)));import sfx_mixer,tempfile
            rep=sfx_mixer.build(a.sfx_json,d,os.path.join(tempfile.gettempdir(),"pre_sfx.wav"))
            info["sfx"]=rep["summary"]
            for m in rep["fatal"]:bad("fail","sfx.json: "+m)
            for m in rep["problems"]:bad("warn" if "silent" not in m else "fail","sfx.json: "+m)
    return finish_pre(P,info,logs)
def finish_pre(P,info,logs):
    ok=not any(p["severity"]=="fail" for p in P);print(json.dumps({"ok":ok,"problems":P,"info":info,"page_logs":logs[:8]}));sys.exit(0 if ok else 1)
if __name__=="__main__":
    p=argparse.ArgumentParser(); s=p.add_subparsers(dest="c",required=True)
    r=s.add_parser("render"); r.add_argument("--html",required=True); r.add_argument("--audio",required=True); r.add_argument("--out",required=True)
    r.add_argument("--w",type=int,default=1920); r.add_argument("--h",type=int,default=1080); r.add_argument("--fps",type=int,default=30); r.add_argument("--workers",type=int,default=max(1,min(os.cpu_count() or 2,6))); r.add_argument("--settle",choices=["none","raf","raf2"],default="raf2")
    r.add_argument("--music-vol",type=float,default=0.9); r.add_argument("--no-soundtrack",action="store_true")
    r.add_argument("--codec",choices=["h265","h264"],default="h265"); r.add_argument("--crf",type=int,default=None); r.add_argument("--preset",default="fast"); r.add_argument("--maxrate",default="8M")
    r.add_argument("--sfx-json",default=""); r.add_argument("--progress-every",type=int,default=100); r.add_argument("--sfx-gain",type=float,default=1.0); r.add_argument("--sfx-report",default=""); r.add_argument("--no-duck",action="store_true"); r.add_argument("--no-loudnorm",action="store_true"); r.add_argument("--lufs",type=float,default=-16); r.add_argument("--audio-bitrate",default="192k"); r.set_defaults(f=cmd_render)
    t=s.add_parser("stills"); t.add_argument("--html",required=True); t.add_argument("--out",required=True); t.add_argument("--w",type=int,default=1920); t.add_argument("--h",type=int,default=1080)
    t.add_argument("--at",default=""); t.add_argument("--settle",choices=["none","raf","raf2"],default="raf2"); t.add_argument("--every",type=float,default=10); t.add_argument("--duration",type=float,default=60); t.set_defaults(f=cmd_stills)
    q=s.add_parser("preflight"); q.add_argument("--html",required=True); q.add_argument("--audio",default=""); q.add_argument("--sfx-json",default=""); q.add_argument("--w",type=int,default=1920); q.add_argument("--h",type=int,default=1080); q.add_argument("--settle",choices=["none","raf","raf2"],default="raf2"); q.set_defaults(f=cmd_preflight)
    a=p.parse_args(); a.f(a)
