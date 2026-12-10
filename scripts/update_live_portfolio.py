#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
METS 實盤追蹤組合 Top 5 — 每日更新程式
================================================
由每日 06:30 HKT cron 調用（唔好人手亂跑）。

做乜：
  1. 選股（2026-12-11 星期五收市後）：以當日 summary.json 計，score_total 最高頭 5 隻
     （限 V15_NEW_BUY / V15_HOLD），寫入 pending_selection。
  2. 入場（2026-12-14 星期一開盤）：用星期一開盤市價買入（yfinance 開市價 × 1.002 滑點），
     每隻 20%，NAV 由 100 起。入場價唔係原本 buy_d 嗰個價。
  3. 每日 NAV：以 summary.json 收市價計組合 NAV，對照 SPY（bench_closes.json 價格回報）。
  4. 離場：持有股出 METS 賣出訊號（v15_cat 變 V15_NEW_EXIT）→ 按原因計執行日
     （16W 底跌穿：下一個星期一開盤；日線熔斷：下一交易日開盤），用 yfinance 開市價
     × 0.998 沽出；離場後下一個星期一開盤補入當時評分最高、未持有、有買入訊號嘅股。
  5. 每星期一開盤再平衡返 20% 一隻（用開市價，滑點 0.10%）。

原則：
  - 所有執行價一律用 yfinance 實際開市價，攞唔到就留待下一次跑，絕對唔用舊數扮新。
  - 質素閘：summary.json 覆蓋率 >= 2900 隻、market_date 唔倒退、唔過期 5 日，唔合格即停。
  - 冪等：每個 market_date 只會寫一次 NAV；重跑唔會重複入賬。
  - 呢個程式只會改 data/live_portfolio.json，唔會掂 summary.json / index.html / 核實原檔。

用法：
  python3 scripts/update_live_portfolio.py [--repo <repo 根目錄>] [--date YYYY-MM-DD] [--dry-run]
  --date 預設係今日（HKT）。--dry-run 只印出會做嘅動作，唔寫檔。
