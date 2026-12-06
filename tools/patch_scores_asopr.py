#!/usr/bin/env python3
"""Rewrite ONLY the asopr column of data/history/scores.json from asopr_history.json.

scores.json is the one database (raw metrics + scores per date). The aSOPR history
was rebuilt from the merged BMP SOPR trace (see tools/fix_asopr_history.py); this
copies the corrected absolute aSOPR into scores.json without touching any score,
signal or other metric column.

    python tools/patch_scores_asopr.py [--dry-run]
"""
import argparse
import json
import shutil
import sys

SCORES = 'data/history/scores.json'
ASOPR = 'data/history/asopr_history.json'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()

    scores = json.load(open(SCORES, encoding='utf-8'))
    hist = json.load(open(ASOPR, encoding='utf-8'))
    series = hist.get('series', hist) if isinstance(hist, dict) else hist
    fixed = {str(d)[:10]: float(v) for d, v in series}

    before = [r['asopr'] for r in scores if r.get('asopr') is not None]
    changed = 0
    missing = 0
    for r in scores:
        d = str(r.get('date', ''))[:10]
        if d in fixed:
            if r.get('asopr') != fixed[d]:
                changed += 1
            r['asopr'] = fixed[d]
        elif r.get('asopr') is None:
            missing += 1
    after = [r['asopr'] for r in scores if r.get('asopr') is not None]

    print(f'rows {len(scores)}  before asopr n={len(before)} '
          f'min {min(before):.4f} max {max(before):.4f}')
    print(f'              after  asopr n={len(after)} '
          f'min {min(after):.4f} max {max(after):.4f}')
    print(f'changed rows: {changed}  still-null: {missing}')
    print('last row:', {k: scores[-1].get(k) for k in ('date', 'asopr', 'final_score', 'causal_btcbri')})

    if args.dry_run:
        print('--dry-run: not writing')
        return 0

    shutil.copy2(SCORES, SCORES + '.pre-asopr-fix.bak')
    with open(SCORES, 'w', encoding='utf-8') as f:
        json.dump(scores, f, separators=(',', ':'))
    print(f'wrote {SCORES} (backup {SCORES}.pre-asopr-fix.bak)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
