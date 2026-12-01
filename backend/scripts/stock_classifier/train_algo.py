"""按指定算法训练全市场多分类模型（xgboost / catboost），切分与 LightGBM 版一致。

用法（容器内）：
  cd /app && python3 -m backend.scripts.stock_classifier.train_algo \
      --algo xgboost --horizon 2 --variant _l1 --sample-frac 0.35
"""

from __future__ import annotations

import argparse
import json
import pickle
import time
from pathlib import Path

import numpy as np
import pandas as pd

from backend.scripts.stock_classifier.train import (
    EARLY_STOP_DAYS,
    PURGE_EXTRA,
    ROOT,
    load_split,
    purge_tail,
)

N_CLASSES = 5


def _build(algo: str, rounds: int, seed: int):
    if algo == "xgboost":
        import xgboost as xgb

        return xgb.XGBClassifier(
            objective="multi:softprob",
            num_class=N_CLASSES,
            n_estimators=rounds,
            learning_rate=0.06,
            max_depth=6,
            min_child_weight=20,
            subsample=0.8,
            colsample_bytree=0.6,
            reg_lambda=20.0,
            tree_method="hist",
            max_bin=64,
            n_jobs=20,
            random_state=seed,
            eval_metric="mlogloss",
        )
    from catboost import CatBoostClassifier

    return CatBoostClassifier(
        loss_function="MultiClass",
        classes_count=N_CLASSES,
        iterations=rounds,
        learning_rate=0.06,
        depth=6,
        l2_leaf_reg=20.0,
        rsm=0.6,
        random_seed=seed,
        verbose=False,
        allow_writing_files=False,
        thread_count=20,
        max_bin=64,
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--algo", choices=("xgboost", "catboost"), required=True)
    parser.add_argument("--horizon", type=int, default=2)
    parser.add_argument("--variant", default="_l1")
    parser.add_argument("--sample-frac", type=float, default=0.35)
    parser.add_argument("--drop-prefixes", default="chip_,ind_,concept_,style_,fun_")
    parser.add_argument("--rounds", type=int, default=300)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    drop = tuple(p.strip() for p in args.drop_prefixes.split(",") if p.strip())
    screen = json.loads(
        (ROOT / "screening" / f"screen_h{args.horizon}{args.variant}.json").read_text("utf-8")
    )
    features = [
        item["name"]
        for item in screen["selected"]
        if not any(item["name"].startswith(p) for p in drop)
    ]
    print(f"特征 {len(features)} 个")

    train = purge_tail(
        load_split(args.horizon, features, "train", args.variant),
        args.horizon,
        PURGE_EXTRA,
    )
    if args.sample_frac < 1.0:
        train = (
            train.sample(frac=args.sample_frac, random_state=7)
            .sort_values("date")
            .reset_index(drop=True)
        )
    dates = np.sort(train["date"].unique())
    val_start = dates[-EARLY_STOP_DAYS]
    inner_valid = train.loc[train["date"] >= val_start].reset_index(drop=True)
    inner_train = purge_tail(
        train.loc[train["date"] < val_start], args.horizon, PURGE_EXTRA
    )
    print(f"train={len(inner_train)} inner_valid={len(inner_valid)}")

    Xtr = inner_train[features].to_numpy("float32")
    ytr = inner_train["y"].to_numpy("int8")
    Xva = inner_valid[features].to_numpy("float32")
    yva = inner_valid["y"].to_numpy("int8")
    started = time.time()

    esm = _build(args.algo, args.rounds, args.seed)
    if args.algo == "xgboost":
        esm.set_params(early_stopping_rounds=40)
    else:
        esm.set_params(od_type="Iter", od_wait=40)
    esm.fit(Xtr, ytr, eval_set=[(Xva, yva)] if args.algo == "xgboost" else (Xva, yva))
    best_iter = (
        int(esm.best_iteration)
        if args.algo == "xgboost"
        else int(esm.get_best_iteration())
    )
    print(f"{args.algo} early stopping @ {best_iter}（{time.time() - started:.0f}s）")

    final = _build(args.algo, max(best_iter, 1), args.seed)
    final.fit(train[features].to_numpy("float32"), train["y"].to_numpy("int8"))

    from sklearn.metrics import accuracy_score, log_loss

    proba = final.predict_proba(Xva)
    print(
        f"inner_valid acc={accuracy_score(yva, proba.argmax(1)):.4f} "
        f"logloss={log_loss(yva, proba, labels=list(range(N_CLASSES))):.4f}"
    )

    from backend.scripts.stock_classifier.panel import class_mean_returns

    mu = class_mean_returns(
        train["fwd_ret"].to_numpy(float), train["y"].to_numpy(int), N_CLASSES
    )
    path = ROOT / "models" / f"{args.algo}_h{args.horizon}{args.variant}.pkl"
    with path.open("wb") as fh:
        pickle.dump(
            {
                "booster": final,
                "features": features,
                "mu": mu,
                "horizon": args.horizon,
                "n_classes": N_CLASSES,
                "algo": args.algo,
                "best_iteration": best_iter,
            },
            fh,
        )
    (ROOT / "models" / f"metadata_{args.algo}_h{args.horizon}{args.variant}.json").write_text(
        json.dumps(
            {
                "algo": args.algo,
                "horizon": args.horizon,
                "features": features,
                "best_iteration": best_iter,
                "class_mean_returns": [round(float(x), 5) for x in mu],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"写出 {path}")


if __name__ == "__main__":
    main()
