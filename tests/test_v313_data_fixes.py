"""v3.13 data fixes: fresh analyst upside, dollar-in-pence price rows, and
stress-test falls that compound instead of adding up."""
import json
import math
import pathlib
import re
import shutil
import subprocess

import numpy as np
import pandas as pd
import pytest

import build

ROOT = pathlib.Path(__file__).resolve().parent.parent
DAYS = pd.bdate_range("2026-12-14", periods=9)


# ---- analyst upside uses the latest close ---------------------------------
def _analyst(**rows):
    return pd.DataFrame(rows).T.rename_axis("ticker")


def test_upside_price_is_refreshed_from_the_latest_close():
    an = _analyst(NET={"target_mean": 379.31, "current_price": 374.83})
    px = pd.DataFrame({"NET": [374.0, 396.92, np.nan]}, index=DAYS[:3])
    out = build.with_latest_prices(an, px)
    assert out.loc["NET", "current_price"] == pytest.approx(396.92)
    assert an.loc["NET", "current_price"] == 374.83          # input untouched
    assert out.loc["NET", "target_mean"] == 379.31


def test_refresh_keeps_the_stored_price_when_there_is_no_series_or_units_differ():
    an = _analyst(AAA={"target_mean": 10.0, "current_price": 8.0},
                  RR={"target_mean": 1800.0, "current_price": 1500.0})
    px = pd.DataFrame({"RR": [15.0, 15.1]}, index=DAYS[:2])   # pounds vs pence
    out = build.with_latest_prices(an, px)
    assert out.loc["AAA", "current_price"] == 8.0
    assert out.loc["RR", "current_price"] == 1500.0


def test_refresh_handles_empty_inputs():
    assert build.with_latest_prices(None, None) is None
    an = _analyst(A={"target_mean": 1.0, "current_price": 1.0})
    assert build.with_latest_prices(an, pd.DataFrame()).equals(an)


def test_big_brain_upside_compares_like_with_like():
    # target $110 vs price $100 = +10%; GBP 78 must not be used (would say +41%)
    row = pd.Series({"status": "open", "latest": 78.0})
    an = pd.Series({"target_mean": 110.0, "current_price": 100.0})
    flags = build._bb_flags_for("AAA", row, None, None, an, [], [], weight_rank=None,
                                is_top_contrib=False, is_bottom_contrib=False,
                                now=pd.Timestamp("2026-12-27", tz="UTC"))
    assert "big_upside" not in {f["id"] for f in flags}


def test_reentry_upside_for_a_pence_quoted_stock():
    meta = pd.DataFrame({"currency": ["GBp"], "name": ["BAE"], "industry": ["Defense"],
                         "sector": ["Industrials"]}, index=["BA.L"])
    an = _analyst(**{"BA.L": {"target_mean": 2400.0, "target_high": 2600.0, "target_low": 2000.0,
                              "num_analysts": 10, "recommendation": "buy", "current_price": 2000.0}})
    px = pd.DataFrame({"BA.L": [1990.0, 2000.0]}, index=DAYS[:2])
    import inspect
    fn = next(f for n, f in inspect.getmembers(build, inspect.isfunction)
              if (f.__doc__ or "").startswith("For each candidate ticker with a usable analyst target"))
    kw = {"candidates": ["BA.L"], "analyst": an, "prices_native": px, "meta": meta}
    r = fn(**kw)[0]
    assert r["upside_pct"] == pytest.approx(20.0)
    assert r["current"] == pytest.approx(20.0) and r["target_mean"] == pytest.approx(24.0)


# ---- bad price rows --------------------------------------------------------
def _ohlcv(**closes):
    fr = {}
    for t, c in closes.items():
        c = pd.Series(c, index=DAYS[:len(c)], dtype=float)
        fr[t] = pd.DataFrame({"Open": c, "High": c * 1.01, "Low": c * .99, "Close": c,
                              "Volume": 1000.0})
    return pd.concat(fr, axis=1)


META = pd.DataFrame({"currency": ["GBp", "USD", "GBp", "GBp"]}, index=["EQQQ.L", "VOL", "NCLP.L", "RR.L"])
FX = pd.DataFrame({"USDGBP=X": 1 / 1.279}, index=DAYS)


def test_dollar_row_in_a_pence_series_is_dropped():
    o = _ohlcv(**{"EQQQ.L": [49531, 49581, 52055, 66954.23, np.nan, 52329, 53023, 53427.5]})
    out, bad = build.drop_bad_price_rows(o, META, FX)
    assert [(t, str(d.date())) for t, d in bad] == [("EQQQ.L", str(DAYS[3].date()))]
    assert out.loc[DAYS[3], "EQQQ.L"].isna().all()                    # whole OHLCV row
    assert out[("EQQQ.L", "Close")].notna().sum() == 6
    assert o.loc[DAYS[3], ("EQQQ.L", "Close")] == 66954.23            # input untouched


