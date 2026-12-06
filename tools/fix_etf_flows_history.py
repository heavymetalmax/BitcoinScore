#!/usr/bin/env python3
"""Rebuild the etf_flow_7d column of data/history/etf_flows.json from Farside.

The scraper published the daily flow as the 7d sum from 2026-07-07 (a '$'-based
cell regex stopped matching CoinGlass's table), so every row after that date has
etf_flow_7d == etf_flow_daily. Farside carries the complete daily USD history, so
the genuine 7-calendar-day rolling sum can be recomputed for every recorded row.

Only etf_flow_7d is rewritten; timestamps, prices and etf_flow_daily stay as
recorded by the scraper.

    python tools/fix_etf_flows_history.py [--dry-run]
"""
import argparse
import io
import json
import shutil
import sys

import pandas as pd
from curl_cffi import requests

PATH = 'data/history/etf_flows.json'
URL = 'https://farside.co.uk/bitcoin-etf-flow-all-data/'


def parse_cell(val):
    s = str(val).strip()
    if s in ('', '-', '—', '.', 'nan'):
        return 0.0
    neg = s.startswith('(') and s.endswith(')')
    s = s.strip('()').replace(',', '')
    try:
        v = float(s)
    except ValueError:
        return 0.0
    return -v if neg else v


def farside_series():
    resp = requests.get(URL, impersonate='chrome', timeout=25)
    resp.raise_for_status()
    dfs = pd.read_html(io.StringIO(resp.text))
    df = None
    for cand in dfs:
        heads = {str(c[-1] if isinstance(c, tuple) else c).strip().lower() for c in cand.columns}
        if 'date' in heads and 'total' in heads:
            df = cand
            break
    if df is None:
        raise RuntimeError('Farside: no Date+Total table found')

    total_col = [c for c in df.columns
                 if str(c[-1] if isinstance(c, tuple) else c).strip().lower() == 'total'][0]
    rows = []
    for _, r in df.iterrows():
        dt = pd.to_datetime(str(r.iloc[0]).strip(), format='%d %b %Y', errors='coerce')
        if pd.isna(dt):
            continue
        rows.append((dt.date().isoformat(), parse_cell(r[total_col])))
    rows.sort()
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()

    daily = farside_series()
    print(f'Farside: {len(daily)} daily rows  {daily[0][0]} → {daily[-1][0]}')

    # 7-calendar-day rolling sum keyed by the flow date
    import datetime
    by_date = dict(daily)
    dates = [datetime.date.fromisoformat(d) for d, _ in daily]
    roll = {}
    for d in dates:
        window = [(d - datetime.timedelta(days=k)).isoformat() for k in range(7)]
        roll[d.isoformat()] = round(sum(by_date.get(w, 0.0) for w in window), 2)

    hist = json.load(open(PATH, encoding='utf-8'))
    changed = 0
    for row in hist:
        day = str(row.get('timestamp', ''))[:10]
        if not day:
            continue
        # value "as of" this day = the last reported flow date <= day
        prior = [d for d in roll if d <= day]
        if not prior:
            continue
        best = max(prior)
        new_val = roll[best]
        if row.get('etf_flow_7d') != new_val:
            changed += 1
        row['etf_flow_7d'] = new_val

    same = sum(1 for r in hist if r.get('etf_flow_7d') == r.get('etf_flow_daily'))
    print(f'rows {len(hist)}  rewritten {changed}  still equal-to-daily {same}')
    print('last row:', hist[-1])

    if args.dry_run:
        print('--dry-run: not writing')
        return 0

    shutil.copy2(PATH, PATH + '.pre-7d-fix.bak')
    with open(PATH, 'w', encoding='utf-8') as f:
        json.dump(hist, f, separators=(',', ':'))
    print(f'wrote {PATH} (backup {PATH}.pre-7d-fix.bak)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
