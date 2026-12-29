#!/usr/bin/env python3
"""THOR PAPER tracker. Paper only: reads public candles, never places orders, needs no keys.
Signal life cycle (same rules as backtest/engine.py):
  pending -> filled (a closed candle trades into [entry_low, entry_high]; fill = candle open clamped into the range)
          -> cancelled_invalid (Invalid touched before the fill; this wins if both happen in one candle)
          -> cancelled_timeout (no fill within timeouts_days[tf] of start)
  filled  -> tp1 | stop (stop = entry -/+ TP1 dist/stop_rr) | timeout (exit at close)
  Conservative: on the fill candle only the stop is checked; if stop and TP1 are both touched in one candle, the stop wins.
Portfolios are recomputed from all signals each cycle (deterministic): caps, 1% risk sizing, 24h pause.
"""
import os,sys,json,time,glob,shutil,sqlite3,traceback,math,re
import requests,yaml,pandas as pd,numpy as np
HERE=os.path.dirname(os.path.abspath(__file__)); os.chdir(HERE)
CFG=yaml.safe_load(open('config.yaml')); DB='tracker.db'; IV=300_000
TZ='-07:00'
def log(*a): print(time.strftime('%F %T'),*a,flush=True)
NUMRE=re.compile(r'(?<![\d.])[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?(?![\d.])')
def num(x):
    """first number in x: keeps minus signs (incl. unicode minus) and scientific notation (5.07e-6); '1.2.3' -> None"""
    if x is None or (isinstance(x,float) and math.isnan(x)): return None
    if isinstance(x,(int,float,np.integer,np.floating)): return float(x)
    t=str(x).replace(',','').replace('\u2212','-').replace('\u2013','-').replace('\u00d710^','e').replace('x10^','e').strip()
    if ':' in t: t=t.rsplit(':',1)[1]   # 'TP1: 0.0123' -> the value, not the label digit
    m=re.search(r'\d+\.\d+\.\d',t)
    if m: return None   # e.g. 1.2.3: not a number, don't guess
    m=NUMRE.search(t); return float(m.group()) if m else None
SUSPECT_PCT={'15m':0.05,'1h':0.05,'4h':0.15,'1d':0.15}   # max |entry mid / HL mid - 1| at ingest
def ladder_ok(r):
    """Thor level ladder (verified on all 528 stored signals: Thor's Invalid sits BEYOND TP3, it cancels a signal that ran away before filling).
    Long: 0 < entry_low <= entry_high < TP1 < TP2 < TP3 < Invalid; Short mirrored: Invalid < TP3 < TP2 < TP1 < entry_low <= entry_high."""
    lo,hi,t1,t2,t3,iv=(r[k] for k in ('entry_low','entry_high','tp1','tp2','tp3','invalid'))
    if min(lo,hi,t1,t2,t3,iv)<=0: return 'non-positive level'
    if lo>hi: return 'entry_low > entry_high'
    if r['direction']=='Short': ok=iv<t3<t2<t1<lo; want='Invalid < TP3 < TP2 < TP1 < entry_low'
    else: ok=hi<t1<t2<t3<iv; want='entry_high < TP1 < TP2 < TP3 < Invalid'
    return None if ok else 'ladder not '+want
def rescale_factor(mid,px):
    """THOR quotes some tiny coins scaled (SHIB 5.07 = 5.07e-6). Returns (factor, None) when levels are a clean power of 10 (>=100x) off
    the price, (1, None) when no rescale is needed, (None, reason) when the ratio is >=100x but not close to a power of 10 (ambiguous: refuse)."""
    if not px or px<=0 or not mid or mid<=0: return 1,None
    ratio=mid/px
    if 0.01<ratio<100: return 1,None
    e=math.log10(ratio); k=round(e)
    if abs(e-k)>math.log10(1.3): return None,f'ambiguous rescale: levels/price ratio {ratio:.4g} is not within 30% of a power of 10'
    return 10**k,None
def hl_mid(sym):
    b=base(sym)
    for k,f in [(b,1),('k'+b,1e-3),(b+'COIN',1)]:
        if k in MARKS: return MARKS[k]*f
    return None
def base(s): return (s[2:].replace('USDT','') if s.startswith('T:') else s.replace('/USD','')).replace('/','')
def coin(sym):
    """Hyperliquid coin for a Thor label (T:ATOMUSDT, ATOM/USD -> ATOM; SHIB -> kSHIB; FART -> FARTCOIN); non-HL labels -> base(sym)"""
    b=base(sym)
    if '/' in sym and not sym.endswith('/USD'): return sym   # crosses (SOL/BTC) are not HL perps
    try: A=hl_meta()['assets']
    except Exception: A={}
    return next((k for k in (b,'k'+b,b+'COIN') if k in A),b)
def dedup_key(r):
    """same signal = same HL coin + timeframe + direction + levels (label-independent). Dt is NOT part of it: Thor stacks several ladders
    under one Dt (118 coin/tf/dir/Dt groups with distinct levels in the DB), and an identical re-post with a newer Dt is the same trade."""
    return '|'.join([coin(r['symbol']),r['timeframe'],r['direction']]+[f"{float(r[k]):.10g}" for k in['entry_low','entry_high','tp1','tp2','tp3']])
def key(r): return '|'.join([r['symbol'],r['timeframe'],r['direction']]+[f"{float(r[k]):.10g}" for k in['entry_low','entry_high','tp1','tp2','tp3']])
COLS=['key','symbol','timeframe','direction','entry_low','entry_high','tp1','tp2','tp3','invalid','dt','raw_text','source','format','start_ts','first_seen_ts','status','fill_ts','entry','stop','exit_ts','exit_px','reason','last_ts','last_px','note','px_src']
def db():
    c=sqlite3.connect(DB); c.execute('drop table if exists trades'); c.execute(f"create table if not exists signals ({','.join(k+(' primary key' if k=='key' else '') for k in COLS)})")
    c.execute("create table if not exists trades (px_src,leverage,margin,liq_px,max_lev,lev_src,portfolio,confluence,htf_confluent,key,symbol,timeframe,direction,fill_ts,entry,stop,exit_ts,exit_px,reason,status,notional,ret,pnl,r,risk,boosted)")
    c.execute("create table if not exists equity (portfolio,ts,equity)")
    c.execute('create table if not exists trend_memo (symbol, start_ts integer, trend integer, primary key (symbol, start_ts))')
    c.execute('create table if not exists asset_ema_memo (symbol, fill_ts integer, direction, n integer, ok integer, primary key (symbol, fill_ts, direction, n))')
    have=[x[1] for x in c.execute('pragma table_info(signals)')]
    for col in['confluence','live_state','px_src','dedup_key']:
        if col not in have: c.execute(f'alter table signals add column {col}')
    if c.execute('pragma user_version').fetchone()[0]<1:   # one-time: re-check every All active catch with the late-catch rule
        c.execute("update signals set status='filled',last_ts=fill_ts,exit_ts=null,exit_px=null,reason=null where source like '%all_active%' and fill_ts is not null")
        c.execute('pragma user_version=1'); c.commit()
    if c.execute('pragma user_version').fetchone()[0]<2:   # one-time: pre-fix (adc4872) Dt stamps were parsed as local time -> recompute start as UTC and replay
        FIX=1791947359000   # 2026-10-13 20:09:19 -07:00, commit adc4872
        for k,dt,fs in c.execute("select key,dt,first_seen_ts from signals where source in ('ask_thor','alert') and dt is not null and first_seen_ts<? and status not in ('malformed','suspect','duplicate')",(FIX,)).fetchall():
            try: _t=pd.Timestamp(str(dt)); dts=ms(_t if _t.tzinfo else _t.tz_localize('UTC'))
            except Exception: continue
            st=min(max(dts,fs-CFG['max_backfill_hours']*3600_000),fs)   # first_seen_ts ~ check time (same cap as ingest)
            c.execute("update signals set start_ts=?,last_ts=?,status='pending',fill_ts=null,entry=null,stop=null,exit_ts=null,exit_px=null,reason=null,last_px=null,px_src=null where key=?",(st,st,k))
        c.execute('pragma user_version=2'); c.commit()
    if c.execute('pragma user_version').fetchone()[0]<3:   # one-time: label-independent dedup (T:ATOMUSDT == ATOM/USD). Keep the first-seen row,
        rows=c.execute("select key,symbol,timeframe,direction,entry_low,entry_high,tp1,tp2,tp3,status,source,first_seen_ts from signals").fetchall()
        G={}
        for r in rows:
            d=dict(zip(['key','symbol','timeframe','direction','entry_low','entry_high','tp1','tp2','tp3','status','source','first_seen_ts'],r))
            try: dk=dedup_key(d)
            except Exception: continue
            c.execute('update signals set dedup_key=? where key=?',(dk,d['key']))
            if d['status'] not in ('malformed','suspect','duplicate'): G.setdefault(dk,[]).append(d)
        for dk,g in G.items():   # later sightings become status 'duplicate' (row and its fields kept for history, never traded)
            g.sort(key=lambda d:(d['first_seen_ts'] or 0,d['key']))
            for d in g[1:]:
                log('dedup migration:',d['key'],'duplicate of',g[0]['key'])
                c.execute("update signals set status='duplicate',reason=?,note=? where key=?",('duplicate of '+g[0]['key'],f"was {d['status']} ({d['source']}) before dedup v3",d['key']))
        c.execute('pragma user_version=3'); c.commit()
    if c.execute('pragma user_version').fetchone()[0]<4:   # one-time: suspects that were old ladders from pair-view history -> 'stale_history'
        # (row kept, never traded, not in the Suspect table). Same age rule as ingest, measured at first sighting (first_seen_ts).
        sys.path.insert(0,HERE); import inbox_schema as IS
        MX=CFG.get('max_ladder_age_hours') or IS.MAX_LADDER_AGE_H; nm=0
        for k,tf,dt,fs,rs in c.execute("select key,timeframe,dt,first_seen_ts,reason from signals where status='suspect' and source in ('ask_thor','alert')").fetchall():
            why=IS.stale_reason(dt,tf,fs,max_age_h=MX) if fs else None
            if not why: continue
            c.execute("update signals set status='stale_history',reason=?,note=? where key=?",('stale_history: '+why.replace(' at view time',' when first seen')+'; old ladder from the pair view, not a new signal',f'was suspect before v4 ({rs})',k)); nm+=1
        log(f'stale_history migration v4: {nm} suspect signal(s) re-marked')
        c.execute('pragma user_version=4'); c.commit()
    if c.execute('pragma user_version').fetchone()[0]<5:   # one-time (jlo 2026-10-20): pending/filled signals that were old pair-view ladders, ingested
        # before the ladder age filter with a made-up start (view - max_backfill_hours) -> 'stale_history' so they never fill or trade. Old status
        # kept in note. Filled rows simply drop out of the portfolio replay like suspects (no fake close); closed/cancelled rows are not touched.
        # Scope: pending from pair views (ask_thor) or the 2026-10-12 seed; filled only ask_thor (All active fills = entered per the bot: kept).
        sys.path.insert(0,HERE); import inbox_schema as IS
        MX=CFG.get('max_ladder_age_hours') or IS.MAX_LADDER_AGE_H; nm=0; now=int(time.time()*1000)
        # exit_ts = retire time (no exit price, no trade close): confluence/live lookups see the row live only up to now, so history and every
        # closed trade replay exactly as before, and it has no influence from now on. Filled rows are dropped from the portfolio replay after
        # sorting (same order for all other trades), so their open paper positions disappear without a close.
        for k,tf,dt,fs,stt,src,fl in c.execute("select key,timeframe,dt,first_seen_ts,status,source,fill_ts from signals where (status='pending' and source in ('ask_thor','seed')) or (status='filled' and source='ask_thor')").fetchall():
            why=IS.stale_reason(dt,tf,fs,max_age_h=MX) if fs else None
            if not why: continue
            c.execute("update signals set status='stale_history',reason=?,note=?,live_state='stale_history',exit_ts=? where key=?",('stale_history: '+why.replace(' at view time',' when first seen')+'; old ladder ingested before the age filter, not a new signal',
                      f'was {stt} ({src}{", fill_ts "+str(int(fl)) if fl else ""}) before v5; retired {now}',now,k)); nm+=1
        log(f'stale_history migration v5: {nm} pending/filled old-ladder signal(s) re-marked')
        c.execute('pragma user_version=5'); c.commit()
    return c
