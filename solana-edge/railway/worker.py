#!/usr/bin/env python3
"""Solana Edge: scheduled, wallet-free paper-trading tick.

Persists SQLite in this repository. Never signs or submits transactions.
Source: GeckoTerminal public pool endpoint. API failures => NO TRADE.
"""
from __future__ import annotations
import datetime as dt
import json
import os
import pathlib
import sqlite3
import time
import math
import email.utils
import urllib.request
from urllib.error import HTTPError, URLError

HERE = pathlib.Path(__file__).resolve().parent
DB = pathlib.Path(os.environ.get("PAPER_DATA_DIR", str(HERE))) / "state.sqlite3"
STATUS = DB.parent / "status.json"
API_ROOT = "https://api.geckoterminal.com/api/v2/networks/solana/"
START_EUR = 200.0
STAKE_EUR = 15.0
COST_PER_SIDE = 0.012   # illustrative 0.2% fees + 1.0% slippage
FIXED_ROUNDTRIP_EUR = 0.08
MAX_POSITIONS = 2
MAX_DAILY_LOSS_EUR = 6.0
MAX_TOTAL_LOSS_EUR = 20.0
MIN_LIQ_USD = 40_000.0
MIN_VOLUME_USD = 150_000.0
MIN_OBSERVATIONS = 3
OBS_WINDOW_SEC = 90 * 60
MAX_HOLD_SEC = 2 * 3600
COOLDOWN_SEC = 3 * 3600

def now() -> int:
    return int(time.time())

# One upstream request per scan, with a shared cooldown after HTTP 429.
_next_request=0.0
_rate_strikes=0
_market_turn=0

class RateLimited(Exception):
    pass

def get_json(path, candle=False):
    global _next_request, _rate_strikes
    if time.monotonic() < _next_request:
        raise RateLimited("GeckoTerminal cooldown active")
    # Start-to-start spacing, even when called by a different code path.
    _next_request=time.monotonic()+30
    request=urllib.request.Request(API_ROOT+path,headers={
        "Accept":"application/json","User-Agent":"SolanaEdgePaper/2.1"
    })
    try:
        with urllib.request.urlopen(request,timeout=18) as response:
            data=json.load(response)
    except HTTPError as exc:
        if exc.code!=429:
            raise
        _rate_strikes+=1
        delay=min(600,60*2**min(_rate_strikes-1,4))
        header=exc.headers.get("Retry-After") if exc.headers else None
        if header:
            try:
                delay=max(delay,float(header))
            except ValueError:
                try:
                    retry=email.utils.parsedate_to_datetime(header)
                    delay=max(delay,retry.timestamp()-time.time())
                except (ValueError,TypeError,OverflowError):
                    pass
        _next_request=time.monotonic()+delay
        raise RateLimited("GeckoTerminal HTTP 429: pause requested") from exc
    result=data.get("data")
    if candle:
        if not isinstance(result,dict):
            raise ValueError("Unexpected OHLCV response")
        result=(result.get("attributes") or {}).get("ohlcv_list")
    if not isinstance(result,list):
        raise ValueError("Unexpected GeckoTerminal response")
    _rate_strikes=0
    return result


