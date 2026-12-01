#!/usr/bin/env python3
"""L2 10-level seal-probability model (walk-forward).

Goal: intraday pick strong stocks likely to SEAL limit-up today; hold overnight;
sell intraday the next day.
Data: l2_min1 (10-level book + flow + trade/order/cancel counts).
Model: logistic regression, 19 causal features, trained on 10 prior days,
tested on the last week. Compared with a v1 no-depth rule and random.
"""
from __future__ import annotations
import hashlib
import os
import numpy as np
import pandas as pd
from decimal import Decimal, ROUND_HALF_UP
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

BASE = "/data/quantdb"
L2 = f"{BASE}/1_kline_data/l2_min1"
DAILY = f"{BASE}/1_kline_data/daily_unadjusted"
CAL = f"{BASE}/2_base_sector/trading_calendar/trading_days.parquet"
INST = f"{BASE}/2_base_sector/instrument_detail/instrument_detail.parquet"
CACHE = "/tmp/l2_cum_cache"
TRAIN_CACHE = "/tmp/portfolio_train_cache"
CACHE_VERSION = "v3_touch120_ret1450"
os.makedirs(CACHE, exist_ok=True)
os.makedirs(TRAIN_CACHE, exist_ok=True)

import sys as _sys
if len(_sys.argv) > 2:
    TRAIN_DAYS = _sys.argv[1].split(",")
    TEST_DAYS = _sys.argv[2].split(",")
else:
    TRAIN_DAYS = ["20261019","20261020","20261021","20261022","20261023",
                  "20261026","20261027","20261028","20261029","20261030"]
    TEST_DAYS = ["20261102","20261103","20261104","20261105","20261106"]
SLOTS = [f"{h:02d}{m:02d}" for h in (9,10,11) for m in range(0,60,5)]
SLOTS = [x for x in SLOTS if "0945" <= x <= "1130"] + [f"13{m:02d}" for m in range(5,60,5)] + [f"14{m:02d}" for m in range(0,31,5)]
EXIT_TIMES = ["0935","0945","1000","1030","1130","1330","1400","1450","1500"]
COST = 0.003
FEATURES = ["ret","dist_limit","rel_ret","ind_breadth","amt_mult","vwap_pos","ret5","dd5",
            "imb5","imb10","micro_prem","spread","flow_large","flow_xlarge","buy_ratio",
            "cancel_ratio","trade_n_log","mkt_breadth","mkt_limitup_n",
            "slot_min","tick_dist",
            "imb10_chg5","bidv1_growth5","total_bidv_chg5","cancel_ratio_chg5",
            "dist_limit_chg5","vwap_pos_chg5","micro_prem_chg5",
            "trade_n_5m_log","large_flow_5m","limit_touch_10m",
            "bid1_at_limit","bidv1_limit_log"]
V1_FEATURES = ["ret","rel_ret","amt_mult","vwap_pos","ret5","dd5"]


def cal_days():
    df = pd.read_parquet(CAL)
    return sorted(str(x) for x in df[df.IsTradingDay == 1].TradingDate.tolist())

def prev_days(cal, day, n):
    i = cal.index(day); return cal[max(0, i-n):i]

def next_day(cal, day):
    i = cal.index(day); return cal[i+1] if i+1 < len(cal) else ""

def daily(day):
    return pd.read_parquet(f"{DAILY}/dt={day}/data.parquet", columns=["symbol","open","close"]).set_index("symbol")