# ---------- ingest ----------
def add_signal(c,r,source,start_ts,fmt='new',extra_note=None):
    r=dict(r)
    for k in['entry_low','entry_high','tp1','tp2','tp3','invalid']: r[k]=num(r.get(k))
    if None in [r[k] for k in['entry_low','entry_high','tp1','tp2','tp3','invalid']] or r.get('timeframe') not in CFG['timeouts_days']: return False
    r['entry_low'],r['entry_high']=sorted([r['entry_low'],r['entry_high']]); r['direction']=r['direction'].capitalize()
    k=key(r)   # key from the levels as quoted (before any rescale), so a re-seen signal always maps to the same row
    dk=dedup_key(r)
    ex=c.execute('select status from signals where key=?',(k,)).fetchone()
    if not ex:   # same signal under another label (T:ATOMUSDT vs ATOM/USD): use the existing row
        e2=c.execute("select key,status from signals where dedup_key=? and status not in ('malformed','duplicate') order by first_seen_ts limit 1",(dk,)).fetchone()
        if e2: log('dedup:',k,'is the same signal as',e2[0]); k=e2[0]; ex=(e2[1],)
    entered=source=='all_active'   # authoritative: All active screen = already hit entry
    sh=r['direction']=='Short'
    if ex:
        if entered and ex[0]=='pending':   # seen pending on a pair view, now on All active -> mark entered
            e=r['entry_low'] if sh else r['entry_high']; d1=abs(r['tp1']-e); sg=-1 if sh else 1
            c.execute("update signals set status='filled',fill_ts=?,entry=?,stop=?,last_ts=?,source=source||'+all_active',note='entered per All active' where key=?",(int(start_ts),e,e-sg*d1/CFG['stop_rr'],int(start_ts),k))
        return False
    sh=r['direction']=='Short'; lo,hi=r['entry_low'],r['entry_high']
    ok=(r['tp1']<lo and r['invalid']<r['tp1']) if sh else (r['tp1']>hi and r['invalid']>r['tp1'])   # gross TP1/Invalid side check (malformed)
    why=None; note=None
    if ok:   # price sanity: rescale guard, full ladder, entry vs Hyperliquid mid -> 'suspect' (stored, shown, never traded)
        px=hl_mid(r['symbol']); f,why=rescale_factor((lo+hi)/2,px)
        if f and f!=1:
            for kk in ('entry_low','entry_high','tp1','tp2','tp3','invalid'): r[kk]=r[kk]/f
            lo,hi=r['entry_low'],r['entry_high']; note=f'rescaled /{f:g} at ingest'
            log(f'rescale {r["symbol"]} {r["timeframe"]} {r["direction"]} levels /{f:g} (entry mid {(lo+hi)/2*f:.6g} vs HL mid {px:.6g})')
        if why: log('rescale refused',r['symbol'],r['timeframe'],why)
        why=why or ladder_ok(r)
        if not why and px:
            dev=(lo+hi)/2/px-1; lim=SUSPECT_PCT.get(r['timeframe'],0.15)
            if abs(dev)>lim: why=f'entry mid {(lo+hi)/2:.6g} is {dev:+.1%} from HL mid {px:.6g} (limit {lim:.0%} for {r["timeframe"]})'
        if not why and px is None and hl_asset(r['symbol'],hl_meta()): note=(note+'; ' if note else '')+'no HL mid at ingest (price check skipped)'
        if why: log('suspect signal',r['symbol'],r['timeframe'],r['direction'],why)
    if extra_note: note=(note+'; ' if note else '')+extra_note
    row=dict(key=k,symbol=r['symbol'],timeframe=r['timeframe'],direction=r['direction'],entry_low=lo,entry_high=hi,tp1=r['tp1'],tp2=r['tp2'],tp3=r['tp3'],invalid=r['invalid'],dt=str(r.get('dt','')),raw_text=str(r.get('raw_text',''))[:500],
             source=source,format=fmt,start_ts=int(start_ts),first_seen_ts=int(time.time()*1000),status=('suspect' if why else 'pending') if ok else 'malformed',last_ts=int(start_ts),
             reason=('suspect: '+why) if why else None,note=note,dedup_key=dk)
    if entered and ok and not why:
        e=hi if not sh else lo; d1=abs(r['tp1']-e); sg=-1 if sh else 1   # entry assumed at the edge price reaches first
        row.update(status='filled',fill_ts=int(start_ts),entry=e,stop=e-sg*d1/CFG['stop_rr'],note='entered per All active')
    c.execute(f"insert into signals ({','.join(row)}) values ({','.join('?'*len(row))})",list(row.values())); return True
def ms(t): return int(pd.Timestamp(t).tz_localize(TZ).timestamp()*1000) if pd.Timestamp(t).tzinfo is None else int(pd.Timestamp(t).timestamp()*1000)
INBOX_REPORT={}
def ingest(c):
    """Validate (inbox_schema.py) then ingest each inbox file in one transaction. A file is recorded in ingested.txt only after it parsed and
    committed; a file that fails is moved to processed/BAD_<name>, rolled back, NOT recorded (so the engine retries it next run) and its
    error is written to inbox_report.json + the heartbeat. Rejected items/views are reported but don't fail the file."""
    n=0; INBOX_REPORT.clear()
    if glob.glob('inbox/*.json'): marks()   # HL mids for the ingest price check
    sys.path.insert(0,HERE); import inbox_schema as IS
    for f in sorted(glob.glob('inbox/*.json')):
        b=os.path.basename(f); rep=dict(file=b,ok=False); INBOX_REPORT[b]=rep; m=0
        try:
            d=json.load(open(f)); R=IS.check_file(d)
            if not R['ok']: raise ValueError('schema: '+R['error'])
            if R.get('kind')=='telegram_export':
                from tgparse import parse
                for _,r in parse(f).iterrows(): m+=add_signal(c,r,'telegram_export',ms(r.msg_time),r.format)
            else:
                ca=R['checked_ms']; items=list(R['items']); pvd=d.get('pair_views') if isinstance(d.get('pair_views'),dict) else {}
                MX=CFG.get('max_ladder_age_hours') or IS.MAX_LADDER_AGE_H; stale=[]
                for lab,txt,cap in R['views']:
                    from tgparse import parse_texts
                    vt=cap or ca; pv=pvd.get(lab); prev=None
                    if isinstance(pv,dict) and pv.get('prev_captured_at'):   # box builder: when this pair view was last read (earlier check)
                        try: prev=IS.ts_ms(pv['prev_captured_at'])
                        except Exception: prev=None
                    for _,r in parse_texts([txt],vt/1000).iterrows():
                        items.append(dict(r.drop(['msg_time','format','msg_id']),source='ask_thor',_vt=vt,_prev=prev,_lab=lab,_note=None if cap else 'view without captured_at'))
                items.sort(key=lambda r:r.get('source')!='all_active')
                keep=[]
                for r in items:   # old ladders Thor still lists are history, not new signals (All active = entered now: never dropped)
                    why=None if r.get('source')=='all_active' or r.get('msg_time') else IS.stale_reason(r.get('dt'),r.get('timeframe'),r.get('_vt',ca),r.get('_prev'),MX)
                    if why: stale.append(f"{r.pop('_lab',r.get('symbol'))} {r.get('timeframe')} {r.get('direction')} {r.get('entry_low')}-{r.get('entry_high')}: {why}")
                    else: keep.append(r)
                if stale: log(f'{b}: {len(stale)} old ladder(s) skipped (stale_history), e.g.',stale[0])
                rep['stale_ladders']=stale; items=keep
                for r in items:
                    vt=r.pop('_vt',ca); vn=r.pop('_note',None); r.pop('_prev',None); r.pop('_lab',None)
                    if r.get('msg_time'): st=ms(r['msg_time'])
                    else:
                        try: _t=pd.Timestamp(str(r.get('dt'))); dts=ms(_t if _t.tzinfo else _t.tz_localize('UTC'))   # Thor Dt stamps are UTC
                        except Exception: dts=vt; log('Dt unparseable, using view/check time',b,r.get('symbol'),r.get('dt'))
                        st=ca if r.get('source')=='all_active' else min(max(dts,vt-CFG['max_backfill_hours']*3600_000),vt)
                    m+=add_signal(c,r,r['source'],st,extra_note=vn)
                rep.update(rejected_items=R['rejected_items'],rejected_views=R['rejected_views'],view_warnings=R['view_warnings'])
                for x in R['rejected_items']+R['rejected_views']: log('inbox reject',b,x)
            c.commit(); n+=m; rep.update(ok=True,new_signals=m)
            shutil.move(f,'inbox/processed/'+b)
            with open('ingested.txt','a') as fh: fh.write(b+'\n')   # only now: a failed file is retried next run
        except Exception as e:
            c.rollback(); rep['error']=f'{type(e).__name__}: {e}'; log('inbox error (will retry next run)',f,rep['error'])
            shutil.move(f,'inbox/processed/BAD_'+b)
    if INBOX_REPORT: json.dump(INBOX_REPORT,open('inbox_report.json','w'),indent=1)
    return n
