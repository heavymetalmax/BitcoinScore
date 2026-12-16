"""Full scoring pipeline: V1 → V2 → V3 → Fisher+Orch → V3.2 override.

Call run_scoring_pipeline(p, build_metric_history_fn) from scraper.main().
Modifies p in place, writes data.json / data_exp.json, returns p.
"""
import copy
import datetime
import os

from .utils import write_json


def sync_public_names(payload: dict, scores: dict) -> None:
    """Keep stable public fields aligned with the authoritative scoring pass."""
    final = scores.get('final_score')
    for retired_key in ('v5_score', 'v5_confidence', 'v5_shap_top5', 'legacy_model'):
        payload.pop(retired_key, None)
    payload['bri_score'] = final
    payload['bri_version'] = scores.get('bri_version', 'v5')
    payload['forward_risk'] = scores.get('v5b_score')
    payload['forward_risk_validated'] = bool(scores.get('v5b_validated', False))
    if scores.get('target_allocation_pct') is not None:
        payload['target_allocation_pct'] = scores.get('target_allocation_pct')
    if scores.get('allocation_signal') is not None:
        payload['allocation_signal'] = scores.get('allocation_signal')
    if scores.get('strategy_positions') is not None:
        payload['strategy_positions'] = scores.get('strategy_positions')
    if scores.get('onchain_avg') is not None:
        payload['onchain_score'] = scores['onchain_avg']
    if scores.get('tech_avg') is not None:
        payload['tech_score'] = scores['tech_avg']
    if scores.get('macro_avg') is not None:
        payload['macro_score'] = scores['macro_avg']
    if scores.get('conflict_score') is not None:
        payload['conflict_score'] = scores['conflict_score']
    if scores.get('confidence_score') is not None:
        payload['confidence_score'] = scores['confidence_score']
    ma_ctx = scores.get('ma_context') or {}
    payload['ma_context'] = ma_ctx
    payload['market_context'] = {
        'score': final,
        'phase': scores.get('phase'),
        'bottom_weight': scores.get('w_bot'),
        'neutral_weight': scores.get('w_neutral'),
        'top_weight': scores.get('w_top'),
        'conflict_score': scores.get('conflict_score'),
        'confidence_score': scores.get('confidence_score'),
        'ma_regime': ma_ctx.get('ma_regime'),
        'dma_200': ma_ctx.get('dma_200'),
        'dma_200_slope_30d': ma_ctx.get('dma_200_slope_30d'),
        'wma_200': ma_ctx.get('wma_200'),
        'ma200w_ratio': ma_ctx.get('ma200w_ratio'),
    }