"""
import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone

HKT = timezone(timedelta(hours=8))
SLIPPAGE = 0.001          # 每邊滑點 0.10%（10 bps），雙邊 0.20%——同回測一致（VERIFICATION_REPORT.md 已證實：程式每邊收 0.10%）
N_HOLDINGS = 5            # Top 5，每隻 20%
TARGET_WEIGHT = 0.20
MIN_COVERAGE = 2900       # summary.json 質素閘：覆蓋率
MAX_STALE_DAYS = 5        # market_date 唔可以過期超過 5 日
SELECTION_DATE = "2026-12-11"
INCEPTION_DATE = "2026-12-14"


def log(msg):
    print(f"[live-portfolio] {msg}", flush=True)


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def parse_d(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


def next_monday_strictly_after(d):
    """下一個星期一（唔包括當日本身）。"""
    days_ahead = (7 - d.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    return d + timedelta(days=days_ahead)


def next_weekday(d):
    """下一個平日（星期一至五），唔理假期（yfinance 攞到交易日曆嗰陣會再校正）。"""
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


# ---------------------------------------------------------------- yfinance
_yf_cache = {}


def fetch_opens(symbols, start, end):
    """攞指定日期範圍內嘅開市價。回傳 {symbol: {date_str: open}}。
    攞唔到（斷網／未有嗰日數據）就回傳空 dict，唔好估數。"""
    try:
        import yfinance as yf
    except ImportError:
        log("警告：冇 yfinance，攞唔到開市價，今次唔執行任何買賣")
        return {}
    syms = sorted(set(symbols))
    if not syms:
        return {}
    try:
        df = yf.download(syms, start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(),
                         auto_adjust=False, progress=False, threads=True)
    except Exception as e:  # noqa: BLE001 - 網絡問題留待下次跑
        log(f"警告：yfinance 下載失敗（{e}），今次唔執行任何買賣")
        return {}
    if df is None or df.empty:
        return {}
    out = {}
    try:
        opens = df["Open"]
    except KeyError:
        return {}
    if len(syms) == 1:
        opens = opens.to_frame(syms[0])
    for sym in syms:
        if sym not in opens:
            continue
        series = opens[sym].dropna()
        out[sym] = {idx.strftime("%Y-%m-%d"): float(v) for idx, v in series.items()}
    return out


def fetch_spy_trading_days(around, days=14):
    """用 SPY 日線攞附近嘅實際交易日（校正假期）。失敗就回傳 None。"""
    try:
        import yfinance as yf
    except ImportError:
        return None
    try:
        df = yf.download("SPY", start=(around - timedelta(days=days)).isoformat(),
                         end=(around + timedelta(days=days)).isoformat(),
                         auto_adjust=False, progress=False)
        if df is None or df.empty:
            return None
        return sorted(d.strftime("%Y-%m-%d") for d in df.index)
    except Exception:  # noqa: BLE001
        return None


def next_trading_day(d, trading_days):
    """d 之後下一個交易日（有交易日曆就用佢，否則用平日推算）。"""
    ds = d.isoformat()
    if trading_days:
        for t in trading_days:
            if t > ds:
                return parse_d(t)
    return next_weekday(d)


def next_monday_trading(d, trading_days):
    """d 之後下一個星期一（唔包括當日）；如果嗰個星期一唔係交易日，順延去下一個交易日。"""
    m = next_monday_strictly_after(d)
    if trading_days:
        ms = m.isoformat()
        if ms in trading_days:
            return m
        # 嗰個星期一係假期：用之後第一個交易日
        for t in trading_days:
            if t > ms:
                return parse_d(t)
    return m


# ---------------------------------------------------------------- 核心邏輯
def select_top5(summary):
    cands = [s for s in summary["stocks"] if s.get("v15_cat") in ("V15_NEW_BUY", "V15_HOLD")]
    cands.sort(key=lambda s: s.get("score_total", 0), reverse=True)
    top = cands[:N_HOLDINGS]
    return [{
        "symbol": s["symbol"],
        "name": s.get("name"),
        "zh_name": s.get("name") if s.get("name") and any("\u4e00" <= ch <= "\u9fff" for ch in s["name"]) else None,
        "score_total": s.get("score_total"),
        "score_grade": s.get("score_grade"),
        "v15_cat": s.get("v15_cat"),
        "close": s.get("close"),
        "buy_d": s.get("v15_buy_d"),
        "buy_px": s.get("v15_buy_px"),
    } for s in top]


def portfolio_value(pf, closes):
    """以收市價計組合總值（NAV 單位：初始資金 100）。"""
    total = pf.get("cash", 0.0)
    for h in pf["holdings"]:
        px = closes.get(h["symbol"])
        if px is None:
            return None  # 有持倉冇價，唔計住
        total += h["shares"] * px
    return total


def spy_nav(bench, inception_close, on_date):
    closes = {d: c for d, c in bench.get("SPY", [])}
    if inception_close is None or on_date not in closes:
        return None
    return round(closes[on_date] / inception_close * 100, 2)


def main():
    ap = argparse.ArgumentParser(description="METS 實盤追蹤組合 Top 5 每日更新")
    ap.add_argument("--repo", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    help="repo 根目錄（預設：程式所在 repo）")
    ap.add_argument("--date", default=None, help="當日日期 YYYY-MM-DD（預設：今日 HKT）")
    ap.add_argument("--dry-run", action="store_true", help="只印動作，唔寫檔")
    args = ap.parse_args()

    today = parse_d(args.date) if args.date else datetime.now(HKT).date()
    repo = args.repo
    sum_path = os.path.join(repo, "data", "summary.json")
    bench_path = os.path.join(repo, "data", "bench_closes.json")
    pf_path = os.path.join(repo, "data", "live_portfolio.json")

    summary = load_json(sum_path)
    bench = load_json(bench_path)
    pf = load_json(pf_path)
    meta = summary.get("meta", {})
    market_date = meta.get("market_date")
    total = meta.get("counts", {}).get("total", len(summary.get("stocks", [])))
    actions = []

    # ---- 質素閘 ----
    if total < MIN_COVERAGE:
        log(f"質素閘失敗：覆蓋率 {total} < {MIN_COVERAGE}，停。")
        return 2
    if not market_date:
        log("質素閘失敗：summary.json 冇 market_date，停。")
        return 2
    md = parse_d(market_date)
    if pf.get("last_market_date") and market_date < pf["last_market_date"]:
        log(f"質素閘失敗：market_date 倒退（{market_date} < {pf['last_market_date']}），停。")
        return 2
    if (today - md).days > MAX_STALE_DAYS:
        log(f"質素閘失敗：market_date {market_date} 過期 {(today - md).days} 日，停。")
        return 2
    log(f"數據：market_date={market_date}，覆蓋 {total} 隻，今日={today}，狀態={pf.get('status')}")

    closes = {s["symbol"]: s.get("close") for s in summary["stocks"] if s.get("close") is not None}
    by_sym = {s["symbol"]: s for s in summary["stocks"]}
    spy_closes = {d: c for d, c in bench.get("SPY", [])}
    trading_days = fetch_spy_trading_days(md)

    # ---- 1. 選股（星期五收市後）----
    if pf.get("status") == "upcoming" and market_date == SELECTION_DATE and not pf.get("pending_selection"):
        top5 = select_top5(summary)
        pf["pending_selection"] = {"selection_date": market_date, "symbols": top5}
        actions.append(f"選股：{market_date} 收市確認頭 5 隻："
                       + "、".join(f"{t['symbol']} {t['score_total']}" for t in top5))
        log(actions[-1])

    # ---- 2. 入場（星期一開盤）----
    if pf.get("status") == "upcoming" and pf.get("pending_selection") and today >= parse_d(INCEPTION_DATE):
        inc = parse_d(INCEPTION_DATE)
        syms = [t["symbol"] for t in pf["pending_selection"]["symbols"]] + ["SPY"]
        opens = fetch_opens(syms, inc, inc)
        missing = [s for s in syms if inc.isoformat() not in opens.get(s, {})]
        if missing:
            log(f"入場等緊：{INCEPTION_DATE} 開市價未攞到（{', '.join(missing)}），留待下次跑。")
        else:
            holdings = []
            for t in pf["pending_selection"]["symbols"]:
                entry_px = round(opens[t["symbol"]][INCEPTION_DATE] * (1 + SLIPPAGE), 4)
                invest = 100 * TARGET_WEIGHT
                holdings.append({
                    "symbol": t["symbol"], "name": t.get("name"), "zh_name": t.get("zh_name"),
                    "entry_date": INCEPTION_DATE, "entry_px": entry_px,
                    "shares": round(invest / entry_px, 6), "weight": TARGET_WEIGHT,
                    "score_total": t.get("score_total"), "score_grade": t.get("score_grade"),
                })
                pf["trade_log"].append({
                    "date": INCEPTION_DATE, "action": "BUY", "symbol": t["symbol"],
                    "px": entry_px, "shares": holdings[-1]["shares"],
                    "note": f"開盤市價 {opens[t['symbol']][INCEPTION_DATE]:.2f} × 1.002 滑點",
                })
            pf["holdings"] = holdings
            pf["cash"] = round(100 - sum(100 * TARGET_WEIGHT for _ in holdings), 2)
            pf["status"] = "live"
            pf["inception_spy_open"] = opens["SPY"][INCEPTION_DATE]
            actions.append("入場：2026-12-14 開盤買入 " + "、".join(h["symbol"] for h in holdings) + "，每隻 20%")
            log(actions[-1])

    # ---- 3/4/5. 每日 NAV ＋ 離場偵測 ＋ 執行待辦（只限 live 狀態）----
    if pf.get("status") == "live":
        # 3a. 執行到期嘅離場／補入（用開市價；攞唔到就留待下次）
        pending = pf.get("pending_actions", [])
        still_pending = []
        for act in pending:
            exec_date = parse_d(act["exec_date"])
            if exec_date > today:
                still_pending.append(act)
                continue
            sym = act["symbol"]
            opens = fetch_opens([sym], exec_date, exec_date)
            if exec_date.isoformat() not in opens.get(sym, {}):
                log(f"等緊開市價：{sym} {act['type']}（執行日 {act['exec_date']}），留待下次跑。")
                still_pending.append(act)
                continue
            opx = opens[sym][exec_date.isoformat()]
            if act["type"] == "exit":
                h = next((x for x in pf["holdings"] if x["symbol"] == sym), None)
                if h is None:
                    continue
                exit_px = round(opx * (1 - SLIPPAGE), 4)
                proceeds = round(h["shares"] * exit_px, 2)
                pf["cash"] = round(pf.get("cash", 0.0) + proceeds, 2)
                pf["holdings"] = [x for x in pf["holdings"] if x["symbol"] != sym]
                pf["trade_log"].append({
                    "date": act["exec_date"], "action": "SELL", "symbol": sym, "px": exit_px,
                    "shares": h["shares"], "note": f"{act.get('why', '')}；開盤市價 {opx:.2f} × 0.998 滑點",
                })
                actions.append(f"離場：{sym} 於 {act['exec_date']} 開盤 {exit_px:.2f} 沽出（{act.get('why', '')}）")
                log(actions[-1])
                # 補入：下一個星期一開盤
                rep_date = next_monday_trading(exec_date, trading_days)
                still_pending.append({"type": "replace", "symbol": sym,
                                      "exec_date": rep_date.isoformat(),
                                      "note": f"補 {sym} 離場後嘅空位"})
            elif act["type"] == "replace":
                held = {x["symbol"] for x in pf["holdings"]}
                cands = [s for s in summary["stocks"]
                         if s.get("v15_cat") in ("V15_NEW_BUY", "V15_HOLD") and s["symbol"] not in held]
                if not cands:
                    log("補入：冇合資格候選股，留待下星期一。")
                    nxt = next_monday_trading(exec_date, trading_days)
                    act["exec_date"] = nxt.isoformat()
                    still_pending.append(act)
                    continue
                cands.sort(key=lambda s: s.get("score_total", 0), reverse=True)
                pick = cands[0]
                val = portfolio_value(pf, closes)
                if val is None:
                    log("補入：計唔到組合總值，留待下次跑。")
                    still_pending.append(act)
                    continue
                invest = round(val * TARGET_WEIGHT, 2)
                if invest > pf.get("cash", 0.0):
                    invest = pf["cash"]
                entry_px = round(opx * (1 + SLIPPAGE), 4)
                shares = round(invest / entry_px, 6)
                pf["holdings"].append({
                    "symbol": pick["symbol"], "name": pick.get("name"),
                    "zh_name": pick.get("name") if pick.get("name") and any(
                        "\u4e00" <= ch <= "\u9fff" for ch in pick["name"]) else None,
                    "entry_date": act["exec_date"], "entry_px": entry_px,
                    "shares": shares, "weight": TARGET_WEIGHT,
                    "score_total": pick.get("score_total"), "score_grade": pick.get("score_grade"),
                })
                pf["cash"] = round(pf.get("cash", 0.0) - invest, 2)
                pf["trade_log"].append({
                    "date": act["exec_date"], "action": "BUY", "symbol": pick["symbol"],
                    "px": entry_px, "shares": shares,
                    "note": f"補入空位；開盤市價 {opx:.2f} × 1.002 滑點",
                })
                actions.append(f"補入：{pick['symbol']}（{pick.get('score_total')} 分）於 {act['exec_date']} 開盤 {entry_px:.2f} 買入")
                log(actions[-1])
        pf["pending_actions"] = still_pending

        # 3b. 偵測新離場訊號（今個 market_date）
        for h in list(pf["holdings"]):
            s = by_sym.get(h["symbol"])
            if not s:
                continue
            if s.get("v15_cat") == "V15_NEW_EXIT" and s.get("v15_exit_d") == market_date:
                if any(a.get("type") == "exit" and a.get("symbol") == h["symbol"]
                       for a in pf["pending_actions"]):
                    continue
                why = s.get("v15_exit_why") or ""
                if "熔斷" in why or "風控" in why:
                    exec_date = next_trading_day(md, trading_days)
                else:  # 結構轉弱：星期五確認，下星期一開盤走
                    exec_date = next_monday_trading(md, trading_days)
                pf["pending_actions"].append({
                    "type": "exit", "symbol": h["symbol"],
                    "trigger_date": market_date, "exec_date": exec_date.isoformat(), "why": why,
                })
                actions.append(f"偵測離場：{h['symbol']}（{why}），執行日 {exec_date.isoformat()}")
                log(actions[-1])

        # 3c. 每日 NAV（每個 market_date 一次）
        if not any(x.get("date") == market_date for x in pf.get("nav_history", [])):
            val = portfolio_value(pf, closes)
            if val is None:
                log("NAV：有持倉冇收市價，今次唔寫 NAV。")
            else:
                inc_close = spy_closes.get(INCEPTION_DATE)
                entry = {"date": market_date, "nav": round(val, 2),
                         "spy_nav": spy_nav(bench, inc_close, market_date)}
                pf["nav_history"].append(entry)
                actions.append(f"NAV {market_date}：組合 {entry['nav']:.2f}，SPY {entry['spy_nav']}")
                log(actions[-1])

        # 3d. 星期一再平衡（market_date 係星期一＋齊 5 隻先做）
        if md.weekday() == 0 and len(pf["holdings"]) == N_HOLDINGS:
            opens = fetch_opens([h["symbol"] for h in pf["holdings"]], md, md)
            if all(md.isoformat() in opens.get(h["symbol"], {}) for h in pf["holdings"]):
                val = portfolio_value(pf, closes)
                if val is not None:
                    for h in pf["holdings"]:
                        opx = opens[h["symbol"]][md.isoformat()]
                        target_val = val * TARGET_WEIGHT
                        cur_val = h["shares"] * opx
                        delta_val = target_val - cur_val
                        if abs(delta_val) < 0.01:
                            continue
                        delta_sh = delta_val / opx
                        cost = abs(delta_val) * SLIPPAGE
                        h["shares"] = round(h["shares"] + delta_sh, 6)
                        pf["cash"] = round(pf.get("cash", 0.0) - delta_val - cost, 2)
                    pf["trade_log"].append({
                        "date": market_date, "action": "REBALANCE", "symbol": "ALL",
                        "px": None, "shares": None, "note": "星期一開盤再平衡返 20% 一隻",
                    })
                    actions.append(f"再平衡：{market_date} 星期一開盤，各 20%")
                    log(actions[-1])

    pf["last_market_date"] = market_date
    pf["updated_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not args.dry_run:
        save_json(pf_path, pf)
        log(f"已寫入 {pf_path}")
    else:
        log("dry-run：冇寫檔")

    print(json.dumps({"date": today.isoformat(), "market_date": market_date,
                      "status": pf.get("status"), "actions": actions,
                      "holdings": [h["symbol"] for h in pf.get("holdings", [])],
                      "cash": pf.get("cash"),
                      "nav_latest": pf.get("nav_history", [])[-1] if pf.get("nav_history") else None},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
