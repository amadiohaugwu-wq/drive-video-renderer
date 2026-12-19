#!/usr/bin/env python3
"""Objective QA for a rendered MP4.  python3 tools/qa_video.py --video out.mp4 --audio audio.mp3 [--srt file.srt] [--w 1920 --h 1080 --fps 30] [--samples 48] [--json qa.json]
Exit code 0 = no FAIL issues. Prints a JSON report: metrics + issues (severity fail|warn, check, detail, t). Needs ffmpeg, ffprobe, numpy.
Also checks: codec (default hevc), file size per minute, audio janks (clicks/pops, clipped runs, dropouts, uneven loudness), picture janks (flicker frames, stutter holds), caption length (--max-caption-words)."""
import argparse,json,re,subprocess,sys
import numpy as np
def sh(cmd):return subprocess.run(cmd,capture_output=True)
def probe(p):
    o=json.loads(sh(["ffprobe","-v","error","-show_streams","-show_format","-of","json",p]).stdout)
    v=next((s for s in o["streams"] if s["codec_type"]=="video"),None);au=next((s for s in o["streams"] if s["codec_type"]=="audio"),None)
    return o,v,au
def frame(p,t,sw,sh_):
    r=sh(["ffmpeg","-loglevel","error","-ss",f"{t:.3f}","-i",p,"-frames:v","1","-vf",f"scale={sw}:{sh_}","-f","rawvideo","-pix_fmt","rgb24","-"]).stdout
    return np.frombuffer(r,dtype=np.uint8).reshape(sh_,sw,3).astype(np.float32) if len(r)==sw*sh_*3 else None
def srt(p):
    try:txt=open(p,encoding="utf-8-sig",errors="ignore").read()
    except Exception:return []
    out=[]
    for m in re.finditer(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)",txt):
        g=list(map(int,m.groups()));out.append((g[0]*3600+g[1]*60+g[2]+g[3]/1000,g[4]*3600+g[5]*60+g[6]+g[7]/1000))
    return out