# ---------- prices ----------
# Candles: Hyperliquid candleSnapshot (configurable interval, default 1m) for the window HL still serves
# (~5000 candles back); older parts and HL gaps fall back to Binance then OKX (1m, then 5m). Cached per symbol on disk.
# Array columns: ts, o, h, l, c, interval_ms, source_id
SRC={}; CC=CFG.get('candles',{}); SRCN=['hyperliquid','binance','okx','okxswap']
IVMS={'1m':60_000,'5m':300_000,'15m':900_000}
CDIR=os.path.join(HERE,CC.get('cache_dir','candle_cache')); os.makedirs(CDIR,exist_ok=True)
def _pause(): time.sleep(CC.get('request_pause',0.25))
def _hl(coin,t0,t1,iv):
    out=[]; step=5000*IVMS[iv]; t=t0
    while t<t1:
        r=requests.post('https://api.hyperliquid.xyz/info',json={'type':'candleSnapshot','req':{'coin':coin,'interval':iv,'startTime':int(t),'endTime':int(min(t+step,t1))}},timeout=20).json(); _pause()
        if not isinstance(r,list): raise RuntimeError(str(r)[:100])
        out+=[[x['t'],float(x['o']),float(x['h']),float(x['l']),float(x['c'])] for x in r]; t+=step
    return out
def _binance(sym,t0,t1,iv):
    rows=[];t=t0;b=base(sym)
    while t<t1:
        r=requests.get('https://data-api.binance.vision/api/v3/klines',params=dict(symbol=('SOLBTC' if sym=='SOL/BTC' else b+'USDT'),interval=iv,startTime=int(t),endTime=int(t1),limit=1000),timeout=20).json(); _pause()
        if not isinstance(r,list) or not r: break
        rows+=[[x[0],*map(float,x[1:5])] for x in r]; t=r[-1][0]+IVMS[iv]
    return rows
def _okx(sym,t0,t1,iv,swap):
    b=base(sym); insts=[f'{b}-USDT-SWAP',f'{b}COIN-USDT-SWAP'] if swap else [f'{b}-USDT']
    for inst in insts:
        rows=[];after=int(t1)
        while True:
            r=requests.get('https://www.okx.com/api/v5/market/history-candles',params=dict(instId=inst,bar=iv,after=after,limit=100),timeout=20).json(); _pause()
            if r.get('code')!='0' or not r['data']: break
            rows+=[[int(x[0]),*map(float,x[1:5])] for x in r['data']]; after=int(r['data'][-1][0])
            if after<t0: break
        if rows: return [x for x in rows if x[0]>=t0]
    return []
def _fallback(sym,t0,t1):
    for name in CC.get('fallback',['binance','okx','okxswap']):
        for iv in CC.get('fallback_intervals',['1m','5m']):
            try: rows=_binance(sym,t0,t1,iv) if name=='binance' else _okx(sym,t0,t1,iv,name=='okxswap')
            except Exception: rows=[]
            if rows: return [r+[IVMS[iv],SRCN.index(name)] for r in rows]
    return []
def candles(sym,start):
    now=int(time.time()*1000); f=os.path.join(CDIR,sym.replace('/','_')+'.npy')
    cache=np.load(f) if os.path.exists(f) else np.zeros((0,7))
    if len(cache) and cache[0,0]>start:   # need older data than cached: prepend older fallback bars, never wipe the cached HL candles
        old=_fallback(sym,int(start),int(cache[0,0])); old=[r for r in old if r[0]<cache[0,0]]
        if old:
            cache=np.concatenate([np.array(old,dtype=float).reshape(-1,7),cache]); cache=cache[np.argsort(cache[:,0],kind='stable')]; cache=cache[np.r_[True,np.diff(cache[:,0])>0]]
            np.save(f,cache)
    have_to=int(cache[-1,0]+cache[-1,5]) if len(cache) else int(start)
    new=[]; iv=CC.get('interval','1m'); M=hl_meta(); a=hl_asset(sym,M)
    if CC.get('source','hyperliquid')=='hyperliquid' and a is not None:
        coin=next(k for k in (base(sym),'k'+base(sym),base(sym)+'COIN') if k in M['assets']); sc=1e-3 if coin.startswith('k') and coin!=base(sym) else 1
        try: h=[[x[0],x[1]*sc,x[2]*sc,x[3]*sc,x[4]*sc,IVMS[iv],0] for x in _hl(coin,have_to,now,iv)]
        except Exception as e: log('hl candles failed',sym,e); h=[]
        first=h[0][0] if h else now
        if first-have_to>IVMS[iv]: new+=_fallback(sym,have_to,first)   # HL history doesn't reach back far enough (or HL failed)
        new+=h
    else: new+=_fallback(sym,have_to,now)
    if new:
        n=np.array(new,dtype=float); n=n[n[:,0]+n[:,5]<=now]   # closed candles only
        if len(n): n=n[np.argsort(n[:,0],kind='stable')]        # OKX pages arrive newest-first
        cache=np.concatenate([cache[cache[:,0]<n[0,0]] if len(n) else cache,n]) if len(n) else cache
        if len(cache): cache=cache[np.argsort(cache[:,0],kind='stable')]; cache=cache[np.r_[True,np.diff(cache[:,0])>0]]   # sorted, one row per ts
        np.save(f,cache)
    if not len(cache): return None
    SRC[sym]='+'.join(sorted({SRCN[int(x)] for x in np.unique(cache[cache[:,0]>=start][:,6])}))
    return cache[cache[:,0]>=start]
# ---------- candle health: no fills/stops/TPs on stale or gapped data ----------
FROZEN={}
def candle_health(a,since):
    """None if the candles step() is about to walk are usable, else (reason, gap_start_ts or None).
    stale: last closed candle ended more than 2 intervals + grace ago. gap: more than 2 missing intervals between candles from `since` on."""
    now=int(time.time()*1000); grace=CC.get('stale_grace_min',4)*60_000
    if a is None or not len(a): return 'no candles',None
    iv=a[-1,5]; age=now-(a[-1,0]+iv)
    if age>2*iv+grace: return f'stale: last closed {int(iv/60000)}m candle ended {age/60000:.0f} min ago ({SRCN[int(a[-1,6])]})',None
    b=a[a[:,0]>=since]
    if len(b)>1:
        d=np.diff(b[:,0]); g=np.where(d>3*b[:-1,5])[0]
        if len(g):
            i=g[0]; return f'gap: {(d[i]-b[i,5])/60000:.0f} min missing after {time.strftime("%m-%d %H:%M",time.localtime(b[i,0]/1000))} ({len(g)} gap(s))',int(b[i,0])
    return None
def drop_after(sym,ts):
    """discard cached candles after ts so the next fetch re-downloads the gap"""
    f=os.path.join(CDIR,sym.replace('/','_')+'.npy')
    if os.path.exists(f): a=np.load(f); np.save(f,a[a[:,0]<=ts])