def limit_px(prev, sym, is_st):
    s = sym.split(".")[0]
    if s.startswith(("300","301","688","689")): pct = 0.20
    elif s.startswith(("4","8","92")): pct = 0.30
    else: pct = 0.05 if is_st else 0.10
    return float(Decimal(str(prev*(1+pct))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

def cum_table(day):
    p = f"{CACHE}/{day}.parquet"
    if os.path.exists(p): return pd.read_parquet(p)
    df = pd.read_parquet(f"{L2}/dt={day}/data.parquet", columns=["symbol","time","amount"])
    df = df[df.amount > 0].sort_values(["symbol","time"], kind="mergesort")
    df["cum"] = df.groupby("symbol", sort=False)["amount"].cumsum()
    df["minute"] = df.time.dt.strftime("%H%M")
    out = df[["symbol","minute","cum"]]; out.to_parquet(p, index=False); return out

def build_base(cal, day):
    frames = [cum_table(d) for d in prev_days(cal, day, 5)]
    allb = pd.concat(frames, ignore_index=True)
    return allb.groupby(["symbol","minute"], sort=False)["cum"].mean().reset_index().rename(columns={"cum":"base_amt"})

def load_day(cal, day, inst, base):
    prev_close = daily(prev_days(cal, day, 1)[0])["close"].to_dict()
    cols = ["symbol","time","open","high","low","close","volume","amount",
            "bid1","ask1","bidv1","bidv2","bidv3","bidv4","bidv5",
            "askv1","askv2","askv3","askv4","askv5","total_bidv","total_askv",
            "wavg_bid","wavg_ask","large_buy_amount","large_sell_amount",
            "xlarge_buy_amount","xlarge_sell_amount","buy_amount","sell_amount",
            "trade_n","order_n","cancel_n"]
    df = pd.read_parquet(f"{L2}/dt={day}/data.parquet", columns=cols)
    df = df[(df.amount > 0) & (df.volume > 0)].sort_values(["symbol","time"], kind="mergesort")
    g = df.groupby("symbol", sort=False)
    df["cum_amt"] = g["amount"].cumsum(); df["cum_vol"] = g["volume"].cumsum()
    df["vwap"] = df.cum_amt*1e4/df.cum_vol.replace(0,np.nan)
    df["minute"] = df.time.dt.strftime("%H%M"); df["minute_i"] = df.minute.astype(int)
    df["prev_close"] = df.symbol.map(prev_close); df = df[df.prev_close > 0].copy()
    df["ret"] = df.close/df.prev_close - 1
    cmax = df.groupby("symbol", sort=False)["high"].cummax()
    df["prior_high"] = cmax.groupby(df["symbol"], sort=False).shift(1)
    df["new_high"] = df.close > df.prior_high
    df["close5"] = df.groupby("symbol", sort=False)["close"].shift(5)
    df["ret5"] = df.close/df.close5 - 1
    rollmax = df.groupby("symbol", sort=False)["close"].transform(lambda s: s.rolling(5, min_periods=3).max())
    df["dd5"] = df.close/rollmax - 1
    df["vwap_pos"] = df.close/df.vwap - 1
    df["industry"] = df.symbol.map(inst["rs_hyname"])
    ind = df.groupby(["minute","industry"], sort=False)["ret"].agg(ind_ret="mean", ind_breadth=lambda x: float((x>0).mean())).reset_index()
    df = df.merge(ind, on=["minute","industry"], how="left")
    df["rel_ret"] = df.ret - df.ind_ret
    df = df.merge(base, on=["symbol","minute"], how="left")
    df["amt_mult"] = df.cum_amt/df.base_amt.replace(0,np.nan)
    df["is_st"] = df.symbol.map(inst["IsSTGP"]).astype(str).eq("1")
    uniq = df[["symbol","prev_close","is_st"]].drop_duplicates("symbol")
    uniq["limit_px"] = [limit_px(p,s,st) for p,s,st in zip(uniq.prev_close,uniq.symbol,uniq.is_st)]
    df = df.merge(uniq[["symbol","limit_px"]], on="symbol", how="left")
    df["dist_limit"] = df.limit_px/df.close - 1
    start = df.symbol.map(inst["J_start"])
    df["days_listed"] = (pd.to_datetime(day, format="%Y%m%d") - pd.to_datetime(start, format="%Y%m%d", errors="coerce")).dt.days
    df = df[df.days_listed.fillna(9999) >= 15].copy()
    bidv5 = df[["bidv1","bidv2","bidv3","bidv4","bidv5"]].fillna(0).sum(axis=1)
    askv5 = df[["askv1","askv2","askv3","askv4","askv5"]].fillna(0).sum(axis=1)
    tb = df.total_bidv.fillna(0); ta = df.total_askv.fillna(0)
    df["imb5"] = (bidv5-askv5)/(bidv5+askv5+1e-9)
    df["imb10"] = (tb-ta)/(tb+ta+1e-9)
    mid = (df.bid1+df.ask1)/2
    df["spread"] = (df.ask1-df.bid1)/mid.replace(0,np.nan)
    df["micro_prem"] = ((df.bid1*df.askv1.fillna(0)+df.ask1*df.bidv1.fillna(0))/(df.bidv1.fillna(0)+df.askv1.fillna(0)+1e-9))/mid - 1
    df["flow_large"] = (df.large_buy_amount-df.large_sell_amount)/(df.large_buy_amount+df.large_sell_amount+1e-9)
    df["flow_xlarge"] = (df.xlarge_buy_amount-df.xlarge_sell_amount)/(df.xlarge_buy_amount+df.xlarge_sell_amount+1e-9)
    df["buy_ratio"] = df.buy_amount/(df.buy_amount+df.sell_amount+1e-9)
    df["cancel_ratio"] = df.cancel_n/(df.order_n+1e-9)
    df["trade_n_log"] = np.log1p(df.trade_n.fillna(0))
    # ---- trajectory / seal dynamics (last 5-10 bars, causal) ----
    g = df.groupby("symbol", sort=False)
    for col in ("imb10","bidv1","total_bidv","cancel_ratio","dist_limit","vwap_pos","micro_prem"):
        df[f"{col}_chg5"] = df[col] - g[col].shift(5)
    df["bidv1_growth5"] = df.bidv1 / g.bidv1.shift(5).replace(0, np.nan) - 1
    df["trade_n_5m_log"] = np.log1p(g["trade_n"].transform(lambda x: x.rolling(5, min_periods=3).sum()))
    lb = g["large_buy_amount"].transform(lambda x: x.rolling(5, min_periods=3).sum())
    ls = g["large_sell_amount"].transform(lambda x: x.rolling(5, min_periods=3).sum())
    df["large_flow_5m"] = (lb-ls)/(lb+ls+1e-9)
    df["_touch_flag"] = (df.high >= df.limit_px - 0.005).astype(int)
    df["limit_touch_10m"] = df.groupby("symbol", sort=False)["_touch_flag"].transform(
        lambda x: x.rolling(10, min_periods=1).sum())
    df["bid1_at_limit"] = ((df.limit_px-df.bid1).abs() < 0.005).astype(int)
    df["bidv1_limit_log"] = np.log1p(np.where(df.bid1_at_limit == 1, df.bidv1.fillna(0), 0.0))
    return df

def day_candidates(day_df, day):
    rows=[]
    for slot in SLOTS:
        sl = day_df[day_df.minute == slot]
        if sl.empty: continue
        m = ((sl.ret > 0) & (sl.dist_limit > 0.01) & (sl.amt_mult >= 1.0) &
             (~sl.is_st) & (sl.close >= 2.0) & (sl.close < sl.limit_px - 0.005))
        c = sl[m].copy()
        if c.empty: continue
        c["mkt_breadth"] = float((sl.ret>0).mean())
        c["mkt_limitup_n"] = int((sl.close >= sl.limit_px - 0.005).sum())
        c["slot"] = int(slot); c["day"] = day
        c["slot_min"] = (c.slot//100)*60 + (c.slot%100) - 570
        c["tick_dist"] = (c.limit_px - c.close)/0.01
        rows.append(c)
    if not rows: return pd.DataFrame()
    return pd.concat(rows, ignore_index=True)

def next_time_map(cal, day, hhmm):
    nd=next_day(cal, day); p=f"{L2}/dt={nd}/data.parquet"
    if not nd or not os.path.exists(p): return {}
    df=pd.read_parquet(p, columns=["symbol","time","close"])
    df=df[df.time.dt.strftime("%H%M")==hhmm]
    return df.set_index("symbol")["close"].to_dict()


def next_1030_map(cal, day):
    return next_time_map(cal, day, "1030")

def attach_labels(c, day_df, cal=None, day=None):
    groups={}
    for s,g in day_df.groupby("symbol", sort=False):
        groups[s]=(g.minute_i.to_numpy(), g.open.to_numpy(), g.high.to_numpy(), g.close.to_numpy(), float(g.limit_px.iloc[0]))
    entry=[]; touch=[]; sealed=[]; touch120=[]
    for _,x in c.iterrows():
        arr=groups.get(x.symbol)
        if arr is None:
            entry.append(np.nan); touch.append(False); sealed.append(False); touch120.append(False); continue
        mi,op,hi,cl,lim=arr; slot=int(x.slot); mask=mi>slot
        if not mask.any():
            entry.append(np.nan); touch.append(False); sealed.append(False); touch120.append(False); continue
        entry.append(float(op[mask][0]))
        touch.append(bool((hi[mask]>=lim-0.005).any()))
        sealed.append(bool(float(cl[-1])>=lim-0.005))
        m120 = mask & (mi <= slot + 120)
        touch120.append(bool((hi[m120]>=lim-0.005).any()) if m120.any() else False)
    c=c.copy(); c["entry"]=entry; c["touch"]=touch; c["sealed"]=sealed
    c["touch_120"]=touch120
    c=c.dropna(subset=["entry"])
    if cal is not None and day is not None:
        m=next_time_map(cal, day, "1030")
        c["ret_1030"] = [m.get(s, np.nan)/e - 1 - COST for s,e in zip(c.symbol, c.entry)]
        m1450=next_time_map(cal, day, "1450")
        c["ret_1450"] = [m1450.get(s, np.nan)/e - 1 - COST for s,e in zip(c.symbol, c.entry)]
    return c

def next_intraday(cal, day, picks):
    nd=next_day(cal, day); p=f"{L2}/dt={nd}/data.parquet"
    if not nd or not os.path.exists(p): return pd.DataFrame()
    df=pd.read_parquet(p, columns=["symbol","time","high","low","close"])
    df=df[df.symbol.isin(set(picks.symbol))].copy(); df["minute"]=df.time.dt.strftime("%H%M")
    out=[]
    for _,x in picks.iterrows():
        y=df[df.symbol==x.symbol].sort_values("time")
        if y.empty: continue
        e=float(x.entry); r={"day":x.day,"symbol":x.symbol,"touch":x.touch,"sealed":x.sealed}
        for t in EXIT_TIMES:
            z=y[y.minute==t]; r[f"x{t}"]=float(z.close.iloc[0])/e-1-COST if not z.empty else np.nan
        r["mfe"]=float(y.high.max())/e-1-COST; r["mae"]=float(y.low.min())/e-1-COST
        out.append(r)
    return pd.DataFrame(out)

def build(days, cal, inst):
    X=[]; meta=[]
    feat_hash = hashlib.md5(("|".join(FEATURES) + "|" + CACHE_VERSION).encode()).hexdigest()[:8]
    for day in days:
        cp = f"{TRAIN_CACHE}/{day}_{feat_hash}.parquet"
        if os.path.exists(cp):
            c = pd.read_parquet(cp)
        else:
            print(f"[build] {day}", flush=True)
            base=build_base(cal, day); day_df=load_day(cal, day, inst, base)
            c=day_candidates(day_df, day)
            if c.empty: continue
            c=attach_labels(c, day_df, cal, day)
            tmp = cp + ".tmp"
            c.to_parquet(tmp, index=False)
            os.replace(tmp, cp)
        X.append(c[FEATURES].replace([np.inf,-np.inf], np.nan).fillna(0.0))
        meta.append(c[["day","symbol","slot","entry","touch","sealed","touch_120","limit_px","ret_1030","ret_1450","mkt_breadth","mkt_limitup_n"]])
    return pd.concat(X, ignore_index=True), pd.concat(meta, ignore_index=True)

def top_per_day(df, score_col, n=20):
    d=df.sort_values(score_col, ascending=False).drop_duplicates(["day","symbol"], keep="first")
    return d.groupby("day", group_keys=False).head(n).copy()

def main():
    cal=cal_days()
    inst=pd.read_parquet(INST, columns=["Symbol","rs_hyname","J_start","IsSTGP"]).set_index("Symbol")
    Xtr,mtr=build(TRAIN_DAYS, cal, inst)
    ytr=mtr.sealed.astype(int).to_numpy()
    print("train rows", len(Xtr), "seal rate", ytr.mean(), flush=True)
    Xte,mte=build(TEST_DAYS, cal, inst)
    yte=mte.sealed.astype(int).to_numpy()
    print("test rows", len(Xte), "seal rate", yte.mean(), flush=True)
    sc=StandardScaler().fit(Xtr)
    lr=LogisticRegression(max_iter=2000, class_weight="balanced", C=0.5, solver="lbfgs")
    lr.fit(sc.transform(Xtr), ytr)
    mte=mte.copy(); mte["p_seal"]=lr.predict_proba(sc.transform(Xte))[:,1]
    from lightgbm import LGBMClassifier
    pos=int(ytr.sum()); neg=len(ytr)-pos
    lgb=LGBMClassifier(n_estimators=300, learning_rate=0.05, num_leaves=15,
                       min_child_samples=200, subsample=0.8, colsample_bytree=0.8,
                       scale_pos_weight=max(1.0, neg/max(pos,1)), random_state=7, n_jobs=4)
    lgb.fit(Xtr, ytr)
    mte["p_lgb"]=lgb.predict_proba(Xte)[:,1]
    print("\nLGBM top features:", sorted(zip(FEATURES, lgb.feature_importances_), key=lambda x:-x[1])[:10])
    # v1 score for comparison (same candidate pool)
    z=pd.Series(0.0, index=Xte.index)
    for f in V1_FEATURES:
        x=Xte[f]; sd=x.std(ddof=0)
        if sd>0: z=z+((x-x.mean())/sd).clip(-3,3)
    mte["v1_score"]=z
    print("\nmodel coef (std):")
    for f,c in sorted(zip(FEATURES, lr.coef_[0]), key=lambda x:-abs(x[1])):
        print(f"  {f:14s} {c:+.3f}")
    train_ret = mtr.ret_1030.notna().to_numpy()
    reg = LGBMClassifier() if False else None
    from lightgbm import LGBMRegressor
    reg = LGBMRegressor(n_estimators=300, learning_rate=0.05, num_leaves=15,
                        min_child_samples=200, subsample=0.8, colsample_bytree=0.8,
                        objective="huber", random_state=7, n_jobs=4)
    reg.fit(Xtr[train_ret], mtr.loc[train_ret, "ret_1030"].to_numpy())
    mte["pred_ret"] = reg.predict(Xte)
    print("\n=== top-K/day seal/touch (test week) ===")
    for K in (5,10,20,50):
        d=top_per_day(mte,"p_seal",K)
        print(f"K={K:2d} n={len(d)} seal={d.sealed.mean():.3f} touch={d.touch.mean():.3f}")
    # top-K by LGBM seal prob
    print("\n=== top-K/day by LGBM p_seal ===")
    for K in (5,10,20,50):
        d=top_per_day(mte,"p_lgb",K)
        print(f"K={K:2d} n={len(d)} seal={d.sealed.mean():.3f} touch={d.touch.mean():.3f}")
    # two-layer: restrict to top-100/day by p_lgb, then rank by pred_ret
    mte["p_rank"]=mte.groupby("day")["p_lgb"].rank(ascending=False, method="first")
    strong=mte[mte.p_rank<=100].copy()
    sels={"logit20":top_per_day(mte,"p_seal",20),
          "lgbm20":top_per_day(mte,"p_lgb",20),
          "v1_20":top_per_day(mte,"v1_score",20),
          "ret20":top_per_day(mte,"pred_ret",20),
          "strong_ret20":top_per_day(strong,"pred_ret",20)}
    allints=[]
    for name,d in sels.items():
        print(f"\n[{name}] n={len(d)} seal={d.sealed.mean():.3f} touch={d.touch.mean():.3f}")
        ints=pd.concat([next_intraday(cal,day,g) for day,g in d.groupby("day") if not g.empty], ignore_index=True)
        if ints.empty: continue
        ints["variant"]=name; allints.append(ints)
        for grp,g in ints.groupby(ints.sealed.map({True:"sealed",False:"not_sealed"})):
            print(f"  {grp:11s} n={len(g):3d} " + " ".join(f"{t}={g['x'+t].mean():.4f}" for t in EXIT_TIMES) + f" MFE={g.mfe.mean():.4f} MAE={g.mae.mean():.4f}")
        print(f"  ALL n={len(ints)} sealed_share={ints.sealed.mean():.3f} " + " ".join(f"{t}={ints['x'+t].mean():.4f}" for t in EXIT_TIMES))
        v=ints.x1030.dropna()
        if len(v)>2:
            print(f"  10:30 mean={v.mean():.4f} median={v.median():.4f} std={v.std(ddof=1):.4f} t={v.mean()/(v.std(ddof=1)/np.sqrt(len(v))):.2f}")
            print("  per-day 10:30:", ints.groupby("day").x1030.mean().round(4).to_dict())
    print("\n=== market breadth gate on strong_ret20 ===")
    sent = mte[mte.slot == 945].groupby("day").mkt_breadth.first()
    print("09:45 breadth by day:", {k: round(float(v),3) for k,v in sent.items()})
    for thr in (0.3, 0.4, 0.5, 0.6):
        g = strong[strong.mkt_breadth >= thr]
        d = top_per_day(g, "pred_ret", 20)
        if d.empty:
            print(f"gate {thr:.1f}: no picks"); continue
        ints = pd.concat([next_intraday(cal, day, gg) for day, gg in d.groupby("day") if not gg.empty], ignore_index=True)
        if ints.empty: continue
        ints["variant"] = f"gate{thr}"
        print(f"gate {thr:.1f}: days={d.day.nunique()} picks={len(d)} seal={d.sealed.mean():.3f} "
              f"x1030={ints.x1030.mean():.4f} x1000={ints.x1000.mean():.4f} n={len(ints)}")
        print("  per-day 10:30:", ints.groupby("day").x1030.mean().round(4).to_dict())
        allints.append(ints)
    if allints:
        pd.concat(allints, ignore_index=True).to_csv("/tmp/l2_seal_exits_v6.csv", index=False)
    # calibration deciles
    mte["dec"]=pd.qcut(mte.p_seal,10,labels=False,duplicates="drop")
    print("\n=== model calibration (test) ===")
    print(mte.groupby("dec").agg(n=("symbol","size"), p=("p_seal","mean"), seal=("sealed","mean"), touch=("touch","mean")).round(4).to_string())
    mte.to_csv("/tmp/l2_seal_model_test.csv", index=False)

if __name__ == "__main__":
    main()
