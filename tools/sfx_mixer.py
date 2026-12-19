#!/usr/bin/env python3
"""Python sound-effects mixer. Turns sfx.json into a soundtrack WAV (same length as the narration) with every effect
placed at its exact time. Nothing is played in a browser, so the result is the same every run.

  python3 tools/sfx_mixer.py --sfx sfx.json --duration 676.36 --out qa/sfx.wav [--gain 1.0] [--report qa/sfx_report.json]

sfx.json:  [{"t": 12.4, "dur": 0.6, "prompt": "soft whoosh", "gain": 0.22}, ...]      (or {"sfx": [ ... ]})
  t      seconds into the audio (absolute)         dur    0.2-3.0 seconds (clamped)
  prompt plain English; the family is picked from keywords      gain  optional peak level 0.05-0.40
Families: thud/impact, whoosh, click, rustle (paper/page), chime/bell/glass, hum/swell, heartbeat, footstep, rain, wind, buzz.
Exit code 1 when the file is invalid or an effect would be silent. The narration is never touched here."""
import argparse,json,math,sys,wave
import numpy as np
SR=48000
FAM=[("heartbeat",("heartbeat","heart beat","pulse","heart")),("footstep",("footstep","footsteps","step","walk","stride","stomp")),
 ("buzz",("buzz","vibrat","phone")),("impact",("impact","slam","boom","bang","crash","smash","explosion")),
 ("thud",("thud","thump","knock","hit","drop","door","stone","punch","tap on")),("whoosh",("whoosh","swoosh","swish","whip","zoom","transition","swipe","pass by")),
 ("rustle",("rustle","paper","page","turn","shuffle","cloth","scrape","scroll","parchment")),("chime",("chime","bell","glass","ding","sparkle","ring","ping","bright","magic")),
 ("click",("click","tick","switch","button","typing","key","latch","lock","snap")),("rain",("rain","ambience","ambient","room tone","crowd","murmur")),
 ("wind",("wind","breeze","gust","howl")),("hum",("hum","swell","drone","riser","rise","tension","rumble","pad","build","low tone"))]
PEAK={"heartbeat":.30,"footstep":.25,"buzz":.20,"impact":.35,"thud":.33,"whoosh":.22,"rustle":.18,"chime":.18,"click":.20,"rain":.12,"wind":.15,"hum":.20,"fallback":.15}
def family(prompt):
    p=prompt.lower()
    for name,keys in FAM:
        if any(k in p for k in keys):return name
    return "fallback"
def _noise(rng,n):return rng.standard_normal(n).astype(np.float64)
def _filt(x,lo=None,hi=None):
    X=np.fft.rfft(x);f=np.maximum(np.fft.rfftfreq(len(x),1/SR),1.0);m=np.ones_like(f)
    if lo:m*=1/(1+(lo/f)**4)
    if hi:m*=1/(1+(f/hi)**4)
    return np.fft.irfft(X*m,len(x))
def _env_exp(n,attack,tau):
    t=np.arange(n)/SR;e=np.exp(-t/max(tau,1e-3));a=max(1,int(attack*SR));e[:a]*=np.linspace(0,1,a);return e
def _thud(rng,dur,deep=1.0):
    n=int(dur*SR);t=np.arange(n)/SR;f=60+25*np.exp(-t/0.05)*deep+rng.uniform(0,12);ph=2*np.pi*np.cumsum(f)/SR
    x=np.sin(ph)*_env_exp(n,0.005,dur/4)
    k=min(n,int(0.02*SR));c=_filt(_noise(rng,k),hi=900)*np.linspace(1,0,k);x[:k]+=0.5*c/np.max(np.abs(c)+1e-9);return x
def _whoosh(rng,dur,soft=1.0):
    n=int(dur*SR);x=_noise(rng,n);t=np.linspace(0,1,n);bands=[(250,600),(500,1200),(900,2200),(1500,3600),(900,2000),(400,900)]
    out=np.zeros(n);
    for i,(lo,hi) in enumerate(bands):
        c=(i+0.5)/len(bands)*0.9+0.05 if i<5 else 0.95;w=np.exp(-((t-c)/0.16)**2);out+=_filt(x,lo,hi)*w
    return out*np.sin(np.pi*t)**1.5*soft