# ---------- signal state machine ----------
def step(s,a):
    sh=s['direction']=='Short'; sg=-1 if sh else 1; TO=CFG['timeouts_days'][s['timeframe']]*86400e3
    if a.shape[1]==5: a=np.column_stack([a,np.full(len(a),300_000.),np.full(len(a),1.)])   # legacy 5m arrays (parity test)
    a=a[a[:,0]>=s['last_ts']]
    for ts,o,h,l,c,iv,si in a:
        sn=SRCN[int(si)]
        if s['status']=='pending':
            if ts>s['start_ts']+TO: s.update(status='cancelled',reason='timeout_nofill',exit_ts=int(ts),px_src=sn);break
            if (l<=s['invalid']) if sh else (h>=s['invalid']): s.update(status='cancelled',reason='invalid_before_fill',exit_ts=int(ts),px_src=sn);break
            if l<=s['entry_high'] and h>=s['entry_low']:
                e=min(max(o,s['entry_low']),s['entry_high']); d1=abs(s['tp1']-e)
                s.update(status='filled',fill_ts=int(ts),entry=e,stop=e-sg*d1/CFG['stop_rr'],px_src=sn)
                if (h>=s['stop']) if sh else (l<=s['stop']): s.update(status='closed',exit_ts=int(ts),exit_px=s['stop'],reason='stop',px_src=sn);break
        elif s['status']=='filled':
            if s['last_ts']==s['fill_ts'] and 'all_active' in str(s.get('source') or ''):
                # caught late on All active: if price at catch is already past our stop or TP1, no real entry was possible
                if ((o>=s['stop']) if sh else (o<=s['stop'])) or ((o<=s['tp1']) if sh else (o>=s['tp1'])):
                    s.update(status='cancelled',reason='missed_late',exit_ts=int(ts),exit_px=None,entry=None,fill_ts=None,last_px=o,px_src=sn);break
            if ts>s['fill_ts']+TO: s.update(status='closed',exit_ts=int(ts),exit_px=s['last_px'],reason='timeout',px_src=sn);break
            if (h>=s['stop']) if sh else (l<=s['stop']): s.update(status='closed',exit_ts=int(ts),exit_px=s['stop'],reason='stop',px_src=sn);break
            if (l<=s['tp1']) if sh else (h>=s['tp1']): s.update(status='closed',exit_ts=int(ts),exit_px=s['tp1'],reason='tp1',px_src=sn);break
        s['last_px']=c; s['last_ts']=int(ts+iv)
    if len(a): s['last_px']=s['last_px'] if s['status']=='closed' else a[-1][4]
    return s
MARKS={}
def marks():
    """live mid prices: Hyperliquid allMids (perp marks), Binance ticker fallback"""
    MARKS.clear()
    try: MARKS.update({k:float(v) for k,v in requests.post('https://api.hyperliquid.xyz/info',json={'type':'allMids'},timeout=15).json().items() if not k.startswith('@') and not k.startswith('#')})
    except Exception as e: log('allMids failed',e)
def markx(sym):
    """(live price, venue): Hyperliquid allMids, else Binance spot ticker"""
    b=base(sym)
    for k,f in [(b,1),('k'+b,1e-3),(b+'COIN',1)]:
        if k in MARKS: return MARKS[k]*f,'hyperliquid'
    try: return float(requests.get('https://data-api.binance.vision/api/v3/ticker/price',params=dict(symbol=b+'USDT'),timeout=10).json()['price']),'binance'
    except Exception: return None,None
def mark(sym): return markx(sym)[0]
MARK_BAD={}
def rescale(c,r,px):
    """Pending signals stored before a price was available: same guarded power-of-10 rescale as ingest. Logs every rescale; an ambiguous ratio is
    refused and the signal is marked suspect instead of being guessed."""
    mid=(r.entry_low+r.entry_high)/2; f,why=rescale_factor(mid,px)
    if why:
        log('rescale refused',r.key,why); c.execute("update signals set status='suspect',reason=?,note=? where key=?",('suspect: '+why,why,r.key)); return False
    if f==1: return False
    log(f'rescale {r.key} levels /{f:g} (entry mid {mid:.6g} vs price {px:.6g})')
    c.execute("update signals set entry_low=entry_low/?,entry_high=entry_high/?,tp1=tp1/?,tp2=tp2/?,tp3=tp3/?,invalid=invalid/?,note=? where key=?",(f,)*6+(f'rescaled /{f:g}',r.key)); return True
def update_signals(c):
    marks()
    S=pd.read_sql("select * from signals where status in ('pending','filled')",c)
    for _,r in S[S.status=='pending'].iterrows():
        px=mark(r.symbol)
        if px: rescale(c,r,px)
    S=pd.read_sql("select * from signals where status in ('pending','filled')",c)
    FROZEN.clear(); MARK_BAD.clear()
    for sym,g in S.groupby('symbol'):
        since=int(g.last_ts.min()); a=candles(sym,since); bad=candle_health(a,since)
        if bad and bad[1] is not None:   # gap: drop the cached candles after it and re-download once now; still gapped -> freeze, retry next cycle
            log('candle gap',sym,bad[0],'-> refetching'); drop_after(sym,bad[1]); a=candles(sym,since); bad=candle_health(a,since)
        if a is None:
            c.execute("update signals set note='no price data' where symbol=? and status in ('pending','filled')",(sym,)); FROZEN[sym]='no price data'; continue
        if bad:   # no fill / stop / TP decisions on bad data this cycle; signals keep last_ts and are replayed when data is good again
            FROZEN[sym]=bad[0]; log('FROZEN',sym,bad[0])
            for _,r in g.iterrows():
                c.execute("update signals set note=? where key=?",(((r.note if isinstance(r.note,str) else '').split(' | ')[0]+' | FROZEN '+bad[0]),r.key))
            continue
        mk,msrc=markx(sym); lc=float(a[-1,4])
        if mk and abs(mk/lc-1)>CFG.get('mark_max_dev',0.03):   # live price must agree with the last closed candle
            MARK_BAD[sym]=f'{msrc} {mk:.6g} vs last candle {lc:.6g} ({mk/lc-1:+.1%}): mark rejected, using candle close'; log('mark rejected',sym,MARK_BAD[sym]); mk,msrc=lc,'candle'
        for _,r in g.iterrows():
            s=step(r.to_dict(),a); s['note']=(s.get('note') if isinstance(s.get('note'),str) else '').split(' | ')[0]+' | px:'+str(SRC.get(sym))+('' if msrc in (None,'hyperliquid') else ' | mark:'+str(msrc))
            if s['status'] in('pending','filled') and mk: s['last_px']=mk   # live mark for still_enterable / open PnL
            c.execute(f"update signals set {','.join(k+'=?' for k in COLS if k!='key')} where key=?",[s[k] if not (isinstance(s[k],float) and math.isnan(s[k])) else None for k in COLS if k!='key']+[s['key']])
    c.commit()
def refresh_variant_candles(c):
    """Keep candle caches current for symbols whose execution-variant position is still open after the base signal closed.
    update_signals() only refreshes symbols with a pending/filled base signal, so a runner / TP2 / ladder / partial-TP1 trade that outlives its
    base froze whenever no newer active signal used that exact symbol string (e.g. AAVE/USD vs T:AAVEUSDT). Only symbols whose cache is stale
    (candle_health) and that some variant leaves open are fetched, once per symbol per cycle. Returns the refreshed symbols."""
    now=int(time.time()*1000); done=[]
    active={r[0] for r in c.execute("select distinct symbol from signals where status in ('pending','filled')")}
    S=pd.read_sql("select * from signals where fill_ts is not null and status='closed'",c)
    if not len(S): return done
    modes=[]
    for P in CFG.get('portfolios',{}).values():
        if P.get('execution') in ('better_entry','runners','tp2','half_tp1','nostop','ladder'):
            modes.append((P['execution'],P.get('max_hold_hours') if P['execution']=='ladder' else None,None))
        if P.get('partial_tp1'): modes.append(('partial_tp1',P.get('runner_max_hours'),float(P['partial_tp1'])))
    modes=list(dict.fromkeys(modes))
    if not modes: return done
    for sym,g in S.groupby('symbol'):
        if sym in active: continue   # update_signals() refreshed it this cycle
        a=cached(sym)
        if a is None or not len(a) or candle_health(a,int(g.fill_ts.min())) is None: continue   # no cache, or already current
        rows=g.to_dict('records'); opened=False
        for mode,hold,frac in modes:
            for s in rows:
                try: p=path(s,mode,hold,frac)
                except Exception as e: log('variant check failed',sym,mode,e); continue
                if p['status']!='closed' and not p.get('why'): opened=True; break
            if opened: break
        if not opened: continue
        try:
            candles(sym,int(a[0,0])); b=cached(sym); done.append(sym)
            log('variant candle refresh',sym,'cache end',time.strftime('%F %H:%M',time.gmtime((b[-1,0]+b[-1,5])/1000)) if b is not None and len(b) else None)
        except Exception as e: log('variant candle refresh failed',sym,e)
    return done
# ---------- portfolios ----------
def cost(): return 2*(CFG['costs']['taker_fee']+CFG['costs']['slippage'])
def assets(f):
    if not f or not os.path.exists(f): return None
    return {l.strip().replace('/USD','') for l in open(f) if l.strip() and not l.startswith('#')}
def confluence(c):
    """score at time t = sum of TF weights of live same-asset same-direction signals (incl. itself). Live = start_ts <= t < (exit_ts or now)."""
    A=pd.read_sql("select key,symbol,direction,timeframe,start_ts,exit_ts,fill_ts,status,last_px,entry_low,entry_high from signals where status not in ('malformed','suspect','duplicate') and not (status='stale_history' and exit_ts is null)",c)
    W=CFG['confluence_weights']; now=int(time.time()*1000); A['end']=A.exit_ts.fillna(now+1)
    out={}
    for _,r in A.iterrows():
        t=r.fill_ts if r.fill_ts==r.fill_ts and r.fill_ts is not None else (r.exit_ts if r.status=='cancelled' else now)
        g=A[(A.symbol==r.symbol)&(A.direction==r.direction)&(A.start_ts<=t)&(A.end>t)|(A.key==r.key)]
        out[r.key]=int(g.timeframe.map(W).sum())
    for k,v in out.items(): c.execute('update signals set confluence=? where key=?',(v,k))
    # still_enterable: live signal whose last price is inside the entry range
    c.execute("update signals set live_state=case when status in ('pending','filled') and last_px between entry_low and entry_high then 'still_enterable' else status end")
    c.commit()
