#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bybit USDC-perp signal bot pro TOP-10 coinů dle market cap.
Strategie: Liquidity Sweep + Ichimoku (Tenkan trigger), HTF=4H bias, LTF=15m trigger.
Spouštěj přes GitHub Actions (co 5 min) nebo ručně.
Env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
Závislosti: requests
"""
import os, time, math, json, pathlib, sys
from datetime import datetime, timezone
import requests

# ==== UŽIVATELSKÁ KONFIGURACE ====
EQUITY_USDC = 90.0          # kapitál účtu
RISK_PCT    = 1.0           # risk na obchod v %
LEVERAGE    = 10            # páka (jen pro výpočet marginu)
LOOKBACK_SWEEP = 20         # kolik LTF svíček pro sweep
ATR_MULT_STOP  = 1.2        # 1.2× ATR(14) do SL (bere horší z ATR vs swing)
SEND_ONLY_ON_NEW = True     # neposílat duplicitní signál se stejným entry

HTF = "240"   # 4H bias
LTF = "15"    # 15m trigger

FALLBACK_COINS = [
    "BTCUSDC","ETHUSDC","SOLUSDC","XRPUSDC","ADAUSDC",
    "BNBUSDC","LINKUSDC","DOGEUSDC","TONUSDC","TRXUSDC"
]

STATE_FILE = str(pathlib.Path(__file__).with_suffix(".state.json"))

# ==== POMOCNÉ ==== 
def http_get(url, params=None, timeout=15):
    r = requests.get(url, params=params, timeout=timeout,
                     headers={"User-Agent":"lstr-bot/1.0"})
    r.raise_for_status()
    return r.json()

def get_top10_symbols_bybit_usdc():
    """Top tickery z CoinGecko -> USDC perpy na Bybitu -> max 10."""
    try:
        cg = http_get("https://api.coingecko.com/api/v3/coins/markets",
                      {"vs_currency":"usd","order":"market_cap_desc",
                       "per_page":15,"page":1,"sparkline":"false"})
        top = [x["symbol"].upper() for x in cg if "symbol" in x][:15]
    except Exception:
        top = []
    try:
        info = http_get("https://api.bybit.com/v5/market/instruments-info",
                        {"category":"linear","settleCoin":"USDC","status":"Trading"})
        bybit = {i["symbol"] for i in info.get("result",{}).get("list",[])
                 if i.get("symbol","").endswith("USDC")}
    except Exception:
        return FALLBACK_COINS[:10]
    out=[]
    if top:
        for t in top:
            s=f"{t}USDC"
            if s in bybit: out.append(s)
            if len(out)>=10: break
    if not out:
        out = [s for s in FALLBACK_COINS if s in bybit][:10] or FALLBACK_COINS[:10]
    return out

def get_ohlcv_bybit(symbol, interval, limit=300):
    j = http_get("https://api.bybit.com/v5/market/kline",
                 {"category":"linear","symbol":symbol,"interval":interval,"limit":limit})
    rows = j.get("result",{}).get("list",[])
    ohlc=[]
    for r in rows:
        ts,o,h,l,c,vol,_ = r[:7]
        ohlc.append({
            "ts":int(ts),
            "open":float(o),"high":float(h),"low":float(l),"close":float(c),
            "volume":float(vol)
        })
    ohlc.sort(key=lambda x:x["ts"])
    return ohlc

def sma(a,n):
    out=[math.nan]*len(a); s=0.0
    for i,v in enumerate(a):
        s+=v
        if i>=n: s-=a[i-n]
        if i>=n-1: out[i]=s/n
    return out

def atr(h,l,c,n=14):
    tr=[math.nan]*len(c)
    for i in range(len(c)):
        tr[i] = (h[i]-l[i]) if i==0 else max(h[i]-l[i], abs(h[i]-c[i-1]), abs(l[i]-c[i-1]))
    return sma(tr,n)

def roll_min(a,n):
    out=[math.nan]*len(a); from collections import deque; dq=deque()
    for i,v in enumerate(a):
        while dq and dq[-1][0]>=v: dq.pop()
        dq.append((v,i))
        while dq and dq[0][1]<=i-n: dq.popleft()
        out[i]=dq[0][0] if i>=n-1 else math.nan
    return out

def roll_max(a,n):
    out=[math.nan]*len(a); from collections import deque; dq=deque()
    for i,v in enumerate(a):
        while dq and dq[-1][0]<=v: dq.pop()
        dq.append((v,i))
        while dq and dq[0][1]<=i-n: dq.popleft()
        out[i]=dq[0][0] if i>=n-1 else math.nan
    return out

def ichimoku(h,l,c,tenkan=9,kijun=26,senkou_b=52):
    tenkan_sen=[(roll_max(h,tenkan)[i]+roll_min(l,tenkan)[i])/2.0 for i in range(len(h))]
    kijun_sen =[(roll_max(h,kijun)[i]+roll_min(l,kijun)[i])/2.0  for i in range(len(h))]
    span_b    =[(roll_max(h,senkou_b)[i]+roll_min(l,senkou_b)[i])/2.0 for i in range(len(h))]
    span_a    =[(tenkan_sen[i]+kijun_sen[i])/2.0 if not math.isnan(tenkan_sen[i]) and not math.isnan(kijun_sen[i]) else math.nan for i in range(len(h))]
    return tenkan_sen,kijun_sen,span_a,span_b

def last(a): return a[-1] if a else math.nan

# ==== SIGNÁL ====
def detect_signal(symbol, equity_usdc, risk_pct, leverage):
    htf=get_ohlcv_bybit(symbol, HTF, 300)
    ltf=get_ohlcv_bybit(symbol, LTF, 300)
    if len(htf)<60 or len(ltf)<60: return None

    h4=[x["high"] for x in htf]; l4=[x["low"] for x in htf]; c4=[x["close"] for x in htf]
    h15=[x["high"] for x in ltf]; l15=[x["low"] for x in ltf]; c15=[x["close"] for x in ltf]
    t4,k4,sa4,sb4   = ichimoku(h4,l4,c4)
    t15,k15,sa15,sb15 = ichimoku(h15,l15,c15)

    kumo_top4 = last([max(a,b) if not math.isnan(a) and not math.isnan(b) else math.nan for a,b in zip(sa4,sb4)])
    kumo_bot4 = last([min(a,b) if not math.isnan(a) and not math.isnan(b) else math.nan for a,b in zip(sa4,sb4)])
    close4    = last(c4); t4v=last(t4); k4v=last(k4)

    long_bias  = (not math.isnan(kumo_top4) and close4>kumo_top4 and (not math.isnan(t4v) and not math.isnan(k4v) and t4v>k4v))
    short_bias = (not math.isnan(kumo_bot4) and close4<kumo_bot4 and (not math.isnan(t4v) and not math.isnan(k4v) and t4v<k4v))

    min_prev=min(l15[-(LOOKBACK_SWEEP+1):-1]); max_prev=max(h15[-(LOOKBACK_SWEEP+1):-1])
    last_low=l15[-1]; last_high=h15[-1]; entry=c15[-1]
    t15v=last(t15); k15v=last(k15)

    long_tr  = (last_low<min_prev)  and (not math.isnan(t15v) and entry>t15v) and (not math.isnan(k15v) and t15v>k15v)
    short_tr = (last_high>max_prev) and (not math.isnan(t15v) and entry<t15v) and (not math.isnan(k15v) and t15v<k15v)

    direction = "LONG" if (long_bias and long_tr) else ("SHORT" if (short_bias and short_tr) else None)
    if not direction: return None

    a=atr(h15,l15,c15,14); latr=last(a)

    if direction=="LONG":
        swing_sl=last_low; atr_sl= entry-(latr*ATR_MULT_STOP if not math.isnan(latr) else 0.0)
        stop=min(swing_sl,atr_sl) if not math.isnan(latr) else swing_sl
        rpu=abs(entry-stop); 
        if rpu<=0: return None
        tp1=entry+2*rpu; tp2=entry+3*rpu
    else:
        swing_sl=last_high; atr_sl= entry+(latr*ATR_MULT_STOP if not math.isnan(latr) else 0.0)
        stop=max(swing_sl,atr_sl) if not math.isnan(latr) else swing_sl
        rpu=abs(entry-stop); 
        if rpu<=0: return None
        tp1=entry-2*rpu; tp2=entry-3*rpu

    risk_usdc = equity_usdc*(risk_pct/100.0)
    qty=float(f"{(risk_usdc/rpu):.4f}")
    notional=qty*entry; margin=notional/float(leverage)
    rr=abs((tp1-entry)/(entry-stop)) if entry!=stop else float('nan')
    pnl1=qty*abs(tp1-entry); pnl2=qty*abs(tp2-entry)

    return {"symbol":symbol,"direction":direction,"entry":entry,"stop":stop,"tp1":tp1,"tp2":tp2,
            "qty":qty,"notional":notional,"margin":margin,"risk_usdc":risk_usdc,
            "risk_per_unit":rpu,"rr_min":rr,"pnl_tp1":pnl1,"pnl_tp2":pnl2}

# ==== TELEGRAM & FORMÁT ====
def fmt(x):
    if x>=100: return f"{x:.2f}"
    elif x>=1: return f"{x:.4f}"
    else: return f"{x:.6f}"

def telegram_send(text):
    tok=os.getenv("TELEGRAM_BOT_TOKEN","").strip(); cid=os.getenv("TELEGRAM_CHAT_ID","").strip()
    if not tok or not cid:
        print("TELEGRAM_BOT_TOKEN/CHAT_ID nejsou nastaveny – přeskočeno."); 
        return
    try:
        requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                      json={"chat_id":cid,"text":text,"parse_mode":"Markdown"}, timeout=10)
    except Exception as e:
        print("Telegram error:", e)

def build_message(s):
    now=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    l1=f"*{s['symbol']}* | *{s['direction']}* | {now}"
    l2=f"Vstup `{fmt(s['entry'])}` | SL `{fmt(s['stop'])}` | TP1 `{fmt(s['tp1'])}`, TP2 `{fmt(s['tp2'])}`"
    l3=f"Qty `{s['qty']}` | Notional `{fmt(s['notional'])}` USDC | Margin @{LEVERAGE}× `{fmt(s['margin'])}` USDC"
    l4=f"Risk `{fmt(s['risk_usdc'])}` USDC | R:R `{s['rr_min']:.2f}` | P&L TP1 `{fmt(s['pnl_tp1'])}`, TP2 `{fmt(s['pnl_tp2'])}` USDC"
    l5="_OCO (TP/SL), reduce-only, trigger=Mark; po TP1 SL → BE._"
    return "
".join([l1,l2,l3,l4,"",l5])

# ==== MAIN ====
def main():
    try:
        symbols=get_top10_symbols_bybit_usdc()
    except Exception:
        symbols=FALLBACK_COINS[:10]
    for sym in symbols:
        try:
            sig=detect_signal(sym,EQUITY_USDC,RISK_PCT,LEVERAGE)
            if sig: telegram_send(build_message(sig))
        except Exception as e:
            print(f"[{sym}] chyba:", e)

if __name__=="__main__":
    try: main()
    except Exception as e:
        print("Fatální chyba:", e); sys.exit(1)