def main():
    ap=argparse.ArgumentParser();ap.add_argument("--video",required=True);ap.add_argument("--audio");ap.add_argument("--srt");ap.add_argument("--w",type=int,default=1920);ap.add_argument("--h",type=int,default=1080)
    ap.add_argument("--fps",type=float,default=30);ap.add_argument("--samples",type=int,default=48);ap.add_argument("--json");ap.add_argument("--no-subs",action="store_true");ap.add_argument("--max-caption-words",type=int,default=0);ap.add_argument("--codec",default="hevc");ap.add_argument("--max-mb-per-min",type=float,default=30);ap.add_argument("--sfx-report",default="");a=ap.parse_args()
    I=[];M={}
    def add(sev,check,detail,t=None):I.append({"severity":sev,"check":check,"detail":detail,"t":None if t is None else round(t,2)})
    o,v,au=probe(a.video);D=float(o["format"]["duration"]);M["duration"]=round(D,2)
    if not v:add("fail","video","no video stream");print(json.dumps({"pass":False,"issues":I}));sys.exit(1)
    W,H=int(v["width"]),int(v["height"]);fr=v.get("avg_frame_rate","0/1").split("/");fps=float(fr[0])/float(fr[1]) if float(fr[1]) else 0
    M.update(width=W,height=H,fps=round(fps,2),codec=v["codec_name"],pix_fmt=v.get("pix_fmt"))
    if (W,H)!=(a.w,a.h):add("fail","resolution",f"{W}x{H} but expected {a.w}x{a.h}")
    if W%2 or H%2:add("fail","resolution","odd dimensions")
    if abs(fps-a.fps)>0.6:add("warn","fps",f"{fps:.2f} fps, expected {a.fps}")
    if v["codec_name"]!=a.codec:add("fail","codec",f"{v['codec_name']} but expected {a.codec} (smaller files): re-render with --codec "+("h265" if a.codec=="hevc" else "h264"))
    if v.get("pix_fmt")!="yuv420p":add("warn","codec",f"pix_fmt {v.get('pix_fmt')} (yuv420p plays everywhere)")
    if a.codec=="hevc" and v["codec_name"]=="hevc" and v.get("codec_tag_string")!="hvc1":add("warn","codec",f"HEVC tag is {v.get('codec_tag_string')}; Apple devices need hvc1 (remux with -tag:v hvc1)")
    try:
        mb=float(o["format"]["size"])/1e6;mpm=mb/(D/60);M.update(file_mb=round(mb,1),mb_per_min=round(mpm,1),total_mbps=round(mb*8/D,2))
        if mpm>a.max_mb_per_min:add("fail","filesize",f"{mb:.0f} MB for {D/60:.1f} min = {mpm:.0f} MB/min (limit {a.max_mb_per_min:.0f}): raise --crf or lower --maxrate")
    except Exception:pass
    if not au:add("fail","audio","no audio stream")
    if a.audio:
        ad=float(sh(["ffprobe","-v","error","-show_entries","format=duration","-of","csv=p=0",a.audio]).stdout.decode().strip() or 0);M["audio_source_duration"]=round(ad,2)
        if ad and abs(ad-D)>0.35:add("fail","sync",f"video {D:.2f}s vs narration {ad:.2f}s")
    sw=320 if W>=H else 180;sh_=max(2,round(sw*H/W));subs=srt(a.srt) if a.srt else []
    ts=sorted(set([0.2,max(0.2,D-0.5)]+[D*(i+.5)/a.samples for i in range(a.samples)]));rows=[]
    for t in ts:
        f=frame(a.video,t,sw,sh_)
        if f is None:add("fail","decode","could not decode frame",t);continue
        L=f.mean(axis=2);mx=f.max(axis=2);mn=f.min(axis=2);sat=float(np.where(mx>20,(mx-mn)/np.maximum(mx,1),0).mean())
        rl=L.mean(axis=1);cl=L.mean(axis=0);rs=L.std(axis=1);cs=L.std(axis=0)
        def run(m):
            n=0
            for x in m:
                if x:n+=1
                else:break
            return n
        dark_r=(rl<10)&(rs<6);dark_c=(cl<10)&(cs<6)
        bars=(run(dark_r)+run(dark_r[::-1]))/sh_,(run(dark_c)+run(dark_c[::-1]))/sw
        inside=any(s<=t<=e for s,e in subs);band=L[int(sh_*.78):,:]
        rows.append(dict(t=t,mean=float(L.mean()),std=float(L.std()),sat=sat,barsv=bars[0],barsh=bars[1],inside=inside,subc=float(np.percentile(band,98)-np.percentile(band,2)),clip_w=float((L>250).mean())))
    if rows:
        mean_l=np.mean([r["mean"] for r in rows]);mean_s=np.mean([r["sat"] for r in rows]);M.update(mean_luma=round(float(mean_l),1),mean_saturation=round(float(mean_s),3))
        for r in rows:
            if r["std"]<4 and r["t"]>1 and r["t"]<D-1:add("fail" if r["mean"]<12 else "warn","blank",f"near-uniform frame (mean {r['mean']:.0f}, std {r['std']:.1f})",r["t"])
        bl=[r for r in rows if r["barsv"]>.05 or r["barsh"]>.05]
        if bl:add("fail" if len(bl)>len(rows)*.4 else "warn","letterbox",f"black bars/empty margins on {len(bl)}/{len(rows)} samples (top+bottom {max(r['barsv'] for r in bl):.0%}, sides {max(r['barsh'] for r in bl):.0%}): the picture does not fill the {W}x{H} frame",bl[0]["t"])
        if mean_l<40:add("warn","color",f"very dark overall (mean luma {mean_l:.0f}/255)")
        if mean_l>215:add("warn","color",f"washed out overall (mean luma {mean_l:.0f}/255)")
        if mean_s<.05:add("warn","color",f"almost no color (mean saturation {mean_s:.2f}): grayscale unless that is the style")
        hi=[r for r in rows if r["clip_w"]>.6];
        if hi:add("warn","color",f"{len(hi)} frames are mostly pure white (clipped)",hi[0]["t"])
        if subs and not a.no_subs:
            ins=[r for r in rows if r["inside"]]
            if ins:
                bad=[r for r in ins if r["subc"]<60]
                if len(bad)>len(ins)*.6:add("fail","subtitles",f"no readable text in the subtitle band on {len(bad)}/{len(ins)} samples inside SRT cues")
                elif len(bad)>len(ins)*.25:add("warn","subtitles",f"weak/missing subtitle contrast on {len(bad)}/{len(ins)} samples inside SRT cues",bad[0]["t"])
    if a.max_caption_words and a.srt:
        try:txt=open(a.srt,encoding="utf-8-sig",errors="ignore").read()
        except Exception:txt=""
        longc=[]
        for blk in re.split(r"\n\s*\n",txt.strip()):
            mm=re.search(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->",blk)
            if not mm:continue
            body=" ".join(l for l in blk.splitlines() if "-->" not in l and not l.strip().isdigit())
            n=len(re.sub(r"<[^>]+>","",body).split())
            if n>a.max_caption_words:longc.append((int(mm.group(1))*3600+int(mm.group(2))*60+int(mm.group(3)),n,body[:50]))
        for t0,n,b in longc[:10]:add("fail","caption_length",f"caption has {n} words (max {a.max_caption_words}): {b}",t0)
        if len(longc)>10:add("fail","caption_length",f"{len(longc)-10} more captions are over {a.max_caption_words} words")
    g=sh(["ffmpeg","-loglevel","error","-i",a.video,"-vf","fps=1,scale=64:36","-f","rawvideo","-pix_fmt","gray","-"]).stdout
    n=len(g)//(64*36)
    if n>3:
        fr_=np.frombuffer(g[:n*64*36],dtype=np.uint8).reshape(n,36*64).astype(np.float32);d=np.abs(np.diff(fr_,axis=0)).mean(axis=1);r0=None
        for i,x in enumerate(list(d)+[99]):
            if x<.25 and r0 is None:r0=i
            if x>=.25 and r0 is not None:
                if i-r0>=8:add("fail" if i-r0>=20 else "warn","frozen",f"picture almost static for {i-r0}s (needs motion or a cut)",r0)
                r0=None
    e=sh(["ffmpeg","-nostats","-i",a.video,"-af","ebur128=peak=true","-f","null","-"]).stderr.decode(errors="ignore")
    li=re.findall(r"I:\s+(-?[\d.]+)\s+LUFS",e);tp=re.findall(r"Peak:\s+(-?[\d.]+)\s+dBFS",e)
    if li:
        M["loudness_lufs"]=float(li[-1])
        if float(li[-1])<-26:add("warn","audio","very quiet mix ("+li[-1]+" LUFS)")
        if float(li[-1])>-10:add("warn","audio","very loud mix ("+li[-1]+" LUFS)")
    if tp:
        M["true_peak_dbfs"]=float(tp[-1])
        if float(tp[-1])>-0.1:add("fail","audio","clipping: true peak "+tp[-1]+" dBFS")
    vd=sh(["ffmpeg","-nostats","-i",a.video,"-af","volumedetect","-vn","-f","null","-"]).stderr.decode(errors="ignore");mv=re.findall(r"max_volume:\s+(-?[\d.]+)",vd)
    if mv and float(mv[-1])<-30:add("fail","audio","audio is essentially silent (max "+mv[-1]+" dB)")
    sd=sh(["ffmpeg","-nostats","-i",a.video,"-af","silencedetect=n=-50dB:d=4","-vn","-f","null","-"]).stderr.decode(errors="ignore")
    for s0,du in re.findall(r"silence_start:\s*([\d.]+)[\s\S]*?silence_duration:\s*([\d.]+)",sd)[:6]:add("warn","audio",f"{float(du):.1f}s of silence (narration/sound dropout?)",float(s0))
    # ---- audio janks: clicks/pops, clipped runs, dropouts, uneven loudness
    try:
        raw=sh(["ffmpeg","-loglevel","error","-i",a.video,"-vn","-ac","1","-ar","32000","-f","f32le","-"]).stdout
        x=np.frombuffer(raw,dtype=np.float32)
        if len(x)>32000*2:
            d_=np.abs(np.diff(x));B=1600;nb=len(d_)//B;db_=d_[:nb*B].reshape(nb,B);bm=db_.mean(axis=1);pk=db_.max(axis=1);clk=[]
            for bi in range(nb):
                lo,hi=max(0,bi-10),min(nb,bi+11);base=float(np.median(np.concatenate([bm[lo:bi],bm[bi+1:hi]]))) if hi-lo>2 else float(bm[bi])
                if pk[bi]>max(0.3,25*max(base,1e-4)):clk.append(bi*B/32000)
            if a.sfx_report:
                try:sts=[(float(e["t"]),float(e.get("dur",0.5))) for e in json.load(open(a.sfx_report))["events"] if e.get("family")]
                except Exception:sts=[]
                clk=[c for c in clk if not any(-0.1<=c-s<=dd+0.15 for s,dd in sts)]
            if clk:add("fail" if len(clk)>15 else "warn","audio_click",f"{len(clk)} possible click/pop events (first at {clk[0]:.2f}s, also {', '.join(f'{c:.1f}' for c in clk[1:5])}): check effects, loop points and cuts",clk[0])
            hot=np.abs(x)>=0.995;edges=np.diff(hot.astype(np.int8));st=np.where(edges==1)[0];en=np.where(edges==-1)[0]
            runs=[s0 for s0,e0 in zip(st,en[en>st[0]] if len(st) and len(en) else []) if e0-s0>=3]
            if runs:add("fail" if len(runs)>=20 else "warn","audio_clip",f"{len(runs)} clipped sample runs (first at {runs[0]/32000:.2f}s): lower levels before the limiter",runs[0]/32000)
            R_=3200;nr=len(x)//R_;rms=np.sqrt((x[:nr*R_].reshape(nr,R_)**2).mean(axis=1));dbv=20*np.log10(rms+1e-9);low=dbv<-55;drops=[];i_=0
            while i_<nr:
                if low[i_]:
                    j_=i_
                    while j_<nr and low[j_]:j_+=1
                    if 2<=j_-i_<40 and i_>=5 and j_+5<=nr and dbv[i_-5:i_].max()>-35 and dbv[j_:j_+5].max()>-35:drops.append(i_/10)
                    i_=j_
                else:i_+=1
            if drops:add("warn","audio_dropout",f"{len(drops)} short audio dropouts inside speech/music (first at {drops[0]:.1f}s)",drops[0])
    except Exception as ex:add("warn","audio_check",f"audio jank check could not run: {ex}")
    lra=re.findall(r"LRA:\s+(-?[\d.]+)\s+LU",e)
    if lra and float(lra[-1])>14:add("warn","audio","uneven loudness (loudness range "+lra[-1]+" LU): the mix pumps or jumps")
    # ---- picture janks: flicker frames and stutter holds (checked at every frame)
    try:
        W2,H2=96,54;fsz=W2*H2;pr=subprocess.Popen(["ffmpeg","-loglevel","error","-i",a.video,"-an","-vf",f"fps={a.fps},scale={W2}:{H2}","-f","rawvideo","-pix_fmt","gray","-"],stdout=subprocess.PIPE)
        p2=p1_=None;dl=[];d3l=[];fl=[]
        while True:
            bb=pr.stdout.read(fsz)
            if len(bb)<fsz:break
            cur=np.frombuffer(bb,dtype=np.uint8).astype(np.int16)
            if p1_ is not None:dl.append(float(np.abs(cur-p1_).mean()))
            if p2 is not None:d3l.append(float(np.abs(cur-p2).mean()))
            p2,p1_=p1_,cur
        pr.stdout.close();pr.wait();dl=np.array(dl)
        for k in range(len(d3l)):
            d1,d2=dl[k],dl[k+1];base=float(np.median(dl[max(0,k-15):k+17]))
            if min(d1,d2)>max(3,1.8*base) and d3l[k]<0.9*min(d1,d2):fl.append((k+1)/a.fps)
        if fl:add("fail" if len(fl)>10 else "warn","flicker",f"{len(fl)} single-frame flicker/glitch frames (first at {fl[0]:.2f}s)",fl[0])
        st_=[];i_=0
        while i_<len(dl):
            if dl[i_]<0.02:
                j_=i_
                while j_<len(dl) and dl[j_]<0.02:j_+=1
                if j_-i_>=4 and j_-i_<a.fps*3 and i_>=15 and j_+15<=len(dl) and dl[i_-15:i_].mean()>0.5 and dl[j_:j_+15].mean()>0.5:st_.append((i_/a.fps,j_-i_))
                i_=j_
            else:i_+=1
        if st_:add("fail" if len(st_)>10 else "warn","stutter",f"{len(st_)} stutter holds (picture freezes {st_[0][1]} frames in the middle of motion, first at {st_[0][0]:.2f}s): seek or timing bug",st_[0][0])
    except Exception as ex:add("warn","video_check",f"picture jank check could not run: {ex}")
    rep={"pass":not any(i["severity"]=="fail" for i in I),"metrics":M,"issues":I}
    if a.json:open(a.json,"w").write(json.dumps(rep,indent=1))
    print(json.dumps(rep,indent=1));sys.exit(0 if rep["pass"] else 1)
if __name__=="__main__":main()
