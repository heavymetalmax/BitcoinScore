"""Scraper for US Spot Bitcoin ETF net flows.

Primary: CoinGlass (Playwright, 1-2 day lag).
Fallback: Farside Investors (HTML table, 9+ day lag).
"""
import logging
import io
import pandas as pd
from curl_cffi import requests

logger = logging.getLogger(__name__)

_FARSIDE_URL = "https://farside.co.uk/bitcoin-etf-flow-all-data/"
# Legacy alias kept for scraper.py staleness check
_URL = _FARSIDE_URL

def parse_financial_value(val):
    if pd.isna(val):
        return 0.0
    val_str = str(val).strip()
    if not val_str or val_str in ('-', '—', '.'):
        return 0.0
    
    is_negative = False
    if val_str.startswith('(') and val_str.endswith(')'):
        is_negative = True
        val_str = val_str[1:-1]
        
    val_str = val_str.replace(',', '').replace(' ', '')
    try:
        num = float(val_str)
        return -num if is_negative else num
    except ValueError:
        return 0.0

def get_etf_flows():
    """Fetch ETF flows — CoinGlass cards (fresh) + a real 7d sum.

    `value` is the 7-day net-flow sum in $M. CoinGlass only exposes that in its
    USD-denominated table; when it cannot be read, the Farside 7d sum is used and
    the source is recorded in `value_source`. Falling back to the daily flow is
    the last resort and is explicitly flagged — silently doing so is what made
    the 7d metric equal the daily flow for months.

    Returns:
        dict: {
            'value': float (7d rolling sum of net flows in $M),
            'daily_flow': float (latest daily total flow in $M),
            'total_cumulative': float (total cumulative flows in $M),
            'date': str (latest data date YYYY-MM-DD)
        } or None
    """
    # Primary: CoinGlass cards (1-2 day lag; Zyte or Playwright)
    result = None
    try:
        from .etf_flows_coinglass import get_etf_flows_coinglass
        result = get_etf_flows_coinglass()
        if not result:
            logger.warning('CoinGlass ETF returned None — using Farside entirely')
    except Exception as e:
        logger.warning('CoinGlass ETF failed (%s) — using Farside entirely', e)

    # The 7d sum: Farside publishes it as a plain HTML table (fast, no JS), so it is
    # tried first. CoinGlass only has it inside the USD tab of a rendered table.
    farside = _fetch_farside()

    if not result:
        if farside:
            farside['value_source'] = 'Farside'
        return farside

    if farside and farside.get('value') is not None:
        result['value'] = farside['value']
        result['value_source'] = 'Farside'
        return result

    try:
        from .etf_flows_coinglass import _fetch_7d_via_playwright
        seven = _fetch_7d_via_playwright()
    except Exception as e:
        logger.warning('CoinGlass 7d table failed (%s)', e)
        seven = None

    if seven is not None:
        result['value'] = seven
        result['value_source'] = 'CoinGlass USD table'
        return result

    # Keep the pipeline alive, but never pass the daily flow off as the 7d sum silently.
    result['value'] = result.get('daily_flow') or 0.0
    result['value_source'] = 'daily_fallback'
    logger.warning('ETF 7d sum unavailable from every source — value = daily flow (%.1fM)',
                   result['value'])
    return result


def _fetch_farside():
    """Farside daily ETF flows table (9+ day lag, plain HTML)."""
    logger.info("Fetching ETF flows from Farside...")
    try:
        response = requests.get(_FARSIDE_URL, impersonate="chrome", timeout=20)
        if response.status_code != 200:
            logger.error(f"Failed to fetch Farside ETF data. Status: {response.status_code}")
            return None
            
        dfs = pd.read_html(io.StringIO(response.text))
        if not dfs:
            logger.error("Could not find ETF flows table in Farside HTML.")
            return None

        # Pick the flows table by its headers — it used to be index 1, but the page
        # now serves it first and index 1 is a "How can we assist you?" widget.
        df = None
        for cand in dfs:
            heads = {str(c[-1] if isinstance(c, tuple) else c).strip().lower() for c in cand.columns}
            if 'date' in heads and 'total' in heads:
                df = cand
                break
        if df is None:
            logger.warning("Farside: no table with Date+Total columns (tables: %d)", len(dfs))
            return None
        
        # Clean rows
        if df.iloc[0].isna().all() or df.iloc[0, 0] == 'Date':
            df = df.iloc[1:].reset_index(drop=True)
            
        # Clean columns dynamically (first col = Date, last col = Total)
        if len(df.columns) < 3:
            logger.warning(f"Farside columns do not match expected format: {list(df.columns)}")
            return None

        col_names = []
        for idx, c in enumerate(df.columns):
            c_str = str(c[-1] if isinstance(c, tuple) else c).strip()
            if idx == 0:
                col_names.append('Date')
            elif idx == len(df.columns) - 1 or c_str.lower() == 'total':
                col_names.append('Total')
            else:
                col_names.append(c_str if c_str else f'ETF_{idx}')
        # Ensure the very last column is named Total if none matched
        if 'Total' not in col_names:
            col_names[-1] = 'Total'
        df.columns = col_names

        # Filter Date column
        df = df[df['Date'].notna()]
        df['Date'] = df['Date'].astype(str).str.strip()
        df = df[~df['Date'].str.lower().isin(['total', 'average', 'maximum', 'minimum'])]

        # Convert numeric values
        for col in df.columns[1:]:
            df[col] = df[col].apply(parse_financial_value)
            
        # Parse Dates
        df['Datetime'] = pd.to_datetime(df['Date'], format='%d %b %Y', errors='coerce')
        df = df[df['Datetime'].notna()]
        df = df.sort_values('Datetime').reset_index(drop=True)
        
        if df.empty:
            logger.error("No valid rows after cleaning ETF flows.")
            return None
            
        df_cal = df.set_index('Datetime').resample('D').asfreq()
        df_cal['Total'] = df_cal['Total'].fillna(0.0)
        df_cal['Total_Cumulative'] = df_cal['Total'].cumsum()
        df_cal['Flow_7d_Sum'] = df_cal['Total'].rolling(window=7).sum()
        
        # Prefer last row with actual reported flows; fall back to last Farside row if all zero
        _reported = df_cal[(df_cal['Date'].notna()) & (df_cal['Total'] != 0.0)]
        latest_row = _reported.iloc[-1] if not _reported.empty else df_cal[df_cal['Date'].notna()].iloc[-1]
        
        result = {
            'value': float(latest_row['Flow_7d_Sum']),
            'daily_flow': float(latest_row['Total']),
            'total_cumulative': float(latest_row['Total_Cumulative']),
            'date': latest_row.name.strftime('%Y-%m-%d')
        }
        
        logger.info(f"Latest ETF flow data for {result['date']}: 7d={result['value']:.1f}M  daily={result['daily_flow']:.1f}M")
        return result
        
    except Exception as e:
        logger.error(f"Error scraping ETF flows: {e}")
        return None

if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    print(get_etf_flows())
