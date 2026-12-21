#!/usr/bin/env python3
"""Render queue worker: Google Drive -> render -> QA -> Google Drive.

  python3 tools/drive_render.py list [--max-jobs 20]   # prints ready videos; writes has_jobs, count and a matrix (one entry per video) to $GITHUB_OUTPUT
  python3 tools/drive_render.py run [--max-jobs 5] [--only VIDEO_FOLDER_ID]

Environment:
  GDRIVE_CREDENTIALS     JSON with client_id, client_secret, refresh_token (the same file the GLM handoff uses)
  DRIVE_ROOT_FOLDER_ID   the "Kaggle Batch Uploads" folder ID

Layout (the AI works inside the video's own folder, next to audio.mp3 and the SRT):
  Kaggle Batch Uploads / <Channel> / <Video title> /
      audio.mp3, <title>.srt                  (already there, never changed)
      render_package.zip                      (pushed by the AI as ONE upload; its arrival means "ready")
          animation.html, sfx.json, render.json, captions_max6.srt (optional), fonts (.ttf/.otf), CHANGELOG.md
  Older jobs with the same files uploaded loose (render.json written last) still work.
  Result: <Video title>.mp4 is saved into that same folder, named after the folder.
This worker writes render_status.json next to render.json (state: rendering | done | rejected | skipped | failed) and sets the folder property render_state.
While rendering, render_status.json is refreshed about every STATUS_INTERVAL seconds (default 30) with: stage, frames_done, frames_total, progress_pct (frames), overall_pct (whole job), eta_min, updated.
Child process output (preflight, render, QA) is streamed live to the Actions log.
Nothing secret is ever printed or uploaded."""
import argparse,json,os,re,shutil,subprocess,sys,tempfile,time,zipfile
import requests
TOKEN_URL=os.environ.get("DRIVE_TOKEN_URL","https://oauth2.googleapis.com/token")
API=os.environ.get("DRIVE_API_BASE","https://www.googleapis.com/drive/v3")
UPLOAD=os.environ.get("DRIVE_UPLOAD_BASE","https://www.googleapis.com/upload/drive/v3")
FOLDER="application/vnd.google-apps.folder"
CHUNK=32*1024*1024
_tok={"v":None,"exp":0}
def creds():
    c=json.loads(os.environ["GDRIVE_CREDENTIALS"])
    for k in ("client_id","client_secret","refresh_token"):
        if not c.get(k):raise SystemExit(f"GDRIVE_CREDENTIALS is missing {k}")
    return c
def token(force=False):
    if _tok["v"] and not force and time.time()<_tok["exp"]-60:return _tok["v"]
    c=creds();r=requests.post(TOKEN_URL,data={"client_id":c["client_id"],"client_secret":c["client_secret"],"refresh_token":c["refresh_token"],"grant_type":"refresh_token"},timeout=60)
    if r.status_code!=200:raise SystemExit(f"Drive login failed (HTTP {r.status_code}); the refresh token may be expired or revoked")
    j=r.json();_tok["v"]=j["access_token"];_tok["exp"]=time.time()+int(j.get("expires_in",3600));return _tok["v"]
def call(method,url,retries=6,**kw):
    base_h=dict(kw.pop("headers",{}) or {});tmo=kw.pop("timeout",120)
    for n in range(retries):
        h=dict(base_h);h["Authorization"]="Bearer "+token()
        try:r=requests.request(method,url,headers=h,timeout=tmo,**kw)
        except requests.RequestException as e:
            if n==retries-1:raise
            time.sleep(2**n);continue
        if r.status_code==401:token(True);continue
        if r.status_code in(429,500,502,503,504) and n<retries-1:time.sleep(2**n);continue
        return r
    return r
def children(pid,extra=""):
    out=[];pt=None
    while True:
        q=f"'{pid}' in parents and trashed=false"+(" and "+extra if extra else "")
        p={"q":q,"fields":"nextPageToken,files(id,name,mimeType,size,modifiedTime)","pageSize":200,"supportsAllDrives":"true","includeItemsFromAllDrives":"true"}
        if pt:p["pageToken"]=pt
        r=call("GET",API+"/files",params=p);r.raise_for_status();j=r.json();out+=j.get("files",[]);pt=j.get("nextPageToken")
        if not pt:return out
def download(fid,path):
    with call("GET",f"{API}/files/{fid}",params={"alt":"media","supportsAllDrives":"true"},stream=True,timeout=300) as r:
        r.raise_for_status()
        with open(path,"wb") as f:
            for b in r.iter_content(1<<20):f.write(b)