def get_market(db):
    """Use one request per scan. Alternate discovery and active-pool refresh."""
    global _market_turn
    turn=_market_turn%4
    active=[r["pool"] for r in db.execute("SELECT pool FROM positions")]
    active += [r["pool"] for r in db.execute("SELECT pool FROM pending")]
    # Experiments have separate persistent tables. Prioritize their open
    # positions and pending signals rather than only the legacy portfolio.
    if V7.exists():
        with sqlite3.connect(V7,timeout=20) as research:
            tables={r[0] for r in research.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ("opens","rb_opens","signals","rb_signals"):
                if table in tables:
                    active += [r[0] for r in research.execute("SELECT DISTINCT pool FROM "+table)]
    old=[r["pool"] for r in db.execute(
        """SELECT pool FROM prices WHERE ts>=? AND liquidity>=40000
           GROUP BY pool ORDER BY MAX(ts) DESC, MAX(volume24) DESC LIMIT 20""",
        (now()-1800,))]
    tracked=[a for a in dict.fromkeys(active+old)
             if 32<=len(a)<=55 and a.isalnum()][:20]
    if turn in (0,2) and tracked:
        path="pools/multi/"+",".join(tracked)
    else:
        path="new_pools?page=1" if turn==3 else "trending_pools?page=1"
    result=get_json(path)
    _market_turn+=1
    return result

def connect():
    db = sqlite3.connect(DB, timeout=20)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=DELETE")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS prices(
        ts INTEGER NOT NULL,
        pool TEXT NOT NULL,
        name TEXT NOT NULL,
        price REAL NOT NULL,
        liquidity REAL NOT NULL,
        volume24 REAL NOT NULL,
        change5m REAL,
        PRIMARY KEY(ts,pool)
    );
    CREATE INDEX IF NOT EXISTS ix_prices_pool_time ON prices(pool,ts);
    CREATE TABLE IF NOT EXISTS positions(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        pool TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        entry_ts INTEGER NOT NULL,
        entry_price REAL NOT NULL,
        stake_eur REAL NOT NULL,
        strategy TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS trades(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        pool TEXT NOT NULL,
        name TEXT NOT NULL,
        entry_ts INTEGER NOT NULL,
        exit_ts INTEGER NOT NULL,
        entry_price REAL NOT NULL,
        exit_price REAL NOT NULL,
        stake_eur REAL NOT NULL,
        pnl_eur REAL NOT NULL,
        reason TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS pending(
        pool TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        signal_ts INTEGER NOT NULL,
        action TEXT NOT NULL,
        reason TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS meta(
        k TEXT PRIMARY KEY,
        v TEXT NOT NULL
    );
    """)
    return db

def parse_pools(raw, ts):
    pool_map = {}
    for item in raw:
        a = item.get("attributes") or {}
        addr = str(a.get("address") or str(item.get("id", "")).removeprefix("solana_"))
        try:
            price = float(a.get("base_token_price_usd") or 0)
            liquidity = float(a.get("reserve_in_usd") or 0)
            volume = float((a.get("volume_usd") or {}).get("h24") or 0)
            change5m = float((a.get("price_change_percentage") or {}).get("m5") or 0)
            created = a.get("pool_created_at")
            age_ts = int(dt.datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()) if created else 0
        except (TypeError, ValueError, AttributeError, OverflowError):
            continue
        if not 32 <= len(addr) <= 55 or price <= 0 or liquidity <= 0 or volume <= 0:
            continue
        if age_ts and ts - age_ts < 600:
            continue
        name = str(a.get("name") or "Unknown pool")[:80]
        tx = (a.get("transactions") or {}).get("m5") or {}
        try:
            buys, sells = int(tx.get("buys") or 0), int(tx.get("sells") or 0)
            v5 = float((a.get("volume_usd") or {}).get("m5") or 0)
        except (ValueError, TypeError):
            continue
        if not all(math.isfinite(v) for v in (price,liquidity,volume,change5m,v5)):
            continue
        pool_map[addr] = dict(pool=addr, name=name, price=price, liquidity=liquidity,
                              volume=volume, change5m=change5m, buys=buys, sells=sells, v5=v5)
    return pool_map

def realized(db):
    return float(db.execute("SELECT COALESCE(SUM(pnl_eur),0) AS s FROM trades").fetchone()["s"])

def daily_realized(db, ts):
    start = int(dt.datetime.fromtimestamp(ts, dt.timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp())
    return float(db.execute("SELECT COALESCE(SUM(pnl_eur),0) AS s FROM trades WHERE exit_ts>=?", (start,)).fetchone()["s"])

def net_pnl(stake, entry, exit):
    """Simple roundtrip model; assumes adverse fills, no MEV or failure."""
    return stake * (exit / entry) * (1 - COST_PER_SIDE) - stake * (1 + COST_PER_SIDE) - FIXED_ROUNDTRIP_EUR

def run_tick(db, market, ts):
    by_pool = parse_pools(market, ts)
    for p in by_pool.values():
        db.execute("""INSERT OR REPLACE INTO prices
            (ts,pool,name,price,liquidity,volume24,change5m)
            VALUES(?,?,?,?,?,?,?)""",
            (ts,p["pool"],p["name"],p["price"],p["liquidity"],p["volume"],p["change5m"]))
    db.commit()
    messages = []
    diagnostics = {"observed": len(by_pool), "liquid": 0, "volume_ok": 0,
                   "history_ok": 0, "momentum_ok": 0, "queued": 0}
    for pp in by_pool.values():
        if pp["liquidity"] >= MIN_LIQ_USD:
            diagnostics["liquid"] += 1
            if pp["volume"] >= MIN_VOLUME_USD:
                diagnostics["volume_ok"] += 1
    # Fill existing exit orders only when a fresh independent snapshot arrives.
    for pend in db.execute("SELECT * FROM pending WHERE action='SELL'").fetchall():
        p = by_pool.get(pend["pool"])
        if p is None or pend["signal_ts"] >= ts:
            continue
        pos = db.execute("SELECT * FROM positions WHERE pool=?", (pend["pool"],)).fetchone()
        if pos:
            pl = net_pnl(pos["stake_eur"], pos["entry_price"], p["price"])
            db.execute("""INSERT INTO trades
                (pool,name,entry_ts,exit_ts,entry_price,exit_price,stake_eur,pnl_eur,reason)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (pos["pool"],pos["name"],pos["entry_ts"],ts,pos["entry_price"],
                 p["price"],pos["stake_eur"],pl,pend["reason"]))
            db.execute("DELETE FROM positions WHERE pool=?", (pos["pool"],))
            messages.append(f"CLOSE {pos['name']}: {pl:+.2f} EUR")
        db.execute("DELETE FROM pending WHERE pool=?", (pend["pool"],))
    # Do not open new virtual positions after reaching circuit-breaker limits.
    can_buy = (realized(db) > -MAX_TOTAL_LOSS_EUR
               and daily_realized(db, ts) > -MAX_DAILY_LOSS_EUR)
    # Fill pending BUY one tick later; recheck current liquidity.
    for pend in db.execute("SELECT * FROM pending WHERE action='BUY'").fetchall():
        p = by_pool.get(pend["pool"])
        if pend["signal_ts"] >= ts:
            continue
        count = db.execute("SELECT COUNT(*) AS n FROM positions").fetchone()["n"]
        if (can_buy and p and p["liquidity"] >= MIN_LIQ_USD
                and p["volume"] >= MIN_VOLUME_USD and count < MAX_POSITIONS
                and not db.execute("SELECT 1 FROM positions WHERE pool=?", (pend["pool"],)).fetchone()):
            db.execute("""INSERT INTO positions
                (pool,name,entry_ts,entry_price,stake_eur,strategy)
                VALUES(?,?,?,?,?,?)""",
                (p["pool"],p["name"],ts,p["price"],STAKE_EUR,"momentum_90m"))
            messages.append(f"OPEN PAPER {p['name']} at {p['price']:.8g}")
        db.execute("DELETE FROM pending WHERE pool=?", (pend["pool"],))
    # Create exit signal at current snapshot; fill on *next* snapshot.
    for pos in db.execute("SELECT * FROM positions").fetchall():
        p = by_pool.get(pos["pool"])
        if not p:
            continue
        move = p["price"] / pos["entry_price"] - 1
        age = ts - pos["entry_ts"]
        reason = ("stop" if move <= -0.05 else
                  "take" if move >= 0.10 else
                  "timeout" if age >= MAX_HOLD_SEC else None)
        if reason:
            db.execute("INSERT OR IGNORE INTO pending VALUES(?,?,?,?,?)",
                       (p["pool"],p["name"],ts,"SELL",reason))
    # Signal: liquid, volume-supported pool, observed repeatedly over >= 45min,
    # 3-12% rise over observation period; not a verified trading edge.
    n = db.execute("SELECT COUNT(*) AS n FROM positions").fetchone()["n"]
    queued = db.execute("SELECT COUNT(*) AS n FROM pending WHERE action='BUY'").fetchone()["n"]
    if can_buy and n + queued < MAX_POSITIONS:
        selected = sorted(by_pool.values(), key=lambda x: x["volume"], reverse=True)
        for p in selected[:40]:
            if p["liquidity"] < MIN_LIQ_USD or p["volume"] < MIN_VOLUME_USD:
                continue
            if db.execute("SELECT 1 FROM positions WHERE pool=?", (p["pool"],)).fetchone():
                continue
            if db.execute("SELECT 1 FROM pending WHERE pool=?", (p["pool"],)).fetchone():
                continue
            prev = db.execute("""SELECT ts,price FROM prices WHERE pool=? AND ts>=? AND ts<?
                ORDER BY ts ASC LIMIT 1""", (p["pool"], ts - OBS_WINDOW_SEC, ts - 30*60)).fetchone()
            count = db.execute("""SELECT COUNT(*) AS n FROM prices
                WHERE pool=? AND ts>=?""", (p["pool"], ts - OBS_WINDOW_SEC)).fetchone()["n"]
            last = db.execute("SELECT MAX(exit_ts) AS x FROM trades WHERE pool=?", (p["pool"],)).fetchone()["x"]
            if not prev or count < MIN_OBSERVATIONS or (last and ts-last < COOLDOWN_SEC):
                continue
            diagnostics["history_ok"] += 1
            change = p["price"]/prev["price"]-1
            if 0.02 <= change <= 0.10 and -15 <= p["change5m"] <= 12:
                diagnostics["momentum_ok"] += 1
                db.execute("INSERT OR IGNORE INTO pending VALUES(?,?,?,?,?)",
                           (p["pool"],p["name"],ts,"BUY","momentum_90m"))
                messages.append(f"SIGNAL {p['name']} +{change*100:.1f}%")
                queued += 1
                diagnostics["queued"] += 1
                if n + queued >= MAX_POSITIONS:
                    break
    db.execute("DELETE FROM prices WHERE ts<?", (ts - 14*86400,))
    db.commit()
    db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES (?,?)", ("diagnostics", json.dumps(diagnostics)))
    db.commit()
    return by_pool, messages

def publish(db, ts, pools, messages, error=None):
    closed = db.execute("SELECT * FROM trades ORDER BY exit_ts DESC LIMIT 50").fetchall()
    positions = db.execute("SELECT * FROM positions ORDER BY entry_ts DESC").fetchall()
    unrealized = sum(net_pnl(p["stake_eur"], p["entry_price"], pools[p["pool"]]["price"])
                     for p in positions if p["pool"] in pools)
    pending = db.execute("SELECT * FROM pending").fetchall()
    real = realized(db)
    total = real + unrealized
    out = {
        "version": "paper-2", "updated_at": dt.datetime.fromtimestamp(ts,dt.timezone.utc).isoformat(),
        "mode": "PAPER", "wallet_connected": False, "status": "DEGRADED" if error else "OK",
        "error": error, "start_eur": START_EUR, "realized_eur": round(real,4),
        "unrealized_eur": round(unrealized,4), "equity_estimate_eur": round(START_EUR+total,4),
        "daily_realized_eur": round(daily_realized(db,ts),4),
        "positions": [dict(p) for p in positions],
        "closed_trades": [dict(t) for t in closed],
        "pending": [dict(p) for p in pending],
        "observed_pools": len(pools), "notes": messages,
        "diagnostics": json.loads((db.execute("SELECT v FROM meta WHERE k='diagnostics'").fetchone() or {"v":"{}"})["v"]),
        "limits": {"max_positions": MAX_POSITIONS, "stake_eur": STAKE_EUR,
                   "daily_loss_eur": MAX_DAILY_LOSS_EUR, "total_loss_eur": MAX_TOTAL_LOSS_EUR},
        "caveat": "Paper fills are based on snapshots and illustrative slippage; not executable quotes."
    }
    return out

# V7 experiments use a separate database; original account is retained unchanged.
STRATEGIES = ("momentum", "volume_breakout", "trailing_trend", "pullback_hunter", "smart_accumulation")
V7 = DB.parent / "strategies.sqlite3"
def experiment_tick(market, ts):
    pools = parse_pools(market, ts)
    with sqlite3.connect(V7, timeout=20) as db:
        db.row_factory=sqlite3.Row
        db.executescript("""
        CREATE TABLE IF NOT EXISTS samples(t INTEGER,pool TEXT,price REAL,v5 REAL,PRIMARY KEY(t,pool));
        CREATE TABLE IF NOT EXISTS signals(strategy TEXT,pool TEXT,name TEXT,t INTEGER,price REAL,PRIMARY KEY(strategy,pool));
        CREATE TABLE IF NOT EXISTS opens(strategy TEXT,pool TEXT,name TEXT,t INTEGER,entry REAL,peak REAL,mark REAL,marked INTEGER,PRIMARY KEY(strategy,pool));
        CREATE TABLE IF NOT EXISTS closes(strategy TEXT,pool TEXT,name TEXT,t INTEGER,entry REAL,exit REAL,pnl REAL,reason TEXT);
        """)
        # Observe current snapshots before deciding; signals from earlier ticks only can fill.
        for p in pools.values():
            db.execute("INSERT OR IGNORE INTO samples VALUES(?,?,?,?)",(ts,p["pool"],p["price"],p["v5"]))
        accounts=[]
        for strategy in STRATEGIES:
            notes=[]
            total=db.execute("SELECT COALESCE(SUM(pnl),0) FROM closes WHERE strategy=?",(strategy,)).fetchone()[0]
            day=ts-ts%86400
            daily=db.execute("SELECT COALESCE(SUM(pnl),0) FROM closes WHERE strategy=? AND t>=?",(strategy,day)).fetchone()[0]
            # Exit on newly observed market price, not a guaranteed stop-price fill.
            for pos in db.execute("SELECT * FROM opens WHERE strategy=?",(strategy,)).fetchall():
                p=pools.get(pos["pool"])
                if not p:
                    continue
                px=p["price"]; peak=max(px,pos["peak"])
                move=px/pos["entry"]-1
                if strategy in ("pullback_hunter","smart_accumulation"):
                    reason="stop" if move<=-.05 else ("trail" if peak/pos["entry"]>=1.06 and px/peak<=.96 else ("timeout" if ts-pos["t"]>=7200 else None))
                else:
                    reason="stop" if move<=-.05 else ("take" if strategy!="trailing_trend" and move>=.12 else ("trail" if strategy=="trailing_trend" and peak/pos["entry"]>=1.06 and px/peak<=.95 else ("timeout" if ts-pos["t"]>=7200 else None)))
                if reason:
                    pnl=net_pnl(15,pos["entry"],px)
                    db.execute("INSERT INTO closes VALUES(?,?,?,?,?,?,?,?)",(strategy,pos["pool"],pos["name"],ts,pos["entry"],px,pnl,reason))
                    db.execute("DELETE FROM opens WHERE strategy=? AND pool=?",(strategy,pos["pool"]))
                    total+=pnl;daily+=pnl
                    notes.append("CLOSE "+pos["name"]+" "+str(round(pnl,2)))
                else:
                    db.execute("UPDATE opens SET peak=?,mark=?,marked=? WHERE strategy=? AND pool=?",(peak,px,ts,strategy,pos["pool"]))
            positions=db.execute("SELECT * FROM opens WHERE strategy=?",(strategy,)).fetchall()
            unreal=sum(net_pnl(15,r["entry"],r["mark"]) for r in positions)
            stale=sum(ts-r["marked"]>120 for r in positions)
            can_buy=total+min(0,unreal)>-20 and daily+min(0,unreal)>-6 and stale==0
            count=len(positions)
            for sig in db.execute("SELECT * FROM signals WHERE strategy=?",(strategy,)).fetchall():
                if sig["t"]>=ts:continue
                p=pools.get(sig["pool"])
                if can_buy and count<2 and ts-sig["t"]<=120 and p and p["liquidity"]>=40000 and p["volume"]>=150000 and abs(p["price"]/sig["price"]-1)<=.03:
                    db.execute("INSERT OR IGNORE INTO opens VALUES(?,?,?,?,?,?,?,?)",(strategy,p["pool"],p["name"],ts,p["price"],p["price"],p["price"],ts))
                    count+=1;notes.append("OPEN "+p["name"])
                db.execute("DELETE FROM signals WHERE strategy=? AND pool=?",(strategy,sig["pool"]))
            eligible=0; ready=0; matches=0
            if can_buy:
                for p in sorted(pools.values(),key=lambda q:q["v5"],reverse=True):
                    if p["liquidity"]<40000 or p["volume"]<150000:continue
                    eligible+=1
                    if db.execute("SELECT 1 FROM opens WHERE strategy=? AND pool=?",(strategy,p["pool"])).fetchone():continue
                    if db.execute("SELECT 1 FROM closes WHERE strategy=? AND pool=? AND t>?",(strategy,p["pool"],ts-1800)).fetchone():continue
                    history=db.execute("SELECT * FROM samples WHERE pool=? AND t BETWEEN ? AND ? ORDER BY t",(p["pool"],ts-900,ts-120)).fetchall()
                    if len(history)<3:continue
                    ready+=1
                    change=p["price"]/history[0]["price"]-1
                    n=p["buys"]+p["sells"]; pressure=p["buys"]/max(n,1)
                    mean=sum(q["v5"] for q in history)/len(history)
                    if strategy=="momentum":
                        match=.02<=change<=.12 and 1<=p["change5m"]<=10 and n>=15 and pressure>=.60
                    elif strategy=="volume_breakout":
                        match=mean>0 and p["v5"]>=1.8*mean and p["v5"]>=1000 and 1<=p["change5m"]<=12 and n>=15 and pressure>=.60
                    elif strategy=="trailing_trend":
                        match=.015<=change<=.10 and p["price"]>max(q["price"] for q in history) and n>=10 and pressure>=.55
                    elif strategy=="pullback_hunter":
                        # Chronological peak, later trough, then recovery. No future observations.
                        prices=[q["price"] for q in history]
                        peak_i=max(range(len(prices)),key=lambda i:prices[i])
                        high=prices[peak_i]
                        low=min(prices[peak_i+1:],default=high)
                        drop=1-low/high
                        match=(len(prices)>=6 and history[-1]["t"]-history[0]["t"]>=300
                               and peak_i>=1 and peak_i<len(prices)-1
                               and high/prices[0]>=1.06 and .05<=drop<=.12
                               and 1.02<=p["price"]/low<=1.07 and p["price"]<high
                               and n>=15 and pressure>=.60 and p["change5m"]>0)
                    elif strategy=="smart_accumulation":
                        # Compare early and late rolling volume observations, then require breakout.
                        mid=len(history)//2
                        early=history[:mid]; late=history[mid:]
                        top=max(q["price"] for q in history)
                        bottom=min(q["price"] for q in history)
                        ve=sum(q["v5"] for q in early)/max(len(early),1)
                        vl=sum(q["v5"] for q in late)/max(len(late),1)
                        match=(len(history)>=6 and history[-1]["t"]-history[0]["t"]>=300
                               and top/bottom<=1.05 and 1.005<=p["price"]/top<=1.04
                               and ve>0 and vl>=1.25*ve and p["v5"]>=1.15*vl
                               and p["v5"]>=1000 and n>=15 and pressure>=.60)
                    else:
                        match=False
                    if match:
                        matches+=1
                        if count<2:
                            db.execute("INSERT OR IGNORE INTO signals VALUES(?,?,?,?,?)",(strategy,p["pool"],p["name"],ts,p["price"]))
                            count+=1
            positions=[dict(q) for q in db.execute("SELECT * FROM opens WHERE strategy=?",(strategy,))]
            trades=[dict(q) for q in db.execute("SELECT * FROM closes WHERE strategy=? ORDER BY t DESC LIMIT 30",(strategy,))]
            n=db.execute("SELECT COUNT(*) FROM closes WHERE strategy=?",(strategy,)).fetchone()[0]
            unreal=sum(net_pnl(15,r["entry"],r["mark"]) for r in positions)
            accounts.append(dict(strategy=strategy,start_eur=200,realized_eur=round(total,4),equity_estimate_eur=round(200+total+unreal,4),positions=positions,closed_trades=trades,trade_count=n,eligible=eligible,history_ready=ready,signals=matches,stale_positions=stale,notes=notes))
        db.execute("DELETE FROM samples WHERE t<?",(ts-2*86400,))
    return accounts

# Range Breaker: separate experimental account. Uses sampled minute highs,
# not exchange OHLCV; never makes up missing intervals or fills at target prices.
def range_tick(market, ts):
    pools = parse_pools(market, ts)
    notes=[]
    with sqlite3.connect(V7, timeout=20) as db:
        db.row_factory=sqlite3.Row
        db.executescript("""
        CREATE TABLE IF NOT EXISTS rb_signals(pool TEXT PRIMARY KEY,name TEXT,t INTEGER,price REAL,ceiling REAL,stop REAL);
        CREATE TABLE IF NOT EXISTS rb_opens(pool TEXT PRIMARY KEY,name TEXT,t INTEGER,entry REAL,peak REAL,mark REAL,marked INTEGER,stop REAL,risk REAL,remaining REAL,stage INTEGER,partial REAL);
        CREATE TABLE IF NOT EXISTS rb_legs(pool TEXT,t INTEGER,pnl REAL);
        CREATE TABLE IF NOT EXISTS rb_closes(pool TEXT,name TEXT,t INTEGER,entry REAL,exit REAL,pnl REAL,reason TEXT);
        """)
        def liquid(p):
            return p and p["liquidity"]>=50000 and p["volume"]>=150000
        def leg(pos,px,fraction):
            pnl=net_pnl(15,pos["entry"],px)*fraction
            db.execute("INSERT INTO rb_legs VALUES(?,?,?)",(pos["pool"],ts,pnl))
            return pnl
        for pos in db.execute("SELECT * FROM rb_opens").fetchall():
            p=pools.get(pos["pool"])
            if not p:
                continue
            px=p["price"]; peak=max(pos["peak"],px)
            remaining=pos["remaining"]; stage=pos["stage"]; partial=pos["partial"]
            # Stop has priority. Fill at the observed price, including gaps.
            stop=pos["stop"]
            if stage>=1: stop=max(stop,pos["entry"])
            if stage>=3: stop=max(stop,peak*.96)
            reason="stop" if px<=stop else ("timeout" if ts-pos["t"]>=7200 else None)
            if reason:
                partial+=leg(pos,px,remaining)
                db.execute("INSERT INTO rb_closes VALUES(?,?,?,?,?,?,?)",(pos["pool"],pos["name"],ts,pos["entry"],px,partial,reason))
                db.execute("DELETE FROM rb_opens WHERE pool=?",(pos["pool"],))
                notes.append("CLOSE "+pos["name"]+" "+str(round(partial,2)))
                continue
            while stage<3 and px>=pos["entry"]+(stage+1)*pos["risk"]:
                partial+=leg(pos,px,.25)
                remaining-=.25
                stage+=1
                notes.append("TP"+str(stage)+" "+pos["name"])
            db.execute("UPDATE rb_opens SET peak=?,mark=?,marked=?,remaining=?,stage=?,partial=? WHERE pool=?",(peak,px,ts,remaining,stage,partial,pos["pool"]))
        def account():
            positions=[dict(r) for r in db.execute("SELECT * FROM rb_opens")]
            realized=db.execute("SELECT COALESCE(SUM(pnl),0) FROM rb_legs").fetchone()[0]
            daily=db.execute("SELECT COALESCE(SUM(pnl),0) FROM rb_legs WHERE t>=?",(ts-ts%86400,)).fetchone()[0]
            unreal=sum(net_pnl(15,r["entry"],r["mark"])*r["remaining"] for r in positions)
            stale=sum(ts-r["marked"]>120 for r in positions)
            return positions,realized,daily,unreal,stale
        positions,real,daily,unreal,stale=account()
        can_buy=real+min(0,unreal)>-20 and daily+min(0,unreal)>-6 and stale==0
        count=len(positions)
        for sig in db.execute("SELECT * FROM rb_signals").fetchall():
            if sig["t"]>=ts: continue
            p=pools.get(sig["pool"])
            if can_buy and count<2 and ts-sig["t"]<=120 and liquid(p):
                px=p["price"]; risk=px-sig["stop"]
                if px>=sig["ceiling"] and abs(px/sig["price"]-1)<=.03 and .015<=risk/px<=.05:
                    db.execute("INSERT OR IGNORE INTO rb_opens VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(sig["pool"],sig["name"],ts,px,px,px,ts,sig["stop"],risk,1.,0,0.))
                    count+=1
                    notes.append("OPEN "+sig["name"])
            db.execute("DELETE FROM rb_signals WHERE pool=?",(sig["pool"],))
        eligible=ready=matches=0
        cutoff=ts-ts%60
        if can_buy:
            for p in sorted(pools.values(),key=lambda x:x["v5"],reverse=True):
                if not liquid(p): continue
                eligible+=1
                if db.execute("SELECT 1 FROM rb_opens WHERE pool=?",(p["pool"],)).fetchone(): continue
                if db.execute("SELECT 1 FROM rb_closes WHERE pool=? AND t>?",(p["pool"],ts-1800)).fetchone(): continue
                # Last 20 distinct completed sampled minute intervals.
                hist=db.execute("""SELECT CAST(t/60 AS INTEGER) AS minute,MAX(price) AS hi,MIN(price) AS lo,AVG(v5) AS v
                    FROM samples WHERE pool=? AND t>=? AND t<? GROUP BY CAST(t/60 AS INTEGER)
                    ORDER BY minute DESC LIMIT 20""",(p["pool"],cutoff-2400,cutoff)).fetchall()
                if len(hist)!=20 or cutoff//60-hist[0]["minute"]>2 or any(hist[i]["minute"]-hist[i+1]["minute"]>3 for i in range(19)): continue
                ready+=1
                ceiling=max(r["hi"] for r in hist); floor=min(r["lo"] for r in hist)
                avg=sum(r["v"] for r in hist)/20
                n=p["buys"]+p["sells"]
                # Break above the prior range, not a late chase.
                if (ceiling>0 and floor>0 and ceiling/floor<=1.15 and 1.003<=p["price"]/ceiling<=1.03
                    and avg>0 and p["v5"]>=1.5*avg and n>=15 and p["buys"]/n>=.60):
                    matches+=1
                    if count<2:
                        db.execute("INSERT OR IGNORE INTO rb_signals VALUES(?,?,?,?,?,?)",(p["pool"],p["name"],ts,p["price"],ceiling,ceiling*.98))
                        count+=1
        positions,real,daily,unreal,stale=account()
        trades=[dict(r) for r in db.execute("SELECT * FROM rb_closes ORDER BY t DESC LIMIT 30")]
        trade_count=db.execute("SELECT COUNT(*) FROM rb_closes").fetchone()[0]
        return dict(strategy="range_breaker",start_eur=200,realized_eur=round(real,4),equity_estimate_eur=round(200+real+unreal,4),
                    positions=positions,closed_trades=trades,trade_count=trade_count,eligible=eligible,history_ready=ready,signals=matches,stale_positions=stale,notes=notes,
                    data_basis="20 completed sampled minute intervals; rolling 5m volume proxy; partial fills at observed prices")

def write_status(summary):
    tmp=STATUS.with_suffix(".tmp")
    tmp.write_text(json.dumps(summary,ensure_ascii=False),encoding="utf-8")
    tmp.replace(STATUS)

def preserve_status(ts, state, error):
    # The timestamp of the last successful market observation must remain
    # unchanged. Do not recalculate equity or execute orders using stale data.
    try:
        summary=json.loads(STATUS.read_text(encoding="utf-8"))
    except (OSError,ValueError):
        summary={"mode":"PAPER","wallet_connected":False,"updated_at":None,"strategies":[]}
    summary["status"]=state
    summary["error"]=error
    summary["last_attempt_at"]=dt.datetime.fromtimestamp(ts,dt.timezone.utc).isoformat()
    summary["retry_at"]=dt.datetime.fromtimestamp(time.time()+max(0,_next_request-time.monotonic()),dt.timezone.utc).isoformat()
    for a in summary.get("strategies",[]):
        a["stale_positions"]=sum(ts-p.get("marked",0)>120 for p in a.get("positions",[]))
    write_status(summary)
    print(json.dumps({"status":state,"error":error,"retry_at":summary["retry_at"],"last_success_at":summary.get("updated_at")}),flush=True)


# V8: fixed historical research, entirely separate from V7 order state.
RESEARCH_DB=DB.parent/"research_v8.sqlite3"
RESEARCH_RULES=("trend_rider","breakout_retest","volatility_squeeze","rsi_reversion")
_research_slot=0

def clean_candles(rows,ts):
    result={}
    for row in rows:
        try:
            t=int(row[0]); o,h,l,c,v=map(float,row[1:6])
        except (ValueError,TypeError,IndexError,OverflowError):
            continue
        if t%300 or t+300>ts or not all(math.isfinite(x) for x in (o,h,l,c,v)):
            continue
        if min(o,h,l,c)<=0 or v<0 or h<max(o,c,l) or l>min(o,c,h):
            continue
        result[t]=(t,o,h,l,c,v)
    # No interpolation across missing intervals. Use latest contiguous segment.
    out=[]
    for t in sorted(result):
        if out and t-out[-1][0]!=300:
            out=[]
        out.append(result[t])
    return out

def indicators(b):
    c=[r[4] for r in b]
    def ema(xs,n):
        out=[xs[0]]
        for x in xs[1:]:out.append(out[-1]+2/(n+1)*(x-out[-1]))
        return out
    e20=ema(c,20); e50=ema(c,50)
    # EMA on completed, UTC-aligned 15-minute bars only.
    groups={}
    for r in b:groups.setdefault(r[0]//900,[]).append(r)
    done={k:rows[-1][4] for k,rows in groups.items() if len(rows)==3}
    keys=sorted(done)
    slow=ema([done[k] for k in keys],20) if keys else []
    fast=ema([done[k] for k in keys],8) if keys else []
    trends={k:fast[j]>slow[j] for j,k in enumerate(keys)}
    atr=[]; rsi=[]
    for i,r in enumerate(b):
        atr.append(sum(max(q[2]-q[3],abs(q[2]-b[j-1][4]),abs(q[3]-b[j-1][4])) for j,q in enumerate(b[max(1,i-13):i+1],start=max(1,i-13)))/max(1,min(14,i)))
        changes=[c[j]-c[j-1] for j in range(max(1,i-13),i+1)]
        gain=sum(max(0,x) for x in changes); loss=sum(max(0,-x) for x in changes)
        rsi.append(100*gain/(gain+loss) if gain+loss else 50)
    return c,e20,e50,atr,rsi,trends

def test_period(b,ind,rule,start,end,cost=.012):
    c,e20,e50,atr,rsi,trends=ind
    results=[]; i=max(start,65)
    while i<end-2:
        t,o,h,l,px,v=b[i]
        a=atr[i]
        baseline=sum(x[5] for x in b[i-20:i])/20
        trend=trends.get((t+300)//900-1,False) and e20[i]>e50[i] and px>e50[i]
        ceiling=max(x[2] for x in b[i-20:i])
        # Each rule uses only data available at the signal close.
        hit=False
        if a>0 and baseline>0 and .008<=a/px<=.065:
            if rule=="trend_rider":
                hit=trend and l<=e20[i]*1.01 and c[i-1]<=e20[i-1]*1.01 and px>e20[i] and px>o and v>=baseline
            elif rule=="breakout_retest":
                # Locate an earlier breakout, then require a return to its old ceiling.
                for k in range(i-5,i):
                    level=max(x[2] for x in b[k-20:k])
                    if c[k]>level*1.003 and b[k][5]>=1.3*sum(x[5] for x in b[k-20:k])/20 and l<=level*1.015 and l>=level*.97 and px>level and px>o and trend:
                        hit=True;break
            elif rule=="volatility_squeeze":
                earlier=sum(atr[i-30:i-10])/20
                recent=sum(atr[i-10:i])/10
                hit=trend and earlier>0 and recent<.75*earlier and px>ceiling and v>=1.5*baseline
            elif rule=="rsi_reversion":
                sideways=abs(e20[i]/e50[i]-1)<.025
                hit=sideways and rsi[i-1]<30<=rsi[i] and px>o and v>=baseline
        if not hit:
            i+=1;continue
        j=i+1
        entry=b[j][1]
        risk=max(1.5*a,.025*entry)
        if risk>entry*.09 or abs(entry/px-1)>.03:
            i+=1;continue
        stop=entry-risk
        target=entry+max(2.5*risk,.07*entry)
        exit_px=None; reason="timeout"; peak=entry
        last=min(j+24,end-1)
        for k in range(j,last+1):
            _,op,hi,lo,cl,_=b[k]
            # Conservative intrabar ordering, gap losses use open, no perfect exits.
            if op<=stop or lo<=stop:
                exit_px=min(op,stop);reason="stop";break
            if op>=target or hi>=target:
                exit_px=target;reason="target";break
            peak=max(peak,hi)
            # Update trailing stop only for NEXT candle.
            if peak>=entry+1.5*risk:
                stop=max(stop,entry*(1+cost)/(1-cost)+.08/(15*(1-cost))*entry,peak-2*a)
        if exit_px is None:
            k=last;exit_px=b[k][4]
        pnl=15*(exit_px/entry)*(1-cost)-15*(1+cost)-.08
        results.append(pnl)
        i=k+1
    return results

def metrics(values):
    gain=sum(x for x in values if x>0);loss=-sum(x for x in values if x<0)
    equity=200.;peak=equity;dd=0.
    for x in values:
        equity+=x;peak=max(peak,equity);dd=max(dd,(peak-equity)/peak)
    return dict(trades=len(values),net=round(sum(values),4),wins=sum(x>0 for x in values),
                gross_profit=round(gain,4),gross_loss=round(loss,4),
                pf=round(gain/loss,3) if loss else None,max_drawdown=round(dd,4))

def research_state():
    if not RESEARCH_DB.exists():
        return {"mode":"HISTORICAL_ONLY","results":[],"pools":0,"tested":0}
    with sqlite3.connect(RESEARCH_DB) as d:
        rows=d.execute("SELECT pool,name,state,result,attempts FROM cohort ORDER BY pool").fetchall()
    results=[]
    for rule in RESEARCH_RULES:
        tests=[json.loads(r[3])[rule] for r in rows if r[2]=="DONE" and r[3]]
        def combine(key):
            m=[a[key] for a in tests]
            g=sum(a["gross_profit"] for a in m);l=sum(a["gross_loss"] for a in m)
            return dict(trades=sum(a["trades"] for a in m),net=round(sum(a["net"] for a in m),4),
                        pf=round(g/l,3) if l else None,positive_pools=sum(a["net"]>0 for a in m),
                        max_pool_drawdown=max((a["max_drawdown"] for a in m),default=0))
        train=combine("train");test=combine("test");stress=combine("stress")
        results.append(dict(strategy=rule,train=train,test=test,stress=stress,eligible_for_review=(
            len(tests)>=5 and test["trades"]>=50 and test["net"]>0 and test["pf"] is not None and test["pf"]>=1.5
            and test["positive_pools"]>=3 and test["max_pool_drawdown"]<=.10 and stress["net"]>0)))
    return dict(mode="HISTORICAL_ONLY",pools=len(rows),tested=sum(r[2]=="DONE" for r in rows),
                errors=[dict(pool=r[1],state=r[2],attempts=r[4]) for r in rows if r[2] not in ("DONE","WAITING")],
                results=results,limitations="Fixed current-pool cohort; historical survivorship bias; 5m OHLCV; modeled costs; no live quotes or orders.")

def research_tick(db,ts):
    with sqlite3.connect(RESEARCH_DB,timeout=20) as d:
        d.execute("CREATE TABLE IF NOT EXISTS cohort(pool TEXT PRIMARY KEY,name TEXT,state TEXT,result TEXT,attempts INTEGER DEFAULT 0)")
        d.execute("CREATE TABLE IF NOT EXISTS candles(pool TEXT,t INTEGER,o REAL,h REAL,l REAL,c REAL,v REAL,PRIMARY KEY(pool,t))")
        if not d.execute("SELECT 1 FROM cohort LIMIT 1").fetchone():
            candidates=db.execute("""SELECT pool,MAX(name) AS name,MAX(volume24) AS v FROM prices
                WHERE ts>=? AND liquidity>=100000 AND volume24>=250000 GROUP BY pool
                ORDER BY v DESC,pool LIMIT 8""",(ts-1800,)).fetchall()
            d.executemany("INSERT OR IGNORE INTO cohort(pool,name,state) VALUES(?,?,'WAITING')",[(r["pool"],r["name"]) for r in candidates])
        row=d.execute("SELECT pool,name FROM cohort WHERE state!='DONE' AND attempts<3 ORDER BY attempts,pool LIMIT 1").fetchone()
        if not row:return False
        d.execute("UPDATE cohort SET attempts=attempts+1 WHERE pool=?",(row[0],))
    try:
        raw=get_json("pools/"+row[0]+"/ohlcv/minute?aggregate=5&limit=1000&currency=usd&token=base",candle=True)
        b=clean_candles(raw,ts)
        if len(b)<240:raise ValueError("Insufficient contiguous candles: "+str(len(b)))
        split=int(len(b)*.60); ind=indicators(b)
        results={rule:dict(train=metrics(test_period(b,ind,rule,65,split)),
                           test=metrics(test_period(b,ind,rule,split,len(b))),
                           stress=metrics(test_period(b,ind,rule,split,len(b),.02))) for rule in RESEARCH_RULES}
        with sqlite3.connect(RESEARCH_DB,timeout=20) as d:
            d.executemany("INSERT OR IGNORE INTO candles VALUES(?,?,?,?,?,?,?)",[(row[0],*r) for r in b])
            d.execute("UPDATE cohort SET state='DONE',result=? WHERE pool=?",(json.dumps(results),row[0]))
        print(json.dumps({"v8_pool":row[1],"candles":len(b),"results":results}),flush=True)
    except RateLimited:
        with sqlite3.connect(RESEARCH_DB) as d:
            d.execute("UPDATE cohort SET attempts=attempts-1,state='RATE_LIMITED' WHERE pool=?",(row[0],))
        raise
    except (HTTPError,URLError,TimeoutError,ValueError,OSError) as exc:
        with sqlite3.connect(RESEARCH_DB) as d:
            d.execute("UPDATE cohort SET state=? WHERE pool=?",(str(exc)[:120],row[0]))
        print("V8 research: "+str(exc)[:120],flush=True)
    return True

def main():
    DB.parent.mkdir(parents=True, exist_ok=True)
    global _research_slot
    ts = now()
    if time.monotonic() < _next_request:
        # The previous 429 status already contains its next retry time.
        return
    db = connect()
    try:
        _research_slot+=1
        # Initial research slot, then every 10th eligible tick; no extra requests.
        if _research_slot==1 or _research_slot%10==0:
            try:
                used=research_tick(db,ts)
            except RateLimited as exc:
                preserve_status(ts,"RATE_LIMITED",str(exc))
                used=True
            if used:
                try: summary=json.loads(STATUS.read_text(encoding="utf-8"))
                except (OSError,ValueError): summary={"mode":"PAPER","wallet_connected":False,"updated_at":None,"strategies":[]}
                summary["research_v8"]=research_state()
                write_status(summary)
                return
        market = get_market(db)
        if not parse_pools(market,ts):
            preserve_status(ts,"NO_DATA","No eligible fresh market observations")
            return
        pools, messages = run_tick(db, market, ts)
        summary = publish(db, ts, pools, messages)
        summary["strategies"] = experiment_tick(market, ts)
        summary["strategies"].append(range_tick(market, ts))
        summary["version"] = "paper-7"
        summary["research_v8"]=research_state()
        summary["last_attempt_at"]=summary["updated_at"]
        summary["retry_at"]=None
        write_status(summary)
        print(json.dumps({"experiments": [{"strategy":a["strategy"],"signals":a["signals"],"positions":len(a["positions"]),"trades":a["trade_count"]} for a in summary["strategies"]]}),flush=True)
        print(json.dumps({"status": "OK", "observed": len(pools),
                          "open": len(summary["positions"]), "closed": len(summary["closed_trades"]),
                          "equity": summary["equity_estimate_eur"], "messages": messages, "diagnostics":summary["diagnostics"]}))
    except RateLimited as exc:
        preserve_status(ts,"RATE_LIMITED",str(exc))
    except (HTTPError, URLError, TimeoutError, ValueError, OSError) as exc:
        preserve_status(ts,"DEGRADED",f"{type(exc).__name__}: {str(exc)[:140]}")
    finally:
        db.close()


# V9: daily, long-only spot research. No exchange keys or orders.
# Frozen hypotheses and fixed evaluation dates. V7/V8 databases retained.
import statistics
import urllib.parse
import io
import csv
import zipfile

QDB=DB.parent/"quant_v9.sqlite3"
QSTART=dt.date(2021,6,1)
QEND=dt.date(2026,12,1) # exclusive; completed days only
QSYMS=tuple(x+"USDT" for x in ("BTC","ETH","SOL","BNB","XRP","ADA","DOGE","LTC","LINK","DOT","AVAX","BCH"))
QRULES=("relative_strength","dual_momentum","risk_adjusted","btc_hold","equal_weight","cash")
QPERIODS=(("development",dt.date(2022,1,1),dt.date(2025,1,1)),
          ("validation",dt.date(2025,1,1),dt.date(2026,1,1)),
          ("holdout",dt.date(2026,1,1),QEND))
QARCHIVE=DB.parent/"v7_v8_final_status.json"
_qwait=0.0

def daynum(d): return (d-dt.date(1970,1,1)).days

def qconnect():
    d=sqlite3.connect(QDB,timeout=20)
    d.row_factory=sqlite3.Row
    d.executescript("""
    CREATE TABLE IF NOT EXISTS qbars(sym TEXT,day INTEGER,o REAL,c REAL,qv REAL,PRIMARY KEY(sym,day));
    CREATE TABLE IF NOT EXISTS qjobs(sym TEXT PRIMARY KEY,cursor INTEGER,source TEXT DEFAULT 'api',attempts INTEGER DEFAULT 0,error TEXT);
    CREATE TABLE IF NOT EXISTS qmeta(k TEXT PRIMARY KEY,v TEXT);
    """)
    d.executemany("INSERT OR IGNORE INTO qjobs(sym,cursor) VALUES(?,?)",[(s,daynum(QSTART)) for s in QSYMS])
    return d

def qrequest(url):
    global _qwait
    req=urllib.request.Request(url,headers={"User-Agent":"SolanaEdgeResearch/9.0"})
    try:
        with urllib.request.urlopen(req,timeout=15) as r:
            return r.read(8_000_000)
    except HTTPError as e:
        if e.code in (429,418):
            delay=120
            try: delay=max(delay,int(e.headers.get("Retry-After","120")))
            except (ValueError,TypeError):pass
            _qwait=time.monotonic()+delay
        raise

def qparse(sym,rows,lower,upper):
    out={}
    for x in rows:
        try:
            t=int(x[0])
            if t>100_000_000_000_000:t//=1000
            day=t//86400000
            op,hi,lo,cl,qv=map(float,(x[1],x[2],x[3],x[4],x[7]))
            if t%86400000 or not lower<=day<upper:continue
            if not all(math.isfinite(z) for z in (op,hi,lo,cl,qv)) or min(op,hi,lo,cl)<=0 or qv<0 or hi<max(op,cl,lo) or lo>min(op,cl,hi):continue
            out[day]=(sym,day,op,cl,qv)
        except (TypeError,ValueError,IndexError,OverflowError):continue
    return list(out.values())

def qingest(d):
    global _qwait
    if time.monotonic()<_qwait:return
    end=daynum(QEND)
    job=d.execute("SELECT * FROM qjobs WHERE cursor<? AND attempts<3 ORDER BY CASE WHEN source='api' THEN 0 ELSE 1 END,cursor,sym LIMIT 1",(end,)).fetchone()
    if not job:return
    sym,cur,source=job["sym"],job["cursor"],job["source"]
    try:
        if source=="api":
            upper=min(cur+1000,end)
            params=urllib.parse.urlencode(dict(symbol=sym,interval="1d",startTime=cur*86400000,endTime=upper*86400000-1,limit=1000))
            try:
                raw=json.loads(qrequest("https://data-api.binance.vision/api/v3/klines?"+params))
                if not isinstance(raw,list):raise ValueError("Invalid kline response")
            except HTTPError as e:
                if e.code not in (403,451):raise
                # Public official static archives, not another trading endpoint.
                d.execute("UPDATE qjobs SET source='archive',attempts=0,error=? WHERE sym=?",("Market API unavailable: HTTP "+str(e.code),sym))
                d.commit();return
            data=qparse(sym,raw,cur,upper)
            if not data:raise ValueError("Empty historical range")
            nxt=upper
        else:
            date=dt.date(1970,1,1)+dt.timedelta(days=cur)
            nxtdate=dt.date(date.year+(date.month==12),1 if date.month==12 else date.month+1,1)
            nxt=min(daynum(nxtdate),end)
            month=date.strftime("%Y-%m")
            url="https://data.binance.vision/data/spot/monthly/klines/"+sym+"/1d/"+sym+"-1d-"+month+".zip"
            try:
                raw=qrequest(url)
            except HTTPError as e:
                if e.code==404 and nxtdate>dt.datetime.now(dt.timezone.utc).date():
                    raise ValueError("Monthly archive not yet published")
                raise
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                file=next(n for n in z.namelist() if n.endswith(".csv"))
                data=qparse(sym,csv.reader(io.StringIO(z.read(file).decode("utf-8-sig"))),cur,nxt)
            if not data:raise ValueError("Empty archive")
        d.executemany("INSERT OR IGNORE INTO qbars VALUES(?,?,?,?,?)",data)
        d.execute("UPDATE qjobs SET cursor=?,attempts=0,error=NULL WHERE sym=?",(nxt,sym))
        d.commit()
        print(json.dumps({"v9_ingest":sym,"rows":len(data),"source":source,"cursor":nxt}),flush=True)
    except (HTTPError,URLError,TimeoutError,ValueError,OSError,zipfile.BadZipFile,StopIteration) as e:
        if isinstance(e,HTTPError) and e.code in (429,418):
            d.execute("UPDATE qjobs SET error=? WHERE sym=?",("Rate limit; waiting",sym))
        else:
            d.execute("UPDATE qjobs SET attempts=attempts+1,error=? WHERE sym=?",(str(e)[:160],sym))
        d.commit()
        print(json.dumps({"v9_error":sym,"error":str(e)[:160]}),flush=True)

def qtest(bars,rule,begin,end,fee):
    # Every daily signal uses closes through yesterday only. Trades at today's
    # open with modeled proportional costs. Weekly ranking, daily risk-off.
    cash=200.; units={}; peak=200.; dd=0.; trades=0; turnover=0.; curve=[]; returns=[]; last=200.; exposure=0
    start=daynum(begin); finish=daynum(end)
    for t in range(start,finish):
        equity=cash+sum(n*bars[s][t][0] for s,n in units.items())
        prev=t-1; btc=bars["BTCUSDT"]
        risk_on=btc[prev][1]>sum(btc[k][1] for k in range(t-200,t))/200
        first=t==start
        monday=(dt.date(1970,1,1)+dt.timedelta(days=t)).weekday()==0
        target=None
        if rule=="cash":target=[]
        elif rule=="btc_hold":
            if first:target=["BTCUSDT"]
        elif rule=="equal_weight":
            if first or monday:target=list(QSYMS)
        elif not risk_on:target=[]
        elif first or monday or not units:
            scores=[]
            br=btc[prev][1]/btc[prev-90][1]-1
            for sym in QSYMS:
                b=bars[sym]; c=b[prev][1]
                # Prior 30-day median traded quote volume; no current-day data.
                if statistics.median(b[k][2] for k in range(t-30,t))<5_000_000:continue
                r90=c/b[prev-90][1]-1; r30=c/b[prev-30][1]-1
                if r90<=0:continue
                if rule=="relative_strength":
                    score=r90
                elif rule=="dual_momentum":
                    if r90<=br or r30<=0 or c<=sum(b[k][1] for k in range(t-100,t))/100:continue
                    score=(r30+r90)/2
                else:
                    vol=statistics.pstdev(math.log(b[k][1]/b[k-1][1]) for k in range(t-30,t))
                    if vol<=0 or r30<=0:continue
                    score=r90/(vol*math.sqrt(90))
                scores.append((score,sym))
            target=[s for _,s in sorted(scores,reverse=True)[:3]]
        if target is not None and (set(target)!=set(units) or first or monday):
            # Reserve enough cash for buys. Sell before buy. No margin.
            wanted={s:equity*(1-fee*2)/len(target) for s in target} if target else {}
            for s,n in list(units.items()):
                px=bars[s][t][0]; value=n*px
                amount=max(0.,value-wanted.get(s,0.))
                if amount>1e-8:
                    cash+=amount*(1-fee);units[s]-=amount/px;turnover+=amount;trades+=1
                if units[s]<1e-12:units.pop(s,None)
            for s,value in wanted.items():
                px=bars[s][t][0]
                buy=min(max(0.,value-units.get(s,0.)*px),cash/(1+fee))
                if buy>1e-8:
                    units[s]=units.get(s,0.)+buy/px;cash-=buy*(1+fee);turnover+=buy;trades+=1
        equity=cash+sum(n*bars[s][t][1] for s,n in units.items())
        # Report liquidation value incl exit costs at final close.
        if t==finish-1:
            eqcost=sum(n*bars[s][t][1]*fee for s,n in units.items())
            turnover+=sum(n*bars[s][t][1] for s,n in units.items())
            trades+=len(units);equity-=eqcost
        peak=max(peak,equity);dd=max(dd,1-equity/peak)
        returns.append(equity/last-1);last=equity
        exposure+=bool(units)
        if (t-start)%7==0 or t==finish-1:curve.append([str(dt.date(1970,1,1)+dt.timedelta(days=t)),round(equity,4)])
    vol=statistics.pstdev(returns) if len(returns)>1 else 0
    return dict(end=round(last,4),return_pct=round((last/200-1)*100,3),max_drawdown_pct=round(dd*100,3),
                sharpe=round(statistics.mean(returns)/vol*math.sqrt(365),3) if vol else None,
                orders=trades,turnover=round(turnover,3),exposure_pct=round(exposure/max(1,len(returns))*100,2),curve=curve)

def qstate(d):
    jobs=[dict(r) for r in d.execute("SELECT * FROM qjobs ORDER BY sym")]
    counts={r[0]:r[1] for r in d.execute("SELECT sym,COUNT(*) FROM qbars GROUP BY sym")}
    expected=daynum(QEND)-daynum(QSTART)
    complete=[s for s in QSYMS if counts.get(s,0)==expected]
    status=dict(mode="HISTORICAL_ONLY",universe=list(QSYMS),complete=len(complete),total=len(QSYMS),bars=sum(counts.values()),expected_bars=expected*len(QSYMS),
                jobs=[dict(symbol=r["sym"],days=counts.get(r["sym"],0),expected=expected,source=r["source"],error=r["error"],attempts=r["attempts"]) for r in jobs],
                results=[],limits="Fixed surviving universe, selection bias; USDT quote, normalized 200 units, not EUR; daily OHLCV, modeled fees, no live trading.")
    if len(complete)!=len(QSYMS):
        status["phase"]="DATA_BLOCKED" if all(r["cursor"]>=daynum(QEND) or r["attempts"]>=3 for r in jobs) else "INGESTING"
        return status
    cached=d.execute("SELECT v FROM qmeta WHERE k='results_v1'").fetchone()
    if cached:
        status["results"]=json.loads(cached[0]);status["phase"]="BACKTEST_COMPLETE";return status
    bars={s:{} for s in QSYMS}
    for r in d.execute("SELECT * FROM qbars ORDER BY day"):
        bars[r["sym"]][r["day"]]=(r["o"],r["c"],r["qv"])
    result=[]
    for rule in QRULES:
        periods={}
        for name,begin,end in QPERIODS:
            periods[name]=qtest(bars,rule,begin,end,.003)
            if name=="holdout":periods["stress"]=qtest(bars,rule,begin,end,.01)
        result.append(dict(strategy=rule,**periods))
    benchmark=next(r for r in result if r["strategy"]=="btc_hold")
    for r in result:
        r["eligible_for_review"]=r["strategy"] in QRULES[:3] and all(r[p]["return_pct"]>0 for p in ("validation","holdout","stress")) and r["holdout"]["max_drawdown_pct"]<=25 and r["holdout"]["sharpe"] is not None and r["holdout"]["sharpe"]>=(benchmark["holdout"]["sharpe"] or 0) and r["holdout"]["orders"]>=20
    d.execute("INSERT OR REPLACE INTO qmeta VALUES('results_v1',?)",(json.dumps(result),));d.commit()
    status["results"]=result;status["phase"]="BACKTEST_COMPLETE"
    print(json.dumps({"v9_complete":True,"results":[{"strategy":r["strategy"],"holdout":r["holdout"]["return_pct"]} for r in result]}),flush=True)
    return status


# V10: spot-derived hypothetical long/short research; no futures execution.
# All historical dates have been seen during V9 and are exploratory, not OOS.
ARULES=("adaptive_long","adaptive_long_short","bear_short","panic_recovery","adaptive_ml")
APERIODS=QPERIODS
BASE_FEE=.003
BASE_SHORT_CARRY=.0003 # assumed daily charge, not observed funding
STRESS_FEE=.01
STRESS_SHORT_CARRY=.001
GROSS_CAP=.60

def afeatures(bars):
    start=daynum(QSTART)+200;end=daynum(QEND)
    features={s:{} for s in QSYMS}
    regimes={}
    for t in range(start,end):
        btc=bars["BTCUSDT"];p=t-1;bc=btc[p][1]
        m50=sum(btc[k][1] for k in range(t-50,t))/50
        m200=sum(btc[k][1] for k in range(t-200,t))/200
        br30=bc/btc[p-30][1]-1
        regime="bull" if bc>m200 and m50>m200 and br30>0 else ("bear" if bc<m200 and m50<m200 and br30<0 else "range")
        regimes[t]=regime
        for sym in QSYMS:
            b=bars[sym];c=b[p][1]
            r7=c/b[p-7][1]-1;r30=c/b[p-30][1]-1;r90=c/b[p-90][1]-1
            vol=statistics.pstdev(math.log(b[k][1]/b[k-1][1]) for k in range(t-30,t))
            ma20=sum(b[k][1] for k in range(t-20,t))/20
            dd=c/max(b[k][1] for k in range(t-30,t))-1
            dayret=c/b[p-1][1]-1
            prevret=b[p-1][1]/b[p-2][1]-1
            qv=statistics.median(b[k][2] for k in range(t-30,t))
            xs=[r7,r30,r90,vol,c/ma20-1,r30-br30,dd,dayret,br30]
            features[sym][t]=dict(x=xs,r7=r7,r30=r30,r90=r90,vol=vol,dd=dd,dayret=dayret,prevret=prevret,liquid=qv>=5e6)
    return features,regimes

def amodel(bars,features,t):
    # Rolling past-only logistic model; labels mature before decision date.
    rows=[]
    for k in range(max(daynum(QSTART)+200,t-365),t-5,3):
        for sym in QSYMS:
            f=features[sym].get(k)
            if not f or not f["liquid"]:continue
            move=bars[sym][k+5][0]/bars[sym][k][0]-1
            rows.append((f["x"],float(move>.006)))
    if len(rows)<150:return None
    n=len(rows[0][0])
    means=[statistics.mean(x[j] for x,y in rows) for j in range(n)]
    scales=[max(1e-6,statistics.pstdev(x[j] for x,y in rows)) for j in range(n)]
    data=[([1.]+[max(-5.,min(5.,(x[j]-means[j])/scales[j])) for j in range(n)],y) for x,y in rows]
    w=[0.]*(n+1)
    for _ in range(50):
        grad=[0.]*(n+1)
        for x,y in data:
            pred=1/(1+math.exp(-max(-30.,min(30.,sum(a*b for a,b in zip(w,x))))))
            for j in range(n+1):grad[j]+=(pred-y)*x[j]
        for j in range(n+1):w[j]-=.15*(grad[j]/len(data)+(.02*w[j] if j else 0))
    return means,scales,w

def aprob(model,x):
    if model is None:return None
    means,scales,w=model
    z=[1.]+[max(-5.,min(5.,(a-b)/c)) for a,b,c in zip(x,means,scales)]
    return 1/(1+math.exp(-max(-30.,min(30.,sum(a*b for a,b in zip(w,z))))))

def aprepare(bars):
    fs,regimes=afeatures(bars)
    # Cache model by calendar quarter. Fit only before the first day of quarter.
    models={};probs={}
    for t in sorted(regimes):
        date=dt.date(1970,1,1)+dt.timedelta(days=t)
        key=(date.year,(date.month-1)//3)
        if key not in models:
            models[key]=amodel(bars,fs,t)
        probs[t]={s:aprob(models[key],fs[s][t]["x"]) for s in QSYMS}
    return fs,regimes,probs

def atarget(fs,regimes,probs,t,rule):
    regime=regimes[t]
    if rule=="panic_recovery":
        if regime=="bear":return {}
        cand=[(f["dayret"],s) for s in QSYMS for f in [fs[s][t]] if f["liquid"] and f["dd"]<=-.18 and f["r7"]<=-.08 and f["prevret"]<0 and f["dayret"]>=.025]
        chosen=[s for _,s in sorted(cand,reverse=True)[:3]]
        return {s:.30/len(chosen) for s in chosen} if chosen else {}
    if regime=="range" or (regime=="bear" and rule=="adaptive_long") or (regime=="bull" and rule=="bear_short"):
        return {}
    sign=1 if regime=="bull" else -1
    cand=[]
    for s in QSYMS:
        f=fs[s][t]
        if not f["liquid"] or f["vol"]<=0 or sign*f["r30"]<=0 or sign*f["r90"]<=0:continue
        if rule=="adaptive_ml":
            p=probs[t][s]
            if p is None or (sign>0 and p<.55) or (sign<0 and p>.40):continue
        cand.append((sign*f["r90"]/(f["vol"]*math.sqrt(90)),s))
    chosen=[s for _,s in sorted(cand,reverse=True)[:3]]
    return {s:sign*GROSS_CAP/len(chosen) for s in chosen} if chosen else {}

def atest(bars,prepared,rule,begin,end,fee,carry):
    fs,regimes,probs=prepared
    start=daynum(begin);finish=daynum(end)
    cash=200.;units={};peak=200.;last=200.;dd=0.;orders=0;turnover=0.;fees=0.;fund=0.;rets=[];curve=[]
    longdays=shortdays=flatdays=0;prevreg=None;panic_until=-1;ruined=False
    for t in range(start,finish):
        equity=cash+sum(n*bars[s][t][0] for s,n in units.items())
        if equity<=0:
            ruined=True;last=0.;dd=1.;curve.append([str(dt.date(1970,1,1)+dt.timedelta(days=t)),0]);break
        regime=regimes[t]
        monday=(t+3)%7==0
        gross=sum(abs(n)*bars[s][t][0] for s,n in units.items())
        target=None
        if rule=="panic_recovery":
            if units and (t>=panic_until or regime=="bear" or gross>.45*equity):
                target={}
            elif not units:
                target=atarget(fs,regimes,probs,t,rule)
                if target:panic_until=t+5
        elif t==start or monday or prevreg!=regime or gross>.80*equity:
            target=atarget(fs,regimes,probs,t,rule)
        prevreg=regime
        if target is not None:
            # Signed units: proceeds from shorts remain collateral; gross target
            # never exceeds 60% equity. Explicit modeled fees on all changes.
            wanted={s:w*equity/bars[s][t][0] for s,w in target.items()}
            for s in sorted(set(units)|set(wanted)):
                old=units.get(s,0.);new=wanted.get(s,0.);delta=new-old
                value=delta*bars[s][t][0]
                if abs(value)>1e-8:
                    cash-=value+abs(value)*fee;fees+=abs(value)*fee;turnover+=abs(value);orders+=1
                if abs(new)>1e-12:units[s]=new
                else:units.pop(s,None)
        charge=sum(-n*bars[s][t][0]*carry for s,n in units.items() if n<0)
        cash-=charge;fund+=charge
        equity=cash+sum(n*bars[s][t][1] for s,n in units.items())
        if t==finish-1:
            val=sum(abs(n)*bars[s][t][1] for s,n in units.items())
            equity-=val*fee;fees+=val*fee;turnover+=val;orders+=len(units)
        equity=max(0.,equity)
        if equity==0:ruined=True
        peak=max(peak,equity);dd=max(dd,1-equity/peak)
        rets.append(equity/last-1);last=equity
        longdays+=any(n>0 for n in units.values());shortdays+=any(n<0 for n in units.values());flatdays+=not units
        if (t-start)%7==0 or t==finish-1 or ruined:curve.append([str(dt.date(1970,1,1)+dt.timedelta(days=t)),round(equity,4)])
        if ruined:break
    vol=statistics.pstdev(rets) if len(rets)>1 else 0
    return dict(end=round(last,4),return_pct=round((last/200-1)*100,3),max_drawdown_pct=round(dd*100,3),orders=orders,
                sharpe=round(statistics.mean(rets)/vol*math.sqrt(365),3) if vol else None,long_days=longdays,short_days=shortdays,cash_days=flatdays,
                fees=round(fees,4),short_carry=round(fund,4),ruined=ruined,curve=curve)

def adaptive_state(d,q):
    if q["phase"]!="BACKTEST_COMPLETE":return {"phase":"WAITING_FOR_V9","results":[]}
    cache=d.execute("SELECT v FROM qmeta WHERE k='adaptive_v10_v1'").fetchone()
    if cache:return json.loads(cache[0])
    bars={s:{} for s in QSYMS}
    for r in d.execute("SELECT * FROM qbars ORDER BY day"):
        bars[r["sym"]][r["day"]]=(r["o"],r["c"],r["qv"])
    prepared=aprepare(bars)
    results=[]
    for rule in ARULES:
        periods={name:atest(bars,prepared,rule,begin,end,BASE_FEE,BASE_SHORT_CARRY) for name,begin,end in APERIODS}
        periods["stress"]=atest(bars,prepared,rule,APERIODS[-1][1],APERIODS[-1][2],STRESS_FEE,STRESS_SHORT_CARRY)
        results.append(dict(strategy=rule,**periods,eligible_for_live=False))
    fs,regimes,probs=prepared
    status=dict(phase="BACKTEST_COMPLETE",results=results,mode="HYPOTHETICAL_SHORT_RESEARCH",gross_cap=GROSS_CAP,
                last_regime=regimes[max(regimes)],regime_date=str(dt.date(1970,1,1)+dt.timedelta(days=max(regimes))),
                limitations="Spot price proxy for shorts, no observed funding, borrow, mark price or liquidation data. Reused historical periods are exploratory only. Daily close drawdown excludes intraday risk. No live orders.")
    d.execute("INSERT OR REPLACE INTO qmeta VALUES('adaptive_v10_v1',?)",(json.dumps(status),));d.commit()
    print(json.dumps({"v10_complete":True,"results":[{"strategy":r["strategy"],"historical_2026":r["holdout"]["return_pct"]} for r in results]}),flush=True)
    return status


# V11 Statistical Edge Lab: predeclared research, no orders or live keys.
import random
import itertools
EDGE_MODELS=("residual_drift","residual_reversal","ridge_residual")
EDGE_FEATURES=("residual_1d","residual_7d","residual_30d","residual_90d","idio_vol","volume_shock","residual_acceleration","beta")
EDGE_SYMBOLS=tuple(s for s in QSYMS if s!="BTCUSDT")
EDGE_START=daynum(dt.date(2023,1,1))
EDGE_FROZEN=daynum(dt.date(2026,12,2))
EDGE_GROSS=.5
EDGE_FEE=.003
EDGE_CARRY=.0003

def edge_z(xs):
    m=statistics.mean(xs);sd=statistics.pstdev(xs)
    return [max(-3.,min(3.,(x-m)/sd)) if sd>1e-10 else 0. for x in xs]

def edge_frame(b,t):
    # At Sunday 00 UTC, Saturday is the most recent completed day.
    # A Monday open is deliberately one day after the decision.
    p=t-2
    if any(any(k not in b[s] for k in range(p-91,p+1)) for s in QSYMS):return {}
    market=[math.log(b["BTCUSDT"][k][1]/b["BTCUSDT"][k-1][1]) for k in range(p-89,p+1)]
    m=statistics.mean(market);var=sum((v-m)**2 for v in market)
    if var<1e-12:return {}
    raw={}
    for s in EDGE_SYMBOLS:
        if statistics.median(b[s][k][2] for k in range(p-29,p+1))<5e6:continue
        r=[math.log(b[s][k][1]/b[s][k-1][1]) for k in range(p-89,p+1)]
        avg=statistics.mean(r)
        beta=sum((x-avg)*(y-m) for x,y in zip(r,market))/var
        if not .25<=beta<=3:continue
        resid=[x-beta*y for x,y in zip(r,market)]
        vol=statistics.pstdev(resid)
        if vol<1e-6:continue
        v=statistics.mean(b[s][k][2] for k in range(p-6,p+1))
        base=statistics.mean(b[s][k][2] for k in range(p-29,p-6))
        if base<=0:continue
        raw[s]=dict(beta=beta,features=[resid[-1]/vol,sum(resid[-7:])/(vol*math.sqrt(7)),sum(resid[-30:])/(vol*math.sqrt(30)),sum(resid)/(vol*math.sqrt(90)),vol,math.log(max(v/base,1e-8)),(sum(resid[-7:])/7-sum(resid[-30:])/30)/vol,beta])
    if len(raw)<6:return {}
    syms=sorted(raw); columns=[edge_z([raw[s]["features"][j] for s in syms]) for j in range(len(EDGE_FEATURES))]
    for i,s in enumerate(syms):raw[s]["z"]=[col[i] for col in columns]
    return raw

def edge_label(b,s,t,beta):
    if any(t not in b[x] or t+7 not in b[x] for x in (s,"BTCUSDT")):return None
    return (b[s][t+7][0]/b[s][t][0]-1)-beta*(b["BTCUSDT"][t+7][0]/b["BTCUSDT"][t][0]-1)

def edge_solve(a,y):
    # Small ridge normal equation solved by partial-pivot Gauss-Jordan.
    n=len(y);mat=[list(row)+[value] for row,value in zip(a,y)]
    for j in range(n):
        k=max(range(j,n),key=lambda k:abs(mat[k][j]))
        if abs(mat[k][j])<1e-12:return [0.]*n
        mat[j],mat[k]=mat[k],mat[j]
        p=mat[j][j];mat[j]=[v/p for v in mat[j]]
        for k in range(n):
            if k!=j:
                p=mat[k][j];mat[k]=[x-p*z for x,z in zip(mat[k],mat[j])]
    return [row[-1] for row in mat]

def edge_fit(b,frames,t):
    # Past-only labels, nonoverlapping weeks, embargo until Sunday decision.
    n=len(EDGE_FEATURES);xx=[[0.]*n for _ in range(n)];xy=[0.]*n;count=0;weeks=0
    for k in sorted(frames):
        if k<t-730 or k+7>t-1:continue
        rows=[(v["z"],edge_label(b,s,k,v["beta"])) for s,v in frames[k].items()]
        rows=[(x,y) for x,y in rows if y is not None]
        if len(rows)<6:continue
        mean=statistics.mean(y for x,y in rows);weeks+=1
        for x,y in rows:
            y=max(-.3,min(.3,y-mean));count+=1
            for i in range(n):
                xy[i]+=x[i]*y
                for j in range(n):xx[i][j]+=x[i]*x[j]
    if weeks<26:return None
    for j in range(n):xx[j][j]+=.25*count
    return edge_solve(xx,xy)

def edge_scores(frame,w,model):
    if model=="ridge_residual" and w is None:return {}
    return {s:(.6*v["z"][2]+.4*v["z"][1] if model=="residual_drift" else -(.7*v["z"][0]+.3*v["z"][1]) if model=="residual_reversal" else sum(a*b for a,b in zip(w,v["z"]))) for s,v in frame.items()}

def edge_pair(frame,l,s):
    # Equal opposing estimated market-beta exposures; gross 50%, no leverage.
    bl,bs=frame[l]["beta"],frame[s]["beta"]
    return {l:EDGE_GROSS*bs/(bl+bs),s:-EDGE_GROSS*bl/(bl+bs)}

def edge_pick(frame,score):
    if len(score)<6:return {}
    ranked=sorted(score,key=lambda s:(score[s],s))
    return edge_pair(frame,ranked[-1],ranked[0])

def edge_pay(b,t,weights,fee,carry):
    pnl=0.
    for s,w in weights.items():
        ratio=b[s][t+7][0]/b[s][t][0]
        pnl+=w*(ratio-1)-abs(w)*fee*(1+ratio)
        if w<0:pnl-=abs(w)*7*carry # hypothetical constant financing charge
    return pnl

def edge_corr(x,y):
    if len(x)<3:return None
    a=statistics.mean(x);b=statistics.mean(y);den=math.sqrt(sum((z-a)**2 for z in x)*sum((z-b)**2 for z in y))
    return sum((u-a)*(v-b) for u,v in zip(x,y))/den if den>1e-12 else None

def edge_metrics(rows):
    if not rows:return dict(weeks=0,net_pct=None,benchmark_pct=None,mean_edge_bp=None,ci_low_bp=None,ci_high_bp=None,drawdown_pct=None,win_pct=None,stress_pct=None,positive_weeks=0)
    eq=base=stress=1.;peak=1.;dd=0.
    diffs=[]
    for r in rows:
        eq*=max(0.,1+r["net"]);base*=max(0.,1+r["random"]);stress*=max(0.,1+r["stress"])
        peak=max(peak,eq);dd=max(dd,1-eq/peak);diffs.append(r["net"]-r["random"])
    # Circular block bootstrap, 4-week blocks, familywise 98.33% intervals
    # for three declared models. Exploratory, not proof after prior searches.
    rng=random.Random(11073);n=len(diffs);samples=[]
    for _ in range(1200):
        v=[]
        while len(v)<n:
            j=rng.randrange(n);v.extend(diffs[(j+k)%n] for k in range(4))
        samples.append(statistics.mean(v[:n])*10000)
    samples.sort();lo=samples[int(.05/6*len(samples))];hi=samples[min(len(samples)-1,int((1-.05/6)*len(samples)))]
    return dict(weeks=n,net_pct=round((eq-1)*100,3),benchmark_pct=round((base-1)*100,3),mean_edge_bp=round(statistics.mean(diffs)*10000,2),ci_low_bp=round(lo,2),ci_high_bp=round(hi,2),drawdown_pct=round(dd*100,3),win_pct=round(100*sum(r["net"]>0 for r in rows)/n,2),stress_pct=round((stress-1)*100,3),positive_weeks=sum(r["net"]>0 for r in rows))

def edge_historical(b):
    begin=daynum(QSTART)+100;end=daynum(QEND)-7
    frames={t:edge_frame(b,t) for t in range(begin,end) if (t+3)%7==0}
    history={m:[] for m in EDGE_MODELS};ics={m:[] for m in EDGE_MODELS}
    for t,frame in frames.items():
        if t<EDGE_START or len(frame)<6:continue
        w=edge_fit(b,frames,t)
        # Exact mean of all ordered random eligible pairs; matched exposure,
        # dates, fees and beta weighting. Not an investable benchmark curve.
        benchmark=statistics.mean(edge_pay(b,t,edge_pair(frame,l,s),EDGE_FEE,EDGE_CARRY) for l,s in itertools.permutations(sorted(frame),2))
        for model in EDGE_MODELS:
            scores=edge_scores(frame,w,model)
            pair=edge_pick(frame,scores)
            if not pair:continue
            ic=edge_corr([scores[s] for s in sorted(scores)],[edge_label(b,s,t,frame[s]["beta"]) for s in sorted(scores)])
            if ic is not None:ics[model].append(ic)
            history[model].append(dict(day=t,net=edge_pay(b,t,pair,EDGE_FEE,EDGE_CARRY),random=benchmark,stress=edge_pay(b,t,pair,.01,.001)))
    results=[]
    for model,rows in history.items():
        years={str(y):edge_metrics([r for r in rows if dt.date(y,1,1)<=dt.date(1970,1,1)+dt.timedelta(days=r["day"])<dt.date(y+1,1,1)]) for y in range(2023,2027)}
        results.append(dict(strategy=model,overall=edge_metrics(rows),years=years,mean_ic=round(statistics.mean(ics[model]),4) if ics[model] else None,eligible_for_live=False))
    return results

def edge_forward(d,b):
    # Persistent prospectively logged forecasts, NEVER backfill a missed issue.
    # The first eligible date is 2026-12-07. Actual later open prices are proxies.
    d.executescript("""
    CREATE TABLE IF NOT EXISTS edge_bars(sym TEXT,day INTEGER,o REAL,c REAL,qv REAL,PRIMARY KEY(sym,day));
    CREATE TABLE IF NOT EXISTS edge_predictions(day INTEGER,model TEXT,issued TEXT,weights TEXT,universe TEXT,outcome TEXT,PRIMARY KEY(day,model));
    CREATE TABLE IF NOT EXISTS edge_jobs(sym TEXT PRIMARY KEY,attempt INTEGER,error TEXT);
    """)
    today=daynum(dt.datetime.now(dt.timezone.utc).date())
    cutoff=today
    for r in d.execute("SELECT * FROM edge_bars"):
        b[r["sym"]][r["day"]]=(r["o"],r["c"],r["qv"])
    # At most one request per worker tick, refresh only missing completed days.
    for s in QSYMS:
        first=max(daynum(QEND),max(b[s])+1)
        if first>=cutoff or time.monotonic()<_qwait:continue
        job=d.execute("SELECT attempt FROM edge_jobs WHERE sym=?",(s,)).fetchone()
        if job and job[0] and time.time()-job[0]<300:continue
        d.execute("INSERT OR REPLACE INTO edge_jobs VALUES(?,?,NULL)",(s,int(time.time())))
        try:
            upper=min(first+1000,cutoff)
            query=urllib.parse.urlencode(dict(symbol=s,interval="1d",startTime=first*86400000,endTime=upper*86400000-1,limit=1000))
            data=qparse(s,json.loads(qrequest("https://data-api.binance.vision/api/v3/klines?"+query)),first,upper)
            if len(data)!=upper-first:raise ValueError("Incomplete new candles")
            d.executemany("INSERT OR IGNORE INTO edge_bars VALUES(?,?,?,?,?)",data)
            for sym,k,o,c,qv in data:b[sym][k]=(o,c,qv)
        except (HTTPError,URLError,TimeoutError,ValueError,OSError) as exc:
            d.execute("UPDATE edge_jobs SET error=? WHERE sym=?",(str(exc)[:120],s))
        d.commit();break
    # Sunday-only issuance for next Monday. No forecast after entry time.
    nextday=today+1
    if today>=EDGE_FROZEN and (nextday+3)%7==0:
        frame=edge_frame(b,nextday)
        if frame:
            frames={t:edge_frame(b,t) for t in range(nextday-735,nextday,7)}
            w=edge_fit(b,frames,nextday)
            issued=dt.datetime.now(dt.timezone.utc).isoformat()
            if daynum(dt.datetime.now(dt.timezone.utc).date())==today:
                for m in EDGE_MODELS:
                    pair=edge_pick(frame,edge_scores(frame,w,m))
                    if pair:d.execute("INSERT OR IGNORE INTO edge_predictions VALUES(?,?,?,?,?,NULL)",(nextday,m,issued,json.dumps(pair),json.dumps({s:{"beta":v["beta"]} for s,v in frame.items()})))
    for r in d.execute("SELECT * FROM edge_predictions WHERE outcome IS NULL").fetchall():
        t=r["day"];frame=json.loads(r["universe"]);pair=json.loads(r["weights"])
        if t+7>=today or not all(t in b[s] and t+7 in b[s] for s in frame):continue
        outcome=dict(day=t,net=edge_pay(b,t,pair,EDGE_FEE,EDGE_CARRY),random=statistics.mean(edge_pay(b,t,edge_pair(frame,l,s),EDGE_FEE,EDGE_CARRY) for l,s in itertools.permutations(sorted(frame),2)),stress=edge_pay(b,t,pair,.01,.001))
        d.execute("UPDATE edge_predictions SET outcome=? WHERE day=? AND model=?",(json.dumps(outcome),t,r["model"]))
    d.commit()
    entries=[dict(day=str(dt.date(1970,1,1)+dt.timedelta(days=r["day"])),model=r["model"],issued=r["issued"],weights=json.loads(r["weights"]),outcome=json.loads(r["outcome"]) if r["outcome"] else None) for r in d.execute("SELECT * FROM edge_predictions ORDER BY day DESC,model")]
    return dict(phase="PROSPECTIVE_OBSERVATION",first_possible_entry="2026-12-07",predictions=entries[:24],settled=sum(e["outcome"] is not None for e in entries),results=[dict(strategy=m,**edge_metrics([e["outcome"] for e in entries if e["model"]==m and e["outcome"]][::-1])) for m in EDGE_MODELS],errors=[dict(r) for r in d.execute("SELECT sym,error FROM edge_jobs WHERE error IS NOT NULL")])

def edge_state(d,q):
    if q["phase"]!="BACKTEST_COMPLETE":return {"phase":"WAITING_FOR_DATA","results":[]}
    b={s:{} for s in QSYMS}
    for r in d.execute("SELECT * FROM qbars ORDER BY day"):b[r["sym"]][r["day"]]=(r["o"],r["c"],r["qv"])
    cached=d.execute("SELECT v FROM qmeta WHERE k='edge_v11_fixed_1'").fetchone()
    if cached:results=json.loads(cached[0])
    else:
        results=edge_historical(b)
        d.execute("INSERT INTO qmeta VALUES('edge_v11_fixed_1',?)",(json.dumps(results),));d.commit()
        print(json.dumps({"v11_results":[{"model":r["strategy"],"overall":r["overall"]} for r in results]}),flush=True)
    return dict(phase="BACKTEST_COMPLETE",results=results,forward=edge_forward(d,b),hypotheses=3,gross_exposure=EDGE_GROSS,
                limitations="Exploratory reused history; fixed surviving universe; beta estimates imperfect; hypothetical shorts using spot opens, assumed funding and costs; no intraday liquidation model. Random benchmark mean across pairs; block-bootstrap intervals exploratory. No live orders.")


# V11.1: investigate structural carry with actual historical funding payments
# and perpetual futures candles, not spot-derived hypothetical shorts.
CARRY_SYMS=("BTCUSDT","ETHUSDT","SOLUSDT")
CARRY_START=daynum(dt.date(2024,1,1))*86400000
CARRY_END=daynum(QEND)*86400000
CARRY_LEG=.25

def carry_setup(d):
    d.executescript("""
    CREATE TABLE IF NOT EXISTS carry_funding(sym TEXT,t INTEGER,rate REAL,mark REAL,PRIMARY KEY(sym,t));
    CREATE TABLE IF NOT EXISTS carry_perp(sym TEXT,day INTEGER,o REAL,h REAL,l REAL,c REAL,PRIMARY KEY(sym,day));
    CREATE TABLE IF NOT EXISTS carry_jobs(sym TEXT,kind TEXT,cursor INTEGER,source TEXT DEFAULT 'api',attempts INTEGER DEFAULT 0,error TEXT,PRIMARY KEY(sym,kind));
    """)
    d.executemany("INSERT OR IGNORE INTO carry_jobs(sym,kind,cursor) VALUES(?,?,?)",[(s,k,CARRY_START) for s in CARRY_SYMS for k in ("funding","perp")])
    d.commit()

def carry_zip(url):
    raw=qrequest(url)
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        name=next(n for n in z.namelist() if n.endswith(".csv"))
        return list(csv.reader(io.StringIO(z.read(name).decode("utf-8-sig"))))

def carry_ingest(d):
    if time.monotonic()<_qwait:return
    job=d.execute("SELECT * FROM carry_jobs WHERE cursor<? AND attempts<3 ORDER BY cursor,kind,sym LIMIT 1",(CARRY_END,)).fetchone()
    if not job:return
    sym,kind,cur,source=job["sym"],job["kind"],job["cursor"],job["source"]
    try:
        if source=="api":
            limit=1000
            upper=min(CARRY_END,cur+(200 if kind=="funding" else 1000)*86400000)
            params=dict(symbol=sym,startTime=cur,endTime=upper-1,limit=limit)
            endpoint="fundingRate" if kind=="funding" else "klines"
            if kind=="perp":params["interval"]="1d"
            try:
                raw=json.loads(qrequest("https://fapi.binance.com/fapi/v1/"+endpoint+"?"+urllib.parse.urlencode(params)))
            except HTTPError as exc:
                if exc.code not in (403,451):raise
                d.execute("UPDATE carry_jobs SET source='archive',attempts=0,error=? WHERE sym=? AND kind=?",("Public API unavailable; using public archives",sym,kind));d.commit();return
            if not isinstance(raw,list) or not raw:raise ValueError("Empty or invalid futures API data")
            nxt=upper
            if len(raw)==limit and kind=="funding":nxt=min(upper,max(int(x["fundingTime"]) for x in raw)+1)
        else:
            date=dt.datetime.fromtimestamp(cur/1000,dt.timezone.utc).date()
            nxtdate=dt.date(date.year+(date.month==12),1 if date.month==12 else date.month+1,1)
            upper=nxt=min(CARRY_END,daynum(nxtdate)*86400000)
            month=date.strftime("%Y-%m")
            root="https://data.binance.vision/data/futures/um/monthly/"
            if kind=="funding":
                raw=carry_zip(root+"fundingRate/"+sym+"/"+sym+"-fundingRate-"+month+".zip")
            else:
                raw=carry_zip(root+"klines/"+sym+"/1d/"+sym+"-1d-"+month+".zip")
        rows={}
        for x in raw:
            try:
                if kind=="funding":
                    if source=="api":t=int(x["fundingTime"]);rate=float(x["fundingRate"]);mark=float(x.get("markPrice") or 0)
                    else:t=int(x[0]);rate=float(x[2]);mark=0.
                    if t>100_000_000_000_000:t//=1000
                    if not cur<=t<upper or not math.isfinite(rate) or abs(rate)>.1:continue
                    rows[t]=(sym,t,rate,mark if math.isfinite(mark) and mark>0 else None)
                else:
                    t=int(x[0]);op,hi,lo,cl=map(float,x[1:5])
                    if t>100_000_000_000_000:t//=1000
                    if t%86400000 or not cur<=t<upper or not all(math.isfinite(v) for v in (op,hi,lo,cl)) or min(op,hi,lo,cl)<=0 or hi<max(op,cl,lo) or lo>min(op,cl,hi):continue
                    rows[t]=(sym,t//86400000,op,hi,lo,cl)
            except (ValueError,TypeError,KeyError,IndexError,OverflowError):continue
        if not rows or nxt<=cur:raise ValueError("No valid futures rows")
        if kind=="funding":d.executemany("INSERT OR IGNORE INTO carry_funding VALUES(?,?,?,?)",rows.values())
        else:d.executemany("INSERT OR IGNORE INTO carry_perp VALUES(?,?,?,?,?,?)",rows.values())
        d.execute("UPDATE carry_jobs SET cursor=?,attempts=0,error=NULL WHERE sym=? AND kind=?",(nxt,sym,kind));d.commit()
        print(json.dumps({"carry_import":sym,"kind":kind,"rows":len(rows),"source":source}),flush=True)
    except (HTTPError,URLError,TimeoutError,ValueError,OSError,zipfile.BadZipFile,StopIteration) as exc:
        rate_limited=isinstance(exc,HTTPError) and exc.code in (429,418)
        d.execute("UPDATE carry_jobs SET attempts=attempts+?,error=? WHERE sym=? AND kind=?",(0 if rate_limited else 1,str(exc)[:150],sym,kind));d.commit()

def carry_test(spot,perp,fund,begin,end,rule,fee):
    # 28-day disjoint positions: spot long and equal token quantity short perp.
    # Previous 28 days select coin; no funding forecast from held period.
    equity=200.;peak=equity;dd=0.;fund_total=0.;basis_total=0.;cost_total=0.;positions=0;margin_alerts=0;skips=0
    for start in range(begin+28,end-27,28):
        finish=start+28
        if finish>end:break
        candidates=[]
        for s in CARRY_SYMS:
            prior=sum(r[1] for day in range(start-28,start) for r in fund[s][day])
            basis=perp[s][start-1][3]/spot[s][start-1][1]-1
            if rule=="btc_carry" and s!="BTCUSDT":continue
            if rule=="selective_carry" and (prior<=4*fee or abs(basis)>.015):continue
            candidates.append((prior,s))
        if not candidates:skips+=1;continue
        _,s=max(candidates)
        entry_spot=spot[s][start][0];entry_perp=perp[s][start][0]
        qty=equity*CARRY_LEG/max(entry_spot,entry_perp)
        opening=qty*fee*(entry_spot+entry_perp)
        funding=0.;base=equity
        for day in range(start,finish):
            op,hi,lo,cl=perp[s][day]
            # Conservative margin screen using traded futures high, not actual mark high.
            # Cannot determine actual liquidation from daily data.
            short_collateral=base-qty*entry_spot-opening+funding
            if short_collateral+qty*(entry_perp-hi)<.01*qty*hi:margin_alerts+=1
            for t,rate,mark in fund[s][day]:
                if t<=start*86400000:continue
                funding+=qty*rate*(mark if mark else (op+cl)/2)
            mtm=base-opening+funding+qty*(spot[s][day][1]-entry_spot+entry_perp-cl)
            peak=max(peak,mtm);dd=max(dd,1-mtm/peak)
        # Exit at last completed day's close (not next day's opening).
        spot_exit=spot[s][finish-1][1];perp_exit=perp[s][finish-1][3]
        basis_pnl=qty*(spot_exit-entry_spot+entry_perp-perp_exit)
        cost=opening+qty*fee*(spot_exit+perp_exit)
        equity=base+funding+basis_pnl-cost
        fund_total+=funding;basis_total+=basis_pnl;cost_total+=cost;positions+=1
        peak=max(peak,equity);dd=max(dd,1-equity/peak)
        if equity<=0:break
    return dict(return_pct=round((equity/200-1)*100,3),end=round(equity,4),funding=round(fund_total,4),basis_pnl=round(basis_total,4),costs=round(cost_total,4),drawdown_pct=round(dd*100,3),positions=positions,skipped=skips,margin_alerts=margin_alerts)

def carry_state(d):
    carry_setup(d)
    jobs=[dict(r) for r in d.execute("SELECT * FROM carry_jobs ORDER BY sym,kind")]
    counts={s:{"funding":d.execute("SELECT COUNT(*) FROM carry_funding WHERE sym=?",(s,)).fetchone()[0],"perp":d.execute("SELECT COUNT(*) FROM carry_perp WHERE sym=?",(s,)).fetchone()[0]} for s in CARRY_SYMS}
    status=dict(phase="IMPORTING",counts=counts,jobs=[dict(symbol=r["sym"],kind=r["kind"],source=r["source"],progress=round(100*(r["cursor"]-CARRY_START)/(CARRY_END-CARRY_START),1),error=r["error"]) for r in jobs],results=[],
                limitations="Actual funding rates and futures traded prices; missing funding mark uses daily average proxy. Equal token quantities, 25% capital per leg; margin screen approximate, no live fees, orderbook or venue risks.")
    if not all(r["cursor"]>=CARRY_END for r in jobs):
        if all(r["cursor"]>=CARRY_END or r["attempts"]>=3 for r in jobs):status["phase"]="DATA_BLOCKED"
        return status
    cached=d.execute("SELECT v FROM qmeta WHERE k='carry_v1'").fetchone()
    if cached:status.update(json.loads(cached[0]));return status
    spot={s:{} for s in CARRY_SYMS};perp={s:{} for s in CARRY_SYMS};fund={s:{} for s in CARRY_SYMS}
    begin=CARRY_START//86400000;end=CARRY_END//86400000
    for r in d.execute("SELECT * FROM qbars WHERE day>=? AND day<?",(begin,end)):
        if r["sym"] in spot:spot[r["sym"]][r["day"]]=(r["o"],r["c"])
    for r in d.execute("SELECT * FROM carry_perp"):perp[r["sym"]][r["day"]]=(r["o"],r["h"],r["l"],r["c"])
    approximate=total=0
    for r in d.execute("SELECT * FROM carry_funding ORDER BY t"):
        if not CARRY_START<=r["t"]<CARRY_END:continue
        fund[r["sym"]].setdefault(r["t"]//86400000,[]).append((r["t"],r["rate"],r["mark"]))
        total+=1;approximate+=r["mark"] is None
    gaps=[]
    for s in CARRY_SYMS:
        if any(day not in spot[s] or day not in perp[s] or day not in fund[s] for day in range(begin,end)):gaps.append(s+": missing day");continue
        times=[r[0] for day in range(begin,end) for r in fund[s][day]]
        if times[0]-CARRY_START>12*3600000 or CARRY_END-times[-1]>12*3600000 or any(y-x>12*3600000 for x,y in zip(times,times[1:])):gaps.append(s+": funding gap")
    if gaps:
        status["phase"]="DATA_BLOCKED";status["gaps"]=gaps;return status
    results=[]
    for rule in ("btc_carry","selective_carry"):
        results.append(dict(strategy=rule,overall=carry_test(spot,perp,fund,begin,end,rule,.003),stress=carry_test(spot,perp,fund,begin,end,rule,.01),years={str(y):carry_test(spot,perp,fund,daynum(dt.date(y,1,1)),min(end,daynum(dt.date(y+1,1,1))),rule,.003) for y in (2024,2025,2026)},eligible_for_live=False))
    result=dict(phase="BACKTEST_COMPLETE",results=results,approximate_marks=approximate,total_funding_events=total)
    d.execute("INSERT OR REPLACE INTO qmeta VALUES('carry_v1',?)",(json.dumps(result),));d.commit();status.update(result)
    return status



# Odyssey Signal Center: public Hyperliquid candles, research only.
# No exchange account credentials, no orders, no private account data.
ODY_COINS=("BTC","ETH","SOL")
ODY_STEP=900000
ODY_RULES=("trend_break","recovery","efficiency_pullback","failed_breakout","compression_release","utc_opening_range")
ODY_FEE=.0004  # official Upcomers crypto taker fee, checked 2026-11-06
ODY_SLIPPAGE=.0002  # assumed spread + slippage per side
ODY_BASE=ODY_FEE+ODY_SLIPPAGE
ODY_STRESS=.0010  # crypto taker plus 0.06% adverse execution per side
def ody_cost(coin,stress=False):
    if coin in ("xyz:GOLD","xyz:XYZ100","xyz:SP500"):return .0004 if stress else .00014
    return ODY_STRESS if stress else ODY_BASE
ODY_CARRY=.0002 # conservative estimated round-trip funding allowance
ODY_NEXT=0.
ODY_TURN=0

def ody_download(coin,start,end):
    payload=dict(type="candleSnapshot",req=dict(coin=coin,interval="15m",startTime=start,endTime=end))
    req=urllib.request.Request("https://api.hyperliquid.xyz/info",data=json.dumps(payload).encode(),headers={"Content-Type":"application/json","User-Agent":"OdysseyResearch/12"})
    with urllib.request.urlopen(req,timeout=12) as res:
        raw=json.load(res)
    if not isinstance(raw,list):raise ValueError("Invalid Hyperliquid response")
    out={}
    for x in raw:
        try:
            t=int(x["t"]);o,h,l,c,v=map(float,(x["o"],x["h"],x["l"],x["c"],x["v"]))
            if t%ODY_STEP or t<start or t>end or not all(math.isfinite(z) for z in (o,h,l,c,v)) or min(o,h,l,c)<=0 or v<0 or h<max(o,l,c) or l>min(o,h,c):continue
            out[t]=(coin,t,o,h,l,c,v)
        except (ValueError,TypeError,KeyError,OverflowError):continue
    return sorted(out.values(),key=lambda x:x[1])

def ody_features(b):
    out=[]
    fast=slow=b[0][4]
    for i,r in enumerate(b):
        t,o,h,l,c,v=r
        fast+=(c-fast)*2/21;slow+=(c-slow)*2/81
        if i<100:
            out.append(None);continue
        prev=b[i-20:i]
        atr=sum(max(b[k][2]-b[k][3],abs(b[k][2]-b[k-1][4]),abs(b[k][3]-b[k-1][4])) for k in range(i-13,i+1))/14
        vol=sum(x[5] for x in prev)/20
        recent=[x[4] for x in b[i-20:i]]
        mean=statistics.mean(recent);sd=statistics.pstdev(recent)
        out.append(dict(atr=atr,fast=fast,slow=slow,top=max(x[2] for x in prev),bottom=min(x[3] for x in prev),vol=v/max(vol,1e-12),z=(c-mean)/sd if sd>0 else 0,prev_z=(b[i-1][4]-mean)/sd if sd>0 else 0))
    return out

def ody_signal(b,fs,i,rule):
    f=fs[i]
    if not f or f["atr"]<=0:return None
    t,o,h,l,c,v=b[i]
    a=f["atr"]
    # Fixed hypotheses, not optimized on test data.
    # Require adequate movement relative to costs, avoid extreme candle jumps.
    if not .0015<=a/c<=.025 or abs(c/o-1)>3*a/c:return None
    sign=0
    if rule=="trend_break":
        if f["fast"]>f["slow"] and c>f["top"] and f["vol"]>=1.3:sign=1
        elif f["fast"]<f["slow"] and c<f["bottom"] and f["vol"]>=1.3:sign=-1
    elif rule=="recovery":
        if abs(f["fast"]/f["slow"]-1)>.012:return None
        if f["prev_z"]<-1.7 and f["z"]>f["prev_z"] and c>o and f["vol"]>=1:sign=1
        elif f["prev_z"]>1.7 and f["z"]<f["prev_z"] and c<o and f["vol"]>=1:sign=-1
    elif rule=="efficiency_pullback":
        # Kaufman-style directional efficiency over 4 hours, but no parameter search.
        closes=[r[4] for r in b[i-16:i+1]]
        change=closes[-1]-closes[0]
        travel=sum(abs(y-x) for x,y in zip(closes,closes[1:]))
        efficiency=abs(change)/travel if travel>0 else 0
        if efficiency>=.45 and f["vol"]>=.8:
            if change>0 and f["fast"]>f["slow"] and b[i-1][4]<b[i-3][4] and c>b[i-1][2]:sign=1
            elif change<0 and f["fast"]<f["slow"] and b[i-1][4]>b[i-3][4] and c<b[i-1][3]:sign=-1
    elif rule=="failed_breakout":
        # An excursion outside the preceding 8h range which fails by the close.
        top=max(x[2] for x in b[i-32:i]);bottom=min(x[3] for x in b[i-32:i])
        if f["vol"]>=1.4 and h>l:
            if l<bottom-.15*a and c>bottom and c-o>0 and (min(o,c)-l)/(h-l)>=.4:sign=1
            elif h>top+.15*a and c<top and c-o<0 and (h-max(o,c))/(h-l)>=.4:sign=-1
    elif rule=="compression_release":
        # Compare disjoint recent and earlier realized log-return volatility.
        recent=[math.log(b[k][4]/b[k-1][4]) for k in range(i-8,i)]
        prior=[math.log(b[k][4]/b[k-1][4]) for k in range(i-56,i-8)]
        vr=statistics.pstdev(recent);vp=statistics.pstdev(prior)
        top=max(x[2] for x in b[i-12:i]);bottom=min(x[3] for x in b[i-12:i])
        if vp>0 and vr/vp<=.65 and f["vol"]>=1.25:
            if c>top and c>o:sign=1
            elif c<bottom and c<o:sign=-1
    elif rule=="utc_opening_range":
        # First 2 UTC hours define range. Test first fresh crossings until 12 UTC.
        day=t-t%86400000
        elapsed=t-day
        if 7200000<=elapsed<43200000:
            opening=[x for x in b[max(0,i-48):i] if day<=x[0]<day+7200000]
            if len(opening)==8 and f["vol"]>=1.15:
                top=max(x[2] for x in opening);bottom=min(x[3] for x in opening)
                if .003<=(top-bottom)/c<=.05:
                    if b[i-1][4]<=top<c and f["fast"]>f["slow"]:sign=1
                    elif b[i-1][4]>=bottom>c and f["fast"]<f["slow"]:sign=-1
    if not sign:return None
    risk=max(1.7*a,.003*c) if rule in ("trend_break","recovery") else max(2.2*a,.006*c)
    if risk/c>.035:return None
    return sign,risk

def ody_holding(rule):
    return 8 if rule in ("trend_break","recovery") else (16 if rule=="failed_breakout" else 24)

def ody_reward(rule):
    return 2.0 if rule in ("efficiency_pullback","failed_breakout") else 2.5

def ody_test(b,fs,rule,begin,end,fee):
    rows=[];i=max(100,begin)
    hold=ody_holding(rule);reward=ody_reward(rule)
    while i<end-hold-2:
        signal=ody_signal(b,fs,i,rule)
        if not signal:i+=1;continue
        side,risk=signal;j=i+1;entry=b[j][1]
        # Signal at candle close, entry next open; skip material price gaps.
        if abs(entry-b[i][4])>.5*risk:i+=1;continue
        stop=entry-side*risk;target=entry+side*reward*risk
        exitp=None;reason="timeout"
        for k in range(j,min(j+hold,end)):
            _,o,h,l,c,v=b[k]
            if (side>0 and l<=stop) or (side<0 and h>=stop):
                exitp=min(o,stop) if side>0 else max(o,stop);reason="stop";break
            if (side>0 and h>=target) or (side<0 and l<=target):
                exitp=target;reason="target";break
        if exitp is None:exitp=b[k][4]
        net=(side*(exitp-entry)-fee*(entry+exitp)-ODY_CARRY*entry)/risk
        rows.append((b[j][0],b[k][0]+ODY_STEP,net,side,reason,j,k,entry,risk,exitp))
        i=k+1
    return rows

def ody_metrics(rows):
    vals=[r[2] for r in rows];g=sum(x for x in vals if x>0);l=-sum(x for x in vals if x<0)
    eq=peak=5000.;dd=0.
    for x in vals:
        eq+=x*12.5;peak=max(peak,eq);dd=max(dd,peak-eq)
    return dict(trades=len(vals),net_r=round(sum(vals),3),mean_r=round(statistics.mean(vals),4) if vals else None,pf=round(g/l,3) if l else None,win_pct=round(100*sum(x>0 for x in vals)/len(vals),1) if vals else None,drawdown_usd=round(dd,2),longs=sum(r[3]>0 for r in rows),shorts=sum(r[3]<0 for r in rows))

def ody_challenge(b,rows,fee):
    # Isolated one-market, one-model Phase 1 replay. No overlapping trades.
    # Reference day start = higher of balance and previous candle equity;
    # use a fixed $200 daily allowance (4% initial), not an exact prop-firm API.
    # Risk includes modeled fees, funding reserve and an order-value cap.
    balance=5000.;peak=balance;max_dd=0.;worst_day=0.;n=0;skips=0
    day=None;day_ref=balance;day_start=balance;qualified=0
    state="INCOMPLETE";net_by_day={};last_equity=balance
    for row in rows:
        _,_,_,side,reason,j,k,e,risk,exitp=row
        entry_day=b[j][0]//86400000
        if entry_day!=day:
            if day is not None and net_by_day.get(day,0)>=25:qualified+=1
            day=entry_day;day_ref=balance;day_start=balance
        if balance>=5350 and qualified>=2:
            state="MODEL_TARGET";break
        if balance<=4700:state="INTERNAL_STOP";break
        available=min(12.5,50+balance-day_ref,balance-4700,200+balance-day_ref,balance-4500)
        if available<=0:skips+=1;continue
        stop=e-side*risk
        unit=risk+fee*(e+stop)+ODY_CARRY*e
        qty=min(available/unit,1000/e)
        if qty*e<10:skips+=1;continue
        n+=1
        last_equity=balance-qty*(fee*e+ODY_CARRY*e)
        for z in range(j,k+1):
            t,o,h,l,c,v=b[z]
            candle_day=t//86400000
            if candle_day!=day:
                if net_by_day.get(day,0)>=25:qualified+=1
                day=candle_day;day_ref=max(balance,last_equity);day_start=balance
            adverse=l if side>0 else h
            # A stop is assumed to fill first; use worse gap price if present.
            if z==k and reason=="stop":adverse=exitp
            mark=balance+qty*(side*(adverse-e)-fee*(e+adverse)-ODY_CARRY*e)
            worst_day=max(worst_day,day_ref-mark)
            max_dd=max(max_dd,peak-mark)
            if mark<=4500 or mark<=day_ref-200:
                state="MODEL_BREACH"
            last_equity=balance+qty*(side*(c-e)-fee*(e+c)-ODY_CARRY*e)
            peak=max(peak,last_equity)
        net=qty*(side*(exitp-e)-fee*(e+exitp)-ODY_CARRY*e)
        balance+=net;peak=max(peak,balance);max_dd=max(max_dd,peak-balance)
        net_by_day[day]=net_by_day.get(day,0)+net
        if state=="MODEL_BREACH":break
    qualified=sum(v>=25 for v in net_by_day.values())
    if state=="INCOMPLETE" and balance>=5350 and qualified>=2:state="MODEL_TARGET"
    if state=="INCOMPLETE" and balance<=4700:state="INTERNAL_STOP"
    return dict(status=state,end_usd=round(balance,2),net_usd=round(balance-5000,2),trades=n,skips=skips,qualified_days=qualified,max_drawdown_usd=round(max_dd,2),worst_day_loss_usd=round(worst_day,2))


# V13: research-only risk/leverage scenarios. No change to execution or 5 USD alerts.
import random
R13_BUDGETS=(5.,25.,37.5,50.)
R13_MAINT=.01 # illustrative maintenance margin, NOT trust.trade terms
R13_BUFFER=.02
def risk13_leverage(entry,stop,order):
    if min(entry,stop,order)<=0:return None
    distance=abs(entry-stop)/entry
    ceiling=min(20,int(1/(distance+R13_MAINT+R13_BUFFER)))
    needed=max(1,math.ceil(order/1000))
    if needed>ceiling:return None
    # Smallest integer leverage that uses at most $1,000 model margin.
    lev=needed
    return dict(leverage=lev,margin_usd=order/lev,proxy_liquidation_distance=max(0.,1/lev-R13_MAINT),max_model_leverage=ceiling)
def risk13_days(b,rows,fee,split):
    first=b[split][0]//86400000;last=b[-1][0]//86400000
    days=[[] for _ in range(last-first+1)]
    for _,_,_,side,reason,j,k,e,risk,exitp in rows:
        stop=e-side*risk
        if min(e,stop,exitp)<=0 or risk<=0:continue
        loss=risk+fee*(e+stop)+ODY_CARRY*e
        net=side*(exitp-e)-fee*(e+exitp)-ODY_CARRY*e
        # On exit bar, stop-first assumption. Intrabar adverse before TP
        # is deliberately conservative; cap at the stop if the target won.
        worst=0.
        for z in range(j,k+1):
            adverse=b[z][3] if side>0 else b[z][2]
            if z==k and reason=="stop":adverse=exitp
            mark=side*(adverse-e)-fee*(e+adverse)-ODY_CARRY*e
            worst=min(worst,mark)
        idx=b[j][0]//86400000-first
        if 0<=idx<len(days):days[idx].append((e,stop,loss,net,worst))
    return days
def risk13_replay(days,budget):
    balance=peak=5000.;dd=worst_day=margin_max=0.;n=qualified=skips=0
    state="INCOMPLETE";duration=0
    for day in days:
        duration+=1;ref=balance
        for e,stop,loss,net,worst in day:
            if balance>=5350 and qualified>=2:state="MODEL_TARGET";break
            if balance<=4700:state="INTERNAL_STOP";break
            available=min(budget,75+balance-ref,balance-4700)
            if available<=0:skips+=1;break
            ceiling=max(0,min(20,int(1/(abs(e-stop)/e+R13_MAINT+R13_BUFFER))))
            # Notional max 2x starting equity; margin max $1000.
            qty=min(available/loss,10000/e,1000*ceiling/e)
            if qty*e<10:skips+=1;continue
            leverage=risk13_leverage(e,stop,qty*e)
            if not leverage:skips+=1;continue
            margin_max=max(margin_max,leverage["margin_usd"])
            n+=1;mark=balance+qty*worst
            dd=max(dd,peak-mark);worst_day=max(worst_day,ref-mark)
            balance+=qty*net;peak=max(peak,balance);dd=max(dd,peak-balance)
            if mark<=4500 or mark<=ref-200:state="MODEL_BREACH";break
            if mark<=4700:state="INTERNAL_STOP";break
            if mark<=ref-75:break
        if balance-ref>=25:qualified+=1
        if state!="INCOMPLETE":break
        if balance>=5350 and qualified>=2:state="MODEL_TARGET";break
    return dict(status=state,end_usd=round(balance,2),net_usd=round(balance-5000,2),trades=n,skips=skips,days=duration,qualifying_days=qualified,max_drawdown_usd=round(dd,2),worst_day_loss_usd=round(worst_day,2),max_margin_usd=round(margin_max,2))
def risk13_model(b,split,rows,stress_rows,seed,eligible,fee=ODY_BASE,stress_fee=ODY_STRESS):
    days=risk13_days(b,rows,fee,split);stress=risk13_days(b,stress_rows,stress_fee,split)
    # Conditional resampling, NOT a calibrated probability. Sample whole
    # consecutive three-day blocks incl. no-trade days. Day of entry accounting.
    paths=[]
    if eligible and len(rows)>=20 and len(days)>=10:
        rng=random.Random(seed)
        for _ in range(200):
            sample=[]
            while len(sample)<60:
                i=rng.randrange(max(1,len(days)-2))
                sample.extend(days[i:i+3])
            paths.append(sample[:60])
    out=[]
    for budget in R13_BUDGETS:
        replay=risk13_replay(days,budget);stressed=risk13_replay(stress,budget)
        simulated=None
        if paths:
            results=[risk13_replay(p,budget) for p in paths]
            counts={k:sum(r["status"]==k for r in results) for k in ("MODEL_TARGET","MODEL_BREACH","INTERNAL_STOP","INCOMPLETE")}
            simulated=dict(paths=len(paths),days=60,target_pct=round(100*counts["MODEL_TARGET"]/len(paths),1),breach_pct=round(100*counts["MODEL_BREACH"]/len(paths),1),internal_stop_pct=round(100*counts["INTERNAL_STOP"]/len(paths),1),incomplete_pct=round(100*counts["INCOMPLETE"]/len(paths),1))
        out.append(dict(risk_usd=budget,replay=replay,stress=stressed,resampling=simulated))
    return out

def ody_analyze(b,coin,ts):
    # b has only closed candles, latest contiguous segment.
    if len(b)<400:return dict(coin=coin,status="INSUFFICIENT_HISTORY",candles=len(b),models=[],candidates=[])
    fs=ody_features(b);split=int(len(b)*.6);models=[];candidates=[]
    fee=ody_cost(coin);stress_fee=ody_cost(coin,True)
    for rule in ODY_RULES:
        train=ody_metrics(ody_test(b,fs,rule,100,split,fee))
        test_rows=ody_test(b,fs,rule,split,len(b),fee)
        test=ody_metrics(test_rows)
        challenge=ody_challenge(b,test_rows,fee)
        stress_rows=ody_test(b,fs,rule,split,len(b),stress_fee)
        stress=ody_metrics(stress_rows)
        risk13=risk13_model(b,split,test_rows,stress_rows,coin+rule+str(b[-1][0]),test["trades"]>=20 and train["net_r"]>0 and test["net_r"]>0 and (test["pf"] or 0)>=1.3 and stress["net_r"]>0,fee,stress_fee)
        # Research only; current rotating history is not independent validation.
        review=(test["trades"]>=50 and train["net_r"]>0 and test["net_r"]>0 and (test["pf"] or 0)>=1.5 and stress["net_r"]>0)
        models.append(dict(strategy=rule,train=train,test=test,stress=stress,challenge=challenge,risk13=risk13,hold_minutes=ody_holding(rule)*15,review_candidate=review,approved=False))
        hit=ody_signal(b,fs,len(b)-1,rule)
        if hit:
            sign,risk=hit;ref=b[-1][4];close=b[-1][0]+ODY_STEP
            candidates.append(dict(id=coin+":"+rule+":"+str(close),strategy=rule,side="LONG" if sign>0 else "SHORT",reference=ref,stop=ref-sign*risk,target=ref+sign*risk*ody_reward(rule),close_ms=close,expires_ms=close+ODY_STEP,approved=False))
    f=fs[-1]
    return dict(coin=coin,status="RESEARCH",candles=len(b),last_close=b[-1][4],close_ms=b[-1][0]+ODY_STEP,atr=f["atr"],trend="UP" if f["fast"]>f["slow"] else "DOWN",models=models,candidates=candidates,updated_at=dt.datetime.fromtimestamp(ts/1000,dt.timezone.utc).isoformat())


# V12.2: freeze two exploratory candidates for a prospective observation.
# Actual challenge orders remain entirely manual; no account access.
ODY_FOCUS={"BTC":"utc_opening_range","SOL":"efficiency_pullback"}
def ody_forward(d,markets,ms):
    d.execute("""CREATE TABLE IF NOT EXISTS ody_forward_v1(
        id TEXT PRIMARY KEY,coin TEXT,rule TEXT,issued INTEGER,entry_t INTEGER,
        setup TEXT,state TEXT,outcome TEXT)""")
    for m in markets:
        coin=m["coin"];rule=ODY_FOCUS.get(coin)
        if not rule or m["stale"]:continue
        for c in m.get("candidates",[]):
            if c["strategy"]!=rule or c["expires_ms"]<=ms:continue
            if d.execute("SELECT 1 FROM ody_forward_v1 WHERE coin=? AND rule=? AND state='PENDING'",(coin,rule)).fetchone():continue
            # First complete bar beginning AFTER issuance; never backdate fill.
            entry_t=(ms//ODY_STEP+1)*ODY_STEP
            d.execute("INSERT OR IGNORE INTO ody_forward_v1 VALUES(?,?,?,?,?,?,'PENDING',NULL)",(c["id"],coin,rule,ms,entry_t,json.dumps(c)))
    for r in d.execute("SELECT * FROM ody_forward_v1 WHERE state='PENDING'").fetchall():
        c=json.loads(r["setup"]);start=r["entry_t"];hold=ody_holding(r["rule"])
        if ms<start+ODY_STEP:continue
        bars=d.execute("SELECT t,o,h,l,c FROM ody_bars WHERE coin=? AND t>=? AND t<? ORDER BY t",(r["coin"],start,start+hold*ODY_STEP)).fetchall()
        if not bars or bars[0]["t"]!=start:
            if ms>start+(hold+4)*ODY_STEP:d.execute("UPDATE ody_forward_v1 SET state='DATA_GAP' WHERE id=?",(r["id"],))
            continue
        entry=bars[0]["o"];risk=abs(c["reference"]-c["stop"]);side=1 if c["side"]=="LONG" else -1
        if risk<=0 or abs(entry-c["reference"])>.5*risk:
            d.execute("UPDATE ody_forward_v1 SET state='SKIPPED_PRICE' WHERE id=?",(r["id"],));continue
        stop=entry-side*risk;target=entry+side*risk*ody_reward(r["rule"])
        exitp=None;reason=None;end=None;gap=False
        for i,b in enumerate(bars):
            if b["t"]!=start+i*ODY_STEP:gap=True;break
            if (side>0 and b["l"]<=stop) or (side<0 and b["h"]>=stop):
                exitp=min(b["o"],stop) if side>0 else max(b["o"],stop);reason="STOP"
            elif (side>0 and b["h"]>=target) or (side<0 and b["l"]<=target):
                exitp=target;reason="TARGET"
            elif i==hold-1:exitp=b["c"];reason="TIME"
            if exitp is not None:end=b["t"]+ODY_STEP;break
        if gap:
            d.execute("UPDATE ody_forward_v1 SET state='DATA_GAP' WHERE id=?",(r["id"],));continue
        if exitp is None:
            if ms>start+(hold+4)*ODY_STEP:d.execute("UPDATE ody_forward_v1 SET state='DATA_GAP' WHERE id=?",(r["id"],))
            continue
        qty=min(5/(risk+.001*(entry+stop)+ODY_CARRY*entry),1000/entry)
        pnl=qty*(side*(exitp-entry)-.001*(entry+exitp)-ODY_CARRY*entry)
        out=dict(entry=entry,exit=exitp,stop=stop,target=target,qty=qty,net_usd=round(pnl,4),reason=reason,closed_ms=end)
        d.execute("UPDATE ody_forward_v1 SET state='SETTLED',outcome=? WHERE id=?",(json.dumps(out),r["id"]))
    d.commit()
    entries=[]
    for r in d.execute("SELECT * FROM ody_forward_v1 ORDER BY issued DESC LIMIT 50"):
        entries.append(dict(id=r["id"],coin=r["coin"],strategy=r["rule"],issued_ms=r["issued"],entry_ms=r["entry_t"],state=r["state"],setup=json.loads(r["setup"]),outcome=json.loads(r["outcome"]) if r["outcome"] else None))
    counts={r[0]:r[1] for r in d.execute("SELECT state,COUNT(*) FROM ody_forward_v1 GROUP BY state")}
    net=sum(json.loads(r[0])["net_usd"] for r in d.execute("SELECT outcome FROM ody_forward_v1 WHERE state='SETTLED'"))
    focus=[]
    for m in markets:
        rule=ODY_FOCUS.get(m["coin"])
        if rule:
            focus.append(dict(coin=m["coin"],strategy=rule,stale=m["stale"],candidates=[c for c in m["candidates"] if c["strategy"]==rule]))
    return dict(mode="MANUAL_EXPERIMENT",focus=focus,entries=entries,counts=counts,net_usd=round(net,4),model_risk_usd=5,approved=False,limitations="Research candidates only; actual orders manual. Forward model uses first full candle open after issue, not manual execution, and estimates costs.")


# V12.4: rank public active perpetuals from the Upcomers catalog (2026-11-06).
# Rank is by Hyperliquid 24h notional turnover, not global market cap.
ODY_ALLOWED=set("ACE HEMI MELANIA MET PEOPLE AERO ALGO ASTER ATOM CASHCAT CHIP ETHFI FET FIL GRAM GRASS HBAR ICP INJ JTO KAITO LDO LIT MINA MON MORPHO OP PENDLE PENGU POL PURR PYTH RENDER RUNE SEI SPX STX TAO VIRTUAL VVV WIF WLFI XLM XMR ZRO ADA APT ARB AVAX BCH CRV DOT FARTCOIN JUP LTC NEAR ONDO PUMP TRUMP TRX WLD XPL ZEC kBONK kPEPE kSHIB AAVE BNB DOGE ENA HYPE LINK PAXG SUI UNI XRP SOL BTC ETH".split())
ODY_EXTRA=("xyz:GOLD","xyz:XYZ100","xyz:SP500")
ODY_META_NEXT=0.
def ody_info(payload):
    req=urllib.request.Request("https://api.hyperliquid.xyz/info",data=json.dumps(payload).encode(),headers={"Content-Type":"application/json","User-Agent":"OdysseyResearch/12.4"})
    with urllib.request.urlopen(req,timeout=10) as res:return json.load(res)
def ody_meta_rows(payload,allowed):
    raw=ody_info(payload)
    if not isinstance(raw,list) or len(raw)!=2 or len(raw[0]["universe"])!=len(raw[1]):raise ValueError("Invalid asset metadata")
    out=[]
    for a,c in zip(raw[0]["universe"],raw[1]):
        name=a.get("name")
        if name not in allowed or a.get("isDelisted"):continue
        try:
            v=float(c["dayNtlVlm"]);mid=float(c.get("midPx") or c["markPx"]);dec=int(a["szDecimals"])
            if not math.isfinite(v) or not math.isfinite(mid) or v<0 or mid<=0 or not 0<=dec<=8:continue
        except (ValueError,TypeError,KeyError):continue
        out.append(dict(coin=name,volume24h=v,sz_decimals=dec,source_max_leverage=max(1,min(20,int(a.get("maxLeverage") or 1)))))
    return out
def ody_universe(d,ms):
    global ODY_META_NEXT
    old=d.execute("SELECT v FROM qmeta WHERE k='ody_universe_v1'").fetchone()
    u=json.loads(old[0]) if old else dict(assets=[dict(coin=c,volume24h=None,sz_decimals=3) for c in ODY_COINS],ranked_ms=None,error="Waiting for ranking")
    if time.monotonic()<ODY_META_NEXT:return u
    ODY_META_NEXT=time.monotonic()+3600
    try:
        ranked=sorted(ody_meta_rows({"type":"metaAndAssetCtxs"},ODY_ALLOWED),key=lambda a:(-a["volume24h"],a["coin"]))[:20]
        if len(ranked)<20:raise ValueError("Fewer than 20 catalog crypto markets returned")
        try:
            extras=ody_meta_rows({"type":"metaAndAssetCtxs","dex":"xyz"},set(ODY_EXTRA))
            missing=sorted(set(ODY_EXTRA)-{a["coin"] for a in extras})
            err="Missing extra markets: "+", ".join(missing) if missing else None
        except (HTTPError,URLError,TimeoutError,ValueError,OSError,KeyError,TypeError) as e:
            extras=[a for a in u["assets"] if a["coin"] in ODY_EXTRA];err="Extra market metadata: "+str(e)[:100]
        u=dict(assets=ranked+extras,ranked_ms=ms,error=err)
        d.execute("INSERT OR REPLACE INTO qmeta VALUES('ody_universe_v1',?)",(json.dumps(u),));d.commit()
        if err:ODY_META_NEXT=time.monotonic()+300
    except (HTTPError,URLError,TimeoutError,ValueError,OSError,KeyError,TypeError) as e:
        u["error"]=str(e)[:120];ODY_META_NEXT=time.monotonic()+300
    return u

def odyssey_state(d):
    global ODY_NEXT,ODY_TURN
    d.executescript("""
    CREATE TABLE IF NOT EXISTS ody_bars(coin TEXT,t INTEGER,o REAL,h REAL,l REAL,c REAL,v REAL,PRIMARY KEY(coin,t));
    CREATE TABLE IF NOT EXISTS ody_status(coin TEXT PRIMARY KEY,body TEXT,error TEXT,attempt INTEGER);
    """)
    ms=int(time.time()*1000);end=ms-ms%ODY_STEP
    u=ody_universe(d,ms)
    assets=u["assets"];coins=[a["coin"] for a in assets]
    if time.monotonic()>=ODY_NEXT:
        # At most four requests per 30s cycle; oldest attempt first for fairness.
        # Large initial snapshots are spread over cycles. Stop batch on throttling.
        ODY_NEXT=time.monotonic()+20
        attempts={r["coin"]:r["attempt"] for r in d.execute("SELECT coin,attempt FROM ody_status")}
        for coin in sorted(coins,key=lambda c:(attempts.get(c,0),coins.index(c)))[:4]:
            now=int(time.time()*1000);end=now-now%ODY_STEP
            try:
                last=d.execute("SELECT MAX(t) FROM ody_bars WHERE coin=?",(coin,)).fetchone()[0]
                start=max(end-4500*ODY_STEP,last-4*ODY_STEP) if last else end-4500*ODY_STEP
                data=ody_download(coin,start,now)
                closed=[r for r in data if r[1]+ODY_STEP<=now]
                if not closed:raise ValueError("No closed candles returned")
                d.executemany("INSERT OR REPLACE INTO ody_bars VALUES(?,?,?,?,?,?,?)",closed)
                d.execute("DELETE FROM ody_bars WHERE coin=? AND t<?",(coin,end-4500*ODY_STEP))
                previous=d.execute("SELECT body FROM ody_status WHERE coin=?",(coin,)).fetchone()
                result=json.loads(previous[0]) if previous and previous[0] else None
                if not result or result.get("close_ms")!=closed[-1][1]+ODY_STEP or result.get("scanner_version")!=170:
                    b=[]
                    for row in d.execute("SELECT t,o,h,l,c,v FROM ody_bars WHERE coin=? ORDER BY t",(coin,)):
                        row=tuple(row)
                        if b and row[0]!=b[-1][0]+ODY_STEP:b=[]
                        b.append(row)
                    result=ody_analyze(b,coin,now);result["scanner_version"]=170
                result["indicative_price"]=data[-1][5];result["quote_ms"]=now
                d.execute("INSERT OR REPLACE INTO ody_status VALUES(?,?,NULL,?)",(coin,json.dumps(result),now))
                print(json.dumps({"odyssey_market":coin,"candles":result["candles"],"candidates":len(result["candidates"])}),flush=True)
            except (HTTPError,URLError,TimeoutError,ValueError,OSError) as exc:
                d.execute("INSERT OR IGNORE INTO ody_status VALUES(?,NULL,NULL,?)",(coin,now))
                d.execute("UPDATE ody_status SET error=?,attempt=? WHERE coin=?",(str(exc)[:160],now,coin))
                if isinstance(exc,HTTPError) and exc.code==429:
                    ODY_NEXT=time.monotonic()+120;d.commit();break
            d.commit()
    ms=int(time.time()*1000)
    markets=[];setups=[];eligible=0
    ranked_fresh=bool(u.get("ranked_ms")) and ms-u["ranked_ms"]<7200000
    for a in assets:
        coin=a["coin"];row=d.execute("SELECT * FROM ody_status WHERE coin=?",(coin,)).fetchone()
        item=json.loads(row["body"]) if row and row["body"] else dict(coin=coin,status="WAITING",models=[],candidates=[],candles=0)
        if item.get("scanner_version")!=170:
            item=dict(coin=coin,status="WAITING",models=[],candidates=[],candles=0)
        item["error"]=row["error"] if row else None
        item["stale"]=not item.get("quote_ms") or ms-item["quote_ms"]>240000 or bool(item["error"]) or not item.get("close_ms") or ms-item["close_ms"]>ODY_STEP+240000
        item["candidates"]=[x for x in item["candidates"] if not item["stale"] and x["expires_ms"]>ms]
        item.update(a);item["label"]=coin.split(":")[-1]
        models={m["strategy"]:m for m in item["models"]}
        # Exploratory screen only, not a validated edge. Previously selected
        # BTC/SOL models retain their separate prospective experiment.
        screen={r for r,m in models.items() if m["train"]["trades"]>=10 and m["test"]["trades"]>=10 and m["train"]["net_r"]>0 and m["test"]["net_r"]>0 and (m["test"]["pf"] or 0)>=1.3 and m["stress"]["net_r"]>0}
        if ODY_FOCUS.get(coin) in models:screen.add(ODY_FOCUS[coin])
        item["screened_models"]=sorted(screen);eligible+=len(screen)
        if ranked_fresh and not item["stale"]:
            for c in item["candidates"]:
                if c["strategy"] not in screen:continue
                risk=abs(c["reference"]-c["stop"])
                if risk<=0 or abs(item["indicative_price"]-c["reference"])>.25*risk:continue
                model=models[c["strategy"]]
                setups.append(dict(c,coin=coin,label=item["label"],sz_decimals=a["sz_decimals"],test_trades=model["test"]["trades"],test_pf=model["test"]["pf"],test_r=model["test"]["net_r"],stress_r=model["stress"]["net_r"],approved=False))
        markets.append(item)
    # One setup per market, do not imply simultaneous portfolio allocation.
    setups.sort(key=lambda c:(-c["stress_r"],-c["test_trades"],c["coin"],c["strategy"]))
    unique=[];seen=set()
    for c in setups:
        if c["coin"] in seen:continue
        seen.add(c["coin"]);unique.append(c)
    return dict(mode="RESEARCH_ONLY",markets=markets,forward=ody_forward(d,markets,ms),scanner=dict(assets=len(assets),crypto_count=sum(":" not in c for c in coins),extra_count=sum(":" in c for c in coins),ranked_ms=u.get("ranked_ms"),rank_error=u.get("error"),rank_fresh=ranked_fresh,screened_models=eligible,ready=sum(not m["stale"] and m["status"]=="RESEARCH" for m in markets),setups=unique,ranking="24h Hyperliquid notional turnover, Upcomers catalog intersection"),updated_at=dt.datetime.now(dt.timezone.utc).isoformat(),timeframe="15m",approved_signals=0,fee_per_side=ODY_BASE,carry_allowance=ODY_CARRY,limitations="Exploratory rolling history and multiple comparisons; no independent validation or account access. Catalog availability and fills must be checked in trust.trade.")


# Telegram notifications: opt-in private-chat pairing, no trading commands.
# Credentials are read exclusively from environment variables, never logged.
import hashlib
import hmac
import re
TG_NEXT=0.
TG_NAMES={"utc_opening_range":"Opening Range","efficiency_pullback":"Efficiency Pullback","trend_break":"Trend Break","recovery":"Recovery","failed_breakout":"Failed Breakout","compression_release":"Compression Release"}
def tg_call(token,method,payload):
    # Never return or print exception descriptions: URLs can contain the token.
    req=urllib.request.Request("https://api.telegram.org/bot"+token+"/"+method,data=json.dumps(payload).encode(),headers={"Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(req,timeout=8) as res:result=json.load(res)
        if not isinstance(result,dict) or result.get("ok") is not True:raise ValueError("Invalid Telegram result")
        return result.get("result")
    except HTTPError as exc:
        global TG_NEXT
        if exc.code==429:TG_NEXT=time.monotonic()+120
        raise RuntimeError("Telegram HTTP "+str(exc.code)) from None
    except (URLError,TimeoutError,OSError,ValueError):
        raise RuntimeError("Telegram request failed") from None
ALERT_RISK_USD=37.5
ALERT_MIN_PROFIT_USD=50.0
ALERT_MIN_NET_RR=1.5
ALERT_MARGIN_CAP=1000.
ALERT_MARGIN_TARGET=500.
ALERT_NOTIONAL_CAP=10000.
def tg_size(c):
    try:
        ref,sl,tp=map(float,(c["reference"],c["stop"],c["target"]))
        if not all(math.isfinite(x) and x>0 for x in (ref,sl,tp)):return None
        side=1 if c["side"]=="LONG" else -1 if c["side"]=="SHORT" else 0
        if not side:return None
        n=max(0,min(8,4-math.floor(math.log10(ref))))
        scale=10**n
        entry=math.floor(ref*scale+.5)/scale
        stop=(math.floor(sl*scale) if side>0 else math.ceil(sl*scale))/scale
        target=(math.floor(tp*scale) if side>0 else math.ceil(tp*scale))/scale
        if min(entry,stop,target)<=0 or side*(entry-stop)<=0 or side*(target-entry)<=0:return None
        fee=ody_cost(c.get("coin","BTC"),True)
        loss=abs(entry-stop)+fee*(entry+stop)+ODY_CARRY*entry
        gain=side*(target-entry)-fee*(entry+target)-ODY_CARRY*entry
        dec=max(0,min(8,int(c["sz_decimals"])))
        qs=10**dec
        # User-selected experimental risk profile. Source cap is only a
        # public-market proxy; live trust.trade leverage must be checked.
        cap=min(20,max(1,int(c.get("source_max_leverage") or 1)),int(1/(abs(entry-stop)/entry+R13_MAINT+R13_BUFFER)))
        if cap<1:return None
        risk_budget=ALERT_RISK_USD
        qty=math.floor(min(risk_budget/loss,ALERT_NOTIONAL_CAP/entry,ALERT_MARGIN_CAP*cap/entry)*qs)/qs
        order=qty*entry
        if qty<=0 or order<10 or qty*gain<ALERT_MIN_PROFIT_USD or gain/loss<ALERT_MIN_NET_RR:return None
        lev=min(cap,max(1,math.ceil(order/ALERT_MARGIN_TARGET)))
        margin=order/lev
        if margin>ALERT_MARGIN_CAP+1e-8:return None
        trigger=round(2*entry-stop,n)
        # Solve the same round-trip cost model as profit/loss for zero net P&L.
        breakeven=entry*(1+side*(fee+ODY_CARRY))/(1-side*fee)
        round_stop=math.ceil if side>0 else math.floor
        breakeven=round_stop(breakeven*scale)/scale
        trail_available=side*(trigger-breakeven)>0 and side*(target-trigger)>0
        return dict(be_trigger=trigger if trail_available else None,be_stop=breakeven if trail_available else None,entry=entry,stop=stop,target=target,qty=qty,order=order,pct=100*order/5000,loss=qty*loss,profit=qty*gain,n=n,dec=dec,leverage=lev,margin_usd=margin,margin_pct=100*margin/5000,net_rr=gain/loss,source_max_leverage=cap,risk_budget_usd=risk_budget)
    except (KeyError,ValueError,TypeError,OverflowError,ZeroDivisionError):return None
def tg_message(c,z):
    def fmt(x,n):
        return f"{x:,.{n}f}".replace(",","_").replace(".",",").replace("_",".")
    label=c.get("label",c["coin"]);name=TG_NAMES.get(c["strategy"],c["strategy"])
    expires=dt.datetime.fromtimestamp(c["expires_ms"]/1000,dt.timezone.utc).strftime("%H:%M UTC")
    margin_line="Modellhebel: "+str(z["leverage"])+"x | Margin: "+fmt(z["margin_usd"],2)+" $ ("+fmt(z["margin_pct"],2)+" %)"
    return "\n".join([
        "ODYSSEY QUANT V18.1 | EXPERIMENTELLER LIVE-TRADE" if c.get("adaptive_live") else "ODYSSEY QUANT V18.1 | LIVE-SIGNAL",
        "",
        ("🟢 LONG" if c["side"]=="LONG" else "🔴 SHORT")+" "+label+" | "+fmt(z["pct"],3)+" %",
        "Entry: "+fmt(z["entry"],z["n"])+" $",
        "TP: "+fmt(z["target"],z["n"])+" $",
        "SL: "+fmt(z["stop"],z["n"])+" $",
        ("Bei Kurs "+("≥ " if c["side"]=="LONG" else "≤ ")+fmt(z["be_trigger"],z["n"])+" $: SL einmalig manuell auf "+fmt(z["be_stop"],z["n"])+" $ ziehen (Modell-Break-even inkl. Kosten)." if z["be_trigger"] is not None else "SL bis zum Ziel beibehalten: kein sinnvoller Break-even bei +1R."),
        "Menge: "+fmt(z["qty"],z["dec"])+" "+label,
        "Orderwert: "+fmt(z["order"],2)+" $",
        margin_line,
        "Modellrisiko: "+fmt(z["loss"],2)+" $",
        "Modellgewinn am Ziel: "+fmt(z["profit"],2)+" $",
        "Netto-CRV: "+fmt(z["net_rr"],2)+":1",
        "",
        name+" | "+c.get("tf","15m")+" | Gültig bis "+expires,
        ("Max. Modell-Haltedauer: "+str(c["hold_minutes"])+" min | "+str(c["test_trades"])+" Test-Trades | kleiner Live-Test, nicht validiert." if c.get("adaptive_live") else ""),
        "Echte Marktdaten, manuelle Ausführung. Strategie nicht unabhängig validiert. Kein Kontozugriff: Kurs, Hebel, Margin und Verlustlimits im Terminal prüfen. Prozent = Orderwert / 5.000 $.",
        "https://solana-edge-mobile.vercel.app",
        "https://trade.upcomers.com"
    ])
def telegram_state(d,odyssey):
    global TG_NEXT
    token=os.environ.get("TELEGRAM_BOT_TOKEN","").strip()
    code=os.environ.get("TELEGRAM_PAIR_CODE","").strip()
    status=dict(state="NOT_CONFIGURED",paired=False,sent=0,failed=0)
    if not token or not code:return status
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+",token) or not re.fullmatch(r"[A-Za-z0-9_-]{16,64}",code):
        status["state"]="INVALID_CONFIG";return status
    # A new token or pairing code invalidates the old private recipient.
    ident=hashlib.sha256((token+"\0"+code).encode()).hexdigest()
    d.executescript("""
    CREATE TABLE IF NOT EXISTS tg_pair_v1(k TEXT PRIMARY KEY,chat INTEGER,offset INTEGER DEFAULT 0,confirmed INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS tg_outbox_v1(k TEXT,id TEXT,state TEXT,attempt INTEGER,PRIMARY KEY(k,id));
    """)
    d.execute("INSERT OR IGNORE INTO tg_pair_v1(k) VALUES(?)",(ident,));d.commit()
    pair=d.execute("SELECT * FROM tg_pair_v1 WHERE k=?",(ident,)).fetchone()
    status["paired"]=pair["chat"] is not None
    status["state"]="PAIRED" if status["paired"] else "WAITING_FOR_PAIR"
    counts=dict(d.execute("SELECT state,COUNT(*) FROM tg_outbox_v1 WHERE k=? GROUP BY state",(ident,)).fetchall())
    status["sent"]=counts.get("SENT",0);status["failed"]=counts.get("FAILED",0)+counts.get("ATTEMPTED",0)
    d.execute("CREATE TABLE IF NOT EXISTS tg_manual_test_v1(id TEXT PRIMARY KEY,state TEXT,attempt INTEGER)")
    test_id="manual-test-20261202-01"
    test_row=d.execute("SELECT state FROM tg_manual_test_v1 WHERE id=?",(test_id,)).fetchone()
    status["test"]=test_row[0] if test_row else "DISABLED"
    status["mode"]="LIVE_MANUAL_SIGNALS_ONLY"
    d.commit()
    if time.monotonic()<TG_NEXT:return status
    TG_NEXT=time.monotonic()+25
    try:
        chat=pair["chat"]
        if chat is None:
            updates=tg_call(token,"getUpdates",dict(offset=pair["offset"],limit=100,timeout=0,allowed_updates=["message"]))
            if not isinstance(updates,list):raise RuntimeError("Invalid Telegram updates")
            offset=pair["offset"]
            for u in updates:
                offset=max(offset,int(u["update_id"])+1)
                m=u.get("message",{});c=m.get("chat",{});sender=m.get("from",{})
                text=m.get("text","")
                if chat is None and c.get("type")=="private" and c.get("id")==sender.get("id") and isinstance(c.get("id"),int) and c["id"]>0 and abs(time.time()-m.get("date",0))<900 and hmac.compare_digest(str(text).encode(),("/start "+code).encode()):
                    chat=c["id"]
            d.execute("UPDATE tg_pair_v1 SET chat=?,offset=? WHERE k=?",(chat,offset,ident));d.commit()
            if chat is None:return status
            status["paired"]=True;status["state"]="PAIRED"
        if not pair["confirmed"]:
            # Acknowledgement is marked before sending to avoid repeats after timeout.
            d.execute("UPDATE tg_pair_v1 SET confirmed=1 WHERE k=?",(ident,));d.commit()
            tg_call(token,"sendMessage",dict(chat_id=chat,text="✅ Odyssey Quant verbunden. Du erhältst ausschließlich aktuelle, gefilterte Live-Setups zur manuellen Ausführung. Kein automatischer Handel.\nhttps://solana-edge-mobile.vercel.app",link_preview_options={"is_disabled":True}))
            return status
        # Explicit one-time delivery test requested 2026-12-03. No live order.
        test18="manual-v18-20261203-1712"
        d.execute("CREATE TABLE IF NOT EXISTS tg_requested_test_v18(k TEXT,id TEXT,state TEXT,attempt INTEGER,PRIMARY KEY(k,id))")
        row18=d.execute("SELECT state FROM tg_requested_test_v18 WHERE k=? AND id=?",(ident,test18)).fetchone()
        status["requested_test_v18"]=row18[0] if row18 else "PENDING"
        a18=odyssey.get("adaptive18",{})
        if not row18 and a18.get("profile_ready",0)>=odyssey["scanner"]["crypto_count"] and a18.get("book_ready",0)>=5 and len(a18.get("feeds",[]))>=3:
            d.execute("INSERT INTO tg_requested_test_v18 VALUES(?,?,'ATTEMPTED',?)",(ident,test18,int(time.time()*1000)));d.commit()
            try:
                sample=dict(coin="TEST",label="TEST-COIN",side="LONG",strategy="utc_opening_range",reference=100.,stop=99.,target=102.5,sz_decimals=3,expires_ms=int(time.time()*1000)+900000,source_max_leverage=20)
                z=tg_size(sample)
                if not z:raise RuntimeError("Test sizing failed")
                message="🧪 EINMALIGER V18-FUNKTIONSTEST – NICHT HANDELN\nFiktive Preise und fiktiver Coin, auf ausdrücklichen Wunsch. Nur Telegram- und Formatprüfung.\n\n"+tg_message(sample,z)
                tg_call(token,"sendMessage",dict(chat_id=chat,text=message,link_preview_options={"is_disabled":True}))
                state18="SENT"
            except RuntimeError:state18="FAILED"
            d.execute("UPDATE tg_requested_test_v18 SET state=? WHERE k=? AND id=?",(state18,ident,test18));d.commit()
            status["requested_test_v18"]=state18
            return status
        scanner=odyssey.get("scanner",{})
        if not scanner.get("rank_fresh"):return status
        markets={m["coin"]:m for m in odyssey.get("markets",[])}
        for c in scanner.get("setups",[]):
            ms=int(time.time()*1000);m=markets.get(c["coin"],{})
            if c["expires_ms"]<=ms or m.get("stale",True) or ms-m.get("quote_ms",0)>240000:continue
            quote=c.get("liquidity_check",{}).get("mid",0) if c.get("adaptive_live") else m.get("indicative_price",0)
            if c.get("adaptive_live") and ms-c.get("liquidity_check",{}).get("book_ms",0)>90000:continue
            if abs(quote-c["reference"])>.25*abs(c["reference"]-c["stop"]):continue
            z=c.get("sizing")
            if not z:continue
            if d.execute("SELECT 1 FROM tg_outbox_v1 WHERE k=? AND id=?",(ident,c["id"])).fetchone():continue
            # At-most-once delivery attempt; uncertain delivery is not retried.
            d.execute("INSERT INTO tg_outbox_v1 VALUES(?,?,'ATTEMPTED',?)",(ident,c["id"],ms));d.commit()
            try:
                tg_call(token,"sendMessage",dict(chat_id=chat,text=tg_message(c,z),link_preview_options={"is_disabled":True}))
                d.execute("UPDATE tg_outbox_v1 SET state='SENT' WHERE k=? AND id=?",(ident,c["id"]));status["sent"]+=1
            except RuntimeError:
                d.execute("UPDATE tg_outbox_v1 SET state='FAILED' WHERE k=? AND id=?",(ident,c["id"]));status["failed"]+=1
                raise
            finally:d.commit()
            break
    except (RuntimeError,ValueError,TypeError,KeyError):
        status["state"]="DELIVERY_ERROR"
        TG_NEXT=max(TG_NEXT,time.monotonic()+60)
    return status


# V14: independent fast-timeframe research. Never included in trade alerts.
FAST_RULES=("crash_momentum","short_retest","selloff_reversal")
FAST_NEXT=0.
FAST_FIXED=("BTC","ETH","SOL")
FAST_STEPS={"1m":60000,"5m":300000}
def fast_download(coin,tf,start,now):
    step=FAST_STEPS[tf]
    raw=ody_info(dict(type="candleSnapshot",req=dict(coin=coin,interval=tf,startTime=start,endTime=now)))
    if not isinstance(raw,list):raise ValueError("Invalid fast snapshot")
    out={}
    for x in raw:
        try:
            t=int(x["t"]);o,h,l,c,v=map(float,(x["o"],x["h"],x["l"],x["c"],x["v"]))
            if t%step or t<start or t+step>now or min(o,h,l,c)<=0 or v<0 or not all(math.isfinite(z) for z in (o,h,l,c,v)) or h<max(o,l,c) or l>min(o,h,c):continue
            out[t]=(coin,tf,t,o,h,l,c,v)
        except (ValueError,TypeError,KeyError,OverflowError):continue
    return sorted(out.values(),key=lambda x:x[2])

def fast_features(b):
    out=[];ema=b[0][4];slow=ema
    for i,(t,o,h,l,c,v) in enumerate(b):
        ema+=(c-ema)*2/21;slow+=(c-slow)*2/61
        if i<60:out.append(None);continue
        prev=b[i-20:i]
        a=sum(max(b[k][2]-b[k][3],abs(b[k][2]-b[k-1][4]),abs(b[k][3]-b[k-1][4])) for k in range(i-14,i))/14
        vol=v/max(sum(x[5] for x in prev)/20,1e-12)
        ret=(c/b[i-3][4]-1)
        ret12=c/b[i-12][4]-1
        risk=max(1.7*a,.003*c)
        out.append(dict(atr=a,vol=vol,ret3=ret,ret12=ret12,ema=ema,slow=slow,risk=risk,body=(c-o)/max(a,1e-12),top=max(x[2] for x in b[i-8:i]),bottom=min(x[3] for x in b[i-8:i]),wick=(min(o,c)-l)/max(h-l,1e-12)))
    return out

def fast_hit(b,f,i,rule):
    q=f[i]
    if not q or q["atr"]<=0:return None
    t,o,h,l,c,v=b[i];a=q["atr"];risk=q["risk"]
    # Previous-bar ATR avoids suppressing the very shock under investigation.
    if risk/c>.04:return None
    if rule=="crash_momentum":
        if q["ret3"]<=-max(.006,2.4*a/c) and c<q["bottom"] and q["vol"]>=1.35 and c<o and q["ema"]<q["slow"]:return -1,risk
    elif rule=="short_retest":
        if q["ret12"]<=-.008 and q["ema"]<q["slow"] and b[i-1][4]>b[i-3][4] and c<b[i-1][3] and q["vol"]>=.85:return -1,risk
    elif rule=="selloff_reversal":
        # Price/volume proxy only: not actual liquidation-feed data.
        if q["ret12"]<=-.012 and l<q["bottom"]-.3*a and c>q["bottom"] and c>o and q["wick"]>=.35 and q["vol"]>=1.5:return 1,risk
    return None

def fast_trade(b,j,side,risk,step,fee,hold=12):
    if j+hold>len(b):return None
    entry=b[j][1];stop=entry-side*risk;target=entry+side*2*risk
    if min(entry,stop,target)<=0:return None
    for k in range(j,j+hold):
        t,o,h,l,c,v=b[k]
        if t!=b[j][0]+(k-j)*step:return None
        if (side>0 and l<=stop) or (side<0 and h>=stop):
            px=min(o,stop) if side>0 else max(o,stop);break
        if (side>0 and h>=target) or (side<0 and l<=target):
            px=target;break
    else:px=b[j+hold-1][4]
    return (side*(px-entry)-fee*(entry+px)-ODY_CARRY*entry)/risk,k

def fast_replay(b,f,rule,start,end,step,fee):
    vals=[];i=max(60,start)
    while i+13<=end:
        hit=fast_hit(b,f,i,rule)
        if hit and abs(b[i+1][1]-b[i][4])<=.5*hit[1]:
            result=fast_trade(b,i+1,*hit,step,fee)
            if result is not None:
                vals.append(result[0]);i=result[1]+1;continue
        i+=1
    wins=sum(x for x in vals if x>0);loss=-sum(x for x in vals if x<0)
    return dict(n=len(vals),r=round(sum(vals),3),pf=round(wins/loss,3) if loss>0 else None)

def fast_analyze(b,coin,tf):
    step=FAST_STEPS[tf]
    if len(b)<400:return dict(coin=coin,tf=tf,candles=len(b),models=[],hits=[],state="WARMUP")
    f=fast_features(b);q=f[-1];split=int(len(b)*.6);models=[];hits=[]
    for rule in FAST_RULES:
        train=fast_replay(b,f,rule,60,split,step,ODY_BASE)
        test=fast_replay(b,f,rule,split,len(b),step,ODY_BASE)
        stress=fast_replay(b,f,rule,split,len(b),step,ODY_STRESS)
        screen=train["n"]>=20 and test["n"]>=30 and train["r"]>0 and test["r"]>0 and (test["pf"] or 0)>=1.3 and stress["r"]>0
        models.append(dict(rule=rule,train=train,test=test,stress=stress,screen=screen))
        hit=fast_hit(b,f,len(b)-1,rule)
        if hit:
            side,risk=hit
            hits.append(dict(rule=rule,side="SHORT" if side<0 else "LONG",risk=risk,reference=b[-1][4],close=b[-1][0]+step,screen=screen))
    return dict(coin=coin,tf=tf,candles=len(b),close=b[-1][0]+step,models=models,hits=hits,state="RESEARCH",ret3_pct=round(q["ret3"]*100,3),ret12_pct=round(q["ret12"]*100,3),vol=round(q["vol"],2),trend="DOWN" if q["ema"]<q["slow"] else "UP")

def fast_observe(d,item,now,allow_new=True):
    # Every detected research trigger gets its own prospective simulation.
    # No historical trade is inserted into this journal.
    coin=item["coin"];tf=item["tf"];step=FAST_STEPS[tf]
    for e in d.execute("SELECT id,rule,entry_t,body FROM fast14_events WHERE coin=? AND tf=? AND state='PENDING'",(coin,tf)).fetchall():
        if now<e["entry_t"]+12*step:continue
        h=json.loads(e["body"]);rows=[tuple(x) for x in d.execute("SELECT t,o,h,l,c,v FROM fast14_bars WHERE coin=? AND tf=? AND t>=? AND t<? ORDER BY t",(coin,tf,e["entry_t"],e["entry_t"]+12*step))]
        if len(rows)<12 or rows[0][0]!=e["entry_t"]:
            # Allow for ingestion lag; distinguish missing data from a loss.
            if now>e["entry_t"]+30*step:d.execute("UPDATE fast14_events SET state='DATA_GAP' WHERE id=?",(e["id"],))
            continue
        if abs(rows[0][1]-h["reference"])>.5*h["risk"]:
            d.execute("UPDATE fast14_events SET state='SKIP_GAP' WHERE id=?",(e["id"],));continue
        trade=fast_trade(rows,0,-1 if h["side"]=="SHORT" else 1,h["risk"],step,.0025)
        if trade is None:d.execute("UPDATE fast14_events SET state='DATA_GAP' WHERE id=?",(e["id"],));continue
        d.execute("UPDATE fast14_events SET state='SETTLED',net_r=? WHERE id=?",(trade[0],e["id"]))
    if not allow_new or item.get("state")!="RESEARCH" or now-item.get("close",0)>=step:return
    for h in item["hits"]:
        if d.execute("SELECT 1 FROM fast14_events WHERE coin=? AND tf=? AND rule=? AND state='PENDING'",(coin,tf,h["rule"])).fetchone():continue
        # First complete bar beginning strictly after actual detection.
        entry_t=(now//step+1)*step
        ident=coin+":"+tf+":"+h["rule"]+":"+str(h["close"])
        d.execute("INSERT OR IGNORE INTO fast14_events VALUES(?,?,?,?,?,?, 'PENDING',NULL)",(ident,coin,tf,h["rule"],entry_t,json.dumps(h)))

def fast_state(d,odyssey):
    global FAST_NEXT
    d.executescript("""
    CREATE TABLE IF NOT EXISTS fast14_bars(coin TEXT,tf TEXT,t INTEGER,o REAL,h REAL,l REAL,c REAL,v REAL,PRIMARY KEY(coin,tf,t));
    CREATE TABLE IF NOT EXISTS fast14_status(coin TEXT,tf TEXT,attempt INTEGER,body TEXT,error TEXT,PRIMARY KEY(coin,tf));
    CREATE TABLE IF NOT EXISTS fast14_events(id TEXT PRIMARY KEY,coin TEXT,tf TEXT,rule TEXT,entry_t INTEGER,body TEXT,state TEXT,net_r REAL);
    """)
    crypto=[m for m in odyssey["markets"] if ":" not in m["coin"]]
    synced=[m for m in crypto if not m.get("stale")]
    down=sum(m.get("trend")=="DOWN" for m in synced)
    universe=list(dict.fromkeys([(m["coin"],"5m") for m in crypto]+[(c,"1m") for c in FAST_FIXED]))
    # Continue observing pending instruments even after they leave the top 20.
    pending=[(x[0],x[1]) for x in d.execute("SELECT DISTINCT coin,tf FROM fast14_events WHERE state='PENDING'")]
    work=list(dict.fromkeys(universe+pending))
    if time.monotonic()>=FAST_NEXT and time.monotonic()>=ODY_NEXT-20:
        FAST_NEXT=time.monotonic()+25
        attempts={(x["coin"],x["tf"]):x["attempt"] for x in d.execute("SELECT coin,tf,attempt FROM fast14_status")}
        batch=[]
        warm_1m=all(d.execute("SELECT 1 FROM fast14_bars WHERE coin=? AND tf='1m' LIMIT 1",(c,)).fetchone() for c in FAST_FIXED)
        for tf,limit in (("1m",3 if warm_1m else 1),("5m",3)):
            batch+=sorted([x for x in work if x[1]==tf],key=lambda x:attempts.get(x,0))[:limit]
        for coin,tf in batch:
            now=int(time.time()*1000);step=FAST_STEPS[tf];end=now-now%step
            try:
                last=d.execute("SELECT MAX(t) FROM fast14_bars WHERE coin=? AND tf=?",(coin,tf)).fetchone()[0]
                start=max(end-4500*step,last-3*step) if last else end-4500*step
                bars=fast_download(coin,tf,start,now)
                if not bars:raise ValueError("No closed fast bars")
                d.executemany("INSERT OR REPLACE INTO fast14_bars VALUES(?,?,?,?,?,?,?,?)",bars)
                d.execute("DELETE FROM fast14_bars WHERE coin=? AND tf=? AND t<?",(coin,tf,end-4500*step))
                old=d.execute("SELECT body FROM fast14_status WHERE coin=? AND tf=?",(coin,tf)).fetchone()
                item=json.loads(old[0]) if old and old[0] else None
                if not item or item.get("close")!=bars[-1][2]+step or item.get("cost_version")!=17:
                    b=[]
                    for x in d.execute("SELECT t,o,h,l,c,v FROM fast14_bars WHERE coin=? AND tf=? ORDER BY t",(coin,tf)):
                        if b and x[0]!=b[-1][0]+step:b=[]
                        b.append(tuple(x))
                    item=fast_analyze(b,coin,tf);item["cost_version"]=17
                item["received_ms"]=now
                fast_observe(d,item,int(time.time()*1000),(coin,tf) in universe)
                d.execute("INSERT OR REPLACE INTO fast14_status VALUES(?,?,?,?,NULL)",(coin,tf,now,json.dumps(item)))
            except (HTTPError,URLError,TimeoutError,OSError,ValueError,TypeError) as exc:
                d.execute("INSERT OR IGNORE INTO fast14_status VALUES(?,?,?,NULL,NULL)",(coin,tf,now))
                d.execute("UPDATE fast14_status SET attempt=?,error=? WHERE coin=? AND tf=?",(now,str(exc)[:120],coin,tf))
                if isinstance(exc,HTTPError) and exc.code==429:
                    FAST_NEXT=time.monotonic()+120;d.commit();break
            d.commit()
    now=int(time.time()*1000);markets=[]
    for coin,tf in universe:
        row=d.execute("SELECT body,error FROM fast14_status WHERE coin=? AND tf=?",(coin,tf)).fetchone()
        item=json.loads(row[0]) if row and row[0] else dict(coin=coin,tf=tf,state="WAITING",models=[],hits=[],candles=0)
        if item.get("cost_version")!=17:item=dict(coin=coin,tf=tf,state="WAITING",models=[],hits=[],candles=0)
        item["error"]=row[1] if row else None
        item["stale"]=bool(item["error"]) or now-item.get("close",0)>=FAST_STEPS[tf]
        if item["stale"]:item["hits"]=[]
        markets.append(item)
    journal=[dict(rule=x[0],tf=x[1],state=x[2],n=x[3],net_r=round(x[4] or 0,3)) for x in d.execute("SELECT rule,tf,state,COUNT(*),SUM(net_r) FROM fast14_events GROUP BY rule,tf,state")]
    raw=sum(len(m.get("candidates",[])) for m in odyssey["markets"])
    return dict(mode="RESEARCH_ONLY",updated_ms=now,breadth=dict(down=down,total=len(synced),expected=len(crypto)),legacy_raw=raw,legacy_setups=len(odyssey["scanner"]["setups"]),markets=markets,journal=journal,ready=sum(m["state"]=="RESEARCH" for m in markets),fresh=sum(not m["stale"] for m in markets),models=sum(len(m["models"]) for m in markets),screened=sum(mo["screen"] for m in markets for mo in m["models"]),hits=sum(len(m["hits"]) for m in markets),limitations="5m top-20 rotation, 1m BTC/ETH/SOL rotation; not tick streaming. Closed candles only, short rolling history, selection bias, independent paper observations not portfolio results. No real liquidation data. No orders or Telegram research alerts from V14. Research is shown on the website only.")



# V14.1: fixed major-coin basket, one hypothetical position at a time.
# Separate from scanner setups and Telegram; no threshold fitting.
B14_CORE=("BTC","ETH","SOL","XRP","DOGE")
B14_CACHE={}
B14_RULES=("breadth_follow","breadth_retest")
def breadth14_pick(b,features,i,rule):
    returns=[b[c][i][4]/b[c][i-4][4]-1 for c in B14_CORE]
    trends=[features[c][i]["ema"]<features[c][i]["slow"] for c in B14_CORE]
    if sum(trends)<4 or sum(x<0 for x in returns)<4:return None
    median=statistics.median(returns)
    if median>-.005:return None
    possible=[]
    for c in B14_CORE:
        rows=b[c];q=features[c][i];t,o,h,l,px,v=rows[i];a=q["atr"]
        if a<=0 or q["ema"]>=q["slow"]:continue
        risk=max(1.8*a,.006*px)
        if risk/px>.035:continue
        if rule=="breadth_follow":
            if median>-.01 or px>=q["bottom"] or q["vol"]<1.1 or q["ret3"]>-.005 or px>=o:continue
        else:
            if q["ret12"]>-.01 or rows[i-1][4]<=rows[i-3][4] or px>=rows[i-1][3] or q["vol"]<.8:continue
        # Lowest recent return per unit of prior volatility.
        possible.append((q["ret12"]/(a/px),c,risk))
    if not possible:return None
    _,c,risk=min(possible)
    return c,risk

def breadth14_replay(b,features,rule,start,end,fee):
    i=max(60,start);vals=[];equity=peak=dd=0.;last=None;positive=negative=0
    while i+17<=end:
        hit=breadth14_pick(b,features,i,rule)
        if hit:
            coin,risk=hit;rows=b[coin]
            if abs(rows[i+1][1]-rows[i][4])<=.5*risk:
                trade=fast_trade(rows,i+1,-1,risk,ODY_STEP,fee,16)
                if trade is not None:
                    net,k=trade;vals.append(net);equity+=net;peak=max(peak,equity);dd=max(dd,peak-equity)
                    positive+=net>0;negative+=net<0;last=rows[k][0]+ODY_STEP;i=k+1;continue
        i+=1
    wins=sum(x for x in vals if x>0);loss=-sum(x for x in vals if x<0)
    return dict(n=len(vals),r=round(equity,3),pf=round(wins/loss,3) if loss>0 else None,drawdown_r=round(dd,3),wins=positive,losses=negative,last_exit=last)

def breadth14_state(d,odyssey):
    global B14_CACHE
    ready={m["coin"]:m for m in odyssey["markets"] if not m.get("stale")}
    if not all(c in ready for c in B14_CORE):return dict(state="WAITING",models=[],reason="Fixed five-coin basket incomplete")
    closes={ready[c]["close_ms"] for c in B14_CORE}
    if len(closes)!=1:return dict(state="WAITING",models=[],reason="Waiting for synchronized closes")
    close=next(iter(closes))
    if B14_CACHE.get("close")==close:return B14_CACHE
    data={c:{x[0]:tuple(x) for x in d.execute("SELECT t,o,h,l,c,v FROM ody_bars WHERE coin=? ORDER BY t",(c,))} for c in B14_CORE}
    common=sorted(set.intersection(*(set(data[c]) for c in B14_CORE)))
    times=[]
    for t in common:
        if times and t!=times[-1]+ODY_STEP:times=[]
        times.append(t)
    if len(times)<400 or times[-1]+ODY_STEP!=close:return dict(state="WAITING",models=[],reason="Insufficient synchronized history")
    b={c:[data[c][t] for t in times] for c in B14_CORE}
    fs={c:fast_features(b[c]) for c in B14_CORE};n=len(times);split=int(n*.6);models=[]
    for rule in B14_RULES:
        train=breadth14_replay(b,fs,rule,60,split,ODY_BASE)
        test=breadth14_replay(b,fs,rule,split,n,ODY_BASE)
        stress=breadth14_replay(b,fs,rule,split,n,ODY_STRESS)
        screen=train["n"]>=20 and test["n"]>=30 and train["r"]>0 and test["r"]>0 and (test["pf"] or 0)>=1.3 and stress["r"]>0
        models.append(dict(rule=rule,train=train,test=test,stress=stress,screen=screen))
    B14_CACHE=dict(state="RESEARCH",close=close,candles=n,basket=list(B14_CORE),models=models,limitations="Fixed current five-major basket, synchronized closed 15m bars, one hypothetical position at a time, next-open entry, 16-bar hold, costs assumed, historical test only.")
    return B14_CACHE



# User-requested live research notifications: no order instructions, no sizing.
FAST_TG_NEXT=0.
def fast14_telegram(d,odyssey):
    global FAST_TG_NEXT
    status=dict(enabled=True,state="WAITING_FOR_PAIR",activation="PENDING",sent=0,failed=0,mode="LIVE_RESEARCH_ALERTS",automatic_orders=False)
    token=os.environ.get("TELEGRAM_BOT_TOKEN","").strip()
    code=os.environ.get("TELEGRAM_PAIR_CODE","").strip()
    if not token or not code:return status
    ident=hashlib.sha256((token+"\0"+code).encode()).hexdigest()
    pair=d.execute("SELECT chat,confirmed FROM tg_pair_v1 WHERE k=?",(ident,)).fetchone()
    if not pair or not pair["chat"] or not pair["confirmed"]:return status
    chat=pair["chat"];status["state"]="ACTIVE"
    d.execute("CREATE TABLE IF NOT EXISTS fast14_tg(k TEXT,id TEXT,attempt INTEGER,state TEXT,PRIMARY KEY(k,id))")
    count=dict(d.execute("SELECT state,COUNT(*) FROM fast14_tg WHERE k=? AND id<>'activation-v14.2' GROUP BY state",(ident,)).fetchall())
    status["sent"]=count.get("SENT",0);status["failed"]=count.get("FAILED",0)+count.get("ATTEMPTED",0)
    row=d.execute("SELECT state FROM fast14_tg WHERE k=? AND id='activation-v14.2'",(ident,)).fetchone()
    status["activation"]=row[0] if row else "PENDING"
    if time.monotonic()<FAST_TG_NEXT:return status
    FAST_TG_NEXT=time.monotonic()+25
    if odyssey.get("telegram",{}).get("state")!="PAIRED":return status
    now=int(time.time()*1000);f=odyssey.get("fast14",{})
    if not row:
        eid="activation-v14.2"
        message="✅ Odyssey V14.2 – Live-Crash-Radar aktiv.\n1m BTC/ETH/SOL und 5m Top 20. Neue Muster erscheinen als Forschungsalarm, nicht als Kauf-/Verkaufssignal. Keine automatischen Orders. Bestehende experimentelle Signale bleiben separat.\nhttps://solana-edge-mobile.vercel.app/lab.html#crash-lab"
    else:
        if f.get("error") or now-f.get("updated_ms",0)>120000:return status
        last=d.execute("SELECT MAX(attempt) FROM fast14_tg WHERE k=? AND id<>'activation-v14.2'",(ident,)).fetchone()[0]
        if last and now-last<600000:return status
        candidates=[]
        for m in f.get("markets",[]):
            if m.get("stale") or m.get("error"):continue
            for h in m.get("hits",[]):
                step=FAST_STEPS.get(m["tf"],0)
                if not step or not 0<=now-h["close"]<step:continue
                eid=m["coin"]+":"+m["tf"]+":"+h["rule"]+":"+str(h["close"])
                if d.execute("SELECT 1 FROM fast14_tg WHERE k=? AND id=?",(ident,eid)).fetchone():continue
                candidates.append((bool(h["screen"]),abs(m.get("ret3_pct",0)),eid,m,h))
        if not candidates:return status
        _,_,eid,m,h=max(candidates,key=lambda x:(x[0],x[1],x[2]))
        name={"crash_momentum":"Crash Momentum","short_retest":"Short Retest","selloff_reversal":"Selloff Reversal"}.get(h["rule"],h["rule"])
        message=("🔎 V14.2 LIVE-FORSCHUNGSALARM – KEIN HANDELSSIGNAL\n"
                 +m["coin"]+" | "+m["tf"]+" | "+name+"\n"
                 +"Beobachtete Richtung: "+h["side"]+"\n"
                 +"Kerzenschluss: "+dt.datetime.fromtimestamp(h["close"]/1000,dt.timezone.utc).strftime("%H:%M UTC")+"\n"
                 +"Historischer Vorfilter: "+("bestanden, nicht unabhängig validiert" if h["screen"] else "NICHT bestanden")+"\n"
                 +"Nur Marktbeobachtung/Paper-Test. Keine Orderanweisung.\nhttps://solana-edge-mobile.vercel.app/lab.html#crash-lab")
    d.execute("INSERT INTO fast14_tg VALUES(?,?,?,'ATTEMPTED')",(ident,eid,now));d.commit()
    try:
        tg_call(token,"sendMessage",dict(chat_id=chat,text=message,link_preview_options={"is_disabled":True}))
        result="SENT"
    except RuntimeError:
        result="FAILED";FAST_TG_NEXT=time.monotonic()+120;status["state"]="DELIVERY_ERROR"
    d.execute("UPDATE fast14_tg SET state=? WHERE k=? AND id=?",(result,ident,eid));d.commit()
    if eid=="activation-v14.2":status["activation"]=result
    elif result=="SENT":status["sent"]+=1
    else:status["failed"]+=1
    return status



# V15: pre-specified hypotheses on synchronized major-coin baskets.
# Research only; never route historical selection into Telegram automatically.
V15_COINS=("BTC","ETH","SOL")
V15_RULES=("regime_breakout","trend_pullback","liquidity_reversal","btc_lead_lag","relative_strength")
V15_CACHE={}
V15_NEXT=0.
FAST_STEPS["1h"]=3600000

def v15_features(b,step):
    h=3600000//step
    out=[];fast=slow=b[0][4]
    for i,(t,o,hi,lo,c,v) in enumerate(b):
        fast+=(c-fast)*2/(12*h+1);slow+=(c-slow)*2/(48*h+1)
        if i<72*h:out.append(None);continue
        prev=b[i-24*h:i]
        a=sum(max(b[k][2]-b[k][3],abs(b[k][2]-b[k-1][4]),abs(b[k][3]-b[k-1][4])) for k in range(i-6*h,i))/(6*h)
        vol=v/max(sum(x[5] for x in prev)/len(prev),1e-12)
        sigma=statistics.pstdev([math.log(b[k][4]/b[k-1][4]) for k in range(i-48*h,i)])
        scale=max(sigma*math.sqrt(6*h),.0025)
        out.append(dict(fast=fast,slow=slow,atr=a,vol=vol,r1=math.log(c/b[i-h][4]),r6=math.log(c/b[i-6*h][4]),r24=math.log(c/b[i-24*h][4]),r72=math.log(c/b[i-72*h][4]),z6=math.log(c/b[i-6*h][4])/scale,scale=scale,top=max(x[2] for x in prev),bottom=min(x[3] for x in prev)))
    return out

def v15_pick(b,f,i,rule,step):
    h=3600000//step
    if any(f[c][i] is None for c in V15_COINS):return None
    bt=f["BTC"][i];market=statistics.median(f[c][i]["r24"] for c in V15_COINS)
    possible=[]
    for coin in V15_COINS:
        rows=b[coin];q=f[coin][i];t,o,hi,lo,c,v=rows[i]
        a=q["atr"];risk=max(1.8*a,.006*c)
        if a<=0 or risk/c>.045:continue
        side=0;score=0.
        trend=1 if q["fast"]>q["slow"] else -1
        if rule=="regime_breakout":
            if trend>0 and market>.005 and c>q["top"] and q["vol"]>=1.15:side=1
            if trend<0 and market<-.005 and c<q["bottom"] and q["vol"]>=1.15:side=-1
            score=abs(q["r24"])/q["scale"]
        elif rule=="trend_pullback":
            if trend>0 and q["r72"]>.02 and q["r6"]<-.003 and c>rows[i-1][2] and market>0:side=1
            if trend<0 and q["r72"]<-.02 and q["r6"]>.003 and c<rows[i-1][3] and market<0:side=-1
            score=abs(q["r72"])/q["scale"]
        elif rule=="liquidity_reversal":
            if abs(q["z6"])>=2 and q["vol"]<=.9 and abs(market)<.035:
                if q["z6"]<0 and c>o:side=1
                if q["z6"]>0 and c<o:side=-1
            score=abs(q["z6"])
        elif rule=="btc_lead_lag" and coin!="BTC":
            # Lagged BTC shock, current altcoin response; no future information.
            prev=f["BTC"][i-h]
            if prev is None:continue
            shock=prev["r6"];gap=shock-q["r6"]
            if shock>=.012 and gap>=.009 and bt["r1"]>=0 and q["r1"]>0:side=1
            if shock<=-.012 and gap<=-.009 and bt["r1"]<=0 and q["r1"]<0:side=-1
            score=abs(gap)/q["scale"]
        elif rule=="relative_strength":
            if (t+step)%14400000:continue
            rel=q["r24"]-market
            if market>=.01 and rel>=.006 and trend>0:side=1
            if market<=-.01 and rel<=-.006 and trend<0:side=-1
            score=abs(rel)/q["scale"]
        if side:possible.append((score,coin,side,risk))
    if not possible:return None
    _,coin,side,risk=max(possible)
    return coin,side,risk

def v15_replay(b,signals,start,end,step,fee):
    h=3600000//step;hold=8*h;i=start;vals=[];eq=peak=dd=0.;longs=shorts=0
    while i+hold+1<=end:
        hit=signals[i]
        if hit:
            coin,side,risk=hit;rows=b[coin]
            if i+1<len(rows) and abs(rows[i+1][1]-rows[i][4])<=.5*risk:
                trade=fast_trade(rows,i+1,side,risk,step,fee,hold)
                if trade is not None:
                    net,k=trade;vals.append(net);eq+=net;peak=max(peak,eq);dd=max(dd,peak-eq)
                    longs+=side>0;shorts+=side<0;i=k+1;continue
        i+=1
    wins=sum(x for x in vals if x>0);loss=-sum(x for x in vals if x<0)
    return dict(n=len(vals),r=round(eq,3),pf=round(wins/loss,3) if loss>0 else None,drawdown_r=round(dd,3),longs=longs,shorts=shorts,win_pct=round(100*sum(x>0 for x in vals)/len(vals),1) if vals else None)

def v15_analyze(d,tf,now):
    step=3600000 if tf=="1h" else ODY_STEP
    source="v15_bars" if tf=="1h" else "ody_bars"
    data={c:{x[0]:tuple(x) for x in d.execute("SELECT t,o,h,l,c,v FROM "+source+" WHERE coin=? ORDER BY t",(c,))} for c in V15_COINS}
    common=sorted(set.intersection(*(set(data[c]) for c in V15_COINS)))
    times=[]
    for t in common:
        if times and t!=times[-1]+step:times=[]
        times.append(t)
    times=times[-4500:];n=len(times)
    if n<1000:return dict(tf=tf,state="WAITING",candles=n,models=[])
    close=times[-1]+step
    if V15_CACHE.get(tf,{}).get("close")==close:return V15_CACHE[tf]
    b={c:[data[c][t] for t in times] for c in V15_COINS};f={c:v15_features(b[c],step) for c in V15_COINS}
    a=n//2;z=3*n//4;models=[]
    for rule in V15_RULES:
        signals=[v15_pick(b,f,i,rule,step) for i in range(n)]
        train=v15_replay(b,signals,0,a,step,ODY_BASE)
        validation=v15_replay(b,signals,a,z,step,ODY_BASE)
        test=v15_replay(b,signals,z,n,step,ODY_BASE)
        stress_v=v15_replay(b,signals,a,z,step,ODY_STRESS)
        stress_t=v15_replay(b,signals,z,n,step,ODY_STRESS)
        screen=train["n"]>=20 and min(validation["n"],test["n"])>=15 and all(x["r"]>0 for x in (train,validation,test,stress_v,stress_t)) and min(validation["pf"] or 0,test["pf"] or 0)>=1.25
        models.append(dict(rule=rule,train=train,validation=validation,test=test,stress_validation=stress_v,stress_test=stress_t,screen=screen))
    result=dict(tf=tf,state="RESEARCH",close=close,start=times[0],candles=n,models=models)
    V15_CACHE[tf]=result
    # Freeze first evaluation so rolling-window improvements cannot overwrite initial results.
    d.execute("INSERT OR IGNORE INTO v15_initial_v3 VALUES(?,?,?)",(tf,now,json.dumps(result)));d.commit()
    return result

def v15_state(d):
    global V15_NEXT
    d.executescript("""
    CREATE TABLE IF NOT EXISTS v15_bars(coin TEXT,t INTEGER,o REAL,h REAL,l REAL,c REAL,v REAL,PRIMARY KEY(coin,t));
    CREATE TABLE IF NOT EXISTS v15_import(coin TEXT PRIMARY KEY,attempt INTEGER,error TEXT);
    CREATE TABLE IF NOT EXISTS v15_initial_v3(tf TEXT PRIMARY KEY,created INTEGER,body TEXT);
    """)
    now=int(time.time()*1000);step=3600000
    if time.monotonic()>=V15_NEXT:
        V15_NEXT=time.monotonic()+45
        attempts={x["coin"]:x["attempt"] for x in d.execute("SELECT coin,attempt FROM v15_import")}
        coin=min(V15_COINS,key=lambda c:attempts.get(c,0))
        end=now-now%step
        try:
            last=d.execute("SELECT MAX(t) FROM v15_bars WHERE coin=?",(coin,)).fetchone()[0]
            start=max(end-4500*step,last-3*step) if last else end-4500*step
            if not last or last+step<end:
                data=fast_download(coin,"1h",start,now)
                if not data:raise ValueError("No closed hourly bars")
                d.executemany("INSERT OR REPLACE INTO v15_bars VALUES(?,?,?,?,?,?,?)",[(x[0],*x[2:]) for x in data])
                d.execute("DELETE FROM v15_bars WHERE coin=? AND t<?",(coin,end-4500*step))
            d.execute("INSERT OR REPLACE INTO v15_import VALUES(?,?,NULL)",(coin,now))
        except (HTTPError,URLError,TimeoutError,OSError,ValueError,TypeError) as exc:
            d.execute("INSERT OR REPLACE INTO v15_import VALUES(?,?,?)",(coin,now,str(exc)[:100]))
            if isinstance(exc,HTTPError) and exc.code==429:V15_NEXT=time.monotonic()+180
        d.commit()
    results=[v15_analyze(d,tf,now) for tf in ("15m","1h")]
    feeds=[dict(coin=c,candles=d.execute("SELECT COUNT(*) FROM v15_bars WHERE coin=?",(c,)).fetchone()[0],error=next((x[0] for x in d.execute("SELECT error FROM v15_import WHERE coin=?",(c,))),None)) for c in V15_COINS]
    initial={x[0]:json.loads(x[1]) for x in d.execute("SELECT tf,body FROM v15_initial_v3")}
    return dict(mode="RESEARCH_ONLY",updated_ms=now,feeds=feeds,results=results,initial=initial,screened=sum(m["screen"] for q in results for m in q["models"]),limitations="Fixed BTC/ETH/SOL basket; 50/25/25 chronological splits; next-open entry, one position per model, 8h maximum hold, 2R target; official crypto taker 0.04% plus assumed 0.02% execution per side; stress 0.10% total per side; 0.02% carry. Short rolling samples, no independent validation, no live orders or notifications.")



# V16: execution-cost attribution + historical funding as a distinct feature.
# Hypotheses frozen, no automatic promotion. Hourly rates from public Hyperliquid.
V16_NEXT=0.
V16_CACHE={}
V16_RULES=("crowding_trend","crowding_reversal","funding_regime")
V16_H=3600000

def v16_costs(q):
    result=[]
    for group in q.get("results",[]):
        for m in group.get("models",[]):
            net=m["test"]["r"];stress=m["stress_test"]["r"]
            # Identical trades, linear execution fee; carry allowance remains.
            before=net+(net-stress)*ODY_BASE/(ODY_STRESS-ODY_BASE)
            result.append(dict(tf=group["tf"],rule=m["rule"],n=m["test"]["n"],before_execution=round(before,3),execution_cost_r=round(before-net,3),net=net,stress=stress,break_even_side_pct=round(100*ODY_BASE*before/(before-net),4) if before>0 and before-net>0 else None))
    return result

def v16_fetch(d,coin,start,end):
    raw=ody_info(dict(type="fundingHistory",coin=coin,startTime=start,endTime=end))
    if not isinstance(raw,list):raise ValueError("Invalid funding history")
    rows={}
    for x in raw:
        try:
            t=int(x["time"]);rate=float(x["fundingRate"])
            hour=t-t%V16_H
            if x.get("coin")!=coin or not start<=t<=end or t-hour>120000 or not math.isfinite(rate) or abs(rate)>.05:continue
            rows[hour]=(coin,hour,rate)
        except (ValueError,TypeError,KeyError):continue
    if not rows:raise ValueError("No funding rows")
    d.executemany("INSERT OR REPLACE INTO v16_rates VALUES(?,?,?)",rows.values())
    return len(rows)

def v16_signals(b,f,rates,rule):
    result=[]
    for i,t in enumerate([x[0] for x in b["BTC"]]):
        if i<168 or any(f[c][i] is None for c in V15_COINS):
            result.append(None);continue
        market=statistics.median(f[c][i]["r24"] for c in V15_COINS)
        choices=[]
        for c in V15_COINS:
            hist=[rates[c].get(t-j*V16_H) for j in range(1,169)]
            rate=rates[c].get(t)
            if rate is None or any(x is None for x in hist):continue
            sd=max(statistics.pstdev(hist),.000015)
            z=(rate-statistics.mean(hist))/sd
            q=f[c][i];px=b[c][i][4];a=q["atr"]
            if a<=0:continue
            risk=max(2.2*a,.009*px)
            if risk/px>.06:continue
            side=0
            # Rate at start of signal candle; known before its close.
            if rule=="crowding_trend":
                if z>=1.8 and market<-.01 and q["r24"]<0:side=-1
                if z<=-1.8 and market>.01 and q["r24"]>0:side=1
            elif rule=="crowding_reversal":
                if z>=2 and q["r6"]>.008 and px<b[c][i][1]:side=-1
                if z<=-2 and q["r6"]<-.008 and px>b[c][i][1]:side=1
            elif rule=="funding_regime":
                if z<=-1.8 and market<-.01 and q["fast"]<q["slow"]:side=-1
                if z<=-1.8 and market>.01 and q["fast"]>q["slow"]:side=1
            if side:choices.append((abs(z),c,side,risk))
        if choices:
            _,c,side,risk=max(choices);result.append((c,side,risk))
        else:result.append(None)
    return result

def v16_replay(b,rates,signals,start,end):
    i=max(168,start);vals=[[],[],[]];hold=24
    while i+hold+1<=end:
        hit=signals[i]
        if not hit:i+=1;continue
        c,side,risk=hit;rows=b[c];j=i+1
        entry=rows[j][1];stop=entry-side*risk;target=entry+side*2*risk
        if abs(entry-rows[i][4])>.5*risk or min(entry,stop,target)<=0:i+=1;continue
        for k in range(j,j+hold):
            t,o,h,l,px,v=rows[k]
            if (side>0 and l<=stop) or (side<0 and h>=stop):
                exitp=min(o,stop) if side>0 else max(o,stop);break
            if (side>0 and h>=target) or (side<0 and l<=target):
                exitp=target;break
        else:exitp=rows[k][4]
        payments=[];missing=False
        for n in range(j,k+1):
            t,o,*_=rows[n];rate=rates[c].get(t)
            if rate is None:missing=True;break
            pay=side*rate*o
            # Entry/exit hour boundary uncertainty: charge adverse only.
            payments.append(max(pay,0.) if n in (j,k) else pay)
        if missing:i=k+1;continue
        gross=(side*(exitp-entry)-sum(payments))/risk
        for fee,arr in zip((0.,ODY_BASE,ODY_STRESS),vals):arr.append(gross-fee*(entry+exitp)/risk)
        i=k+1
    def met(arr):
        eq=peak=dd=0.
        for r in arr:eq+=r;peak=max(peak,eq);dd=max(dd,peak-eq)
        wins=sum(x for x in arr if x>0);loss=-sum(x for x in arr if x<0)
        return dict(n=len(arr),r=round(eq,3),pf=round(wins/loss,3) if loss else None,dd=round(dd,3))
    return dict(before=met(vals[0]),net=met(vals[1]),stress=met(vals[2]))

def v16_state(d,q):
    global V16_NEXT
    d.executescript("""
    CREATE TABLE IF NOT EXISTS v16_rates(coin TEXT,t INTEGER,rate REAL,PRIMARY KEY(coin,t));
    CREATE TABLE IF NOT EXISTS v16_pages(coin TEXT,start INTEGER,end INTEGER,n INTEGER,PRIMARY KEY(coin,start,end));
    CREATE TABLE IF NOT EXISTS v16_context(coin TEXT,t INTEGER,funding REAL,oi REAL,mark REAL,premium REAL,PRIMARY KEY(coin,t));
    CREATE TABLE IF NOT EXISTS v16_first_cost17(id TEXT PRIMARY KEY,body TEXT);
    """)
    now=int(time.time()*1000);end=now-now%V16_H
    errors=[]
    if time.monotonic()>=V16_NEXT:
        V16_NEXT=time.monotonic()+45
        # Backfill newest 500-hour block first; no lookahead, no rate imputation.
        for c in V15_COINS:
            bounds=d.execute("SELECT MIN(t),MAX(t) FROM v15_bars WHERE coin=?",(c,)).fetchone()
            if bounds[0] is None:continue
            earliest=bounds[0];latest=bounds[1]
            lower,upper=d.execute("SELECT MIN(t),MAX(t) FROM v16_rates WHERE coin=?",(c,)).fetchone()
            if upper is None:start=max(earliest,latest-479*V16_H);stop=latest+120000
            elif upper<latest:start=upper+V16_H;stop=min(latest,start+479*V16_H)+120000
            elif lower>earliest:start=max(earliest,lower-480*V16_H);stop=lower-1
            else:continue
            # Recorded page boundaries avoid an endless retry on missing edge hours.
            if d.execute("SELECT 1 FROM v16_pages WHERE coin=? AND start=? AND end=?",(c,start,stop)).fetchone():
                errors.append(c+": incomplete edge");continue
            try:
                n=v16_fetch(d,c,start,stop)
                d.execute("INSERT OR IGNORE INTO v16_pages VALUES(?,?,?,?)",(c,start,stop,n));d.commit()
            except (HTTPError,URLError,TimeoutError,OSError,ValueError,TypeError) as exc:
                errors.append(c+": "+str(exc)[:80])
                if isinstance(exc,HTTPError) and exc.code==429:V16_NEXT=time.monotonic()+180;break
        # Record real-time open interest and predicted funding for future research.
        try:
            meta,ctx=ody_info(dict(type="metaAndAssetCtxs"))
            sample=now-now%300000
            for a,x in zip(meta["universe"],ctx):
                c=a["name"]
                if c not in V15_COINS:continue
                try:
                    v=tuple(float(x[k]) for k in ("funding","openInterest","markPx","premium"))
                    if all(math.isfinite(z) for z in v) and v[1]>=0 and v[2]>0:
                        d.execute("INSERT OR IGNORE INTO v16_context VALUES(?,?,?,?,?,?)",(c,sample,*v))
                except (KeyError,ValueError,TypeError):continue
            d.commit()
        except (HTTPError,URLError,TimeoutError,OSError,ValueError,TypeError,KeyError) as exc:errors.append("context: "+str(exc)[:80])
    feeds=[];data={};rates={}
    for c in V15_COINS:
        data[c]={x[0]:tuple(x) for x in d.execute("SELECT t,o,h,l,c,v FROM v15_bars WHERE coin=? ORDER BY t",(c,))}
        rates[c]=dict(d.execute("SELECT t,rate FROM v16_rates WHERE coin=? ORDER BY t",(c,)).fetchall())
        matched=sum(t in rates[c] for t in data[c])
        latest=d.execute("SELECT t,funding,oi,mark,premium FROM v16_context WHERE coin=? ORDER BY t DESC LIMIT 1",(c,)).fetchone()
        feeds.append(dict(coin=c,price_rows=len(data[c]),matched=matched,rate_rows=len(rates[c]),context_count=d.execute("SELECT COUNT(*) FROM v16_context WHERE coin=?",(c,)).fetchone()[0],context=dict(t=latest[0],funding=latest[1],oi=latest[2],mark=latest[3],premium=latest[4]) if latest else None))
    common=sorted(set.intersection(*(set(data[c]) for c in V15_COINS),*(set(rates[c]) for c in V15_COINS)))
    # Use most recent contiguous joint sample. Any missing hour breaks the window.
    times=[]
    for t in common:
        if times and t!=times[-1]+V16_H:times=[]
        times.append(t)
    n=len(times);models=[]
    if n>=1000:
        key=(times[0],times[-1],n)
        if V16_CACHE.get("key")==key:models=V16_CACHE["models"]
        else:
            b={c:[data[c][t] for t in times] for c in V15_COINS}
            f={c:v15_features(b[c],V16_H) for c in V15_COINS}
            for rule in V16_RULES:
                sig=v16_signals(b,f,rates,rule)
                train=v16_replay(b,rates,sig,0,n//2);valid=v16_replay(b,rates,sig,n//2,3*n//4);test=v16_replay(b,rates,sig,3*n//4,n)
                screen=n>=4000 and train["net"]["n"]>=20 and min(valid["net"]["n"],test["net"]["n"])>=15 and all(x["net"]["r"]>0 and x["stress"]["r"]>0 for x in (train,valid,test)) and min(valid["net"]["pf"] or 0,test["net"]["pf"] or 0)>=1.25
                models.append(dict(rule=rule,train=train,validation=valid,test=test,screen=screen))
            V16_CACHE.update(key=key,models=models)
            if n>=4000:d.execute("INSERT OR IGNORE INTO v16_first_cost17 VALUES('baseline',?)",(json.dumps(dict(start=times[0],end=times[-1],n=n,models=models)),));d.commit()
    return dict(mode="RESEARCH_ONLY",updated_ms=now,feeds=feeds,errors=errors,matched_contiguous=n,models=models,screened=sum(m["screen"] for m in models),costs=v16_costs(q),limitations="Funding history from Hyperliquid; funding settlement approximated by hourly opens; published crypto taker fees plus estimated execution; actual fills not verified. Context snapshots are newly collected, no historic open interest backtest. Partial funding tests are provisional; no signal promotion.")


# V18: per-coin market profiles, regime router and idiosyncratic shock research.
# News and order-book observations are collected prospectively; never backfilled
# using the time an article claims to have been published.
import xml.etree.ElementTree as V18_XML
from email.utils import parsedate_to_datetime as v18_rss_date
V18_CACHE={}
V18_BOOK_NEXT=0.
V18_NEWS_NEXT=0.
V18_META_NEXT=0.
V18_META={}
V18_MEME={"DOGE","kPEPE","PEPE","TRUMP","PUMP","FARTCOIN","WIF","kBONK","kSHIB","PENGU","SPX"}
V18_MAJOR={"BTC","ETH"}
V18_ALT={"SOL","XRP","BNB","LINK","NEAR","SUI","ADA","AVAX","DOT","LTC","BCH","ATOM","UNI","APT"}
V18_FEEDS=(
    ("Federal Reserve","https://www.federalreserve.gov/feeds/press_monetary.xml","macro"),
    ("Ethereum Foundation","https://blog.ethereum.org/en/feed.xml","ETH"),
    ("CoinDesk","https://www.coindesk.com/arc/outboundfeeds/rss/?outputType=xml","media"),
    ("Bitcoin.com News","https://news.bitcoin.com/feed/","media"),
)
V18_ALIASES={"BTC":r"\bbitcoin\b|\bBTC\b","ETH":r"\bethereum\b|\bETH\b","SOL":r"\bsolana\b","XRP":r"\bXRP\b|\bripple\b","BNB":r"\bBNB\b","LINK":r"\bchainlink\b","NEAR":r"\bnear protocol\b","SUI":r"\bsui blockchain\b|\bSUI token\b","DOGE":r"\bdogecoin\b|\bDOGE\b","kPEPE":r"\bpepe coin\b|\bPEPE token\b","TRUMP":r"\btrump coin\b|\bTRUMP token\b|\btrump memecoin\b","PUMP":r"\bpump\.fun\b|\bPUMP token\b","HYPE":r"\bhyperliquid\b|\bHYPE token\b","ZEC":r"\bzcash\b|\bZEC\b","XMR":r"\bmonero\b|\bXMR\b","LIT":r"\blighter protocol\b|\bLIT token\b","ZRO":r"\blayerzero\b|\bZRO\b","ENA":r"\bethena\b|\bENA\b","UNI":r"\buniswap\b|\bUNI token\b","VVV":r"\bvenice ai\b|\bVVV token\b","ADA":r"\bcardano\b|\bADA token\b","MON":r"\bmonad\b|\bMON token\b"}
V18_RULES=("adaptive_router","relative_shock_follow","relative_shock_fade")
def v18_group(coin):
    return "MAJOR" if coin in V18_MAJOR else "MEME" if coin in V18_MEME else "ALT" if coin in V18_ALT else "SPECIAL" if ":" not in coin else "MACRO"

def v18_contiguous(rows,step):
    b=[]
    for r in rows:
        r=tuple(r)
        if b and r[0]!=b[-1][0]+step:b=[]
        b.append(r)
    return b

def v18_features(b,btc,coin,step):
    # Rolling sufficient statistics; each window ends before the current return.
    day=86400000//step;n=len(b);out=[None]*n
    rr=[0.]+[math.log(b[i][4]/b[i-1][4]) for i in range(1,n)]
    br=[btc.get(x[0]) for x in b]
    prefix=[[0.] for _ in range(7)]
    for i,r in enumerate(rr):
        x=br[i] if br[i] is not None else 0.
        vals=(r,r*r,x,x*x,r*x,0. if br[i] is not None else 1.,b[i][4]*b[i][5])
        for p,v in zip(prefix,vals):p.append(p[-1]+v)
    f=ody_features(b) if step==ODY_STEP else None
    ff=fast_features(b)
    for i in range(max(day,101),n):
        q=ff[i];r=rr[i];p=b[i][4]
        if q is None or q["atr"]<=0:continue
        sy,syy,sx,sxx,sxy,missing,_=(pfx[i]-pfx[i-day] for pfx in prefix)
        mu=sy/day;var_y=max(0.,syy/day-mu*mu);vol=math.sqrt(var_y)
        beta=corr=z=None
        if br[i] is not None and missing==0:
            mx=sx/day;var_x=max(0.,sxx/day-mx*mx)
            if var_x>1e-14:
                cov=sxy/day-mu*mx
                beta=cov/var_x
                corr=max(-1.,min(1.,cov/max(math.sqrt(var_x*var_y),1e-12)))
                residual_var=max(0.,var_y-cov*cov/var_x)
                z=(r-beta*br[i]-(mu-beta*mx))/max(math.sqrt(residual_var),.0004)
        turnover=prefix[6][i+1]-prefix[6][i+1-day]
        liq="HIGH" if turnover>=250e6 else "MEDIUM" if turnover>=30e6 else "LOW"
        trend="TREND" if abs(q["ema"]/q["slow"]-1)>=max(.003,2.0*vol) else "RANGE"
        shock=q["vol"]>=2.0 and abs(r)>=max(.004,2.5*vol) and (coin=="BTC" or z is not None and abs(z)>=2.5)
        out[i]=dict(turnover=turnover,liquidity=liq,volatility=vol*math.sqrt(day)*100,vol_ratio=q["vol"],atr_pct=100*q["atr"]/p,beta=beta,corr=corr,residual_z=z,regime="SHOCK" if shock else trend,atr=q["atr"],ret=r,ema=q["ema"],slow=q["slow"],wick=q["wick"],top=q["top"],bottom=q["bottom"])
    return out,f

def v18_hit(b,fs,legacy,i,rule,coin,step):
    q=fs[i]
    if q is None:return None
    t,o,hi,lo,p,v=b[i];a=q["atr"];side=0;selected=rule
    risk=max(2.2*a,.007*p)
    if risk/p>.045 or q["turnover"]<5e6:return None
    group=v18_group(coin)
    if rule=="adaptive_router":
        if step!=ODY_STEP:return None
        # Fixed router, not fitted on the test interval.
        if q["regime"]=="SHOCK":
            order=("compression_release","trend_break") if group!="MEME" else ("failed_breakout","compression_release")
        elif group=="MAJOR" and q["liquidity"]=="HIGH":
            order=("utc_opening_range","efficiency_pullback") if q["regime"]=="TREND" else ("failed_breakout","recovery")
        elif q["regime"]=="TREND":
            order=("efficiency_pullback","trend_break")
        else:order=("compression_release","failed_breakout")
        for selected in order:
            hit=ody_signal(b,legacy,i,selected)
            if hit:return hit[0],max(hit[1],.007*p),ody_holding(selected),selected
        return None
    if rule=="relative_shock_follow":
        if q["regime"]!="SHOCK":return None
        if p>o and p>q["top"] and p>=hi-.35*(hi-lo):side=1
        elif p<o and p<q["bottom"] and p<=lo+.35*(hi-lo):side=-1
    elif rule=="relative_shock_fade":
        if i<1 or fs[i-1] is None or fs[i-1]["regime"]!="SHOCK":return None
        prev=fs[i-1]
        if prev["ret"]<0 and p>o and p>b[i-1][4] and lo>=b[i-1][3]:side=1
        elif prev["ret"]>0 and p<o and p<b[i-1][4] and hi<=b[i-1][2]:side=-1
    if not side:return None
    return side,risk,12 if step==ODY_STEP else 18,selected

def v18_replay(b,hits,start,end,step,fee):
    i=start;vals=[];eq=peak=dd=0.;longs=shorts=0
    while i<end-1:
        hit=hits[i]
        if hit:
            side,risk,hold,selected=hit
            if i+1+hold<=end and abs(b[i+1][1]-b[i][4])<=.5*risk:
                trade=fast_trade(b,i+1,side,risk,step,fee,hold)
                if trade is not None:
                    net,k=trade;vals.append(net);eq+=net;peak=max(peak,eq);dd=max(dd,peak-eq)
                    longs+=side>0;shorts+=side<0;i=k+1;continue
        i+=1
    gain=sum(x for x in vals if x>0);loss=-sum(x for x in vals if x<0)
    return dict(n=len(vals),r=round(eq,3),pf=round(gain/loss,3) if loss else None,dd=round(dd,3),longs=longs,shorts=shorts)

def v18_analyze(b,btc,coin,tf):
    step=ODY_STEP if tf=="15m" else 300000
    if len(b)<1000:return dict(coin=coin,tf=tf,candles=len(b),models=[],state="WARMUP")
    f,legacy=v18_features(b,btc,coin,step)
    n=len(b);a=n//2;z=3*n//4;models=[]
    rules=V18_RULES if tf=="15m" else V18_RULES[1:]
    for rule in rules:
        hits=[v18_hit(b,f,legacy,i,rule,coin,step) for i in range(n)]
        fee=ody_cost(coin);stress=ody_cost(coin,True)
        train=v18_replay(b,hits,0,a,step,fee);valid=v18_replay(b,hits,a,z,step,fee);test=v18_replay(b,hits,z,n,step,fee)
        sv=v18_replay(b,hits,a,z,step,stress);st=v18_replay(b,hits,z,n,step,stress)
        screen=train["n"]>=20 and min(valid["n"],test["n"])>=15 and all(x["r"]>0 for x in (train,valid,test,sv,st)) and min(valid["pf"] or 0,test["pf"] or 0)>=1.25
        experimental=train["n"]>=8 and valid["n"]>=3 and test["n"]>=5 and all(x["r"]>0 for x in (train,valid,test,sv,st)) and (test["pf"] or 0)>=1.2
        hit=hits[-1];candidate=None
        if hit and experimental:
            side,risk,hold,selected=hit;ref=b[-1][4];close=b[-1][0]+step
            if min(ref,ref-side*risk,ref+side*2*risk)>0:
                candidate=dict(id=coin+":v18:"+tf+":"+rule+":"+str(close),coin=coin,strategy=rule,subrule=selected,side="LONG" if side>0 else "SHORT",reference=ref,stop=ref-side*risk,target=ref+side*2*risk,close_ms=close,expires_ms=close+step,tf=tf,hold_minutes=hold*step//60000,test_trades=test["n"],test_pf=test["pf"],test_r=test["r"],stress_r=st["r"],approved=False,adaptive_live=True)
        models.append(dict(rule=rule,train=train,validation=valid,test=test,stress_validation=sv,stress_test=st,screen=screen,experimental=experimental,trigger=bool(hit),candidate=candidate))
    profile=dict(f[-1] or {});profile.pop("legacy",None)
    return dict(coin=coin,tf=tf,candles=n,close=b[-1][0]+step,state="RESEARCH",profile=profile,models=models,live_version=181)

def v18_book(coin,notional=1000.):
    raw=ody_info(dict(type="l2Book",coin=coin))
    stamp=int(raw["time"]);now=int(time.time()*1000)
    if raw.get("coin")!=coin or not -3000<=now-stamp<=20000:raise ValueError("Book stale")
    levels=raw["levels"]
    bids,asks=[[(float(x["px"]),float(x["sz"])) for x in side[:20] if float(x["px"])>0 and float(x["sz"])>0] for side in levels]
    if not bids or not asks or bids[0][0]>=asks[0][0] or not all(math.isfinite(x) for side in (bids,asks) for row in side for x in row):raise ValueError("Invalid book")
    mid=(bids[0][0]+asks[0][0])/2
    def impact(side):
        remaining=notional/mid;qty=remaining;amount=0.
        for p,q in side:
            take=min(remaining,q);amount+=take*p;remaining-=take
            if remaining<=1e-12:return abs(amount/qty/mid-1)*10000
        return None
    bd=sum(p*q for p,q in bids if p>=mid*.998);ad=sum(p*q for p,q in asks if p<=mid*1.002)
    return dict(t=stamp,mid=mid,spread_bps=(asks[0][0]-bids[0][0])/mid*10000,bid_depth=bd,ask_depth=ad,imbalance=(bd-ad)/max(bd+ad,1e-9),buy_bps=impact(asks),sell_bps=impact(bids),notional=notional)

def v18_news(d,source,url,kind,now):
    req=urllib.request.Request(url,headers={"User-Agent":"OdysseyResearch/18.0","Accept":"application/rss+xml, application/atom+xml, application/xml, text/xml"})
    with urllib.request.urlopen(req,timeout=5) as res:raw=res.read(1500001)
    if len(raw)>1500000 or b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():raise ValueError("Feed rejected")
    root=V18_XML.fromstring(raw)
    def val(node,names):
        for x in node:
            if x.tag.split("}")[-1] in names and x.text:return x.text.strip()
        return ""
    items=[x for x in root.iter() if x.tag.split("}")[-1] in ("item","entry")][:50]
    count=0
    for item in items:
        title=val(item,("title",));key=val(item,("guid","id","link")) or title
        date=val(item,("pubDate","published","updated","date"))
        if not title or not date:continue
        try:
            try:pub=v18_rss_date(date)
            except (ValueError,TypeError):pub=dt.datetime.fromisoformat(date.replace("Z","+00:00"))
            if not pub.tzinfo:continue
            ts=int(pub.timestamp()*1000)
        except (ValueError,TypeError,OverflowError,AttributeError):continue
        if ts>now+60000 or now-ts>7*86400000:continue
        matched=[kind] if kind in V18_ALIASES else [c for c,p in V18_ALIASES.items() if re.search(p,title,re.I)] if kind=="media" else ["MACRO"]
        if not matched:continue
        ident=hashlib.sha256((source+"|"+key).encode()).hexdigest()
        # Source timestamp is shown, but only first observed time can begin an event study.
        fresh=0<=now-ts<=15*60000
        for c in matched:
            d.execute("INSERT OR IGNORE INTO v18_news VALUES(?,?,?,?,?,?,?)",(ident,c,source," ".join(title.split()[:12])[:180],ts,now,int(fresh)))
        count+=1
    return count

def v18_state(d,ody):
    global V18_BOOK_NEXT,V18_NEWS_NEXT,V18_META_NEXT,V18_META
    d.executescript("""
    CREATE TABLE IF NOT EXISTS v18_models(coin TEXT,tf TEXT,close INTEGER,body TEXT,PRIMARY KEY(coin,tf));
    CREATE TABLE IF NOT EXISTS v18_books(coin TEXT,t INTEGER,body TEXT,PRIMARY KEY(coin,t));
    CREATE TABLE IF NOT EXISTS v18_book_attempt(coin TEXT PRIMARY KEY,t INTEGER,error TEXT);
    CREATE TABLE IF NOT EXISTS v18_news(id TEXT,coin TEXT,source TEXT,title TEXT,published INTEGER,seen INTEGER,fresh INTEGER,PRIMARY KEY(id,coin));
    CREATE TABLE IF NOT EXISTS v18_news_feed(source TEXT PRIMARY KEY,t INTEGER,n INTEGER,error TEXT);
    CREATE TABLE IF NOT EXISTS v18_event_returns(id TEXT,coin TEXT,horizon INTEGER,ret REAL,PRIMARY KEY(id,coin,horizon));
    CREATE TABLE IF NOT EXISTS v18_context(coin TEXT,t INTEGER,oi REAL,funding REAL,mark REAL,PRIMARY KEY(coin,t));
    """)
    now=int(time.time()*1000)
    markets={m["coin"]:m for m in ody["markets"]}
    coins=list(markets);crypto=[c for c in coins if ":" not in c]
    # Prioritize actual current signal candidates, then the least recently sampled books.
    book_sizes={c["coin"]:c["sizing"]["order"] for c in ody["scanner"]["setups"]}
    for row in d.execute("SELECT body FROM v18_models"):
        cached=json.loads(row[0]);c=cached.get("coin")
        if c not in markets:continue
        market=markets[c]
        for model in cached.get("models",[]):
            hit=model.get("candidate")
            if not hit or hit["expires_ms"]<=now:continue
            sizing=tg_size(dict(hit,sz_decimals=market["sz_decimals"],source_max_leverage=market.get("source_max_leverage",1)))
            if sizing:book_sizes[c]=max(book_sizes.get(c,0),sizing["order"])
    if time.monotonic()>=V18_BOOK_NEXT:
        V18_BOOK_NEXT=time.monotonic()+25
        attempts=dict(d.execute("SELECT coin,t FROM v18_book_attempt"))
        batch=list(dict.fromkeys(list(book_sizes)+sorted(coins,key=lambda c:attempts.get(c,0))))[:4]
        for c in batch:
            try:
                size=book_sizes.get(c,1000.)
                book=v18_book(c,max(1000.,size))
                d.execute("INSERT OR REPLACE INTO v18_books VALUES(?,?,?)",(c,book["t"],json.dumps(book)))
                d.execute("INSERT OR REPLACE INTO v18_book_attempt VALUES(?,?,NULL)",(c,now))
            except (HTTPError,URLError,TimeoutError,OSError,ValueError,TypeError,KeyError) as exc:
                d.execute("INSERT OR REPLACE INTO v18_book_attempt VALUES(?,?,?)",(c,now,type(exc).__name__))
                if isinstance(exc,HTTPError) and exc.code==429:V18_BOOK_NEXT=time.monotonic()+120;break
        d.execute("DELETE FROM v18_books WHERE t<?",(now-7*86400000,));d.commit()
    if time.monotonic()>=V18_NEWS_NEXT:
        V18_NEWS_NEXT=time.monotonic()+50
        attempts=dict(d.execute("SELECT source,t FROM v18_news_feed"))
        source,url,kind=min(V18_FEEDS,key=lambda x:attempts.get(x[0],0))
        try:
            n=v18_news(d,source,url,kind,now)
            d.execute("INSERT OR REPLACE INTO v18_news_feed VALUES(?,?,?,NULL)",(source,now,n))
        except (HTTPError,URLError,TimeoutError,OSError,ValueError,TypeError,V18_XML.ParseError) as exc:
            d.execute("INSERT OR REPLACE INTO v18_news_feed VALUES(?,?,0,?)",(source,now,type(exc).__name__))
        d.commit()
    if time.monotonic()>=V18_META_NEXT:
        V18_META_NEXT=time.monotonic()+150
        try:
            meta,ctx=ody_info(dict(type="metaAndAssetCtxs"))
            for a,x in zip(meta["universe"],ctx):
                c=a["name"]
                if c not in crypto:continue
                try:
                    oi,funding,mark=map(float,(x["openInterest"],x["funding"],x["markPx"]))
                    if all(math.isfinite(y) for y in (oi,funding,mark)) and oi>=0 and mark>0:
                        d.execute("INSERT OR IGNORE INTO v18_context VALUES(?,?,?,?,?)",(c,now,oi,funding,mark))
                except (KeyError,ValueError,TypeError):continue
            d.execute("DELETE FROM v18_context WHERE t<?",(now-30*86400000,));d.commit()
        except (HTTPError,URLError,TimeoutError,OSError,ValueError,TypeError,KeyError):pass
    # Backtests processed in bounded batches; stale cache never enters the live signal stream.
    work=[]
    for tf,step in (("15m",ODY_STEP),("5m",300000)):
        for c in crypto:
            if tf=="15m":
                close=markets[c].get("close_ms",0)
            else:
                x=d.execute("SELECT MAX(t) FROM fast14_bars WHERE coin=? AND tf='5m'",(c,)).fetchone()[0];close=x+step if x else 0
            row=d.execute("SELECT close,body FROM v18_models WHERE coin=? AND tf=?",(c,tf)).fetchone()
            old_version=json.loads(row[1]).get("live_version") if row else None
            if close and (not row or row[0]!=close or old_version!=181):work.append((row[0] if row and old_version==181 else 0,c,tf,step,close))
    # Favor first coverage, then oldest model.
    btc_cache={}
    for _,c,tf,step,close in sorted(work,key=lambda x:(x[0]!=0,x[2]!="15m",x[0]))[:5]:
        if tf=="15m":sql="SELECT t,o,h,l,c,v FROM ody_bars WHERE coin=? ORDER BY t";args=(c,);btc_args=("BTC",)
        else:sql="SELECT t,o,h,l,c,v FROM fast14_bars WHERE coin=? AND tf='5m' ORDER BY t";args=(c,);btc_args=("BTC",)
        if tf not in btc_cache:
            bb=v18_contiguous(d.execute(sql,btc_args),step);btc_cache[tf]={bb[i][0]:math.log(bb[i][4]/bb[i-1][4]) for i in range(1,len(bb))}
        b=v18_contiguous(d.execute(sql,args),step)
        b=[r for r in b if r[0]+step<=now]
        item=v18_analyze(b,btc_cache[tf],c,tf)
        d.execute("INSERT OR REPLACE INTO v18_models VALUES(?,?,?,?)",(c,tf,close,json.dumps(item)));d.commit()
    # Prospectively evaluate price reaction from first full bar after observation.
    for event in d.execute("SELECT id,coin,seen FROM v18_news WHERE fresh=1 AND seen>? ORDER BY seen DESC LIMIT 300",(now-7*86400000,)).fetchall():
        targets=crypto if event["coin"]=="MACRO" else [event["coin"]]
        t=(event["seen"]//ODY_STEP+1)*ODY_STEP
        for c in targets:
            for horizon in (60,240):
                finish=t+horizon*60000-ODY_STEP
                if now<finish+ODY_STEP:continue
                if d.execute("SELECT 1 FROM v18_event_returns WHERE id=? AND coin=? AND horizon=?",(event["id"],c,horizon)).fetchone():continue
                x=d.execute("SELECT o FROM ody_bars WHERE coin=? AND t=?",(c,t)).fetchone()
                y=d.execute("SELECT c FROM ody_bars WHERE coin=? AND t=?",(c,finish)).fetchone()
                if x and y and x[0]>0:d.execute("INSERT OR IGNORE INTO v18_event_returns VALUES(?,?,?,?)",(event["id"],c,horizon,100*(y[0]/x[0]-1)))
    d.commit()
    profiles=[];models=[]
    for c,m in markets.items():
        row=d.execute("SELECT body FROM v18_books WHERE coin=? ORDER BY t DESC LIMIT 1",(c,)).fetchone()
        book=json.loads(row[0]) if row else None
        if book:book["fresh"]=0<=int(time.time()*1000)-book["t"]<=240000
        recent=d.execute("SELECT t,oi,funding,mark FROM v18_context WHERE coin=? ORDER BY t DESC LIMIT 1",(c,)).fetchone()
        prev=d.execute("SELECT oi FROM v18_context WHERE coin=? AND t<=? ORDER BY t DESC LIMIT 1",(c,now-900000)).fetchone()
        context=dict(t=recent[0],oi=recent[1],funding=recent[2],oi_change_pct=100*(recent[1]/prev[0]-1) if prev and prev[0]>0 else None) if recent else None
        q=d.execute("SELECT body FROM v18_models WHERE coin=? AND tf='15m'",(c,)).fetchone()
        q=json.loads(q[0]) if q else {}
        profile=dict(q.get("profile",{}))
        profile.update(coin=c,group=v18_group(c),volume24h=m.get("volume24h"),book=book,context=context,profile_close=q.get("close"),strategies=m.get("screened_models",[]),news_recent=d.execute("SELECT COUNT(*) FROM v18_news WHERE coin=? AND fresh=1 AND seen>?",(c,now-3600000)).fetchone()[0])
        profiles.append(profile)
        for x in d.execute("SELECT body FROM v18_models WHERE coin=?",(c,)):
            models.append(json.loads(x[0]))
    # Existing experimentally screened signals remain manual; add a source-book
    # execution-cost guard. Book is a proxy, not the actual trust.trade venue.
    by_coin={p["coin"]:p for p in profiles};kept=[];blocked=[]
    # Experimental manual alerts, one per coin. No unfiltered or expired signal.
    adaptive=[]
    for group in models:
        m=markets.get(group["coin"],{})
        if m.get("stale",True) or group.get("live_version")!=181 or not ody["scanner"]["rank_fresh"]:continue
        for model in group["models"]:
            hit=model.get("candidate")
            if not hit or hit["expires_ms"]<=int(time.time()*1000):continue
            c=dict(hit,label=m["label"],sz_decimals=m["sz_decimals"],source_max_leverage=m.get("source_max_leverage",1))
            z=tg_size(c)
            if z:c["sizing"]=z;adaptive.append(c)
    adaptive.sort(key=lambda c:(-c["stress_r"],-c["test_trades"],c["coin"]))
    used={c["coin"] for c in ody["scanner"]["setups"]}
    for c in adaptive:
        if c["coin"] not in used:ody["scanner"]["setups"].append(c);used.add(c["coin"])
    for c in ody["scanner"]["setups"]:
        p=by_coin[c["coin"]];book=p["book"];size=c.get("sizing",{}).get("order",0)
        cap=3.1 if ":" in c["coin"] else 6.0
        if c["expires_ms"]<=int(time.time()*1000):reason="EXPIRED"
        elif not book or not book["fresh"] or int(time.time()*1000)-book["t"]>90000:reason="BOOK_STALE"
        elif book["notional"]<size or book["buy_bps"] is None or book["sell_bps"] is None:reason="DEPTH_INSUFFICIENT"
        elif max(book["buy_bps"],book["sell_bps"])>cap:reason="EXECUTION_COST_HIGH"
        elif abs(book["mid"]-c["reference"])>.25*abs(c["reference"]-c["stop"]):reason="PRICE_MOVED"
        else:
            c["liquidity_check"]=dict(spread_bps=book["spread_bps"],buy_bps=book["buy_bps"],sell_bps=book["sell_bps"],book_ms=book["t"],mid=book["mid"])
            kept.append(c);continue
        blocked.append(dict(coin=c["coin"],strategy=c["strategy"],reason=reason))
    ody["scanner"]["setups"]=kept
    news=[dict(id=x[0],coin=x[1],source=x[2],headline=x[3],published=x[4],seen=x[5],fresh=bool(x[6])) for x in d.execute("SELECT id,coin,source,title,published,seen,fresh FROM v18_news ORDER BY seen DESC,published DESC LIMIT 16")]
    feeds=[dict(source=x[0],t=x[1],n=x[2],error=x[3]) for x in d.execute("SELECT source,t,n,error FROM v18_news_feed")]
    reactions=[dict(coin=x[0],minutes=x[1],n=x[2],avg_return=x[3],mean_abs=x[4]) for x in d.execute("SELECT coin,horizon,COUNT(*),AVG(ret),AVG(ABS(ret)) FROM v18_event_returns GROUP BY coin,horizon")]
    return dict(mode="EXPERIMENTAL_LIVE_MANUAL",updated_ms=int(time.time()*1000),profiles=profiles,models=models,profile_ready=sum(bool(p.get("profile_close")) for p in profiles),book_ready=sum(bool(p["book"] and p["book"]["fresh"]) for p in profiles),model_count=sum(len(m["models"]) for m in models),screened=sum(x["screen"] for m in models for x in m["models"]),blocked=blocked,experimental_models=sum(bool(x.get("experimental")) for m in models if m.get("live_version")==181 for x in m["models"]),experimental_eligible=[dict(coin=m["coin"],tf=m["tf"],rule=x["rule"],train=x["train"],validation=x["validation"],test=x["test"],stress_test=x["stress_test"]) for m in models if m.get("live_version")==181 for x in m["models"] if x.get("experimental")],live_candidates=len(adaptive),live_setups=sum(bool(c.get("adaptive_live")) for c in kept),risk_budget_usd=ALERT_RISK_USD,min_target_profit_usd=ALERT_MIN_PROFIT_USD,min_net_rr=ALERT_MIN_NET_RR,news=news,feeds=feeds,reactions=reactions,limitations="Book snapshots from Hyperliquid, not trust.trade. 15m adaptive router and 5m/15m residual shock models use past-only classifications and 50/25/25 splits; not independently validated. News matching is title-based, not causal or sentiment validation; only newly observed news enters forward reaction study. All adaptive replays use a fixed 2R target; router is not a replay of the exact old exits. Experimental manual alerts require positive train/validation/test and stress validation/test, >=8/3/5 trades, test PF >=1.2. Small sample, selection bias; not a validated edge. Manual alerts use the published risk budget and minimum net target and reward/risk; no account or portfolio access.")


def quant_main():
    DB.parent.mkdir(parents=True,exist_ok=True)
    if not QARCHIVE.exists():
        try: old=json.loads(STATUS.read_text(encoding="utf-8"))
        except (OSError,ValueError):old={"mode":"PAPER","wallet_connected":False,"strategies":[]}
        tmp=QARCHIVE.with_suffix(".tmp")
        tmp.write_text(json.dumps(old,ensure_ascii=False),encoding="utf-8");tmp.replace(QARCHIVE)
    old=json.loads(QARCHIVE.read_text(encoding="utf-8"))
    with qconnect() as d:
        qingest(d)
        q=qstate(d)
        adaptive=adaptive_state(d,q)
        edge=edge_state(d,q)
        carry_setup(d)
        carry_ingest(d)
        carry=carry_state(d)
        odyssey=odyssey_state(d)
        odyssey["risk13"]=dict(mode="RESEARCH_ONLY",budgets=list(R13_BUDGETS),max_leverage=20,margin_cap_usd=1000,notional_cap_usd=10000,live_alert_risk_usd=ALERT_RISK_USD,assumptions="Isolated single-model replay, UTC entry-day accounting, 75 USD internal daily and 300 USD total loss limits, 25 USD qualifying day assumption; leverage and liquidation distance are illustrative, not platform rules. No quantity/tick rounding in replay; no portfolio exposure or actual account access. Resampling is conditional on selected historical data, not a forecast.")
        # One canonical size for web and Telegram. Do not send larger
        # alerts for models that failed the original cost stress screen.
        by_coin={m["coin"]:m for m in odyssey["markets"]}
        setups=[]
        for c in odyssey["scanner"]["setups"]:
            if c["stress_r"]<=0 or c["test_r"]<=0:continue
            c["source_max_leverage"]=by_coin.get(c["coin"],{}).get("source_max_leverage",1)
            z=tg_size(c)
            if z is None:continue
            c["sizing"]=z;setups.append(c)
        odyssey["scanner"]["setups"]=setups
        odyssey["cost17"]=dict(source="https://help.upcomers.com/en/articles/16759717-fees-and-how-your-order-fills",crypto=dict(maker=.00015,taker=.0004,execution_allowance=.0002,base=ODY_BASE,stress=ODY_STRESS),index=dict(maker=.00003,taker=.00009,execution_allowance=.00005,base=.00014,stress=.0004),carry_allowance=ODY_CARRY,forward_journals="unchanged historical cost assumptions",sizing="stress costs")
        odyssey["alert_profile"]=dict(mode="EXPERIMENTAL_MANUAL",risk_budget_usd=ALERT_RISK_USD,min_target_profit_usd=ALERT_MIN_PROFIT_USD,min_net_rr=ALERT_MIN_NET_RR,reference_capital_usd=5000,max_leverage=20,margin_cap_usd=ALERT_MARGIN_CAP,margin_target_usd=ALERT_MARGIN_TARGET,notional_cap_usd=ALERT_NOTIONAL_CAP,automatic_orders=False,sizing_example=tg_size(dict(reference=100.,stop=99.,target=102.5,side="LONG",sz_decimals=3,source_max_leverage=20)))
        try:odyssey["adaptive18"]=v18_state(d,odyssey)
        except Exception as exc:
            d.rollback();odyssey["adaptive18"]=dict(mode="ERROR",error=type(exc).__name__)
            print("adaptive18 error "+type(exc).__name__,flush=True)
        odyssey["telegram"]=telegram_state(d,odyssey)
        try:odyssey["fast14"]=fast_state(d,odyssey)
        except Exception as exc:
            d.rollback();odyssey["fast14"]=dict(mode="RESEARCH_ONLY",error=type(exc).__name__)
            print("fast14 error "+type(exc).__name__,flush=True)
        try:odyssey["fast14"]["breadth_models"]=breadth14_state(d,odyssey)
        except Exception as exc:
            odyssey["fast14"]["breadth_models"]=dict(state="ERROR",models=[],reason=type(exc).__name__)
        odyssey["fast14"]["live_alerts"]=dict(enabled=False,state="DISABLED",mode="RESEARCH_WEB_ONLY",automatic_orders=False)
        try:odyssey["quant15"]=v15_state(d)
        except Exception as exc:
            d.rollback();odyssey["quant15"]=dict(mode="RESEARCH_ONLY",error=type(exc).__name__)
            print("quant15 error "+type(exc).__name__,flush=True)
        try:odyssey["quant16"]=v16_state(d,odyssey.get("quant15",{}))
        except Exception as exc:
            d.rollback();odyssey["quant16"]=dict(mode="RESEARCH_ONLY",error=type(exc).__name__)
            print("quant16 error "+type(exc).__name__,flush=True)
    old["legacy_updated_at"]=old.get("updated_at")
    old["legacy_frozen"]=True
    old["updated_at"]=dt.datetime.now(dt.timezone.utc).isoformat()
    old["version"]="quant-18.1"
    old["status"]="OK"
    old["error"]=None
    old["retry_at"]=None
    old["quant_v9"]=q
    old["adaptive_v10"]=adaptive
    old["edge_v11"]=edge
    old["carry_v11"]=carry
    old["odyssey_v12"]=odyssey
    write_status(old)
    print(json.dumps({"v9_phase":q["phase"],"bars":q["bars"],"complete":q["complete"]}),flush=True)

# server.py invokes worker.main; keep legacy logic intact but switch entry point.
legacy_main=main
main=quant_main

if __name__ == "__main__":
    main()
