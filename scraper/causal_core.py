"""Causal 4-Output Core, D1 Dual-Sleeve State Replay & Entry/Exit Checklist.

Authoritative leakage-free engine shared identically by production scoring
(scraper/score.py) and zero-lookahead backtests (tools/run_causal_backtest.py):
  1. Causal Valuation / Bottom Score (0-100): causal expanding percentile of
     cost-basis metrics (MVRV, Puell, CVDD) + Value Sell-Veto (mvrv_pct <= 0.25).
  2. Causal D1 Dual-Sleeve State on closed Monday weekly OHLC:
       - Sleeve 1 (50%): Structural Trend (close > SMA40w / < SMA40w)
       - Sleeve 2 (50%): Weekly Cipher B (n1=9, n2=12, SMA3, +/-2.0 deadband)
                         + real MVRV Value Sell-Veto (blocks exit if mvrv_pct <= 0.25)
  3. Tail Risk 13w: calibrated P(MaxDD_13w >= 25%) on real weekly OHLC.
  4. Entry/Exit Checklist: 12 metrics with causal expanding historical ranks and
     clean abstain semantics (abstain ONLY on missing/broken data or unvalidated
     tail-risk; cheap valuation + bearish momentum is surfaced as a normal regime
     note, NOT an error).
"""
from __future__ import annotations

import bisect
import datetime
import json
import math
import os
from typing import Any

from .mvrv_ratio_store import DEFAULT_MVRV_RATIO_PATH, load_daily_mvrv_and_cap
from .ohlc_store import DEFAULT_OHLC_PATH, load_closed_weekly_ohlc
from .stablecoin_store import DEFAULT_STABLECOIN_PATH, load_daily_stablecoins
from .us10y_store import DEFAULT_US10Y_PATH, load_daily_us10y


def _ema_list(vals: list[float], length: int) -> list[float]:
    alpha = 2.0 / (length + 1.0)
    out: list[float] = []
    prev = vals[0]
    for v in vals:
        prev = alpha * v + (1.0 - alpha) * prev
        out.append(prev)
    return out


def compute_cipherb_wt_on_ohlc(
    weeks: list[dict[str, Any]],
    n1: int = 9,
    n2: int = 12,
    sma_len: int = 3,
) -> tuple[list[float | None], list[float | None]]:
    """Compute causal WaveTrend (wt1, wt2 = SMA(wt1, 3)) on closed weekly OHLC."""
    n = len(weeks)
    if n == 0:
        return [], []
    hlc3 = [(w['high'] + w['low'] + w['close']) / 3.0 for w in weeks]
    esa = _ema_list(hlc3, n1)
    d = _ema_list([abs(hlc3[i] - esa[i]) for i in range(n)], n1)
    ci = [(hlc3[i] - esa[i]) / (0.015 * d[i]) if d[i] > 1e-12 else 0.0 for i in range(n)]
    wt1_raw = _ema_list(ci, n2)
    wt1: list[float | None] = [wt1_raw[i] if i >= n2 else None for i in range(n)]
    wt2: list[float | None] = [None] * n
    for i in range(n2 + sma_len - 1, n):
        win = [wt1[k] for k in range(i - sma_len + 1, i + 1)]
        if all(x is not None for x in win):
            wt2[i] = sum(float(x) for x in win) / sma_len
    return wt1, wt2


def _load_daily_mvrv_ranks(
    scores_path: str = 'data/history/scores.json',
    as_of_date: datetime.date | str | None = None,
) -> list[tuple[datetime.date, float]]:
    """Return sorted (date, causal_mvrv_pct) strictly <= as_of_date."""
    if not os.path.exists(scores_path):
        return []
    as_of_dt: datetime.date | None = None
    if isinstance(as_of_date, str):
        as_of_dt = datetime.date.fromisoformat(as_of_date[:10])
    elif isinstance(as_of_date, datetime.date):
        as_of_dt = as_of_date
    raw_by_d: dict[datetime.date, float] = {}
    try:
        for row in json.load(open(scores_path, encoding='utf-8')):
            d_str = str(row.get('date', ''))[:10]
            mv = row.get('mvrv')
            if not d_str or mv is None:
                continue
            d = datetime.date.fromisoformat(d_str)
            if as_of_dt is not None and d > as_of_dt:
                continue
            raw_by_d[d] = float(mv)
    except Exception:
        return []

    buf: list[float] = []
    out: list[tuple[datetime.date, float]] = []
    for d in sorted(raw_by_d):
        v = raw_by_d[d]
        rank = bisect.bisect_right(buf, v) / len(buf) if buf else 0.5
        out.append((d, rank))
        bisect.insort(buf, v)
    return out


def _load_daily_score_field(
    field: str,
    scores_path: str = 'data/history/scores.json',
    as_of_date: datetime.date | str | None = None,
) -> list[tuple[datetime.date, float]]:
    """Return sorted (date, field_value) strictly <= as_of_date."""
    if not os.path.exists(scores_path):
        return []
    as_of_dt: datetime.date | None = None
    if isinstance(as_of_date, str):
        as_of_dt = datetime.date.fromisoformat(as_of_date[:10])
    elif isinstance(as_of_date, datetime.date):
        as_of_dt = as_of_date
    raw_by_d: dict[datetime.date, float] = {}
    try:
        for row in json.load(open(scores_path, encoding='utf-8')):
            d_str = str(row.get('date', ''))[:10]
            val = row.get(field)
            if not d_str or val is None:
                continue
            d = datetime.date.fromisoformat(d_str)
            if as_of_dt is not None and d > as_of_dt:
                continue
            raw_by_d[d] = float(val)
    except Exception:
        return []
    return [(d, raw_by_d[d]) for d in sorted(raw_by_d)]


def _avg_ranks(vals: list[float]) -> list[float]:
    n = len(vals)
    order = sorted(range(n), key=lambda idx: vals[idx])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i + 1
        while j < n and vals[order[j]] == vals[order[i]]:
            j += 1
        avg_r = 0.5 * (i + j - 1)
        for k in range(i, j):
            ranks[order[k]] = avg_r
        i = j
    return ranks