# ---------- leverage / margin (paper model) ----------
LEVF='hl_meta.json'
def hl_meta():
    """public Hyperliquid meta (POST /info {"type":"meta"}), cached to hl_meta.json, refreshed daily"""
    try:
        d=json.load(open(LEVF))
        if time.time()-d['fetched']<86400: return d
    except Exception: d=None
    try:
        m=requests.post('https://api.hyperliquid.xyz/info',json={'type':'meta'},timeout=15).json(); MT=dict(m.get('marginTables') or [])
        assets={}
        for u in m['universe']:
            t=MT.get(u.get('marginTableId'),{}).get('marginTiers') or []
            assets[u['name']]=dict(max_lev=u['maxLeverage'],delisted=bool(u.get('isDelisted')),tiers=t,mmr=1/(2*(t[0]['maxLeverage'] if t else u['maxLeverage'])))
        d=dict(fetched=time.time(),fetched_at=time.strftime('%F %T'),source='POST https://api.hyperliquid.xyz/info {"type":"meta"}',assets=assets)
        json.dump(d,open(LEVF+'.tmp','w'),indent=1); os.replace(LEVF+'.tmp',LEVF)
    except Exception as e: log('hl meta fetch failed',e)
    return d or dict(assets={})
def hl_asset(sym,M):
    if '/' in sym and not sym.endswith('/USD'): return None   # crosses like SOL/BTC are not HL perps
    b=base(sym); A=M['assets']
    for k in (b,'k'+b,b+'COIN'):   # FART -> FARTCOIN on Hyperliquid
        if k in A and not A[k]['delisted']: return A[k]
    return None
def leverage(sym,direction,entry,stop,M):
    """L = min(asset max, largest integer L whose liq price is >= buffer x stop distance away).
    HL isolated liq: liq = P - side*(P/L - P*mmr)/(1 - side*mmr), mmr=1/(2*maxLev of tier) (approximation: first tier; paper sizes are far below tier bounds)."""
    LC=CFG.get('leverage',{}); a=hl_asset(sym,M); sd=abs(entry-stop)/entry; sg=-1 if direction=='Short' else 1
    if not a: return None,None,None,'not on Hyperliquid (excluded)'
    mx=a['max_lev']; mmr=1/(2*mx)
    lv=max(1,min(mx,int(1/(mmr+LC.get('liq_buffer',1.5)*sd*(1-sg*mmr)))))
    liq=entry-sg*(entry/lv-entry*mmr)/(1-sg*mmr)
    return lv,liq,mx,'hyperliquid'
# ---------- portfolio variants (paper) ----------
def cached(sym):
    f=os.path.join(CDIR,sym.replace('/','_')+'.npy'); return np.load(f) if os.path.exists(f) else None
BTCT={}
BTC_4H_ORIGIN=1785542400000   # 2026-08-01 00:00:00 UTC (>65d before earliest signal; fixed so EMA history never rolls off or drifts)
def btc_trend(n=None):
    """BTC 4h close vs EMA(n) from Hyperliquid 4h candles (1 request/cycle, cached in candle_cache/_btc_4h.npy).
    Returns (close_times, above_flags). n defaults to variants.btc_ema (50). Cached in memory per period for ~120s."""
    n=int(n if n is not None else CFG.get('variants',{}).get('btc_ema',50))
    cache=BTCT.get(n)
    if cache and cache.get('t',0)>time.time()-120: return cache['v']
    now=int(time.time()*1000); v=None; f=os.path.join(CDIR,'_btc_4h.npy')
    a=np.load(f) if os.path.exists(f) else np.empty((0,2))
    start=BTC_4H_ORIGIN if (not len(a) or a[0,0]>BTC_4H_ORIGIN+14400_000) else max(BTC_4H_ORIGIN,int(a[-1,0])-3*14400_000)
    try:
        r=requests.post('https://api.hyperliquid.xyz/info',json={'type':'candleSnapshot','req':{'coin':'BTC','interval':'4h','startTime':start,'endTime':now}},timeout=20).json()
        got=[[x['t']+14400_000,float(x['c'])] for x in r if x['t']+14400_000<=now]
        if got:
            d={int(t):float(c) for t,c in a}
            for t,c in got: d[int(t)]=c
            a=np.array(sorted(d.items()),dtype=float)
            np.save(f,a)
    except Exception as e: log('btc trend fetch failed',e)
    if len(a)>n:
        ema=pd.Series(a[:,1]).ewm(span=n,adjust=False).mean().values
        v=(a[n:,0],a[n:,1]>ema[n:]); BTCT[n]=dict(t=time.time(),v=v)
        # keep legacy BTCT['t']/['v'] in sync when n is the default so old callers/tests still work
        if n==int(CFG.get('variants',{}).get('btc_ema',50)): BTCT.update(t=time.time(),v=v)
    else:
        v=(cache or {}).get('v') or BTCT.get('v')
    return v
def path(s,mode,hold_h=None,partial_frac=None):
    """Re-simulate one signal for an execution variant on cached candles (same conservative rules as step()).
    better_entry: limit at range midpoint (or better if a candle opens beyond it); skip_no_fill if the original signal ends/invalidates/times out first.
    runners: same fill as the signal; 50% off at TP1, stop -> entry; at TP2 stop -> TP1; rest out at TP3 (no TP2/TP3: trail by original stop distance).
    nostop: same fill as the signal; no stop loss at all: 100% out at TP1, else at market (last close) at the normal timeout.
    ladder: same fill/stop; 100% position; TP1 hit -> stop to entry, TP2 hit -> stop to TP1 (moves effective next candle; stop checked first); all out at TP3.
    partial_tp1: same fill; close partial_frac (default 0.5) at TP1 and move stop to entry; rest out at TP2 or at hold_h (runner_max_hours) market exit, whichever first. Full stop if hit before TP1.
    hold_h: time stop, exit at market (last close at/before fill+hold_h) with reason time_stop."""
    a=cached(s['symbol']); sh=s['direction']=='Short'; sg=-1 if sh else 1; TO=CFG['timeouts_days'][s['timeframe']]*86400e3
    r=dict(fill_ts=s['fill_ts'],entry=s['entry'],stop=s['stop'],status=s['status'],exit_ts=s['exit_ts'],exit_px=s['exit_px'],reason=s['reason'],last_px=s['last_px'],why=None)
    if a is None: return r
    if mode=='better_entry':
        mid=(s['entry_low']+s['entry_high'])/2; end=s['exit_ts'] if s['status']=='closed' and s['exit_ts']==s['exit_ts'] and s['exit_ts'] is not None else s['start_ts']+TO
        b=a[(a[:,0]>=s['start_ts'])&(a[:,0]<=end)]; hit=np.where((b[:,2]>=mid) if sh else (b[:,3]<=mid))[0]
        if not len(hit): r['why']='skip_no_fill'; return r
        i=hit[0]; o=b[i,1]; e=max(o,mid) if sh else min(o,mid); d1=abs(s['tp1']-e)
        r.update(fill_ts=int(b[i,0]),entry=e,stop=e-sg*d1/CFG['stop_rr'],status='filled',exit_ts=None,exit_px=None,reason=None)
        tgt=[s['tp1']]; part=[1.0]
    elif mode=='ladder':
        if s['fill_ts'] is None: return r
        tgt=[s['tp1'],s['tp2'],s['tp3']]; part=[1.0]
    elif mode=='partial_tp1':
        if s['fill_ts'] is None: return r
        frac=float(partial_frac if partial_frac is not None else 0.5)
        if not (0<frac<1): raise ValueError(f'partial_tp1 frac must be in (0,1), got {frac}')
        tgt=[s['tp1'],s['tp2']]; part=[frac,1.0-frac]
    else:
        if s['fill_ts'] is None: return r
        tgt=[s['tp2']] if mode=='tp2' else ([s['tp1']] if mode=='nostop' else ([s['entry']+(s['tp1']-s['entry'])*CFG.get('variants',{}).get('half_frac',0.5)] if mode=='half_tp1' else [s['tp1'],s['tp2'],s['tp3']])); part=[0.5,0.5]   # tp2: 100% out at TP2, stop unchanged
    f=r['fill_ts']; e=r['entry']; stop=r['stop']; d0=abs(e-stop); b=a[a[:,0]>=f]; rem=1.0; got=0.0; stage=0; best=None; last=None
    beyond=lambda x,lv:(x<=lv) if sh else (x>=lv)
    for k,(ts,o,h,l,c,iv,si) in enumerate(b):
        if hold_h and ts>f+hold_h*3600e3: r.update(status='closed',exit_ts=int(f+hold_h*3600e3),reason='time_stop'); got+=rem*(last if last is not None else o); rem=0; break
        if ts>f+TO: r.update(status='closed',exit_ts=int(ts),reason='timeout'); got+=rem*(last if last is not None else o); rem=0; break
        if mode!='nostop' and ((h>=stop) if sh else (l<=stop)): r.update(status='closed',exit_ts=int(ts),reason='stop' if stage==0 else ('breakeven' if stage==1 else 'trail_stop')); got+=rem*stop; rem=0; break
        if k>0:
            x=l if sh else h
            if mode in('better_entry','tp2','half_tp1','nostop'):
                if beyond(x,tgt[0]): r.update(status='closed',exit_ts=int(ts),reason={'better_entry':'tp1','tp2':'tp2','half_tp1':'half_tp1','nostop':'tp1'}[mode]); got+=tgt[0]; rem=0; break
            elif mode=='ladder':
                if beyond(x,tgt[2]): r.update(status='closed',exit_ts=int(ts),reason='tp3'); got+=rem*tgt[2]; rem=0; break
                if beyond(x,tgt[1]): stage=2; stop=tgt[0] if beyond(tgt[0],stop) else stop
                elif beyond(x,tgt[0]) and stage==0: stage=1; stop=e if beyond(e,stop) else stop
            elif mode=='partial_tp1':
                # half (or partial_frac) at TP1 -> BE; remainder at TP2; hold_h time_stop covers the rest (incl. never-hit-TP1)
                if stage==0 and beyond(x,tgt[0]): got+=part[0]*tgt[0]; rem=part[1]; stage=1; stop=e
                elif stage==1 and tgt[1]==tgt[1] and tgt[1] is not None and beyond(x,tgt[1]):
                    r.update(status='closed',exit_ts=int(ts),reason='tp2'); got+=rem*tgt[1]; rem=0; break
            else:
                if stage==0 and beyond(x,tgt[0]): got+=0.5*tgt[0]; rem=0.5; stage=1; stop=e
                if stage>=1:
                    if tgt[1]==tgt[1] and tgt[2]==tgt[2] and tgt[1] is not None:
                        if stage==1 and beyond(x,tgt[1]): stage=2; stop=tgt[0]
                        if stage==2 and beyond(x,tgt[2]): r.update(status='closed',exit_ts=int(ts),reason='tp3'); got+=rem*tgt[2]; rem=0; break
                    else:
                        best=x if best is None or beyond(x,best) else best; ns=best-sg*d0
                        if beyond(ns,stop): stop=ns
        last=c
    if rem>0:   # still open: mark at live price
        px=s['last_px'] if s['last_px']==s['last_px'] and s['last_px'] is not None else last
        r.update(status='filled',exit_ts=None,last_px=(got+rem*px) if px is not None else None,reason=('runner open' if stage else None))
    else: r['exit_px']=got   # blended exit price (linear in return)
    return r