def run_scoring_pipeline(p, build_metric_history_fn=None):
    """Run all scoring passes on payload p. Returns updated p."""

    _v1_archive: dict | None = None   # captured for archive section
    _v2_archive: dict | None = None   # captured for archive section

    # ── V1 scores ─────────────────────────────────────────────────────────────
    try:
        from .scoring import compute_scores, build_slider_map
        from .zone_forecast import compute_zone_forecast
        scores = compute_scores(p.get('metrics', {}))
        p['onchain_score'] = scores['onchain_score']
        p['tech_score']    = scores['tech_score']
        p['final_score']   = scores['final_score']
        _v1_archive = {
            'onchain_score': scores.get('onchain_score'),
            'tech_score':    scores.get('tech_score'),
            'final_score':   scores.get('final_score'),
        }
        if scores.get('adaptive'):
            p['adaptive_calibration'] = scores['adaptive']
        try:
            zf = compute_zone_forecast(p.get('metrics', {}), p.get('btc_price'))
            if zf:
                p['zone_forecast'] = zf
                print(f"Zone prices: buy={zf['buy']['price']}  sell={zf['sell']['price']}  (realized={zf['realized_price']})")
        except Exception as e:
            print('Failed to compute zone forecast:', e)
        if os.environ.get('GITHUB_ACTIONS') == 'true':
            # Reuse today's commentary if home server already generated it
            _today_str = datetime.date.today().isoformat()
            _cached_commentary = None
            try:
                import json as _json
                with open('data/data.json', encoding='utf-8') as _f:
                    _prev = _json.load(_f)
                if (_prev.get('commentary') and
                        (_prev.get('date') == _today_str or
                         (_prev.get('timestamp', '') or '')[:10] == _today_str)):
                    _cached_commentary = _prev['commentary']
            except Exception:
                pass
            if _cached_commentary:
                p['commentary'] = _cached_commentary
                print('Commentary: reused from today\'s cached run', flush=True)
            else:
                print('Commentary: starting…', flush=True)
                try:
                    from .gemini_commentary import generate_commentary
                    sm = build_slider_map(p.get('metrics', {}))
                    commentary = generate_commentary(p, sm)
                    if commentary:
                        p['commentary'] = commentary
                        print('Commentary: OK', flush=True)
                    else:
                        print('Commentary: generate_commentary returned None', flush=True)
                except Exception as e:
                    print(f'Commentary: exception — {e}', flush=True)
        else:
            print('Commentary: skipped (local run)', flush=True)
        write_json('data/data.json', p)
        print(f"Scores: onchain={scores['onchain_score']}  tech={scores['tech_score']}  final={scores['final_score']}")
        for mk, mv in (scores.get('adaptive') or {}).items():
            print(f"  adaptive[{mk}]: fixed={mv['fixed']} adaptive={mv.get('adaptive')} -> blended={mv['blended']}")
    except Exception as e:
        print('Failed to compute scores:', e)

    # ── V2 scores (regime-based + TiZ) → data_exp.json ───────────────────────
    try:
        from .scoring_v2 import compute_scores_v2
        p_exp = copy.deepcopy(p)
        scores_v2 = compute_scores_v2(p.get('metrics', {}))
        p_exp['onchain_score']   = scores_v2['onchain_score']
        p_exp['tech_score']      = scores_v2['tech_score']
        p_exp['final_score']     = scores_v2['final_score']
        p_exp['scoring_regime']  = scores_v2['regime']
        p_exp['tiz_score']       = scores_v2['tiz_score']
        p_exp['tiz_days']        = scores_v2['tiz_days']
        p_exp['oc_coherence']    = scores_v2.get('oc_coherence')
        p_exp['coh_factor']      = scores_v2.get('coh_factor')
        p_exp['pi_cross']        = scores_v2.get('pi_cross')
        if scores_v2.get('adaptive'):
            p_exp['adaptive_calibration'] = scores_v2['adaptive']
        if scores_v2.get('wave_resonance'):
            p_exp['wave_resonance'] = scores_v2['wave_resonance']
        if scores_v2.get('signal'):
            p_exp['signal'] = scores_v2['signal']
        if build_metric_history_fn:
            p_exp['metric_history'] = build_metric_history_fn()
        write_json('data/data_exp.json', p_exp)
        _v2_archive = {
            'onchain_score': scores_v2.get('onchain_score'),
            'tech_score':    scores_v2.get('tech_score'),
            'final_score':   scores_v2.get('final_score'),
            'regime':        scores_v2.get('regime'),
            'tiz_score':     scores_v2.get('tiz_score'),
        }
        p['v2_score']       = scores_v2['final_score']
        p['scoring_regime'] = scores_v2['regime']
        p['tiz_score']      = scores_v2['tiz_score']
        p['tiz_days']       = scores_v2['tiz_days']
        p['oc_coherence']   = scores_v2.get('oc_coherence')
        p['coh_factor']     = scores_v2.get('coh_factor')
        p['pi_cross']       = scores_v2.get('pi_cross')
        if scores_v2.get('wave_resonance'):
            p['wave_resonance'] = scores_v2['wave_resonance']
        _sig = scores_v2.get('signal')
        if _sig and _sig.get('meta_score') is not None:
            p['signal']      = _sig
            p['final_score'] = _sig['meta_score']
            print(f"Orchestrator: meta={_sig['meta_score']} flag={_sig.get('flag')} conv={_sig.get('conviction'):.2f}")
        else:
            print('Orchestrator: signal not available, keeping V1 final_score')
        wr  = scores_v2.get('wave_resonance', {})
        sig = scores_v2.get('signal', {})
        print(f"V2 scores: regime={scores_v2['regime']}  onchain={scores_v2['onchain_score']}  "
              f"tech={scores_v2['tech_score']}  tiz={scores_v2['tiz_score']}(day {scores_v2['tiz_days']})  "
              f"final={scores_v2['final_score']}")
        if wr.get('score') is not None:
            print(f"WR={wr['score']} coh={wr['coherence']}  "
                  f"Signal: meta={sig.get('meta_score')} conv={sig.get('conviction')} "
                  f"flag={sig.get('flag')}")
    except Exception as e:
        print(f'Failed to compute v2 scores: {e}')
        print('Falling back to V1 final_score')

    # ── Clean V3 Master Score ─────────────────────────────────────────────────
    try:
        from .mvrv_ratio_store import sync_mvrv_ratio_from_coinmetrics
        sync_mvrv_ratio_from_coinmetrics()
    except Exception as e:
        print(f'Warning: failed to sync MVRV ratio store: {e}')

    try:
        from .us10y_store import sync_us10y_from_yahoo
        sync_us10y_from_yahoo()
    except Exception as e:
        print(f'Warning: failed to sync US10Y store: {e}')

    try:
        from .stablecoin_store import sync_stablecoins_from_defillama
        sync_stablecoins_from_defillama()
    except Exception as e:
        print(f'Warning: failed to sync Stablecoin store: {e}')

    try:
        from .score import compute_score
        from .orchestrator import orchestrate
        import datetime as _dt

        today   = _dt.date.today()
        scores  = compute_score(
            raw_metrics   = p.get('metrics', {}),
            target_date   = today,
            btc_price     = p.get('btc_price'),
        )
        _wr = scores.get('wave_resonance', {}) or {}
        v3_sig = orchestrate(
            v2_score        = scores['final_score'],
            v2_oc_coherence = scores.get('oc_coherence', 1.0),
            wr_score        = _wr.get('score'),
            wr_coherence    = _wr.get('coherence'),
            tiz_maturity    = scores.get('tiz_maturity'),
            top_signal      = scores.get('top_signal'),
            bot_signal      = scores.get('bot_signal'),
            is_v3           = True,
            btc_price       = p.get('btc_price'),
            target_date     = today,
        )

        # Guard: overheated funding or low model confidence contradicts CONFIRMED_BOTTOM
        _fr_score = scores.get('normalized_scores', {}).get('funding_rate')
        _conf_score = scores.get('confidence_score')
        if v3_sig.get('flag') == 'CONFIRMED_BOTTOM' and (
            (_fr_score is not None and _fr_score > 80)
            or (_conf_score is not None and _conf_score < 50)
        ):
            v3_sig = dict(v3_sig)
            v3_sig['flag'] = 'PROBABLE_BOTTOM'

        _EXPECTED_SCORING_METRICS = {
            'nupl', 'mvrv_z_score', 'rhodl_ratio', 'cvdd_ratio', 'asopr', 'puell',
            'lth_supply', 'mayer_multiple', 'fear_greed', 'm2_yoy', 'yield_curve_spread',
            'etf_flows', 'cipherb', 'funding_rate', 'btc_price_cycle', 'pi_gap',
        }
        _norm    = scores.get('normalized_scores', {})
        _active  = [k for k in _EXPECTED_SCORING_METRICS if _norm.get(k) is not None]
        _missing = sorted(k for k in _EXPECTED_SCORING_METRICS if _norm.get(k) is None)
        _NORM_TO_RAW = {
            'mvrv_z_score': 'mvrv', 'puell': 'puell_multiple',
            'lth_supply': 'lth_supply_pct', 'm2_yoy': 'm2_mom',
            'yield_curve_spread': 'yield_curve', 'pi_gap': 'pi_cycle',
        }
        _metrics_dict = p.get('metrics', {})
        _failed_set = set(p.get('failed_live_fetches') or [])
        _stale = sorted(
            k for k in _active
            if k in _failed_set
            or _NORM_TO_RAW.get(k, k) in _failed_set
            or (isinstance(_metrics_dict.get(_NORM_TO_RAW.get(k, k)), dict)
                and _metrics_dict[_NORM_TO_RAW.get(k, k)].get('is_fallback'))
        )
        _eff_active = max(0.0, len(_active) - 0.5 * len(_stale))

        # The retired tautological model must not survive via cached payloads.
        for _retired_key in ('v5_score', 'v5_confidence', 'v5_shap_top5', 'legacy_model'):
            p.pop(_retired_key, None)

        p['v3_score']             = scores['final_score']
        p['v3_onchain_score']     = scores['onchain_avg']
        p['v3_tech_score']        = scores['tech_avg']
        p['v3_macro_score']       = scores.get('macro_avg')
        p['v3_phase']             = scores['phase']
        p['v3_w_bot']             = scores['w_bot']
        p['v3_w_neutral']         = scores['w_neutral']
        p['v3_w_top']             = scores['w_top']
        p['v3_utilities']         = scores['utilities']
        p['v3_normalized_scores'] = _norm
        p['v3_dxy_adj']           = {'score': _norm.get('dxy'), 'adjustment': scores.get('dxy_adj', 0)}
        p['v3_signal']            = v3_sig
        p['v3_tiz_score']         = scores['tiz_score']
        p['v3_tiz_days']          = scores['tiz_days']
        p['v3_tiz_maturity']      = scores['tiz_maturity']
        p['v3_tiz_calibration']   = scores['tiz_calibration']
        p['v5b_score']            = scores.get('v5b_score')
        p['v5b_validated']        = scores.get('v5b_validated', False)
        p['tail_risk_13w']        = scores.get('tail_risk_13w')
        p['forward_risk_method']  = scores.get('forward_risk_method')
        p['causal_valuation']     = scores.get('causal_valuation')
        p['causal_btcbri']        = scores.get('causal_btcbri')
        p['cycle_amplitude']      = scores.get('cycle_amplitude')
        p['strategy_positions']   = scores.get('strategy_positions')
        p['entry_exit_checklist'] = scores.get('entry_exit_checklist')
        p['meta_score']           = scores.get('meta_score')
        p['signal_agreement']     = scores.get('signal_agreement')
        p['market_regime']        = scores.get('market_regime')
        p['decision_suppressed']  = scores.get('decision_suppressed', True)
        p['decision_suppression_reason'] = scores.get('decision_suppression_reason')
        p['composite_risk']       = scores.get('composite_risk')
        p['v3_oc_coherence']      = scores['oc_coherence']
        p['conflict_score']       = scores.get('conflict_score')
        p['confidence_score']     = scores.get('confidence_score')
        p['uncertainty_breakdown'] = scores.get('uncertainty_breakdown')
        p['wave_resonance']        = _wr
        p['data_quality'] = {
            'active_metrics': len(_active),
            'total_metrics':  len(_EXPECTED_SCORING_METRICS),
            'quality_pct':    round(_eff_active / len(_EXPECTED_SCORING_METRICS) * 100),
            'stale_metrics':  _stale,
            'missing_metrics': _missing,
            'status': scores.get('score_status', 'invalid'),
            'basket_coverage': scores.get('basket_coverage', {}),
        }
        p['final_score']   = scores['final_score']
        # Stable, human-readable public names. Versioned keys remain as
        # compatibility aliases for existing clients and historical files.
        sync_public_names(p, scores)
        p['signal']        = v3_sig
        p['onchain_score'] = scores['onchain_avg']
        p['tech_score']    = scores['tech_avg']
        p['macro_score']   = scores.get('macro_avg')
        p['sp_v2']         = scores['final_score']
        _ma_ctx = scores.get('ma_context') or {}
        if isinstance(p.get('metrics', {}).get('mayer_multiple'), dict):
            _mm_inner = p['metrics']['mayer_multiple'].get('value')
            if isinstance(_mm_inner, dict):
                for _mk in ('dma_200', 'dma_200_slope_30d', 'above_dma_200', 'wma_200', 'ma200w_ratio', 'ma_regime'):
                    if _ma_ctx.get(_mk) is not None:
                        _mm_inner[_mk] = _ma_ctx[_mk]
                if p.get('btc_price') is not None:
                    _mm_inner['current_price'] = round(float(p['btc_price']), 1)

        p['phase'] = {
            'phase':      scores['phase'],
            'top_signal': scores['top_signal'],
            'bot_signal': scores['bot_signal'],
            'w_bot':      scores['w_bot'],
            'w_neutral':  scores['w_neutral'],
            'w_top':      scores['w_top'],
            'ma_regime':  _ma_ctx.get('ma_regime'),
            'method':     scores.get('phase_method'),
            'probabilistic': scores.get('phase_probabilistic', False),
        }

        # ── Build 3-layer structured sections ─────────────────────────────────
        # Layer 1 — base: raw values + normalized scores (immutable after scraping)
        _norm = scores.get('normalized_scores', {})
        _metrics_raw = p.get('metrics', {})
        _raw_to_norm = {
            'nupl': 'nupl', 'mvrv': 'mvrv_z_score', 'rhodl_ratio': 'rhodl_ratio',
            'cvdd_ratio': 'cvdd_ratio', 'asopr': 'asopr', 'puell_multiple': 'puell',
            'mayer_multiple': 'mayer_multiple', 'fear_greed': 'fear_greed',
            'm2_mom': 'm2_yoy', 'yield_curve': 'yield_curve_spread',
            'etf_flows': 'etf_flows', 'funding_rate': 'funding_rate',
            'dxy': 'dxy', 'lth_supply_pct': 'lth_supply', 'pi_cycle': 'pi_gap',
        }

        def _raw_val(key):
            obj = _metrics_raw.get(key)
            if isinstance(obj, dict):
                return obj.get('value')
            return obj

        _base = {'btc_price': p.get('btc_price')}
        for raw_k, norm_k in _raw_to_norm.items():
            _base[raw_k] = {'raw': _raw_val(raw_k), 'score': _norm.get(norm_k)}

        # Layer 2 — computed: baskets, phase, coherence, tiz, utilities
        _computed = {
            'baskets': {
                'OC': scores.get('oc_basket'),
                'MS': scores.get('ms_basket'),
                'MC': scores.get('mc_basket'),
                'CP': scores.get('cp_basket'),
                'onchain': scores.get('onchain_avg'),
                'tech':    scores.get('tech_avg'),
                'macro':   scores.get('macro_avg'),
            },
            'phase': {
                'label':  scores['phase'],
                'w_bot':  scores['w_bot'],
                'w_neu':  scores['w_neutral'],
                'w_top':  scores['w_top'],
                'ma_regime': _ma_ctx.get('ma_regime'),
            },
            'ma_context': _ma_ctx,
            'OC_read':  scores.get('oc_read'),
            'raw_utility_score': scores.get('raw_utility_score'),
            'coherence': {
                'oc_score': scores.get('oc_coherence'),
                'factor':   scores.get('coh_factor'),
            },
            'tiz': {
                'score':       scores.get('tiz_score'),
                'days':        scores.get('tiz_days'),
                'maturity':    scores.get('tiz_maturity'),
                'calibration': scores.get('tiz_calibration'),
            },
            'utilities': scores.get('utilities', {}),
        }

        # Layer 3 — scoring: BRI and Forward Risk outputs
        _scoring = {
            'bri_version':             scores.get('bri_version', 'v5'),
            'final_score':             scores['final_score'],
            'forward_risk':            scores.get('v5b_score'),
            'forward_risk_validated':  bool(scores.get('v5b_validated', False)),
            'v5b_score':               scores.get('v5b_score'),
            'meta_score':       scores.get('meta_score'),
            'signal_agreement': scores.get('signal_agreement'),
            'market_regime':    scores.get('market_regime'),
            'target_allocation_pct': scores.get('target_allocation_pct'),
            'allocation_signal': scores.get('allocation_signal'),
            'composite_risk':   scores.get('composite_risk'),
            'dxy_adj':       scores.get('dxy_adj'),
            'pi_cross':      scores.get('pi_cross'),
            'flag':          v3_sig.get('flag'),
            'conviction':    v3_sig.get('conviction'),
        }

        # Archive: V1/V2 for efficiency comparison
        _archive = {
            'v1': _v1_archive,
            'v2': _v2_archive,
        }

        p['base']     = _base
        p['computed'] = _computed
        p['scoring']  = _scoring
        p['archive']  = _archive

        write_json('data/data.json', p)
        # Mirror to web/ so the site always reflects the latest scraper run
        try:
            write_json('web/data.json', p)
        except Exception:
            pass
        try:
            write_json('data/data_exp.json', p)
            write_json('web/data_exp.json', p)
        except Exception:
            pass

        # ── Upsert today's entry in scores.json so TiZ advances each day ────
        try:
            import json as _json
            _scores_path = 'data/history/scores.json'
            _today_str   = today.isoformat()
            _m = p.get('metrics', {})
            _lth_raw = (_m.get('lth_supply_pct') or {}).get('value')
            _lth_pct = (_lth_raw / 21_000_000 * 100) if (_lth_raw and _lth_raw > 100) else _lth_raw
            _mayer_v = (_m.get('mayer_multiple') or {}).get('value') or {}
            _mayer_val = _mayer_v.get('value') if isinstance(_mayer_v, dict) else _mayer_v
            _pi_v = (_m.get('pi_cycle') or {}).get('value') or {}
            _pi_gap = _pi_v.get('gap_pct') if isinstance(_pi_v, dict) else p.get('pi_gap_pct')
            _m2_yoy = p.get('m2_mom') if p.get('m2_mom') is not None else (
                (_m.get('m2_mom') or {}).get('value') if (_m.get('m2_mom') or {}).get('value') is not None else p.get('m2_yoy')
            )
            _new_entry   = {
                'date':           _today_str,
                'final_score':    scores['final_score'],
                'v1_score':       _v1_archive.get('final_score') if _v1_archive else None,
                'v2_score':       _v2_archive.get('final_score') if _v2_archive else None,
                'phase':          scores['phase'],
                'w_bot':          scores['w_bot'],
                'w_top':          scores['w_top'],
                'btc_price':      p.get('btc_price'),
                'nupl':           p.get('nupl'),
                'mvrv':           p.get('mvrv_z_score'),
                'rhodl_ratio':    p.get('rhodl_ratio'),
                'cvdd_ratio':     p.get('cvdd_ratio'),
                'asopr':          p.get('asopr'),
                'puell':          (_m.get('puell_multiple') or {}).get('value'),
                'mayer_multiple': _mayer_val,
                'fear_greed':     p.get('fear_greed'),
                'funding_rate':   ((_m.get('funding_rate') or {}).get('value') or {}).get('avg_7d'),
                'cipherb_daily':  ((_m.get('cipherb') or {}).get('value') or {}).get('daily_score'),
                'pi_gap_pct':     _pi_gap,
                'm2_yoy':         _m2_yoy,
                'lth_supply_pct': _lth_pct,
                'yield_curve':    (_m.get('yield_curve') or {}).get('value'),
                'dxy':            (_m.get('dxy') or {}).get('value'),
                'v5b_score':      scores.get('v5b_score'),
                'market_regime':  scores.get('market_regime'),
                'target_allocation_pct': scores.get('target_allocation_pct'),
                'source':         'live_v5',
            }
            _hist: list = []
            if os.path.exists(_scores_path):
                try:
                    with open(_scores_path, encoding='utf-8') as _f:
                        _hist = _json.load(_f)
                except Exception:
                    pass
            # Update in-place if today's entry exists, otherwise append
            _idx = next((i for i, e in enumerate(_hist) if e.get('date') == _today_str), None)
            if _idx is not None:
                _hist[_idx].update(_new_entry)
            else:
                _hist.append(_new_entry)
            _hist.sort(key=lambda e: e.get('date', ''))
            write_json(_scores_path, _hist)
            print(f"scores.json: upserted {_today_str} ({len(_hist)} total entries)")
            # Mirror to web/ immediately
            try:
                import subprocess as _sp
                _sp.run(['python3', 'tools/sync_web_scores.py'], check=False)
            except Exception:
                pass
        except Exception as _e:
            print(f'scores.json update failed: {_e}')

        print(
            f"V3 Clean: final={p['final_score']}  pre_orch={scores['final_score']}"
            f"  phase={scores['phase']}  w_bot={scores['w_bot']}"
            f"  tiz={scores['tiz_score']}({scores['tiz_days']}d)"
            f"  wr={_wr.get('score')}  dxy_adj={scores.get('dxy_adj', 0):+.1f}"
            f"  forward_risk={scores.get('v5b_score')}  meta={scores.get('meta_score')}(agree={scores.get('signal_agreement')})  regime={scores.get('market_regime')}"
        )
    except Exception as e:
        print(f'V3 Clean scorer failed: {e}')
        import traceback; traceback.print_exc()

    return p