def _click(rng,dur):
    n=int(min(dur,0.12)*SR);t=np.arange(n)/SR;f=rng.uniform(900,1500);x=np.sign(np.sin(2*np.pi*f*t))*(t<0.02)*np.exp(-t/0.012);return x
def _rustle(rng,dur):
    n=int(dur*SR);x=np.zeros(n);b=int(0.03*SR)
    for _ in range(max(3,min(9,int(dur*6)))):
        s=int(rng.uniform(0,max(1,n-b)));seg=_filt(_noise(rng,b),1500,4000)*np.hanning(b);x[s:s+b]+=seg
    return x
def _chime(rng,dur):
    n=int(dur*SR);t=np.arange(n)/SR;f=rng.choice([660,784,880,988]);x=np.zeros(n)
    for m,g in((1,1),(2.76,.5),(5.4,.25)):x+=g*np.sin(2*np.pi*f*m*t)*_env_exp(n,0.003,dur/3.5/(1+0.4*(m-1)))
    return x
def _hum(rng,dur):
    n=int(dur*SR);t=np.arange(n)/SR;x=np.zeros(n);f0=rng.choice([55,65,82])
    for cents in(-4,0,4):
        f=f0*2**(cents/1200);x+=2*((f*t)%1.0)-1
    return _filt(x,hi=400)*np.sin(np.pi*np.linspace(0,1,n))**1.5
def _heart(rng,dur):
    n=int(dur*SR);x=np.zeros(n);beat=0.9;k=0
    while k*beat<dur-0.2 and k<12:
        for j,(off,g) in enumerate(((0,1.0),(0.25,0.6))):
            s=int((k*beat+off)*SR);th=_thud(rng,0.14,0.6)*g;e=min(n,s+len(th))
            if s<n:x[s:e]+=th[:e-s]
        k+=1
    return x
def _foot(rng,dur):
    n=int(dur*SR);x=np.zeros(n);k=0
    while k*0.5<dur-0.1 and k<10:
        s=int(k*0.5*SR);m=int(0.09*SR);st=(_filt(_noise(rng,m),60,700)*_env_exp(m,0.002,0.03));e=min(n,s+m)
        if s<n:x[s:e]+=st[:e-s]*(1.0 if k%2==0 else 0.85)
        k+=1
    return x
def _rain(rng,dur):
    n=int(dur*SR);x=_filt(_noise(rng,n),900,7000);return x*np.minimum(1,np.minimum(np.linspace(0,1,n)*6,np.linspace(1,0,n)*6))
def _wind(rng,dur):
    n=int(dur*SR);t=np.arange(n)/SR;x=_filt(_noise(rng,n),150,900);lfo=0.6+0.4*np.sin(2*np.pi*rng.uniform(0.3,0.7)*t+rng.uniform(0,6));return x*lfo*np.sin(np.pi*np.linspace(0,1,n))**0.7
def _buzz(rng,dur):
    n=int(min(dur,1.0)*SR);t=np.arange(n)/SR;x=np.sign(np.sin(2*np.pi*160*t));g=((t%0.35)<0.18)*1.0;return _filt(x*g,hi=2500)
def _impact(rng,dur):
    n=int(dur*SR);x=_thud(rng,dur,1.4);k=min(n,int(0.25*SR));b=_filt(_noise(rng,k),hi=2500)*np.exp(-np.arange(k)/SR/0.05);x[:k]+=0.6*b/np.max(np.abs(b)+1e-9);return x