def read_json(fid):
    r=call("GET",f"{API}/files/{fid}",params={"alt":"media","supportsAllDrives":"true"});r.raise_for_status();return json.loads(r.content.decode("utf-8-sig"))
def upload(path=None,data=None,name=None,parent=None,mime="application/octet-stream",replace_id=None):
    """Resumable upload of a file path or bytes; replaces file content when replace_id is given."""
    body=data if data is not None else None;total=len(body) if body is not None else os.path.getsize(path)
    meta={"name":name} if replace_id else {"name":name,"parents":[parent]}
    url=(f"{UPLOAD}/files/{replace_id}" if replace_id else f"{UPLOAD}/files")
    r=call("PATCH" if replace_id else "POST",url,params={"uploadType":"resumable","supportsAllDrives":"true","fields":"id,name,size,webViewLink"},json=meta,headers={"X-Upload-Content-Type":mime,"X-Upload-Content-Length":str(total)})
    r.raise_for_status();loc=r.headers["Location"];pos=0
    f=None if body is not None else open(path,"rb")
    try:
        while True:
            chunk=body[pos:pos+CHUNK] if f is None else f.read(CHUNK)
            end=pos+len(chunk)-1;rng=f"bytes {pos}-{end}/{total}" if total else "bytes */0"
            for n in range(6):
                try:
                    rr=requests.put(loc,data=chunk,headers={"Content-Range":rng,"Content-Length":str(len(chunk))},timeout=600)
                    if rr.status_code in(200,201,308):break
                    if rr.status_code not in(429,500,502,503,504):rr.raise_for_status()
                except requests.RequestException:
                    if n==5:raise
                time.sleep(2**n)
            if rr.status_code in(200,201):
                if total>1_000_000:print(f"upload {name}: {total/1e6:.0f}/{total/1e6:.0f} MB done",flush=True)
                return rr.json()
            pos+=len(chunk)
            if total>1_000_000:print(f"upload {name}: {pos/1e6:.0f}/{total/1e6:.0f} MB",flush=True)
            if not chunk:raise RuntimeError("upload ended without confirmation")
    finally:
        if f:f.close()
def put_json(parent,name,obj,existing=None):
    return upload(data=json.dumps(obj,indent=2).encode(),name=name,parent=parent,mime="application/json",replace_id=existing.get(name) if existing else None)

SKIP_CHANNELS={"production_output"}
def ready_jobs():
    jobs=[];root=os.environ.get("DRIVE_ROOT_FOLDER_ID","").strip()
    if not root:raise SystemExit("DRIVE_ROOT_FOLDER_ID is not set")
    for ch in children(root,f"mimeType='{FOLDER}'"):
        if ch["name"].strip().lower() in SKIP_CHANNELS:continue
        for vf in children(ch["id"],f"mimeType='{FOLDER}'"):
            files={f["name"]:f["id"] for f in sorted(children(vf["id"]),key=lambda f:f.get("modifiedTime",""))}   # newest wins if a name appears twice
            if ("render_package.zip" in files or "render.json" in files) and "render_status.json" not in files:jobs.append({"folder_id":vf["id"],"name":vf["name"],"channel":ch["name"].strip(),"files":files})
    return jobs
def safe(s):return re.sub(r'[\\/:*?"<>|]+',"_",s).strip() or "video"
def sh(cmd,**kw):
    print("$"," ".join(str(c) for c in cmd[:3]),"...",flush=True);return subprocess.run(cmd,**kw)
PROG_RE=re.compile(r"PROGRESS frames=(\d+)/(\d+) pct=([\d.]+) elapsed=(\d+)s fps=([\d.]+) eta=(\d+)s")
def run_stream(cmd,on_line=None):
    """Run a child process, echo every line to the log as it happens, and return (returncode, full text)."""
    print("$"," ".join(str(c) for c in cmd[:3]),"...",flush=True)
    env=dict(os.environ,PYTHONUNBUFFERED="1")
    p=subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,bufsize=1,env=env);buf=[]
    for line in p.stdout:
        buf.append(line);print(line,end="",flush=True)
        if on_line:
            try:on_line(line)
            except Exception as e:print("note: progress hook failed:",str(e)[:100],flush=True)
    p.wait();return p.returncode,"".join(buf)