def _spearman_rho(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 3 or n != len(ys):
        return None
    rx = _avg_ranks(xs)
    ry = _avg_ranks(ys)
    mx = sum(rx) / n
    my = sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    dx = sum((a - mx) ** 2 for a in rx)
    dy = sum((b - my) ** 2 for b in ry)
    denom = math.sqrt(dx * dy)
    return (num / denom) if denom > 1e-12 else 0.0


STRATEGY_POSITION_DEFS = {
    'pyr_max': {'mode': 'Pyramid_Max', 'label': '20/30/50 · Піраміда'},
    'pyr_soft': {'mode': 'Staged_50_50', 'label': '50/50 · Поетапний'},
    '100_100': {'mode': 'V52_Index_Threshold', 'label': '100/100 · Один ордер'},
}


def _new_position_ledger() -> dict[str, Any]:
    """Per-strategy lot ledger: remembers every entry price/date and realized P&L."""
    return {
        'lots': [],
        'cycle_start_date': None,
        'cycle_cost_pct': 0.0,
        'cycle_realized_usd_per_100': 0.0,
        'realized_usd_per_100': 0.0,
        'last_closed_trade': None,
    }


def _ledger_apply_target(ledger: dict[str, Any], old_alloc: float, new_alloc: float, price: float | None, date_iso: str) -> None:
    """Apply an allocation change (target decided at close, executed at next open) to the lot ledger."""
    old = max(0.0, min(1.0, float(old_alloc)))
    new = max(0.0, min(1.0, float(new_alloc)))
    if abs(new - old) < 1e-9 or price is None or float(price) <= 0:
        return
    px = float(price)
    if new > old:
        delta = new - old
        if old <= 1e-9:
            ledger['cycle_start_date'] = date_iso
            ledger['cycle_cost_pct'] = 0.0
            ledger['cycle_realized_usd_per_100'] = 0.0
        ledger['lots'].append({
            'date': date_iso,
            'price': round(px, 2),
            'alloc_pct': round(delta * 100.0, 2),
            'remaining_pct': round(delta * 100.0, 2),
        })
        ledger['cycle_cost_pct'] += delta * 100.0
        return

    sold = old - new
    rem_total = sum(float(l['remaining_pct']) for l in ledger['lots']) / 100.0
    if rem_total <= 1e-12:
        return
    frac_sold = min(1.0, sold / rem_total)
    realized_usd = 0.0
    kept: list[dict[str, Any]] = []
    for lot in ledger['lots']:
        rem = float(lot['remaining_pct']) / 100.0
        take = rem * frac_sold
        if lot.get('price'):
            realized_usd += take * (px / float(lot['price']) - 1.0) * 100.0
        lot_rem = rem - take
        lot['remaining_pct'] = round(lot_rem * 100.0, 2)
        if lot_rem > 1e-9:
            kept.append(lot)
    ledger['lots'] = kept
    ledger['realized_usd_per_100'] += realized_usd
    ledger['cycle_realized_usd_per_100'] += realized_usd
    if new <= 1e-9:
        cost_pct = ledger['cycle_cost_pct']
        pnl_usd = ledger['cycle_realized_usd_per_100']
        ledger['last_closed_trade'] = {
            'entry_date': ledger['cycle_start_date'],
            'exit_date': date_iso,
            'exit_price': round(px, 2),
            'pnl_usd_per_100': round(pnl_usd, 2),
            'pnl_pct': round(pnl_usd / cost_pct * 100.0, 1) if cost_pct > 0 else None,
        }
        ledger['cycle_start_date'] = None
        ledger['cycle_cost_pct'] = 0.0
        ledger['cycle_realized_usd_per_100'] = 0.0


def _summarize_position(ledger: dict[str, Any], alloc: float, ref_price: float | None,
                        stop_price: float | None = None, peak_price: float | None = None) -> dict[str, Any]:
    """Build the public strategy-position snapshot (lots, avg entry, unrealized P&L at ref_price)."""
    lots = [l for l in ledger['lots'] if float(l.get('remaining_pct', 0)) > 0.001]
    cost = sum(float(l['remaining_pct']) for l in lots)  # USD per $100 capital
    qty = sum(float(l['remaining_pct']) / float(l['price']) for l in lots if l.get('price'))
    avg_entry = (cost / qty) if qty > 0 else None
    value = (qty * float(ref_price)) if (ref_price and qty > 0) else None
    if cost > 0 and value is not None:
        pnl_usd = value - cost
        pnl_pct = (value / cost - 1.0) * 100.0
    else:
        pnl_usd = None
        pnl_pct = None
    return {
        'allocation_pct': int(round(max(0.0, min(1.0, float(alloc))) * 100)),
        'in_position': alloc > 1e-9,
        'entry_date': lots[0]['date'] if lots else None,
        'last_entry_date': lots[-1]['date'] if lots else None,
        'avg_entry_price': round(avg_entry, 2) if avg_entry is not None else None,
        'lots': [
            {
                'date': l['date'],
                'price': l['price'],
                'alloc_pct': l.get('alloc_pct', l['remaining_pct']),
                'remaining_pct': l['remaining_pct'],
                'pending': bool(l.get('pending')),
            }
            for l in lots
        ],
        'cost_usd_per_100': round(cost, 2),
        'value_usd_per_100': round(value, 2) if value is not None else None,
        'unrealized_pnl_pct': round(pnl_pct, 2) if pnl_pct is not None else None,
        'unrealized_pnl_usd_per_100': round(pnl_usd, 2) if pnl_usd is not None else None,
        'stop_price': round(float(stop_price), 2) if stop_price else None,
        'trailing_peak_price': round(float(peak_price), 2) if peak_price else None,
        'realized_usd_per_100': round(ledger['realized_usd_per_100'], 2),
        'last_closed_trade': ledger['last_closed_trade'],
    }


def compute_causal_weekly_history(
    as_of_date: datetime.date | str | None = None,
    ohlc_path: str = DEFAULT_OHLC_PATH,
    scores_path: str = 'data/history/scores.json',
    mvrv_ratio_path: str = DEFAULT_MVRV_RATIO_PATH,
) -> list[dict[str, Any]]:
    """Compute strictly causal weekly D1 + Smart Purged-IC v5.2 series (0% lookahead)."""
    if as_of_date is None:
        as_of = datetime.date.today()
    elif isinstance(as_of_date, str):
        as_of = datetime.date.fromisoformat(as_of_date[:10])
    else:
        as_of = as_of_date

    weeks = load_closed_weekly_ohlc(as_of_date=as_of, ohlc_path=ohlc_path)
    n = len(weeks)
    if n < 40:
        return []

    wt1_list, wt2_list = compute_cipherb_wt_on_ohlc(weeks)
    mvrv_ranks = _load_daily_mvrv_ranks(scores_path=scores_path, as_of_date=as_of)
    mvrv_caps = load_daily_mvrv_and_cap(as_of_date=as_of, path=mvrv_ratio_path)
    cvdd_series = _load_daily_score_field('cvdd_ratio', scores_path=scores_path, as_of_date=as_of)
    puell_series = _load_daily_score_field('puell', scores_path=scores_path, as_of_date=as_of)
    dxy_series = _load_daily_score_field('dxy', scores_path=scores_path, as_of_date=as_of)
    us10y_series = load_daily_us10y(as_of_date=as_of, path=DEFAULT_US10Y_PATH)
    stable_series = load_daily_stablecoins(as_of_date=as_of, path=DEFAULT_STABLECOIN_PATH)

    closes = [w['close'] for w in weeks]
    highs = [w['high'] for w in weeks]
    lows = [w['low'] for w in weeks]
    ret1: list[float | None] = [None]
    for i in range(1, n):
        c0, c1 = closes[i - 1], closes[i]
        ret1.append(math.log(c1 / c0) if (c0 > 0 and c1 > 0) else None)

    sma40_in = False
    cb_in = False
    v52_in = False
    v52_trade_peak = 0.0
    # Pyramid Max: 20% <=22, 50% <=16, 100% <=12 or +15pt rebound; exit 100% >=80 or AdaptTS
    pmax_alloc = 0.0
    pmax_peak = 0.0
    pmax_min_v = 100.0
    pmax_buying = True
    # Pyramid Soft: 20% <=25, 50% <=18, 100% <=12 or +15pt rebound; exit 30% >=75, rest >=80 or AdaptTS
    psoft_alloc = 0.0
    psoft_peak = 0.0
    psoft_min_v = 100.0
    psoft_buying = True
    mv_idx = mv_cap_idx = cv_idx = pu_idx = dxy_idx = y10_idx = st_idx = 0
    last_mv_pct: float | None = None
    last_mvrv_ratio: float | None = None
    last_rcap: float | None = None
    last_cvdd: float | None = None
    last_puell: float | None = None
    last_dxy: float | None = None
    last_y10: float | None = None
    last_stable: float | None = None
    wt1_buf: list[float] = []

    running_ath = highs[0]
    log_mvrv_hist: list[float | None] = []
    rcap_hist: list[float | None] = []
    cvdd_hist: list[float | None] = []
    puell_hist: list[float | None] = []
    dxy_hist: list[float | None] = []
    dxy_vs_sma_hist: list[float | None] = []
    y10_hist: list[float | None] = []
    y10_vs_sma_hist: list[float | None] = []
    stable_hist: list[float | None] = []
    stable_roc26_hist: list[float | None] = []

    core_sub_names = ('cb4y', 'cvdd4', 'mcap', 'puell4', 'cb_div')
    sub_names = ('cb4y', 'cvdd4', 'mcap', 'puell4', 'cb_div', 'st_roc4')
    sub_hist: dict[str, list[float | None]] = {k: [] for k in sub_names}
    out: list[dict[str, Any]] = []
    position_ledgers: dict[str, dict[str, Any]] = {k: _new_position_ledger() for k in STRATEGY_POSITION_DEFS}
    ledger_alloc: dict[str, float] = {k: 0.0 for k in STRATEGY_POSITION_DEFS}
    pending_alloc: dict[str, float] = {k: 0.0 for k in STRATEGY_POSITION_DEFS}

    for i, w in enumerate(weeks):
        wk_close = w['week_close']
        # Execute last week's target decision at this week's Monday open (t+1 parity)
        for _sk in STRATEGY_POSITION_DEFS:
            if abs(pending_alloc[_sk] - ledger_alloc[_sk]) > 1e-9:
                _ledger_apply_target(position_ledgers[_sk], ledger_alloc[_sk], pending_alloc[_sk],
                                     w.get('open'), w['date'])
                ledger_alloc[_sk] = pending_alloc[_sk]
        while mv_idx < len(mvrv_ranks) and mvrv_ranks[mv_idx][0] <= wk_close:
            last_mv_pct = mvrv_ranks[mv_idx][1]
            mv_idx += 1
        while mv_cap_idx < len(mvrv_caps) and mvrv_caps[mv_cap_idx][0] <= wk_close:
            last_mvrv_ratio = mvrv_caps[mv_cap_idx][1]
            last_rcap = mvrv_caps[mv_cap_idx][2]
            mv_cap_idx += 1
        while cv_idx < len(cvdd_series) and cvdd_series[cv_idx][0] <= wk_close:
            last_cvdd = cvdd_series[cv_idx][1]
            cv_idx += 1
        while pu_idx < len(puell_series) and puell_series[pu_idx][0] <= wk_close:
            last_puell = puell_series[pu_idx][1]
            pu_idx += 1
        while dxy_idx < len(dxy_series) and dxy_series[dxy_idx][0] <= wk_close:
            last_dxy = dxy_series[dxy_idx][1]
            dxy_idx += 1
        dxy_hist.append(last_dxy)
        dxy_sma20: float | None = None
        dxy_vs_sma: float | None = None
        if len(dxy_hist) >= 20 and all(x is not None and x > 0 for x in dxy_hist[-20:]):
            dxy_sma20 = sum(float(x) for x in dxy_hist[-20:]) / 20.0
            dxy_vs_sma = (float(last_dxy) / dxy_sma20 - 1.0) * 100.0
        dxy_vs_sma_hist.append(dxy_vs_sma)
        while y10_idx < len(us10y_series) and us10y_series[y10_idx][0] <= wk_close:
            last_y10 = us10y_series[y10_idx][1]
            y10_idx += 1
        y10_hist.append(last_y10)
        y10_sma20: float | None = None
        y10_vs_sma: float | None = None
        if len(y10_hist) >= 20 and all(x is not None and x > 0 for x in y10_hist[-20:]):
            y10_sma20 = sum(float(x) for x in y10_hist[-20:]) / 20.0
            y10_vs_sma = float(last_y10) - y10_sma20
        y10_vs_sma_hist.append(y10_vs_sma)
        while st_idx < len(stable_series) and stable_series[st_idx][0] <= wk_close:
            last_stable = stable_series[st_idx][1]
            st_idx += 1
        stable_hist.append(last_stable)
        st_roc26: float | None = None
        if i >= 26 and last_stable is not None and stable_hist[i - 26] is not None and float(stable_hist[i - 26]) >= 5e9:
            st_roc26 = math.log(float(last_stable) / float(stable_hist[i - 26]))
        stable_roc26_hist.append(st_roc26)

        sma40 = sum(closes[i - 39:i + 1]) / 40.0 if i >= 39 else None
        if sma40 is not None:
            if not sma40_in and w['close'] > sma40:
                sma40_in = True
            elif sma40_in and w['close'] < sma40:
                sma40_in = False

        prev_cb_in = cb_in
        veto_blocked = False
        w1, w2 = wt1_list[i], wt2_list[i]
        wt1_rank: float | None = None
        if w1 is not None:
            wt1_rank = (bisect.bisect_right(wt1_buf, float(w1)) / len(wt1_buf) * 100.0) if wt1_buf else 50.0
            bisect.insort(wt1_buf, float(w1))
        if w1 is not None and w2 is not None:
            spread = w1 - w2
            if not cb_in and spread >= 2.0:
                cb_in = True
            elif cb_in and spread <= -2.0:
                if last_mv_pct is not None and last_mv_pct <= 0.25:
                    veto_blocked = True
                else:
                    cb_in = False

        running_ath = max(running_ath, highs[i])
        low_4y = min(lows[max(0, i - 207):i + 1])
        dd_ath_pct = (closes[i] / running_ath - 1.0) * 100.0 if running_ath > 0 else 0.0
        log_dd = math.log(closes[i] / running_ath) if (running_ath > 0 and closes[i] > 0) else 0.0

        r_win = [r for r in ret1[max(1, i - 51):i + 1] if r is not None]
        vol52 = None
        if len(r_win) >= 26:
            mu_r = sum(r_win) / len(r_win)
            var_r = sum((x - mu_r) ** 2 for x in r_win) / (len(r_win) - 1)
            vol52 = math.sqrt(max(0.0, var_r)) * math.sqrt(52.0)
        vdd = (log_dd / vol52) if (vol52 is not None and vol52 > 0.05) else None

        cur_log_mv = math.log(last_mvrv_ratio) if (last_mvrv_ratio is not None and last_mvrv_ratio > 0) else None
        log_mvrv_hist.append(cur_log_mv)
        rcap_hist.append(last_rcap)
        cvdd_hist.append(last_cvdd)
        puell_hist.append(last_puell)

        cb4y_sc: float | None = None
        lo_4y_ratio: float | None = None
        hi_4y_ratio: float | None = None
        realized_price: float | None = None
        if cur_log_mv is not None and last_mvrv_ratio is not None:
            win_4y = [x for x in log_mvrv_hist[max(0, i - 207):i + 1] if x is not None]
            if len(win_4y) >= 26:
                lo_4y, hi_4y = min(win_4y), max(win_4y)
                if (hi_4y - lo_4y) > 1e-9:
                    cb4y_sc = min(100.0, max(0.0, (cur_log_mv - lo_4y) / (hi_4y - lo_4y) * 100.0))
                lo_4y_ratio, hi_4y_ratio = math.exp(lo_4y), math.exp(hi_4y)
            realized_price = closes[i] / last_mvrv_ratio

        cvdd_4y_sc: float | None = None
        if last_cvdd is not None:
            c_win = sorted(x for x in cvdd_hist[max(0, i - 207):i + 1] if x is not None)
            if len(c_win) >= 26:
                cvdd_4y_sc = bisect.bisect_right(c_win, last_cvdd) / len(c_win) * 100.0

        puell_4y_sc: float | None = None
        if last_puell is not None:
            p_win = sorted(x for x in puell_hist[max(0, i - 207):i + 1] if x is not None)
            if len(p_win) >= 26:
                puell_4y_sc = bisect.bisect_right(p_win, last_puell) / len(p_win) * 100.0

        mcap_adj_sc: float | None = None
        exp_amp: float | None = None
        if cur_log_mv is not None and last_rcap is not None and last_rcap > 1e6 and i >= 104:
            xs, ys = [], []
            for k in range(max(0, i - 520), i):
                lm_k, rc_k = log_mvrv_hist[k], rcap_hist[k]
                if lm_k is not None and rc_k is not None and rc_k > 1e6:
                    xs.append(math.log10(rc_k))
                    ys.append(abs(lm_k))
            if len(xs) >= 52:
                mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
                vx = sum((x - mx) ** 2 for x in xs)
                slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / vx if vx > 1e-9 else 0.0
                exp_amp = max(0.15, (my - slope * mx) + slope * math.log10(last_rcap))
                mcap_adj_sc = 100.0 / (1.0 + math.exp(-1.5 * (cur_log_mv / exp_amp - 0.35)))

        cb_div_sc: float | None = None
        if i >= 26 and w1 is not None:
            w26 = [float(wt1_list[k]) for k in range(i - 26, i + 1) if wt1_list[k] is not None]
            if len(w26) >= 15:
                p_lo, p_hi = min(lows[i - 26:i + 1]), max(highs[i - 26:i + 1])
                w_lo, w_hi = min(w26), max(w26)
                p_pos = (closes[i] - p_lo) / max(1e-9, p_hi - p_lo)
                w_pos = (float(w1) - w_lo) / max(1e-9, w_hi - w_lo)
                cb_div_sc = min(100.0, max(0.0, 50.0 + (p_pos - w_pos) * 50.0))

        st_roc4_sc: float | None = None
        if st_roc26 is not None:
            st_win = sorted(x for x in stable_roc26_hist[max(0, i - 207):i + 1] if x is not None)
            if len(st_win) >= 26:
                st_roc4_sc = bisect.bisect_right(st_win, st_roc26) / len(st_win) * 100.0

        cur_subs = {
            'cb4y': cb4y_sc,
            'cvdd4': cvdd_4y_sc,
            'mcap': mcap_adj_sc,
            'puell4': puell_4y_sc,
            'cb_div': cb_div_sc,
            'st_roc4': st_roc4_sc,
        }
        for k in sub_names:
            sub_hist[k].append(cur_subs[k])

        avail = {k: cur_subs[k] for k in sub_names if cur_subs[k] is not None}
        smart_bri: float | None = None
        weights_pct: dict[str, float] = {}
        dxy_ic_13w: float | None = None
        dxy_adj_pts = 0.0
        y10_ic_13w: float | None = None
        y10_adj_pts = 0.0
        macro_adj_pts = 0.0
        if len(avail) >= 2:
            ic_w: dict[str, float] = {}
            if i >= 104:
                m_start = max(0, i - 260)
                m_end = i - 51  # strictly matured 52w outcomes: m + 52 <= i
                for k in avail:
                    arr_k = sub_hist[k]
                    pts_x: list[float] = []
                    pts_y: list[float] = []
                    for m in range(m_start, m_end):
                        xv = arr_k[m]
                        if xv is not None and closes[m] > 0 and closes[m + 52] > 0:
                            pts_x.append(xv)
                            pts_y.append(math.log(closes[m + 52] / closes[m]))
                    if len(pts_x) >= 40:
                        rho = _spearman_rho(pts_x, pts_y)
                        ic_w[k] = (max(0.05, -rho) ** 2) if rho is not None else 0.05
                    elif k in core_sub_names:
                        ic_w[k] = 0.05
                    else:
                        ic_w[k] = 0.0  # zero cold-start weight until 40 matured 52w observations
            else:
                ic_w = {k: (1.0 if k in core_sub_names else 0.0) for k in avail}

            sw = sum(ic_w.values())
            dxy_ic_13w: float | None = None
            dxy_adj_pts = 0.0
            if i >= 104 and dxy_vs_sma is not None:
                m_start_d = max(20, i - 260)
                m_end_d = i - 12  # strictly matured 13w outcomes: m + 13 <= i
                dx_x: list[float] = []
                dx_y: list[float] = []
                for m in range(m_start_d, m_end_d):
                    dv = dxy_vs_sma_hist[m]
                    if dv is not None and closes[m] > 0 and closes[m + 13] > 0:
                        dx_x.append(dv)
                        dx_y.append(math.log(closes[m + 13] / closes[m]))
                dxy_ic_13w = _spearman_rho(dx_x, dx_y) if len(dx_x) >= 40 else None
                if dxy_vs_sma > 0.0 and dxy_ic_13w is not None and dxy_ic_13w < 0.0:
                    strength = min(1.0, max(0.0, -dxy_ic_13w) * 2.0)
                    dxy_adj_pts = strength * 6.0 * math.tanh(dxy_vs_sma / 2.5)
            if i >= 104 and y10_vs_sma is not None:
                m_start_y = max(20, i - 260)
                m_end_y = i - 12
                yx_x: list[float] = []
                yx_y: list[float] = []
                for m in range(m_start_y, m_end_y):
                    yv = y10_vs_sma_hist[m]
                    if yv is not None and closes[m] > 0 and closes[m + 13] > 0:
                        yx_x.append(yv)
                        yx_y.append(math.log(closes[m + 13] / closes[m]))
                y10_ic_13w = _spearman_rho(yx_x, yx_y) if len(yx_x) >= 40 else None
                if y10_vs_sma > 0.0 and y10_ic_13w is not None and y10_ic_13w < 0.0:
                    st_y = min(1.0, max(0.0, -y10_ic_13w) * 2.0)
                    y10_adj_pts = st_y * 6.0 * math.tanh(y10_vs_sma / 0.40)
            macro_adj_pts = 0.70 * dxy_adj_pts + 0.30 * y10_adj_pts
            if sw > 0:
                raw_smart = sum(ic_w[k] * avail[k] for k in ic_w) / sw
                smart_bri = round(soft_risk_compress(raw_smart + macro_adj_pts), 1)
                weights_pct = {k: round(ic_w[k] / sw * 100.0, 1) for k in ic_w}

        prev_v52_in = v52_in
        v52_stop_dd = max(0.18, min(0.30, 0.60 * (vol52 if vol52 is not None else 0.50)))
        if v52_in:
            v52_trade_peak = max(v52_trade_peak, closes[i])
        if smart_bri is not None:
            if not v52_in and smart_bri <= 20.0:
                v52_in = True
                v52_trade_peak = closes[i]
            elif v52_in and (
                smart_bri >= 80.0
                or (v52_trade_peak > 0 and closes[i] <= v52_trade_peak * (1.0 - v52_stop_dd) and smart_bri > 30.0)
            ):
                v52_in = False
                v52_trade_peak = 0.0
        v52_stop_price = round(v52_trade_peak * (1.0 - v52_stop_dd), 2) if (v52_in and v52_trade_peak > 0) else None

        # Replay Pyramid Max (20/30/50 -> >=80 + AdaptTS)
        if pmax_alloc > 0:
            pmax_peak = max(pmax_peak, closes[i])
        if smart_bri is not None:
            if pmax_buying:
                for ta, th in ((0.2, 22.0), (0.5, 16.0), (1.0, 12.0)):
                    if pmax_alloc < ta and smart_bri <= th:
                        pmax_alloc = ta
                        pmax_peak = max(pmax_peak, closes[i])
                if pmax_alloc > 0:
                    pmax_min_v = min(pmax_min_v, smart_bri)
                    if pmax_alloc < 1.0 and pmax_min_v <= 20.0 and smart_bri >= pmax_min_v + 15.0:
                        pmax_alloc = 1.0
                        pmax_peak = max(pmax_peak, closes[i])
                        pmax_buying = False
                if pmax_alloc >= 1.0:
                    pmax_buying = False
            if pmax_alloc > 0:
                if smart_bri >= 80.0 or (pmax_peak > 0 and closes[i] <= pmax_peak * (1.0 - v52_stop_dd) and smart_bri > 30.0):
                    pmax_alloc = 0.0
                    pmax_peak = 0.0
                    pmax_min_v = 100.0
                    pmax_buying = True

        # Replay Best 50/50 (BotConfirm: 50% <=20, +50% <=12 or +15pt rebound; exit 50% >=75, rest >=85 or AdaptTS)
        if psoft_alloc > 0:
            psoft_peak = max(psoft_peak, closes[i])
        if smart_bri is not None:
            if psoft_buying:
                for ta, th in ((0.5, 20.0), (1.0, 12.0)):
                    if psoft_alloc < ta and smart_bri <= th:
                        psoft_alloc = ta
                        psoft_peak = max(psoft_peak, closes[i])
                if psoft_alloc > 0:
                    psoft_min_v = min(psoft_min_v, smart_bri)
                    if psoft_alloc < 1.0 and psoft_min_v <= 20.0 and smart_bri >= psoft_min_v + 15.0:
                        psoft_alloc = 1.0
                        psoft_peak = max(psoft_peak, closes[i])
                        psoft_buying = False
                if psoft_alloc >= 1.0:
                    psoft_buying = False
            if psoft_alloc > 0:
                if psoft_alloc > 0.5 and smart_bri >= 75.0:
                    psoft_alloc = 0.5
                    psoft_buying = False
                if smart_bri >= 85.0 or (psoft_peak > 0 and closes[i] <= psoft_peak * (1.0 - v52_stop_dd) and smart_bri > 30.0):
                    psoft_alloc = 0.0
                    psoft_peak = 0.0
                    psoft_min_v = 100.0
                    psoft_buying = True

        # Target allocations decided on this closed week (executed at next week's open)
        pending_alloc['100_100'] = 1.0 if v52_in else 0.0
        pending_alloc['pyr_max'] = pmax_alloc
        pending_alloc['pyr_soft'] = psoft_alloc

        eff_amp = cb4y_sc if cb4y_sc is not None else 50.0
        amp_dict = {
            'method': 'smart_purged_ic_v1',
            'mvrv_ratio': round(last_mvrv_ratio, 3) if last_mvrv_ratio is not None else None,
            'realized_price': round(realized_price, 2) if realized_price is not None else None,
            'realized_cap_b_usd': round(last_rcap / 1e9, 1) if last_rcap is not None else None,
            'mvrv_ratio_4y_min': round(lo_4y_ratio, 3) if lo_4y_ratio is not None else None,
            'mvrv_ratio_4y_max': round(hi_4y_ratio, 3) if hi_4y_ratio is not None else None,
            'running_ath': round(running_ath, 2),
            'low_4y': round(low_4y, 2),
            'dd_from_ath_pct': round(dd_ath_pct, 1),
            'vol52_ann_pct': round(vol52 * 100.0, 1) if vol52 is not None else None,
            'vol_scaled_dd': round(vdd, 2) if vdd is not None else None,
            'amp_score': round(eff_amp, 1),
            'cvdd_4y_score': round(cvdd_4y_sc, 1) if cvdd_4y_sc is not None else None,
            'puell_4y_score': round(puell_4y_sc, 1) if puell_4y_sc is not None else None,
            'mcap_adj_score': round(mcap_adj_sc, 1) if mcap_adj_sc is not None else None,
            'cb_div_score': round(cb_div_sc, 1) if cb_div_sc is not None else None,
            'stable_roc4_score': round(st_roc4_sc, 1) if st_roc4_sc is not None else None,
            'stable_supply_b_usd': round(last_stable / 1e9, 1) if last_stable is not None else None,
            'expected_mvrv_amp': round(exp_amp, 3) if exp_amp is not None else None,
            'smart_weights_pct': weights_pct,
            'dxy_sma20w': round(dxy_sma20, 3) if dxy_sma20 is not None else None,
            'dxy_ic_13w': round(dxy_ic_13w, 4) if dxy_ic_13w is not None else None,
            'dxy_macro_adj': round(dxy_adj_pts, 2),
            'us10y_now': round(last_y10, 3) if last_y10 is not None else None,
            'us10y_sma20w': round(y10_sma20, 3) if y10_sma20 is not None else None,
            'us10y_ic_13w': round(y10_ic_13w, 4) if y10_ic_13w is not None else None,
            'us10y_macro_adj': round(y10_adj_pts, 2),
            'macro_pressure_adj': round(macro_adj_pts, 2),
            'smart_btcbri': smart_bri,
            'risk_adjustment_pts': round((eff_amp - 50.0) * 0.35, 1),
        }
        sp = round(float(w1) - float(w2), 2) if (w1 is not None and w2 is not None) else None
        out.append({
            'week_open': w['date'],
            'week_close': wk_close.isoformat(),
            'open': w['open'],
            'high': w['high'],
            'low': w['low'],
            'close': w['close'],
            'sma40': sma40,
            'sma40_in_pos': sma40_in,
            'cb_in_pos': cb_in,
            'prev_cb_in_pos': prev_cb_in,
            'wt1': round(float(w1), 2) if w1 is not None else None,
            'wt2': round(float(w2), 2) if w2 is not None else None,
            'wt_spread': sp,
            'wt1_causal_rank': round(wt1_rank, 1) if wt1_rank is not None else None,
            'veto_blocked_exit': veto_blocked,
            'mvrv_pct': round(last_mv_pct, 4) if last_mv_pct is not None else None,
            'causal_v52': smart_bri,
            'v52_in_pos': v52_in,
            'prev_v52_in_pos': prev_v52_in,
            'v52_stop_dd': round(v52_stop_dd, 4),
            'v52_stop_dd_pct': round(v52_stop_dd * 100.0, 1),
            'v52_stop_price': v52_stop_price,
            'pyr_max_alloc_pct': int(round(pmax_alloc * 100)),
            'pyr_max_min_v52': round(pmax_min_v, 1) if pmax_min_v < 100.0 else None,
            'pyr_soft_alloc_pct': int(round(psoft_alloc * 100)),
            'pyr_soft_min_v52': round(psoft_min_v, 1) if psoft_min_v < 100.0 else None,
            'cycle_amplitude': amp_dict,
        })
    # Pending target from the latest closed week (executes next Monday open; proxied by last close)
    for _sk in STRATEGY_POSITION_DEFS:
        if abs(pending_alloc[_sk] - ledger_alloc[_sk]) > 1e-9:
            _next_open = (datetime.date.fromisoformat(out[-1]['week_close']) + datetime.timedelta(days=1)).isoformat()
            _ledger_apply_target(position_ledgers[_sk], ledger_alloc[_sk], pending_alloc[_sk],
                                 closes[-1], _next_open)
            for _lot in position_ledgers[_sk]['lots']:
                if _lot['date'] == _next_open:
                    _lot['pending'] = True
            ledger_alloc[_sk] = pending_alloc[_sk]
    if out:
        __last_row = out[-1]
        _stop_dd_last = float(__last_row.get('v52_stop_dd') or 0.0)
        _stops = {
            '100_100': (__last_row.get('v52_stop_price'), v52_trade_peak),
            'pyr_max': (pmax_peak * (1.0 - _stop_dd_last) if pmax_peak > 0 else None, pmax_peak),
            'pyr_soft': (psoft_peak * (1.0 - _stop_dd_last) if psoft_peak > 0 else None, psoft_peak),
        }
        _strategies = {}
        for _sk, _def in STRATEGY_POSITION_DEFS.items():
            _stop_px, _peak_px = _stops[_sk]
            _entry = _summarize_position(position_ledgers[_sk], ledger_alloc[_sk], closes[-1],
                                         stop_price=_stop_px, peak_price=_peak_px)
            _entry.update({'mode': _def['mode'], 'label': _def['label']})
            _strategies[_sk] = _entry
        out[-1]['strategy_positions'] = {
            'as_of': out[-1]['week_close'],
            'price_ref': round(closes[-1], 2),
            'strategies': _strategies,
        }
    return out


def compute_causal_d1_state(
    as_of_date: datetime.date | str | None = None,
    ohlc_path: str = DEFAULT_OHLC_PATH,
    scores_path: str = 'data/history/scores.json',
    mvrv_ratio_path: str = DEFAULT_MVRV_RATIO_PATH,
) -> dict[str, Any]:
    """Return latest closed-week causal D1 Dual-Sleeve & Smart Purged-IC state."""
    hist = compute_causal_weekly_history(
        as_of_date=as_of_date,
        ohlc_path=ohlc_path,
        scores_path=scores_path,
        mvrv_ratio_path=mvrv_ratio_path,
    )
    if not hist:
        return {
            'available': False,
            'sma40_in_pos': None,
            'sma40_value': None,
            'last_closed_week': None,
            'last_closed_close': None,
            'cb_in_pos': None,
            'prev_cb_in_pos': None,
            'wt1': None,
            'wt2': None,
            'wt_spread': None,
            'veto_blocked_exit': False,
            'mvrv_pct_week': None,
        }
    last = hist[-1]
    return {
        'available': True,
        'sma40_in_pos': last['sma40_in_pos'],
        'sma40_value': round(last['sma40'], 2) if last['sma40'] is not None else None,
        'last_closed_week': last['week_open'],
        'last_closed_close': round(last['close'], 2),
        'cb_in_pos': last['cb_in_pos'],
        'prev_cb_in_pos': last['prev_cb_in_pos'],
        'wt1': last['wt1'],
        'wt2': last['wt2'],
        'wt_spread': last['wt_spread'],
        'wt1_causal_rank': last['wt1_causal_rank'],
        'veto_blocked_exit': last['veto_blocked_exit'],
        'mvrv_pct_week': last['mvrv_pct'],
        'v52_in_pos': last['v52_in_pos'],
        'prev_v52_in_pos': last['prev_v52_in_pos'],
        'v52_stop_dd_pct': last['v52_stop_dd_pct'],
        'v52_stop_price': last['v52_stop_price'],
        'pyr_max_alloc_pct': last['pyr_max_alloc_pct'],
        'pyr_max_min_v52': last['pyr_max_min_v52'],
        'pyr_soft_alloc_pct': last['pyr_soft_alloc_pct'],
        'pyr_soft_min_v52': last['pyr_soft_min_v52'],
        'cycle_amplitude': last['cycle_amplitude'],
        'strategy_positions': last.get('strategy_positions'),
    }


def soft_risk_compress(raw_score: float) -> float:
    """Smooth C1 tail compression keeping risk strictly in (1.0, 99.0).

    Leaves [15, 85] untouched and asymptotically compresses extreme tails
    instead of hard-clipping at 0 or 100, preserving monotonic ordering and
    reflecting that true cycle extremes are never known with 100% certainty.
    """
    if raw_score < 15.0:
        return 15.0 - 14.0 * math.tanh((15.0 - raw_score) / 20.0)
    if raw_score > 85.0:
        return 85.0 + 14.0 * math.tanh((raw_score - 85.0) / 20.0)
    return raw_score


def _score_daily_point_in_time(
    w_closed: dict[str, Any],
    cvdd_win_base: list[float],
    puell_win_base: list[float],
    mvrv_ratio: float | None,
    cvdd_today: float | None,
    puell_today: float | None,
    dxy_today: float | None = None,
    us10y_today: float | None = None,
) -> float | None:
    """Evaluate Smart Purged-IC v5.2 for a single day using strictly closed-week weights & 4Y corridors."""
    amp = (w_closed or {}).get('cycle_amplitude')
    if not isinstance(amp, dict):
        return None
    weights_pct = amp.get('smart_weights_pct') or {}
    if not weights_pct:
        return float(amp['smart_btcbri']) if amp.get('smart_btcbri') is not None else None

    cb4y_sc: float | None = None
    mcap_sc: float | None = None
    if mvrv_ratio is not None and mvrv_ratio > 0:
        cur_lm = math.log(float(mvrv_ratio))
        lo_r, hi_r = amp.get('mvrv_ratio_4y_min'), amp.get('mvrv_ratio_4y_max')
        if lo_r is not None and hi_r is not None and lo_r > 0 and hi_r > 0:
            lo_4y = min(math.log(float(lo_r)), cur_lm)
            hi_4y = max(math.log(float(hi_r)), cur_lm)
            if (hi_4y - lo_4y) > 1e-9:
                cb4y_sc = min(100.0, max(0.0, (cur_lm - lo_4y) / (hi_4y - lo_4y) * 100.0))
        exp_amp = amp.get('expected_mvrv_amp')
        if exp_amp is not None and float(exp_amp) > 1e-9:
            mcap_sc = 100.0 / (1.0 + math.exp(-1.5 * (cur_lm / float(exp_amp) - 0.35)))

    cvdd4_sc: float | None = None
    if cvdd_today is not None and len(cvdd_win_base) >= 25:
        c_win = sorted([*cvdd_win_base, float(cvdd_today)])
        cvdd4_sc = bisect.bisect_right(c_win, float(cvdd_today)) / len(c_win) * 100.0

    puell4_sc: float | None = None
    if puell_today is not None and len(puell_win_base) >= 25:
        p_win = sorted([*puell_win_base, float(puell_today)])
        puell4_sc = bisect.bisect_right(p_win, float(puell_today)) / len(p_win) * 100.0

    subs = {
        'cb4y': cb4y_sc if cb4y_sc is not None else amp.get('amp_score'),
        'cvdd4': cvdd4_sc if cvdd4_sc is not None else amp.get('cvdd_4y_score'),
        'mcap': mcap_sc if mcap_sc is not None else amp.get('mcap_adj_score'),
        'puell4': puell4_sc if puell4_sc is not None else amp.get('puell_4y_score'),
        'cb_div': amp.get('cb_div_score'),
        'st_roc4': amp.get('stable_roc4_score'),
    }
    w_sum = 0.0
    v_sum = 0.0
    for k, w in weights_pct.items():
        sv = subs.get(k)
        if sv is not None and w is not None and float(w) > 0:
            w_sum += float(w)
            v_sum += float(w) * float(sv)
    if w_sum <= 0:
        return float(amp['smart_btcbri']) if amp.get('smart_btcbri') is not None else None
    dxy_adj_pts = 0.0
    dxy_sma20 = amp.get('dxy_sma20w')
    dxy_ic = amp.get('dxy_ic_13w')
    if dxy_today is not None and dxy_sma20 and float(dxy_sma20) > 0 and dxy_ic is not None and float(dxy_ic) < 0.0:
        vs_sma = (float(dxy_today) / float(dxy_sma20) - 1.0) * 100.0
        if vs_sma > 0.0:
            strength = min(1.0, max(0.0, -float(dxy_ic)) * 2.0)
            dxy_adj_pts = strength * 6.0 * math.tanh(vs_sma / 2.5)
    elif dxy_today is None and amp.get('dxy_macro_adj') is not None:
        dxy_adj_pts = float(amp['dxy_macro_adj'])

    y10_adj_pts = 0.0
    y10_sma20 = amp.get('us10y_sma20w')
    y10_ic = amp.get('us10y_ic_13w')
    if us10y_today is not None and y10_sma20 and float(y10_sma20) > 0 and y10_ic is not None and float(y10_ic) < 0.0:
        vs_y10 = float(us10y_today) - float(y10_sma20)
        if vs_y10 > 0.0:
            st_y = min(1.0, max(0.0, -float(y10_ic)) * 2.0)
            y10_adj_pts = st_y * 6.0 * math.tanh(vs_y10 / 0.40)
    elif us10y_today is None and amp.get('us10y_macro_adj') is not None:
        y10_adj_pts = float(amp['us10y_macro_adj'])

    macro_adj_pts = 0.70 * dxy_adj_pts + 0.30 * y10_adj_pts
    return round(soft_risk_compress((v_sum / w_sum) + macro_adj_pts), 1)


def compute_v52_components(
    w_closed: dict[str, Any] | None,
    cvdd_win_base: list[float],
    puell_win_base: list[float],
    mvrv_ratio: float | None,
    cvdd_today: float | None,
    puell_today: float | None,
) -> dict[str, Any] | None:
    """Return the 3 human-facing v5.2 components (Valuation, MVRV Cycle, Momentum) & weights."""
    amp = (w_closed or {}).get('cycle_amplitude')
    if not isinstance(amp, dict):
        return None
    weights_pct = amp.get('smart_weights_pct') or {}

    cb4y_sc = amp.get('amp_score')
    mcap_sc = amp.get('mcap_adj_score')
    if mvrv_ratio is not None and mvrv_ratio > 0:
        cur_lm = math.log(float(mvrv_ratio))
        lo_r, hi_r = amp.get('mvrv_ratio_4y_min'), amp.get('mvrv_ratio_4y_max')
        if lo_r is not None and hi_r is not None and lo_r > 0 and hi_r > 0:
            lo_4y = min(math.log(float(lo_r)), cur_lm)
            hi_4y = max(math.log(float(hi_r)), cur_lm)
            if (hi_4y - lo_4y) > 1e-9:
                cb4y_sc = min(100.0, max(0.0, (cur_lm - lo_4y) / (hi_4y - lo_4y) * 100.0))
        exp_amp = amp.get('expected_mvrv_amp')
        if exp_amp is not None and float(exp_amp) > 1e-9:
            mcap_sc = 100.0 / (1.0 + math.exp(-1.5 * (cur_lm / float(exp_amp) - 0.35)))

    cvdd4_sc = amp.get('cvdd_4y_score')
    if cvdd_today is not None and len(cvdd_win_base) >= 25:
        c_win = sorted([*cvdd_win_base, float(cvdd_today)])
        cvdd4_sc = bisect.bisect_right(c_win, float(cvdd_today)) / len(c_win) * 100.0

    puell4_sc = amp.get('puell_4y_score')
    if puell_today is not None and len(puell_win_base) >= 25:
        p_win = sorted([*puell_win_base, float(puell_today)])
        puell4_sc = bisect.bisect_right(p_win, float(puell_today)) / len(p_win) * 100.0

    val_w_sum = 0.0
    val_v_sum = 0.0
    for k, sv in (('cb4y', cb4y_sc), ('cvdd4', cvdd4_sc), ('puell4', puell4_sc)):
        w = float(weights_pct.get(k) or 0.0)
        if sv is not None and w > 0:
            val_w_sum += w
            val_v_sum += w * float(sv)
    val_score = round(val_v_sum / val_w_sum) if val_w_sum > 0 else None
    cyc_w_sum = 0.0
    cyc_v_sum = 0.0
    for k, sv in (('mcap', mcap_sc), ('st_roc4', amp.get('stable_roc4_score'))):
        w = float(weights_pct.get(k) or 0.0)
        if sv is not None and w > 0:
            cyc_w_sum += w
            cyc_v_sum += w * float(sv)
    mcap_score = round(cyc_v_sum / cyc_w_sum) if cyc_w_sum > 0 else (round(float(mcap_sc)) if mcap_sc is not None else None)
    mom_score = round(float(amp['cb_div_score'])) if amp.get('cb_div_score') is not None else None

    w_mom = float(weights_pct.get('cb_div') or 0.0)
    w_tot = val_w_sum + cyc_w_sum + w_mom
    return {
        'valuation': val_score,
        'cycle_mcap': mcap_score,
        'momentum': mom_score,
        'weights': {
            'valuation': round(val_w_sum / w_tot * 100.0, 1) if w_tot > 0 else 80.0,
            'cycle_mcap': round(cyc_w_sum / w_tot * 100.0, 1) if w_tot > 0 else 15.0,
            'momentum': round(w_mom / w_tot * 100.0, 1) if w_tot > 0 else 5.0,
        },
    }


def _extract_closed_week_metric_buffers(
    weekly: list[dict[str, Any]],
    scores_rows: list[dict[str, Any]],
) -> tuple[list[float | None], list[float | None]]:
    """Align latest daily cvdd_ratio / puell <= week_close onto each closed weekly bar."""
    sc_sorted = sorted((r for r in scores_rows if r.get('date')), key=lambda r: str(r['date'])[:10])
    cv_wk: list[float | None] = []
    pu_wk: list[float | None] = []
    idx = 0
    last_cv: float | None = None
    last_pu: float | None = None
    for w in weekly:
        wc = str(w['week_close'])[:10]
        while idx < len(sc_sorted) and str(sc_sorted[idx]['date'])[:10] <= wc:
            if sc_sorted[idx].get('cvdd_ratio') is not None:
                last_cv = float(sc_sorted[idx]['cvdd_ratio'])
            if sc_sorted[idx].get('puell') is not None:
                last_pu = float(sc_sorted[idx]['puell'])
            idx += 1
        cv_wk.append(last_cv)
        pu_wk.append(last_pu)
    return cv_wk, pu_wk


def compute_causal_daily_series(
    as_of_date: datetime.date | str | None = None,
    ohlc_path: str = DEFAULT_OHLC_PATH,
    scores_path: str = 'data/history/scores.json',
    mvrv_ratio_path: str = DEFAULT_MVRV_RATIO_PATH,
) -> dict[str, float]:
    """Compute strictly causal daily point-in-time Smart Purged-IC v5.2 scores (0% lookahead)."""
    weekly = compute_causal_weekly_history(
        as_of_date=as_of_date,
        ohlc_path=ohlc_path,
        scores_path=scores_path,
        mvrv_ratio_path=mvrv_ratio_path,
    )
    if not weekly or not os.path.exists(scores_path):
        return {}
    try:
        scores_rows = json.load(open(scores_path, encoding='utf-8'))
    except Exception:
        return {}

    cutoff = (
        datetime.date.today().isoformat() if as_of_date is None
        else (as_of_date[:10] if isinstance(as_of_date, str) else as_of_date.isoformat())
    )
    cv_wk, pu_wk = _extract_closed_week_metric_buffers(weekly, scores_rows)
    mv_raw = load_daily_mvrv_and_cap(as_of_date=cutoff, path=mvrv_ratio_path)
    # Also load price_usd from mvrv_ratio_history for exact mark-to-market when date > latest CoinMetrics row
    mv_price_by_d: dict[str, float] = {}
    if os.path.exists(mvrv_ratio_path):
        try:
            for mr in (json.load(open(mvrv_ratio_path, encoding='utf-8')).get('series') or []):
                if mr.get('date') and mr.get('price_usd'):
                    mv_price_by_d[str(mr['date'])[:10]] = float(mr['price_usd'])
        except Exception:
            pass
    mv_by_d = {d.isoformat(): (mv_r, mv_price_by_d.get(d.isoformat())) for d, mv_r, _rc in mv_raw if mv_r > 0}
    mv_dates = sorted(mv_by_d)
    y10_raw = load_daily_us10y(as_of_date=cutoff, path=DEFAULT_US10Y_PATH)
    y10_dates = [d.isoformat() for d, _ in y10_raw]

    out: dict[str, float] = {}
    wk_idx = -1
    mv_idx = -1
    y10_idx = -1
    for r in sorted((x for x in scores_rows if x.get('date')), key=lambda x: str(x['date'])[:10]):
        d = str(r['date'])[:10]
        if d > cutoff:
            break
        while wk_idx + 1 < len(weekly) and str(weekly[wk_idx + 1]['week_close'])[:10] <= d:
            wk_idx += 1
        if wk_idx < 0:
            continue
        while mv_idx + 1 < len(mv_dates) and mv_dates[mv_idx + 1] <= d:
            mv_idx += 1
        while y10_idx + 1 < len(y10_dates) and y10_dates[y10_idx + 1] <= d:
            y10_idx += 1
        y10_val = y10_raw[y10_idx][1] if y10_idx >= 0 else None

        mv_ratio: float | None = None
        if mv_idx >= 0:
            last_mv_d = mv_dates[mv_idx]
            last_mv_r, last_p_usd = mv_by_d[last_mv_d]
            if last_mv_d == d:
                mv_ratio = last_mv_r
            elif r.get('btc_price') is not None and last_p_usd and last_p_usd > 0:
                realized_p = last_p_usd / last_mv_r
                if realized_p > 0:
                    mv_ratio = float(r['btc_price']) / realized_p
            else:
                mv_ratio = last_mv_r

        cv_base = [x for x in cv_wk[max(0, wk_idx - 206):wk_idx + 1] if x is not None]
        pu_base = [x for x in pu_wk[max(0, wk_idx - 206):wk_idx + 1] if x is not None]
        val = _score_daily_point_in_time(
            w_closed=weekly[wk_idx],
            cvdd_win_base=cv_base,
            puell_win_base=pu_base,
            mvrv_ratio=mv_ratio,
            cvdd_today=r.get('cvdd_ratio'),
            puell_today=r.get('puell'),
            dxy_today=r.get('dxy'),
            us10y_today=y10_val,
        )
        if val is not None:
            out[d] = val
    return out


def compute_causal_btcbri(
    mvrv_info: dict[str, Any] | None,
    d1_state: dict[str, Any] | None,
    raw_metrics: dict[str, Any] | None = None,
    btc_price: float | None = None,
    as_of_date: datetime.date | str | None = None,
    ohlc_path: str = DEFAULT_OHLC_PATH,
    scores_path: str = 'data/history/scores.json',
    mvrv_ratio_path: str = DEFAULT_MVRV_RATIO_PATH,
) -> float | None:
    """Return Smart Purged-IC Causal BTCBRI v5.2 Index in (1.0, 99.0) with 0% lookahead."""
    if raw_metrics is not None or btc_price is not None:
        try:
            weekly = compute_causal_weekly_history(
                as_of_date=as_of_date,
                ohlc_path=ohlc_path,
                scores_path=scores_path,
                mvrv_ratio_path=mvrv_ratio_path,
            )
            if weekly:
                w_closed = weekly[-1]
                scores_rows = json.load(open(scores_path, encoding='utf-8')) if os.path.exists(scores_path) else []
                cv_wk, pu_wk = _extract_closed_week_metric_buffers(weekly, scores_rows)
                cv_base = [x for x in cv_wk[max(0, len(weekly) - 207):] if x is not None]
                pu_base = [x for x in pu_wk[max(0, len(weekly) - 207):] if x is not None]

                cvdd_today, _ = _extract_val(raw_metrics or {}, 'cvdd_ratio')
                puell_today, _ = _extract_val(raw_metrics or {}, 'puell_multiple')
                dxy_today, _ = _extract_val(raw_metrics or {}, 'dxy')
                cutoff = (
                    datetime.date.today().isoformat() if as_of_date is None
                    else (as_of_date[:10] if isinstance(as_of_date, str) else as_of_date.isoformat())
                )
                y10_caps = load_daily_us10y(as_of_date=cutoff, path=DEFAULT_US10Y_PATH)
                us10y_today = y10_caps[-1][1] if y10_caps else None
                mv_caps = load_daily_mvrv_and_cap(as_of_date=cutoff, path=mvrv_ratio_path)
                mv_ratio: float | None = None
                if mv_caps:
                    last_d, last_mv_r, _rc = mv_caps[-1]
                    last_d_str = last_d.isoformat()
                    if last_d_str == cutoff:
                        mv_ratio = last_mv_r
                    elif btc_price is not None and float(btc_price) > 0:
                        last_p: float | None = None
                        if os.path.exists(mvrv_ratio_path):
                            try:
                                for mr in reversed(json.load(open(mvrv_ratio_path, encoding='utf-8')).get('series') or []):
                                    if str(mr.get('date', ''))[:10] == last_d_str and mr.get('price_usd'):
                                        last_p = float(mr['price_usd'])
                                        break
                            except Exception:
                                pass
                        if last_p and last_p > 0:
                            realized_p = last_p / last_mv_r
                            mv_ratio = float(btc_price) / realized_p if realized_p > 0 else last_mv_r
                        else:
                            mv_ratio = last_mv_r
                    else:
                        mv_ratio = last_mv_r
                daily_val = _score_daily_point_in_time(
                    w_closed=w_closed,
                    cvdd_win_base=cv_base,
                    puell_win_base=pu_base,
                    mvrv_ratio=mv_ratio,
                    cvdd_today=cvdd_today,
                    puell_today=puell_today,
                    dxy_today=dxy_today,
                    us10y_today=us10y_today,
                )
                if daily_val is not None:
                    return daily_val
        except Exception:
            pass

    amp = (d1_state or {}).get('cycle_amplitude')
    if isinstance(amp, dict) and amp.get('smart_btcbri') is not None:
        return float(amp['smart_btcbri'])

    val = (mvrv_info or {}).get('valuation_score')
    if val is None:
        return None
    return round(soft_risk_compress(float(val)), 1)


def compute_causal_uncertainty(
    raw_metrics: dict[str, Any],
    mvrv_info: dict[str, Any] | None,
    d1_state: dict[str, Any] | None,
    allocation_signal: dict[str, Any] | None,
    tail_risk: dict[str, Any] | None,
    data_quality: dict[str, Any] | None,
    as_of_date: datetime.date | str | None = None,
    scores_path: str = 'data/history/scores.json',
) -> tuple[int, int, dict[str, Any]]:
    """Compute Causal v5.2 Core Uncertainty (conflict_score) & Confidence in [0, 100].

    Measures real disagreement inside the v5.2 Causal Core (without macro-cycle
    anti-phase noise from DXY/Yield Curve):
      1. Core dispersion (0..55): std across causal ranks of (MVRV, Puell, CVDD, WT1).
      2. Regime conflict (0..25): cheap valuation while D1 still 0% (+15),
         split D1 sleeves at 50% (+10), or weekly bearish divergence when MVRV >= 50% (+15).
      3. Data/validation penalty (0..40): missing/stale core metrics or unvalidated tail risk.
    """
    mvrv_val, mvrv_meta = _extract_val(raw_metrics, 'mvrv')
    puell_val, puell_meta = _extract_val(raw_metrics, 'puell_multiple')
    cvdd_val, cvdd_meta = _extract_val(raw_metrics, 'cvdd_ratio')
    ranks = compute_causal_ranks(
        {'mvrv': mvrv_val, 'puell_multiple': puell_val, 'cvdd_ratio': cvdd_val},
        as_of_date=as_of_date,
        scores_path=scores_path,
    )

    core_vals: list[float] = []
    for k in ('mvrv', 'puell_multiple', 'cvdd_ratio'):
        if ranks.get(k) is not None:
            core_vals.append(float(ranks[k]))
    wt1_rank = (d1_state or {}).get('wt1_causal_rank')
    if wt1_rank is not None:
        core_vals.append(float(wt1_rank))

    if len(core_vals) >= 2:
        mu = sum(core_vals) / len(core_vals)
        core_std = (sum((x - mu) ** 2 for x in core_vals) / len(core_vals)) ** 0.5
    else:
        core_std = 30.0
    disp_term = min(55.0, (core_std / 30.0) * 55.0)

    alloc_pct = (allocation_signal or {}).get('target_allocation_pct')
    mv_pct = (mvrv_info or {}).get('mvrv_pct')
    cb_entry = raw_metrics.get('cipherb') if isinstance(raw_metrics.get('cipherb'), dict) else {}
    cb_inner = cb_entry.get('value', cb_entry) if isinstance(cb_entry, dict) else {}
    cb_bear_div = isinstance(cb_inner, dict) and bool(
        cb_inner.get('double_bearish_div')
        or cb_inner.get('fast_bearish_div')
        or cb_inner.get('bearish_divergence')
        or cb_inner.get('bearish_div')
    )

    regime_term = 0.0
    if mv_pct is not None and float(mv_pct) <= 0.25 and alloc_pct == 0:
        regime_term += 15.0
    elif mv_pct is not None and float(mv_pct) >= 0.75 and alloc_pct == 0:
        regime_term += 10.0
    elif alloc_pct == 50:
        regime_term += 10.0
    if cb_bear_div and mv_pct is not None and float(mv_pct) >= 0.50:
        regime_term += 15.0
    regime_term = min(25.0, regime_term)

    missing_core = max(0, 4 - len(core_vals))
    stale_core = sum(
        1 for meta in (mvrv_meta, puell_meta, cvdd_meta)
        if isinstance(meta, dict) and meta.get('is_fallback')
    )
    data_term = missing_core * 10.0 + stale_core * 8.0
    if (data_quality or {}).get('status') != 'valid':
        data_term += 20.0
    if tail_risk is not None and not tail_risk.get('validated'):
        data_term += 15.0
    data_term = min(40.0, data_term)

    conflict = int(min(100, max(0, round(disp_term + regime_term + data_term))))
    confidence = int(min(100, max(0, 100 - conflict)))
    breakdown = {
        'core_std': round(core_std, 1),
        'dispersion_pts': round(disp_term, 1),
        'regime_pts': round(regime_term, 1),
        'data_penalty_pts': round(data_term, 1),
        'core_components_n': len(core_vals),
    }
    return conflict, confidence, breakdown


def infer_prev_cipherb_state(
    current_bar_date: str | None = None,
    path: str = 'data/history/cipherb_btcusdt_1w.json',
) -> bool | None:
    """Replay +/-2.0 deadband hysteresis over closed weekly bars strictly before current_bar_date."""
    if not os.path.exists(path):
        return None
    try:
        raw = json.load(open(path, encoding='utf-8'))
        series = raw.get('series', raw) if isinstance(raw, dict) else raw
    except Exception:
        return None

    in_pos: bool | None = None
    for row in sorted(
        (r for r in series if isinstance(r, dict) and r.get('date')),
        key=lambda r: str(r['date'])[:10],
    ):
        d = str(row['date'])[:10]
        if current_bar_date and d >= current_bar_date[:10]:
            break
        dt = datetime.date.fromisoformat(d)
        if dt.weekday() != 3 and not row.get('is_closed_bar'):
            continue
        wt1, wt2 = row.get('wt1'), row.get('wt2')
        if wt1 is None or wt2 is None:
            continue
        spread = float(wt1) - float(wt2)
        if spread >= 2.0:
            in_pos = True
        elif spread <= -2.0:
            in_pos = False
        elif in_pos is None:
            in_pos = spread > 0.0
    return in_pos


def compute_causal_ranks(
    raw_values: dict[str, float | None],
    as_of_date: datetime.date | str | None = None,
    scores_path: str = 'data/history/scores.json',
) -> dict[str, float | None]:
    """Compute strictly causal expanding percentile ranks (0..100) for all history-backed metrics."""
    if as_of_date is None:
        cutoff = datetime.date.today().isoformat()
    elif isinstance(as_of_date, str):
        cutoff = as_of_date[:10]
    else:
        cutoff = as_of_date.isoformat()

    field_map = {
        'mvrv': 'mvrv',
        'puell_multiple': 'puell',
        'cvdd_ratio': 'cvdd_ratio',
        'asopr': 'asopr',
        'fear_greed': 'fear_greed',
        'funding_rate': 'funding_rate',
        'dxy': 'dxy',
        'm2_mom': 'm2_yoy',
        'mayer_multiple': 'mayer_multiple',
    }
    hist: dict[str, list[float]] = {k: [] for k in field_map}
    if os.path.exists(scores_path):
        try:
            for row in json.load(open(scores_path, encoding='utf-8')):
                d = str(row.get('date', ''))[:10]
                if not d or d >= cutoff:
                    continue
                for k, col in field_map.items():
                    v = row.get(col)
                    if v is not None:
                        hist[k].append(float(v))
        except Exception:
            pass

    out: dict[str, float | None] = {}
    for k in field_map:
        v_now = raw_values.get(k)
        buf = hist[k]
        if v_now is None or len(buf) < 60:
            out[k] = None
            continue
        buf.sort()
        rank = bisect.bisect_right(buf, float(v_now)) / len(buf)
        out[k] = round(rank * 100.0, 1)
    return out


def compute_causal_mvrv_rank(
    mvrv_today: float | None,
    as_of_date: datetime.date | str | None = None,
    scores_path: str = 'data/history/scores.json',
    puell_today: float | None = None,
    cvdd_today: float | None = None,
) -> dict[str, Any]:
    """Compute strictly causal expanding percentile rank of MVRV + Cost-Basis Bottom Score (< as_of_date)."""
    if as_of_date is None:
        cutoff = datetime.date.today().isoformat()
    elif isinstance(as_of_date, str):
        cutoff = as_of_date[:10]
    else:
        cutoff = as_of_date.isoformat()

    hist_vals: list[float] = []
    if os.path.exists(scores_path):
        try:
            for row in json.load(open(scores_path, encoding='utf-8')):
                d = str(row.get('date', ''))[:10]
                v = row.get('mvrv')
                if d and d < cutoff and v is not None:
                    hist_vals.append(float(v))
        except Exception:
            pass

    if mvrv_today is None or not hist_vals:
        return {
            'valuation_score': None,
            'mvrv_rank_pct': None,
            'mvrv_pct': None,
            'value_sell_veto': False,
            'history_n': len(hist_vals),
        }

    hist_vals.sort()
    rank = bisect.bisect_right(hist_vals, float(mvrv_today)) / len(hist_vals)
    mvrv_score = round(rank * 100.0, 1)

    # Physical cost-basis composite (MVRV + Puell + CVDD) when optional values supplied
    cb_ranks = [mvrv_score]
    if puell_today is not None or cvdd_today is not None:
        extra = compute_causal_ranks(
            {'puell_multiple': puell_today, 'cvdd_ratio': cvdd_today},
            as_of_date=cutoff,
            scores_path=scores_path,
        )
        for ek in ('puell_multiple', 'cvdd_ratio'):
            if extra.get(ek) is not None:
                cb_ranks.append(float(extra[ek]))

    val_score = round(sum(cb_ranks) / len(cb_ranks), 1)
    return {
        'valuation_score': val_score,
        'mvrv_rank_pct': mvrv_score,
        'mvrv_pct': round(rank, 4),
        'value_sell_veto': rank <= 0.25,
        'cost_basis_components': len(cb_ranks),
        'history_n': len(hist_vals),
    }


def _extract_val(metrics: dict[str, Any], key: str, subkey: str | None = None) -> tuple[float | None, dict[str, Any]]:
    entry = metrics.get(key)
    if not isinstance(entry, dict):
        return (float(entry) if isinstance(entry, (int, float)) else None), {}
    raw = entry.get('value')
    if isinstance(raw, dict) and subkey is not None:
        raw = raw.get(subkey)
    try:
        val = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        val = None
    return val, entry


def _rank_status(
    pct: float | None,
    low_lbl: str,
    high_lbl: str,
    fallback_low: bool = False,
    fallback_high: bool = False,
) -> str:
    if pct is not None:
        if pct <= 25.0:
            return low_lbl
        if pct >= 75.0:
            return high_lbl
        return 'neutral'
    if fallback_low:
        return low_lbl
    if fallback_high:
        return high_lbl
    return 'neutral'


def build_entry_exit_checklist(
    raw_metrics: dict[str, Any],
    mvrv_info: dict[str, Any],
    tail_risk: dict[str, Any] | None,
    data_quality: dict[str, Any],
    as_of_date: datetime.date | str | None = None,
    scores_path: str = 'data/history/scores.json',
    d1_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build transparent confirmation checklist with causal ranks and clean abstain state."""
    mvrv_val, mvrv_meta = _extract_val(raw_metrics, 'mvrv')
    puell_val, puell_meta = _extract_val(raw_metrics, 'puell_multiple')
    cvdd_val, cvdd_meta = _extract_val(raw_metrics, 'cvdd_ratio')
    asopr_val, asopr_meta = _extract_val(raw_metrics, 'asopr')
    fg_val, fg_meta = _extract_val(raw_metrics, 'fear_greed')
    fr_val, fr_meta = _extract_val(raw_metrics, 'funding_rate', 'avg_7d')
    etf_val, etf_meta = _extract_val(raw_metrics, 'etf_flows', 'value')
    dxy_val, dxy_meta = _extract_val(raw_metrics, 'dxy')
    m2_val, m2_meta = _extract_val(raw_metrics, 'm2_mom')
    mayer_val, mayer_meta = _extract_val(raw_metrics, 'mayer_multiple', 'value')

    cb_entry = raw_metrics.get('cipherb') if isinstance(raw_metrics.get('cipherb'), dict) else {}
    cb_val = cb_entry.get('value') if isinstance(cb_entry, dict) else {}
    cb_val = cb_val if isinstance(cb_val, dict) else {}
    wt1, wt2 = cb_val.get('wt1'), cb_val.get('wt2')
    if d1_state and d1_state.get('available') and d1_state.get('wt_spread') is not None:
        wt_spread = float(d1_state['wt_spread'])
    elif wt1 is not None and wt2 is not None:
        wt_spread = round(float(wt1) - float(wt2), 2)
    else:
        wt_spread = None

    ranks = compute_causal_ranks(
        {
            'mvrv': mvrv_val,
            'puell_multiple': puell_val,
            'cvdd_ratio': cvdd_val,
            'asopr': asopr_val,
            'fear_greed': fg_val,
            'funding_rate': fr_val,
            'dxy': dxy_val,
            'm2_mom': m2_val,
            'mayer_multiple': mayer_val,
        },
        as_of_date=as_of_date,
        scores_path=scores_path,
    )

    m2_obs_date = m2_meta.get('observation_date') or (
        raw_metrics.get('m2', {}).get('observation_date')
        if isinstance(raw_metrics.get('m2'), dict) else None
    )
    cb_bear_div = bool(
        cb_val.get('double_bearish_div')
        or cb_val.get('fast_bearish_div')
        or cb_val.get('bearish_divergence')
        or cb_val.get('bearish_div')
    )
    cb_bull_div = bool(
        cb_val.get('double_bullish_div')
        or cb_val.get('fast_bullish_div')
        or cb_val.get('bullish_divergence')
        or cb_val.get('bullish_div')
    )
    cb_div_status = 'bearish_caution' if cb_bear_div else ('bullish_confirm' if cb_bull_div else 'neutral')

    mvrv_rank = mvrv_info.get('mvrv_rank_pct')
    if mvrv_rank is None:
        mvrv_rank = ranks.get('mvrv')
    sma40_in = d1_state.get('sma40_in_pos') if (d1_state and d1_state.get('available')) else None

    items = [
        {
            'key': 'mvrv',
            'label': 'Собівартість (MVRV Z)',
            'role': 'core_valuation',
            'value': round(mvrv_val, 3) if mvrv_val is not None else None,
            'causal_pct': mvrv_rank,
            'status': _rank_status(mvrv_rank, 'value_zone', 'overheated'),
            'stale': bool(mvrv_meta.get('is_fallback', False)),
        },
        {
            'key': 'cipherb_1w',
            'label': 'Cipher B (1W wt1−wt2)',
            'role': 'core_timing',
            'value': wt_spread,
            'status': 'bullish_confirm' if (wt_spread is not None and wt_spread >= 2.0) else ('bearish_caution' if (wt_spread is not None and wt_spread <= -2.0) else 'neutral'),
            'stale': False,
        },
        {
            'key': 'mayer_multiple',
            'label': 'Тренд SMA40w / 200DMA (Mayer)',
            'role': 'core_trend',
            'value': round(mayer_val, 3) if mayer_val is not None else None,
            'causal_pct': ranks.get('mayer_multiple'),
            'status': (
                'bull_trend' if sma40_in is True
                else ('value_zone' if (ranks.get('mayer_multiple') is not None and ranks['mayer_multiple'] <= 25.0)
                      else ('bear_trend' if sma40_in is False else _rank_status(ranks.get('mayer_multiple'), 'value_zone', 'overheated')))
            ),
            'stale': False,
        },
        {
            'key': 'puell_multiple',
            'label': 'Майнери (Puell)',
            'role': 'confirmation',
            'value': round(puell_val, 3) if puell_val is not None else None,
            'causal_pct': ranks.get('puell_multiple'),
            'status': _rank_status(ranks.get('puell_multiple'), 'value_zone', 'overheated'),
            'stale': bool(puell_meta.get('is_fallback', False)),
        },
        {
            'key': 'cvdd_ratio',
            'label': 'Підлога циклу (CVDD)',
            'role': 'confirmation',
            'value': round(cvdd_val, 3) if cvdd_val is not None else None,
            'causal_pct': ranks.get('cvdd_ratio'),
            'status': _rank_status(ranks.get('cvdd_ratio'), 'value_zone', 'overheated'),
            'stale': bool(cvdd_meta.get('is_fallback', False)),
        },
        {
            'key': 'asopr',
            'label': 'Реаліз. прибуток (aSOPR)',
            'role': 'confirmation',
            'value': round(asopr_val, 4) if asopr_val is not None else None,
            'causal_pct': ranks.get('asopr'),
            'status': 'capitulation' if (asopr_val is not None and asopr_val < 1.0) else ('profit_recovery' if (asopr_val is not None and asopr_val >= 1.0) else 'neutral'),
            'stale': bool(asopr_meta.get('is_fallback', False)),
        },
        {
            'key': 'fear_greed',
            'label': 'Fear & Greed (7d)',
            'role': 'sentiment',
            'value': round(fg_val, 1) if fg_val is not None else None,
            'causal_pct': ranks.get('fear_greed'),
            'status': _rank_status(ranks.get('fear_greed'), 'extreme_fear', 'extreme_greed', fallback_low=(fg_val is not None and fg_val <= 25), fallback_high=(fg_val is not None and fg_val >= 75)),
            'stale': bool(fg_meta.get('is_fallback', False)),
        },
        {
            'key': 'funding_rate',
            'label': 'Фандінг 7d (%)',
            'role': 'leverage',
            'value': round(fr_val, 5) if fr_val is not None else None,
            'causal_pct': ranks.get('funding_rate'),
            'status': _rank_status(ranks.get('funding_rate'), 'short_fear', 'overheated_longs', fallback_low=(fr_val is not None and fr_val <= 0.0), fallback_high=(fr_val is not None and fr_val >= 0.02)),
            'stale': bool(fr_meta.get('is_fallback', False)),
        },
        {
            'key': 'etf_flows',
            'label': 'Спот ETF 7d ($M)',
            'role': 'institutional_flow',
            'value': round(etf_val, 1) if etf_val is not None else None,
            'status': 'inflow' if (etf_val is not None and etf_val > 0) else ('outflow' if (etf_val is not None and etf_val < 0) else 'neutral'),
            'stale': bool(etf_meta.get('is_fallback', False)),
        },
        {
            'key': 'dxy',
            'label': 'Індекс долара (DXY)',
            'role': 'macro',
            'value': round(dxy_val, 2) if dxy_val is not None else None,
            'causal_pct': ranks.get('dxy'),
            'observation_date': dxy_meta.get('observation_date'),
            'status': _rank_status(ranks.get('dxy'), 'macro_tailwind', 'macro_pressure'),
            'stale': bool(dxy_meta.get('is_fallback', False)),
        },
        {
            'key': 'm2_mom',
            'label': 'Глобальна M2 YoY (%)',
            'role': 'macro',
            'value': round(m2_val, 2) if m2_val is not None else None,
            'causal_pct': ranks.get('m2_mom'),
            'observation_date': m2_obs_date,
            'status': _rank_status(ranks.get('m2_mom'), 'tightening', 'liquidity_expansion'),
            'stale': bool(m2_meta.get('is_fallback', False)),
        },
        {
            'key': 'cipherb_1w_div',
            'label': 'Cipher B (1W Дивергенції)',
            'role': 'core_timing',
            'value': 'BEAR_DIV' if cb_bear_div else ('BULL_DIV' if cb_bull_div else ('NONE' if cb_val else None)),
            'status': cb_div_status,
            'stale': False,
        },
    ]

    # Clean abstain semantics: ONLY broken/missing data or unvalidated risk model
    reasons: list[str] = []
    available_count = sum(1 for it in items if it.get('value') is not None)
    core_missing = any(
        it.get('value') is None
        for it in items
        if it.get('key') in ('mvrv', 'cipherb_1w', 'mayer_multiple')
    )
    if available_count < 6 or core_missing:
        reasons.append('insufficient_metrics')
    if data_quality.get('status') != 'valid':
        reasons.append(f"data_quality_{data_quality.get('status')}")
    if not (tail_risk and tail_risk.get('validated')):
        reasons.append('tail_risk_unvalidated')

    # Non-error regime notes (normal cyclical market states)
    regime_notes: list[str] = []
    val_pct = mvrv_info.get('mvrv_pct')
    if val_pct is not None and val_pct <= 0.25 and wt_spread is not None and wt_spread <= -2.0:
        regime_notes.append('cheap_falling_momentum')
    if cb_bear_div:
        regime_notes.append('weekly_bearish_divergence')

    return {
        'items': items,
        'abstain': len(reasons) > 0,
        'abstain_reasons': reasons,
        'regime_notes': regime_notes,
        'status_label': 'UNCERTAIN' if reasons else 'CLEAR',
    }
