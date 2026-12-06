#!/usr/bin/env python3
"""Rebuild data/history/asopr_history.json from the full merged BMP SOPR trace.

The BMP SOPR chart splits one series across two traces with the same name (the
y >= 0 half and the y < 0 half). The old backfill read a single trace, so only the
positive half was stored: every value was >= 0, and after the "+1 → absolute aSOPR"
correction the history never dropped below 1.0 for ten years.

This rebuilds the file from the merged series (absolute aSOPR, 7-day SMA — the same
quantity the daily scraper writes) so the history matches the live metric.

    python tools/fix_asopr_history.py [--dry-run]
"""
import argparse
import json
import os
import shutil
import statistics as st
import sys

sys.path.insert(0, '.')
from scraper.mm_utils import get_bmp_trace_full_merged

URL = 'https://www.bitcoinmagazinepro.com/charts/sopr-spent-output-profit-ratio/'
PATH = 'data/history/asopr_history.json'


def sma_series(pairs, window=7):
    """7-day SMA of [date, value] pairs (absolute aSOPR)."""
    out = []
    vals = []
    for d, v in pairs:
        vals.append(float(v))
        out.append([d, round(sum(vals[-window:]) / len(vals[-window:]), 6)])
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()

    raw = get_bmp_trace_full_merged(URL, 'sopr')
    if not raw:
        print('FAILED: no data from BMP')
        return 1
    print(f'merged trace: {len(raw)} pts  {raw[0][0]} → {raw[-1][0]}')

    dev = [v for _, v in raw]
    print(f'raw (SOPR-1): min {min(dev):+.4f}  max {max(dev):+.4f}  negatives {sum(1 for v in dev if v < 0)}')

    # BMP plots SOPR as a deviation from 1; shift to absolute aSOPR.
    absolute = [[d, v + 1.0] for d, v in raw]
    series = sma_series(absolute)
    vals = [v for _, v in series]
    print(f'aSOPR (7d SMA): n {len(series)}  min {min(vals):.4f}  max {max(vals):.4f}')

    old = {}
    if os.path.exists(PATH):
        old = {d: float(v) for d, v in json.load(open(PATH, encoding='utf-8'))}
    common = [d for d, _ in series if d in old]
    if common:
        diffs = [v - old[d] for d, v in series if d in old]
        print(f'old file: {len(old)} pts, {len(common)} overlapping; '
              f'mean diff {st.mean(diffs):+.4f}  min {min(diffs):+.4f}  max {max(diffs):+.4f}')

    for d in series[-5:]:
        print('  ', d, '  old =', old.get(d[0]))

    if args.dry_run:
        print('--dry-run: not writing')
        return 0

    if os.path.exists(PATH):
        shutil.copy2(PATH, PATH + '.bak')
        print(f'backup: {PATH}.bak')
    with open(PATH, 'w', encoding='utf-8') as f:
        json.dump(series, f, separators=(',', ':'))
    print(f'wrote {PATH} ({len(series)} pts)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