class Tracker:
    """Keeps progress fields in render_status.json fresh without ever failing the job."""
    def __init__(self,fid,st,files):
        self.fid,self.st,self.files=fid,st,files;self.last=0.0;self.every=float(os.environ.get("STATUS_INTERVAL","30"));self.writes=0
    def push(self,force=False):
        if not force and time.time()-self.last<self.every:return
        self.st["updated"]=time.strftime("%Y-%m-%d %H:%M:%SZ",time.gmtime())
        try:put_json(self.fid,"render_status.json",self.st,self.files);self.last=time.time();self.writes+=1
        except Exception as e:print("note: status update failed:",str(e)[:100],flush=True)
    def stage(self,name,overall):
        changed=self.st.get("stage")!=name;self.st["stage"]=name;self.st["overall_pct"]=overall
        if changed:self.push(True)
    def line(self,ln):
        m=PROG_RE.search(ln)
        if m:
            done,total,pct,el,fps,eta=int(m[1]),int(m[2]),float(m[3]),int(m[4]),float(m[5]),int(m[6])
            self.st.update(stage="rendering frames",frames_done=done,frames_total=total,progress_pct=pct,fps_rate=fps,eta_min=round(eta/60,1),overall_pct=round(5+0.80*pct,1));self.push(done>=total);return
        if ln.startswith("STAGE "):
            nm=ln[6:].strip();self.stage(nm,{"rendering frames":5,"joining video segments":85,"mixing audio":87,"finalizing mp4":91}.get(nm,self.st.get("overall_pct",0)))
def set_state(fid,state):
    try:call("PATCH",f"{API}/files/{fid}",params={"supportsAllDrives":"true"},json={"properties":{"render_state":state}})
    except Exception as e:print("note: could not set folder property:",str(e)[:100])
def last_json(text):
    for ln in reversed(text.strip().splitlines()):
        ln=ln.strip()
        if ln.startswith("{") and ln.endswith("}"):
            try:return json.loads(ln)
            except Exception:pass
    return {}
def extract_zip(zp,dest,max_mb=400):
    """Unpack render_package.zip safely: top-level names only, no paths outside dest, size limit."""
    os.makedirs(dest,exist_ok=True);out={};total=0
    try:z=zipfile.ZipFile(zp)
    except zipfile.BadZipFile:raise RuntimeError("render_package.zip is damaged or is not a zip file (the upload may have been cut off). Re-zip it, upload it again and delete render_status.json.")
    with z:
        bad=z.testzip()
        if bad:raise RuntimeError(f"render_package.zip is damaged (first bad file: {bad})")
        for i in z.infolist():
            if i.is_dir():continue
            name=i.filename.replace(chr(92),"/")
            if name.startswith("/") or ".." in name.split("/") or name.startswith("__MACOSX"):continue
            base=os.path.basename(name)
            if not base or base.startswith("."):continue
            total+=i.file_size
            if total>max_mb*1e6:raise RuntimeError(f"render_package.zip is more than {max_mb} MB when unpacked")
            p=os.path.join(dest,base)
            with z.open(i) as src,open(p,"wb") as dst:shutil.copyfileobj(src,dst)
            out[base]=p
    return out
def pick(files,want,pattern=None,exclude=()):
    if want and want in files:return want
    c=[n for n in files if pattern and n.lower().endswith(pattern) and not any(x in n.lower() for x in exclude)]
    return c[0] if len(c)==1 else (None if not c else sorted(c)[0])

