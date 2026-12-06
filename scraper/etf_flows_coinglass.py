"""ETF flows scraper using CoinGlass /etf/bitcoin page.

Primary: Zyte API browserHtml (renders JS, bypasses bot detection).
Fallback: direct Playwright scrape.

Returns the same dict format as etf_flows.get_etf_flows():
  {value, daily_flow, total_cumulative, date}
where value = 7-day rolling sum in $M, total_cumulative in $M.
"""
import base64
import datetime
import logging
import os
import re

import requests

logger = logging.getLogger(__name__)

_URL = 'https://www.coinglass.com/etf/bitcoin'
_ZYTE_API_URL = 'https://api.zyte.com/v1/extract'
_TIMEOUT_MS = 35_000


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------

def _parse_usd_m(s: str) -> float:
    """Parse '+$51.63B', '-$95.30M', '+266.00M' → float in $M."""
    s = s.strip().replace(',', '').replace('−', '-').replace('​', '')
    sign = -1.0 if s.startswith('-') else 1.0
    s = s.lstrip('+-').lstrip('$')
    mult = 1.0
    if s.upper().endswith('B'):
        mult = 1000.0
        s = s[:-1]
    elif s.upper().endswith('M'):
        s = s[:-1]
    elif s.upper().endswith('K'):
        mult = 0.001
        s = s[:-1]
    try:
        return sign * float(s) * mult
    except ValueError:
        return 0.0


def _parse_date(s: str) -> str | None:
    """Parse 'Jul 10, 6:45 AM' / 'Jul 10, 2026 - 6:45 AM' → 'YYYY-MM-DD'."""
    s = s.strip()
    for fmt in ('%b %d, %Y %I:%M %p', '%b %d, %Y - %I:%M %p',
                '%b %d, %I:%M %p', '%b %d'):
        try:
            dt = datetime.datetime.strptime(s, fmt)
            year = dt.year if dt.year != 1900 else datetime.date.today().year
            return f'{year}-{dt.month:02d}-{dt.day:02d}'
        except ValueError:
            continue
    m = re.search(r'([A-Za-z]{3})\s+(\d{1,2})', s)
    if m:
        try:
            dt = datetime.datetime.strptime(f'{m.group(1)} {m.group(2)}', '%b %d')
            return f'{datetime.date.today().year}-{dt.month:02d}-{dt.day:02d}'
        except ValueError:
            pass
    return None


def _parse_html(html: str, usd_table: bool = False) -> dict | None:
    """Extract ETF summary values from rendered CoinGlass HTML."""
    from html.parser import HTMLParser

    class TextExtractor(HTMLParser):
        def __init__(self):
            super().__init__()
            self.texts = []
        def handle_data(self, data):
            t = data.strip()
            if t:
                self.texts.append(t)

    p = TextExtractor()
    p.feed(html)
    lines = p.texts
    return _parse_lines(lines, usd_table=usd_table)


