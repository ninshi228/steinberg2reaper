"""Check converted timing against an original mixdown:

    verify_timing.py "Song.cpr" "Song mixdown.wav"

Builds a loudness envelope from the converted timeline and correlates it with the mix."""
import sys,os,struct,math,array
sys.path.insert(0,os.path.dirname(os.path.abspath(__file__)))
from steinberg2rpp import *
H=200
def wavinfo(p):
    f=open(p,'rb'); f.read(12)
    while True:
        h=f.read(8)
        if len(h)<8: raise ValueError(p)
        tag,n=h[:4],struct.unpack('<I',h[4:])[0]
        if tag==b'fmt ': fmt=f.read(n+(n&1))
        elif tag==b'data': return f.tell(),n,struct.unpack_from('<HHIIHH',fmt),p
        else: f.seek(n+(n&1),1)
cache={}
def envelope(p,step=7):
    if p in cache: return cache[p]
    off,n,(kind,ch,rate,_,align,bits),_p=wavinfo(p)
    d=open(p,'rb').read()[off:off+n]
    w=bits//8; out=[]
    blk=rate//H*align
    if kind in (1,65534) and bits in(16,24):
        for s in range(0,len(d)-blk+1,blk):
            lo=d[s+w-2:s+blk:align*step]; hi=d[s+w-1:s+blk:align*step]
            b=bytearray(2*len(hi)); b[0::2]=lo[:len(hi)]; b[1::2]=hi
            a=array.array('h',bytes(b)); out.append(sum(x*x for x in a)/len(a)/32768**2)
    elif bits==32:
        for s in range(0,len(d)-blk+1,blk):
            a=array.array('f',d[s:s+blk]); a=a[::step*ch+(1 if ch==2 else 0)]
            out.append(sum(x*x for x in a)/len(a))
    else: raise ValueError((kind,bits))
    cache[p]=out; return out
def onset(power):
    e=[math.log10(x+1e-6) for x in power]
    return [max(0.0,e[i]-e[i-2]) if i>=2 else 0.0 for i in range(len(e))]
def norm(v):
    m=sum(v)/len(v); v=[x-m for x in v]; s=math.sqrt(sum(x*x for x in v)) or 1
    return [x/s for x in v]
def predict(proj):
    p=Project(proj); bpm,_,_=p.tempo(); tr=p.tracks(60/bpm/480)
    N=int(420*H); tl=[0.0]*N; muted_depth=None; end=0
    for t in tr:
        if muted_depth is not None and t['depth']>muted_depth: continue
        muted_depth=t['depth'] if t['mute'] else None
        if t['mute']: continue
        g=t['chan']['vol'] if t['chan'] and t['chan']['vol'] is not None else 1
        for it in t['items']:
            if it['mute'] or 'file' not in it or not it['path']: continue
            env=envelope(it['path']); a=int(it['pos']*H); o=int(round((it['off']-(it['pos']*H-a)/H)*H)); n=int(it['len']*H)
            for k in range(n):
                if 0<=o+k<len(env) and a+k<N:
                    fade=1.0; x=k/H
                    if it['fin']>0 and x<it['fin']: fade*=x/it['fin']
                    if it['fout']>0 and it['len']-x<it['fout']: fade*=max(0,(it['len']-x)/it['fout'])
                    tl[a+k]+=env[o+k]*(g*it['vol']*fade)**2
            end=max(end,a+n)
    return tl[:end]
def corr(pred,mix,lag):   # mix[i] ~ pred[i+lag]
    s=0.0
    lo=max(0,-lag); hi=min(len(mix),len(pred)-lag)
    return sum(map(float.__mul__,mix[lo:hi],pred[lo+lag:hi+lag]))
def best(pred,mix,lags): 
    r=[(corr(pred,mix,l),l) for l in lags]; r.sort(reverse=True); return r
if __name__=='__main__':
    proj,mixfile=sys.argv[1],sys.argv[2]
    pr=predict(proj); mx=envelope(mixfile)
    P=norm(onset(pr)); M=norm(onset(mx))
    # coarse search at 20 Hz
    Pc=[sum(P[i:i+10]) for i in range(0,len(P)-9,10)]; Mc=[sum(M[i:i+10]) for i in range(0,len(M)-9,10)]
    Pc=norm(Pc); Mc=norm(Mc)
    c=best(Pc,Mc,range(-100*20,200*20))
    print('timeline',len(pr)/H,'mix',len(mx)/H)
    print('coarse peaks',[(round(v,3),l/20) for v,l in c[:5]])
    r=best(P,M,range(c[0][1]*10-40,c[0][1]*10+41)); lag=r[0][1]
    print('fine lag %.3f s score %.3f  next-best(>50ms away) %.3f'%(lag/H,r[0][0],max([v for v,l in r if abs(l-lag)>10])))
    W=20*H
    for w in range(0,len(M)-W//2,W):
        seg=M[w:w+W]
        pp=[P[i+lag] if 0<=i+lag<len(P) else 0.0 for i in range(w-100,w+len(seg)+100)]
        sc=[(corr(pp,norm(seg),100+d),d) for d in range(-100,101)]
        a=norm(pp[100:100+len(seg)]) if any(pp) else pp[100:100+len(seg)]
        v,d=max(sc)
        n2=math.sqrt(sum(x*x for x in norm(pp)[100+d:100+d+len(seg)])) or 1
        print('  window %3d-%3d s: residual offset %+4d ms'%(w/H,(w+len(seg))/H,d*5), 'strength %.2f'%(corr(norm(pp[100+d:100+d+len(seg)]) if len(pp[100+d:100+d+len(seg)])==len(seg) else pp,norm(seg),0)))
