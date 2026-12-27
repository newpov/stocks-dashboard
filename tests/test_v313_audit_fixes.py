"""v3.13 audit: figures recomputed from the raw prices turned up places where a
module read the wrong column, compared unlike things or counted non-signals."""
import numpy as np
import pandas as pd
import pytest

import build

NOW = pd.Timestamp("2026-12-24", tz="UTC")


def _open(**total):
    return pd.DataFrame({"status": "open", "total_pct": total, "weight": 1.0})


def _meta(**sector):
    return pd.DataFrame({"sector": sector, "industry": sector, "name": {k: k for k in sector}, "currency": "USD"})


# ---- Doctor reads the columns the pipeline really produces ----------------
def _ohlcv_rising(n=80):
    days = pd.bdate_range("2026-01-05", periods=n)
    close = pd.Series(np.linspace(100, 200, n) + np.tile([0.0, -2.0], n // 2), index=days)
    f = pd.DataFrame({"Open": close, "High": close + 1, "Low": close - 1,
                      "Close": close, "Volume": 1000.0})
    return pd.concat({"HOT": f}, axis=1)


def test_doctor_take_profit_works_on_real_quant_metrics():
    q = build.compute_quant_metrics(_ohlcv_rising(), pd.DataFrame(), _meta(HOT="Tech"))
    assert q.loc["HOT", "rsi14"] >= 70
    act = build.pick_tune(_open(HOT=60.0), q, _meta(HOT="Tech"), {})
    assert act.get("verb") == "take profit" and act["tickers"] == ["HOT"]


def test_doctor_detractor_cluster_works_on_real_contributors():
    ret = _open(A=-50.0, B=-40.0, C=-30.0, D=20.0)
    contrib = build.compute_contributors(ret)
    meta = _meta(A="Tech", B="Tech", C="Tech", D="Energy")
    assert build._detractor_cluster_sector(contrib, meta) == "Tech"


def test_doctor_exit_pick_is_the_biggest_loss_not_the_first_letter():
    sig = pd.DataFrame({"signal": {"AAA": "Strong downtrend", "ZZZ": "Strong downtrend"}})
    act = build.pick_defend(_open(AAA=-50.0, ZZZ=-88.0), _meta(AAA="Tech", ZZZ="Energy"), sig,
                            pd.DataFrame(), None, [], [], {})
    assert act["tickers"] == ["ZZZ"]


def test_doctor_grow_sees_the_watchlist():
    wl = {"WWW": {"name": "Watch Co", "sector": "Energy"}}      # build_watchlist_payload's shape
    act = build.pick_grow([], [], [], wl, [], _open(AAA=5.0), _meta(AAA="Tech"), {})
    assert act.get("tickers") == ["WWW"] and act["module_key"] == "watchlist"


# ---- Stress test: betas against the dollar indices ------------------------
def test_stress_and_hedge_use_the_unconverted_indices():
    src = (build.ROOT / "build.py").read_text(encoding="utf-8")
    assert "compute_stress_factors(prices_native, bench_native, nasdaq_native," in src
    assert "inverse_fund_decay(bench_native)" in src and "inverse_fund_decay(nasdaq_native)" in src


# ---- Signal stacking -------------------------------------------------------
def test_reentry_signal_needs_a_buy_rating_and_upside():
    an = pd.DataFrame({
        "target_mean": {"GOOD": 130.0, "HOLD": 150.0, "FLAT": 105.0, "NONE": np.nan},
        "current_price": 100.0,
        "recommendation": {"GOOD": "buy", "HOLD": "hold", "FLAT": "buy", "NONE": "buy"}})
    assert build.reentry_signal_names(["GOOD", "HOLD", "FLAT", "NONE", "ABSENT"], an) == ["GOOD"]
    assert build.reentry_signal_names(["GOOD"], None) == []


def test_old_every_sold_name_rows_leave_the_history(tmp_path):
    p = tmp_path / "h.parquet"
    pd.DataFrame({"date": pd.to_datetime(["2026-12-22"] * 2), "ticker": ["ADM", "WDC"],
                  "source": ["RE", "BB"]}).to_parquet(p)
    out = build.record_signal_history({"RI": ["CCJ"]}, "2026-12-23", history_path=p)
    assert set(zip(out.ticker, out.source)) == {("WDC", "BB"), ("CCJ", "RI")}


def test_stacking_ties_go_to_the_most_flags():
    rows = []
    for d in ("2026-12-21", "2026-12-22", "2026-12-23"):
        rows += [(d, "AAA", "BB"), (d, "ZZZ", "BB"), (d, "ZZZ", "VS")]
    rows.append(("2026-12-21", "AAA", "VS"))
    h = pd.DataFrame(rows, columns=["date", "ticker", "source"])
    out = build.compute_signal_stacking(h, "2026-12-24")
    assert [r["ticker"] for r in out] == ["ZZZ", "AAA"]


# ---- Big Brain -------------------------------------------------------------
def test_no_weight_rank_under_equal_weight():
    ret = pd.DataFrame({"status": "open", "total_pct": {"A": 80.0, "B": -60.0}, "weight": 1.0,
                        "latest": 10.0, "baseline_date": pd.Timestamp("2024-10-25")})
    obs = build.compute_bigbrain_observations(ret, _meta(A="Tech", B="Tech"))
    assert obs and not any("weight" in p for o in obs for p in o["pills"])
    ret["weight"] = [5.0, 1.0]
    obs = build.compute_bigbrain_observations(ret, _meta(A="Tech", B="Tech"))
    assert any("#1 weight" in o["pills"] for o in obs if o["ticker"] == "A")


def test_downtrend_with_a_target_cut_has_its_own_card():
    assert build._bb_match_archetype({"downtrend", "downgrade"}) == "losing_ground"
    flags = [{"id": "downtrend", "frag": "in a downtrend", "weight": 1.0},
             {"id": "downgrade", "frag": "the Street cut its target -9%", "weight": 2.0}]
    tag, body = build._bb_narrative("AAA", flags, "losing_ground")
    assert tag == "Losing ground"
    assert body == "AAA is in a downtrend and the Street cut its target -9%. Thesis check, not hope."


@pytest.mark.parametrize("ret_12m,signal,leads", [
    (43.0, "Mixed", True), (-53.0, "Mixed", False), (43.0, "Strong downtrend", False)])
def test_a_falling_stock_is_not_the_one_you_are_missing(ret_12m, signal, leads):
    outlook = pd.DataFrame({"industry": ["Auto Parts"], "ret_12m": [ret_12m],
                            "current_price": [36.0]}, index=["APTV"])
    q = pd.DataFrame({"rsi14": [50.0], "sma200_dist_pct": [-20.0], "range52w_pct": [5.0],
                      "vol_ratio": [1.0]}, index=["APTV"])
    obs = build._bb_build_universe_observations(["APTV"], q, pd.DataFrame({"signal": {"APTV": signal}}), None, None,
                                                sector_avg={"Auto Parts": -91.0}, outlook=outlook)
    assert (obs[0]["title"] == "Setup you're missing") is leads


# ---- Market expectations ---------------------------------------------------
def test_no_move_when_the_question_behind_a_theme_changed():
    prior = [{"theme": "Jobs", "question": "Unemployment above 4.1%?", "probability": 18.0},
             {"theme": "GDP", "question": "GDP above 2%?", "probability": 40.0}]
    cur = [{"theme": "Jobs", "question": "Unemployment above 3.9%?", "probability": 80.0},
           {"theme": "GDP", "question": "GDP  above 2%? ", "probability": 45.0}]
    by = {r["theme"]: r["delta_pp"] for r in build.compute_prediction_moves(prior, cur)}
    assert by["Jobs"] is None and by["GDP"] == 5.0


def test_small_odds_are_not_shown_as_zero():
    row = {"theme": "T", "question": "Q?", "source": "kalshi", "url": "", "delta_pp": None}
    html = build.render_market_expectations([{**row, "probability": 0.25}], "x")
    assert "&lt;1%" in html and ">0%<" not in html


# ---- Rating moves ----------------------------------------------------------
def test_a_blank_rating_beside_a_live_target_is_not_a_rating_change():
    prior = pd.DataFrame({"target_mean": {"GAP": 100.0, "BACK": 100.0, "NEW": np.nan, "REAL": 100.0},
                          "recommendation": {"GAP": "buy", "BACK": "", "NEW": "", "REAL": "hold"}})
    cur = pd.DataFrame({"target_mean": {"GAP": 100.0, "BACK": 100.0, "NEW": 50.0, "REAL": 100.0},
                        "recommendation": {"GAP": "none", "BACK": "buy", "NEW": "buy", "REAL": "buy"}})
    moves = build.compute_rating_moves(None, cur, prior_df=prior)
    assert {m["ticker"] for m in moves if m["kind"] == "recommendation"} == {"NEW", "REAL"}


# ---- Hero chart ------------------------------------------------------------
def test_a_held_industry_is_never_marked_as_not_owned():
    days = pd.bdate_range("2026-01-05", periods=30)
    tick = ["A", "B", "C", "D"]
    px = pd.DataFrame({t: np.linspace(100, 100 + 10 * i, 30) for i, t in enumerate(tick, 1)}, index=days)
    tx = pd.DataFrame({"ticker": tick, "date": days[0], "action": "BUY", "shares": 1.0})
    ret = build.build_positions(tx, px)
    meta = _meta(A="Ind A", B="Ind B", C="Ind C", D="Ind D")
    groups = [{"industry": "Ind A", "avg_ret_12m": 50.0}, {"industry": "Other", "avg_ret_12m": 20.0}]
    out = build.build_industry_overlay_series(tx, px, meta, ret, groups)
    assert [o["name"] for o in out if o["kind"] == "outlook"] == ["Other"]


def test_signals_come_from_the_listing_currency():
    src = (build.ROOT / "build.py").read_text(encoding="utf-8")
    assert "signals = compute_signals(prices_native)" in src