def _parse_lines(lines: list, usd_table: bool = False) -> dict | None:
    """Parse a flat list of text fragments into ETF metrics.

    usd_table: only the USD-denominated flow table yields a valid 7d sum in $M.
    The page defaults to the BTC-denominated table (cells like '-10.14K'), which
    must never be summed into a USD metric.
    """
    daily_flow = None
    total_cumulative = None
    last_update_date = None

    usd_re = re.compile(r'^[+\-]?\$?[\d,.]+[BMKbmk]?$')

    for i, line in enumerate(lines):
        # Daily Total Net Inflow card
        if 'Daily Total Net Inflow' in line and daily_flow is None:
            for j in range(i + 1, min(i + 8, len(lines))):
                t = lines[j].replace(',', '')
                if re.search(r'[+\-]?\$[\d.]+[BMK]', t):
                    daily_flow = _parse_usd_m(t)
                    break

        # Total Net Inflow card
        if line.strip() == 'Total Net Inflow' and total_cumulative is None:
            for j in range(i + 1, min(i + 8, len(lines))):
                t = lines[j].replace(',', '')
                if re.search(r'[+\-]?\$[\d.]+[BMK]', t):
                    total_cumulative = _parse_usd_m(t)
                    break

        # Last update: Jul 10, 6:45 AM
        if 'Last update' in line and last_update_date is None:
            m = re.search(r'Last update\s*[:\-]?\s*(.+)', line)
            txt = m.group(1) if m else ''
            if not txt and i + 1 < len(lines):
                txt = lines[i + 1]
            last_update_date = _parse_date(txt)

        # Update Time: Jul 10, 2026 - 6:45 AM
        if 'Update Time' in line and last_update_date is None:
            m = re.search(r'Update Time\s*[:\-]\s*(.+)', line)
            txt = m.group(1) if m else (lines[i + 1] if i + 1 < len(lines) else '')
            last_update_date = _parse_date(txt)

    if daily_flow is None and total_cumulative is None:
        logger.error('CoinGlass: no values parsed. Lines sample: %s', lines[:30])
        return None

    # 7-day rolling sum from the USD flow table (None when it was not the USD view)
    value_7d = _parse_7d_total(lines) if usd_table else None

    # Sanity: reject obviously wrong parses (historical max ~3000M)
    _MAX_PLAUSIBLE = 4000.0
    if value_7d is not None and abs(value_7d) > _MAX_PLAUSIBLE:
        logger.warning('CoinGlass: 7d total %.1fM exceeds plausible max — discarding', value_7d)
        value_7d = None
    if daily_flow is not None and abs(daily_flow) > _MAX_PLAUSIBLE:
        logger.warning('CoinGlass: daily_flow %.1fM exceeds plausible max — discarding', daily_flow)
        daily_flow = None

    if last_update_date is None:
        last_update_date = datetime.date.today().isoformat()

    result = {
        # None = unknown; the caller must fall back to a real 7d source, never to daily
        'value': round(value_7d, 2) if value_7d is not None else None,
        'daily_flow': round(daily_flow or 0.0, 2),
        'total_cumulative': round(total_cumulative or 0.0, 2),
        'date': last_update_date,
    }
    logger.info(
        'CoinGlass ETF: date=%s  daily=%.1fM  7d=%s  cum=%.1fM',
        result['date'], result['daily_flow'],
        f"{result['value']:.1f}M" if result['value'] is not None else 'n/a',
        result['total_cumulative'],
    )
    return result


def _parse_7d_total(lines: list) -> float | None:
    """Sum the Total column for the last 7 dated rows of the USD table.

    USD-view cells look like '-535.70M' / '+6.70M' / '0' ($ sign is dropped by the
    renderer), so a '$'-based regex silently matched nothing and the 7d sum was
    discarded — leaving the daily flow to masquerade as the 7d figure.
    """
    date_re = re.compile(r'^\d{4}-\d{2}-\d{2}$')
    cell_re = re.compile(r'^[+\-]?\$?[\d,.]+[BMKbmk]?$')

    rows = []
    i = 0
    while i < len(lines):
        if date_re.match(lines[i]):
            date_str = lines[i]
            nums = []
            j = i + 1
            while j < len(lines) and not date_re.match(lines[j]) and j < i + 25:
                if cell_re.match(lines[j].replace(',', '')):
                    nums.append(lines[j])
                j += 1
            if nums:
                rows.append((date_str, _parse_usd_m(nums[-1])))
            i = j
        else:
            i += 1

    if not rows:
        return None
    rows.sort(key=lambda r: r[0])
    return round(sum(v for _, v in rows[-7:]), 2)


# ---------------------------------------------------------------------------
# Fetch via Zyte API (primary — bypasses bot detection)
# ---------------------------------------------------------------------------

def _fetch_via_zyte(api_key: str) -> dict | None:
    """Use Zyte API browserHtml to render the CoinGlass ETF page."""
    logger.info('CoinGlass: fetching via Zyte browserHtml...')
    try:
        resp = requests.post(
            _ZYTE_API_URL,
            auth=(api_key, ''),
            json={'url': _URL, 'browserHtml': True},
            timeout=60,
        )
        if resp.status_code != 200:
            logger.warning('CoinGlass/Zyte: status %d: %s', resp.status_code, resp.text[:200])
            return None
        html = resp.json().get('browserHtml', '')
        if not html:
            logger.warning('CoinGlass/Zyte: empty browserHtml')
            return None
        return _parse_html(html)
    except Exception as e:
        logger.error('CoinGlass/Zyte: %s', e)
        return None


