"""Offline tests for the 2026-12-20 reliability bundle. PAPER ONLY. No network (requests stubbed), never touches this
directory's tracker.db: the engine is copied to a temp dir. usage: python3 test_reliability.py"""
import os,sys,shutil,tempfile,subprocess
HERE=os.path.dirname(os.path.abspath(__file__))
HARNESS=r'''
import sys,json,os,time; sys.argv=['x']
import numpy as np, pandas as pd, tracker as T
DAY=T.DAYMS; n=0
class Rq:
    def __init__(s,seq): s.seq=list(seq); s.calls=0
    def post(s,*a,**k):
        s.calls+=1; v=s.seq.pop(0) if s.seq else []
        if isinstance(v,Exception): raise v
        return type('R',(),{'json':lambda self:v})()
    def get(s,*a,**k): raise RuntimeError('no network in test')
T._pause=lambda:None
T.hl_meta=lambda: json.load(open('hl_meta.json'))
now=int(time.time()*1000); today=now//DAY
good=[dict(t=(today-i)*DAY,h=str(2+i),l=str(1+i),c=str(1.5+i)) for i in range(1,300)]
want={int(x['t'])//DAY:(float(x['h']),float(x['l']),float(x['c'])) for x in good}
fp=T._daily_path('BTC/USD')
if os.path.exists(fp): os.remove(fp)
# 1: complete fetch -> same dict as before + persisted to candle_cache/_daily_BTC_USD.npy
T.DAILY.clear(); T.requests=Rq([good]); d1=T.daily_candles('BTC/USD')
assert d1==want and os.path.exists(fp) and os.path.dirname(fp)==T.CDIR,(len(d1 or {}),fp); n+=1
# 2: new process simulation, HL healthy -> fresh snapshot preferred (identical to legacy result), disk rewritten
T.DAILY.clear(); T.requests=Rq([good]); d2=T.daily_candles('BTC/USD')
assert d2==want and T.requests.calls==1 and T._daily_load('BTC/USD')[0]==want; n+=1
# 3: next UTC day + HL outage -> disk fallback (completed days), not None
real_time=T.time.time; T.time.time=lambda: real_time()+86400
T.DAILY.clear(); T.requests=Rq([RuntimeError('down'),RuntimeError('down')]); d3=T.daily_candles('BTC/USD')
assert d3==want and T.requests.calls==2; n+=1
# 4: next UTC day + truncated (empty) snapshot -> disk fallback, not {}
T.DAILY.clear(); T.requests=Rq([[],[]]); d4=T.daily_candles('BTC/USD')
assert d4==want; n+=1
# 5: next UTC day + good fetch -> fresh data used and disk refreshed
good2=good+[dict(t=today*DAY,h='9',l='8',c='8.5')]
T.DAILY.clear(); T.requests=Rq([good2]); d5=T.daily_candles('BTC/USD')
disk,dd=T._daily_load('BTC/USD')
assert d5[today]==(9.0,8.0,8.5) and T._daily_load('BTC/USD')[0]==d5 and T._daily_load('BTC/USD')[1]==today+1; n+=1
# 6: failure with no disk cache -> unchanged legacy result (None)
os.remove(T._daily_path('ETH/USD')) if os.path.exists(T._daily_path('ETH/USD')) else None
T.DAILY.clear(); T.requests=Rq([RuntimeError('down'),RuntimeError('down')]); assert T.daily_candles('ETH/USD') is None; n+=1
T.time.time=real_time
# 7: asset_ema_ok memo: known decision survives missing data; without sym legacy None
T.EMA_MEMO.clear(); T.EMA_NEW.clear()
k=today-1; UP={d:(100+i*1.01,99+i,100.0+i) for i,d in enumerate(range(k-260,k+1))}
t=(k+1)*DAY+3600_000
v=T.asset_ema_ok(UP,t,'Long',200,'BTC/USD'); assert v is True and len(T.EMA_NEW)==1; n+=1
assert T.asset_ema_ok(None,t,'Long',200,'BTC/USD') is True; n+=1          # memoised -> not skip_asset_ema_nodata
assert T.asset_ema_ok(None,t,'Long',200) is None; n+=1                  # legacy signature unchanged
assert T.asset_ema_ok(UP,t,'Short',200,'BTC/USD') is False; n+=1        # direction is part of the key
# 8: memo persisted in tracker.db by portfolios() and reloaded
c=T.db(); pend=list(T.EMA_NEW); T.portfolios(c)   # portfolios() reloads the memo from db at its start (as in a cycle)
rows=c.execute('select symbol,fill_ts,direction,n,ok from asset_ema_memo').fetchall(); assert ('BTC/USD',t,'Long',200,1) in rows,rows; n+=1
T.EMA_MEMO.clear(); T.portfolios(c); assert T.EMA_MEMO.get(('BTC/USD',t,'Long',200))==1; n+=1
c.close()
# 9: backfill prepends older fallback bars and keeps every cached bar
f=os.path.join(T.CDIR,'TEST_USD.npy'); M=60000
cached=np.array([[1000*M+i*M,1,2,0.5,1.5,M,0] for i in range(50)],dtype=float); np.save(f,cached)
T._fallback=lambda s,a,b: [[1000*M-(10-i)*M,1,2,0.5,1.5,M,1] for i in range(10)] if b<=1000*M else []   # older window only
T.hl_meta=lambda: {'assets':{}}
T._hl=lambda *a: []
out=T.candles('TEST/USD',990*M); after=np.load(f)
assert len(after)==60 and all(((after[:,0]==r[0]).any()) for r in cached) and after[0,0]==990*M,len(after); n+=1
assert (np.diff(after[:,0])>0).all(); n+=1
# 10: fallback empty -> cache untouched (never wiped)
np.save(f,cached); T._fallback=lambda s,a,b: []
T.candles('TEST/USD',990*M); after=np.load(f); assert len(after)==50 and (after==cached).all(); n+=1
# 11: markx COIN alias
T.MARKS.clear(); T.MARKS['ABCCOIN']=3.5
assert T.markx('ABC/USD')==(3.5,'hyperliquid'); n+=1
T.MARKS['ABC']=4.0; assert T.markx('ABC/USD')==(4.0,'hyperliquid'); n+=1
# 12: heartbeat written before dashboard.build
import inspect; src=inspect.getsource(T.cycle)
assert src.index("os.replace('heartbeat.tmp','heartbeat')")<src.index('dashboard.build(c)'); n+=1
# 13: ext_candles stored in candle_cache/
import dashboard as DB_; dsrc=inspect.getsource(DB_.ext_candles)
assert "os.path.join(cd,'ext_candles.json')" in dsrc; n+=1
# 14: config stale grace
assert T.CC.get('stale_grace_min')==15; n+=1
print('OK',n)
'''
def main():
    d=tempfile.mkdtemp(prefix='thor_reliability_test_')
    try:
        for f in os.listdir(HERE):
            if f.endswith(('.py','.yaml','.json','.html','.txt')) and f not in ('tracker.db','heartbeat','ingested.txt','inbox_report.json'): shutil.copy(os.path.join(HERE,f),d)
        r=subprocess.run([sys.executable,'-c',HARNESS],cwd=d,capture_output=True,text=True,timeout=180,env={**os.environ,'TZ':'America/Phoenix'})
        if r.returncode or 'OK' not in r.stdout: print(r.stdout[-2000:],r.stderr[-3000:]); print('FAIL test_reliability'); sys.exit(1)
        print(f'test_reliability: {r.stdout.split()[-1]}/20 OK (daily disk cache + outage fallback, asset_ema memo persisted, backfill prepend keeps cache, markx COIN alias, heartbeat before dashboard, ext_candles in candle_cache, stale_grace_min 15)')
    finally: shutil.rmtree(d,ignore_errors=True)
if __name__=='__main__': main()
