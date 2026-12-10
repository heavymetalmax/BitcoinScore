#!/bin/bash
# ==============================================================================
# BitcoinScore Production Update & Auto-Recovery Pipeline
# ==============================================================================
# Supports:
#   1. Immediate manual run:       ./scripts/run_production_update.sh
#   2. Scheduled UTC-hour run:     ./scripts/run_production_update.sh --at-utc-hour 9
#   3. Catchup / auto-recovery:    ./scripts/run_production_update.sh --catchup
#
# Guarded runs (--at-utc-hour / --catchup):
#   - --at-utc-hour <H>: exits silently before locking if current UTC hour != H.
#   - --catchup: exits silently before locking if current UTC hour < 9.
#   - Both skip if origin/main data/data.json was already updated today (UTC).
#   - Otherwise executes update and cancels active/queued GitHub Actions fallback!
# ==============================================================================
set -eo pipefail
export TZ=UTC

MODE="${1:-}"
TARGET_UTC_HOUR="${2:-9}"
CURRENT_UTC_HOUR=$((10#$(date -u +%H)))

if [ "$MODE" = "--at-utc-hour" ]; then
    if [ "$CURRENT_UTC_HOUR" -ne "$TARGET_UTC_HOUR" ]; then
        exit 0
    fi
elif [ "$MODE" = "--catchup" ]; then
    if [ "$CURRENT_UTC_HOUR" -lt 9 ]; then
        exit 0
    fi
fi

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCK_FILE="/tmp/bitcoinscore.lock"

# Non-blocking lock to prevent overlapping runs
exec 200>"$LOCK_FILE"
if ! flock -n 200; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S UTC')] Another BitcoinScore update is already running. Exiting cleanly."
    exit 0
fi

cd "$REPO_DIR"

# 1. Fetch latest remote state
git fetch origin main -q || true

# 2. For scheduled / catchup runs, check whether today's update is still needed
if [ "$MODE" = "--catchup" ] || [ "$MODE" = "--at-utc-hour" ]; then
    # Check if origin/main was already updated today (e.g. by prior run or manual dispatch)
    if git show origin/main:data/data.json 2>/dev/null | python3 tools/check_freshness.py - >/dev/null 2>&1; then
        echo "[$(date '+%Y-%m-%d %H:%M:%S UTC')] $MODE: origin/main is already updated for today. Syncing and exiting."
        git reset --hard origin/main -q
        exit 0
    fi

    if [ "$MODE" = "--at-utc-hour" ]; then
        echo "[$(date '+%Y-%m-%d %H:%M:%S UTC')] Scheduled 09:00 UTC update starting now!"
    else
        echo "[$(date '+%Y-%m-%d %H:%M:%S UTC')] Catchup: Today's update is not on origin/main yet. Starting auto-recovery update now!"
    fi
fi

# 3. Cancel any in-progress or queued GitHub fallback runs before we start
python3 tools/cancel_fallback.py || true

# 4. Fast-forward local repo to origin/main
git reset --hard origin/main -q

# 5. Activate virtual environment if present
if [ -d "venv" ]; then
    source venv/bin/activate
fi

# Ensure dependencies are satisfied
pip install -r scraper/requirements.txt -q

# 6. Execute scraper — writes to data/
echo "[$(date '+%Y-%m-%d %H:%M:%S')] Running scraper..."
python -m scraper.scraper

# 7. Auxiliary tools
python3 tools/generate_report.py || true
python3 tools/generate_ics.py || true

# 8. Export data/ -> web/
python3 tools/export_web.py

# 9. Commit changes in data/ and web/
git add data/ web/
git commit -m "chore: update data $(date +%Y-%m-%d)" 2>&1 || true

# 10. Push to origin main with rebase retry
if ! git push origin main 2>&1; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Push rejected — rebasing onto origin/main..."
    if git pull --rebase origin main 2>&1; then
        git push origin main 2>&1
    else
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] ERROR: rebase conflict — aborting."
        git rebase --abort
        exit 1
    fi
fi

# 11. Cancel any fallback run that may have been triggered on GitHub Actions while scraper was running
python3 tools/cancel_fallback.py || true

echo "[$(date '+%Y-%m-%d %H:%M:%S')] Update completed and pushed successfully."