def test_pence_pounds_slip_is_dropped():
    o = _ohlcv(**{"NCLP.L": [2374.7, 24.1, 1915.0, 1942.0]})
    _, bad = build.drop_bad_price_rows(o, META, FX)
    assert len(bad) == 1 and bad[0][1] == DAYS[1]


def test_real_moves_are_kept():
    o = _ohlcv(VOL=[100, 128, 100, 74, 101],                  # wild, but a dollar stock
               **{"RR.L": [1000, 1279, 1290, 1300, 1310]})    # jumped and stayed
    out, bad = build.drop_bad_price_rows(o, META, FX)
    assert bad == [] and out.equals(o)


def test_newest_row_is_held_back_until_the_next_close_confirms_it():
    base = [1000, 1002, 998, 1277]
    assert len(build.drop_bad_price_rows(_ohlcv(**{"RR.L": base}), META, FX)[1]) == 1
    assert build.drop_bad_price_rows(_ohlcv(**{"RR.L": base + [1280]}), META, FX)[1] == []


def test_the_good_row_after_a_bad_one_is_kept():
    o = _ohlcv(**{"NCLP.L": [2374.7, 24.1, 1915.0], "EQQQ.L": [52055, 66954.23, 52329]})
    _, bad = build.drop_bad_price_rows(o, META, FX)
    assert [(t, d) for t, d in bad] == [("EQQQ.L", DAYS[1]), ("NCLP.L", DAYS[1])]


def test_no_currency_rate_only_disables_the_currency_rule():
    o = _ohlcv(**{"EQQQ.L": [500, 640, 500], "NCLP.L": [2374.7, 24.1, 1915.0]})
    _, bad = build.drop_bad_price_rows(o, META, pd.DataFrame())
    assert [t for t, _ in bad] == ["NCLP.L"]
    assert build.drop_bad_price_rows(pd.DataFrame(), META, FX)[1] == []


# ---- stress test -----------------------------------------------------------
MU = {"ticker": "MU", "b_mkt": 0.94, "b_tech": 4.98, "ccy": "GBP"}
TECH = {"spy": -8, "tech": -18, "usd": 0}


def test_falls_compound_instead_of_adding_up():
    want = (0.92 ** 0.94 * (0.74 / 0.92) ** 4.98 - 1) * 100
    assert build.estimate_move(MU, TECH) == pytest.approx(want)
    assert -70 < build.estimate_move(MU, TECH) < -65            # was -97


def test_gains_are_not_compounded():
    assert build.estimate_move(MU, {"spy": 8, "tech": 30}) == pytest.approx(.94 * 8 + 4.98 * 30)


def test_market_matching_stock_moves_with_the_market():
    f = {"b_mkt": 1.0, "b_tech": 0.0, "ccy": "GBP"}
    for s in (-45, -8, 10):
        assert build.estimate_move(f, {"spy": s, "tech": -15}) == pytest.approx(s)


def test_a_bigger_fall_never_hurts_less_and_never_exceeds_a_total_loss():
    moves = [build.estimate_move(MU, {"spy": s, "tech": -30}) for s in range(0, -50, -5)]   # slider range
    assert all(a >= b for a, b in zip(moves, moves[1:])) and min(moves) >= -100


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_browser_copy_matches_python():
    js = (ROOT / "assets" / "dashboard.js").read_text(encoding="utf-8")
    fn = re.search(r"    function swParts\(f,sc\)\{.*?\n    \}\n    function move\(f,sc\)\{.*?\}\n", js, re.S).group(0)
    F = [dict(MU, ccy=c, b_mkt=m, b_tech=t) for c in ("USD", "GBP")
         for m in (-0.3, 0.6, 1.4) for t in (-1.2, 0.0, 2.0, 4.98)] + [{"ticker": "X", "ccy": "USD", "b_mkt": None, "b_tech": None}]
    SC = [{k: p[k] for k in ("spy", "tech", "usd")} for p in build.SHOCKWAVE_PRESETS] + [{"spy": -45, "tech": -30, "usd": -15}]
    code = ("var base='GBP',SHOCKWAVE={fx_ccy:'USD'};\n" + fn +
            f"var F={json.dumps(F)},S={json.dumps(SC)};"
            "console.log(JSON.stringify(F.map(f=>S.map(s=>{var p=swParts(f,s);return [move(f,s),p.mkt+p.tech+p.fx]}))));")
    got = json.loads(subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True).stdout)
    for f, row in zip(F, got):
        for s, (m, parts) in zip(SC, row):
            want = build.estimate_move(f, s)
            assert m == pytest.approx(want, abs=1e-9), (f, s)
            assert max(parts, -100) == pytest.approx(want, abs=1e-9)   # breakdown adds up
            assert math.isfinite(m)
