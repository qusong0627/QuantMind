#!/usr/bin/env python3
"""对比同一套特征在不同持有期（T+5 / T+10）下的表现。"""
import json
import sys

LAB = "/data/l2_study/factor_lab"


def load(path):
    try:
        return json.load(open(path, encoding="utf-8"))
    except FileNotFoundError:
        return None


def main():
    runs = [("T+5", load(f"{LAB}/lgb_tdx.json")),
            ("T+10", load(f"{LAB}/lgb_tdx_h10.json")),
            ("T+20", load(f"{LAB}/lgb_tdx_h20.json"))]
    if any(d is None for _, d in runs):
        print("missing:", [h for h, d in runs if d is None])
        sys.exit(1)

    print(f"{'配置':<14}{'列':>4}  {'期':<6}{'IC':>9}{'ICIR':>8}{'t':>7}"
          f"{'多空':>9}{'只做多超额':>11}{'胜率':>7}")
    for cfg in ("A 全部", "B 门槛", "C 门槛+去重"):
        for hz, data in runs:
            for seg in ("val", "test"):
                r = data["results"][cfg][seg]
                print(f"{cfg if seg == 'val' else '':<14}"
                      f"{r['n_features']:>4}  {hz + '/' + seg:<5}"
                      f"{r['ic']:>+9.4f}{r['icir']:>+8.3f}{r['t']:>+7.1f}"
                      f"{r['ls'] * 100:>+8.2f}%{r['lo_excess'] * 100:>+10.2f}%"
                      f"{r['lo_win']:>7.0%}")
        print()


if __name__ == "__main__":
    main()