def process(job):
    fid=job["folder_id"];files=dict(job["files"]);zip_id=files.get("render_package.zip");M=None if zip_id else read_json(files["render.json"]);title=safe(job["name"])
    run_url=("%s/%s/actions/runs/%s"%(os.environ.get("GITHUB_SERVER_URL","https://github.com"),os.environ.get("GITHUB_REPOSITORY",""),os.environ.get("GITHUB_RUN_ID",""))) if os.environ.get("GITHUB_RUN_ID") else ""
    st={"state":"rendering","video":title,"channel":job["channel"],"started":time.strftime("%Y-%m-%d %H:%M:%SZ",time.gmtime()),"run":run_url}
    put_json(fid,"render_status.json",st);files["render_status.json"]=next(f["id"] for f in children(fid,"name='render_status.json'"));set_state(fid,"rendering")
    def finish(**kw):
        if kw.get("state") in("done","rejected"):st.update(stage="finished",overall_pct=100)
        elif kw.get("state")=="failed":st["stage"]="failed at: "+str(st.get("stage","start"))
        st.update(kw);st["finished"]=time.strftime("%Y-%m-%d %H:%M:%SZ",time.gmtime());put_json(fid,"render_status.json",st,files);set_state(fid,st["state"]);print("STATUS",json.dumps({k:v for k,v in st.items() if k!="log"}),flush=True)
    work=tempfile.mkdtemp(prefix="job_");here=os.path.dirname(os.path.abspath(__file__));tr=Tracker(fid,st,files);tr.stage("downloading files",2)
    try:
        zipfiles={}
        if zip_id:
            zp=os.path.join(work,"render_package.zip");download(zip_id,zp);zipfiles=extract_zip(zp,os.path.join(work,"pkg"))
            print("render_package.zip contains:",", ".join(sorted(zipfiles)),flush=True)
            if "render.json" not in zipfiles:raise RuntimeError("render_package.zip has no render.json at its top level")
            try:M=json.load(open(zipfiles["render.json"],encoding="utf-8-sig"))
            except Exception as e:raise RuntimeError("render.json inside the zip is not valid JSON: "+str(e)[:100])
        avail=dict(files)
        for zn in zipfiles:avail[zn]="zip"
        def fetch(name,dest):
            if name in zipfiles:shutil.copyfile(zipfiles[name],dest)
            else:download(files[name],dest)
        mp4name=title+".mp4"
        if M.get("skip_if_exists",True) and children(fid,"name='%s'"%mp4name.replace("'","\\'")):
            return finish(state="skipped",reason=f"{mp4name} already exists in this folder")
        hn=pick(avail,M.get("html","animation.html"),".html");an=pick(avail,M.get("audio","audio.mp3"),".mp3")
        sn=pick(avail,M.get("srt"),".srt",exclude=("max6",)) if M.get("srt") else pick(avail,None,".srt",exclude=("max6",))
        xn=M.get("sfx","sfx.json") if M.get("sfx","sfx.json") in avail else None
        if not hn:raise RuntimeError("no animation.html in the package or the folder")
        if not an:raise RuntimeError("no audio.mp3 in the folder")
        hp,ap_=os.path.join(work,"animation.html"),os.path.join(work,"audio.mp3");fetch(hn,hp);fetch(an,ap_)
        sp=xp=None
        if sn:sp=os.path.join(work,"captions.srt");fetch(sn,sp)
        if xn and not M.get("no_soundtrack"):xp=os.path.join(work,"sfx.json");fetch(xn,xp)
        fd=os.path.expanduser("~/.fonts");os.makedirs(fd,exist_ok=True);nf=0
        for n in avail:
            if n.lower().endswith((".ttf",".otf")):fetch(n,os.path.join(fd,n));nf+=1
        if nf:sh(["fc-cache","-f"])
        W,H=str(M.get("w",1920)),str(M.get("h",1080));settle=M.get("settle","raf2")
        # ---- gatekeeper: fail fast with plain-English problems
        tr.stage("preflight check",4)
        pc=[sys.executable,os.path.join(here,"render_html.py"),"preflight","--html",hp,"--audio",ap_,"--w",W,"--h",H,"--settle",settle]+(["--sfx-json",xp] if xp else [])
        prc,pout=run_stream(pc);pj=last_json(pout)
        pre_warn=[p["problem"][:160] for p in pj.get("problems",[]) if p.get("severity")=="warn"]
        if prc!=0 or not pj.get("ok"):
            msgs=[p["problem"] for p in pj.get("problems",[]) if p.get("severity")=="fail"] or [pout[-400:]]
            raise RuntimeError("PREFLIGHT FAILED, nothing was rendered. Fix this and queue it again: "+" | ".join(msgs)[:1200])
        mp4=os.path.join(work,mp4name);sr=os.path.join(work,"sfx_report.json")
        cmd=[sys.executable,os.path.join(here,"render_html.py"),"render","--html",hp,"--audio",ap_,"--out",mp4,"--w",W,"--h",H,"--fps",str(M.get("fps",30)),"--codec",M.get("codec","h265"),"--maxrate",str(M.get("maxrate","8M")),"--preset",M.get("preset","fast"),"--settle",settle,"--lufs",str(M.get("lufs",-16)),"--music-vol",str(M.get("music_vol",0.9))]
        if M.get("crf") is not None:cmd+=["--crf",str(M["crf"])]
        if M.get("no_soundtrack"):cmd+=["--no-soundtrack"]
        if xp:cmd+=["--sfx-json",xp,"--sfx-report",sr,"--sfx-gain",str(M.get("sfx_gain",1.0))]
        t0=time.time();tr.stage("rendering frames",5);rc,rout=run_stream(cmd,tr.line);log=rout[-3000:]
        if rc!=0 or not os.path.exists(mp4):raise RuntimeError("render failed:\n"+log[-1500:])
        rj=last_json(rout);render_min=round((time.time()-t0)/60,1)
        sfx_n=(rj.get("sfx") or {}).get("placed",0)
        if xp and not rj.get("soundtrack_mixed") and json.load(open(xp,encoding="utf-8-sig")):raise RuntimeError("sfx.json lists sound effects but none were mixed into the video")
        qa_json=os.path.join(work,"qa.json");tr.stage("quality checks",93)
        qcmd=[sys.executable,os.path.join(here,"qa_video.py"),"--video",mp4,"--audio",ap_,"--w",W,"--h",H,"--fps",str(M.get("fps",30)),"--codec","h264" if M.get("codec")=="h264" else "hevc","--json",qa_json]
        if os.path.exists(sr):qcmd+=["--sfx-report",sr]
        if sp:qcmd+=["--srt",sp,"--max-caption-words",str(M.get("max_caption_words",0))]
        else:qcmd+=["--no-subs"]
        qrc,qout=run_stream(qcmd)
        qa=json.load(open(qa_json)) if os.path.exists(qa_json) else {"pass":False,"issues":[{"severity":"fail","check":"qa","detail":"QA tool produced no report: "+qout[-300:]}],"metrics":{}}
        fails=[i for i in qa.get("issues",[]) if i.get("severity")=="fail"];warns=[i for i in qa.get("issues",[]) if i.get("severity")=="warn"]
        size_mb=round(os.path.getsize(mp4)/1e6,1);rejected=bool(fails) and M.get("gate","strict")=="strict"
        existing={f["name"]:f["id"] for f in children(fid)}
        tr.stage("uploading to Drive",96)
        qa["sfx_placed"]=sfx_n;put_json(fid,title+".qa.json",qa,existing)
        outname=(title+".REJECTED.mp4") if rejected else mp4name
        up=upload(path=mp4,name=outname,parent=fid,mime="video/mp4",replace_id=existing.get(outname))
        summary=dict(size_mb=size_mb,render_minutes=render_min,sfx_placed=sfx_n,qa_pass=not fails,qa_fails=[i["check"]+": "+i["detail"][:120] for i in fails][:10],qa_warnings=pre_warn+[i["check"]+": "+i["detail"][:120] for i in warns][:10],metrics=qa.get("metrics",{}),mp4_file_id=up.get("id"),mp4_link=up.get("webViewLink"))
        finish(state="rejected" if rejected else "done",**summary,note=("QA failed; the video was saved as .REJECTED.mp4 in this folder. Tell GLM to fix the listed issues and queue it again." if rejected else ""))
    except Exception as e:
        finish(state="failed",error=str(e)[-1500:]);return False
    finally:shutil.rmtree(work,ignore_errors=True)
    return True