def in_utc_hours(ts_ms,hours):
    """signal_utc_hours: [start, end) in whole UTC hours (0-24) on the signal's start_ts (Thor message / ladder's own Dt, UTC). start > end wraps midnight."""
    if ts_ms is None or ts_ms!=ts_ms: return False
    a,b=int(hours[0]),int(hours[1]); h=time.gmtime(int(ts_ms)/1000).tm_hour
    return a<=h<b if a<=b else (h>=a or h<b)
DAYMS=86_400_000; DAILY={}
def daily_candles(sym):
    """completed UTC-day candles {day_index (ts//DAYMS): (high, low, close)} from Hyperliquid 1d candleSnapshot (same public API as candles()),
    one request per symbol, cached per run (refetched once a new UTC day completes). None if not on Hyperliquid or the fetch fails."""
    now=int(time.time()*1000); today=now//DAYMS
    if sym in DAILY and DAILY[sym][0]==today: return DAILY[sym][1]
    M=hl_meta()
    if hl_asset(sym,M) is None: return None
    cn=next((k for k in (base(sym),'k'+base(sym),base(sym)+'COIN') if k in M['assets']),None)
    disk,disk_day=_daily_load(sym)
    # disk is a FALLBACK only: a fresh complete HL snapshot is always preferred, so results stay identical to the pre-cache engine
    d=None
    for att in (1,2):   # an empty / truncated (non-error) snapshot used to flip past TREND55 decisions to skip_trend_nodata silently
        try:
            r=requests.post('https://api.hyperliquid.xyz/info',json={'type':'candleSnapshot','req':{'coin':cn,'interval':'1d','startTime':now-4000*DAYMS,'endTime':now}},timeout=20).json(); _pause()
            if not isinstance(r,list): raise RuntimeError(str(r)[:100])
            d={int(x['t'])//DAYMS:(float(x['h']),float(x['l']),float(x['c'])) for x in r if int(x['t'])+DAYMS<=now}   # closed days only
            if today-1 in d: break
            log('daily candles incomplete',sym,f'attempt {att}: {len(d)} days, last {max(d) if d else None}')
        except Exception as e: log('daily candles failed',sym,f'attempt {att}:',e); d=None
    if d and today-1 in d: _daily_save(sym,d,today)   # complete snapshot -> persist completed days
    elif disk:   # transient HL 1d failure/truncation: fall back to the last good completed days on disk instead of None/partial
        log('daily candles: using disk cache',sym,f'{len(disk)} days'); d=disk
    DAILY[sym]=(today,d); return d
def _daily_path(sym): return os.path.join(CDIR,'_daily_'+sym.replace('/','_').replace(':','_')+'.npy')
def _daily_load(sym):
    try:
        a=np.load(_daily_path(sym))
        if a.ndim!=2 or a.shape[1]!=5 or not len(a): return None,None
        return {int(r[1]):(float(r[2]),float(r[3]),float(r[4])) for r in a},int(a[0,0])
    except Exception: return None,None
def _daily_save(sym,d,today):
    try:
        rows=[[today,k,v[0],v[1],v[2]] for k,v in sorted(d.items()) if k<today]
        if rows:
            f=_daily_path(sym); tmp=f+'.tmp.npy'; np.save(tmp,np.array(rows,dtype=float)); os.replace(tmp,f)
    except Exception as e: log('daily cache save failed',sym,e)
def asset_ema_ok(D,t_ms,direction,n,sym=None):
    """Last completed UTC-day close vs that asset's daily EMA(n), at fill (mirrors scratch/bt_ema200_supertrend.py).
    D: {UTC day index: (h, l, c)} from daily_candles (or None). No lookahead: only days whose close_t <= t_ms (day <= t_ms//DAYMS-1).
    EMA = pandas ewm(span=n, adjust=False) on the chronological series of available closes; first n-1 values are treated as unwarmed.
    Long only if close > ema, Short only if close < ema (equal is not allowed).
    Returns True (take), False (skip), None (no/failed/empty data or no closed day before fill -> caller skip_asset_ema_nodata).
    Uncovered (fewer than n closes up to the last closed day) returns True, matching the backtest (uncovered trades pass).
    With sym given, a known True/False is memoised in tracker.db (asset_ema_memo, like trend_memo): it only depends on days completed
    before the fill, so a later failed/partial daily fetch can no longer flip a past decision to skip_asset_ema_nodata."""
    if t_ms is None or t_ms!=t_ms: return None
    n_=int(n); mk=(sym,int(t_ms),direction,n_) if sym is not None else None
    if mk is not None and mk in EMA_MEMO: return bool(EMA_MEMO[mk])
    if not D: return None
    n=int(n); k=int(t_ms)//DAYMS-1
    days=sorted(d for d in D if d<=k)
    if not days: return None
    closes=np.array([D[d][2] for d in days],dtype=float)
    if len(closes)<n: return True
    ema=pd.Series(closes).ewm(span=n,adjust=False).mean().values
    c,e=float(closes[-1]),float(ema[-1])
    v=(c<e) if direction=='Short' else (c>e)
    if mk is not None: EMA_MEMO[mk]=int(v); EMA_NEW.append((*mk,int(v)))
    return v
EMA_MEMO={}; EMA_NEW=[]   # loaded / flushed by portfolios(c) (table asset_ema_memo, created in db())
TREND_MEMO={}; TREND_NEW=[]   # loaded / flushed by portfolios(c) (table trend_memo, created in db())
def trend_at(sym,t_ms):
    """donchian_trend(daily_candles(sym),t_ms), memoised in tracker.db once known: it only uses days completed before t_ms, so a known
    value never changes and a later empty/partial daily fetch can no longer flip a past decision (closed_trades flap). Unknown is not stored."""
    if t_ms is None or t_ms!=t_ms: return None
    k=(sym,int(t_ms))
    if k in TREND_MEMO: return TREND_MEMO[k]
    v=donchian_trend(daily_candles(sym),t_ms)
    if v is not None: TREND_MEMO[k]=v; TREND_NEW.append((sym,int(t_ms),int(v)))
    return v
def donchian_trend(D,t_ms,n=55,slope_days=5):
    """Donchian-55 regime + slope at signal time t_ms (= backtest variant b, scratch/bt_idea1_trend.py). D: {UTC day index: (h, l, c)}.
    k = last fully completed UTC day before t_ms (no lookahead); mid_j = (max high + min low)/2 over days j-n..j-1 (all n days required).
    Returns +1 (close_k > mid_k and mid_k > mid_{k-slope_days}: longs allowed), -1 (close < mid and mid falling: shorts allowed),
    0 (neither) or None (unknown: missing day / fewer than n+slope_days+1 completed days of history / no data) -> caller skips (fail closed)."""
    if not D or t_ms is None or t_ms!=t_ms: return None
    k=int(t_ms)//DAYMS-1
    def mid(j):
        w=[D.get(i) for i in range(j-n,j)]
        return None if any(x is None for x in w) else (max(x[0] for x in w)+min(x[1] for x in w))/2
    if k not in D: return None
    m,m0=mid(k),mid(k-slope_days)
    if m is None or m0 is None: return None
    c=D[k][2]; s=m-m0
    return 1 if (c>m and s>0) else (-1 if (c<m and s<0) else 0)
def variants(X,P,now,c=None):
    """per-portfolio filters / execution variants; sets _why (skip reason) and may change fill/exit fields"""
    X=X.copy(); X['_why']=None
    if not len(X): return X
    V=CFG.get('variants',{})
    if P.get('min_confluence'):
        ok=(X.confluence.fillna(0)>=P['min_confluence'])&(X.timeframe.isin(['4h','1d'])|(X.htf=='yes'))
        X.loc[~ok,'_why']='skip_confluence'
    if P.get('require_live_tfs'):   # same-asset same-direction signals of ALL these timeframes must be live at fill time (the signal itself counts)
        G=pd.read_sql("select symbol,direction,timeframe,start_ts,exit_ts from signals where status not in ('malformed','suspect','duplicate') and not (status='stale_history' and exit_ts is null)",c if c is not None else sqlite3.connect(DB)); G['end']=G.exit_ts.fillna(now+1)
        def has(r):
            g=G[(G.symbol==r.symbol)&(G.direction==r.direction)&(G.start_ts<=r.fill_ts)&(G.end>r.fill_ts)]; return set(P['require_live_tfs'])<=set(g.timeframe)|{r.timeframe}
        ok=X.apply(has,axis=1); X.loc[~ok&X._why.isna(),'_why']='skip_confluence'
    if P.get('veto_opposite_live_tfs'):   # skip when a same-asset OPPOSITE-direction signal of ANY of these timeframes is live at fill time (default off)
        G3=pd.read_sql("select symbol,direction,timeframe,start_ts,exit_ts from signals where status not in ('malformed','suspect','duplicate') and not (status='stale_history' and exit_ts is null)",c if c is not None else sqlite3.connect(DB)); G3['end']=G3.exit_ts.fillna(now+1)
        VT=set(P['veto_opposite_live_tfs'])
        def vetoed(r):
            g=G3[(G3.symbol==r.symbol)&(G3.direction!=r.direction)&(G3.start_ts<=r.fill_ts)&(G3.end>r.fill_ts)]; return bool(VT&set(g.timeframe))
        bad=X.apply(vetoed,axis=1); X.loc[bad&X._why.isna(),'_why']='skip_confluence'
    if P.get('boost_risk'):   # generic: risk = boost_risk.risk when same-asset same-dir signals of ALL when_live_tfs are live at fill (same test as require_live_tfs)
        B=P['boost_risk']; G2=pd.read_sql("select symbol,direction,timeframe,start_ts,exit_ts from signals where status not in ('malformed','suspect','duplicate') and not (status='stale_history' and exit_ts is null)",c if c is not None else sqlite3.connect(DB)); G2['end']=G2.exit_ts.fillna(now+1)
        def bst(r):
            g=G2[(G2.symbol==r.symbol)&(G2.direction==r.direction)&(G2.start_ts<=r.fill_ts)&(G2.end>r.fill_ts)]; return set(B['when_live_tfs'])<=set(g.timeframe)|{r.timeframe}
        X['_boost']=X.apply(bst,axis=1)
    if P.get('max_hold_hours'):   # generic time stop: if not closed within max_hold_hours of fill, exit at market (last 1m close before the deadline), reason time_stop
        H=P['max_hold_hours']*3600e3
        for i,r in X.iterrows():
            if r._why or r.fill_ts is None or r.fill_ts!=r.fill_ts: continue
            dl=r.fill_ts+H
            if r.status=='closed' and r.exit_ts is not None and r.exit_ts==r.exit_ts and r.exit_ts<=dl: continue
            if now<=dl: continue   # still inside the hold window: unchanged (open or closed later can't happen before dl)
            a=cached(r.symbol)
            if a is None: continue
            b=a[(a[:,0]>=r.fill_ts)&(a[:,0]<=dl)]
            if not len(b): continue
            X.at[i,'status']='closed'; X.at[i,'exit_ts']=int(dl); X.at[i,'exit_px']=float(b[-1,4]); X.at[i,'reason']='time_stop'
    if P.get('btc_trend_filter'):
        bt=btc_trend()
        if bt is None: X['_why']=X['_why'].fillna('skip_btc_trend_nodata')
        else:
            def tr(t):
                i=np.searchsorted(bt[0],t,side='right')-1; return None if i<0 else bool(bt[1][i])
            up=X.fill_ts.map(tr); bad=((X.direction=='Long')&(up!=True))|((X.direction=='Short')&(up!=False))
            X.loc[bad&X._why.isna(),'_why']='skip_btc_trend'
    if P.get('btc_ema_gate'):   # default-off: Long only while BTC 4h close > EMA(n), Short only while below (n = int gate). Same HL 4h source as btc_trend_filter.
        bt=btc_trend(int(P['btc_ema_gate']))
        if bt is None: X.loc[X._why.isna(),'_why']='skip_btc_trend_nodata'
        else:
            def tr2(t):
                i=np.searchsorted(bt[0],t,side='right')-1; return None if i<0 else bool(bt[1][i])
            up=X.fill_ts.map(tr2); bad=((X.direction=='Long')&(up!=True))|((X.direction=='Short')&(up!=False))
            X.loc[bad&X._why.isna(),'_why']='skip_btc_trend'
    if P.get('asset_ema_gate'):   # default-off: Long only while this asset's last closed daily close > daily EMA(n); Short only while below (n = int gate). Uncovered (<n days) passes; no data -> skip_asset_ema_nodata.
        n=int(P['asset_ema_gate'])
        ok=[asset_ema_ok(daily_candles(r.symbol),r.fill_ts,r.direction,n,r.symbol) for r in X.itertuples()]
        X['_asset_ema']=ok; nod=pd.isna(X._asset_ema); bad=~nod&(X._asset_ema==False)
        X.loc[nod&X._why.isna(),'_why']='skip_asset_ema_nodata'; X.loc[bad&X._why.isna(),'_why']='skip_asset_ema'
    if P.get('trend_filter'):   # opt-in: donchian55_slope = longs only above a rising 55d midpoint, shorts only below a falling one (at signal start_ts)
        if P['trend_filter']!='donchian55_slope': raise ValueError(f"unknown trend_filter {P['trend_filter']!r}")
        tr=[trend_at(r.symbol,r.start_ts) for r in X.itertuples()]
        X['_trend']=tr; want=np.where(X.direction=='Short',-1,1)
        nod=X._trend.isna(); bad=~nod&(X._trend.fillna(0).astype(int)!=want)
        X.loc[nod&X._why.isna(),'_why']='skip_trend_nodata'; X.loc[bad&X._why.isna(),'_why']='skip_trend'
    if P.get('max_stale_frac') is not None:
        def stale(r):
            if 'all_active' not in str(r.source): return False   # pending signals fill later at the range itself: fresh by construction
            a=cached(r.symbol)
            if a is None: return False
            i=np.searchsorted(a[:,0],r.start_ts,side='right')-1
            if i<0: return False
            sg=-1 if r.direction=='Short' else 1; edge=r.entry_low if sg<0 else r.entry_high
            return sg*(a[i,4]-edge)/abs(r.tp1-edge)>P['max_stale_frac']
        st=X.apply(stale,axis=1); X.loc[st&X._why.isna(),'_why']='skip_stale'
    if P.get('execution') in ('better_entry','runners','tp2','half_tp1','nostop','ladder'):
        for i,r in X.iterrows():
            if r._why: continue
            p=path(r.to_dict(),P['execution'],P.get('max_hold_hours') if P['execution']=='ladder' else None)
            for k in ('fill_ts','entry','stop','exit_ts','exit_px','reason','last_px'): X.at[i,k]=p[k]
            X.at[i,'status']='closed' if p['status']=='closed' else 'filled'
            if p['why']: X.at[i,'_why']=p['why']
    if P.get('partial_tp1'):   # default-off: fraction off at TP1 -> BE; rest at TP2 or runner_max_hours market exit
        frac=float(P['partial_tp1']); hold=P.get('runner_max_hours')
        for i,r in X.iterrows():
            if r._why: continue
            p=path(r.to_dict(),'partial_tp1',hold,frac)
            for k in ('fill_ts','entry','stop','exit_ts','exit_px','reason','last_px'): X.at[i,k]=p[k]
            X.at[i,'status']='closed' if p['status']=='closed' else 'filled'
            if p['why']: X.at[i,'_why']=p['why']
    return X
def portfolios(c):
    TREND_MEMO.clear(); TREND_MEMO.update({(r[0],int(r[1])):r[2] for r in c.execute('select symbol,start_ts,trend from trend_memo')}); TREND_NEW.clear()
    EMA_MEMO.clear()   # EMA_NEW kept: entries computed before this call are still flushed below
    try: EMA_MEMO.update({(r[0],int(r[1]),r[2],int(r[3])):r[4] for r in c.execute('select symbol,fill_ts,direction,n,ok from asset_ema_memo')})
    except sqlite3.OperationalError: pass
    S=pd.read_sql("select * from signals where fill_ts is not null and status not in ('duplicate','suspect','malformed')",c); C=cost(); now=int(time.time()*1000); M=hl_meta()   # incl. v5 stale_history (fill_ts set): dropped after sorting below
    c.execute('create table if not exists margin (portfolio,ts,used,equity)'); c.execute('delete from trades'); c.execute('delete from equity'); c.execute('delete from margin'); D=CFG['portfolio_defaults']
    for name,p in CFG['portfolios'].items():
        P={**D,**p}; A=assets(P.get('assets_file'))
        X=S[S.timeframe.isin(P['timeframes'])&S.direction.isin(P['directions'])].copy()
        X=X[(X.tp1-X.entry).abs()/X.entry>=P['min_tp1_dist']]
        if P.get('signal_utc_hours'): X=X[[in_utc_hours(t,P['signal_utc_hours']) for t in X.start_ts]] if len(X) else X   # generic: Thor message/ladder time (start_ts = own Dt) in [start, end) UTC hours
        if A is not None: X=X[X.symbol.map(lambda s:s.replace('/USD','')).isin(A)|X.symbol.isin(A)]
        if P.get('exclude_assets'): XA={a.replace('/USD','') for a in P['exclude_assets']}; X=X[~X.symbol.map(lambda s:s.replace('/USD','')).isin(XA)]   # generic: drop these base assets (e.g. SKIP_BIGCAPS)
        # htf_confluent: a live same-asset same-direction 4h/1d signal exists at fill time
        H=pd.read_sql("select symbol,direction,start_ts,exit_ts from signals where status not in ('malformed','suspect','duplicate') and not (status='stale_history' and exit_ts is null) and timeframe in ('4h','1d')",c); H['end']=H.exit_ts.fillna(now+1)
        X['htf']=[('yes' if ((H.symbol==r.symbol)&(H.direction==r.direction)&(H.start_ts<=r.fill_ts)&(H.end>r.fill_ts)).any() else 'no') for r in X.itertuples()] if len(X) else []
        if P.get('require_htf_confluence'): X=X[X.htf=='yes']
        if P.get('start_after'): X=X[X.fill_ts>=int(pd.Timestamp(P['start_after']).tz_localize(TZ).timestamp()*1000)]   # account reset: fresh from this time
        X=variants(X,P,now,c)
        # prioritize_confluence: signals filling at the same time compete for cap slots -> HTF-confluent first, then highest confluence score
        # stable + full tie-break (key is unique): equal fill_ts used to be ordered by numpy's default quicksort, whose tie order depends on the
        # runner CPU's SIMD level (AVX-512 vs AVX2), so cap/pause cascades and closed_trades flapped between GitHub runners (815/816, 2026-11-02)
        X=X.assign(_h=(X.htf=='yes').astype(int),_c=X.confluence.fillna(0)).sort_values(['fill_ts','_h','_c','key'],ascending=[True,False,False,True],kind='stable') if P.get('prioritize_confluence') else X.sort_values(['fill_ts','key'],kind='stable')
        X=X[X.status!='stale_history']   # retired old ladders (v5): never trade; dropped after the sort so every other trade keeps its replay order
        RA=int(pd.Timestamp(P['retired_after']).tz_localize(TZ).timestamp()*1000) if P.get('retired_after') else None   # retired: no NEW entries filled at/after this time; earlier trades (incl. open ones) replay and close normally
        eq=P['start']; opn=[]; pause={}; L={}; curve=[(int(X.fill_ts.min()) if len(X) else now,eq)]; rows=[]
        def close(t):
            nonlocal eq
            for q in sorted([q for q in opn if q['status']=='closed' and q['exit_ts']<=t],key=lambda q:q['exit_ts']):
                opn.remove(q); eq+=q['pnl']; curve.append((q['exit_ts'],eq))
                if q['pnl']<0:
                    L.setdefault(q['timeframe'],[]).append((q['exit_ts'],-q['pnl']))
                    if sum(x for tt,x in L[q['timeframe']] if tt>q['exit_ts']-P['pause_hours']*3600e3)>P['pause_loss_frac']*eq: pause[q['timeframe']]=q['exit_ts']+P['pause_hours']*3600e3
        for _,s in X.iterrows():
            close(s.fill_ts); tf=s.timeframe; why=s['_why'] if isinstance(s['_why'],str) else None
            if not why and not hl_asset(s.symbol,M): why='not_on_hyperliquid'
            if not why and RA is not None and s.fill_ts>=RA: why='skip_retired'
            if why: pass
            elif pause.get(tf,0)>s.fill_ts: why='skip_paused'
            elif sum(q['timeframe']==tf for q in opn)>=((P.get('caps_confluent') or {}).get(tf,P['caps'].get(tf,99)) if s.htf=='yes' else P['caps'].get(tf,99)): why='skip_cap'   # caps_confluent: higher total-open cap for HTF-confluent trades
            boosted=bool(P.get('boost_risk')) and bool(s.get('_boost')); rk=P['boost_risk']['risk'] if boosted else P['risk']
            if why: pass
            elif P.get('max_open_risk') and sum(q['risk_frac'] for q in opn)+rk>P['max_open_risk']+1e-9: why='skip_risk_cap'   # generic: total open risk cap (each trade = risk at entry)
            elif P.get('max_same_direction') and sum(q['direction']==s.direction for q in opn)>=P['max_same_direction']: why='skip_same_dir'   # generic: max open trades in one direction
            sg=-1 if s.direction=='Short' else 1; sd=abs(s.entry-s.stop)/s.entry
            lv,liq,mx,lsrc=leverage(s.symbol,s.direction,s.entry,s.stop,M)
            nostop=P.get('execution')=='nostop'; stop_out=None if nostop else s.stop   # nostop: sd = nominal stop distance (sizing + R only), no stop traded
            if nostop and lv is not None:   # fixed leverage (default 1x): margin = notional/lev; isolated HL liq at that leverage
                lv=P.get('fixed_leverage',1); mmr=1/(2*mx); liq=s.entry-sg*(s.entry/lv-s.entry*mmr)/(1-sg*mmr)
            if lv is not None and P.get('max_leverage') and lv>P['max_leverage']:   # generic: leverage cap (lower lev = liq farther away, more margin used)
                lv=P['max_leverage']; mmr=1/(2*mx); liq=s.entry-sg*(s.entry/lv-s.entry*mmr)/(1-sg*mmr)
            if lv is None: why='not_on_hyperliquid'   # rule: only assets tradable on Hyperliquid, in every portfolio
            n=min(rk*eq/(sd+C),P['max_notional_frac']*eq); mg=n/lv if lv else 0
            if not why and sum(q['margin'] for q in opn)+mg>eq: why='insufficient_margin'
            if why: rows.append(dict(px_src=s.px_src,leverage=None,margin=None,liq_px=None,max_lev=mx,lev_src=lsrc,portfolio=name,confluence=s.confluence,htf_confluent=s.htf,key=s.key,symbol=s.symbol,timeframe=tf,direction=s.direction,fill_ts=s.fill_ts,entry=s.entry,stop=stop_out,status=why,reason=why,notional=0,ret=None,pnl=0,r=None,exit_ts=None,exit_px=None));continue
            closed=s.status=='closed'; px=s.exit_px if closed else s.last_px
            ret=sg*(px-s.entry)/s.entry-C; q=dict(px_src=s.px_src,leverage=lv,margin=mg,liq_px=liq,max_lev=mx,lev_src=lsrc,portfolio=name,confluence=s.confluence,htf_confluent=s.htf,key=s.key,symbol=s.symbol,timeframe=tf,direction=s.direction,fill_ts=int(s.fill_ts),entry=s.entry,stop=stop_out,exit_ts=int(s.exit_ts) if closed else None,exit_px=px,reason=s.reason if closed else 'open (marked)',status='closed' if closed else 'open',notional=n,ret=ret,pnl=n*ret,r=ret/(sd+C),risk=rk,boosted='yes' if boosted else ('no' if P.get('boost_risk') else None))
            rows.append(q); q=dict(q,risk_frac=rk)
            opn.append(q)
        close(float('inf'))
        unreal=sum(r['pnl'] for r in rows if r['status']=='open'); curve.append((now,eq+unreal))
        for r in rows: c.execute(f"insert into trades ({','.join(r)}) values ({','.join('?'*len(r))})",list(r.values()))
        c.execute('insert into margin values (?,?,?,?)',(name,now,sum(r['margin'] for r in rows if r['status']=='open'),eq+unreal))
        c.executemany('insert into equity values (?,?,?)',[(name,int(t),e) for t,e in curve])
    c.executemany('insert or replace into trend_memo values (?,?,?)',TREND_NEW); TREND_NEW.clear()
    c.executemany('insert or replace into asset_ema_memo values (?,?,?,?,?)',EMA_NEW); EMA_NEW.clear()
    c.commit()
def journal(c):
    T=pd.read_sql("select t.*,s.raw_text,s.source,s.tp1 from trades t join signals s using(key) where t.status in ('open','closed') order by t.fill_ts",c)
    for k in['fill_ts','exit_ts']: T[k]=pd.to_datetime(T[k],unit='ms',utc=True).dt.tz_convert(TZ).dt.strftime('%Y-%m-%d %H:%M')
    T.to_csv('journal.csv',index=False); return T
def publisher_watchdog():
    """keep the GitHub Pages publisher loop alive (serve/run_publish.sh) unless serve/STOP_PUBLISH exists"""
    d='/workspace/thor/serve'
    if not os.path.exists(f'{d}/run_publish.sh') or os.path.exists(f'{d}/STOP_PUBLISH'): return
    try: os.kill(int(open(f'{d}/publish.pid').read()),0); return
    except Exception: pass
    import subprocess; subprocess.Popen(['setsid','nohup','./run_publish.sh'],cwd=d,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,stdin=subprocess.DEVNULL,start_new_session=True); log('publisher watchdog: restarted run_publish.sh')
ONCE='--once' in sys.argv
def cycle():
    c=db(); n=ingest(c); update_signals(c); refresh_variant_candles(c); confluence(c); portfolios(c); journal(c)
    st=dict(c.execute('select status,count(*) from signals group by status').fetchall())
    en=c.execute("select count(*) from signals where live_state='still_enterable'").fetchone()[0]
    hb=dict(ts=time.strftime('%F %T'),epoch=int(time.time()),new_signals=n,status=st,still_enterable=en,sources=SRC,frozen=dict(FROZEN),mark_rejected=dict(MARK_BAD),
            inbox={k:dict(ok=v['ok'],error=v.get('error'),new=v.get('new_signals'),rejected=len(v.get('rejected_items',[]))+len(v.get('rejected_views',[])),warnings=len(v.get('view_warnings',[])),stale=len(v.get('stale_ladders',[]))) for k,v in INBOX_REPORT.items()})
    open('heartbeat.tmp','w').write(json.dumps(hb)); os.replace('heartbeat.tmp','heartbeat'); log('cycle',hb)   # written BEFORE the page is built so dashboard.html carries this cycle's heartbeat
    import dashboard; dashboard.build(c); c.close()
    if ONCE: return   # one-shot (GitHub Actions engine): never relaunch the box publisher
    try: publisher_watchdog()
    except Exception as e: log('watchdog error',e)
    try:   # box: mirror new check_*.json to the engine repo's inbox branch (no-op if nothing new)
        import subprocess; subprocess.Popen(['/workspace/thor/serve/push_inbox.sh'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)   # the script logs to push_inbox.log itself
    except Exception as e: log('push_inbox error',e)
if __name__=='__main__':
    if '--once' in sys.argv: cycle(); sys.exit()
    open('tracker.pid','w').write(str(os.getpid()))
    while True:
        if os.path.exists('STOP'): log('STOP file present, exiting'); break
        try: cycle()
        except Exception: log('cycle error',traceback.format_exc())
        time.sleep(CFG['poll_seconds'])
