"""Offline test for the stale-candle freeze of execution variants (2026-12-28): a base signal closes at TP1, its variant
(runner / TP2 / ladder / partial TP1) stays open, and no newer active signal uses that exact symbol string, so update_signals()
stops refreshing the symbol's candle cache and the variant never sees its later exit. refresh_variant_candles() must refresh it.
No network (candles() stubbed). Never touches this directory's tracker.db: engine copied to a temp dir. PAPER ONLY.
usage: python3 test_variant_stale_candles.py"""
import os,sys,shutil,tempfile,subprocess
HERE=os.path.dirname(os.path.abspath(__file__))
HARNESS=r'''
import sys,json,os,time,inspect; sys.argv=["x"]
import numpy as np, pandas as pd, tracker as T
n=0
T.hl_meta=lambda: json.load(open("hl_meta.json"))
T.btc_trend=lambda n=None: None
M=60_000; now=int(time.time()*1000)//M*M
t0=now-10*86400_000                      # filled 10 days ago
tp1_i=120                               # base hits TP1 2h after fill
exit_i=30*60                            # later candles: TP2 touched 30h after fill
N=10*1440                               # full history up to now
e=100.0; tp1=103.0; tp2=105.0; tp3=107.0; stop=e-(tp1-e)/T.CFG["stop_rr"]
def bar(i):
    if i<tp1_i: return (100.5,100.8,100.2,100.5)
    if i<exit_i: return (103.2,103.6,101.5,103.2)      # past TP1, below TP2, above BE
    return (105.2,105.6,103.0,105.2)                    # TP2 touched
def full(sym_shift=0):
    return np.array([[t0+i*M,*bar(i),M,0] for i in range(N)],dtype=float)
CUT=tp1_i+30                            # cache froze 30 min after the base TP1 exit
os.makedirs("candle_cache",exist_ok=True)
def reset_cache(): np.save("candle_cache/AAVE_USD.npy",full()[:CUT])
calls=[]
def fake_candles(sym,start):
    calls.append(sym)
    if sym=="AAVE/USD": np.save("candle_cache/AAVE_USD.npy",full())
    return T.cached(sym)
T.candles=fake_candles
cfg=T.CFG["portfolios"]
T.CFG["portfolios"]={k:cfg[k] for k in ("MAIN","MAIN_TP2","RUNNERS","MAIN_HALFTP1","MAIN_LADDER72")}
def fresh_db(extra_active=False):
    if os.path.exists("tracker.db"): os.remove("tracker.db")
    c=T.db()
    def put(k,sym,status,fill,xt,reason):
        row=dict(key=k,symbol=sym,timeframe="4h",direction="Long",entry_low=99.5,entry_high=100.0,tp1=tp1,tp2=tp2,tp3=tp3,
                 invalid=110.0,dt="x",raw_text="",source="ask_thor",format="new",start_ts=fill-3600_000,first_seen_ts=fill-3600_000,
                 status=status,fill_ts=fill,entry=e,stop=stop,exit_ts=xt,exit_px=(tp1 if reason=="tp1" else None),reason=reason,
                 last_ts=(xt if xt else fill),last_px=103.2,note=None,px_src="test")
        c.execute(f"insert into signals ({','.join(row)}) values ({','.join('?'*len(row))})",list(row.values()))
    put("aave","AAVE/USD","closed",t0,t0+tp1_i*M,"tp1")
    if extra_active: put("aave2","AAVE/USD","filled",now-3600_000,None,None)
    c.commit(); return c
def vt(c,p):
    return c.execute("select status,reason from trades where portfolio=? and key='aave'",(p,)).fetchone()
V=("MAIN_TP2","RUNNERS","MAIN_HALFTP1","MAIN_LADDER72")
# 1: bug reproduced: without the refresh the frozen cache leaves every variant open
reset_cache(); c=fresh_db(); T.confluence(c); T.portfolios(c)
assert all(vt(c,p) and vt(c,p)[0]=="open" for p in V),[vt(c,p) for p in V]; n+=1
# 2: refresh_variant_candles fetches the stale symbol once and extends its cache to now
calls.clear(); got=T.refresh_variant_candles(c)
a=T.cached("AAVE/USD")
assert got==["AAVE/USD"] and calls==["AAVE/USD"] and a[-1,0]+a[-1,5]>=now-2*M,(got,calls,len(a)); n+=1
# 3: variants now resolve on the later candles (TP2 for TP2/runners/partial, 72h time stop for the ladder)
T.portfolios(c)
r={p:vt(c,p) for p in V}
assert r["MAIN_TP2"]==("closed","tp2") and r["RUNNERS"][0]=="closed" and r["MAIN_HALFTP1"][0]=="closed",r
assert all(v[0]=="closed" for v in r.values()),r; n+=1
print("variant exits after refresh:",r)
# 4: idempotent: cache now current -> no further fetch
calls.clear(); assert T.refresh_variant_candles(c)==[] and calls==[]; n+=1
# 5: symbol with an active base signal is left to update_signals (no duplicate fetch)
reset_cache(); c=fresh_db(extra_active=True); calls.clear()
assert T.refresh_variant_candles(c)==[] and calls==[]; n+=1
# 6: stale cache but every variant already resolved on it -> no fetch
reset_cache(); c=fresh_db(); c.execute("update signals set direction='Long'")
npx=full()[:CUT].copy(); npx[:,1:5]=[97.0,97.2,96.5,97.0]   # below the stop: variants stopped out
npx[:5,1:5]=[100.5,100.8,100.2,100.5]; np.save("candle_cache/AAVE_USD.npy",npx)
calls.clear(); assert T.refresh_variant_candles(c)==[] and calls==[]; n+=1
# 7: wired into cycle() between update_signals and portfolios
src=inspect.getsource(T.cycle); assert src.index("update_signals(c)")<src.index("refresh_variant_candles(c)")<src.index("portfolios(c)"); n+=1
print("variant stale candles:",n,"checks passed")
'''
tmp=tempfile.mkdtemp(prefix="thor_vsc_")
try:
    dst=os.path.join(tmp,"engine"); shutil.copytree(HERE,dst,ignore=shutil.ignore_patterns("tracker.db","candle_cache","*.log","heartbeat"))
    r=subprocess.run([sys.executable,"-c",HARNESS],cwd=dst,capture_output=True,text=True)
    print(r.stdout,r.stderr); sys.exit(r.returncode)
finally:
    shutil.rmtree(tmp,ignore_errors=True)