def still_ready(j):
    """Claim check right before starting: another run may have taken this video a moment ago."""
    names={f["name"] for f in children(j["folder_id"])}
    return ("render.json" in names or "render_package.zip" in names) and "render_status.json" not in names
def main():
    ap=argparse.ArgumentParser();s=ap.add_subparsers(dest="cmd",required=True);l=s.add_parser("list");l.add_argument("--max-jobs",type=int,default=20);r=s.add_parser("run");r.add_argument("--max-jobs",type=int,default=5);r.add_argument("--only")
    a=ap.parse_args();jobs=ready_jobs()
    if a.cmd=="list":
        jobs=jobs[:a.max_jobs]
        print(json.dumps([{"title":j["name"],"folder_id":j["folder_id"]} for j in jobs]))
        go=os.environ.get("GITHUB_OUTPUT")
        if go:
            matrix={"include":[{"folder_id":j["folder_id"],"title":j["name"]} for j in jobs]}
            open(go,"a").write(f"has_jobs={'true' if jobs else 'false'}\ncount={len(jobs)}\nmatrix={json.dumps(matrix,separators=(',',':'))}\n")
        return 0
    if a.only:jobs=[j for j in jobs if j["folder_id"]==a.only]
    bad=0
    for j in jobs[:a.max_jobs]:
        print("== job:",j["name"],flush=True)
        if not still_ready(j):print("   already taken by another run, skipping",flush=True);continue
        if process(j) is False:bad+=1
    return 1 if bad else 0
if __name__=="__main__":sys.exit(main())