SYN={"thud":_thud,"impact":_impact,"whoosh":_whoosh,"click":_click,"rustle":_rustle,"chime":_chime,"hum":_hum,"heartbeat":_heart,"footstep":_foot,"rain":_rain,"wind":_wind,"buzz":_buzz,"fallback":lambda r,d:_whoosh(r,d,0.6)}
def synth(fam,dur,seed):
    rng=np.random.default_rng(seed);x=SYN[fam](rng,dur);x=x-np.mean(x)*(0 if fam in("hum",) else 1)
    pk=float(np.max(np.abs(x)))
    if pk<1e-9:return x
    x=x/pk;n=len(x);fi=min(int(0.003*SR),n//4);fo=min(int(0.02*SR),n//3)
    if fi:x[:fi]*=np.linspace(0,1,fi)
    if fo:x[-fo:]*=np.linspace(1,0,fo)
    return x
def load(path):
    d=json.load(open(path,encoding="utf-8-sig"));d=d.get("sfx",d) if isinstance(d,dict) else d
    if not isinstance(d,list):raise ValueError("sfx.json must be a list of events or {\"sfx\": [...]}")
    return d
def build(path,duration,out_wav=None,gain=1.0):
    ev=load(path);problems=[];fatal=[];out=np.zeros(int(math.ceil(duration*SR))+SR//10,dtype=np.float64);rows=[];fams={}
    if len(ev)>400:fatal.append(f"{len(ev)} events is too many (max 400)")
    for i,e in enumerate(ev[:400]):
        try:t=float(e["t"]);dur=float(e.get("dur",0.5));pr=str(e["prompt"]).strip()
        except Exception:fatal.append(f"event {i}: needs numeric t, dur and a text prompt");continue
        if not pr:fatal.append(f"event {i}: empty prompt");continue
        if t<0:fatal.append(f"event {i}: t is negative ({t})");continue
        if t>=duration:problems.append(f"event {i} at {t:.2f}s is after the end of the audio ({duration:.2f}s): dropped");rows.append({"i":i,"t":t,"state":"dropped"});continue
        d2=min(3.0,max(0.2,dur))
        if d2!=dur:problems.append(f"event {i}: dur {dur} clamped to {d2}")
        fam=family(pr);pk=float(e.get("gain",PEAK[fam]));pk=min(0.4,max(0.05,pk))*gain
        x=synth(fam,d2,1000+i)*pk;s=int(round(t*SR));end=min(len(out),s+len(x));out[s:end]+=x[:end-s]
        seg=x[:end-s];rms=float(np.sqrt(np.mean(seg**2))) if len(seg) else 0.0
        if rms<1e-4:problems.append(f"event {i} ({pr!r}) would be silent")
        fams[fam]=fams.get(fam,0)+1;rows.append({"i":i,"t":round(t,3),"dur":d2,"family":fam,"prompt":pr[:60],"peak":round(pk,3),"rms":round(rms,4)})
    placed=[r for r in rows if r.get("family")];nfb=sum(1 for r in placed if r["family"]=="fallback")
    if nfb:problems.append(f"{nfb} prompts matched no sound family and use a soft whoosh: make the prompt clearer (door, step, whoosh, click, page turn, chime, heartbeat...)")
    out=out[:int(math.ceil(duration*SR))]
    pk=float(np.max(np.abs(out))) if len(out) else 0
    if pk>0.98:out=np.tanh(out)
    if out_wav:
        i16=(np.clip(out,-1,1)*32767).astype(np.int16);st=np.repeat(i16[:,None],2,axis=1)
        with wave.open(out_wav,"wb") as w:w.setnchannels(2);w.setsampwidth(2);w.setframerate(SR);w.writeframes(st.tobytes())
    return {"ok":not fatal and not any("silent" in p for p in problems),"fatal":fatal,"problems":problems,"summary":{"events":len(ev),"placed":len(placed),"dropped":len([r for r in rows if r.get("state")=="dropped"]),"fallback":nfb,"families":fams,"peak":round(pk,3)},"events":rows}
def main():
    ap=argparse.ArgumentParser();ap.add_argument("--sfx",required=True);ap.add_argument("--duration",type=float,required=True);ap.add_argument("--out",required=True);ap.add_argument("--gain",type=float,default=1.0);ap.add_argument("--report");a=ap.parse_args()
    try:r=build(a.sfx,a.duration,a.out,a.gain)
    except Exception as e:r={"ok":False,"fatal":[str(e)],"problems":[],"summary":{},"events":[]}
    if a.report:json.dump(r,open(a.report,"w"),indent=1)
    print(json.dumps({"ok":r["ok"],"fatal":r["fatal"],"problems":r["problems"][:10],"summary":r["summary"]}));return 0 if r["ok"] else 1
if __name__=="__main__":sys.exit(main())