# ---------------------------------------------------------------------------
# Fetch via Playwright (fallback — direct, no proxy)
# ---------------------------------------------------------------------------

def _fetch_via_playwright() -> dict | None:
    """Direct Playwright scrape as fallback when Zyte is unavailable."""
    logger.info('CoinGlass: fetching via Playwright...')
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.warning('CoinGlass: playwright not available')
        return None

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(
                locale='en-US',
                extra_http_headers={'accept-language': 'en-US,en;q=0.9'},
            )
            page = ctx.new_page()
            page.goto(_URL, wait_until='domcontentloaded', timeout=_TIMEOUT_MS)
            try:
                page.wait_for_selector('text=Daily Total Net Inflow', timeout=25_000)
            except Exception:
                logger.warning('CoinGlass/Playwright: summary cards not found')
                browser.close()
                return None
            page.wait_for_timeout(2000)
            html = page.content()
            browser.close()
        return _parse_html(html)
    except Exception as e:
        logger.error('CoinGlass/Playwright: %s', e)
        return None


def _fetch_7d_via_playwright(attempts: int = 2) -> float | None:
    """7-day net-flow sum in $M from the USD view of the CoinGlass flow table.

    The page opens on the BTC-denominated table (cells like '-10.14K'), and the
    rendered HTML has no '$' prefixes, so the USD tab must be clicked before the
    totals can be summed as dollars. Zyte cannot click, hence Playwright here.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.warning('CoinGlass: playwright not available for 7d table')
        return None

    for attempt in range(1, attempts + 1):
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                ctx = browser.new_context(
                    locale='en-US',
                    extra_http_headers={'accept-language': 'en-US,en;q=0.9'},
                )
                page = ctx.new_page()
                page.goto(_URL, wait_until='domcontentloaded', timeout=_TIMEOUT_MS)
                try:
                    page.wait_for_selector('text=Daily Total Net Inflow', timeout=20_000)
                except Exception:
                    logger.warning('CoinGlass/Playwright(7d) attempt %d: cards not found', attempt)
                    browser.close()
                    continue
                page.wait_for_timeout(2000)
                try:
                    page.get_by_text('USD', exact=True).first.click(timeout=10_000)
                    page.wait_for_timeout(2500)
                except Exception as e:
                    logger.warning('CoinGlass/Playwright(7d) attempt %d: USD toggle failed (%s)', attempt, e)
                    browser.close()
                    continue
                html = page.content()
                browser.close()

            from html.parser import HTMLParser

            class _T(HTMLParser):
                def __init__(self):
                    super().__init__()
                    self.t = []

                def handle_data(self, data):
                    d = data.strip()
                    if d:
                        self.t.append(d)

            tp = _T()
            tp.feed(html)
            lines = tp.t
            # Require USD evidence: the BTC view's totals carry no 'M'/'B' suffix.
            if not any(re.match(r'^[+\-]?\$?[\d,.]+[MB]$', l.replace(',', '')) for l in lines):
                logger.warning('CoinGlass/Playwright(7d) attempt %d: still BTC view', attempt)
                continue
            value = _parse_7d_total(lines)
            if value is not None and abs(value) <= 4000.0:
                logger.info('CoinGlass/Playwright(7d): %.1fM', value)
                return value
            logger.warning('CoinGlass/Playwright(7d) attempt %d: implausible sum %s', attempt, value)
        except Exception as e:
            logger.warning('CoinGlass/Playwright(7d) attempt %d failed: %s', attempt, e)
    return None


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def get_etf_flows_coinglass() -> dict | None:
    """Return ETF flows dict or None. Tries Zyte first, then Playwright.

    `value` (7d sum) is None when no USD-denominated table could be read — the
    caller must then use another 7d source instead of passing daily off as 7d.
    """
    api_key = os.getenv('ZYTE_API_KEY')
    if api_key:
        result = _fetch_via_zyte(api_key)
        if result:
            return result
        logger.warning('CoinGlass: Zyte failed, trying Playwright...')

    return _fetch_via_playwright()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    import json
    print(json.dumps(get_etf_flows_coinglass(), indent=2))
