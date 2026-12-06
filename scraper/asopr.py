"""Scraper for aSOPR (Adjusted Spent Output Profit Ratio) metric."""
import logging
from .mm_utils import get_bmp_trace_merged_last_n

logger = logging.getLogger(__name__)

_BMP_URL = 'https://www.bitcoinmagazinepro.com/charts/sopr-spent-output-profit-ratio/'

def calculate_7d_sma(history_array):
    if not history_array:
        return None
    if len(history_array) < 7:
        return history_array[-1]
    last_7_days = history_array[-7:]
    return sum(last_7_days) / 7.0

def get_asopr():
    """Return 7-day SMA of aSOPR.

    BMP renders SOPR as two traces with the same name: one holds the y >= 0 half and
    one the y < 0 half, with nulls where the other half has data. Reading a single
    trace silently returns half the series, so the merged series is required.
    """
    history = get_bmp_trace_merged_last_n(_BMP_URL, 'sopr', n=7)
    if not history:
        logger.warning('aSOPR: no SOPR trace found on BMP chart')
        return None

    # BMP plots SOPR as a deviation from 1 (values hover around 0). A source that
    # already returns absolute SOPR sits at ~1, so only shift when centred on 0.
    if max(abs(h) for h in history) < 0.5:
        history = [h + 1.0 for h in history]

    return calculate_7d_sma(history)

__all__ = ['get_asopr']
