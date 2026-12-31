"""Stocks dashboard v4 — per-ticker baseline + weight, basket TWR with SPY overlay.

Schema (tickers.csv):
    ticker,baseline_date,weight
    AAPL,2024-10-21,5.0      # in basket, baseline 21 Oct 2024, weight 5
    GOOGL,,                  # watch-only (no baseline_date, weight defaults to 0)

A weight > 0 puts the stock in the basket. A weight of 0 (or empty cell)
keeps it on the watch-list but excludes it from basket calculations. Baseline
dates default to 21 Oct 2024 for any ticker without a date.

Basket return is computed using Time-Weighted Return (TWR) with renormalization:
at each date t, basket(t) = sum(w_i * ((p_i,t / p_i,base_i) - 1)) / sum(w_i)
over tickers whose baseline_date <= t. This shows the step-and-recover pattern
when new positions enter the basket.

SPY is downloaded as a benchmark overlay, rebased to the earliest baseline_date.

Override industry labels by editing data/meta.csv after first run.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

ROOT = Path(__file__).parent
TRANSACTIONS_CSV = ROOT / "transactions.csv"
LOG_XLSX = ROOT / "log.xlsx"           # Trading 212-style real transaction log
BASKET_SNAPSHOT_CSV = ROOT / "basket.snapshot.csv"   # public, normalized basket for CI
CHANGELOG_MD = ROOT / "CHANGELOG.md"   # v3.0: header version is read from its top entry


def _dashboard_version(path=None) -> str:
    """v3.0: the dashboard version, read from CHANGELOG.md's top '## vX.Y'
    heading (single source of truth — bumping the changelog updates the header
    automatically). Returns '' if the file is missing or has no version heading."""
    path = path or CHANGELOG_MD
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return ""
    m = re.search(r"^##\s*v(\d+\.\d+(?:\.\d+)?)", text, re.M)
    return m.group(1) if m else ""

# v2.4 weighting model. "equal" = each position is one unit (privacy-driven,
# the author's default; no monetary scale). "value" = capital-weighted by real
# share quantities (shares x price) — only meaningful when the source actually
# carries real quantities (transactions.csv `shares`, or a quantity column in
# log.xlsx). Override with the WEIGHT_MODE env var or `--weight value`.
WEIGHT_MODE = os.environ.get("WEIGHT_MODE", "equal").strip().lower()
if WEIGHT_MODE not in ("equal", "value"):
    WEIGHT_MODE = "equal"
TICKERS_CSV = ROOT / "tickers.csv"  # legacy fallback
OUT_HTML = ROOT / "docs" / "index.html"
HEAVY_JSON = ROOT / "docs" / "data" / "payload.json"  # v2.0 lazy-modal sidecar
DEMO_OUT_HTML = ROOT / "demo.html"   # standalone self-contained demo at repo root
SORTABLE_VENDOR = ROOT / "docs" / "vendor" / "Sortable.min.js"
CACHE_PARQUET = ROOT / "data" / "prices_cache.parquet"
OHLCV_CACHE = ROOT / "data" / "ohlcv_cache.parquet"  # full OHLCV for ATR / volume metrics
BB_UNIVERSE_OHLCV_CACHE = ROOT / "data" / "bb_universe_ohlcv_cache.parquet"  # Big Brain universe shortlist OHLCV
BENCHMARK_CACHE = ROOT / "data" / "benchmark_cache.parquet"
BENCHMARK2_CACHE = ROOT / "data" / "benchmark2_cache.parquet"
META_CSV = ROOT / "data" / "meta.csv"
WATCHLIST_CSV = ROOT / "watchlist.csv"
ANALYST_CACHE = ROOT / "data" / "analyst_cache.parquet"
# T9: snapshot of the analyst cache from the PREVIOUS build, used to detect
# rating moves (target price changes, recommendation shifts) since last run.
# Written just before ANALYST_CACHE gets overwritten in main().
PRIOR_ANALYST_CACHE = ROOT / "data" / "prior_analyst_cache.parquet"
# v2.8: rolling rating-moves baseline that survives CI. The old mtime-based
# "weekly baseline" broke once CI owned the build -- git checkout resets every
# file's mtime each run, so the baseline never aged. Instead we commit a rolling
# history of daily analyst snapshots and pick a sliding ~2-week baseline from it.
ANALYST_HISTORY = ROOT / "data" / "analyst_history.parquet"
SIGNAL_HISTORY = ROOT / "data" / "signal_history.parquet"  # v3.4 #2 recurrence memory
RATING_SEED_META = ROOT / "data" / "rating_seed.json"  # records the cold-start seed date so the UI can flag a provisional baseline
RATING_WINDOW_DAYS = 14        # compare today vs ~this many days ago
RATING_HISTORY_KEEP_DAYS = 18  # prune history a little beyond the window
ANALYST_TTL_DAYS = 7    # refetch a ticker's analyst data when older than this
TICKER_NEWS_CACHE = ROOT / "data" / "ticker_news_cache.parquet"
TICKER_NEWS_TTL_DAYS = 7   # same 7-day cadence as analyst data
TICKER_NEWS_TOP_N = 5      # items stored per ticker
TICKER_NEWS_EMPTY_TTL_DAYS = 1  # a row with no headlines is asked again next day
TICKER_NEWS_KEEP_DAYS = 30      # saved headlines survive failed fetches this long

# v1.9 Pocket Lesson: 100 short, beginner-friendly tips tied to concepts the
# dashboard actually surfaces. JS picks one at random on each page load; a
# "Next tip" button rotates without reloading. A topbar toggle hides the card
# entirely (state persisted in localStorage as `pocketLessonOn`).
# Each entry is {"title": str, "body": str (3-4 sentences plain English)}.
# Edit freely; the JS just expects an array of {title, body}.
POCKET_LESSONS: list[dict[str, str]] = [
    {"title": "Time-weighted return (TWR)",
     "body": "TWR measures how your investment skill performed, stripping out the impact of when you added or withdrew money. Adding £1,000 right before a 10% drop shouldn't make your strategy look bad — TWR corrects for that. This dashboard uses TWR so opening a new position doesn't reset the basket's track record."},
    {"title": "Annualised return",
     "body": "Annualised return rescales any return to a per-year figure, letting you compare a 6-month gain to a 3-year one fairly. A 50% return over 2 years is roughly 22.5% annualised, not 25%, because of compounding. Treat single-year annualised numbers with caution — they can over-extrapolate noise."},
    {"title": "Sharpe ratio basics",
     "body": "Sharpe measures return per unit of risk: higher means you got paid more for the volatility you endured. Above 1 is considered solid, above 2 excellent, but the ratio depends on your risk-free rate assumption. It's most useful for comparing strategies, not as an absolute grade."},
    {"title": "Win rate alone misleads",
     "body": "A 90% win rate sounds great until you realise the 10% losers wiped out all the gains. Win rate must be paired with average win size vs average loss size — that's why this dashboard shows both win rate AND win/loss ratio. A 50% win rate with a 3:1 win/loss ratio is far better than 80% at 1:3."},
    {"title": "Win/loss ratio explained",
     "body": "Win/loss ratio is your average winning trade size divided by your average losing trade size. A ratio of 2 means winners are twice the size of losers on average — even a 40% win rate is profitable at that ratio. Pair it with win rate for the full picture."},
    {"title": "Maximum drawdown",
     "body": "Max drawdown is the worst peak-to-trough decline your portfolio has ever experienced. A -25% drawdown means you watched £100k become £75k from some prior high. Recovery time matters as much as depth — a fast 30% drop that bounces back in 3 months is psychologically easier than a 15% drop dragging on for 2 years."},
    {"title": "YTD return",
     "body": "Year-to-date return shows performance from January 1 to today, ignoring everything before. It's useful for tax planning and year-end comparisons but can mislead mid-year — a strong Q1 followed by flat months still shows a great YTD. Always look at YTD alongside longer-horizon numbers."},
    {"title": "Alpha vs benchmark",
     "body": "Alpha is the return you generated above what a passive benchmark like SPY would have delivered. Positive alpha means your stock picks beat the index; negative means you'd have done better just buying the ETF. The 30-day rolling alpha sparkline shows how that gap evolves week by week."},
    {"title": "The loss-zone shading",
     "body": "The subtle red wash below the 0% line marks the loss zone — when the basket dips below the original baseline. Even a brief crossing is immediately visible, so you can quickly tell whether you're in green or red territory. Crossing back above takes more positive momentum than the depth of the dip suggests, because of compounding."},
    {"title": "Why TWR renormalises",
     "body": "When you open a new position, your portfolio's denominator grows but the new stock starts at zero return. TWR renormalises so the line doesn't visually reset just because you added capital. The compounded chain stays smooth — only actual price changes move the line."},
    {"title": "The Δ delta badge",
     "body": "The Δ at the right edge of the hero chart shows your basket's lead (or lag) over SPY in percentage points right now. A Δ +4.2pp means you're 4.2 percentage points ahead of just buying the index. Over years this matters; over weeks it's noise."},
    {"title": "Drawdown vs return",
     "body": "Two strategies can both deliver +15% per year, but one might have a -10% worst drawdown and the other -40%. The first is dramatically easier to live with. The dashboard shows current drawdown next to worst-ever so you can sense how close you are to a familiar low."},
    {"title": "Standard deviation as risk",
     "body": "Investing literature uses standard deviation of returns as the default risk proxy. It captures volatility but not tail risk — a strategy that loses 80% once a decade has the same stdev as one that loses 5% each month. Always look at max drawdown alongside it."},
    {"title": "Sortino vs Sharpe",
     "body": "Sortino is like Sharpe but only penalises downside volatility, ignoring upside swings. It's a better measure for asymmetric strategies — like covered calls — where Sharpe unfairly punishes wins. Most dashboards still use Sharpe because it's the convention."},
    {"title": "Volatility ≠ risk",
     "body": "Volatility measures how much prices swing; risk is the chance of permanent loss. A volatile stock that always recovers (e.g. quality compounders) has low real risk. A flat stock heading toward bankruptcy has low volatility but maximum risk. Don't conflate them."},
    {"title": "Beta basics",
     "body": "Beta measures how much a stock moves relative to the market. Beta of 1.2 means 20% more volatile than SPY; 0.8 means 20% less. Tech stocks typically have beta above 1, utilities below. Beta only matters if you're hedging or constructing factor-based portfolios."},
    {"title": "Correlation basics",
     "body": "Correlation runs from -1 (move opposite) through 0 (independent) to +1 (move together). For portfolio diversification, lower or negative correlations between holdings reduces overall volatility. Two stocks at 0.9 correlation are essentially the same position from a risk lens."},
    {"title": "The 30-stock myth",
     "body": "Academic research suggests ~30 stocks captures most of the diversification benefit available in a single market. Beyond that, adding more names mainly adds tracking-error noise without lowering risk. But concentration in one sector across 30 names doesn't diversify at all."},
    {"title": "Sector concentration",
     "body": "If 40% of your basket is tech, your portfolio's fate is essentially the Nasdaq's — no matter how many individual names you hold. The sector chip filter on the main table lets you sense this concentration at a glance. Diversifying within tech helps slightly, but not much."},
    {"title": "Best diversifiers",
     "body": "The Best diversifiers panel highlights stocks in your basket with the lowest correlation to the rest. Keeping a few of these — even ones you find boring — is what stops your whole basket moving as one body when the market sells off."},
    {"title": "Most-correlated pairs",
     "body": "The Most correlated pairs list flags positions that essentially move as one. Holding both gives you no diversification benefit — you've effectively got a double-weight position in a single bet. Consider whether you really need both."},
    {"title": "RSI 14-day",
     "body": "Relative Strength Index measures momentum on a 0-100 scale from the last 14 days of price action. Above 70 is conventionally overbought; below 30 oversold. RSI works well in range-bound markets and badly in strong trends."},
    {"title": "Why RSI fails in trends",
     "body": "In a strong uptrend, RSI can stay above 70 for weeks while the price keeps climbing. Selling on an overbought signal in 2020 or 2024 would have cost a fortune. Pair RSI with trend context — like distance from the 200-day average."},
    {"title": "200-day moving average",
     "body": "Price above the 200-day SMA is the classic in-an-uptrend signal; below it is downtrend. The 200-day is slow but reliable — it filters short-term noise and rarely flips. The vs 200d stat in the modal shows how far above or below each position sits."},
    {"title": "ATR (Average True Range)",
     "body": "ATR measures the typical price range over the last 14 days, in absolute terms. It's the most honest volatility measure for individual stocks — not annualised, not normalised, just how much does this thing move on a normal day. Useful for setting stops at 2× ATR."},
    {"title": "52-week range position",
     "body": "This stat shows where the current price sits between the 52-week low (0%) and high (100%). Names at 90%+ are near multi-year highs — breakout candidates or due for cool-off. Names below 25% are deep in their range: value or value-trap, context decides."},
    {"title": "Volume ratio",
     "body": "Volume ratio compares today's volume to the 63-day average. Above 2× often signals news — earnings, M&A, rating change, macro event. The dashboard surfaces these as unusual-volume chips. Worth checking why the move happened before reacting."},
    {"title": "Analyst target prices",
     "body": "Analyst targets are 12-month price forecasts, averaged across the analysts covering a stock. Aggregated targets are useful as a sanity check, but individual targets are notoriously biased — sell-side analysts rarely issue sell ratings on their own coverage. Read targets as rough consensus, not gospel."},
    {"title": "The 1-5 recommendation scale",
     "body": "Most data sources convert analyst ratings to a 1-5 scale: 1 = Strong Buy, 5 = Strong Sell, 3 = Hold. A mean below 2 means broad bullish consensus; above 3 means caution. Few stocks ever cross above 3 because analysts are structurally biased to Hold rather than Sell."},
    {"title": "Buy-rating bias",
     "body": "Sell-side analysts work for banks that want their corporate clients (the rated companies) to remain customers. Issuing a Sell rating burns those relationships. Result: ~60% of all analyst ratings are Buy, ~35% Hold, ~5% Sell. Adjust your interpretation accordingly."},
    {"title": "Number of analysts matters",
     "body": "A 30% upside from 25 analysts is more meaningful than the same target from 2 analysts on a thinly-covered small-cap. The Analyst column shows coverage depth — a thin number means take any consensus with extra salt."},
    {"title": "Coverage gaps",
     "body": "Some small-cap and foreign-listed names have zero analyst coverage. That doesn't mean they're bad — it means the institutional buy-side never funded research on them. Some of the best long-term opportunities historically came from this overlooked pool, but you're on your own for analysis."},
    {"title": "Upside % interpretation",
     "body": "Upside = (target price ÷ current price - 1) × 100. A 40% upside on a tightly-followed mega-cap is a strong signal; the same upside on a thinly-covered micro-cap may just reflect optimistic 12-month-out modelling. Pair with number of analysts and recent rating changes."},
    {"title": "Rating moves > ratings",
     "body": "A stock at Hold that just got upgraded from Sell tells you more than one perpetually rated Buy. The Rating moves panel surfaces these changes — analyst opinion shifts often lead price by weeks. Persistent ratings carry little information; recent changes do."},
    {"title": "Market cap tiers",
     "body": "Mega-cap: > $200B. Large: $10B–$200B. Mid: $2B–$10B. Small: < $2B. Different tiers behave differently — small-caps outperform over decades but with much higher volatility and drawdowns. The cap tier badge on each ticker keeps this visible."},
    {"title": "GICS sectors briefly",
     "body": "Global Industry Classification Standard splits the equity market into 11 sectors: Tech, Healthcare, Financials, Communications, Discretionary, Staples, Industrials, Energy, Materials, Utilities, Real Estate. Each behaves differently in different economic regimes — utilities outperform in recessions, tech in growth."},
    {"title": "Industry vs sector",
     "body": "Sector is the top level (e.g. Technology); industry is the sub-classification (e.g. Software, Semiconductors). The dashboard groups by industry where possible because behaviour is more uniform — semiconductor stocks correlate more with each other than with consumer-tech."},
    {"title": "FX attribution",
     "body": "For non-GBP holdings, your return splits into the stock's native return + the currency move against GBP. If a US stock gained 10% but the dollar weakened 5% against the pound, you actually earned ~4.5% in GBP terms. The FX delta row in the modal makes this explicit."},
    {"title": "Currency exposure",
     "body": "Holding US stocks gives you dollar exposure whether you want it or not. A 50% USD allocation means a stronger pound costs you even if every stock did fine. The FX bar at the bottom of the hero chart shows GBP/USD week by week — a visual reminder of currency drift."},
    {"title": "Realised vs unrealised P&L",
     "body": "Realised P&L is locked in from completed sales — it's already in your pocket (or out of it). Unrealised P&L is paper gain or loss on still-open positions, which can swing wildly. Both matter for tax (only realised counts) but only realised matters for actual cash."},
    {"title": "Post-exit move",
     "body": "When you sell, the stock keeps moving without you. The post-exit field shows what it did since: positive means you missed gains (regret), negative means you escaped before a fall (lucky escape). Both are educational — neither means you made a mistake in real-time."},
    {"title": "Renormalised TWR explained",
     "body": "Time-weighted return chains period-by-period returns multiplicatively so each window's gain compounds. Adding new positions starts a new chain link at zero — the basket as a whole keeps compounding from the original baseline. This isolates portfolio skill from cash-flow timing."},
    {"title": "Equal weight vs market cap weight",
     "body": "Equal weight means each position is the same size; market-cap weight means bigger companies get more capital. Equal-weight historically outperforms long-term (you're overweight small/mid caps) but with higher drawdowns. The dashboard's weight field shows your actual allocation."},
    {"title": "The 2% rule",
     "body": "A common rule: don't put more than 2% of your portfolio in any single position. This caps the damage from any single name going to zero. 2% is conservative for high-conviction picks; some allocators run 5%-10% on their best ideas, accepting higher single-name risk."},
    {"title": "Averaging down vs DCA",
     "body": "Averaging down = buying more as the price falls, lowering your cost basis. Dollar-cost averaging = buying fixed amounts on schedule regardless of price. Averaging down only works if your thesis remains intact; DCA is mechanical and doesn't require ongoing judgement."},
    {"title": "Selling winners too early",
     "body": "The most common psychological mistake: cutting profits at +10% while letting losses run to -40%. Letting winners compound is mathematically how portfolios get rich. The lucky escapes / regrets table helps confront the asymmetry directly."},
    {"title": "Holding losers too long",
     "body": "The mirror problem: refusing to sell a loser because that locks in the loss. The loss already happened; selling just acknowledges it. Anchoring on your buy price is the #1 way amateur investors underperform — focus on whether the thesis still holds, not your cost basis."},
    {"title": "Anchoring on buy price",
     "body": "Your buy price is meaningless to the future of the stock. The market doesn't know or care what you paid. When deciding whether to keep or sell, ask: would I buy this stock at today's price with fresh capital? If no, sell — your buy price is sunk."},
    {"title": "Confirmation bias",
     "body": "Once you own a stock, you'll find yourself reading more bullish articles about it. This is normal but dangerous — you'll miss disconfirming evidence until it's too late. Force yourself to actively seek the bear case on your largest holdings every quarter."},
    {"title": "FOMO warning",
     "body": "Stocks that have just rallied 50% feel safest to buy *because* they've rallied — the momentum is visible and exciting. They're actually the most dangerous moments. The 52-week-range stat (near-high vs mid-range) is partly a FOMO check."},
    {"title": "Recency bias",
     "body": "Whatever happened last month feels more important than it is. A stock that's down 20% in 4 weeks feels broken even if its 3-year chart looks fine. The 1m, 3m, YTD, total returns side-by-side in the modal exist to fight recency bias — always check multiple horizons."},
    {"title": "Loss aversion",
     "body": "Behavioural research shows people feel a loss roughly twice as intensely as the equivalent gain. This explains why investors panic-sell at lows and refuse to take losses gracefully. The dashboard's risk metrics (Sharpe, drawdown) help you pre-commit to risk levels before emotion takes over."},
    {"title": "Spread and slippage",
     "body": "Buying at market price means you pay the ask, not the mid-price. For thinly-traded small-caps the spread can be 1%+ of the trade. Limit orders avoid spread cost but risk not filling. For weekly-or-less trading frequency, spread cost is a real drag on returns."},
    {"title": "Stop loss basics",
     "body": "A stop loss is a pre-committed price at which you'll sell, no matter how much you want to hold. The exit strategy table in the dashboard suggests 2× ATR stops — twice the typical daily range. This survives normal noise but cuts losses on real breakdowns."},
    {"title": "2× ATR stop",
     "body": "Setting your stop at 2× ATR below the recent price means you tolerate normal volatility but exit on outsized moves. ATR is honest about how much the stock typically moves, so a 2× ATR stop adapts to volatile vs calm stocks automatically. Static % stops don't."},
    {"title": "Trailing stop",
     "body": "A trailing stop moves up as the price moves up but never down. Combined with 2× ATR, it lets winners run while protecting downside. Trailing stops are the simplest way to mechanise cut losses, let winners ride — the hardest single behaviour in trading."},
    {"title": "Rebalancing",
     "body": "Rebalancing = selling some of your winners to buy more of your laggards, restoring target weights. It's counter-intuitive but historically adds 0.5-1% per year because you're selling high and buying low mechanically. Most do this annually or semi-annually."},
    {"title": "Concentration limits",
     "body": "Even with high conviction, hard-capping any single position at e.g. 10% protects against single-name disasters. The S&P 500 itself rebalances away from over-concentration in any single name. Your portfolio dashboard should make concentration obvious — that's why top contributor is a default stat."},
    {"title": "Cash position",
     "body": "Cash isn't dead weight — it's an option. Holding 5-10% cash means you can act on opportunities when they appear without selling existing positions. Cash also dampens volatility, improving Sharpe ratio. Don't treat 100% invested as the default."},
    {"title": "Time horizon matters",
     "body": "A 10-year horizon means you can ignore monthly noise and tolerate larger drawdowns. A 6-month horizon means liquidity, low volatility, and avoiding tail risk matter most. Mismatched horizon = wrong portfolio. Your stop-loss aggressiveness should match your time horizon."},
    {"title": "Interest rates and stocks",
     "body": "Higher rates make bonds more attractive vs stocks, especially growth stocks whose future earnings get discounted more heavily. Lower rates do the opposite — they're a structural tailwind for stocks, especially growth. The central bank posture matters enormously."},
    {"title": "Inflation impact",
     "body": "Moderate inflation (2-3%) is fine for stocks long-term — companies pass costs through. High unexpected inflation hurts growth stocks (future earnings devalued) and helps commodity, energy, and real-estate names. Inflation-sensitive sectors deserve a place in any long-horizon basket."},
    {"title": "Yield curve briefly",
     "body": "The yield curve plots interest rates across bond maturities (3m, 1y, 5y, 10y, 30y). Normally upward-sloping (longer bonds yield more). When it inverts (short rates higher than long), a recession has historically followed within 18 months. Watch it as a slow macro signal."},
    {"title": "Recession indicators",
     "body": "Reliable historical recession indicators: inverted yield curve, rising unemployment (Sahm rule: +0.5pp from low), falling PMI below 50, and credit spreads widening. Stocks often peak 6-12 months before recessions actually start. Lead times are long, false signals exist."},
    {"title": "Geopolitical risk",
     "body": "Wars, sanctions, supply-chain disruptions, and trade tariffs all hit stocks — but rarely permanently. Markets generally recover within 6-18 months of major geopolitical shocks. Don't sell into the panic; rebalance toward the names most unfairly punished."},
    {"title": "The WATCH tag",
     "body": "Watchlist tickers are stocks you're tracking but don't own. They show up in the modal with their 12-month return for context but contribute zero weight to your basket stats. The watchlist is your idea funnel — keep it short and curated."},
    {"title": "Closed positions in stats",
     "body": "Win rate, win/loss ratio, and exit-strategy metrics all use closed positions to give you historical performance data. Open positions don't count yet because the outcome is unknown. The dashboard's closed-position filter shows just these — useful for honest self-assessment."},
    {"title": "Why some positions show CLOSED",
     "body": "A position is classified closed when the most recent transaction is a SELL. This is a transactional-recency rule — robust to partial exits and to multiple open/close cycles on the same ticker. It doesn't require knowing exact share quantities."},
    {"title": "The rolling alpha sparkline",
     "body": "The thin line under the hero chart shows your basket's excess return vs SPY over a rolling 30-day window. Green segments = you beat SPY; red = you trailed. Persistent green means your stock picks are adding real value; persistent red means you might as well own the index."},
    {"title": "Drawdown sparkline",
     "body": "The red drawdown sparkline shows how far below the prior peak the basket sits at each date. A nearly-flat line at 0% means a smooth ride; deep red excursions are stress tests you survived. Pair the current drawdown with the worst-seen number to gauge familiarity."},
    {"title": "Weekly movers",
     "body": "Click any weekly point on the hero chart to see that week's biggest up and down movers in your basket. Most weeks are dominated by 2-3 names; concentration of P&L into a few stocks is normal but worth noticing. If the same name dominates week after week, it's becoming your portfolio."},
    {"title": "Sector outlook",
     "body": "The sector-outlook section shows 12-month returns across an S&P 500-wide universe, grouped by sector and weighted by each company's size a year ago, so one runaway stock can't set a sector's number. It tells you which sectors are hot or cold — useful for spotting where the market is allocating attention. Sectors already up 50%+ tend to mean-revert; bottom-quartile sectors often lead the next cycle."},
    {"title": "Top contributor / detractor",
     "body": "These stats name your basket's single biggest positive and negative driver. Healthy diversification looks like contributions spread across many names. If your top contributor is +12pp while everyone else is +1pp each, your basket's fate is really one stock's fate."},
    {"title": "Renormalised contribution",
     "body": "A position's contribution = its return × its weight in the portfolio. A 100% winner at 1% weight contributes the same as a 10% winner at 10% weight. The attribution breakdown makes this math obvious — you can't ignore weight when judging position impact."},
    {"title": "Pyramid building",
     "body": "Pyramid building = adding to winners as they prove themselves, not at the start. Risk is small early (small position, easy stop) but you compound into the names actually working. The opposite of averaging down — and historically more profitable in trend-following styles."},
    {"title": "Conviction sizing",
     "body": "Some allocators size positions by conviction: 5% for high-conviction ideas, 2% for medium, 1% for exploratory. This makes failure cheap and success meaningful. Equal-weighting everything means your conviction effectively doesn't show up in your portfolio."},
    {"title": "Trading commissions",
     "body": "Most retail brokers are commission-free, but spread, slippage, and FX conversion costs still apply. International trades often cost 0.5-1% in FX alone. Always check the effective cost of a trade, not just the headline commission-free claim."},
    {"title": "Cost basis methods",
     "body": "FIFO (first-in-first-out) is the default cost basis in most jurisdictions: when you sell, the oldest shares leave first. Some allow LIFO or specific-lot identification — these matter for tax optimisation, especially in volatile names where lot selection can swing realised gains by 30%+."},
    {"title": "Capital gains short vs long",
     "body": "In most countries, capital gains tax is lower on positions held longer than 12 months. Selling at 11 months instead of 13 months can cost you 10-20% extra in tax. Worth checking your jurisdiction's specific threshold before exit-timing decisions."},
    {"title": "Tax-loss harvesting",
     "body": "Selling losers to crystallise capital losses you can offset against gains is tax-loss harvesting. UK and US both allow this, with rules around wash sales (re-buying immediately disqualifies the loss). End of tax year is the usual season — but it's a year-round opportunity."},
    {"title": "The realised P&L field",
     "body": "Realised P&L is the locked-in profit from closed positions: (avg sell price - avg buy price) × shares sold. Once you've sold, this number doesn't move. It's the cleanest measure of historical trading skill — separate from open-position swings that are still subject to market noise."},
    {"title": "Dividend yield",
     "body": "Dividend yield = annual dividend / current price. Yields above 5-6% are unusual and often a red flag (price may have collapsed). Stable dividend payers (utilities, consumer staples) yield 2-4%; growth stocks often pay nothing. This dashboard doesn't model dividends — assume them as bonus return."},
    {"title": "The Top 10 filter",
     "body": "The Top 10 filter on the main table shows your 10 best-returning positions. Useful for confirming your conviction names are actually delivering. If your best ideas aren't in your top 10, your conviction sizing might not be matching reality."},
    {"title": "The Losers filter",
     "body": "Losers filter = open positions with negative return. These deserve more attention than winners: a thesis broken? Sector rotation against you? An earnings miss? Going through losers once a month and asking why is this here is one of the highest-ROI portfolio reviews."},
    {"title": "The sector chip filter",
     "body": "The sector chip lets you focus on one slice of the basket at a time. Use it to spot-check whether your tech allocation has overconcentrated, or whether your defensive sleeve is doing its job in a drawdown. Concentration is most visible when you isolate one sector."},
    {"title": "What renormalised TWR means",
     "body": "Time-weighted return where opening a new position doesn't reset the line. Each existing position keeps compounding; new positions start their own chain. The overall basket is the weighted average — the fairest measure of multi-period multi-position portfolio skill."},
    {"title": "Why the hero compares to SPY",
     "body": "S&P 500 (SPY) is the default benchmark because it's the cheapest, most liquid, most-held diversified US equity exposure. If your stock picks can't beat SPY over a few years, you'd be better off just owning the ETF. The Δ delta badge keeps that comparison front-and-centre."},
    {"title": "Basket leading SPY temporarily",
     "body": "Even passive investors who own SPY can outperform for a year through luck. The relevant question: does your basket beat SPY on a Sharpe-adjusted basis over 3+ years? Single-year alpha is mostly noise; multi-year alpha is some signal."},
    {"title": "The Buy rating's silent contract",
     "body": "When an analyst issues a Buy, they're effectively saying this stock will return 10%+ over 12 months relative to alternatives. Read the rating, then check whether the stated upside (target ÷ current) actually delivers that. Sometimes a Buy has only 3% implied upside — the rating doesn't match the math."},
    {"title": "Why Strong Sell is rare",
     "body": "Strong Sell ratings damage an analyst's relationship with the rated company. Companies retaliate by cutting access to management, conferences, and earnings calls. So analysts use euphemisms: Underperform, Hold (when they really mean sell), or coverage drop. Read between the lines."},
    {"title": "The news section's purpose",
     "body": "The news feed isn't a trading signal — it's situational awareness. Markets often move on news, but by the time it's in headlines, it's priced in. Use the news to know why things are moving, not as a buy/sell trigger."},
    {"title": "Per-ticker news in the modal",
     "body": "Each ticker modal shows up to 5 recent headlines about that specific company. Useful when something moves and you want to know if there's a known catalyst — earnings beat, downgrade, merger rumour. Absence of news + a big move often means index/sector flow, not company-specific."},
    {"title": "The volume signal",
     "body": "The Volume stat in the modal shows today's volume ÷ 63-day average. Above 1.5× without obvious news often precedes a price move. The unusual-volume chips surface the most extreme examples — worth checking why before deciding what to do."},
    {"title": "The breakout pattern",
     "body": "A breakout = price closes above a multi-month resistance level on heavy volume. Combined with a 52-week-high stat near 100% and elevated volume ratio, breakouts have been one of the most robust technical patterns historically. But failed breakouts are common — confirmation matters."},
    {"title": "The oversold bounce",
     "body": "RSI below 30 combined with proximity to 52-week-low historically yields short-term bounces. Doesn't mean the long-term trend is up — just that mean-reversion plays a role in the short term. The re-entry ideas section identifies these in your historical holdings."},
    {"title": "Survivorship bias warning",
     "body": "Past performance studies have a survivorship-bias problem: they include companies that still exist but exclude bankruptcies. Long-run stock returns reported as the market returns 10% implicitly assume you avoided the disasters. Your portfolio is exposed to disasters academic studies hide."},
    {"title": "The compound interest question",
     "body": "At 7% per year, money doubles every ~10 years (rule of 72). At 10%, every 7 years. The difference between 7% and 10% annualised return doesn't sound dramatic, but over 30 years it's the difference between 8× and 17× — more than twice as much money."},
    {"title": "Fees compound too",
     "body": "A 1% fee per year sounds small. Over 30 years it compounds to ~26% of final value. Funds with 2% expense ratios end up with roughly half the final value of equivalent 0.05% index funds, even if gross returns match. Fees are the silent return killer."},
    {"title": "Time in the market",
     "body": "Studies of market timers find that missing the 10 best days over decades cuts long-term returns dramatically. Those best days often cluster right after the worst days. Lesson: it's almost impossible to time exits well, so disciplined buy-and-hold tends to beat trying to dodge."},
    {"title": "What this dashboard won't tell you",
     "body": "No metric on this dashboard tells you whether to buy or sell. They're decision aids: context to make the call yourself, then accountability for the choice. The most valuable thing any portfolio tool does is force you to look at uncomfortable numbers — drawdown, losers, FX drag — that emotion would otherwise hide."},
]

# v1.9 #7: tag each tip with a category for the filter chips. Categories are
# tied to dashboard sections so a user can say "I'm looking at the modal --
# what's there to learn about quant signals?" and narrow the pool. Mapping is
# title-prefix-based to keep edits surgical -- adding a new tip means picking
# the matching prefix below or extending the list. Anything unmapped falls
# into "Concepts" which is fine for the catch-all framing tips.
POCKET_LESSON_CATEGORIES: dict[str, list[str]] = {
    "Returns": [
        "Time-weighted return", "Annualised return", "YTD return", "Alpha vs",
        "Why TWR", "Renormalised TWR", "What renormalised TWR",
        "The Δ delta", "Realised vs unrealised", "Post-exit move",
        "The compound interest", "The realised P&L",
    ],
    "Risk": [
        "Sharpe", "Maximum drawdown", "Drawdown vs", "Drawdown sparkline",
        "Standard deviation", "Sortino", "Volatility", "Beta",
        "Survivorship bias",
    ],
    "Diversification": [
        "Correlation", "The 30-stock", "Sector concentration", "Best diversifiers",
        "Most-correlated", "Equal weight", "The 2% rule", "Concentration limits",
        "Cash position",
    ],
    "Technical": [
        "RSI", "Why RSI fails", "200-day", "ATR", "52-week range",
        "Volume ratio", "The volume signal", "The breakout", "The oversold",
        "The rolling alpha sparkline",
    ],
    "Analyst": [
        "Analyst target", "The 1-5 recommendation", "Buy-rating", "Number of analysts",
        "Coverage gaps", "Upside %", "Rating moves", "The Buy rating",
        "Why Strong Sell", "The Top 10", "The Losers",
    ],
    "Macro": [
        "Interest rates", "Inflation", "Yield curve", "Recession",
        "Geopolitical", "FX attribution", "Currency exposure",
        "Market cap tiers", "GICS sectors", "Industry vs sector",
    ],
    "Behavioural": [
        "Win rate alone", "Win/loss ratio", "Averaging down", "Selling winners",
        "Holding losers", "Anchoring", "Confirmation bias", "FOMO",
        "Recency bias", "Loss aversion", "Pyramid building", "Conviction sizing",
    ],
    "Trading": [
        "Spread and slippage", "Stop loss", "2× ATR", "Trailing stop",
        "Rebalancing", "Time horizon", "Trading commissions",
        "Cost basis", "Capital gains", "Tax-loss harvesting", "Dividend yield",
    ],
    "Dashboard": [
        "The loss-zone", "The WATCH", "Closed positions", "Why some positions",
        "Weekly movers", "Sector outlook", "Top contributor",
        "Renormalised contribution", "Why the hero", "Basket leading SPY",
        "The news section", "Per-ticker news", "The sector chip filter",
        "What this dashboard",
    ],
}


def _pocket_lesson_category(title: str) -> str:
    """Return the category bucket for a tip title via prefix match."""
    for cat, prefixes in POCKET_LESSON_CATEGORIES.items():
        for prefix in prefixes:
            if title.startswith(prefix):
                return cat
    return "Concepts"


# Inject the category into each lesson dict. Done at module load so the JS
# payload always carries it; tip authoring stays a single edit to POCKET_LESSONS.
for _lesson in POCKET_LESSONS:
    _lesson["category"] = _pocket_lesson_category(_lesson["title"])
del _lesson

# v2.1 / v2.4: 100-question quiz pool (practical tone) covering finance knowledge
# COMPLEMENTARY to the dashboard's own teaching — Pocket Lesson covers what the
# dashboard surfaces; QUIZ_POOL covers what it doesn't: market mechanics,
# corporate actions, fixed income / commodities / REITs, derivatives, financial
# history & regulation. 20 questions per category (the original 10 medium, plus
# v2.4's 5 entry-level + 5 hard), all 3-option multiple choice with a 1-sentence
# explanation on reveal.
# Schema (per entry):
#   id          - stable integer id (used by the seen-set in localStorage)
#   category    - one of the 5 category labels (used by category filter chips)
#   format      - "cloze" (fill-in-blank) or "direct" (full question)
#   question    - the question text (ends with `___` for cloze)
#   options     - list of 3 strings; one is correct, two are plausible distractors
#   correct     - 0-indexed position of the correct option
#   explanation - 1-sentence reveal text shown after the user answers
#   difficulty  - "entry" | "medium" | "hard" (v2.4; original 50 are implicitly
#                 "medium" and omit the field — default to medium when absent)
QUIZ_POOL: list[dict] = [
    # ---- Market mechanics ----
    {"id": 1, "category": "Market mechanics", "format": "cloze",
     "question": "T+1 settlement, adopted by US exchanges in May 2024, means a stock trade settles ___.",
     "options": ["The same business day (T+0)", "One business day after execution", "Two business days after execution"],
     "correct": 1,
     "explanation": "Before May 2024 US settlement was T+2; the shift to T+1 cuts counterparty risk but tightens cash-management timelines on both sides of the trade."},
    {"id": 2, "category": "Market mechanics", "format": "direct",
     "question": "A market maker's bid-ask spread on a thinly-traded stock is typically wider than on a heavily-traded one because:",
     "options": ["They charge higher commissions on low-volume names", "Inventory risk grows when they can't quickly offload positions", "Exchange listing fees scale with daily volume"],
     "correct": 1,
     "explanation": "Wider spreads compensate the market maker for holding inventory in low-liquidity names where unwinding a position can take days rather than seconds."},
    {"id": 11, "category": "Market mechanics", "format": "cloze",
     "question": "When you place a 'limit buy' order at £50 on a stock trading at £52, your order ___.",
     "options": ["Executes immediately at the next available offer", "Waits in the order book until the price drops to £50 or lower", "Cancels automatically if the stock doesn't reach £50 within 1 minute"],
     "correct": 1,
     "explanation": "Limit orders set a maximum acceptable price for buys; they trade off 'may not execute' for 'won't pay more than you specified'."},
    {"id": 12, "category": "Market mechanics", "format": "direct",
     "question": "After-hours trading carries elevated risk primarily because:",
     "options": ["Exchanges charge higher fees outside regular session", "Spreads widen and liquidity thins, amplifying price impact", "Trades don't settle until the next business day"],
     "correct": 1,
     "explanation": "After-hours sessions have a fraction of regular-hours volume; small orders can move prices significantly because counterparties are scarce."},
    {"id": 13, "category": "Market mechanics", "format": "cloze",
     "question": "Dark pools are private trading venues that ___.",
     "options": ["Operate only outside regular market hours", "Hide order details until after execution to reduce market impact", "Exclude retail investors by regulation"],
     "correct": 1,
     "explanation": "Large institutional orders route through dark pools to avoid signaling intent; the trade prints publicly only after execution."},
    {"id": 14, "category": "Market mechanics", "format": "direct",
     "question": "To short a stock in the US, your broker typically must first:",
     "options": ["Receive regulatory approval from the SEC for each transaction", "Locate shares available to borrow", "Hold the stock in their own proprietary inventory"],
     "correct": 1,
     "explanation": "Regulation SHO's 'locate' requirement prevents naked shorting; brokers must confirm borrow availability before allowing the short sale."},
    {"id": 15, "category": "Market mechanics", "format": "cloze",
     "question": "A margin call is triggered when ___.",
     "options": ["Your broker decides to reduce leverage limits unilaterally", "Your account equity falls below the maintenance margin requirement", "You exceed the maximum number of trades allowed per day"],
     "correct": 1,
     "explanation": "Margin calls force you to add cash, deposit securities, or close positions to restore equity above the maintenance threshold (typically 25-30% for US equities)."},
    {"id": 16, "category": "Market mechanics", "format": "direct",
     "question": "The key difference between a stop-loss and a stop-limit order is that:",
     "options": ["Stop-loss orders convert to market orders once triggered", "Stop-limit orders execute instantly at any price", "Stop-loss orders are only available during regular hours"],
     "correct": 0,
     "explanation": "Once triggered, a stop-loss becomes a market order (fills at next available price, even if much worse); a stop-limit becomes a limit order (may not fill if price gaps through)."},
    {"id": 17, "category": "Market mechanics", "format": "cloze",
     "question": "In an IPO, the underwriter's 'greenshoe' option lets them ___.",
     "options": ["Cancel the IPO if subscription falls below a threshold", "Sell up to 15% more shares than originally planned if demand is strong", "Lock up insider shares for an extended period"],
     "correct": 1,
     "explanation": "The greenshoe (overallotment option) stabilizes post-IPO prices by giving underwriters a way to cover their short position when the stock trades above the offer price."},
    {"id": 18, "category": "Market mechanics", "format": "direct",
     "question": "NYSE differs structurally from NASDAQ primarily because:",
     "options": ["NYSE uses Designated Market Makers; NASDAQ uses competing dealers", "NASDAQ requires higher minimum listing standards than NYSE", "NYSE only lists US companies; NASDAQ lists international"],
     "correct": 0,
     "explanation": "NYSE has a single Designated Market Maker per stock providing continuous two-sided quotes; NASDAQ is a network of multiple competing market makers per security."},
    # ---- Corporate actions ----
    {"id": 3, "category": "Corporate actions", "format": "direct",
     "question": "After a 1-for-4 reverse stock split, you held 200 shares at £5 each (£1,000 total). Post-split your position is:",
     "options": ["50 shares at £20 each", "800 shares at £1.25 each", "200 shares at £20 each"],
     "correct": 0,
     "explanation": "Reverse splits consolidate share count while proportionally raising price-per-share; total position value is unchanged at the moment of the split."},
    {"id": 4, "category": "Corporate actions", "format": "cloze",
     "question": "A 'special dividend' differs from a regular dividend mainly because ___.",
     "options": ["It's paid in stock rather than cash", "It's a one-time distribution outside the normal quarterly schedule", "It's taxed at a higher rate than regular dividends"],
     "correct": 1,
     "explanation": "Special dividends typically come from one-time events (asset sale, accumulated cash) and don't signal a permanent increase in the recurring yield."},
    {"id": 19, "category": "Corporate actions", "format": "cloze",
     "question": "After a 3-for-1 forward stock split, your 100-share position at £60 (£6,000 cost basis) becomes ___.",
     "options": ["300 shares at £20 with cost basis £20/share", "100 shares at £180 with cost basis £60/share", "300 shares at £60 with cost basis £20/share"],
     "correct": 0,
     "explanation": "Forward splits multiply share count and divide price-per-share proportionally; total position value and total cost basis are unchanged, only per-share basis changes."},
    {"id": 20, "category": "Corporate actions", "format": "direct",
     "question": "When Company A spins off Subsidiary B as a separate public company, your cost basis is typically:",
     "options": ["Reallocated between A and B based on their relative fair market values", "Reset to zero on A and applied entirely to B", "Unchanged on A, with B's basis set to first-day closing price"],
     "correct": 0,
     "explanation": "Cost basis is split proportionally between the surviving entity and spinoff per the IRS-published allocation (often relative market caps on the distribution date)."},
    {"id": 21, "category": "Corporate actions", "format": "cloze",
     "question": "In an all-cash M&A deal at £50/share, your 100 shares of the target company are ___.",
     "options": ["Automatically converted to acquirer shares at the exchange ratio", "Cashed out at £50/share, typically triggering a taxable event", "Held in escrow until the deal closes 12 months later"],
     "correct": 1,
     "explanation": "All-cash deals are realization events; your basis is compared to cash received and any gain/loss is reportable in that tax year, regardless of whether you wanted to sell."},
    {"id": 22, "category": "Corporate actions", "format": "direct",
     "question": "A rights issue at a 20% discount to current market typically causes:",
     "options": ["Existing shareholders to receive new shares automatically as a stock dividend", "The stock to trade lower after issuance, even for non-participants", "The company's total equity to decrease by 20%"],
     "correct": 1,
     "explanation": "Rights issues dilute share count; non-participating shareholders see their stake shrink, and the post-issue 'theoretical ex-rights price' sits below the pre-issue price."},
    {"id": 23, "category": "Corporate actions", "format": "cloze",
     "question": "A company buying back 5% of its outstanding shares typically causes EPS to ___.",
     "options": ["Decrease by approximately 5%", "Increase by approximately 5% (assuming flat earnings)", "Remain unchanged, since net income is unaffected"],
     "correct": 1,
     "explanation": "Buybacks shrink the EPS denominator; with constant net income, EPS rises by about 1/(1-buyback%) - 1, roughly 5.3% for a 5% reduction."},
    {"id": 24, "category": "Corporate actions", "format": "direct",
     "question": "A DRIP (Dividend Reinvestment Plan) does what?",
     "options": ["Defers dividend taxes until shares are sold", "Automatically uses cash dividends to purchase additional shares", "Pays dividends in stock instead of cash for tax efficiency"],
     "correct": 1,
     "explanation": "DRIPs reinvest cash dividends into more shares (often fractional), compounding the holding; the dividend is still taxable in the year received."},
    {"id": 25, "category": "Corporate actions", "format": "cloze",
     "question": "A tender offer differs from open-market buybacks because the company ___.",
     "options": ["Offers a fixed price (often above market) to repurchase a specified number of shares", "Buys shares anonymously through a broker over many months", "Issues new shares at a discount to existing holders"],
     "correct": 0,
     "explanation": "Tender offers are time-bound public offers at a premium; shareholders choose whether to tender, and if oversubscribed the company prorates the purchase."},
    {"id": 26, "category": "Corporate actions", "format": "direct",
     "question": "The 'ex-dividend date' is the date on which:",
     "options": ["The dividend is paid to shareholders of record", "New buyers are NOT entitled to the upcoming dividend", "The company's board approves the dividend amount"],
     "correct": 1,
     "explanation": "You must own the stock BEFORE the ex-dividend date to receive the dividend; on the ex-date the stock typically opens lower by approximately the dividend amount."},
    # ---- Beyond equities ----
    {"id": 5, "category": "Beyond equities", "format": "direct",
     "question": "A bond with 7-year duration loses approximately how much of its market value if yields rise by 1%?",
     "options": ["1%", "7%", "14%"],
     "correct": 1,
     "explanation": "Duration measures price sensitivity: a 1% yield change moves a 7-year-duration bond by roughly 7% in the opposite direction, ignoring convexity."},
    {"id": 6, "category": "Beyond equities", "format": "cloze",
     "question": "A REIT must distribute at least ___ of its taxable income to shareholders annually to maintain its pass-through tax status.",
     "options": ["50%", "75%", "90%"],
     "correct": 2,
     "explanation": "The 90% distribution rule is why REITs typically offer higher dividend yields than common stocks but retain little internally for growth reinvestment."},
    {"id": 27, "category": "Beyond equities", "format": "cloze",
     "question": "A yield curve inversion (short-term yields above long-term) has historically preceded ___.",
     "options": ["Equity bull markets within 6 months", "Recessions within 12-24 months", "Currency devaluations of the home country"],
     "correct": 1,
     "explanation": "Most US recessions since 1955 have been preceded by yield curve inversions (typically 2y/10y or 3m/10y), though the lag varies and false signals do occur."},
    {"id": 28, "category": "Beyond equities", "format": "direct",
     "question": "A 'credit spread' on a corporate bond represents:",
     "options": ["The bid-ask spread on the bond", "The yield premium over a comparable-maturity government bond", "The difference between the bond's coupon and current yield"],
     "correct": 1,
     "explanation": "The credit spread compensates investors for default risk; spreads widen sharply during stress (2008, 2020) and narrow during calm conditions."},
    {"id": 29, "category": "Beyond equities", "format": "cloze",
     "question": "A corporate bond rated BB+ by S&P is classified as ___.",
     "options": ["Investment grade, top tier", "High yield / 'junk', just below investment grade", "Default imminent"],
     "correct": 1,
     "explanation": "Investment grade ends at BBB-/Baa3; BB+ is the highest non-investment-grade rating, signaling speculative credit quality and typically wider spreads."},
    {"id": 30, "category": "Beyond equities", "format": "direct",
     "question": "A key structural difference between ETFs and mutual funds is:",
     "options": ["ETFs trade intraday at market prices; mutual funds price once daily at NAV", "ETFs guarantee liquidity for redemptions; mutual funds don't", "ETFs are tax-free; mutual funds aren't"],
     "correct": 0,
     "explanation": "ETFs have continuous market pricing with bid-ask spreads; mutual fund orders all execute at the single NAV computed after market close."},
    {"id": 31, "category": "Beyond equities", "format": "cloze",
     "question": "An oil futures market in 'contango' means that ___.",
     "options": ["Spot prices are higher than futures prices", "Futures prices are higher than spot prices", "The market is closed due to regulatory action"],
     "correct": 1,
     "explanation": "Contango (futures > spot) is the normal state for storable commodities; it imposes a 'roll cost' on long-only futures-based ETFs as expiring contracts are replaced by more expensive ones."},
    {"id": 32, "category": "Beyond equities", "format": "direct",
     "question": "TIPS (Treasury Inflation-Protected Securities) protect against inflation by:",
     "options": ["Paying a higher fixed coupon than nominal Treasuries", "Adjusting the principal upward with the CPI", "Maturing earlier when inflation exceeds 2%"],
     "correct": 1,
     "explanation": "TIPS principal is reset twice yearly using CPI; coupon payments (a fixed % of adjusted principal) rise with inflation, preserving real purchasing power."},
    {"id": 33, "category": "Beyond equities", "format": "cloze",
     "question": "A 'callable' bond gives the issuer the right to ___.",
     "options": ["Demand additional collateral from the bondholder", "Redeem the bond before maturity at a specified price", "Convert the bond into common stock"],
     "correct": 1,
     "explanation": "Callable bonds compensate investors via higher yields; issuers typically call when rates fall (refinancing at lower rates), capping investor upside on the position."},
    {"id": 34, "category": "Beyond equities", "format": "direct",
     "question": "A money market fund that 'breaks the buck' has:",
     "options": ["Frozen redemptions to prevent a run on the fund", "Fallen below $1.00 NAV per share, signaling losses", "Doubled its dividend yield unexpectedly"],
     "correct": 1,
     "explanation": "Money market funds target stable $1 NAV; breaking the buck (rare - notably the Reserve Primary Fund in 2008) means losses on the underlying short-term debt holdings."},
    # ---- Derivatives ----
    {"id": 7, "category": "Derivatives", "format": "direct",
     "question": "You own 100 shares of a stock at £95 and sell one covered call at strike £100. Maximum profit on the combined position occurs when the stock at expiration is:",
     "options": ["Below £95 (any drop)", "Exactly £100", "£120 or higher"],
     "correct": 1,
     "explanation": "At £100, the call expires worthless (you keep the premium) AND you captured the full £5/share stock appreciation; above £100 your stock gain is capped at £100."},
    {"id": 8, "category": "Derivatives", "format": "cloze",
     "question": "Theta on an option position represents ___.",
     "options": ["Sensitivity to changes in the underlying stock's price", "The rate of value decay from time passing", "Sensitivity to changes in implied volatility"],
     "correct": 1,
     "explanation": "Theta is daily time decay - options lose extrinsic value as expiration approaches, so long-option holders 'pay theta' and short-option sellers 'collect theta'."},
    {"id": 35, "category": "Derivatives", "format": "cloze",
     "question": "Put-call parity says that for a given strike and expiration, a call's price relates to the put's price via ___.",
     "options": ["Call + Put = Stock", "Call - Put = Stock - PV(Strike)", "Call × Put = Stock × Strike"],
     "correct": 1,
     "explanation": "Put-call parity (C - P = S - Ke^(-rT)) lets you replicate one option using the other plus the underlying; arbitrageurs enforce it tightly in liquid markets."},
    {"id": 36, "category": "Derivatives", "format": "direct",
     "question": "A delta of 0.6 on a call option means:",
     "options": ["The option has a 60% chance of expiring in-the-money", "The option price moves approximately £0.60 for every £1 move in the underlying", "The option costs £0.60 per share"],
     "correct": 1,
     "explanation": "Delta measures price sensitivity to the underlying; deep in-the-money calls approach delta=1, at-the-money calls cluster near 0.5, and deep OTM calls approach 0."},
    {"id": 37, "category": "Derivatives", "format": "cloze",
     "question": "Gamma measures how much ___ changes as the underlying stock moves.",
     "options": ["Time decay (theta)", "Delta", "Implied volatility"],
     "correct": 1,
     "explanation": "Gamma is the 'delta of delta'; it's highest for at-the-money options near expiration, meaning option exposure changes rapidly as the underlying moves around the strike."},
    {"id": 38, "category": "Derivatives", "format": "direct",
     "question": "Rising implied volatility on a stock typically causes:",
     "options": ["Both call and put prices to rise simultaneously", "Calls to rise and puts to fall", "Options to become harder to exercise"],
     "correct": 0,
     "explanation": "Implied volatility reflects expected magnitude of future moves; higher IV raises the value of both upside (calls) and downside (puts) optionality."},
    {"id": 39, "category": "Derivatives", "format": "cloze",
     "question": "The key difference between futures and forwards is that futures ___.",
     "options": ["Are traded on exchanges with daily mark-to-market settlement", "Can never result in physical delivery of the underlying", "Are only available to institutional investors"],
     "correct": 0,
     "explanation": "Futures are standardized exchange-traded contracts with daily settlement of gains/losses; forwards are bilateral OTC contracts with cash flows typically only at maturity."},
    {"id": 40, "category": "Derivatives", "format": "direct",
     "question": "A long straddle (buy call + buy put at same strike) is profitable when:",
     "options": ["The stock stays within a narrow range around the strike", "The stock moves significantly in either direction, beyond the combined premium", "Implied volatility drops sharply after purchase"],
     "correct": 1,
     "explanation": "Long straddles bet on big moves regardless of direction; the trade pays off when the stock moves enough to exceed the cost of both options combined."},
    {"id": 41, "category": "Derivatives", "format": "cloze",
     "question": "Selling a cash-secured put on a stock at strike £50 obligates you to ___.",
     "options": ["Buy 100 shares at £50 if assigned", "Sell 100 shares at £50 if assigned", "Pay the buyer £50 in cash immediately"],
     "correct": 0,
     "explanation": "Cash-secured puts require setting aside £5,000 (100 × £50) at trade time; if the stock falls below £50 at expiry, you're obligated to buy at the strike."},
    {"id": 42, "category": "Derivatives", "format": "direct",
     "question": "The 'intrinsic value' of a call option at strike £50 when the stock is £55 is:",
     "options": ["£0 (intrinsic value is always zero for OTM options)", "£5 (max(stock - strike, 0))", "£55 (the current stock price)"],
     "correct": 1,
     "explanation": "Intrinsic value = max(S - K, 0) for calls; the rest of an option's price (extrinsic value) reflects time, volatility, and the other Greeks."},
    # ---- History & regs ----
    {"id": 9, "category": "History & regs", "format": "direct",
     "question": "The 1933 Glass-Steagall Act primarily:",
     "options": ["Created the SEC to regulate stock exchanges", "Separated commercial banking from investment banking", "Required public companies to file annual 10-K reports"],
     "correct": 1,
     "explanation": "Glass-Steagall walled off deposit-taking banks from securities underwriting after the 1929 crash; it was substantially repealed by Gramm-Leach-Bliley in 1999."},
    {"id": 10, "category": "History & regs", "format": "cloze",
     "question": "US exchange 'Level 1' circuit breakers halt all trading when the S&P 500 drops ___ from the previous close.",
     "options": ["5%", "7%", "10%"],
     "correct": 1,
     "explanation": "Level 1 (7%) triggers a 15-minute pause; Levels 2 (13%) and 3 (20%) add longer halts, all designed to slow panic-selling cascades during volatility spikes."},
    {"id": 43, "category": "History & regs", "format": "cloze",
     "question": "Black Monday (October 19, 1987) saw the Dow Jones Industrial Average drop ___ in a single session.",
     "options": ["Approximately 10%", "Approximately 22%", "Approximately 35%"],
     "correct": 1,
     "explanation": "The 22.6% single-day drop remains the largest in DJIA history; portfolio insurance and program trading accelerated the cascade, prompting later introduction of circuit breakers."},
    {"id": 44, "category": "History & regs", "format": "direct",
     "question": "The 2008 Global Financial Crisis was triggered most directly by:",
     "options": ["A sovereign debt default by a major European country", "The collapse of subprime mortgage-backed securities and Lehman Brothers' bankruptcy", "A sudden Fed rate hike to 6%"],
     "correct": 1,
     "explanation": "The MBS collapse exposed leveraged positions across the financial system; Lehman's September 2008 failure crystallized counterparty fears and froze interbank lending."},
    {"id": 45, "category": "History & regs", "format": "cloze",
     "question": "The Dodd-Frank Act (2010) was primarily aimed at ___.",
     "options": ["Reducing tax rates on capital gains", "Increasing regulation of financial institutions and creating the CFPB", "Privatizing Fannie Mae and Freddie Mac"],
     "correct": 1,
     "explanation": "Dodd-Frank introduced the Volcker Rule (limiting proprietary trading by banks), stress tests for large institutions, and the Consumer Financial Protection Bureau."},
    {"id": 46, "category": "History & regs", "format": "direct",
     "question": "MiFID II (EU regulation, 2018) primarily targeted:",
     "options": ["Transparency in trading and unbundling of research from execution costs", "A ban on short-selling EU-listed equities", "Harmonization of dividend tax rates across member states"],
     "correct": 0,
     "explanation": "MiFID II forced firms to separately price research and execution, reducing implicit subsidies and increasing pre/post-trade transparency across asset classes."},
    {"id": 47, "category": "History & regs", "format": "cloze",
     "question": "The SEC's primary mission is to ___.",
     "options": ["Set interest rates and conduct monetary policy", "Protect investors, maintain fair markets, and facilitate capital formation", "Regulate commercial banking activities"],
     "correct": 1,
     "explanation": "The SEC enforces securities laws (disclosure, anti-fraud, market structure); monetary policy is the Federal Reserve; banking regulation is OCC/FDIC."},
    {"id": 48, "category": "History & regs", "format": "direct",
     "question": "The UK's Financial Conduct Authority (FCA) regulates:",
     "options": ["Only retail banking deposits", "Conduct of financial services firms and UK securities markets", "Energy and utility pricing"],
     "correct": 1,
     "explanation": "The FCA supervises about 50,000 financial firms; prudential regulation of large banks/insurers sits with the Prudential Regulation Authority (PRA), part of the Bank of England."},
    {"id": 49, "category": "History & regs", "format": "cloze",
     "question": "The 1929 stock market crash was significantly amplified by ___.",
     "options": ["Widespread use of high margin (leverage) by retail investors", "A sudden collapse in gold prices", "Federal Reserve emergency liquidity withdrawal"],
     "correct": 0,
     "explanation": "Investors routinely bought stocks with 10% down and 90% margin loans; when prices fell, margin calls forced selling, which dropped prices further, triggering more calls."},
    {"id": 50, "category": "History & regs", "format": "direct",
     "question": "The Sarbanes-Oxley Act (2002) was enacted primarily in response to:",
     "options": ["The dot-com bubble's collapse", "Major accounting fraud at Enron and WorldCom", "The 9/11 terrorist attacks' impact on markets"],
     "correct": 1,
     "explanation": "SOX imposed strict accounting controls, CEO/CFO certification of financial statements, and criminal penalties for fraud; it also created the PCAOB to oversee auditors."},

    # ===== v2.4: entry-level + hard tiers (5 entry + 5 hard per category) =====
    # ---- Market mechanics: entry ----
    {"id": 51, "category": "Market mechanics", "format": "cloze", "difficulty": "entry",
     "question": "A stock's 'bid' price is the highest price ___.",
     "options": ["a buyer is currently willing to pay", "a seller is asking to receive", "the stock last traded at"],
     "correct": 0,
     "explanation": "The bid is the best price buyers will pay and the ask is the best price sellers want; the gap between them is the spread."},
    {"id": 52, "category": "Market mechanics", "format": "direct", "difficulty": "entry",
     "question": "A 'market order' to buy a stock tells your broker to:",
     "options": ["Buy only if the price first falls to a set level", "Buy immediately at the best available current price", "Buy at the day's official closing price"],
     "correct": 1,
     "explanation": "Market orders prioritise immediate execution over price, filling at whatever the best current offer is."},
    {"id": 53, "category": "Market mechanics", "format": "cloze", "difficulty": "entry",
     "question": "After its IPO, a company's shares trade between investors in the ___ market.",
     "options": ["primary", "forward", "secondary"],
     "correct": 2,
     "explanation": "The IPO is the primary market where the company raises cash; all later investor-to-investor trading happens in the secondary market."},
    {"id": 54, "category": "Market mechanics", "format": "direct", "difficulty": "entry",
     "question": "A stock's daily trading 'volume' measures:",
     "options": ["The number of shares traded that day", "The total market value of the company", "The number of people who own the stock"],
     "correct": 0,
     "explanation": "Volume counts shares traded in the session; higher volume usually means tighter spreads and easier entry and exit."},
    {"id": 55, "category": "Market mechanics", "format": "cloze", "difficulty": "entry",
     "question": "A 'ticker symbol' such as AAPL is ___.",
     "options": ["the company's current stock price", "a measure of how volatile it is", "the unique short code identifying a listed security"],
     "correct": 2,
     "explanation": "Tickers are exchange-assigned shorthand so orders route to the correct security."},
    # ---- Market mechanics: hard ----
    {"id": 56, "category": "Market mechanics", "format": "direct", "difficulty": "hard",
     "question": "'Payment for order flow' (PFOF) is:",
     "options": ["A fee retail brokers pay an exchange to list orders", "Market makers paying brokers to route their clients' orders", "A government levy on high-frequency trades"],
     "correct": 1,
     "explanation": "Wholesalers pay brokers for their retail order flow and profit from the spread, which is how many brokers fund zero-commission trading."},
    {"id": 57, "category": "Market mechanics", "format": "cloze", "difficulty": "hard",
     "question": "Under US Reg NMS, an order must generally execute at the ___.",
     "options": ["National Best Bid and Offer (NBBO)", "exchange with the highest daily volume", "investor's designated home exchange"],
     "correct": 0,
     "explanation": "The order-protection rule makes trades fill at the best displayed price across all exchanges (the NBBO), preventing trade-throughs."},
    {"id": 58, "category": "Market mechanics", "format": "direct", "difficulty": "hard",
     "question": "A 'market-on-close' (MOC) order is designed to:",
     "options": ["Cancel any unfilled orders at the close", "Execute in the official closing auction", "Trade only in the after-hours session"],
     "correct": 1,
     "explanation": "MOC orders pool into the closing auction, which sets one price on heavy volume and is favoured by index funds tracking the close."},
    {"id": 59, "category": "Market mechanics", "format": "cloze", "difficulty": "hard",
     "question": "A 'locked market' occurs when the bid ___ the ask.",
     "options": ["equals", "sits far below", "is exactly double"],
     "correct": 0,
     "explanation": "A locked market has bid equal to ask (crossed means bid above ask); both are abnormal and discouraged because they signal routing or fee quirks."},
    {"id": 60, "category": "Market mechanics", "format": "direct", "difficulty": "hard",
     "question": "Firms pay for 'co-location' (servers inside the exchange's data centre) mainly to:",
     "options": ["Meet regulatory data-storage rules", "Cut their electricity costs", "Minimise latency for speed-sensitive strategies"],
     "correct": 2,
     "explanation": "Shaving microseconds off the round-trip matters for market-making and arbitrage, so firms pay to sit beside the exchange's matching engine."},
    # ---- Corporate actions: entry ----
    {"id": 61, "category": "Corporate actions", "format": "cloze", "difficulty": "entry",
     "question": "A cash dividend is ___.",
     "options": ["a share of profits paid out to shareholders", "a loan the company takes from investors", "a discount on buying additional shares"],
     "correct": 0,
     "explanation": "Dividends hand a slice of company profits to shareholders, usually quarterly, though not every company pays one."},
    {"id": 62, "category": "Corporate actions", "format": "direct", "difficulty": "entry",
     "question": "After a 2-for-1 stock split, a share that traded at £100 will trade at roughly:",
     "options": ["£200 with half as many shares", "£50 with twice as many shares", "£100 with twice as many shares"],
     "correct": 1,
     "explanation": "A split multiplies the share count and divides the price proportionally, so the total value of your holding is unchanged."},
    {"id": 63, "category": "Corporate actions", "format": "cloze", "difficulty": "entry",
     "question": "An IPO (initial public offering) is when a company ___.",
     "options": ["sells shares to the public for the first time", "buys back its own shares", "merges with a rival"],
     "correct": 0,
     "explanation": "An IPO takes a company from private to publicly traded, raising capital and giving early backers a way to cash out."},
    {"id": 64, "category": "Corporate actions", "format": "direct", "difficulty": "entry",
     "question": "To receive a declared dividend you must own the shares before the:",
     "options": ["Payment date", "Ex-dividend date", "Announcement date"],
     "correct": 1,
     "explanation": "Buy on or after the ex-dividend date and the seller keeps the payout; the price typically drops by the dividend on that date."},
    {"id": 65, "category": "Corporate actions", "format": "cloze", "difficulty": "entry",
     "question": "A share buyback is when a company ___.",
     "options": ["issues new shares to raise cash", "splits its existing stock", "buys its own shares back from the market"],
     "correct": 2,
     "explanation": "Buybacks return cash by shrinking the share count, which mechanically lifts earnings per share."},
    # ---- Corporate actions: hard ----
    {"id": 66, "category": "Corporate actions", "format": "direct", "difficulty": "hard",
     "question": "After a tax-free spin-off, your original cost basis is:",
     "options": ["Entirely assigned to the new spun-off shares", "Allocated between parent and spin-off by relative market value", "Reset to the spin-off day's closing price"],
     "correct": 1,
     "explanation": "Tax rules split your original basis across the parent and spun-off shares in proportion to their market values just after the split."},
    {"id": 67, "category": "Corporate actions", "format": "cloze", "difficulty": "hard",
     "question": "In a rights issue, the theoretical ex-rights price (TERP) is ___.",
     "options": ["the weighted average of the old shares and the discounted new shares", "always exactly the subscription price", "the price the day before the rights were announced"],
     "correct": 0,
     "explanation": "TERP blends the old share price with the cheaper new shares, and holders who don't take up their rights are diluted toward that level."},
    {"id": 68, "category": "Corporate actions", "format": "direct", "difficulty": "hard",
     "question": "When a company pays a large 'special' dividend, listed option strike prices are usually:",
     "options": ["Left unchanged", "Adjusted down by the dividend amount", "Doubled"],
     "correct": 1,
     "explanation": "The clearing house adjusts strikes for special (non-ordinary) dividends so option holders aren't wiped out by the price drop; ordinary dividends are not adjusted."},
    {"id": 69, "category": "Corporate actions", "format": "cloze", "difficulty": "hard",
     "question": "A Dutch-auction tender offer buys back shares at ___.",
     "options": ["the lowest price that secures the desired number of shares", "a fixed premium fixed in advance", "the simple average of all submitted bids"],
     "correct": 0,
     "explanation": "Holders name prices within a range and the company pays the single lowest price that buys the shares it wants, to everyone who bid at or below it."},
    {"id": 70, "category": "Corporate actions", "format": "direct", "difficulty": "hard",
     "question": "A reverse stock split is most often used to:",
     "options": ["Return surplus cash to shareholders", "Lift the share price to meet a listing minimum", "Increase the number of shares outstanding"],
     "correct": 1,
     "explanation": "Consolidating shares (e.g. 1-for-10) raises the quoted price to avoid delisting, without changing the company's underlying value."},
    # ---- Beyond equities: entry ----
    {"id": 71, "category": "Beyond equities", "format": "cloze", "difficulty": "entry",
     "question": "A bond's 'coupon' is ___.",
     "options": ["the periodic interest it pays the holder", "the price you pay to buy it", "the date it matures"],
     "correct": 0,
     "explanation": "The coupon is the fixed interest a bond pays, usually semi-annually, until it matures and repays the principal."},
    {"id": 72, "category": "Beyond equities", "format": "direct", "difficulty": "entry",
     "question": "A REIT (real estate investment trust) lets investors:",
     "options": ["Own physical property directly and tax-free", "Invest in income-producing real estate via a tradable share", "Borrow cheaply against their home"],
     "correct": 1,
     "explanation": "REITs hold portfolios of property and must pay out most of their income as dividends, giving stock-like access to real estate."},
    {"id": 73, "category": "Beyond equities", "format": "cloze", "difficulty": "entry",
     "question": "An ETF (exchange-traded fund) is ___.",
     "options": ["a single government bond", "a type of savings account", "a basket of securities that trades like one stock"],
     "correct": 2,
     "explanation": "ETFs bundle many holdings (often an index) into one ticker that trades intraday, typically at low cost."},
    {"id": 74, "category": "Beyond equities", "format": "direct", "difficulty": "entry",
     "question": "Gold is called a 'safe-haven' asset because investors tend to buy it:",
     "options": ["When equity markets are booming", "During market stress or high inflation", "Only when interest rates are rising"],
     "correct": 1,
     "explanation": "Gold carries no credit risk and has historically held value in crises, so demand often rises when confidence in other assets falls."},
    {"id": 75, "category": "Beyond equities", "format": "cloze", "difficulty": "entry",
     "question": "A government bond is generally ___ than a corporate bond of the same maturity.",
     "options": ["lower risk", "higher risk", "far more volatile"],
     "correct": 0,
     "explanation": "Sovereigns borrowing in their own currency rarely default, so government bonds usually yield less than riskier corporate debt."},
    # ---- Beyond equities: hard ----
    {"id": 76, "category": "Beyond equities", "format": "direct", "difficulty": "hard",
     "question": "A bond with higher 'duration' will:",
     "options": ["Pay a higher coupon", "Fall more in price when interest rates rise", "Mature sooner"],
     "correct": 1,
     "explanation": "Duration measures price sensitivity to rates; a bond with seven-year duration loses roughly 7% if yields rise one percentage point."},
    {"id": 77, "category": "Beyond equities", "format": "cloze", "difficulty": "hard",
     "question": "A futures market is in 'contango' when ___.",
     "options": ["futures prices sit above the spot price", "the spot price sits above futures", "storage is free"],
     "correct": 0,
     "explanation": "Contango (futures above spot) reflects storage and carrying costs, so continually rolling long futures bleeds value over time."},
    {"id": 78, "category": "Beyond equities", "format": "direct", "difficulty": "hard",
     "question": "REIT investors track 'FFO' (funds from operations) instead of net income because it:",
     "options": ["Strips out rental revenue", "Adds back property depreciation", "Ignores all interest expense"],
     "correct": 1,
     "explanation": "Property depreciation is a big non-cash charge that understates a REIT's cash earnings, so FFO adds it back to net income."},
    {"id": 79, "category": "Beyond equities", "format": "cloze", "difficulty": "hard",
     "question": "An 'inverted yield curve' (short-term yields above long-term) has historically ___.",
     "options": ["preceded many US recessions", "reliably signalled strong growth ahead", "meant nothing for the economy"],
     "correct": 0,
     "explanation": "Inversion implies markets expect rate cuts into a slowdown; the 10-year-minus-2-year spread is a closely watched recession signal."},
    {"id": 80, "category": "Beyond equities", "format": "direct", "difficulty": "hard",
     "question": "'Convexity' in bonds describes:",
     "options": ["The curvature in the price/yield relationship that duration alone misses", "A bond's credit rating tier", "How often the bond pays coupons"],
     "correct": 0,
     "explanation": "Duration is only a straight-line estimate; convexity captures that prices rise more when yields fall than they drop when yields rise."},
    # ---- Derivatives: entry ----
    {"id": 81, "category": "Derivatives", "format": "cloze", "difficulty": "entry",
     "question": "A call option gives the holder the right to ___ the underlying at the strike price.",
     "options": ["buy", "sell", "short"],
     "correct": 0,
     "explanation": "A call is the right, not the obligation, to buy at the strike, so you exercise it when the stock is above that price."},
    {"id": 82, "category": "Derivatives", "format": "direct", "difficulty": "entry",
     "question": "A put option gives the holder the right to:",
     "options": ["Buy the stock at the strike price", "Sell the stock at the strike price", "Collect the stock's dividend"],
     "correct": 1,
     "explanation": "A put is the right to sell at the strike, so it gains value as the underlying falls and can act as portfolio insurance."},
    {"id": 83, "category": "Derivatives", "format": "cloze", "difficulty": "entry",
     "question": "The 'strike price' of an option is ___.",
     "options": ["the premium paid for the option", "the underlying's current market price", "the price at which the option can be exercised"],
     "correct": 2,
     "explanation": "The strike is the fixed buy or sell price written into the contract, and its distance from the spot drives the option's value."},
    {"id": 84, "category": "Derivatives", "format": "direct", "difficulty": "entry",
     "question": "The 'premium' of an option is:",
     "options": ["The profit locked in at expiration", "The price paid to buy the contract", "The strike minus the stock price"],
     "correct": 1,
     "explanation": "The premium is the upfront price of the contract, made up of intrinsic value plus time value."},
    {"id": 85, "category": "Derivatives", "format": "cloze", "difficulty": "entry",
     "question": "One standard US equity option contract represents ___ shares.",
     "options": ["10", "100", "1,000"],
     "correct": 1,
     "explanation": "One standard contract controls 100 shares, so a $2 premium costs $200 plus fees."},
    # ---- Derivatives: hard ----
    {"id": 86, "category": "Derivatives", "format": "direct", "difficulty": "hard",
     "question": "An option with a 'delta' of 0.5 should move about:",
     "options": ["50 cents for every $1 move in the stock", "Half a percent in value each day", "50% of its value by expiration"],
     "correct": 0,
     "explanation": "Delta is how much the option price moves per $1 move in the stock; around 0.5 is typical for an at-the-money option."},
    {"id": 87, "category": "Derivatives", "format": "cloze", "difficulty": "hard",
     "question": "'Theta' measures an option's ___.",
     "options": ["sensitivity to volatility", "sensitivity to interest rates", "loss of value as time passes"],
     "correct": 2,
     "explanation": "Theta is time decay: all else equal an option loses a little value each day, and the bleed accelerates near expiry."},
    {"id": 88, "category": "Derivatives", "format": "direct", "difficulty": "hard",
     "question": "Put-call parity links a call and put of the same strike and expiry via:",
     "options": ["A requirement that the call always cost more than the put", "A fixed relationship involving the stock price and the discounted strike", "Forcing both premiums to be equal"],
     "correct": 1,
     "explanation": "Call minus put equals stock minus the present value of the strike; sizeable violations open up riskless arbitrage."},
    {"id": 89, "category": "Derivatives", "format": "cloze", "difficulty": "hard",
     "question": "'IV crush' is when ___ falls sharply right after an event like earnings.",
     "options": ["implied volatility", "the underlying's share price", "total open interest"],
     "correct": 0,
     "explanation": "Implied volatility inflates premiums ahead of a known event and collapses once it passes, which can hurt option buyers even when they pick the direction."},
    {"id": 90, "category": "Derivatives", "format": "direct", "difficulty": "hard",
     "question": "The maximum profit on a long call (debit) vertical spread is:",
     "options": ["Unlimited", "The width between strikes minus the net premium paid", "The premium you received"],
     "correct": 1,
     "explanation": "Buying a lower-strike call and selling a higher one caps the upside at the strike width minus the net premium paid."},
    # ---- History & regs: entry ----
    {"id": 91, "category": "History & regs", "format": "cloze", "difficulty": "entry",
     "question": "The S&P 500 is ___.",
     "options": ["an index of 500 large US companies", "a single large technology stock", "a US government bond"],
     "correct": 0,
     "explanation": "It's a market-cap-weighted index of 500 large US companies, the standard benchmark for US large-cap performance."},
    {"id": 92, "category": "History & regs", "format": "direct", "difficulty": "entry",
     "question": "The main job of the US Securities and Exchange Commission (SEC) is to:",
     "options": ["Set the country's interest rates", "Regulate securities markets and protect investors", "Print the currency"],
     "correct": 1,
     "explanation": "The SEC enforces disclosure and anti-fraud rules in securities markets; monetary policy is the Federal Reserve's job."},
    {"id": 93, "category": "History & regs", "format": "cloze", "difficulty": "entry",
     "question": "A 'bull market' is a period of ___ prices.",
     "options": ["generally falling", "broadly flat", "generally rising"],
     "correct": 2,
     "explanation": "A bull market is a sustained rise; a bear market is a sustained fall (commonly 20% or more) — the terms describe direction and sentiment."},
    {"id": 94, "category": "History & regs", "format": "direct", "difficulty": "entry",
     "question": "In the US, FDIC insurance protects:",
     "options": ["Stock investments against market losses", "Bank deposits up to a set limit per depositor", "Corporate bonds against default"],
     "correct": 1,
     "explanation": "The FDIC insures bank deposits (currently $250,000 per depositor, per bank) but does not cover investment losses."},
    {"id": 95, "category": "History & regs", "format": "cloze", "difficulty": "entry",
     "question": "The Federal Reserve influences the economy mainly by ___.",
     "options": ["setting interest-rate policy", "approving company IPOs", "auditing public companies' accounts"],
     "correct": 0,
     "explanation": "The Fed sets the policy interest rate and steers the money supply to pursue stable prices and maximum employment."},
    # ---- History & regs: hard ----
    {"id": 96, "category": "History & regs", "format": "direct", "difficulty": "hard",
     "question": "The Volcker Rule (part of Dodd-Frank) primarily restricts banks from:",
     "options": ["Paying dividends to shareholders", "Proprietary trading with their own capital", "Offering basic checking accounts"],
     "correct": 1,
     "explanation": "The rule bars deposit-taking banks from speculative proprietary trading to limit risk-taking with insured funds."},
    {"id": 97, "category": "History & regs", "format": "cloze", "difficulty": "hard",
     "question": "Basel III is an international framework that raised banks' ___ requirements.",
     "options": ["capital and liquidity", "advertising", "dividend-payout"],
     "correct": 0,
     "explanation": "After 2008, Basel III forced banks to hold more high-quality capital and bigger liquidity buffers to absorb shocks."},
    {"id": 98, "category": "History & regs", "format": "direct", "difficulty": "hard",
     "question": "The May 2010 'Flash Crash' was notable because the market:",
     "options": ["Closed for a week", "Plunged about 9% and largely rebounded within minutes", "Was triggered by a major bank failure"],
     "correct": 1,
     "explanation": "Automated selling cascaded into a near-1,000-point Dow drop and a rapid rebound, prompting today's single-stock circuit breakers."},
    {"id": 99, "category": "History & regs", "format": "cloze", "difficulty": "hard",
     "question": "Long-Term Capital Management collapsed in 1998 mainly due to ___.",
     "options": ["excessive leverage on convergence trades", "a large accounting fraud", "an insider-trading scandal"],
     "correct": 0,
     "explanation": "LTCM's enormous leverage turned small, correlated losses after Russia's default into a systemic threat, forcing a Fed-organised rescue."},
    {"id": 100, "category": "History & regs", "format": "direct", "difficulty": "hard",
     "question": "The Gramm-Leach-Bliley Act (1999) is significant because it:",
     "options": ["Created the SEC", "Repealed much of Glass-Steagall, letting commercial and investment banking recombine", "Introduced market-wide circuit breakers"],
     "correct": 1,
     "explanation": "It tore down the Depression-era wall between commercial and investment banking, reshaping the modern financial-services industry."},
]
assert len(QUIZ_POOL) == 100, f"QUIZ_POOL has {len(QUIZ_POOL)} entries (expected 100)"

# Universe - large-cap reference list for the industry outlook section.
# Refreshed monthly (file-mtime TTL); daily builds reuse cached results.
UNIVERSE_CSV = ROOT / "universe.csv"
UNIVERSE_CACHE = ROOT / "data" / "universe_outlook_cache.parquet"
UNIVERSE_TTL_DAYS = 30

# v2.3 Market expectations - prediction-market sentiment (Kalshi + Polymarket).
PREDICTIONS_CSV = ROOT / "predictions.csv"
PREDICTIONS_CACHE = ROOT / "data" / "predictions_cache.parquet"
PRIOR_PREDICTIONS_CACHE = ROOT / "data" / "prior_predictions_cache.parquet"
BIGBRAIN_LOG_CSV = ROOT / "data" / "bigbrain_log.csv"   # v2.3 Big Brain flag history
KALSHI_API = "https://api.elections.kalshi.com/trade-api/v2"
POLYMARKET_API = "https://gamma-api.polymarket.com"
PRED_VOLUME_FLOOR = 1000.0   # legacy single floor (fallback for unknown sources)
# M1: per-source liquidity floors — the two sources' volumes are NOT commensurable
# (Kalshi reports contracts traded; Polymarket reports cumulative USD), so a single
# floor filters one far more aggressively than the other. Tune each in its own unit.
PRED_VOLUME_FLOORS = {
    "kalshi": 1000.0,       # contracts traded
    "polymarket": 5000.0,   # cumulative USD volume
}
PRED_MAX_ROWS = 20           # v2.5 #3: deepen the pool; render shows a window
PRED_WINDOW = 5              # v2.5 #3: themes shown at once; "Reshuffle" cycles
PRED_HORIZON_DAYS = 150      # v3.0 #6: only show markets resolving within ~5 months
                             # (sits in the 123d/186d gap: keeps near-term macro,
                             #  drops the year-end geopolitical + long-horizon cluster)
BB_MACRO_DELTA_PP = 8.0      # min |delta| (pp) for the Big Brain macro callout

# v2.6 Value screen — quality+value names trading near their 52-week low.
# All thresholds are tunable. Filter #1 (near-low) is a required gate; #2-#6 are
# scored; a name needs VALUE_MIN_PASS of 6 to appear.
VALUE_NEAR_LOW_PCT = 10.0    # gate: within this % of the 52-week range bottom
VALUE_MIN_ROE      = 0.10    # #4 profitability (ROE; ROIC proxy)
VALUE_MAX_DE       = 1.5     # #6 balance sheet (debt/equity below this)
VALUE_MIN_PASS     = 6       # need >= this many of the 6 filters (strict all-6)
VALUE_MAX_ROWS     = 20      # cap; rendered in pages of VALUE_PAGE
VALUE_PAGE         = 10      # rows shown per page (arrows flip to the next set)
VALUE_MIN_SECTOR_N = 3       # #2 sector-median P/E needs >= this many priced peers
# v3.0 #4/fix: watchlist pages by how many cards fill the row (measured live in
# JS), so a page is always gap-free. CSS forces these column counts per breakpoint.
WATCH_COLS_DESKTOP = 6       # cards per row on desktop
WATCH_COLS_MOBILE  = 3       # cards per row on mobile; also the "needs paging" floor
AUTO_WATCH_MAX     = None    # v3.3: no cap -- ALL Value+BB two-signal names auto-add (was 4)

# How many candidates the analyst panel shows in total (the grid scrolls
# internally past ~6 visible). Safety cap for very large closed-position lists.
ANALYST_TOP_N = 50

DEFAULT_BASELINE = pd.Timestamp("2024-10-21")
START_DATE = "2024-10-14"
BENCHMARK = "SPY"
BENCHMARK_CCY = "USD"            # native currency of the benchmark
BENCHMARK2 = "QQQ"               # v3.0 #3: Nasdaq-100 ETF, optional hero overlay
BENCHMARK2_CCY = "USD"           # native currency of the overlay (FX-clean, like SPY)
BASE_CCY = "GBP"                 # all displayed values normalize to this
BASE_SYMBOL = "£"
CCY_SYMBOLS = {"GBP": "£", "USD": "$", "EUR": "€", "JPY": "¥", "CHF": "CHF "}
# Pence/cent variants reported by yfinance are normalized by dividing by 100:
PENCE_CODES = {"GBp": "GBP", "GBX": "GBP", "ZAc": "ZAR", "ILA": "ILS"}
FX_CACHE = ROOT / "data" / "fx_cache.parquet"

# Free RSS feeds polled at build time for the news panel. Order matters only
# for the tie-break when two feeds publish the same headline at the same second.
NEWS_FEEDS = [
    ("Yahoo Finance", "https://feeds.finance.yahoo.com/rss/2.0/headline?s=%5EGSPC&region=US&lang=en-US"),
    ("CNBC Business", "https://www.cnbc.com/id/10001147/device/rss/rss.html"),
    ("CNBC Economy",  "https://www.cnbc.com/id/20910258/device/rss/rss.html"),
    ("MarketWatch",   "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
]
NEWS_MAX_ITEMS = 12
NEWS_MAX_PER_SOURCE = 4    # so one busy feed cannot fill the whole panel
NEWS_STALE_DAYS = 14       # a feed whose newest item is older than this is dead

# URL of the deployed Cloudflare Worker (see worker/README.md for how to
# deploy). Empty string disables live refresh — the page then shows only the
# build-time fetch (which is fine but caps at the workflow's cron cadence).
# After deploying, paste the URL here including the /news path, e.g.:
#   NEWS_WORKER_URL = "https://stocks-dashboard-news.example.workers.dev/news"
NEWS_WORKER_URL = "https://stocks-dashboard-news.newpov.workers.dev/news"

# --- v2.9.7-lite (v3.5): static assets ---------------------------------------
# The page's CSS and (bulk of the) JS live as real files in assets/ so an
# editor/linter can check them; they are read back and INLINED at build time,
# so demo.html stays self-contained and docs/index.html structure is unchanged.
_ASSET_DIR = Path(__file__).parent / "assets"


FONT_ASSET_DIR = Path(__file__).parent / "assets" / "fonts"


def _font_face_css(demo_mode: bool) -> str:
    """v3.12 self-hosted fonts: the @font-face rules with their URL base filled
    in. The live page (docs/index.html) loads docs/fonts/; the standalone
    demo.html sits at the repo root, so it points at docs/fonts/ too."""
    base = "docs/fonts" if demo_mode else "fonts"
    return _read_asset("fonts/fonts.css").replace("__FONT_BASE__", base)


def _publish_fonts(docs_dir: Path) -> int:
    """Copy the font files + OFL licences next to the published page (only
    files that changed). Returns how many were written. Never raises."""
    n = 0
    try:
        dest = docs_dir / "fonts"
        dest.mkdir(parents=True, exist_ok=True)
        for src in sorted(FONT_ASSET_DIR.glob("*")):
            if src.suffix not in (".woff2", ".txt"):
                continue
            tgt = dest / src.name
            data = src.read_bytes()
            if not tgt.exists() or tgt.read_bytes() != data:
                tgt.write_bytes(data)
                n += 1
    except Exception as e:
        print(f"WARN couldn't publish fonts: {e}", file=sys.stderr)
    return n


def _read_asset(name: str) -> str:
    """Read a static asset for build-time inlining. encoding= is mandatory:
    Path.read_text() defaults to the locale codec on Windows (cp1252), which
    cannot decode the arrow/Delta glyphs in the UI strings (v3.0 lesson)."""
    return (_ASSET_DIR / name).read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# Data layer
# --------------------------------------------------------------------------
# v2.4: broker-agnostic column aliases so a forker can drop in most brokers'
# CSV exports with little/no editing. The canonical schema is still
# ticker,date,action[,shares]; these just map common header variants onto it.
_TXN_COL_ALIASES = {
    "ticker": ["ticker", "symbol", "instrument", "stock", "security"],
    "date":   ["date", "time", "trade date", "executed at", "datetime", "settled"],
    "action": ["action", "type", "side", "transaction type", "activity", "buy/sell"],
    "shares": ["shares", "quantity", "qty", "no. of shares", "no of shares", "units", "amount"],
}


def _normalize_txn_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Rename whatever header variants are present to the canonical names."""
    lower = {str(c).lower().strip(): c for c in df.columns}
    rename = {}
    for canon, aliases in _TXN_COL_ALIASES.items():
        for a in aliases:
            if a in lower and lower[a] not in rename:
                rename[lower[a]] = canon
                break
    return df.rename(columns=rename)


def _normalize_action(v) -> str:
    """Map free-text action values onto BUY / SELL (or '' to drop). Handles
    bare single-letter broker codes ("B"/"S") as well as phrases."""
    s = str(v).strip().lower()
    if s in ("b", "buy") or any(k in s for k in ("buy", "bought", "purchase")):
        return "BUY"
    if s in ("s", "sell") or any(k in s for k in ("sell", "sold", "sale", "disposal")):
        return "SELL"
    return ""


def load_transactions(path: Path = TRANSACTIONS_CSV) -> pd.DataFrame:
    """Load and validate transactions.csv.

    Canonical schema: ``ticker, date, action`` (+ optional ``shares``). v2.4
    tolerates common broker header variants (symbol/quantity/side/...) and
    free-text actions ("Market buy", "Sold", "B"). With no ``shares`` column
    every row counts as one unit, which is exactly what equal-weight wants.

    Each row is a single BUY or SELL event, aggregated per ticker into positions
    with prices looked up from yfinance for the transaction dates.
    """
    df = pd.read_csv(path)
    df = _normalize_txn_columns(df)
    missing = {"ticker", "date", "action"} - set(df.columns)
    if missing:
        raise ValueError(
            f"{path.name} is missing required column(s): {sorted(missing)}. "
            f"Accepted header names per field: {_TXN_COL_ALIASES}")
    df["ticker"] = df["ticker"].astype(str).str.strip().str.upper()
    df = df[df["ticker"] != ""].copy()
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df["action"] = df["action"].map(_normalize_action)
    if "shares" in df.columns:
        df["shares"] = pd.to_numeric(df["shares"], errors="coerce").fillna(0.0)
    else:
        df["shares"] = 1.0   # no quantity column -> one unit per row
    df = df[df["action"].isin(["BUY", "SELL"])]
    df = df[df["shares"] > 0]
    df = df.dropna(subset=["date"])
    return df.sort_values(["ticker", "date"]).reset_index(drop=True)


def load_transactions_from_snapshot() -> pd.DataFrame:
    """Load the committed, normalized basket.snapshot.csv (same schema/validation
    as transactions.csv). This is the render source for both the author's local
    build (after regenerating the snapshot) and CI (--from-snapshot)."""
    return load_transactions(BASKET_SNAPSHOT_CSV)


def export_basket_snapshot(transactions: pd.DataFrame) -> pd.DataFrame:
    """Normalize the real ticker'd transactions into a privacy-safe snapshot.

    Strict-privacy equal-weight rules (Option B — reset on every sell):
      - every BUY  -> 1 unit
      - EVERY SELL closes the current cycle: emit K units (K = normalized open units
        in the cycle), forcing normalized net -> 0 so the cost-basis cycle resets.
        The equal-weight snapshot carries no share sizes, so it cannot tell a trim
        from a full exit; by author decision a sell always re-anchors the baseline to
        the buys SINCE that sell (matches the "last entry = current position" mental
        model). A buy-trim-add therefore re-anchors to the add (discarding the cost
        of shares carried through the trim — unavoidable without real quantities).
      - an orphan SELL with no open units -> emitted as nothing (no bogus SELL 0 row).

    NOTE: this differs from the average-cost basis the shared `_active_cycle_basis`
    helper applies to value mode / forkers (where real quantities keep a genuine trim
    open). The two weight modes intentionally diverge for trimmed-then-added names.

    Manual-fund/untracked rows are not present (caller passes only ticker'd
    transactions), so they are excluded by construction. Output schema matches
    transactions.csv: ticker,date,action,shares (dates as YYYY-MM-DD strings).
    """
    out_rows = []
    for ticker, grp in transactions.sort_values("date").groupby("ticker", sort=True):
        open_units = 0     # normalized units open in the current cycle
        for r in grp.itertuples(index=False):
            action = str(r.action).upper()
            if action == "BUY":
                out_rows.append((ticker, r.date, "BUY", 1))
                open_units += 1
            elif action == "SELL" and open_units > 0:
                out_rows.append((ticker, r.date, "SELL", open_units))
                open_units = 0
            # else: orphan sell (no open units) -> emit nothing
    out = pd.DataFrame(out_rows, columns=["ticker", "date", "action", "shares"])
    out["date"] = pd.to_datetime(out["date"]).dt.strftime("%Y-%m-%d")
    out["shares"] = out["shares"].astype(int)
    return out


def write_basket_snapshot(transactions: pd.DataFrame) -> pd.DataFrame:
    """Regenerate basket.snapshot.csv from the real ticker'd transactions."""
    snap = export_basket_snapshot(transactions)
    snap.to_csv(BASKET_SNAPSHOT_CSV, index=False)
    print(f"  wrote {len(snap)} normalized rows -> {BASKET_SNAPSHOT_CSV.name}")
    return snap


# ISIN country prefix → yfinance exchange suffix.
# Empty string = the security trades unsuffixed (typically US-listed).
# Notes:
#   - IE (Ireland) is split below: UCITS ETFs are LSE-listed (.L) but
#     several Irish-domiciled operating companies are NYSE-listed (ETN, PNR…).
#   - CA (Canada): the big bank ADRs (BNS, RY, TD, BMO) and growth names
#     (SHOP, CNQ, CCJ, CLS) are dual-listed; Trading-212 UK serves the NYSE
#     version, so we leave them unsuffixed.
ISIN_SUFFIX_MAP: dict[str, str] = {
    "GB": ".L",
    "JE": ".L",  # Jersey-domiciled ETPs (WisdomTree Coffee, etc.) on LSE
    "XS": ".L",  # Eurobond / Leverage Shares ETPs on LSE
    "DE": ".DE",
    "FR": ".PA",
    "NL": ".AS",
    "US": "", "CA": "", "IL": "", "KY": "", "BM": "", "SG": "", "CH": "", "AN": "",
}

# Irish-domiciled operating companies that trade primarily on NYSE
# (override the default .L treatment of IE ISINs).
IE_US_LISTED: set[str] = {"ETN", "PNR", "JCI", "ACN", "MDT", "TT", "LIN", "STX", "CRH"}

# Explicit overrides for edge cases where ISIN heuristic gets it wrong.
# Key = (raw_ticker, isin_country); value = yfinance ticker.
TICKER_OVERRIDES: dict[tuple[str, str], str] = {
    # Airbus has a Dutch ISIN but yfinance's primary listing is Paris.
    ("AIR", "NL"): "AIR.PA",
    # CyberArk was acquired by Palo Alto Networks in 2025 → fully delisted.
    # Leaving CYBR here documents the issue; ticker stays as-is and the
    # download_prices() WARN will surface the miss.
}


# Manual-fund rows in log.xlsx have no Ticker/ISIN — only a free-text Name.
# Match a lowercased substring of the Name against this table to recover the
# LSE-listed (.L) yfinance ticker. First match wins; order longer/specific
# patterns ahead of generic ones if you add more.
FUND_NAME_TICKERS: list[tuple[str, str]] = [
    ("invesco markets iii plc eqqq nasdaq 100",         "EQQQ.L"),
    ("invesco ftse all-world ucits etf usd distribution","FTWG.L"),
    ("ishares iv plc edge msci usa value factor",       "IUVF.L"),
    ("wisdomtree issuer icav strategic metals",         "WREE.L"),
    ("spdr s&p us industrials select sector",           "SXLI.L"),
    ("spdr msci usa small cap value weighted",          "USSC.L"),
    ("wisdomtree artificial intelligence",              "INTL.L"),
    ("vanguard funds plc ftse developed asia pacific",  "VDPG.L"),
    ("ishares v plc s&p 500 consumer staples",          "ICSU.L"),
    ("wisdomtree core physical gold",                   "GLDW.L"),
    # Legal & General International Index Trust is a unit trust, not an ETF;
    # no yfinance ticker known → stays untracked (excluded from the basket; the panel that listed these was removed in v3.8.3).
]


def _resolve_fund_by_name(name: str) -> str:
    """Return an LSE yfinance ticker for a manual fund row, or '' if no match."""
    nlow = (name or "").lower()
    for pat, tkr in FUND_NAME_TICKERS:
        if pat in nlow:
            return tkr
    return ""


def _resolve_yf_ticker(raw_ticker: str, isin: str) -> str:
    """Map a Trading-212-style (ticker, ISIN) to the yfinance ticker.

    Strategy: use the ISIN country prefix to decide what exchange suffix
    to attach. Hand-maintained exceptions handle Irish operating companies
    (NYSE-listed) and any other surprises we encounter.
    """
    t = (raw_ticker or "").strip().upper()
    isin = (isin or "").strip().upper()
    if not t:
        return ""
    country = isin[:2] if len(isin) >= 2 else "US"
    if (t, country) in TICKER_OVERRIDES:
        return TICKER_OVERRIDES[(t, country)]
    if country == "IE":
        if t in IE_US_LISTED:
            return t
        return f"{t}.L"
    suffix = ISIN_SUFFIX_MAP.get(country, "")
    return f"{t}{suffix}" if suffix else t


def load_transactions_from_log() -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load the real transaction log (log.xlsx, Sheet2).

    Schema: Action ("Market buy" / "Market sell" / "Stop sell"), Time,
    ISIN, Ticker, Name. Each row is treated as 1 unit since the broker
    export does not surface fractional-share quantities.

    Returns (transactions, untracked) where:
      - transactions has columns ticker, date, action, shares (=1),
        compatible with the rest of the pipeline. Tickers are resolved
        to yfinance form via ISIN-prefix → exchange-suffix mapping.
      - untracked holds rows missing both ISIN and ticker (manual funds
        with embedded "@ price" in the name); rendered separately for
        user awareness.
    """
    df = pd.read_excel(LOG_XLSX, sheet_name="Sheet2")
    df.columns = [c.strip().lower() for c in df.columns]
    for col in ("action", "time", "isin", "ticker", "name"):
        if col not in df.columns:
            raise ValueError(f"log.xlsx missing required column '{col}'")

    df["isin"] = df["isin"].fillna("").astype(str).str.strip()
    df["ticker"] = df["ticker"].fillna("").astype(str).str.strip().str.upper()
    df["name"] = df["name"].fillna("").astype(str).str.strip()

    # Pass 1: try to recover a ticker by NAME for rows missing both ticker
    # and ISIN (manual fund entries). Anything resolved gets promoted into
    # the tracked stream below; anything left in (no ticker, no ISIN) stays
    # untracked (excluded from the basket).
    needs_resolve = (df["isin"] == "") & (df["ticker"] == "")
    for idx in df[needs_resolve].index:
        resolved = _resolve_fund_by_name(df.at[idx, "name"])
        if resolved:
            df.at[idx, "ticker"] = resolved  # already in `.L`/yfinance form
            # Leave isin blank so the downstream resolver knows not to apply
            # the suffix rule a second time.

    # Untracked = still no ISIN AND no ticker after name resolution.
    untracked_mask = (df["isin"] == "") & (df["ticker"] == "")
    untracked = df[untracked_mask].copy()
    untracked["date"] = pd.to_datetime(untracked["time"], errors="coerce", dayfirst=True)
    untracked["action"] = untracked["action"].astype(str).str.strip()

    tracked = df[~untracked_mask].copy()

    # Parse dates — the tracked section uses ISO timestamps ("2024-10-24
    # 13:30:02"); the name-resolved fund rows use dd/mm/YYYY. Try ISO first
    # (no warning), then fall back to dayfirst for whatever is left.
    tracked["date"] = pd.to_datetime(tracked["time"], errors="coerce")
    missing_dates = tracked["date"].isna()
    if missing_dates.any():
        tracked.loc[missing_dates, "date"] = pd.to_datetime(
            tracked.loc[missing_dates, "time"], errors="coerce", dayfirst=True
        )

    # Normalize action: "Market buy" / "Limit buy" → BUY; "Market sell" /
    # "Stop sell" / "Limit sell" → SELL.
    action_lower = tracked["action"].astype(str).str.strip().str.lower()
    tracked["action"] = action_lower.map(
        lambda s: "BUY" if "buy" in s else ("SELL" if "sell" in s else "")
    )

    # Resolve to yfinance tickers via ISIN heuristic — but only for rows that
    # arrived with an ISIN. Name-resolved fund rows already have the suffix.
    def _resolve_row(t: str, i: str) -> str:
        return _resolve_yf_ticker(t, i) if i else t
    tracked["ticker"] = [
        _resolve_row(t, i) for t, i in zip(tracked["ticker"], tracked["isin"])
    ]

    # Filter to clean rows
    tracked = tracked[tracked["action"].isin(["BUY", "SELL"])]
    tracked = tracked.dropna(subset=["date"])
    tracked = tracked[tracked["ticker"] != ""]

    # Each broker entry = 1 unit by default (fractional-share platforms hide the
    # qty). v2.4: if the export carries a real quantity column, read it so the
    # opt-in value-weight mode has real sizes; equal mode ignores it anyway.
    _qty_col = next((c for c in ("no. of shares", "no of shares", "shares",
                                 "quantity", "qty", "units") if c in df.columns), None)
    if _qty_col:
        tracked["shares"] = pd.to_numeric(tracked[_qty_col], errors="coerce").fillna(1.0)
        tracked.loc[tracked["shares"] <= 0, "shares"] = 1.0
    else:
        tracked["shares"] = 1.0

    out = tracked[["ticker", "date", "action", "shares"]].copy()
    out = out.sort_values(["ticker", "date"]).reset_index(drop=True)
    return out, untracked


def _snap_to_trading(d: pd.Timestamp, trading_dates: pd.DatetimeIndex) -> pd.Timestamp | None:
    """Snap a calendar date to the next trading day >= d (or last if past end)."""
    if d in trading_dates:
        return d
    idx = trading_dates.searchsorted(d, side="left")
    if idx >= len(trading_dates):
        return None
    return trading_dates[idx]


def _txn_price(txn_date: pd.Timestamp, ticker_prices: pd.Series) -> float:
    """Look up the price for a transaction date — uses the close on that date,
    or the nearest prior close if the date isn't a trading day."""
    sub = ticker_prices.loc[:txn_date].dropna()
    if sub.empty:
        return float("nan")
    return float(sub.iloc[-1])


def _txn_prices(dates: pd.Series, ticker_prices: pd.Series) -> pd.Series:
    """Vectorized _txn_price across many transaction dates (C2): for each date the
    close at-or-before it (nearest prior trading day), NaN before the series
    starts. Byte-identical to ``dates.apply(lambda d: _txn_price(d, ticker_prices))``
    but a single sorted-index lookup instead of an O(txns) per-date prefix slice.
    Handles duplicate same-day rows; result is aligned to ``dates.index``."""
    s = ticker_prices.dropna()
    if s.empty:
        return pd.Series(np.nan, index=dates.index)
    s = s.sort_index()
    target = pd.DatetimeIndex(pd.to_datetime(dates.to_numpy()))
    pos = s.index.get_indexer(target, method="ffill")   # -1 where date precedes series
    vals = np.where(pos >= 0, s.to_numpy()[pos], np.nan)
    return pd.Series(vals, index=dates.index)


_OHLCV_FIELDS = ["Open", "High", "Low", "Close", "Volume"]


def download_ohlcv(tickers: list[str]) -> tuple[pd.DataFrame, set[str], int]:
    """Single yfinance batch returning full OHLCV in NATIVE currency.

    Output: wide DataFrame with MultiIndex columns ``(ticker, field)`` where
    ``field`` is one of Open/High/Low/Close/Volume. Used both as the source for
    close-only consumers (via :func:`download_prices`) and as the input for the
    quant-metric layer (ATR + volume ratio) that needs the High/Low/Volume
    columns yfinance returns alongside Close.

    Returns a 3-tuple: (frame, failed_after_retry, retries_recovered) so the
    build-health footer can surface which tickers ended up missing and how
    many were rescued by the per-ticker retry path.
    """
    end = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
    data = yf.download(
        tickers, start=START_DATE, end=end,
        auto_adjust=True, progress=False, group_by="ticker", threads=True,
    )
    frames: dict[str, pd.DataFrame] = {}
    failed_initial: list[str] = []
    for t in tickers:
        try:
            sub = data[t][_OHLCV_FIELDS].copy()
            if sub["Close"].notna().any():
                frames[t] = sub
            else:
                failed_initial.append(t)
        except (KeyError, ValueError):
            failed_initial.append(t)

    retries_recovered = 0
    for t in failed_initial:
        try:
            df1 = yf.Ticker(t).history(start=START_DATE, end=end, auto_adjust=True)
            df1 = df1[_OHLCV_FIELDS]
            if df1["Close"].notna().any():
                if df1.index.tz is not None:
                    df1.index = df1.index.tz_localize(None)
                frames[t] = df1
                retries_recovered += 1
                print(f"RETRY OK: {t}", file=sys.stderr)
        except Exception as e:
            print(f"WARN retry failed for {t}: {e}", file=sys.stderr)

    still_failed = {t for t in failed_initial if t not in frames}
    if not frames:
        return pd.DataFrame(), still_failed, retries_recovered
    out = pd.concat(frames, axis=1)  # MultiIndex columns: (ticker, field)
    if out.index.tz is not None:
        out.index = out.index.tz_localize(None)
    return out.sort_index(), still_failed, retries_recovered


def download_prices(tickers: list[str]) -> pd.DataFrame:
    """Close-only wide DataFrame (date × ticker). Thin wrapper over
    :func:`download_ohlcv` so the legacy contract used by every downstream
    consumer stays unchanged."""
    ohlcv, _failed, _retries = download_ohlcv(tickers)
    if ohlcv.empty:
        return pd.DataFrame()
    return ohlcv.xs("Close", axis=1, level=1).copy()


def _benchmark_close_from_df(df: pd.DataFrame) -> pd.Series:
    """Extract the Close series from a yfinance benchmark frame, robust to BOTH
    MultiIndex column orderings ((field, ticker) AND (ticker, field)) and to a
    plain single-level frame. Returns an empty Series when no Close column exists,
    so a yfinance column-shape change degrades visibly instead of raising KeyError
    (which the caller's blanket try/except would have turned into a silent empty
    SPY — disabling alpha + vs-SPY everywhere)."""
    if df is None or df.empty:
        return pd.Series(dtype=float)
    cols = df.columns
    if isinstance(cols, pd.MultiIndex):
        for lvl in (0, 1):
            if "Close" in cols.get_level_values(lvl):
                s = df.xs("Close", axis=1, level=lvl)
                return s.iloc[:, 0] if isinstance(s, pd.DataFrame) else s
        return pd.Series(dtype=float)
    if "Close" not in cols:
        return pd.Series(dtype=float)
    s = df["Close"]
    return s.iloc[:, 0] if getattr(s, "ndim", 1) > 1 else s


def download_benchmark(ticker: str = BENCHMARK) -> pd.Series:
    end = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
    try:
        df = yf.download(ticker, start=START_DATE, end=end,
                         auto_adjust=True, progress=False, threads=False)
        s = _benchmark_close_from_df(df)
        if s.empty:
            print(f"WARN benchmark {ticker}: no usable Close in returned frame "
                  f"(columns={list(df.columns)[:4]}) — overlay/alpha unavailable "
                  f"this build", file=sys.stderr)
            return pd.Series(dtype=float)
        if s.index.tz is not None:
            s.index = s.index.tz_localize(None)
        s.name = ticker
        return s
    except Exception as e:
        print(f"WARN benchmark {ticker} download failed: {e}", file=sys.stderr)
        return pd.Series(dtype=float)


def load_watchlist() -> pd.DataFrame:
    """Read watchlist.csv (columns: ticker, note). Missing file -> empty frame.

    Tickers here are *additional* to whatever is in the broker log: they get
    priced and FX-converted alongside, but never enter the basket math.
    """
    if not WATCHLIST_CSV.exists():
        return pd.DataFrame(columns=["ticker", "note"])
    df = pd.read_csv(WATCHLIST_CSV, dtype=str).fillna("")
    if "ticker" not in df.columns:
        return pd.DataFrame(columns=["ticker", "note"])
    df["ticker"] = df["ticker"].str.strip().str.upper()
    df = df[df["ticker"] != ""].drop_duplicates(subset=["ticker"]).reset_index(drop=True)
    if "note" not in df.columns:
        df["note"] = ""
    return df[["ticker", "note"]]


def _cap_tier(market_cap) -> str:
    """Bucket a market cap in USD into a tier string."""
    if market_cap is None or pd.isna(market_cap) or market_cap <= 0:
        return ""
    mc = float(market_cap)
    if mc >= 200e9: return "MEGA"
    if mc >= 10e9:  return "LARGE"
    if mc >= 2e9:   return "MID"
    return "SMALL"


def load_universe() -> list[str]:
    """Read universe.csv (single column: ticker). Empty/missing → []."""
    if not UNIVERSE_CSV.exists():
        return []
    df = pd.read_csv(UNIVERSE_CSV, dtype=str).fillna("")
    if "ticker" not in df.columns:
        return []
    return (df["ticker"].str.strip().str.upper()
            .replace("", pd.NA).dropna().drop_duplicates().tolist())


def _pred_num(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return float("nan")


def load_prediction_themes() -> list[dict]:
    """Read predictions.csv -> [{theme, source, key, horizon_exempt}]. Empty/missing -> [].

    The optional `horizon` column flags tail-risk/geopolitical markets (value
    "keep") that should bypass the resolve-date horizon filter: these stay
    relevant as live risks even when they only resolve at year-end. A missing
    column or a blank cell -> not exempt, so macro markets keep their relevance
    window.
    """
    if not PREDICTIONS_CSV.exists():
        return []
    df = pd.read_csv(PREDICTIONS_CSV, dtype=str).fillna("")
    need = {"theme_label", "source", "series_or_tag"}
    if not need.issubset(df.columns):
        return []
    out = []
    for _, r in df.iterrows():
        theme = str(r["theme_label"]).strip()
        source = str(r["source"]).strip().lower()
        key = str(r["series_or_tag"]).strip()
        exempt = str(r.get("horizon", "")).strip().lower() == "keep"
        if theme and source and key:
            out.append({"theme": theme, "source": source, "key": key,
                        "horizon_exempt": exempt})
    return out


PRED_HTTP_ATTEMPTS = 3   # v3.6.1: retry transient per-theme fetch failures so a
                         # single flaky call (common in CI) doesn't silently drop
                         # a theme from the Market-expectations pool.


def _pred_http_get_json(url: str, timeout: int = 12, attempts: int = PRED_HTTP_ATTEMPTS):
    """Stdlib GET -> parsed JSON, or None after `attempts` failures (best-effort).
    Retries with a short linear backoff to survive transient network/API blips."""
    import urllib.request
    last_err = None
    for i in range(max(1, attempts)):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "stocks-dashboard/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            if i < attempts - 1:
                time.sleep(0.6 * (i + 1))
    print(f"WARN predictions GET failed after {attempts} tries ({url}): {last_err}",
          file=sys.stderr)
    return None


def _parse_kalshi_market(m: dict, theme: str, series_ticker: str | None = None) -> dict | None:
    yb = _pred_num(m.get("yes_bid_dollars"))
    ya = _pred_num(m.get("yes_ask_dollars"))
    if yb == yb and ya == ya and (yb > 0 or ya > 0):
        prob = (yb + ya) / 2 * 100
    elif yb == yb and yb > 0:
        prob = yb * 100
    else:
        return None
    # Link to the stable series landing page (e.g. /markets/kxfed) rather than the
    # raw event-ticker path, which Kalshi's slug router 404s on. Derive the series
    # from the explicit key, else from the event-ticker prefix.
    ev = str(m.get("event_ticker") or "").strip()
    series = (series_ticker or ev.split("-")[0] or "").strip().lower()
    return {
        "theme": theme,
        "question": str(m.get("title") or "").strip(),
        "source": "kalshi",
        "probability": prob,
        "volume": _pred_num(m.get("volume_fp")) if m.get("volume_fp") is not None
                  else (_pred_num(m.get("volume")) or 0.0),
        "end_date": _kalshi_expiry(m),
        "url": f"https://kalshi.com/markets/{series}" if series else None,
    }


def _kalshi_expiry(m: dict) -> str:
    """A Kalshi market's resolution timestamp (ISO string, "" if none).

    Kalshi dropped `expiration_time` (by Nov 2026); reading only that key made
    every market look undated, so the picker skipped them all and the whole
    Kalshi feed went silent. Prefer `expected_expiration_time` (the real
    resolution date, == close_time), then `latest_expiration_time` (a +7d
    safety deadline), the legacy key in case it returns, then `close_time`."""
    for k in ("expected_expiration_time", "latest_expiration_time",
              "expiration_time", "close_time"):
        v = m.get(k)
        if v:
            return str(v)
    return ""


def _kalshi_pick_active(markets: list[dict], theme: str,
                        series_ticker: str | None = None) -> dict | None:
    """Among a series' markets, take the soonest future expiry (the currently
    relevant event), then -- since ladder series (Brent > $X, Fed above Y%) list
    many strikes on that one expiry -- the strike closest to 50/50, preferring
    strikes liquid enough to clear the Kalshi volume floor. Picking the first
    strike surfaced uninformative extremes like "Brent > $98.99 · 0.5%"."""
    now = pd.Timestamp.now(tz="UTC")
    dated = []
    for m in markets:
        ts = pd.to_datetime(_kalshi_expiry(m) or None, utc=True, errors="coerce")
        if ts is None or ts != ts or ts < now:
            continue
        dated.append((ts, m))
    if not dated:
        return None
    soonest = min(ts for ts, _ in dated).normalize()
    recs = [r for ts, m in dated if ts.normalize() == soonest
            for r in [_parse_kalshi_market(m, theme, series_ticker)] if r]
    if not recs:
        return None
    floor = PRED_VOLUME_FLOORS.get("kalshi", PRED_VOLUME_FLOOR)
    liquid = [r for r in recs if (r.get("volume") or 0) >= floor]
    return min(liquid or recs,
               key=lambda r: (abs(r["probability"] - 50), -(r.get("volume") or 0)))


def fetch_kalshi(themes: list[dict]) -> list[dict]:
    """themes: [{theme, key(series_ticker)}]. One record per theme (active
    market). Best-effort: a failed theme is skipped."""
    out = []
    for t in themes:
        url = f"{KALSHI_API}/markets?series_ticker={t['key']}&status=open&limit=200"
        data = _pred_http_get_json(url)
        markets = (data or {}).get("markets") if isinstance(data, dict) else None
        if not markets:
            continue
        rec = _kalshi_pick_active(markets, t["theme"], t["key"])
        if rec:
            rec["horizon_exempt"] = bool(t.get("horizon_exempt"))
            out.append(rec)
    return out


def _parse_polymarket_market(m: dict, theme: str) -> dict | None:
    prices = m.get("outcomePrices")
    if isinstance(prices, str):
        try:
            prices = json.loads(prices)
        except (TypeError, ValueError):
            prices = None
    if not isinstance(prices, list) or not prices:
        return None
    p = _pred_num(prices[0])
    if p != p:
        return None
    slug = str(m.get("slug") or "").strip()
    return {
        "theme": theme,
        "question": str(m.get("question") or "").strip(),
        "source": "polymarket",
        "probability": p * 100,
        "volume": _pred_num(m.get("volume")) or 0.0,
        "end_date": str(m.get("endDate") or ""),
        "url": f"https://polymarket.com/event/{slug}" if slug else None,
    }


def fetch_polymarket(themes: list[dict]) -> list[dict]:
    """themes: [{theme, key(slug)}]. One record per theme. Best-effort."""
    out = []
    for t in themes:
        url = f"{POLYMARKET_API}/markets?slug={t['key']}&closed=false"
        data = _pred_http_get_json(url)
        markets = data if isinstance(data, list) else (
            data.get("data") if isinstance(data, dict) else None)
        if not markets:
            continue
        rec = _parse_polymarket_market(markets[0], t["theme"])
        if rec:
            rec["horizon_exempt"] = bool(t.get("horizon_exempt"))
            out.append(rec)
    return out


def fetch_predictions(themes: list[dict]) -> list[dict]:
    """Route themes by source, fetch each, apply the volume floor, return
    records sorted by probability desc (the final sort is by |delta| at render
    time)."""
    kal = [t for t in themes if t["source"] == "kalshi"]
    pol = [t for t in themes if t["source"] == "polymarket"]
    records = []
    if kal:
        records += fetch_kalshi(kal)
    if pol:
        records += fetch_polymarket(pol)
    records = [
        r for r in records
        if _pred_num(r.get("volume"))
        >= PRED_VOLUME_FLOORS.get(str(r.get("source") or "").lower(), PRED_VOLUME_FLOOR)
    ]
    records.sort(key=lambda r: -r["probability"])
    records = records[:PRED_MAX_ROWS]
    # Stamp the ACTUAL fetch date so the "as of" reflects prediction freshness,
    # not the price-data date (the two differ on weekends, and on demo/CI the
    # page renders from a committed cache that carries its own real fetch date).
    asof = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d")
    for r in records:
        r["fetched_at"] = asof
    return records


def save_predictions_cache(records: list[dict]) -> None:
    try:
        PREDICTIONS_CACHE.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(records).to_parquet(PREDICTIONS_CACHE)
    except Exception as e:
        print(f"WARN couldn't write predictions cache: {e}", file=sys.stderr)


def load_predictions_cache(path=None) -> list[dict]:
    path = path or PREDICTIONS_CACHE
    if not path.exists():
        return []
    try:
        return pd.read_parquet(path).to_dict("records")
    except Exception:
        return []


def snapshot_prior_predictions() -> None:
    """Copy current predictions cache to prior before the live fetch overwrites
    it. Skipped silently if absent (first build)."""
    if not PREDICTIONS_CACHE.exists():
        return
    try:
        PRIOR_PREDICTIONS_CACHE.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(PREDICTIONS_CACHE, PRIOR_PREDICTIONS_CACHE)
    except Exception as e:
        print(f"WARN couldn't snapshot prior predictions: {e}", file=sys.stderr)


def _pred_question(r: dict) -> str:
    return " ".join(str(r.get("question") or "").lower().split())


def compute_prediction_moves(prior: list[dict], current: list[dict]) -> list[dict]:
    """Attach delta_pp (current-prior probability) per theme. None when the theme
    had no prior snapshot, or when the market behind it changed: a theme moves to
    another strike or week as prices move ("above 4.1%" -> "above 3.9%"), and the
    gap between two different questions is not a change of opinion."""
    prior_by = {r["theme"]: r for r in (prior or [])}
    rows = []
    for r in current:
        was = prior_by.get(r["theme"]) or {}
        same = _pred_question(was) in ("", _pred_question(r))
        p = _pred_num(was.get("probability")) if was and same else None
        delta = (r["probability"] - p) if (p is not None and p == p) else None
        rows.append({**r, "delta_pp": delta})
    return rows


def _within_horizon(end_date, now, max_days: int) -> bool:
    """v3.0 #6: keep a prediction market only if it resolves soon. A missing or
    unparseable `end_date` is kept (can't judge -> don't silently drop). A real
    date is kept iff it resolves no more than `max_days` ahead of `now`, so a
    far-dated market (e.g. a December election in June) is filtered out."""
    if not end_date:
        return True
    ts = pd.to_datetime(end_date, utc=True, errors="coerce")
    if ts is None or ts != ts:        # NaT / unparseable
        return True
    return (ts - now).days <= max_days


def filter_predictions_horizon(rows: list[dict], max_days: int = PRED_HORIZON_DAYS,
                               now=None, exempt_themes=None) -> list[dict]:
    """Drop markets resolving further than `max_days` out (evaluated at render
    time, so the window stays current). Keeps undated rows + all other fields.

    Tail-risk/geopolitical markets are exempt from the horizon: a row is kept
    regardless of resolve date if it carries a truthy `horizon_exempt` flag OR
    its theme is in `exempt_themes`. The theme-set path lets the exemption apply
    to cached records that predate the flag (matched by theme label), so the fix
    works against the committed predictions cache without regenerating it."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    exempt = exempt_themes or set()
    return [
        r for r in rows
        if r.get("horizon_exempt") or r.get("theme") in exempt
        or _within_horizon(r.get("end_date"), now, max_days)
    ]


def _universe_cache_date(path: "Path | None" = None):
    """The date the universe cache was last refreshed, read from an embedded
    `cache_date` column — NOT file mtime, which CI's git checkout resets to "now"
    every run (so an mtime TTL never expires under auto-publish and the cache
    freezes forever; this is the v2.8 analyst-history lesson applied here).
    Returns a normalized Timestamp, or None if absent / pre-`cache_date` format.
    (Resolves UNIVERSE_CACHE at call time, not via a def-time default.)"""
    path = path or UNIVERSE_CACHE
    if not path.exists():
        return None
    try:
        df = pd.read_parquet(path)
    except Exception:
        return None
    if "cache_date" not in df.columns or df.empty:
        return None
    try:
        return pd.to_datetime(df["cache_date"].iloc[0]).normalize()
    except Exception:
        return None


def _universe_cache_age_days(path: "Path | None" = None):
    cd = _universe_cache_date(path)
    if cd is None:
        return None
    return (pd.Timestamp(datetime.now(timezone.utc).date()).normalize() - cd).days


# v3.10: columns the universe cache must carry. A cache written before they
# existed counts as stale, forcing ONE full refresh instead of waiting up to
# UNIVERSE_TTL_DAYS for the short-interest fields the Bear watch needs.
UNIVERSE_REQUIRED_COLS = ("short_pct_float", "short_ratio", "shares_short",
                          "shares_short_prior")


def _universe_cache_has_schema(path: "Path | None" = None) -> bool:
    p = path or UNIVERSE_CACHE
    try:
        import pyarrow.parquet as _pq
        names = set(_pq.read_schema(p).names)
    except Exception:
        return False
    return all(c in names for c in UNIVERSE_REQUIRED_COLS)


def _universe_cache_is_fresh(ttl_days: int = UNIVERSE_TTL_DAYS) -> bool:
    age = _universe_cache_age_days()
    # No cache, or an old pre-`cache_date` parquet → treat as stale so the next
    # build refetches and rewrites it in the dated format (one-time migration).
    # v3.10: likewise a cache missing UNIVERSE_REQUIRED_COLS.
    return age is not None and age < ttl_days and _universe_cache_has_schema()


def fetch_universe_outlook(universe: list[str], meta_cache: pd.DataFrame,
                           ttl_days: int = UNIVERSE_TTL_DAYS) -> pd.DataFrame:
    """Return per-ticker precomputed industry outlook data (ret_12m, target,
    upside, rec, n_an), backed by a parquet cache with file-mtime TTL.

    Daily builds reuse the cache; ~once a month the cache expires and we
    refetch 12-month prices + analyst targets for the entire universe.
    Self-contained: doesn't touch the main prices/analyst caches so portfolio
    behaviour stays unaffected.
    """
    if not universe:
        return pd.DataFrame()
    if _universe_cache_is_fresh(ttl_days):
        try:
            df = pd.read_parquet(UNIVERSE_CACHE)
            age = _universe_cache_age_days()
            print(f"Universe outlook: cache hit ({len(df)} tickers, "
                  f"{age if age is not None else '?'}d old)")
            return df
        except Exception as e:
            print(f"WARN universe cache read failed: {e}; refetching", file=sys.stderr)

    print(f"Universe outlook: refreshing {len(universe)} tickers (this is a ~monthly fetch)...")
    end = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
    start = (datetime.now(timezone.utc) - timedelta(days=400)).strftime("%Y-%m-%d")

    # 13-month price history — enough for a clean 12mo return without edge effects
    try:
        raw = yf.download(universe, start=start, end=end, auto_adjust=True,
                          progress=False, group_by="ticker", threads=True)
    except Exception as e:
        print(f"WARN universe price fetch failed: {e}", file=sys.stderr)
        return pd.DataFrame()

    cutoff = pd.Timestamp.now() - pd.DateOffset(months=12)
    rows: list[dict] = []
    for tkr in universe:
        try:
            s = raw[tkr]["Close"].dropna()
        except (KeyError, ValueError):
            continue
        if s.index.tz is not None:
            s.index = s.index.tz_localize(None)
        s = s[s.index >= cutoff]
        if len(s) < 30:
            continue
        ret_12m = (float(s.iloc[-1]) / float(s.iloc[0]) - 1) * 100 if s.iloc[0] else 0.0
        # v2.6 Value screen: where today's price sits in the 52-week range
        # (0 = at the low, 100 = at the high) — the "near 52w low" trigger.
        lo, hi = float(s.min()), float(s.max())
        range52w = ((float(s.iloc[-1]) - lo) / (hi - lo) * 100) if hi > lo else float("nan")
        rows.append({"ticker": tkr, "ret_12m": ret_12m, "range52w_pct": range52w})

    if not rows:
        print("WARN universe outlook: no usable price series", file=sys.stderr)
        return pd.DataFrame()

    df = pd.DataFrame(rows).set_index("ticker")

    # Industry classification — reuse meta cache, fetch only what's missing.
    # Cached forever in data/meta.csv; subsequent universe refreshes are free.
    missing_meta = [t for t in df.index if t not in meta_cache.index]
    if missing_meta:
        print(f"Universe outlook: fetching industry meta for {len(missing_meta)} new tickers")
        meta_cache, _ = fetch_meta(missing_meta, meta_cache)
    df["industry"] = [
        str(meta_cache.loc[t, "industry"] or meta_cache.loc[t, "sector"] or "")
        if t in meta_cache.index else ""
        for t in df.index
    ]
    # v2.6 Value screen needs the broad sector (for sector-median P/E) + a name.
    df["sector"] = [
        str(meta_cache.loc[t, "sector"] or "") if t in meta_cache.index else ""
        for t in df.index
    ]
    df["name"] = [
        str(meta_cache.loc[t, "name"] or t) if t in meta_cache.index else t
        for t in df.index
    ]

    # Analyst data — parallel fetch with the same fetch_analyst_data helper.
    # We pass a fresh empty cache so all tickers are fetched in one batch;
    # results are stored in the universe parquet (not the portfolio analyst
    # cache) to keep the two pools cleanly separated.
    print(f"Universe outlook: fetching analyst data for {len(df)} tickers...")
    a, _ = fetch_analyst_data(df.index.tolist(),
                              pd.DataFrame(columns=["target_mean","target_high","target_low",
                                                    "num_analysts","recommendation","rec_mean",
                                                    "current_price","fetched_at"]).rename_axis("ticker"))
    df["target_mean"]   = a.reindex(df.index)["target_mean"]
    df["current_price"] = a.reindex(df.index)["current_price"]
    df["recommendation"]= a.reindex(df.index)["recommendation"].fillna("")
    df["num_analysts"]  = a.reindex(df.index)["num_analysts"]
    df["market_cap"]    = a.reindex(df.index)["market_cap"]
    # v2.6 Value screen fundamentals (reindexed from the analyst fetch)
    for _c in ("pe", "pb", "roe", "rev_growth", "fcf", "debt_to_equity",
               *UNIVERSE_REQUIRED_COLS):   # v3.10 short interest
        df[_c] = a.reindex(df.index)[_c] if _c in a.columns else float("nan")
    # Upside %: (target / current - 1) * 100, when both are defined
    df["upside"] = df.apply(
        lambda r: ((r["target_mean"] / r["current_price"] - 1) * 100
                   if pd.notna(r["target_mean"]) and pd.notna(r["current_price"])
                   and r["target_mean"] > 0 and r["current_price"] > 0 else float("nan")),
        axis=1,
    )
    # Market-cap tier — Mega >$200B, Large $10-200B, Mid $2-10B, Small <$2B.
    df["cap_tier"] = df["market_cap"].apply(_cap_tier)
    # Embed the refresh date so freshness survives CI (mtime would be reset by
    # git checkout every run). Read back by _universe_cache_date().
    df["cache_date"] = pd.Timestamp(datetime.now(timezone.utc).date()).strftime("%Y-%m-%d")

    UNIVERSE_CACHE.parent.mkdir(parents=True, exist_ok=True)
    try:
        df.to_parquet(UNIVERSE_CACHE)
        print(f"Universe outlook: cached {len(df)} tickers to {UNIVERSE_CACHE.name}")
    except Exception as e:
        print(f"WARN couldn't cache universe outlook: {e}", file=sys.stderr)
    return df


def fetch_news(max_items: int = NEWS_MAX_ITEMS, dead: list[str] | None = None) -> list[dict]:
    """Pull recent headlines from a couple of free finance RSS feeds.

    Returns a list of {title, link, source, published (ISO), published_pretty},
    newest first, at most NEWS_MAX_PER_SOURCE per feed while others have items.
    Names of feeds that failed, came back empty or stopped updating are appended
    to ``dead`` when the caller passes a list.
    Build-time only; if feedparser or the network is unavailable, returns [].
    """
    try:
        import feedparser
    except ImportError:
        print("WARN feedparser not installed; skipping news panel", file=sys.stderr)
        return []
    seen_links = set()
    items: list[dict] = []
    for source, url in NEWS_FEEDS:
        try:
            feed = feedparser.parse(url)
        except Exception as e:
            print(f"WARN news fetch failed for {source}: {e}", file=sys.stderr)
            if dead is not None:
                dead.append(source)
            continue
        found: list[dict] = []
        for entry in feed.entries:
            link = (entry.get("link") or "").strip()
            title = (entry.get("title") or "").strip()
            if not link or not title or link in seen_links:
                continue
            seen_links.add(link)
            pub_struct = entry.get("published_parsed") or entry.get("updated_parsed")
            if pub_struct:
                pub_dt = datetime(*pub_struct[:6], tzinfo=timezone.utc)
            else:
                pub_dt = datetime.now(timezone.utc)
            found.append({
                "title": title, "link": link, "source": source,
                "published": pub_dt.isoformat(), "published_dt": pub_dt,
            })
        cutoff = datetime.now(timezone.utc) - timedelta(days=NEWS_STALE_DAYS)
        if any(it["published_dt"] >= cutoff for it in found):
            items.extend(found)
        elif dead is not None:
            dead.append(source)
    newest = lambda x: x["published_dt"]
    items.sort(key=newest, reverse=True)
    picked: list[dict] = []
    spare: list[dict] = []
    per_source: dict[str, int] = {}
    for it in items:
        n = per_source.get(it["source"], 0)
        per_source[it["source"]] = n + 1
        (picked if n < NEWS_MAX_PER_SOURCE else spare).append(it)
    picked = picked[:max_items]
    picked = sorted(picked + spare[:max_items - len(picked)], key=newest, reverse=True)
    out = []
    for it in picked:
        out.append({
            "title": it["title"], "link": it["link"], "source": it["source"],
            "published": it["published"],
            "published_pretty": _relative_time(it["published_dt"]),
        })
    print(f"News: fetched {len(out)} headlines from {len(NEWS_FEEDS)} feeds")
    return out


def _relative_time(dt: datetime) -> str:
    delta = datetime.now(timezone.utc) - dt
    secs = int(delta.total_seconds())
    if secs < 60:    return "just now"
    if secs < 3600:  return f"{secs // 60}m ago"
    if secs < 86400: return f"{secs // 3600}h ago"
    days = secs // 86400
    if days < 7:     return f"{days}d ago"
    return dt.strftime("%d %b")


def load_meta_cache() -> pd.DataFrame:
    if META_CSV.exists():
        df = pd.read_csv(META_CSV, index_col="ticker")
        for col in ("sector", "industry", "name", "currency"):
            if col not in df.columns:
                df[col] = ""
        return df[["sector", "industry", "name", "currency"]].fillna("")
    return pd.DataFrame(columns=["sector", "industry", "name", "currency"]).rename_axis("ticker")


def fetch_meta(tickers: list[str], cache: pd.DataFrame) -> tuple[pd.DataFrame, set[str]]:
    # A ticker needs re-fetching if it's not in cache OR if currency is missing
    # (the latter handles upgrading old caches that pre-date the currency column)
    missing = []
    for t in tickers:
        if t not in cache.index:
            missing.append(t)
        elif not str(cache.loc[t, "currency"] or "").strip():
            missing.append(t)
    if not missing:
        return cache, set()
    print(f"Fetching metadata for {len(missing)} ticker(s) (parallel x4)...", flush=True)

    def one(t: str):
        try:
            info = yf.Ticker(t).info or {}
            return t, {
                "sector": (info.get("sector") or "").strip(),
                "industry": (info.get("industry") or "").strip(),
                "name": (info.get("shortName") or info.get("longName") or t).strip(),
                "currency": (info.get("currency") or "USD").strip(),
            }, None
        except Exception as e:
            print(f"  meta fail {t}: {e}", file=sys.stderr)
            # Leave currency BLANK (not a "USD" default) on failure: a blank
            # currency re-triggers the refetch condition next build, so a transient
            # .info failure can't permanently mask a non-USD ticker as USD (wrong
            # FX). Blank normalizes to USD at use-time, so nothing breaks meanwhile.
            return t, {"sector": "", "industry": "", "name": t, "currency": ""}, str(e)

    rows = []
    failed: set[str] = set()
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {ex.submit(one, t): t for t in missing}
        for i, fut in enumerate(as_completed(futures), 1):
            t, meta, err = fut.result()
            rows.append({"ticker": t, **meta})
            if err is not None:
                failed.add(t)
            if i % 10 == 0 or i == len(missing):
                print(f"  meta: {i}/{len(missing)}", flush=True)

    new_df = pd.DataFrame(rows).set_index("ticker")
    combined = pd.concat([cache.drop(index=[t for t in missing if t in cache.index]),
                           new_df]) if not cache.empty else new_df
    combined = combined[~combined.index.duplicated(keep="last")].sort_index()
    META_CSV.parent.mkdir(parents=True, exist_ok=True)
    combined.to_csv(META_CSV)
    print(f"  cached metadata to {META_CSV}", flush=True)
    return combined, failed


def load_analyst_cache() -> pd.DataFrame:
    cols = ["target_mean", "target_high", "target_low", "num_analysts",
            "recommendation", "rec_mean", "current_price", "market_cap",
            "pe", "pb", "roe", "rev_growth", "fcf", "debt_to_equity", "fetched_at"]
    if not ANALYST_CACHE.exists():
        return pd.DataFrame(columns=cols).rename_axis("ticker")
    df = pd.read_parquet(ANALYST_CACHE)
    # Backward-compat: older caches lack market_cap + the v2.6 value-screen
    # fundamentals. Pre-fill so downstream code can rely on the columns existing.
    for _c in ("market_cap", "pe", "pb", "roe", "rev_growth", "fcf", "debt_to_equity"):
        if _c not in df.columns:
            df[_c] = float("nan")
    if "fetched_at" in df.columns:
        df["fetched_at"] = pd.to_datetime(df["fetched_at"], utc=True)
    return df


def fetch_analyst_data(tickers: list[str], cache: pd.DataFrame,
                       ttl_days: int = ANALYST_TTL_DAYS) -> tuple[pd.DataFrame, set[str]]:
    """For each ticker, return Wall-Street consensus (target prices, rating,
    analyst count). Cache to parquet with a per-row fetched_at; refetch only
    when missing or older than ttl_days. yfinance .info is slow + flaky, so
    failures degrade to a NaN row rather than blowing up the build."""
    now = pd.Timestamp.now(tz="UTC")
    stale_cutoff = now - pd.Timedelta(days=ttl_days)
    to_fetch: list[str] = []
    for t in tickers:
        if t not in cache.index:
            to_fetch.append(t)
        elif pd.isna(cache.loc[t, "fetched_at"]) or cache.loc[t, "fetched_at"] < stale_cutoff:
            to_fetch.append(t)
    if not to_fetch:
        return cache, set()
    print(f"Fetching analyst data for {len(to_fetch)} ticker(s) (parallel x4, TTL {ttl_days}d)...", flush=True)

    def one(t: str):
        try:
            info = yf.Ticker(t).info or {}
            return t, {
                "target_mean":  info.get("targetMeanPrice"),
                "target_high":  info.get("targetHighPrice"),
                "target_low":   info.get("targetLowPrice"),
                "num_analysts": info.get("numberOfAnalystOpinions"),
                "recommendation": (info.get("recommendationKey") or "").lower(),
                "rec_mean":     info.get("recommendationMean"),
                "current_price": info.get("currentPrice"),
                "market_cap":   info.get("marketCap"),
                # v2.6 Value screen fundamentals (yfinance .info)
                "pe":             info.get("trailingPE"),
                "pb":             info.get("priceToBook"),
                "roe":            info.get("returnOnEquity"),
                "rev_growth":     info.get("revenueGrowth"),
                "fcf":            info.get("freeCashflow"),
                "debt_to_equity": info.get("debtToEquity"),
                # v3.10 Bear watch crowding badge: short interest (US names;
                # same info call, no extra request)
                "short_pct_float":    info.get("shortPercentOfFloat"),
                "short_ratio":        info.get("shortRatio"),
                "shares_short":       info.get("sharesShort"),
                "shares_short_prior": info.get("sharesShortPriorMonth"),
                "fetched_at":   now,
            }, None
        except Exception as e:
            print(f"  analyst fail {t}: {e}", file=sys.stderr)
            # fetched_at = NaT (not `now`) so a failed row reads as stale and is
            # retried next build, instead of being treated as fresh for the full
            # TTL (which would suppress retries for a week on a transient blip).
            return t, {
                "target_mean": None, "target_high": None, "target_low": None,
                "num_analysts": None, "recommendation": "", "rec_mean": None,
                "current_price": None, "market_cap": None,
                "pe": None, "pb": None, "roe": None, "rev_growth": None,
                "fcf": None, "debt_to_equity": None,
                "short_pct_float": None, "short_ratio": None,
                "shares_short": None, "shares_short_prior": None, "fetched_at": pd.NaT,
            }, str(e)

    rows = []
    failed: set[str] = set()
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {ex.submit(one, t): t for t in to_fetch}
        for i, fut in enumerate(as_completed(futures), 1):
            t, data, err = fut.result()
            rows.append({"ticker": t, **data})
            if err is not None:
                failed.add(t)
            if i % 20 == 0 or i == len(to_fetch):
                print(f"  analyst: {i}/{len(to_fetch)}", flush=True)

    new_df = pd.DataFrame(rows).set_index("ticker")
    combined = (pd.concat([cache.drop(index=[t for t in to_fetch if t in cache.index]), new_df])
                if not cache.empty else new_df)
    combined = combined[~combined.index.duplicated(keep="last")].sort_index()
    ANALYST_CACHE.parent.mkdir(parents=True, exist_ok=True)
    try:
        combined.to_parquet(ANALYST_CACHE)
        print(f"  cached analyst data to {ANALYST_CACHE}", flush=True)
    except Exception as e:
        print(f"WARN couldn't cache analyst data: {e}", file=sys.stderr)
    return combined, failed


def _analyst_snapshot_due(prior_path, now_ts: float, max_age_days: float = 6.0) -> bool:
    """True when the prior snapshot is missing or older than max_age_days.
    Keeps a ~weekly-stable baseline so rating-moves measure against a
    meaningful reference instead of resetting to 'current' every build."""
    if not prior_path.exists():
        return True
    age_days = (now_ts - prior_path.stat().st_mtime) / 86400
    return age_days >= max_age_days


def snapshot_prior_analyst() -> None:
    """Copy the current ANALYST_CACHE to PRIOR_ANALYST_CACHE as the rating-moves
    baseline -- but only when the prior is missing or >~6 days old. Overwriting
    it every build (the old behaviour) reset the baseline to 'current' each run,
    so moves only ever flashed for a single build. A stable ~weekly baseline
    lets target/rec changes actually accumulate and show. compute_rating_moves
    handles the missing-prior (first build) case."""
    if not ANALYST_CACHE.exists():
        return
    if not _analyst_snapshot_due(PRIOR_ANALYST_CACHE, datetime.now(timezone.utc).timestamp()):
        return   # keep the stable baseline
    try:
        PRIOR_ANALYST_CACHE.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ANALYST_CACHE, PRIOR_ANALYST_CACHE)
    except Exception as e:
        print(f"WARN couldn't snapshot prior analyst cache: {e}", file=sys.stderr)


def append_analyst_history(analyst: pd.DataFrame, today,
                           history_path: Path = ANALYST_HISTORY,
                           keep_days: int = RATING_HISTORY_KEEP_DAYS) -> pd.DataFrame:
    """Append today's analyst snapshot (target_mean + recommendation per ticker)
    to the rolling history parquet, replacing any existing same-day rows and
    pruning anything older than keep_days. The history is committed so the
    rolling rating-moves baseline survives stateless CI runs. Returns the updated
    long-form frame: [snapshot_date, ticker, target_mean, recommendation]."""
    today = pd.Timestamp(today).normalize()
    cols = ["target_mean", "recommendation"]
    out_cols = ["snapshot_date", "ticker"] + cols
    if analyst is not None and not analyst.empty:
        cur = analyst.reset_index()
        cur = cur.rename(columns={cur.columns[0]: "ticker"})
        for c in cols:
            if c not in cur.columns:
                cur[c] = pd.NA
        cur = cur[["ticker"] + cols].copy()
        cur.insert(0, "snapshot_date", today)
    else:
        cur = pd.DataFrame(columns=out_cols)
    if history_path.exists():
        try:
            hist = pd.read_parquet(history_path)
        except Exception:
            hist = pd.DataFrame(columns=out_cols)
    else:
        hist = pd.DataFrame(columns=out_cols)
    if not hist.empty:
        hist["snapshot_date"] = pd.to_datetime(hist["snapshot_date"]).dt.normalize()
        hist = hist[hist["snapshot_date"] != today]   # idempotent same-day replace
    combined = pd.concat([hist, cur], ignore_index=True)
    if not combined.empty:
        combined["snapshot_date"] = pd.to_datetime(combined["snapshot_date"]).dt.normalize()
        cutoff = today - pd.Timedelta(days=keep_days)
        combined = combined[combined["snapshot_date"] >= cutoff].reset_index(drop=True)
    history_path.parent.mkdir(parents=True, exist_ok=True)
    combined.to_parquet(history_path)
    return combined


def select_rating_baseline(history: pd.DataFrame, today,
                           window_days: int = RATING_WINDOW_DAYS):
    """Pick the rolling baseline ~window_days ago: the most recent snapshot on or
    before today-window_days, else the oldest available (ramp-up during the first
    ~2 weeks of history). Returns (baseline_date, baseline_df) with baseline_df
    ticker-indexed (target_mean + recommendation). Returns (None, empty) when the
    only snapshot is today's -- no usable baseline yet."""
    if history is None or history.empty:
        return None, pd.DataFrame()
    h = history.copy()
    h["snapshot_date"] = pd.to_datetime(h["snapshot_date"]).dt.normalize()
    today = pd.Timestamp(today).normalize()
    dates = sorted(pd.to_datetime(h["snapshot_date"].unique()))
    if not dates:
        return None, pd.DataFrame()
    cutoff = today - pd.Timedelta(days=window_days)
    eligible = [d for d in dates if d <= cutoff]
    baseline_date = max(eligible) if eligible else min(dates)
    if pd.Timestamp(baseline_date).normalize() == today:
        return None, pd.DataFrame()
    base = h[h["snapshot_date"] == baseline_date].drop(columns=["snapshot_date"])
    base = base.set_index("ticker")
    return pd.Timestamp(baseline_date), base


def seed_rating_history(prior_path: Path, today,
                        history_path: Path = ANALYST_HISTORY,
                        window_days: int = RATING_WINDOW_DAYS) -> bool:
    """One-time cold-start backfill: if there is no rolling history yet but a
    legacy prior-analyst baseline exists, seed it as a snapshot dated ~window_days
    ago so rating moves render immediately instead of staying blank for two weeks
    while the history accrues. Returns True if it seeded."""
    if history_path.exists() or not prior_path.exists():
        return False
    try:
        prior = pd.read_parquet(prior_path)
    except Exception:
        return False
    if prior.empty:
        return False
    seed_date = pd.Timestamp(today).normalize() - pd.Timedelta(days=window_days)
    append_analyst_history(prior, seed_date, history_path)
    # Record the seed date so the UI can flag this baseline as provisional (it's a
    # backdated copy of the legacy prior, not a real measurement taken on that day).
    try:
        RATING_SEED_META.parent.mkdir(parents=True, exist_ok=True)
        RATING_SEED_META.write_text(
            json.dumps({"seed_date": seed_date.strftime("%Y-%m-%d")}), encoding="utf-8")
    except Exception as e:
        print(f"WARN couldn't write rating seed meta: {e}", file=sys.stderr)
    return True


def rating_baseline_is_seeded(baseline_date, meta_path: Path = RATING_SEED_META) -> bool:
    """True when the selected rating baseline IS the cold-start seed snapshot (a
    backdated copy of the legacy prior, not a real measurement on that date). Lets
    render_rating_moves label it provisional instead of implying a real 2-week read.
    Once real daily snapshots age past the window, the baseline date no longer
    matches the seed and this returns False."""
    if baseline_date is None or not meta_path.exists():
        return False
    try:
        seed = json.loads(meta_path.read_text(encoding="utf-8")).get("seed_date")
    except Exception:
        return False
    return bool(seed) and pd.Timestamp(baseline_date).strftime("%Y-%m-%d") == seed


# Rating strength order (lower = more bullish). Used for direction + sorting.
_REC_RANK = {"strong_buy": 0, "buy": 1, "outperform": 1, "hold": 2,
             "neutral": 2, "underperform": 3, "sell": 3, "strong_sell": 4}

# No-coverage = weakest state (consistent with _rec_direction); used only for the
# magnitude math so a none<->X move has a sane rank distance.
_REC_RANK_NONE = 5
# Each _REC_RANK step ~= this many % for the cross-kind "biggest moves" sort.
_REC_STEP_PCT = 5.0

# Free-text / cross-source recommendation synonyms -> a key present in _REC_RANK.
# yfinance emits underscore keys, but other sources and analyst free-text use
# spaces, hyphens, or synonyms; mapping them here stops an unrecognized label
# from masquerading as a no-coverage ("none") transition (M9).
_REC_ALIASES = {
    "strong_buy": "strong_buy", "conviction_buy": "strong_buy", "top_pick": "strong_buy",
    "buy": "buy", "outperform": "outperform", "overweight": "buy", "accumulate": "buy",
    "moderate_buy": "buy", "add": "buy", "positive": "buy",
    "hold": "hold", "neutral": "neutral", "market_perform": "hold",
    "sector_perform": "hold", "peer_perform": "hold", "equal_weight": "hold",
    "in_line": "hold", "perform": "hold",
    "underperform": "underperform", "underweight": "sell", "moderate_sell": "sell",
    "reduce": "sell", "sell": "sell", "negative": "sell",
    "strong_sell": "strong_sell", "conviction_sell": "strong_sell",
}
_REC_NONE = {"", "none", "n/a", "na", "-", "—", "nan"}
_REC_UNKNOWN_SEEN: set = set()


def _norm_rec(r) -> str:
    """Normalize a recommendation to a canonical _REC_RANK key; the no-coverage
    sentinel -> ''. Handles spaced/hyphenated/synonym strings (M9) so an
    unrecognized label can't masquerade as a 'none' transition. Unknown strings
    are returned normalized (underscored) and logged once."""
    raw = str(r or "").strip().lower()
    if raw in _REC_NONE:
        return ""
    key = re.sub(r"[\s\-]+", "_", raw)
    if key in _REC_ALIASES:
        return _REC_ALIASES[key]
    # Substring fallback for free text ("strong buy rating", "sector outperform"):
    # longest alias first so "outperform" wins over "perform", etc.
    for alias in sorted(_REC_ALIASES, key=len, reverse=True):
        if alias in key:
            return _REC_ALIASES[alias]
    if key not in _REC_UNKNOWN_SEEN:
        _REC_UNKNOWN_SEEN.add(key)
        print(f"WARN unrecognized recommendation '{raw}' (treated as-is)", file=sys.stderr)
    return key


def _rec_rank_mag(r) -> int:
    """Rank for magnitude math: no-coverage = weakest (past strong_sell)."""
    rk = _REC_RANK.get(_norm_rec(r))
    return _REC_RANK_NONE if rk is None else rk


def _rec_move_magnitude(before, after) -> float:
    """Severity of a rec move as an abs-% equivalent, from _REC_RANK distance, so
    the global 'biggest moves first' sort can rank a strong_sell->strong_buy above
    a hold->buy nudge instead of tying every rec move at a constant (H7)."""
    return abs(_rec_rank_mag(after) - _rec_rank_mag(before)) * _REC_STEP_PCT


def _rec_direction(before, after) -> "str | None":
    """v2.7 #4: 'up' for an upgrade/initiation, 'down' for a downgrade/coverage
    drop, None for a lateral move (same rank, e.g. buy<->outperform).
    No-coverage ('' / 'none') is the weakest state: none->X reads as an upgrade,
    X->none as a downgrade."""
    b, a = _norm_rec(before), _norm_rec(after)
    if b == a:
        return None
    rb = _REC_RANK.get(b)   # None when no-coverage
    ra = _REC_RANK.get(a)
    if ra is None:          # coverage dropped
        return "down"
    if rb is None:          # initiation from no-coverage
        return "up"
    if ra < rb:
        return "up"         # rank decreased -> more bullish
    if ra > rb:
        return "down"
    return None             # same rank, different label -> lateral


def compute_rating_moves(prior_path: "Path | None",
                         current: pd.DataFrame,
                         min_target_pct: float = 5.0,
                         max_results: int = 200,
                         prior_df: "pd.DataFrame | None" = None) -> list[dict]:
    """T9: diff prior vs current analyst cache, surface material moves.

    A "move" is one of:
      - target_price: abs % change in target_mean >= min_target_pct
      - recommendation: recommendation string changed (e.g. hold -> buy)

    Each raw row: {ticker, kind, before, after, pct_change, abs_pct} plus the
    ticker's CURRENT context {cur_rec, cur_target} (v2.7 #4) so the display can
    show the recommendation alongside a target move and vice-versa. Big Brain
    consumes these raw per-kind rows (kind=="target"); render_rating_moves splits
    them into the Price-targets and Recommendations groups.
    A baseline may be supplied directly as ``prior_df`` (the v2.8 rolling-window
    path); otherwise it is read from ``prior_path``. Returns [] when there is no
    usable baseline (first build / empty history)."""
    if current is None or current.empty:
        return []
    if prior_df is not None:
        prior = prior_df
    elif prior_path is None or not prior_path.exists():
        return []
    else:
        try:
            prior = pd.read_parquet(prior_path)
        except Exception as e:
            print(f"WARN couldn't read prior analyst cache: {e}", file=sys.stderr)
            return []
    if prior is None or prior.empty:
        return []
    common = prior.index.intersection(current.index)
    moves: list[dict] = []
    for tkr in common:
        p_row, c_row = prior.loc[tkr], current.loc[tkr]
        p_tgt = p_row.get("target_mean")
        c_tgt = c_row.get("target_mean")
        cur_target = float(c_tgt) if (c_tgt is not None and pd.notna(c_tgt)) else None
        cur_rec = _norm_rec(c_row.get("recommendation"))
        # Target-price move
        if (p_tgt is not None and c_tgt is not None
                and pd.notna(p_tgt) and pd.notna(c_tgt)
                and float(p_tgt) > 0):
            pct = (float(c_tgt) / float(p_tgt) - 1) * 100
            if abs(pct) >= min_target_pct:
                moves.append({
                    "ticker": tkr, "kind": "target",
                    "before": float(p_tgt), "after": float(c_tgt),
                    "pct_change": pct, "abs_pct": abs(pct),
                    "cur_rec": cur_rec, "cur_target": cur_target,
                })
        # Recommendation move (no-coverage transitions included)
        p_rec, c_rec = _norm_rec(p_row.get("recommendation")), cur_rec
        # The feed often leaves the rating blank for a day or a week while targets
        # stay: that is a gap in the data, not coverage dropped or started.
        gap = ((not p_rec and p_tgt is not None and pd.notna(p_tgt))
               or (not c_rec and cur_target is not None))
        if p_rec != c_rec and (p_rec or c_rec) and not gap:
            moves.append({
                "ticker": tkr, "kind": "recommendation",
                "before": p_rec, "after": c_rec,
                "pct_change": 0.0, "abs_pct": _rec_move_magnitude(p_rec, c_rec),
                "cur_rec": cur_rec, "cur_target": cur_target,
            })
    moves.sort(key=lambda m: (-m["abs_pct"], m["ticker"]))
    return moves[:max_results]


# --------------------------------------------------------------------------
# Per-ticker news cache (modal "Recent news" section)
# --------------------------------------------------------------------------
# yfinance exposes per-ticker news via `Ticker(t).news`. Same 7-day TTL as
# the analyst cache so most builds reuse the parquet and only ~1 build/week
# does a fresh fetch across all tracked tickers.


def load_ticker_news_cache() -> pd.DataFrame:
    cols = ["items_json", "fetched_at"]
    if not TICKER_NEWS_CACHE.exists():
        return pd.DataFrame(columns=cols).rename_axis("ticker")
    df = pd.read_parquet(TICKER_NEWS_CACHE)
    if "fetched_at" in df.columns:
        df["fetched_at"] = pd.to_datetime(df["fetched_at"], utc=True)
    return df


def _parse_yf_news_item(raw) -> dict | None:
    """Normalize a single yfinance news item into ``{title, link, publisher,
    published}``. yfinance changed its news shape between releases:

    - **Old (flat):** ``{title, publisher, link, providerPublishTime}``
    - **New (nested under "content"):** ``{content: {title, provider:
      {displayName}, canonicalUrl: {url}, pubDate}}``

    Returns ``None`` if the item lacks a title or link.
    """
    if not isinstance(raw, dict):
        return None
    content = raw.get("content")
    if isinstance(content, dict):
        title = content.get("title")
        publisher = ((content.get("provider") or {}).get("displayName") or "").strip()
        link = None
        canonical = content.get("canonicalUrl")
        if isinstance(canonical, dict):
            link = canonical.get("url")
        if not link:
            click = content.get("clickThroughUrl")
            if isinstance(click, dict):
                link = click.get("url")
        published_raw = content.get("pubDate") or content.get("displayTime")
    else:
        title = raw.get("title")
        publisher = (raw.get("publisher") or "").strip()
        link = raw.get("link")
        ts = raw.get("providerPublishTime")
        if isinstance(ts, (int, float)):
            try:
                published_raw = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
            except (ValueError, OSError, OverflowError):
                published_raw = None
        else:
            published_raw = ts
    if not title or not link:
        return None
    return {
        "title":     str(title).strip(),
        "link":      str(link),
        "publisher": publisher,
        "published": str(published_raw) if published_raw else "",
    }


def fetch_ticker_news(tickers: list[str], cache: pd.DataFrame,
                      ttl_days: int = TICKER_NEWS_TTL_DAYS,
                      top_n: int = TICKER_NEWS_TOP_N) -> tuple[pd.DataFrame, set[str]]:
    """Per-ticker yfinance news with the same parquet-cache + per-row
    ``fetched_at`` TTL pattern as the analyst cache. Returns (cache, failed).

    v3.13.1: a failed fetch leaves the saved row and its date alone, so good
    headlines stay up and the ticker is asked again on the next build. An empty
    reply for a ticker that had headlines counts as a failure too (that is how
    Yahoo retiring an address first looks). After TICKER_NEWS_KEEP_DAYS without
    a successful fetch the row is dropped."""
    now = pd.Timestamp.now(tz="UTC")
    stale_cutoff = now - pd.Timedelta(days=ttl_days)
    empty_cutoff = now - pd.Timedelta(days=TICKER_NEWS_EMPTY_TTL_DAYS)
    has_items = lambda t: t in cache.index and cache.loc[t, "items_json"] not in (None, "", "[]")
    to_fetch: list[str] = []
    for t in tickers:
        if t not in cache.index:
            to_fetch.append(t)
        elif (pd.isna(cache.loc[t, "fetched_at"])
              or cache.loc[t, "fetched_at"] < (stale_cutoff if has_items(t) else empty_cutoff)):
            to_fetch.append(t)
    if not to_fetch:
        return cache, set()
    print(f"Fetching ticker news for {len(to_fetch)} ticker(s) "
          f"(parallel x4, TTL {ttl_days}d, top {top_n}/ticker)...", flush=True)

    def one(t: str):
        try:
            raw_items = yf.Ticker(t).news or []
            parsed: list[dict] = []
            # Parse a few extra in case some items lack title/link; stop at top_n.
            for it in raw_items[: top_n * 2]:
                p = _parse_yf_news_item(it)
                if p:
                    parsed.append(p)
                if len(parsed) >= top_n:
                    break
            return t, {
                "items_json": json.dumps(parsed, separators=(",", ":"), ensure_ascii=False),
                "fetched_at": now,
            }, None
        except Exception as e:
            print(f"  news fail {t}: {e}", file=sys.stderr)
            return t, None, str(e)

    rows = []
    failed: set[str] = set()
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {ex.submit(one, t): t for t in to_fetch}
        for i, fut in enumerate(as_completed(futures), 1):
            t, data, err = fut.result()
            if err is not None or (data["items_json"] == "[]" and has_items(t)):
                failed.add(t)
            else:
                rows.append({"ticker": t, **data})
            if i % 30 == 0 or i == len(to_fetch):
                print(f"  news: {i}/{len(to_fetch)}", flush=True)

    if failed:
        print(f"WARN ticker news: {len(failed)} of {len(to_fetch)} fetches failed; "
              f"saved headlines kept", file=sys.stderr)
    keep_cutoff = now - pd.Timedelta(days=TICKER_NEWS_KEEP_DAYS)
    expired = {t for t in failed if t in cache.index
               and not cache.loc[t, "fetched_at"] >= keep_cutoff}
    kept = cache.drop(index=[t for t in to_fetch
                             if t in cache.index and (t not in failed or t in expired)])
    new_df = pd.DataFrame(rows, columns=["ticker", "items_json", "fetched_at"]).set_index("ticker")
    combined = kept if new_df.empty else new_df if kept.empty else pd.concat([kept, new_df])
    combined = combined[~combined.index.duplicated(keep="last")].sort_index()
    TICKER_NEWS_CACHE.parent.mkdir(parents=True, exist_ok=True)
    try:
        combined.to_parquet(TICKER_NEWS_CACHE)
        print(f"  cached ticker news to {TICKER_NEWS_CACHE}", flush=True)
    except Exception as e:
        print(f"WARN couldn't cache ticker news: {e}", file=sys.stderr)
    return combined, failed


def normalize_currency(raw_ccy: str) -> tuple[str, float]:
    """yfinance sometimes returns pence/cents (GBp, GBX). Map to the major currency
    and a divisor (100 for pence, 1 otherwise)."""
    raw_ccy = (raw_ccy or "USD").strip()
    if raw_ccy in PENCE_CODES:
        return PENCE_CODES[raw_ccy], 100.0
    return raw_ccy, 1.0


def download_fx(pairs: list[str]) -> pd.DataFrame:
    """Download daily close for FX pair tickers like 'USDGBP=X', 'EURGBP=X'."""
    if not pairs:
        return pd.DataFrame()
    end = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
    try:
        data = yf.download(pairs, start=START_DATE, end=end,
                           auto_adjust=True, progress=False,
                           group_by="ticker", threads=True)
    except Exception as e:
        print(f"WARN FX download failed: {e}", file=sys.stderr)
        return pd.DataFrame()
    closes: dict[str, pd.Series] = {}
    for p in pairs:
        try:
            s = data[p]["Close"] if len(pairs) > 1 else data["Close"]
            if hasattr(s, "ndim") and s.ndim > 1:
                s = s.iloc[:, 0]
            if s.notna().any():
                closes[p] = s
            else:
                print(f"WARN no FX data for {p}", file=sys.stderr)
        except (KeyError, ValueError) as e:
            print(f"WARN FX miss for {p}: {e}", file=sys.stderr)
    df = pd.DataFrame(closes).sort_index()
    if not df.empty and df.index.tz is not None:
        df.index = df.index.tz_localize(None)
    return df


FX_FILL_LIMIT_DAYS = 7   # M4: max leading gap (rows) to back-fill an FX rate across


def convert_to_base(prices: pd.DataFrame, meta: pd.DataFrame,
                    fx: pd.DataFrame, base: str = BASE_CCY) -> pd.DataFrame:
    """Convert native-currency prices to base currency using daily FX rates.
    Returns a new DataFrame with the same shape but base-currency values.

    FX edge-fill (M4): ffill carries a rate forward over interior/trailing gaps
    (non-trading days); a BOUNDED bfill covers only a short start-of-series
    calendar misalignment. An *unbounded* bfill would fabricate a flat rate across
    a long pre-series gap -> biased early baseline. But NaN-ing those dates would
    drop an early-bought non-base ticker (build_positions consumes base prices),
    so for a genuine long leading gap we fall back to the earliest known rate WITH
    a warning -- visible and bounded, never silent, never dropped. A missing pair
    is likewise left in native units (its % return stays correct) rather than
    NaN'd out of the basket."""
    out = prices.copy()
    for tkr in prices.columns:
        raw_ccy = str(meta.loc[tkr, "currency"]) if tkr in meta.index else "USD"
        ccy, divisor = normalize_currency(raw_ccy)
        if divisor != 1.0:
            out[tkr] = out[tkr] / divisor
        if ccy == base:
            continue
        fx_key = f"{ccy}{base}=X"
        if fx_key not in fx.columns:
            print(f"WARN no FX series {fx_key}, leaving {tkr} as {ccy}", file=sys.stderr)
            continue
        raw_rate = fx[fx_key].reindex(out.index)
        rate = raw_rate.ffill().bfill(limit=FX_FILL_LIMIT_DAYS)
        # Any rate still NaN where a price exists = a leading gap longer than the
        # bound. Don't drop the position: fall back to the earliest known rate and
        # warn so the partial coverage (approximate early baseline) is visible.
        gap = rate.isna() & out[tkr].notna()
        if gap.any():
            earliest = raw_rate.dropna()
            if not earliest.empty:
                print(f"WARN {fx_key}: {int(gap.sum())} date(s) for {tkr} before FX "
                      f"coverage; using earliest rate (early baseline approximate)",
                      file=sys.stderr)
                rate = rate.fillna(float(earliest.iloc[0]))
        out[tkr] = out[tkr] * rate
    return out


BAD_ROW_FX_TOLERANCE = 0.05   # how closely a jump must match the dollar rate
BAD_ROW_UNIT_SLIP = 20.0      # a 20x one-row jump is a pence/pounds mix-up


def drop_bad_price_rows(ohlcv: pd.DataFrame, meta: pd.DataFrame,
                        fx: pd.DataFrame) -> tuple[pd.DataFrame, list[tuple[str, pd.Timestamp]]]:
    """Blank single rows that are in the wrong unit. Returns (frame, dropped rows).

    Yahoo sometimes gives one day of a UK listing in dollars (EQQQ.L 18 Dec 2026:
    52055 -> 66954 -> 52329, a jump equal to the dollar rate) or in pounds instead
    of pence. A row goes only when its size matches one of those two mix-ups AND
    the next close goes back, so genuine moves are kept. The newest row has no
    next close: a match is held back until tomorrow confirms or rejects it."""
    bad: list[tuple[str, pd.Timestamp]] = []
    if ohlcv is None or ohlcv.empty:
        return ohlcv, bad
    usd = None
    if fx is not None and "USDGBP=X" in getattr(fx, "columns", []):
        usd = (1.0 / fx["USDGBP=X"]).reindex(ohlcv.index).ffill().bfill()
    for t in sorted({c[0] for c in ohlcv.columns}):
        close = ohlcv[(t, "Close")].dropna()
        close = close[close > 0]
        raw_ccy = str(meta.loc[t, "currency"]) if t in meta.index else "USD"
        is_uk = normalize_currency(raw_ccy)[0] == "GBP"
        vals = close.to_numpy(dtype=float)
        good = vals[0] if len(vals) else 0.0     # last close that was not dropped
        for i in range(1, len(vals)):
            jumps = [vals[i] / good]
            if i + 1 < len(vals):
                jumps.append(vals[i] / vals[i + 1])
            slip = (all(j > BAD_ROW_UNIT_SLIP for j in jumps)
                    or all(j < 1 / BAD_ROW_UNIT_SLIP for j in jumps))
            in_dollars = False
            if is_uk and usd is not None:
                rate = float(usd.loc[close.index[i]])
                typical = float(np.prod(jumps)) ** (1 / len(jumps))
                in_dollars = (rate > 1.1 and min(jumps) > 1 + (rate - 1) / 2
                              and abs(typical / rate - 1) <= BAD_ROW_FX_TOLERANCE)
            if slip or in_dollars:
                bad.append((t, close.index[i]))
            else:
                good = vals[i]
    if not bad:
        return ohlcv, bad
    out = ohlcv.copy()
    for t, d in bad:
        out.loc[d, [c for c in out.columns if c[0] == t]] = np.nan
    return out, bad


def with_latest_prices(analyst: pd.DataFrame, closes: pd.DataFrame) -> pd.DataFrame:
    """Copy of an analyst frame whose ``current_price`` is the latest close.

    Analyst rows are cached for a week together with the price of that day, so
    target / current_price drifts as the stock moves. Both sides are in the
    listing's own unit; if they disagree by 20x or more the units differ and the
    stored price stays. An ``upside`` column, when present, is recomputed."""
    if (analyst is None or analyst.empty or closes is None or closes.empty
            or "current_price" not in analyst.columns):
        return analyst
    out = analyst.copy()
    for t in out.index.intersection(closes.columns):
        s = closes[t].dropna()
        if s.empty or float(s.iloc[-1]) <= 0:
            continue
        last, old = float(s.iloc[-1]), pd.to_numeric(out.at[t, "current_price"], errors="coerce")
        if pd.notna(old) and old > 0 and not (1 / 20 < last / old < 20):
            continue
        out.at[t, "current_price"] = last
        if "upside" in out.columns:
            tgt = pd.to_numeric(out.at[t, "target_mean"], errors="coerce")
            out.at[t, "upside"] = (tgt / last - 1) * 100 if pd.notna(tgt) and tgt > 0 else float("nan")
    return out


def ticker_currency(meta: pd.DataFrame, tkr: str) -> str:
    """Return the *normalized* currency (pence-codes mapped to major)."""
    raw = str(meta.loc[tkr, "currency"]) if tkr in meta.index else "USD"
    ccy, _ = normalize_currency(raw)
    return ccy


# --------------------------------------------------------------------------
# Returns / basket math
# --------------------------------------------------------------------------
def _baseline_price(series: pd.Series, baseline_date: pd.Timestamp) -> float | None:
    """Price on baseline_date, or nearest prior trading day."""
    s = series.dropna()
    sub = s.loc[:baseline_date]
    if sub.empty:
        return None
    return float(sub.iloc[-1])


def _synthesize_watchlist_transactions(watchlist: pd.DataFrame,
                                       prices: pd.DataFrame) -> pd.DataFrame:
    """Watchlist-only mode: treat each watched ticker as a single equal unit
    'held' from the start of its price window, so the normal positions pipeline
    renders per-ticker analytics and an equal-weight watchlist performance line —
    no real trades required."""
    if watchlist is None or watchlist.empty:
        return pd.DataFrame(columns=["ticker", "date", "action", "shares"])
    rows = []
    for tkr in watchlist.ticker.tolist():
        if tkr not in prices.columns:
            continue
        s = prices[tkr].dropna()
        if s.empty:
            continue
        rows.append({"ticker": tkr, "date": s.index[0], "action": "BUY", "shares": 1.0})
    return pd.DataFrame(rows, columns=["ticker", "date", "action", "shares"])


def _active_cycle_basis(txns: pd.DataFrame) -> "dict | None":
    """Average-cost basis for the ACTIVE trade cycle of one ticker — the current
    open lot, or the last closed cycle — splitting history at every FULL exit
    (running net units -> 0 after a SELL). SHARED by build_positions (table/modal)
    and compute_basket_mtm_series (hero chart) so both agree on a re-entered name's
    entry price + date (fixes the v2.9.4 table-vs-chart divergence). `txns` must be
    sorted by date and carry a numeric `price` column.

    Returns {avg_buy, avg_sell, first_buy_date, last_sell_date, closed}, or None
    when there are no usable buys.

    LIMITATION (forker note): cycle boundaries rely on SELL `shares` reflecting the
    real exit size so a full exit nets to 0. The author's snapshot guarantees this
    (full-exit SELLs carry the cycle's unit count). On a hand-rolled transactions.csv
    that logs 1 unit per row, a full exit recorded as a single SELL after several BUY
    rows won't net to 0, so the basis won't reset — log the exit with shares = units
    held, or use value mode with real quantities.
    """
    buys_all = txns[txns.action == "BUY"]
    if buys_all.empty:
        return None
    cycles: list[dict] = []
    cur_b: list[tuple] = []
    cur_s: list[tuple] = []
    net = 0.0
    for _r in txns.itertuples(index=False):
        _sh, _px = float(_r.shares), float(_r.price)
        if str(_r.action).upper() == "BUY":
            cur_b.append((_r.date, _sh, _px)); net += _sh
        else:
            cur_s.append((_r.date, _sh, _px)); net -= _sh
            if net <= 1e-6 and cur_b:            # position fully closed -> cycle boundary
                cycles.append({"buys": cur_b, "sells": cur_s})
                cur_b, cur_s, net = [], [], 0.0
    if cur_b or cur_s:
        cycles.append({"buys": cur_b, "sells": cur_s})
    active = cycles[-1] if cycles else {"buys": [], "sells": []}

    def _wavg(rws: list) -> float:
        tot = sum(sh for _, sh, _p in rws)
        return float(sum(sh * p for _, sh, p in rws) / tot) if tot > 0 else float("nan")

    raw_bought = float(buys_all.shares.sum())
    sells_all = txns[txns.action == "SELL"]
    raw_sold = float(sells_all.shares.sum())
    avg_buy = (_wavg(active["buys"]) if active["buys"]
               else float((buys_all.shares * buys_all.price).sum() / raw_bought))
    avg_sell = (_wavg(active["sells"]) if active["sells"]
                else (float((sells_all.shares * sells_all.price).sum() / raw_sold)
                      if raw_sold > 0 else float("nan")))
    first_buy_date = (pd.Timestamp(active["buys"][0][0]) if active["buys"]
                      else pd.Timestamp(buys_all.date.min()))
    last_sell_date = (pd.Timestamp(active["sells"][-1][0]) if active["sells"] else None)
    closed = str(txns.iloc[-1].action).upper() == "SELL"
    return {"avg_buy": avg_buy, "avg_sell": avg_sell,
            "first_buy_date": first_buy_date, "last_sell_date": last_sell_date,
            "closed": closed}


def build_positions(transactions: pd.DataFrame, prices: pd.DataFrame,
                    mode: str | None = None) -> pd.DataFrame:
    """Aggregate transactions into positions using average-cost accounting.

    Output column names mirror the old returns shape (baseline, baseline_date,
    latest, total_pct, ...) so the render layer keeps working; new columns
    (shares_held, status, total_invested, ...) extend the schema.

    ``mode`` (default = WEIGHT_MODE): "equal" collapses each position to one unit
    (privacy-driven, no monetary scale); "value" keeps real share quantities and
    capital-weights by shares x price.
    """
    if transactions.empty:
        return pd.DataFrame()
    mode = (mode or WEIGHT_MODE)
    latest_date = prices.index[-1]
    rows: list[dict] = []
    for tkr, txns in transactions.groupby("ticker"):
        if tkr not in prices.columns:
            print(f"WARN no price data for {tkr}, skipping", file=sys.stderr)
            continue
        ticker_series = prices[tkr].ffill().dropna()
        if ticker_series.empty:
            continue

        txns = txns.sort_values("date").copy()
        txns["price"] = _txn_prices(txns["date"], ticker_series)
        txns = txns.dropna(subset=["price"])
        if txns.empty:
            print(f"WARN {tkr}: price history starts after its trades, left out", file=sys.stderr)
            continue

        buys = txns[txns.action == "BUY"]
        sells = txns[txns.action == "SELL"]
        n_buys = int(len(buys))
        n_sells = int(len(sells))
        raw_bought = float(buys.shares.sum())    # raw row count (each row = 1 unit)
        raw_sold = float(sells.shares.sum())
        if raw_bought <= 0:
            continue

        # Cost basis from the ACTIVE trade cycle (current open lot or last closed
        # cycle), split at full exits — see _active_cycle_basis. Shared with the
        # hero-chart MTM so a re-entered name's entry can't disagree between the
        # table and the chart. Baseline/"held since" date = active cycle's first
        # buy, so the modal chart starts at the current lot.
        basis = _active_cycle_basis(txns)
        avg_buy_price = basis["avg_buy"]
        avg_sell_price = basis["avg_sell"]
        first_buy_date = basis["first_buy_date"]
        # Earliest buy across ALL cycles (independent of the active-cycle
        # baseline_date). The modal chart slices from here to draw the full
        # holding journey, while baseline/% stay anchored at the active cycle.
        first_acquired_date = pd.Timestamp(buys.date.min())
        last_action_date = pd.Timestamp(txns.date.max())
        latest = float(ticker_series.iloc[-1])

        # Transactional-recency rule: a position is "closed" when the most
        # recent trade row is a SELL, "open" otherwise. This is robust to
        # partial exits and to multiple open/close cycles on the same
        # ticker, where share-net math (e.g. shares_held > 0) would either
        # misclassify or require real per-row share quantities we don't have.
        last_action = str(txns.iloc[-1].action).upper()
        status = "closed" if last_action == "SELL" else "open"

        if mode == "value":
            # Capital weighting from real share quantities (shares x price). Only
            # meaningful when the source carries real sizes; on a 1-unit-per-row
            # source this degenerates to row-count x price (the KLAC artifact).
            total_bought = raw_bought
            total_sold = raw_sold
            shares_held = raw_bought - raw_sold
            total_invested = float((buys.shares * buys.price).sum())
            total_received = float((sells.shares * sells.price).sum()) if raw_sold > 0 else 0.0
            weight = total_invested if status == "open" else 0.0
        else:
            # v2.4 equal weight (default): collapse every position to ONE unit,
            # regardless of how many broker rows it carries. A stock split or
            # heavy scale-in (e.g. KLAC logged as 10 share-grants) must not
            # inflate this name's weight or, via cumulative-invested math, drag
            # the whole basket return down. Open = 1 unit held; closed = that
            # single unit sold. Raw counts (n_buys/n_sells) are display-only.
            total_bought = 1.0
            total_sold = 1.0 if status == "closed" else 0.0
            shares_held = 1.0 if status == "open" else 0.0
            total_invested = avg_buy_price            # per-unit cost basis (native ccy)
            total_received = avg_sell_price if status == "closed" else 0.0
            weight = 1.0 if status == "open" else 0.0

        realized_pnl = (avg_sell_price - avg_buy_price) * total_sold if total_sold > 0 else 0.0
        current_value = shares_held * latest
        current_cost = shares_held * avg_buy_price
        unrealized_pnl = current_value - current_cost

        if status == "open":
            total_pct = (latest / avg_buy_price - 1) * 100
        else:
            total_pct = (avg_sell_price / avg_buy_price - 1) * 100 if avg_buy_price > 0 else 0.0

        # Post-exit move (only meaningful for closed positions): how has the
        # stock moved since you sold? Positive = you missed gains (regret).
        # Negative = it tanked after you sold (a lucky escape).
        if status == "closed" and avg_sell_price > 0:
            post_exit_pct = (latest / avg_sell_price - 1) * 100
        else:
            post_exit_pct = float("nan")

        def pct_back(days: int) -> float:
            if status != "open":
                return float("nan")
            cutoff = latest_date - pd.Timedelta(days=days)
            sub = ticker_series.loc[:cutoff]
            if sub.empty:
                return float("nan")
            return (latest / float(sub.iloc[-1]) - 1) * 100

        ytd_cutoff = pd.Timestamp(f"{latest_date.year}-01-01")
        ytd_sub = ticker_series.loc[:ytd_cutoff]
        # Fall back to NaN (not avg_buy_price) when no prior-year data exists, so the
        # YTD column renders as `—` instead of a silently-wrong "return since buy".
        # Triggers only for tickers with <1y of price history (e.g. recent IPOs).
        ytd_ref = float(ytd_sub.iloc[-1]) if not ytd_sub.empty else float("nan")
        ytd_pct = (latest / ytd_ref - 1) * 100 if status == "open" and pd.notna(ytd_ref) and ytd_ref > 0 else float("nan")

        txn_list = [
            {
                "date": pd.Timestamp(r.date).strftime("%Y-%m-%d"),
                "action": str(r.action),
                "shares": float(r.shares),
                "price": float(r.price),
            }
            for r in txns.itertuples(index=False)
        ]

        rows.append({
            "ticker": tkr,
            "baseline": avg_buy_price,
            "baseline_date": first_buy_date,
            "latest": latest,
            "total_pct": total_pct,
            "1w_pct": pct_back(7),
            "1m_pct": pct_back(30),
            "3m_pct": pct_back(90),
            "ytd_pct": ytd_pct,
            "weight": weight,
            "shares_held": shares_held,
            "total_bought": total_bought,
            "total_sold": total_sold,
            "n_buys": n_buys,
            "n_sells": n_sells,
            "total_invested": total_invested,
            "total_received": total_received,
            "avg_buy_price": avg_buy_price,
            "avg_sell_price": avg_sell_price,
            "current_value": current_value,
            "current_cost": current_cost,
            "unrealized_pnl": unrealized_pnl,
            "realized_pnl": realized_pnl,
            "post_exit_pct": post_exit_pct,
            "status": status,
            "first_buy_date": first_buy_date,
            "first_acquired_date": first_acquired_date,
            "last_action_date": last_action_date,
            "n_transactions": len(txns),
            "transactions": txn_list,
        })
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows).set_index("ticker")


def _basket_mtm_capital_weighted(transactions: pd.DataFrame, p: pd.DataFrame,
                                 dates: pd.DatetimeIndex) -> pd.Series:
    """value-mode basket: % return on cumulative capital deployed, marking held
    shares to market and counting realized sell cash so closing a winner doesn't
    drop the line. Needs real share quantities to be meaningful."""
    cum_invested = pd.Series(0.0, index=dates)
    cum_value = pd.Series(0.0, index=dates)
    for tkr, txns in transactions.groupby("ticker"):
        if tkr not in p.columns:
            continue
        s = p[tkr]
        txns = txns.sort_values("date").copy()
        txns["price"] = _txn_prices(txns["date"], s)
        txns = txns.dropna(subset=["price"])
        snapped = []
        for _, row in txns.iterrows():
            snap = _snap_to_trading(pd.Timestamp(row["date"]), dates)
            if snap is None:
                continue
            snapped.append({"date": snap, "action": row["action"],
                            "shares": row["shares"], "price": row["price"]})
        if not snapped:
            continue
        snap_df = pd.DataFrame(snapped)
        sign = snap_df.action.map({"BUY": 1, "SELL": -1})
        active_shares = (sign * snap_df.shares).groupby(snap_df.date).sum() \
            .reindex(dates).fillna(0).cumsum()
        buys = snap_df[snap_df.action == "BUY"]
        cum_buy = ((buys.shares * buys.price).groupby(buys.date).sum()
                   .reindex(dates).fillna(0).cumsum()
                   if not buys.empty else pd.Series(0.0, index=dates))
        sells = snap_df[snap_df.action == "SELL"]
        cum_sell = ((sells.shares * sells.price).groupby(sells.date).sum()
                    .reindex(dates).fillna(0).cumsum()
                    if not sells.empty else pd.Series(0.0, index=dates))
        cum_invested = cum_invested.add(cum_buy, fill_value=0)
        cum_value = cum_value.add((active_shares * s).fillna(0) + cum_sell, fill_value=0)
    return ((cum_value / cum_invested.replace(0, np.nan)) - 1).fillna(0) * 100


def compute_basket_mtm_series(transactions: pd.DataFrame, prices: pd.DataFrame,
                              mode: str | None = None) -> pd.Series:
    """Daily basket return (%).

    Default (``mode="equal"``, v2.4): every position counts once, no matter how
    many transaction rows or how much capital it carries. Each ticker's return
    series is rebased to its average buy price and frozen at the realized return
    once closed (so closing a winner doesn't drop the line); the basket at date t
    is the mean across positions active by t — a "how have my picks done, on
    average" line no split / scale-in can distort.

    ``mode="value"`` instead capital-weights by real share quantities (see
    :func:`_basket_mtm_capital_weighted`).
    """
    if transactions.empty:
        return pd.Series(dtype=float)
    mode = (mode or WEIGHT_MODE)
    p = prices.ffill()
    dates = p.index
    if mode == "value":
        return _basket_mtm_capital_weighted(transactions, p, dates)
    contribs: list[pd.Series] = []   # per-position return %, NaN before entry

    for tkr, txns in transactions.groupby("ticker"):
        if tkr not in p.columns:
            continue
        s = p[tkr]
        ser = s.dropna()
        if ser.empty:
            continue
        txns = txns.sort_values("date").copy()
        txns["price"] = _txn_prices(txns["date"], ser)
        txns = txns.dropna(subset=["price"])
        # v2.9.4: use the SAME active-cycle basis as build_positions so a re-entered
        # name's entry price + date match the holdings table + modal exactly. (This
        # previously used an all-time unweighted mean of every buy + the all-time
        # first-buy date -> the chart and table disagreed for rebought names.)
        basis = _active_cycle_basis(txns)
        if basis is None or not (basis["avg_buy"] > 0):
            continue
        avg_buy = basis["avg_buy"]
        entry = _snap_to_trading(basis["first_buy_date"], dates)
        if entry is None:
            continue

        # Mark-to-market return relative to this position's average buy price.
        r = (s / avg_buy - 1.0) * 100.0
        if basis["closed"] and basis["last_sell_date"] is not None:
            exit_date = _snap_to_trading(basis["last_sell_date"], dates)
            if exit_date is not None:
                realized = (basis["avg_sell"] / avg_buy - 1.0) * 100.0
                r.loc[r.index >= exit_date] = realized   # freeze at realized return
        r.loc[r.index < entry] = np.nan                  # not in the basket before entry
        contribs.append(r)

    if not contribs:
        return pd.Series(0.0, index=dates)
    # Equal-weight: mean across the positions that are active on each date.
    basket = pd.concat(contribs, axis=1).mean(axis=1, skipna=True)
    return basket.fillna(0.0)


def compute_benchmark_series(bench: pd.Series, start_date: pd.Timestamp) -> pd.Series:
    if bench.empty:
        return pd.Series(dtype=float)
    s = bench.ffill()
    sub = s.loc[:start_date]
    base = float(sub.iloc[-1]) if not sub.empty else float(s.iloc[0])
    rebased = (s / base - 1) * 100
    return rebased.loc[start_date:]


def compute_rolling_alpha(basket: pd.Series, bench: pd.Series,
                          window_days: int = 30) -> pd.Series:
    """Trailing-window excess return of basket over benchmark, in percentage
    points. Both inputs are cumulative-% series indexed by date. For each
    date t, returns (basket[t] - basket[t - W]) - (bench[t] - bench[t - W]),
    aligned via outer-merge then forward-filled so the two series share a
    common daily index even when one is missing trading days the other has."""
    if basket.empty or bench.empty:
        return pd.Series(dtype=float)
    df = pd.concat([basket.rename("b"), bench.rename("s")], axis=1).sort_index()
    df = df.ffill().dropna()
    if len(df) < window_days + 1:
        return pd.Series(dtype=float)
    b_window = df["b"] - df["b"].shift(window_days)
    s_window = df["s"] - df["s"].shift(window_days)
    return (b_window - s_window).dropna()


def compute_drawdown_series(basket: pd.Series) -> pd.Series:
    """v1.8 T5: peak-to-trough drawdown at each date, in percent (<= 0).

    Converts the cumulative-% basket series into a growth multiplier, tracks the
    running peak, and returns (mult / running_peak - 1) * 100. A value of -5.2
    means "at this date, the basket was 5.2% below its prior peak". Series is
    indexed by the same dates as the input basket.
    """
    if basket.empty:
        return pd.Series(dtype=float)
    mult = 1 + basket / 100.0
    running_peak = mult.cummax()
    return (mult / running_peak - 1) * 100


def _date_fraction(d, start, end) -> float:
    """v2.7 #6: fraction in [0,1] of date `d` across the [start, end] domain,
    clamped. Returns 0.0 for a zero/negative span. Used so the alpha + drawdown
    sparklines map x by *calendar date* over the main chart's full date span
    (basket start -> today) — a date then lands at the same x in all three,
    instead of each series stretching its own length across the full width."""
    span = end - start
    span_s = span.total_seconds() if hasattr(span, "total_seconds") else float(span)
    if span_s <= 0:
        return 0.0
    cur = d - start
    cur_s = cur.total_seconds() if hasattr(cur, "total_seconds") else float(cur)
    f = cur_s / span_s
    return 0.0 if f < 0 else (1.0 if f > 1 else f)


def compute_signals(prices: pd.DataFrame) -> pd.DataFrame:
    """Compute a compact technical-analysis signal per ticker.

    Uses 12M high/low proximity, 50/200-day moving-average position, and
    1M/3M momentum to classify each name into a single label + detail line.
    """
    rows = []
    for tkr in prices.columns:
        s = prices[tkr].ffill().dropna()
        if s.empty or len(s) < 30:
            rows.append({"ticker": tkr, "signal": "—", "tone": "neutral",
                         "detail": "", "m12_high": float("nan"), "m12_low": float("nan")})
            continue
        latest = float(s.iloc[-1])
        m12 = s.tail(252)  # ~12 months trading days
        m12_high = float(m12.max())
        m12_low = float(m12.min())
        pct_from_high = (latest / m12_high - 1) * 100  # <= 0
        pct_from_low = (latest / m12_low - 1) * 100    # >= 0
        ma50 = float(s.tail(50).mean()) if len(s) >= 50 else latest
        ma200 = float(s.tail(200).mean()) if len(s) >= 200 else latest
        s3m = s.tail(63)
        s1m = s.tail(21)
        mom_3m = (latest / float(s3m.iloc[0]) - 1) * 100 if len(s3m) >= 2 else 0.0
        mom_1m = (latest / float(s1m.iloc[0]) - 1) * 100 if len(s1m) >= 2 else 0.0

        # Priority cascade — most informative first
        if pct_from_high >= -2.5:
            signal, tone = "Near 12M high", "pos"
            detail = f"{pct_from_high:.0f}% off high"
        elif pct_from_low <= 2.5:
            signal, tone = "Near 12M low", "neg"
            detail = f"+{pct_from_low:.0f}% off low"
        elif latest > ma50 > ma200 and mom_3m > 8:
            signal, tone = "Strong uptrend", "pos"
            detail = f"3M {mom_3m:+.0f}% · above 50/200 DMA"
        elif latest < ma50 < ma200 and mom_3m < -8:
            signal, tone = "Strong downtrend", "neg"
            detail = f"3M {mom_3m:+.0f}% · below 50/200 DMA"
        elif mom_1m > 6 and mom_3m < 0:
            signal, tone = "Bouncing", "pos"
            detail = f"1M {mom_1m:+.0f}% · 3M {mom_3m:+.0f}%"
        elif mom_1m < -6 and mom_3m > 0:
            signal, tone = "Pullback", "neg"
            detail = f"1M {mom_1m:+.0f}% · 3M {mom_3m:+.0f}%"
        elif latest > ma200 and mom_3m > 0:
            signal, tone = "Trending up", "pos"
            detail = f"3M {mom_3m:+.0f}% · above 200 DMA"
        elif latest < ma200 and mom_3m < 0:
            signal, tone = "Trending down", "neg"
            detail = f"3M {mom_3m:+.0f}% · below 200 DMA"
        elif abs(mom_3m) < 4:
            signal, tone = "Consolidating", "neutral"
            detail = f"3M {mom_3m:+.0f}% · range-bound"
        else:
            signal, tone = "Mixed", "neutral"
            detail = f"3M {mom_3m:+.0f}% · 1M {mom_1m:+.0f}%"

        rows.append({"ticker": tkr, "signal": signal, "tone": tone,
                     "detail": detail, "m12_high": m12_high, "m12_low": m12_low})
    return pd.DataFrame(rows).set_index("ticker")


# --------------------------------------------------------------------------
# Quant signals (modal "Quant signals" sub-row)
# --------------------------------------------------------------------------
# Surface five per-stock metrics derived from full OHLCV history:
#   - sma200_dist_pct : distance from 200-day SMA (long-term trend health)
#   - atr14_*         : 14-day Wilder ATR (stop-loss sizing)
#   - rsi14           : 14-day Wilder RSI (overbought / oversold)
#   - range52w_pct    : where today's price sits in the 52-week range
#   - vol_ratio       : today's volume vs 63-day average (move confirmation)
# All NaN-safe — partial history (e.g. brand-new IPOs without 200 days) yields
# NaN and renders as a dim em-dash in the modal.


def _wilder_atr_last(high: pd.Series, low: pd.Series,
                     close: pd.Series, period: int = 14) -> float:
    """Last value of the 14-day Wilder ATR. NaN if insufficient history."""
    df = pd.concat({"h": high, "l": low, "c": close}, axis=1).dropna()
    if len(df) < period + 1:
        return float("nan")
    prev_close = df["c"].shift(1)
    tr = pd.concat([
        (df["h"] - df["l"]).abs(),
        (df["h"] - prev_close).abs(),
        (df["l"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    # Wilder smoothing == EMA with alpha = 1/period.
    atr = tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    return float(atr.iloc[-1]) if not atr.empty else float("nan")


def _wilder_rsi_last(close: pd.Series, period: int = 14) -> float:
    """Last value of the 14-day Wilder RSI (0-100). NaN if insufficient history."""
    c = close.dropna()
    if len(c) < period + 1:
        return float("nan")
    delta = c.diff()
    gains = delta.clip(lower=0)
    losses = (-delta).clip(lower=0)
    avg_gain = gains.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    avg_loss = losses.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0, float("nan"))
    rsi = 100 - (100 / (1 + rs))
    return float(rsi.iloc[-1]) if not rsi.empty and pd.notna(rsi.iloc[-1]) else float("nan")


def compute_quant_metrics(ohlcv_native: pd.DataFrame, fx: pd.DataFrame,
                          meta: pd.DataFrame) -> pd.DataFrame:
    """Per-ticker quant metrics derived from native-currency OHLCV.

    Returns a DataFrame indexed by ticker with columns:
        sma200_dist_pct, atr14_native, atr14_gbp, atr14_pct,
        rsi14, range52w_pct, vol_ratio
    NaN where the underlying window can't be filled (e.g. <200 days history,
    or no FX rate available to convert ATR into base currency).
    """
    if ohlcv_native is None or ohlcv_native.empty:
        return pd.DataFrame()

    # MultiIndex columns: gather every unique ticker.
    tickers = sorted({t for (t, _) in ohlcv_native.columns})

    # Latest FX rate per currency-pair series, e.g. 'USDGBP=X' -> 0.78.
    fx_last: dict[str, float] = {}
    if fx is not None and not fx.empty:
        for col in fx.columns:
            s = fx[col].dropna()
            if not s.empty:
                fx_last[col] = float(s.iloc[-1])

    rows = []
    for t in tickers:
        try:
            close = ohlcv_native[(t, "Close")].dropna()
            high = ohlcv_native[(t, "High")]
            low = ohlcv_native[(t, "Low")]
            volume = ohlcv_native[(t, "Volume")].dropna()
        except KeyError:
            continue
        if close.empty:
            continue
        last_close = float(close.iloc[-1])

        # --- 200-day SMA distance ---------------------------------------
        sma200_dist = float("nan")
        if len(close) >= 200 and last_close == last_close:
            sma200 = float(close.tail(200).mean())
            if sma200 > 0:
                sma200_dist = (last_close / sma200 - 1) * 100

        # --- 52-week range position -------------------------------------
        range52w = float("nan")
        if len(close) >= 60:  # at least a few months of data
            window = close.tail(252)
            hi = float(window.max())
            lo = float(window.min())
            if hi > lo:
                range52w = (last_close - lo) / (hi - lo) * 100

        # --- ATR (Wilder, 14d) ------------------------------------------
        atr_native = _wilder_atr_last(high, low, close, period=14)
        atr_pct = float("nan")
        atr_gbp = float("nan")
        if atr_native == atr_native and last_close > 0:
            atr_pct = (atr_native / last_close) * 100
            raw_ccy = str(meta.loc[t, "currency"]) if t in meta.index else "USD"
            ccy, divisor = normalize_currency(raw_ccy)
            atr_in_major = atr_native / divisor if divisor else atr_native
            if ccy == BASE_CCY:
                atr_gbp = atr_in_major
            else:
                fx_key = f"{ccy}{BASE_CCY}=X"
                if fx_key in fx_last:
                    atr_gbp = atr_in_major * fx_last[fx_key]

        # --- RSI (Wilder, 14d) ------------------------------------------
        rsi14 = _wilder_rsi_last(close, period=14)

        # --- Volume ratio (today vs 63-day mean) ------------------------
        vol_ratio = float("nan")
        if len(volume) >= 5:
            last_vol = float(volume.iloc[-1])
            avg_vol = float(volume.tail(63).mean())
            if avg_vol > 0:
                vol_ratio = last_vol / avg_vol

        rows.append({
            "ticker": t,
            "sma200_dist_pct": sma200_dist,
            "atr14_native": atr_native,
            "atr14_gbp": atr_gbp,
            "atr14_pct": atr_pct,
            "rsi14": rsi14,
            "range52w_pct": range52w,
            "vol_ratio": vol_ratio,
        })

    return pd.DataFrame(rows).set_index("ticker") if rows else pd.DataFrame()


def compute_contributors(returns_df: pd.DataFrame) -> pd.DataFrame:
    """Contribution in percentage points to the equal-weight basket return."""
    in_basket = returns_df[returns_df.weight > 0].copy()
    total_w = in_basket.weight.sum()
    if total_w == 0:
        in_basket["contribution_pp"] = 0.0
    else:
        in_basket["contribution_pp"] = (in_basket.weight * in_basket.total_pct) / total_w
    return in_basket.sort_values("contribution_pp", ascending=False)


# --------------------------------------------------------------------------
# Basket diversification (pairwise correlations of open positions)
# --------------------------------------------------------------------------
# A portfolio-level lens nothing else in the dashboard covers: are the open
# positions independent bets or expressions of the same trade? Lower average
# pairwise correlation = more diversified; higher = redundant exposure.
#
# Correlations are computed on **native-currency daily returns** (FX would
# add a spurious common factor across all non-GBP names). 6-month lookback
# is the equity-research default — long enough to be stable, short enough
# to reflect the current regime.

_DIV_HIST_EDGES = [-1.0, -0.75, -0.5, -0.25, 0.0, 0.25, 0.5, 0.75, 1.0]


def compute_basket_correlation(returns: pd.DataFrame, prices_native: pd.DataFrame,
                               lookback_days: int = 126,
                               min_periods: int = 30) -> dict | None:
    """Pairwise correlation summary across currently-open positions.

    Returns ``None`` when fewer than two open positions have usable history.
    Otherwise a dict containing:
        ``n_positions``, ``n_pairs``, ``lookback_days``,
        ``avg_corr`` (mean of upper-triangle pairwise correlations),
        ``most_correlated``  (list of {a, b, corr}: top 3 pairs by correlation),
        ``best_diversifiers`` (list of {ticker, avg_corr}: lowest mean
                               correlation with every other open position),
        ``histogram`` (list of {min, max, count} buckets).
    """
    if returns.empty or prices_native.empty:
        return None
    open_tickers = sorted(returns[returns.status == "open"].index.tolist())
    available = [t for t in open_tickers if t in prices_native.columns]
    if len(available) < 2:
        return None
    sub = prices_native[available].tail(lookback_days)
    daily_ret = sub.pct_change().dropna(how="all")
    if daily_ret.empty:
        return None
    # Pandas .corr() does pairwise NaN handling for free; min_periods guards
    # against tiny-overlap noise (e.g. a position only ~10 days old).
    corr = daily_ret.corr(min_periods=min_periods)

    # Upper triangle: every unique unordered pair, no self-correlations.
    pairs: list[tuple[str, str, float]] = []
    cols = corr.columns.tolist()
    for i in range(len(cols)):
        for j in range(i + 1, len(cols)):
            v = corr.iat[i, j]
            if pd.notna(v):
                pairs.append((cols[i], cols[j], float(v)))
    if not pairs:
        return None

    avg_corr = sum(p[2] for p in pairs) / len(pairs)
    most_correlated = sorted(pairs, key=lambda p: p[2], reverse=True)[:3]

    # Best diversifiers: per-ticker mean of its (non-self) correlations.
    div_scores: list[tuple[str, float]] = []
    for t in corr.index:
        row = corr.loc[t].drop(t).dropna()
        if not row.empty:
            div_scores.append((t, float(row.mean())))
    best_diversifiers = sorted(div_scores, key=lambda x: x[1])[:3]

    # Histogram (8 buckets of width 0.25, spanning [-1, 1]).
    vals = np.array([p[2] for p in pairs], dtype=float)
    counts, _ = np.histogram(vals, bins=_DIV_HIST_EDGES)
    histogram = [
        {"min": _DIV_HIST_EDGES[i], "max": _DIV_HIST_EDGES[i + 1], "count": int(counts[i])}
        for i in range(len(counts))
    ]
    return {
        "n_positions": len(available),
        "n_pairs": len(pairs),
        "lookback_days": lookback_days,
        "avg_corr": float(avg_corr),
        "most_correlated": [{"a": a, "b": b, "corr": c} for (a, b, c) in most_correlated],
        "best_diversifiers": [{"ticker": t, "avg_corr": v} for (t, v) in best_diversifiers],
        "histogram": histogram,
        # T14: full pair list so JS can filter by correlation bucket when the
        # user clicks a histogram bar. Sorted by abs(corr) desc -- most
        # diagnostic pairs first within each bucket.
        "all_pairs": sorted(
            [{"a": a, "b": b, "corr": c} for (a, b, c) in pairs],
            key=lambda p: abs(p["corr"]),
            reverse=True,
        ),
    }


# --------------------------------------------------------------------------
# SVG sparkline helper
# --------------------------------------------------------------------------
def sparkline_svg(values: list[float], width: int, height: int,
                  *, color_class: str, gradient_id: str | None = None,
                  show_zero: bool = False) -> str:
    if not values or len(values) < 2:
        return f'<svg viewBox="0 0 {width} {height}" class="sparkline {color_class}"></svg>'
    n = len(values)
    vmin, vmax = min(values), max(values)
    span = vmax - vmin or 1
    pad = 2.0
    pts = []
    for i, v in enumerate(values):
        x = (i / (n - 1)) * (width - 2 * pad) + pad
        y = height - pad - ((v - vmin) / span) * (height - 2 * pad)
        pts.append((x, y))
    pl = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)

    fill_layer = ""
    if gradient_id:
        area_d = (
            f"M {pts[0][0]:.1f},{height - pad:.1f} "
            + " ".join(f"L {x:.1f},{y:.1f}" for x, y in pts)
            + f" L {pts[-1][0]:.1f},{height - pad:.1f} Z"
        )
        fill_layer = f'<path d="{area_d}" fill="url(#{gradient_id})"/>'

    zero_layer = ""
    if show_zero and vmin <= 0 <= vmax:
        zero_y = height - pad - ((0 - vmin) / span) * (height - 2 * pad)
        zero_layer = (
            f'<line x1="{pad:.1f}" y1="{zero_y:.1f}" x2="{width - pad:.1f}" y2="{zero_y:.1f}" '
            f'stroke="rgba(255,255,255,0.12)" stroke-width="0.5" stroke-dasharray="2 3"/>'
        )

    return (
        f'<svg viewBox="0 0 {width} {height}" preserveAspectRatio="none" class="sparkline {color_class}">'
        f'{fill_layer}{zero_layer}'
        f'<polyline points="{pl}" fill="none" stroke="currentColor" stroke-width="1.5" '
        f'stroke-linejoin="round" stroke-linecap="round"/>'
        f'</svg>'
    )


# --------------------------------------------------------------------------
# Render fragments
# --------------------------------------------------------------------------
def _cls(v: float) -> str:
    return "pos" if (v is not None and v >= 0) else "neg"


def _pct_cell(v: float, dim_mobile: bool = False) -> str:
    """Format a percentage cell with NaN safety (NaN -> em-dash)."""
    cls_mobile = " dim-mobile" if dim_mobile else ""
    if v is None or (isinstance(v, float) and v != v):  # NaN check
        return f'<td class="num dim{cls_mobile}" data-v="0">&mdash;</td>'
    return f'<td class="num {_cls(v)}{cls_mobile}" data-v="{v:.4f}">{v:+.2f}%</td>'


def _esc(s: str) -> str:
    # Escapes &, <, > AND quotes — so the result is safe in BOTH text and
    # attribute context (title="...", href="..."). & must be replaced first.
    return ((str(s) if s is not None else "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&#39;"))


def safe_url(u) -> str:
    """HTML-attribute-safe href, but ONLY for http(s) URLs — anything else
    (javascript:, data:, relative junk) collapses to '#'. News/cite links come
    from untrusted RSS feeds + the Cloudflare Worker, where entity-escaping alone
    leaves a `javascript:` scheme clickable (it has no <>&" to escape)."""
    s = (str(u) if u is not None else "").strip()
    low = s.lower()
    if low.startswith("http://") or low.startswith("https://"):
        return _esc(s)
    return "#"


def _json_for_script(obj, **kw) -> str:
    """json.dumps hardened for embedding INSIDE a <script> tag: escapes '</' so a
    string value containing the literal '</script>' can't terminate the element
    early (standard JSON-in-HTML hardening that json.dumps does NOT do). Use for
    every inline payload; the fetched sidecar payload.json doesn't need it."""
    # v3.8.2: also break "<!--" -- "<!--<script" in a string would put the HTML
    # parser in the script-data-double-escaped state and swallow our </script>.
    return json.dumps(obj, **kw).replace("</", "<\\/").replace("<!--", "<\\!--")


def render_svg_defs() -> str:
    return """<svg width="0" height="0" style="position:absolute" aria-hidden="true">
  <defs>
    <linearGradient id="grad-up" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#34d399" stop-opacity="0.38"/>
      <stop offset="100%" stop-color="#34d399" stop-opacity="0.02"/>
    </linearGradient>
    <linearGradient id="grad-down" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#f87171" stop-opacity="0.38"/>
      <stop offset="100%" stop-color="#f87171" stop-opacity="0.02"/>
    </linearGradient>
    <linearGradient id="grad-up-lg" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#34d399" stop-opacity="0.32"/>
      <stop offset="100%" stop-color="#34d399" stop-opacity="0.01"/>
    </linearGradient>
    <linearGradient id="grad-down-lg" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#f87171" stop-opacity="0.32"/>
      <stop offset="100%" stop-color="#f87171" stop-opacity="0.01"/>
    </linearGradient>
    <linearGradient id="grad-amber-lg" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#f59e0b" stop-opacity="0.32"/>
      <stop offset="100%" stop-color="#f59e0b" stop-opacity="0.01"/>
    </linearGradient>
  </defs>
</svg>"""


def _industry_label(meta: pd.DataFrame, tkr: str) -> str:
    if tkr not in meta.index:
        return ""
    industry = str(meta.loc[tkr, "industry"] or "")
    if not industry:
        industry = str(meta.loc[tkr, "sector"] or "")
    return industry


def render_table(returns: pd.DataFrame, weekly: pd.DataFrame, meta: pd.DataFrame,
                 signals: pd.DataFrame, analyst: pd.DataFrame | None = None) -> str:
    rows = []
    for tkr, r in returns.iterrows():
        if tkr in weekly.columns:
            s = weekly[tkr].dropna()
            rebased = ((s / s.iloc[0] - 1) * 100).tolist() if not s.empty else []
        else:
            rebased = []
        color_class = "up" if r.total_pct >= 0 else "down"
        spark = sparkline_svg(rebased, 90, 28, color_class=color_class, gradient_id=f"grad-{color_class}")
        industry = _esc(_industry_label(meta, tkr))
        ccy = ticker_currency(meta, tkr)
        ccy_badge = (
            f'<span class="badge-ccy" title="Listed in {ccy}">{ccy}</span>'
            if ccy != BASE_CCY else ""
        )
        weight_badge = (
            f'<span class="badge-weight" title="1 equal-weight unit '
            f'&middot; {r.n_buys} buys, {r.n_sells} sells">1 u</span>'
            if r.status == "open" else
            '<span class="badge-closed" title="Position closed">CLOSED</span>'
        )
        # Purchase columns — show actual avg buy price + first buy date for
        # every position (open and closed alike — closed positions DID buy
        # at some price, even if they no longer hold shares).
        if pd.notna(r.baseline) and r.baseline > 0:
            cost_cell = (f'<td class="num dim-mobile" data-v="{r.baseline:.4f}">'
                         f'{BASE_SYMBOL}{r.baseline:,.2f}</td>')
            date_cell = (f'<td class="num purchased dim-mobile" data-v="{r.baseline_date.value}">'
                         f'{r.baseline_date.strftime("%d %b %y")}</td>')
        else:
            cost_cell = '<td class="num dim dim-mobile" data-v="0">&mdash;</td>'
            date_cell = '<td class="num dim purchased dim-mobile" data-v="0">&mdash;</td>'

        # Signal cell
        if tkr in signals.index:
            sig = signals.loc[tkr]
            sig_cell = (f'<td class="t-signal sig-{sig.tone}" data-v="{_esc(sig.signal)}">'
                        f'<div class="sig-main">{_esc(sig.signal)}</div>'
                        f'<div class="sig-detail">{_esc(sig.detail)}</div>'
                        f'</td>')
        else:
            sig_cell = '<td class="t-signal dim" data-v="">&mdash;</td>'

        # Post-exit cell: only populated for closed positions. Shows how the
        # stock moved since you sold (regret if up, lucky escape if down).
        post_exit_val = r.get("post_exit_pct", float("nan")) if hasattr(r, "get") else \
                        (r["post_exit_pct"] if "post_exit_pct" in r.index else float("nan"))
        if r.status == "closed" and pd.notna(post_exit_val):
            cls = "pos" if post_exit_val >= 0 else "neg"
            post_exit_cell = (
                f'<td class="num post-exit {cls} dim-mobile" data-v="{post_exit_val:.4f}">'
                f'{post_exit_val:+.2f}%</td>'
            )
        else:
            post_exit_cell = '<td class="num post-exit dim dim-mobile" data-v="0">&mdash;</td>'

        # Analyst cells — target, upside %, recommendation + analyst count.
        # All three are em-dashed when the ticker has no analyst coverage
        # (small caps, recent IPOs, some non-US tickers).
        a_target_cell = '<td class="num t-target dim dim-mobile" data-v="0">&mdash;</td>'
        a_upside_cell = '<td class="num t-upside dim dim-mobile" data-v="0">&mdash;</td>'
        a_rec_cell    = '<td class="t-rec dim" data-v="">&mdash;</td>'
        if analyst is not None and not analyst.empty and tkr in analyst.index:
            a = analyst.loc[tkr]
            target_native = a.get("target_mean")
            cur_native = a.get("current_price")
            if (target_native is not None and pd.notna(target_native) and target_native > 0
                and cur_native is not None and pd.notna(cur_native) and cur_native > 0):
                # Apply the same pence-to-major divisor used elsewhere so the
                # display matches the rest of the row (also native ccy).
                raw_ccy = str(meta.loc[tkr, "currency"]) if tkr in meta.index else "USD"
                _, divisor = normalize_currency(raw_ccy)
                t_major = float(target_native) / divisor
                upside = (float(target_native) / float(cur_native) - 1) * 100
                ccy_sym = CCY_SYMBOLS.get(ticker_currency(meta, tkr), "")
                a_target_cell = (f'<td class="num t-target dim-mobile" data-v="{t_major:.4f}">'
                                 f'{ccy_sym}{t_major:,.2f}</td>')
                cls = "pos" if upside >= 0 else "neg"
                a_upside_cell = (f'<td class="num t-upside {cls} dim-mobile" data-v="{upside:.4f}">'
                                 f'{upside:+.1f}%</td>')
            rec_raw = str(a.get("recommendation") or "")
            n_an = int(a["num_analysts"]) if pd.notna(a.get("num_analysts")) else 0
            if rec_raw and n_an > 0:
                rec_label, rec_cls = _REC_LABELS.get(rec_raw, ("—", "an-rec-none"))
                a_rec_cell = (f'<td class="t-rec" data-v="{_esc(rec_raw)}">'
                              f'<span class="an-rec {rec_cls}">{rec_label}</span>'
                              f'<div class="t-rec-count">{n_an}</div></td>')

        sector = str(meta.loc[tkr, "sector"]).strip() if tkr in meta.index else ""
        rows.append(
            f'<tr data-ticker="{_esc(tkr)}" data-total="{r.total_pct:.4f}" data-weight="{r.weight:.4f}"'
            f' data-sector="{_esc(sector)}">'
            f'<td class="t-ticker">'
            f'<div class="tkr-main">{_esc(tkr)}{ccy_badge}{weight_badge}</div>'
            f'<div class="tkr-sub">{industry}</div>'
            f'</td>'
            f'{a_target_cell}'
            f'{a_upside_cell}'
            f'{a_rec_cell}'
            f'{sig_cell}'
            f'<td class="t-spark">{spark}</td>'
            f'<td class="num" data-v="{r.latest:.4f}">{BASE_SYMBOL}{r.latest:,.2f}</td>'
            f'{cost_cell}'
            f'{date_cell}'
            f'{_pct_cell(r.total_pct)}'
            f'{_pct_cell(r["1w_pct"], dim_mobile=True)}'
            f'{_pct_cell(r["1m_pct"], dim_mobile=True)}'
            f'{_pct_cell(r["3m_pct"], dim_mobile=True)}'
            f'{_pct_cell(r.ytd_pct)}'
            f'{post_exit_cell}'
            "</tr>"
        )
    body = "\n".join(rows)
    return f"""<div class="table-scroll"><table id="ret-table">
  <thead>
    <tr>
      <th data-col="0" data-num="0">Ticker</th>
      <th data-col="1" data-num="1" class="num dim-mobile" title="Wall Street mean target price (native currency)">Target</th>
      <th data-col="2" data-num="1" class="num dim-mobile" title="Implied upside from current price to mean target">Upside</th>
      <th data-col="3" data-num="0" title="Analyst recommendation / number of analysts covering">Analyst</th>
      <th data-col="4" data-num="0">Signal</th>
      <th>Trend</th>
      <th data-col="6" data-num="1" class="num">Last</th>
      <th data-col="7" data-num="1" class="num dim-mobile" title="Average buy price, estimated from the trade-date closing price (a proxy &mdash; not your actual fill). Per-name returns inherit this small gap.">Cost</th>
      <th data-col="8" data-num="1" class="num dim-mobile">Purchased</th>
      <th data-col="9" data-num="1" class="num" title="Return since the (trade-date-close) cost basis &mdash; a proxy, not your actual fill price.">Since baseline</th>
      <th data-col="10" data-num="1" class="num dim-mobile">1W</th>
      <th data-col="11" data-num="1" class="num dim-mobile">1M</th>
      <th data-col="12" data-num="1" class="num dim-mobile">3M</th>
      <th data-col="13" data-num="1" class="num">YTD</th>
      <th data-col="14" data-num="1" class="num dim-mobile" title="For closed positions: how the stock has moved since you sold. Positive = regret, negative = lucky escape.">Post-exit</th>
    </tr>
  </thead>
  <tbody>{body}</tbody>
</table></div>"""


def render_chart_grid(returns: pd.DataFrame, weekly: pd.DataFrame, meta: pd.DataFrame) -> str:
    cards = []
    for tkr, r in returns.iterrows():
        if tkr not in weekly.columns:
            continue
        s = weekly[tkr].dropna()
        if s.empty:
            continue
        rebased = ((s / s.iloc[0] - 1) * 100).tolist()
        color_class = "up" if r.total_pct >= 0 else "down"
        spark = sparkline_svg(rebased, 220, 70, color_class=color_class,
                              gradient_id=f"grad-{color_class}", show_zero=True)
        industry = _esc(_industry_label(meta, tkr))
        ccy = ticker_currency(meta, tkr)
        ccy_badge = (
            f'<span class="badge-ccy" title="Listed in {ccy}">{ccy}</span>'
            if ccy != BASE_CCY else ""
        )
        weight_badge = (
            f'<span class="badge-weight" title="1 equal-weight unit '
            f'&middot; {r.n_buys} buys, {r.n_sells} sells">1 u</span>'
            if r.status == "open" else
            '<span class="badge-closed" title="Position closed">CLOSED</span>'
        )
        cards.append(
            f'<div class="card" data-ticker="{_esc(tkr)}" data-total="{r.total_pct:.4f}" data-weight="{r.weight:.4f}">'
            f'<div class="card-head">'
            f'<div class="card-head-left">'
            f'<span class="card-tkr">{_esc(tkr)}{ccy_badge}{weight_badge}</span>'
            f'<span class="card-industry">{industry}</span>'
            f'</div>'
            f'<span class="card-pct {_cls(r.total_pct)}">{r.total_pct:+.1f}%</span>'
            f'</div>'
            f'<div class="card-chart">{spark}</div>'
            f'<div class="card-foot">'
            f'<span class="card-meta">{BASE_SYMBOL}{r.latest:,.2f}</span>'
            f'<span class="card-meta-small">was {BASE_SYMBOL}{r.baseline:,.2f}</span>'
            f'</div>'
            f'</div>'
        )
    return '<div class="chart-grid">' + "".join(cards) + "</div>"


def render_contributors(contrib: pd.DataFrame, meta: pd.DataFrame, n: int = 5) -> str:
    top = contrib.head(n)
    bot = contrib.tail(n).iloc[::-1]

    def _row(tkr, r):
        ind = _esc(_industry_label(meta, tkr))
        # "Cost basis" column shows the per-unit avg buy price (each position is
        # one equal-weight unit as of v2.4); contribution below is equal-weight.
        cost_str = f"{BASE_SYMBOL}{r.total_invested:,.0f}"
        return (
            f'<tr data-ticker="{_esc(tkr)}">'
            f'<td class="ct-tkr">{_esc(tkr)}<div class="ct-ind">{ind}</div></td>'
            f'<td class="num ct-wt">{cost_str}</td>'
            f'<td class="num {_cls(r.total_pct)} ct-ret">{r.total_pct:+.1f}%</td>'
            f'<td class="num {_cls(r.contribution_pp)} ct-contrib">{r.contribution_pp:+.2f} pp</td>'
            f'</tr>'
        )

    top_rows = "".join(_row(t, r) for t, r in top.iterrows())
    bot_rows = "".join(_row(t, r) for t, r in bot.iterrows())
    return f"""<section class="contributors">
  <div class="contrib-col">
    <h3>Top contributors</h3>
    <table class="contrib-table">
      <thead><tr><th>Ticker</th><th class="num">Cost basis</th><th class="num">Return</th><th class="num">Contrib</th></tr></thead>
      <tbody>{top_rows}</tbody>
    </table>
  </div>
  <div class="contrib-col">
    <h3>Top detractors</h3>
    <table class="contrib-table">
      <thead><tr><th>Ticker</th><th class="num">Cost basis</th><th class="num">Return</th><th class="num">Contrib</th></tr></thead>
      <tbody>{bot_rows}</tbody>
    </table>
  </div>
</section>"""


def _exit_action(signal_tone: str, analyst_rec: str) -> tuple[str, str]:
    """3x3 heuristic — joins technical signal tone with analyst rec to suggest
    a course of action. Returns (label, tone_class).

    This is build-time analytics, not personalized advice; the goal is to
    highlight tickers where two independent signals agree (high conviction)
    or disagree (worth investigating). The caller is responsible for caveat.
    """
    rec = (analyst_rec or "").strip().lower()
    if rec in ("strong_buy", "buy", "outperform"):
        rec_bucket = "buy"
    elif rec in ("strong_sell", "sell", "underperform"):
        rec_bucket = "sell"
    elif rec in ("hold", "neutral"):
        rec_bucket = "hold"
    else:
        rec_bucket = "none"
    tone = (signal_tone or "neutral").strip().lower()
    # No analyst data — fall back to technical signal only.
    if rec_bucket == "none":
        if tone == "pos":    return ("HOLD",    "pos")
        if tone == "neg":    return ("REVIEW",  "neg")
        return ("MONITOR", "neutral")
    # Two-axis lookup. Order: rows = tone (pos/neutral/neg), cols = rec bucket.
    matrix = {
        ("pos",     "buy"):  ("HOLD",          "pos"),
        ("pos",     "hold"): ("TRIM",          "neutral"),
        ("pos",     "sell"): ("EXIT",          "neg"),
        ("neutral", "buy"):  ("HOLD",          "pos"),
        ("neutral", "hold"): ("MONITOR",       "neutral"),
        ("neutral", "sell"): ("EXIT",          "neg"),
        ("neg",     "buy"):  ("REVIEW THESIS", "neutral"),
        ("neg",     "hold"): ("TRIM",          "neutral"),
        ("neg",     "sell"): ("CUT LOSS",      "neg"),
    }
    return matrix.get((tone, rec_bucket), ("MONITOR", "neutral"))


def render_detractors_strategy(contrib: pd.DataFrame, returns: pd.DataFrame,
                               signals: pd.DataFrame, analyst: pd.DataFrame,
                               meta: pd.DataFrame, n: int = 8,
                               quant_metrics: pd.DataFrame | None = None,
                               prices: pd.DataFrame | None = None,
                               prices_native: pd.DataFrame | None = None,
                               as_of: str = "") -> str:
    """Full-width 'Top detractors' panel with technical signal + analyst rec +
    suggested action. Only open positions — you can't exit a closed one.

    When ``quant_metrics`` is provided, each row also gets a concrete
    **2× ATR suggested stop** sub-line beneath the action pill — in base
    currency, with the broker-aligned native value in parentheses for
    non-GBP names."""
    if contrib.empty or returns.empty:
        return ""
    # Bottom by contribution (most negative first). Filter to open: closed
    # positions have weight 0 → contribution 0, so they cluster at the bottom
    # of the sort even though they're not actionable.
    open_tickers = set(returns[returns.status == "open"].index.tolist())
    open_contrib = contrib[contrib.index.isin(open_tickers)]
    if open_contrib.empty:
        return ""
    bot = open_contrib.sort_values("contribution_pp", ascending=True).head(n)
    rows = []
    for tkr, r in bot.iterrows():
        ind = _esc(_industry_label(meta, tkr))
        cost_str = f"{BASE_SYMBOL}{r.total_invested:,.0f}"   # per-unit cost basis
        # Technical signal
        if tkr in signals.index:
            sig = signals.loc[tkr]
            sig_label, sig_tone, sig_detail = str(sig.signal), str(sig.tone), str(sig.detail)
        else:
            sig_label, sig_tone, sig_detail = "—", "neutral", ""
        # Analyst rec
        rec_raw = ""
        upside = None
        if not analyst.empty and tkr in analyst.index:
            a = analyst.loc[tkr]
            rec_raw = str(a.get("recommendation") or "")
            target = a.get("target_mean")
            if target is not None and pd.notna(target) and target > 0 and tkr in returns.index:
                # Upside in the same units as the returns table (native ccy)
                latest_native = a.get("current_price")
                if latest_native is not None and pd.notna(latest_native) and latest_native > 0:
                    upside = (float(target) / float(latest_native) - 1) * 100
        rec_label, rec_cls = _REC_LABELS.get(rec_raw, ("—", "an-rec-none"))
        upside_str = f"{upside:+.0f}%" if upside is not None else "—"
        # Suggested action
        action_label, action_tone = _exit_action(sig_tone, rec_raw)
        # Suggested 2× ATR stop (base currency + native parenthetical for non-GBP).
        # NaN-safe: any missing component → no stop line rendered for that row.
        stop_html = ""
        if quant_metrics is not None and tkr in quant_metrics.index \
                and prices is not None and tkr in prices.columns:
            q = quant_metrics.loc[tkr]
            atr_gbp = q.get("atr14_gbp", float("nan"))
            atr_native = q.get("atr14_native", float("nan"))
            close_gbp_series = prices[tkr].dropna()
            if (pd.notna(atr_gbp) and not close_gbp_series.empty
                    and float(close_gbp_series.iloc[-1]) > 2.0 * float(atr_gbp)):   # never a negative stop
                last_gbp = float(close_gbp_series.iloc[-1])
                stop_gbp = last_gbp - 2.0 * float(atr_gbp)
                stop_gbp_str = f"{BASE_SYMBOL}{stop_gbp:,.2f}"
                native_str = ""
                ccy = ticker_currency(meta, tkr)
                if ccy != BASE_CCY and pd.notna(atr_native) \
                        and prices_native is not None and tkr in prices_native.columns:
                    close_native_series = prices_native[tkr].dropna()
                    if not close_native_series.empty:
                        last_native = float(close_native_series.iloc[-1])
                        stop_native = last_native - 2.0 * float(atr_native)
                        sym = CCY_SYMBOLS.get(ccy, ccy + " ")
                        native_str = f' <span class="dt-action-stop-native">({sym}{stop_native:,.2f})</span>'
                stop_html = (
                    f'<div class="dt-action-stop">'
                    f'<span class="dt-action-stop-label">Stop</span> '
                    f'{stop_gbp_str}{native_str} '
                    f'<span class="dt-action-stop-meta">&minus;2&times; ATR</span>'
                    f'</div>'
                )
        rows.append(
            f'<tr data-ticker="{_esc(tkr)}">'
            f'<td class="dt-tkr">{_esc(tkr)}<div class="dt-ind">{ind}</div></td>'
            f'<td class="num dt-cost">{cost_str}</td>'
            f'<td class="num neg dt-ret">{r.total_pct:+.1f}%</td>'
            f'<td class="num neg dt-contrib">{r.contribution_pp:+.2f} pp</td>'
            f'<td class="dt-sig sig-{sig_tone}">'
            f'<div class="sig-main">{_esc(sig_label)}</div>'
            f'<div class="sig-detail">{_esc(sig_detail)}</div>'
            f'</td>'
            f'<td class="dt-rec"><span class="an-rec {rec_cls}">{rec_label}</span>'
            f'<div class="dt-upside">{upside_str} target</div></td>'
            f'<td class="dt-action"><span class="dt-action-pill dt-action-{action_tone}">{action_label}</span>{stop_html}</td>'
            f'</tr>'
        )
    body = "".join(rows)
    # T17: also build a 3-card stack for narrow viewports. The desktop table
    # has 7 numeric columns that are unusable on phones; the cards distill
    # each row to the essentials: ticker + tone-tagged signal + analyst rec
    # + suggested action. Numeric details are still reachable by tapping the
    # ticker (opens the modal).
    mobile_cards: list[str] = []
    for tkr, r in bot.head(3).iterrows():
        ind = _esc(_industry_label(meta, tkr))
        if tkr in signals.index:
            sig = signals.loc[tkr]
            sig_label, sig_tone = str(sig.signal), str(sig.tone)
        else:
            sig_label, sig_tone = "—", "neutral"
        rec_raw = ""
        if not analyst.empty and tkr in analyst.index:
            rec_raw = str(analyst.loc[tkr].get("recommendation") or "")
        rec_label, rec_cls = _REC_LABELS.get(rec_raw, ("—", "an-rec-none"))
        action_label, action_tone = _exit_action(sig_tone, rec_raw)
        mobile_cards.append(
            f'<div class="dt-mobile-card ticker-clickable" data-ticker="{_esc(tkr)}">'
            f'  <div class="dt-mobile-head">'
            f'    <span class="dt-mobile-tkr">{_esc(tkr)}</span>'
            f'    <span class="dt-mobile-ret neg">{r.total_pct:+.1f}%</span>'
            f'  </div>'
            f'  <div class="dt-mobile-ind">{ind}</div>'
            f'  <div class="dt-mobile-pills">'
            f'    <span class="dt-mobile-pill sig-{sig_tone}" title="Technical signal">{_esc(sig_label)}</span>'
            f'    <span class="dt-mobile-pill an-rec {rec_cls}" title="Analyst recommendation">{rec_label}</span>'
            f'    <span class="dt-mobile-pill dt-action-pill dt-action-{action_tone}" title="Suggested action">{action_label}</span>'
            f'  </div>'
            f'</div>'
        )
    mobile_html = "".join(mobile_cards)
    as_of_note = f" &middot; as of {as_of}" if as_of else ""
    return f"""<section class="detractors-section">
  <div class="dt-head-row">
    <h3>Top detractors &mdash; exit strategy <span class="muted">({len(bot)})</span></h3>
    <p class="muted">Heaviest drags on your basket return. Suggested action joins
    the technical signal with Wall Street consensus &mdash; agreement = high conviction,
    divergence = review thesis. <strong>Not financial advice</strong>; build-time analytics only.{as_of_note}</p>
  </div>
  <div class="dt-scroll">
    <table class="dt-table">
      <thead><tr>
        <th>Ticker</th><th class="num">Cost basis</th><th class="num">Return</th>
        <th class="num">Contrib</th><th>Technical signal</th>
        <th>Analyst</th><th>Suggested action</th>
      </tr></thead>
      <tbody>{body}</tbody>
    </table>
  </div>
  <div class="dt-mobile-cards" aria-label="Top 3 detractors (mobile view)">{mobile_html}</div>
</section>"""


def render_regret_tracker(returns: pd.DataFrame, meta: pd.DataFrame, n: int = 5) -> str:
    """Top regrets and lucky escapes among CLOSED positions.

    For each closed position, post_exit_pct measures (current_price /
    avg_sell_price - 1). A large positive number = you missed gains by
    selling too early (regret). A large negative = the stock tanked after
    you sold (lucky escape).

    Only closed positions with a defined post_exit_pct contribute. Open
    positions are skipped because there's nothing to compare against.
    """
    if returns.empty or "post_exit_pct" not in returns.columns:
        return ""
    closed = returns[returns.status == "closed"].copy()
    closed = closed.dropna(subset=["post_exit_pct"])
    if closed.empty:
        return ""
    closed = closed.sort_values("post_exit_pct", ascending=False)
    regrets = closed.head(n)  # biggest positive moves since exit
    escapes = closed.tail(n).iloc[::-1]  # biggest negative moves, worst first

    def _row(tkr, r):
        ind = _esc(_industry_label(meta, tkr))
        sell_str = f"{BASE_SYMBOL}{r.avg_sell_price:,.2f}" if pd.notna(r.avg_sell_price) else "—"
        last_str = f"{BASE_SYMBOL}{r.latest:,.2f}"
        cls = "pos" if r.post_exit_pct >= 0 else "neg"
        return (
            f'<tr data-ticker="{_esc(tkr)}">'
            f'<td class="rg-tkr">{_esc(tkr)}<div class="rg-ind">{ind}</div></td>'
            f'<td class="num rg-sell">{sell_str}</td>'
            f'<td class="num rg-last">{last_str}</td>'
            f'<td class="num {cls} rg-delta">{r.post_exit_pct:+.1f}%</td>'
            f'</tr>'
        )

    regret_rows = "".join(_row(t, r) for t, r in regrets.iterrows())
    escape_rows = "".join(_row(t, r) for t, r in escapes.iterrows())
    return f"""<section class="regret">
  <div class="regret-col">
    <h3>Biggest regrets <span class="muted">— sold too early</span></h3>
    <table class="regret-table">
      <thead><tr><th>Ticker</th><th class="num">Sold @</th><th class="num">Now</th><th class="num">Post-exit</th></tr></thead>
      <tbody>{regret_rows}</tbody>
    </table>
  </div>
  <div class="regret-col">
    <h3>Lucky escapes <span class="muted">— sold before a drop</span></h3>
    <table class="regret-table">
      <thead><tr><th>Ticker</th><th class="num">Sold @</th><th class="num">Now</th><th class="num">Post-exit</th></tr></thead>
      <tbody>{escape_rows}</tbody>
    </table>
  </div>
</section>"""


def two_signal_tickers(value_rows: "list[dict] | None") -> list[str]:
    """Tickers flagged by BOTH the value screen and Big Brain (is_bb_idea), in
    value_rows order (the value screen's strength sort)."""
    if not value_rows:
        return []
    return [r["ticker"] for r in value_rows if r.get("is_bb_idea")]


def select_auto_watchlist(value_rows: "list[dict] | None", manual_tickers,
                          max_n: "int | None" = None) -> list[str]:
    """2-signal (Value+BB) tickers NOT already in the manual watchlist, in
    screen order. Uncapped by default (AUTO_WATCH_MAX is None -> all of them);
    pass max_n to cap. Held names are already excluded by build_value_screen."""
    cap = AUTO_WATCH_MAX if max_n is None else max_n
    manual = set(manual_tickers or ())
    return [t for t in two_signal_tickers(value_rows) if t not in manual][:cap]


def build_combined_watchlist(manual_df: "pd.DataFrame | None",
                             auto_tickers: "list[str]",
                             two_signal_set: "set[str]") -> pd.DataFrame:
    """One watchlist frame: auto picks first (wl_kind='auto'), then manual rows
    (wl_kind='manual_validated' if also 2-signal, else 'manual'). Auto and manual
    are kept disjoint (a manual ticker that is also auto appears once, as auto).
    Columns: ticker, note, wl_kind."""
    auto_set = set(auto_tickers or [])
    two = set(two_signal_set or ())
    rows = [{"ticker": t, "note": "", "wl_kind": "auto"} for t in (auto_tickers or [])]
    if manual_df is not None and not manual_df.empty:
        for _, r in manual_df.iterrows():
            tkr = r["ticker"]
            if tkr in auto_set:
                continue                              # already an auto card
            rows.append({"ticker": tkr, "note": r.get("note", ""),
                         "wl_kind": "manual_validated" if tkr in two else "manual"})
    return pd.DataFrame(rows, columns=["ticker", "note", "wl_kind"])


def build_watchlist_payload(watchlist: pd.DataFrame, prices: pd.DataFrame,
                            prices_native: pd.DataFrame, meta: pd.DataFrame) -> dict:
    """For each watchlist ticker, produce a payload mirroring build_data_payload
    so the existing modal opens cleanly. Baseline = price 12 months ago (in
    BASE_CCY). Tickers with no price data are skipped (logged once)."""
    if watchlist.empty:
        return {}
    cutoff = pd.Timestamp.now(tz="UTC").normalize().tz_localize(None) - pd.DateOffset(months=12)
    payload: dict = {}
    for _, row in watchlist.iterrows():
        tkr = row["ticker"]
        if tkr not in prices.columns:
            print(f"  watchlist: no price data for {tkr}, skipping", file=sys.stderr)
            continue
        s_base = prices[tkr].dropna()
        if s_base.empty:
            print(f"  watchlist: empty series for {tkr}, skipping", file=sys.stderr)
            continue
        s_base = s_base[s_base.index >= cutoff]
        if len(s_base) < 2:
            print(f"  watchlist: <2 points after 12m cutoff for {tkr}, skipping", file=sys.stderr)
            continue
        baseline = float(s_base.iloc[0])
        latest = float(s_base.iloc[-1])
        total_pct = (latest / baseline - 1) * 100 if baseline else 0.0
        weekly = s_base.resample("W-FRI").last().ffill().dropna()
        if weekly.empty:
            weekly = s_base.tail(1)

        ccy = ticker_currency(meta, tkr)
        ccy_symbol = CCY_SYMBOLS.get(ccy, ccy + " ")

        native_baseline = native_latest = native_total = None
        if tkr in prices_native.columns:
            sn = prices_native[tkr].dropna()
            sn = sn[sn.index >= cutoff]
            if len(sn) >= 2:
                native_baseline = float(sn.iloc[0])
                native_latest = float(sn.iloc[-1])
                native_total = (native_latest / native_baseline - 1) * 100 if native_baseline else 0.0

        payload[tkr] = {
            "name": str(meta.loc[tkr, "name"]) if tkr in meta.index else tkr,
            "sector": str(meta.loc[tkr, "sector"]) if tkr in meta.index else "",
            "industry": str(meta.loc[tkr, "industry"]) if tkr in meta.index else "",
            "currency": ccy, "ccy_symbol": ccy_symbol,
            "baseline": baseline, "baseline_date": s_base.index[0].strftime("%Y-%m-%d"),
            "latest": latest, "total": total_pct,
            "w1": None, "m1": None, "m3": None, "ytd": None,
            "weight": 0.0, "contribution": None,
            "signal": "", "signal_tone": "neutral", "signal_detail": "",
            "native_total": native_total, "native_baseline": native_baseline,
            "native_latest": native_latest, "fx_change": None,
            "status": "watch", "shares_held": 0.0,
            "total_invested": 0.0, "total_received": 0.0,
            "realized_pnl": 0.0, "unrealized_pnl": 0.0,
            "post_exit": None, "transactions": [], "note": row.get("note", ""),
            "dates": [d.strftime("%Y-%m-%d") for d in weekly.index],
            "prices": [round(float(p), 4) for p in weekly.tolist()],
        }
        payload[tkr]["wl_kind"] = row.get("wl_kind", "manual")
        # T1: precompute the modal chart polyline (same path as portfolio tickers).
        if baseline:
            _rebased = [(float(p) / baseline - 1) * 100 for p in weekly.tolist()]
            payload[tkr]["chart"] = _modal_polyline_d(_rebased)
    return payload


def render_watchlist(watchlist_payload: dict, meta: pd.DataFrame) -> str:
    if not watchlist_payload:
        return ""
    cards = []
    for tkr, d in watchlist_payload.items():
        ind = _esc(_industry_label(meta, tkr))
        name = _esc(d["name"])
        note = _esc(d.get("note") or "")
        kind = d.get("wl_kind", "manual")
        card_cls = "wl-card wl-auto" if kind == "auto" else "wl-card"
        auto_badge = ('<span class="wl-auto-tag" title="Flagged by both the Value '
                      'screen and Big Brain">Value + BB</span>'
                      if kind in ("auto", "manual_validated") else "")
        total = d["total"]
        cls = "pos" if total >= 0 else "neg"
        ccy_sym = d["ccy_symbol"]
        latest_native = d["native_latest"] if d["native_latest"] is not None else d["latest"]
        latest_str = f"{ccy_sym}{latest_native:,.2f}"
        latest_gbp = f"{BASE_SYMBOL}{d['latest']:,.2f}"
        gbp_line = "" if d["currency"] == BASE_CCY else f'<div class="wl-gbp">≈ {latest_gbp}</div>'
        sparkline = sparkline_svg(
            d["prices"], 180, 48,
            color_class=cls,
            gradient_id="grad-up" if total >= 0 else "grad-down",
        )
        note_html = f'<div class="wl-note">{note}</div>' if note else ""
        # v2.7 entry-signal layer (read with .get so a non-enriched payload still renders).
        verdict = d.get("verdict")
        verdict_html = ""
        if verdict:
            verdict_html = (f'<div class="wl-verdict wl-v-{verdict["tone"]}">'
                            f'{_esc(verdict["label"])}</div>')
        chips = d.get("triggers") or []
        chips_html = ""
        if chips:
            chips_html = '<div class="wl-chips">' + "".join(
                f'<span class="wl-chip wl-c-{c["tone"]}">{_esc(c["label"])}</span>'
                for c in chips) + "</div>"
        cite = d.get("news_cite")
        cite_html = ""
        if cite and cite.get("title"):
            src = _esc(cite.get("publisher") or "")
            title = _esc(cite["title"])
            link = cite.get("link") or ""
            inner = (f'<a href="{safe_url(link)}" target="_blank" rel="noopener">{title}</a>'
                     if link else title)
            cite_html = (f'<div class="wl-cite">{inner}'
                         + (f' <span class="wl-cite-src">&mdash; {src}</span>' if src else "")
                         + '</div>')
        cards.append(
            f'<div class="{card_cls}" data-ticker="{_esc(tkr)}">'
            f'  <div class="wl-head">'
            f'    <div class="wl-tkr">{_esc(tkr)}{auto_badge}<div class="wl-ind">{ind}</div></div>'
            f'    <div class="wl-pct {cls}">{total:+.1f}%</div>'
            f'  </div>'
            f'  <div class="wl-name">{name}</div>'
            f'  <div class="wl-price"><span class="wl-latest">{latest_str}</span>{gbp_line}</div>'
            f'  <div class="wl-spark {cls}">{sparkline}</div>'
            f'  {verdict_html}{chips_html}{cite_html}'
            f'  <div class="wl-foot">'
            f'<label class="wl-wi-pick" title="Include in the what-if line">'
            f'<input type="checkbox" data-wi-ticker="{_esc(tkr)}"> what if</label>'
            f'<span class="wl-period">12-month</span>{note_html}</div>'
            f'</div>'
        )
    # v3.0 #4: arrow-paged so 6+ names don't spill into a 2nd row. Page size =
    # however many cards fill the row (measured in JS, 6 desktop / 3 mobile), so
    # page 1 fills before page 2. Nav rendered whenever paging could be needed
    # (n above the mobile column count); JS hides it when one row holds all.
    n = len(watchlist_payload)
    nav, section_attr = "", ""
    if n > WATCH_COLS_MOBILE:
        section_attr = ' data-wl-pageable="1"'
        nav = ('<div class="wl-nav">'
               '<button type="button" class="wl-arrow wl-prev" aria-label="Previous set">&#8249;</button>'
               '<span class="wl-page-ind"><span class="wl-page-cur">1</span>'
               '&#8202;/&#8202;<span class="wl-page-total">1</span></span>'
               '<button type="button" class="wl-arrow wl-next" aria-label="Next set">&#8250;</button>'
               '</div>')
    return f"""<section class="watchlist-section"{section_attr}>
  <div class="wl-head-row">
    <div class="wl-head-top">
      <h3>Watchlist <span class="muted">({n})</span></h3>
      {nav}
    </div>
    <p class="muted">Names you're tracking but don't (yet) hold &mdash; each with an
    entry read (near-low / oversold / unusual volume / Street upside). Cards badged
    <span class="wl-auto-tag">Value + BB</span> were flagged by both the Value screen
    and Big Brain; shaded ones were auto-surfaced (not in your <code>watchlist.csv</code>).
    Click a card for the full chart.</p>
  </div>
  <div class="wl-grid">{''.join(cards)}</div>
</section>"""


def _analyst_empty() -> pd.DataFrame:
    """Empty analyst frame with the columns build_watchlist_signals reads
    (keeps tests terse; production passes the real analyst cache)."""
    return pd.DataFrame(columns=["target_mean", "recommendation", "num_analysts"])


def build_watchlist_signals(
    watchlist_payload: dict,
    quant_metrics: "pd.DataFrame | None",
    analyst: "pd.DataFrame | None",
    ticker_news: "pd.DataFrame | None",
    meta: pd.DataFrame,
) -> dict:
    """Enrich each watchlist payload entry with an entry-signal layer:
    triggers[] (chips), a verdict, and a news cite. Pure + total: any missing
    source is skipped, never raised. Thresholds mirror Big Brain."""
    if not watchlist_payload:
        return watchlist_payload
    now = pd.Timestamp.now(tz="UTC")
    has_q = quant_metrics is not None and not quant_metrics.empty
    has_a = analyst is not None and not analyst.empty

    def _news_cite(tkr):
        if ticker_news is None or tkr not in ticker_news.index:
            return None
        raw = ticker_news.loc[tkr, "items_json"]
        try:
            items = json.loads(raw) if isinstance(raw, str) and raw else []
        except (ValueError, TypeError):
            items = []
        return _bb_news_cite(items, now)

    for tkr, d in watchlist_payload.items():
        triggers: list[dict] = []
        # --- technical chips (from quant_metrics) ---------------------------
        if has_q and tkr in quant_metrics.index:
            row = quant_metrics.loc[tkr]
            r52 = row.get("range52w_pct")
            rsi = row.get("rsi14")
            vol = row.get("vol_ratio")
            sma = row.get("sma200_dist_pct")
            if pd.notna(r52) and float(r52) <= 10:
                triggers.append({"label": "Near low", "tone": "buy"})
            if pd.notna(rsi):
                if float(rsi) < 30:
                    triggers.append({"label": "Oversold", "tone": "buy"})
                elif float(rsi) > 70:
                    triggers.append({"label": "Overbought", "tone": "caution"})
            if pd.notna(vol) and float(vol) > 2.0:
                triggers.append({"label": f"Vol {float(vol):.1f}×", "tone": "neutral"})
            if pd.notna(sma):
                if float(sma) < 0:
                    triggers.append({"label": "Below 200-day", "tone": "buy"})
                elif float(sma) > 15:
                    triggers.append({"label": "Extended", "tone": "caution"})
        # --- analyst upside chip --------------------------------------------
        upside = None
        if has_a and tkr in analyst.index:
            a = analyst.loc[tkr]
            target = a.get("target_mean")
            # Prefer the analyst frame's own current_price (captured with the
            # target -> guaranteed same native unit, so the pence divisor cancels
            # exactly as in the main holdings table). Fall back to native_latest.
            cur = a.get("current_price")
            if cur is None or pd.isna(cur) or float(cur) <= 0:
                cur = d.get("native_latest") or d.get("latest")
            if target is not None and pd.notna(target) and float(target) > 0 and cur:
                upside = (float(target) / float(cur) - 1) * 100
                if upside > 0:
                    triggers.append({"label": f"+{upside:.0f}% to target", "tone": "buy"})
        # --- verdict (function of the chip stack) ---------------------------
        labels = {t["label"] for t in triggers}
        has_upside = upside is not None and upside > 0
        if "Near low" in labels and ("Oversold" in labels or has_upside):
            verdict = {"label": "Buy zone", "tone": "buy"}
        elif "Extended" in labels or "Overbought" in labels:
            verdict = {"label": "Cooling off", "tone": "caution"}
        else:
            verdict = {"label": "Watching", "tone": "neutral"}
        d["triggers"] = triggers
        d["verdict"] = verdict
        d["news_cite"] = _news_cite(tkr)
    return watchlist_payload


def build_analyst_payload(candidates: list[str], analyst: pd.DataFrame,
                          prices_native: pd.DataFrame, meta: pd.DataFrame,
                          signals: pd.DataFrame | None = None,
                          top_n: int = ANALYST_TOP_N,
                          quant_metrics: pd.DataFrame | None = None) -> list[dict]:
    """For each candidate ticker with a usable analyst target, compute upside
    using the latest native close, attach the technical signal (so the card can
    surface analyst/technical agreement or conflict), sort by upside desc, return top N."""
    if not candidates or analyst.empty:
        return []
    sig_df = signals if signals is not None else pd.DataFrame()
    rows: list[dict] = []
    for tkr in candidates:
        if tkr not in analyst.index:
            continue
        a = analyst.loc[tkr]
        target = a.get("target_mean")
        if target is None or pd.isna(target) or target <= 0:
            continue
        if tkr not in prices_native.columns:
            continue
        s = prices_native[tkr].ffill().dropna()
        if s.empty:
            continue
        ccy = ticker_currency(meta, tkr)
        _, divisor = normalize_currency(str(meta.loc[tkr, "currency"]) if tkr in meta.index else "USD")
        # Pence-quoted LSE symbols have BOTH the price and the target in pence:
        # divide both, or upside reads about -99%.
        current_native = float(s.iloc[-1]) / divisor
        target_major = float(target) / divisor
        upside_pct = (target_major / current_native - 1) * 100 if current_native else 0.0
        # Dispersion: a +40% mean off a [-10%, +90%] spread is far less actionable
        # than the same mean off a tight consensus. Surface high/low (already
        # fetched) so a wide range is visible rather than hidden behind the mean.
        def _norm_t(v):
            return (float(v) / divisor) if (v is not None and pd.notna(v) and float(v) > 0) else None
        target_high = _norm_t(a.get("target_high"))
        target_low = _norm_t(a.get("target_low"))
        spread_pct = (((target_high - target_low) / current_native * 100)
                      if (target_high is not None and target_low is not None and current_native)
                      else None)
        rec = (a.get("recommendation") or "").strip().lower()
        # Technical signal — empty/neutral when no data
        if not sig_df.empty and tkr in sig_df.index:
            sig_row = sig_df.loc[tkr]
            sig_label = str(sig_row.signal)
            sig_tone = str(sig_row.tone)
        else:
            sig_label, sig_tone = "—", "neutral"
        # Current RSI (re-entry context: "is this a good moment to buy back in?")
        rsi14 = None
        if quant_metrics is not None and tkr in quant_metrics.index:
            v = quant_metrics.loc[tkr, "rsi14"]
            if pd.notna(v):
                rsi14 = float(v)
        rows.append({
            "ticker": tkr,
            "name": str(meta.loc[tkr, "name"]) if tkr in meta.index else tkr,
            "industry": _industry_label(meta, tkr),
            "currency": ccy,
            "ccy_symbol": CCY_SYMBOLS.get(ccy, ccy + " "),
            "current": current_native,
            "target_mean": target_major,
            "target_high": target_high,
            "target_low": target_low,
            "spread_pct": spread_pct,
            "upside_pct": upside_pct,
            "num_analysts": int(a["num_analysts"]) if pd.notna(a.get("num_analysts")) else 0,
            "recommendation": rec,
            "signal": sig_label,
            "signal_tone": sig_tone,
            "rsi14": rsi14,
        })
    rows.sort(key=lambda x: x["upside_pct"], reverse=True)
    return rows[:top_n]


_REC_LABELS = {
    "strong_buy":  ("STRONG BUY", "an-rec-strong-buy"),
    "buy":         ("BUY",        "an-rec-buy"),
    "outperform":  ("BUY",        "an-rec-buy"),
    "hold":        ("HOLD",       "an-rec-hold"),
    "neutral":     ("HOLD",       "an-rec-hold"),
    "underperform":("SELL",       "an-rec-sell"),
    "sell":        ("SELL",       "an-rec-sell"),
    "strong_sell": ("STRONG SELL","an-rec-strong-sell"),
    "":            ("—",          "an-rec-none"),
}


def render_analyst_signals(rows: list[dict], candidate_pool_size: int, as_of: str = "") -> str:
    if not rows and candidate_pool_size == 0:
        return ""
    cards = []
    for d in rows:
        label, rec_cls = _REC_LABELS.get(d["recommendation"], ("—", "an-rec-none"))
        upside_cls = "pos" if d["upside_pct"] >= 0 else "neg"
        ccy_sym = d["ccy_symbol"]
        cur = f"{ccy_sym}{d['current']:,.2f}"
        sig_tone = d.get("signal_tone", "neutral")
        sig_label = d.get("signal", "—")
        # RSI pill — always shown when available. Color follows the same
        # convention as the modal: red ≥70 (overbought), green ≤30 (oversold),
        # dim otherwise. "—" when no RSI yet (typically <15 days of history).
        rsi = d.get("rsi14")
        if rsi is None:
            rsi_html = '<span class="an-rsi an-rsi-dim" title="No RSI">RSI &mdash;</span>'
        else:
            if rsi >= 70:
                rsi_cls = "an-rsi-hot"
                rsi_title = "Overbought (RSI ≥ 70) — pullback risk"
            elif rsi <= 30:
                rsi_cls = "an-rsi-cold"
                rsi_title = "Oversold (RSI ≤ 30) — potential bounce"
            else:
                rsi_cls = "an-rsi-neutral"
                rsi_title = "Neutral momentum (30 < RSI < 70)"
            rsi_html = f'<span class="an-rsi {rsi_cls}" title="{rsi_title}">RSI {rsi:.0f}</span>'
        # Target dispersion: show the analyst high–low range so a wide (low-
        # agreement) spread doesn't read like a tight consensus behind the mean.
        th, tl, spread = d.get("target_high"), d.get("target_low"), d.get("spread_pct")
        if th is not None and tl is not None:
            wide = spread is not None and spread >= 40
            range_html = (
                f' <span class="an-dot">·</span> '
                f'<span class="an-range{" an-range-wide" if wide else ""}" '
                f'title="Analyst target range {ccy_sym}{tl:,.2f}&ndash;{ccy_sym}{th:,.2f}'
                f'{f" ({spread:.0f}% wide &mdash; low agreement)" if spread is not None else ""}. '
                f'The +% upside is off the MEAN target.">'
                f'range {ccy_sym}{tl:,.0f}&ndash;{ccy_sym}{th:,.0f}</span>')
        else:
            range_html = ""
        cards.append(
            f'<div class="an-card" data-ticker="{_esc(d["ticker"])}">'
            f'  <div class="an-head">'
            f'    <div class="an-tkr">{_esc(d["ticker"])}<div class="an-ind">{_esc(d["industry"])}</div></div>'
            f'    <div class="an-rec {rec_cls}">{label}</div>'
            f'  </div>'
            f'  <div class="an-name">{_esc(d["name"])}</div>'
            f'  <div class="an-line"><span class="an-cur">{cur}</span>'
            f'    <span class="an-dot">·</span>'
            f'    <span class="an-upside {upside_cls}">{d["upside_pct"]:+.1f}% upside</span></div>'
            f'  <div class="an-signal sig-{sig_tone}">'
            f'    <span class="an-signal-dot"></span><span class="an-signal-label">{_esc(sig_label)}</span>'
            f'    {rsi_html}</div>'
            f'  <div class="an-foot">{d["num_analysts"]} analysts{range_html}</div>'
            f'</div>'
        )
    shown = len(rows)
    if shown >= candidate_pool_size:
        counter = f"{shown} candidate{'s' if shown != 1 else ''} ranked by upside"
    else:
        counter = f"Top {shown} of {candidate_pool_size} candidates by upside"
    body = f'<div class="an-grid">{"".join(cards)}</div>' if cards else (
        '<div class="an-empty">No closed positions have analyst targets — '
        'panel will populate once yfinance returns target prices for at least one.</div>'
    )
    as_of_note = f" &middot; as of {as_of}" if as_of else ""
    return f"""<section class="analyst-section">
  <div class="an-head-row">
    <h3>Re-entry ideas <span class="muted">({shown})</span></h3>
    <p class="muted">{counter} &middot; Wall Street mean target vs latest close, for closed
    positions only (stocks you previously held). Cached {ANALYST_TTL_DAYS}d via yfinance.
    Click a card for the full chart.{as_of_note}</p>
  </div>
  {body}
</section>"""


def build_industry_attribution(returns: pd.DataFrame, meta: pd.DataFrame,
                                top_n: int = 12) -> tuple[list[dict], float]:
    """Aggregate the user's OPEN positions by industry to show which industries
    drive the basket return up or down.

    Each row's "contribution to basket" is its equal-weight return share —
    (industry_n / basket_n) * industry_avg_return. Sum across all industries
    equals the basket return (modulo tiny rounding). Each position counts once
    (v2.4). Returns (rows_sorted_by_contribution_desc, basket_avg_return).
    """
    if returns.empty:
        return [], 0.0
    open_pos = returns[returns.status == "open"].copy()
    if open_pos.empty:
        return [], 0.0
    # Robustness (M10): mirror compute_currency_exposure's per-row guard. Under the
    # vectorized sums below a NaN weight would silently drop a name from its
    # industry average while still counting it (holdings-count vs avg mismatch),
    # and a NaN return would render a phantom 0.0% industry. Coerce weight to the
    # equal-weight default and drop names with no computed return (can't attribute
    # a return we don't have).
    open_pos["weight"] = [
        float(w) if pd.notna(w) and float(w) > 0 else 1.0
        for w in open_pos["weight"]
    ]
    open_pos = open_pos[pd.notna(open_pos["total_pct"])].copy()
    if open_pos.empty:
        return [], 0.0
    # Map ticker -> industry from meta. Tickers with no industry are bucketed
    # as "Other" so basket attribution still sums to the basket total.
    open_pos["industry"] = [
        (str(meta.loc[t, "industry"] or meta.loc[t, "sector"] or "").strip()
         if t in meta.index else "") or "Other"
        for t in open_pos.index
    ]
    total_w = float(open_pos["weight"].sum())   # equal-weight => count of open names
    if total_w <= 0:
        return [], 0.0
    # Basket-wide equal-weight average return — anchor for "vs basket avg"
    basket_avg = float((open_pos["weight"] * open_pos["total_pct"]).sum() / total_w)
    rows = []
    for industry, g in open_pos.groupby("industry"):
        ind_w = float(g["weight"].sum())
        if ind_w <= 0:
            continue
        ind_avg = float((g["weight"] * g["total_pct"]).sum() / ind_w)
        contrib = (ind_w / total_w) * ind_avg   # pp contribution to basket
        rows.append({
            "industry": industry,
            "n_holdings": int(len(g)),
            "cost_basis": float(g["total_invested"].sum()),  # per-unit £ cost basis (display)
            "avg_return": ind_avg,
            "contribution_pp": contrib,
            "vs_basket": ind_avg - basket_avg,
        })
    rows.sort(key=lambda r: r["contribution_pp"], reverse=True)
    return rows[:top_n], basket_avg


def render_industry_attribution(rows: list[dict], basket_avg: float) -> str:
    if not rows:
        return ""
    # Find max absolute contribution to scale the horizontal bars
    max_abs = max((abs(r["contribution_pp"]) for r in rows), default=1.0) or 1.0
    body = []
    for r in rows:
        ret_cls = "pos" if r["avg_return"] >= 0 else "neg"
        contrib_cls = "pos" if r["contribution_pp"] >= 0 else "neg"
        vs_cls = "pos" if r["vs_basket"] >= 0 else "neg"
        # Bar: width % proportional to |contribution| / max_abs.
        # Positive bars sit right of the zero axis (col 5); negative left.
        bar_pct = abs(r["contribution_pp"]) / max_abs * 50  # max half-width 50%
        # v2.1 #5: numeric label anchored to the axis line, ALWAYS on the side
        # OPPOSITE the bar tip. Positives -> label left-of-axis right-aligned;
        # negatives -> label right-of-axis left-aligned. Two payoffs:
        #   (a) all labels of the same sign form a tight vertical column at
        #       the axis line, so digit count (1.49 vs 29.88) is visible by
        #       horizontal extent at a glance
        #   (b) bars and labels never overlap, no inside/outside conditional,
        #       label visibility never depends on bar magnitude.
        # Sign-aware format: positives drop the redundant "+" (color = sign);
        # negatives keep the "-" because magnitude + sign in mono is clearer.
        if r["contribution_pp"] >= 0:
            contrib_label = f"{r['contribution_pp']:.2f}"
            bar_style = f'left:50%;width:{bar_pct:.1f}%;background:var(--up);'
            label_style = 'right:50%;text-align:right;padding-right:6px;'
        else:
            contrib_label = f"{r['contribution_pp']:.2f}"  # already includes "-"
            bar_style = f'left:{50 - bar_pct:.1f}%;width:{bar_pct:.1f}%;background:var(--down);'
            label_style = 'left:50%;text-align:left;padding-left:6px;'
        label_cls = f"ia-bar-label {contrib_cls}"
        body.append(
            f'<tr class="attribution-row-clickable" data-industry="{_esc(r["industry"])}" '
            f'title="Click to see every open position in {_esc(r["industry"])}">'
            f'<td class="ia-industry">{_esc(r["industry"])}</td>'
            f'<td class="num ia-n">{r["n_holdings"]}</td>'
            f'<td class="num ia-cost">{BASE_SYMBOL}{r["cost_basis"]:,.0f}</td>'
            f'<td class="num {ret_cls} ia-ret">{r["avg_return"]:+.1f}%</td>'
            f'<td class="num {contrib_cls} ia-contrib">{r["contribution_pp"]:+.2f} pp</td>'
            f'<td class="num {vs_cls} ia-vs">{r["vs_basket"]:+.1f} pp</td>'
            f'<td class="ia-bar"><div class="ia-bar-axis"></div>'
            f'<div class="ia-bar-fill" style="{bar_style}"></div>'
            f'<span class="{label_cls}" style="{label_style}">{contrib_label}</span></td>'
            f'</tr>'
        )
    return f"""<section class="attribution-section">
  <div class="ia-head-row">
    <h3>Industry attribution <span class="muted">({len(rows)})</span></h3>
    <p class="muted">Equal-weight contribution to your basket return, grouped by industry —
    open positions only. Basket equal-weight avg return: <strong>{basket_avg:+.2f}%</strong>.
    Bars show each industry's signed contribution to the basket; longer = bigger driver.</p>
  </div>
  <div class="ia-scroll">
    <table class="ia-table">
      <thead><tr>
        <th>Industry</th>
        <th class="num">Holdings</th>
        <th class="num">Cost basis</th>
        <th class="num">Avg return</th>
        <th class="num">Contrib</th>
        <th class="num">vs basket</th>
        <th>Contribution bar</th>
      </tr></thead>
      <tbody>{''.join(body)}</tbody>
    </table>
  </div>
</section>"""


def compute_currency_exposure(returns: pd.DataFrame, meta: pd.DataFrame) -> list[dict]:
    """v1.9 #3 / v2.4: equal-weight currency mix of open positions.

    Each open position counts once (one equal-weight unit) toward its native
    currency bucket, so the split reflects how many of your names sit in each
    currency rather than how much capital — consistent with the equal-weight
    basket. Returns dicts sorted by share desc:

        [{"ccy": "USD", "ccy_symbol": "$", "invested": 14.0,
          "share": 0.62, "n": 14}, ...]

    Empty list when there are no open positions.
    """
    if returns.empty:
        return []
    open_pos = returns[returns.status == "open"]
    if open_pos.empty:
        return []
    buckets: dict[str, dict] = {}
    for tkr, r in open_pos.iterrows():
        ccy = ticker_currency(meta, tkr) or BASE_CCY
        w = float(r.weight) if pd.notna(r.weight) and r.weight > 0 else 1.0
        b = buckets.setdefault(ccy, {"ccy": ccy, "invested": 0.0, "n": 0})
        b["invested"] += w            # equal mode: 1 each; value mode: cost basis
        b["n"] += 1
    total = sum(b["invested"] for b in buckets.values())
    if total <= 0:
        return []
    out = []
    for ccy, b in buckets.items():
        out.append({
            "ccy": ccy,
            "ccy_symbol": CCY_SYMBOLS.get(ccy, ccy + " "),
            "invested": b["invested"],
            "share": b["invested"] / total,
            "n": b["n"],
        })
    out.sort(key=lambda x: -x["share"])
    return out


def render_currency_exposure(rows: list[dict]) -> str:
    """v1.9 #3: render the currency exposure section -- a horizontal stacked
    bar plus a small legend. Highlights single-currency concentration (>= 80%)
    in the muted note line; a balanced split renders the same UI without the
    warning.
    """
    if not rows or len(rows) < 1:
        return ""
    # Distinct hue per currency, cycled deterministically. Major currencies get
    # stable colors for visual familiarity.
    HUES = {
        "GBP": "#34d399", "USD": "#f59e0b", "EUR": "#60a5fa",
        "JPY": "#a78bfa", "CHF": "#f472b6", "HKD": "#f87171",
        "CAD": "#34d399", "AUD": "#fbbf24",
    }
    FALLBACK = ["#94a3b8", "#cbd5e1", "#64748b", "#475569"]
    fb_iter = iter(FALLBACK)
    for r in rows:
        r["color"] = HUES.get(r["ccy"], next(fb_iter, "#94a3b8"))
    # Stacked bar
    segments = []
    for r in rows:
        pct = r["share"] * 100
        segments.append(
            f'<div class="ccy-seg" style="width:{pct:.2f}%;background:{r["color"]}" '
            f'title="{r["ccy"]}: {pct:.1f}% &middot; {r["n"]} position{"s" if r["n"] != 1 else ""}"></div>'
        )
    seg_html = "".join(segments)
    # Legend
    legend = []
    for r in rows:
        legend.append(
            f'<div class="ccy-legend-row">'
            f'<span class="ccy-legend-swatch" style="background:{r["color"]}"></span>'
            f'<span class="ccy-legend-ccy">{r["ccy"]}</span>'
            f'<span class="ccy-legend-share">{r["share"] * 100:.1f}%</span>'
            f'<span class="ccy-legend-n">{r["n"]} pos</span>'
            f'</div>'
        )
    legend_html = "".join(legend)
    # Concentration note
    top = rows[0]
    if top["share"] >= 0.80:
        note = (f'<span class="ccy-note">High concentration in {top["ccy"]} '
                f'({top["share"] * 100:.0f}% of open positions) &mdash; its FX moves '
                f'affect a large share of the basket.</span>')
    elif len(rows) == 1:
        note = (f'<span class="ccy-note">All open positions are in {top["ccy"]}.</span>')
    else:
        note = (f'<span class="ccy-note">{len(rows)} currencies in basket. '
                f'Top exposure: {top["ccy"]} at {top["share"] * 100:.0f}%.</span>')
    return f"""<section class="ccy-exposure-section">
  <div class="ccy-head-row">
    <h3>Currency exposure</h3>
    <p class="muted">{note}</p>
  </div>
  <div class="ccy-bar">{seg_html}</div>
  <div class="ccy-legend">{legend_html}</div>
</section>"""


# --------------------------------------------------------------------------
# v2.2 "Big Brain says" -- per-ticker signal-stacking engine
# --------------------------------------------------------------------------
# Ranks open positions by stacked, cross-panel signal strength and surfaces
# the top 3 with a confident-punchy narrative + best-effort news citation.
# Pure read-only over already-computed build artefacts -- no I/O, no extra
# metric computation. See big-brain-rethink-spec.md.

# v2.2 rethink: per-ticker signal-stacking engine. See big-brain-rethink-spec.md.
BB_SEVERITY_RANK = {"warn": 0, "watch": 1, "info": 2}
_BB_NEWS_FLURRY_DAYS = 7      # window for the news_flurry flag
_BB_NEWS_CITE_DAYS = 14       # window for the best-effort citation
_BB_TITLE_TAGS = {
    "exhausted_winner": "Running hot",
    "heavy_bleeder": "Big position bleeding",
    "losing_ground": "Losing ground",
    "divergence": "Tape vs Street",
    "crowded_strength": "Carrying the basket",
    "quiet_breakout": "Breaking out",
    "capitulation": "Washed out",
    "catalyst": "Catalyst in the tape",
    "ran_without_you": "Ran without you",
    "missing_idea": "Setup you're missing",
    "fallback": "Signals stacking",
}


def _bb_score(flags: list[dict]) -> tuple[float, float, int]:
    """(score, raw, n_domains). score = raw weight sum * diversity multiplier,
    where multiplier = 1 + 0.25*(distinct_domains-1), capped at 2.0."""
    if not flags:
        return 0.0, 0.0, 0
    raw = float(sum(f["weight"] for f in flags))
    n_domains = len({f["domain"] for f in flags})
    mult = min(2.0, 1.0 + 0.25 * (n_domains - 1))
    return raw * mult, raw, n_domains


def _bb_severity(flags: list[dict]) -> str:
    """Net weighted direction -> severity. Bearish on a big position or a
    top detractor is the only 'warn'; any net-negative or single strong-bear flag is 'watch'."""
    net = sum(f["weight"] * f["dir"] for f in flags)
    matters = any(f["id"] in ("top_weight", "big_detractor") for f in flags)
    strong_bear = any(f["dir"] == -1 and f["weight"] >= 2.0 for f in flags)
    if net <= -2 and matters:
        return "warn"
    if net < 0 or strong_bear:
        return "watch"
    return "good"


def _bb_match_archetype(ids: set[str]) -> str | None:
    """Most-specific-first; first match wins. Operates on the set of fired flag
    ids for one ticker. The richer current-tape archetypes are checked BEFORE the
    context fallbacks (post_exit -> ran_without_you, beats_your_sector ->
    missing_idea) so a sold or idea name that ALSO shows a strong pattern gets the
    more informative title instead of collapsing to the catch-all (H8)."""
    if {"near_high", "overbought"} <= ids and (
            "fading_volume" in ids or "extended" in ids):
        return "exhausted_winner"
    if ("downtrend" in ids or "near_low" in ids) and "top_weight" in ids and (
            "downgrade" in ids or "big_detractor" in ids):
        return "heavy_bleeder"
    if ("downgrade" in ids and "near_high" in ids) or (
            "upgrade" in ids and "near_low" in ids):
        return "divergence"
    if "downgrade" in ids and ("downtrend" in ids or "near_low" in ids):
        return "losing_ground"
    if {"big_contributor", "extended"} <= ids:
        return "crowded_strength"
    if "downtrend" not in ids and "unusual_volume" in ids and (
            "upgrade" in ids or "big_upside" in ids):
        return "quiet_breakout"
    if {"oversold", "near_low", "big_detractor"} <= ids:
        return "capitulation"
    if {"unusual_volume", "big_move_1w", "news_flurry"} <= ids:
        return "catalyst"
    # Context fallbacks — only when nothing richer fired.
    if "post_exit" in ids:
        return "ran_without_you"
    if "beats_your_sector" in ids and "downtrend" not in ids:
        return "missing_idea"
    return None


def _bb_num(x) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return float("nan")
    return v


def _bb_flags_for(tkr, row, q, signal, an, moves_for_tkr, news_items,
                  weight_rank, is_top_contrib, is_bottom_contrib, now,
                  beats_sector_gap=None, sector_name=""):
    """Return the list of fired flag dicts for one open ticker. All inputs are
    pre-sliced scalars/objects so this stays a pure, testable function.

    q / an may be None. moves_for_tkr is a list of rating-move dicts for this
    ticker. news_items is the parsed list for this ticker (possibly empty)."""
    flags: list[dict] = []

    def add(fid, domain, weight, direction, pill, frag):
        flags.append({"id": fid, "domain": domain, "weight": weight,
                      "dir": direction, "pill": pill, "frag": frag})

    # ---- sold (closed only) ----
    if str(row.get("status") or "").lower() == "closed":
        pe = _bb_num(row.get("post_exit_pct"))
        if pe == pe and pe >= 10:
            add("post_exit", "position", 1.5, 0, f"+{pe:.0f}% since sold",
                f"up {pe:.0f}% since you sold")
        elif pe == pe and pe <= -10:
            add("post_exit", "position", 1.0, 0, f"{pe:.0f}% since sold",
                f"down {abs(pe):.0f}% since you sold — dodged it")

    # ---- position ----
    if weight_rank is not None and weight_rank <= 5:
        w = 2.5 if weight_rank <= 3 else 2.0
        add("top_weight", "position", w, 0,
            f"#{int(weight_rank)} weight", f"your #{int(weight_rank)} weight")
    if is_top_contrib:
        add("big_contributor", "position", 1.5, 1,
            "top contributor", "one of your biggest contributors")
    if is_bottom_contrib:
        add("big_detractor", "position", 1.5, -1,
            "top detractor", "one of your biggest detractors")
    total_pct = _bb_num(row.get("total_pct"))
    bdate = row.get("baseline_date")
    if total_pct == total_pct and total_pct > 50 and bdate is not None:
        try:
            held_days = (now.tz_convert(None) - pd.Timestamp(bdate)).days
        except (TypeError, ValueError):
            held_days = 0
        if held_days > 365:
            add("long_winner", "position", 1.0, 1,
                f"+{total_pct:.0f}% / {held_days}d",
                f"up {total_pct:.0f}% over {held_days} days held")

    # ---- trend ----
    rsi = _bb_num(q.get("rsi14")) if q is not None else float("nan")
    ext = _bb_num(q.get("sma200_dist_pct")) if q is not None else float("nan")
    r52 = _bb_num(q.get("range52w_pct")) if q is not None else float("nan")
    if rsi == rsi and rsi >= 70:
        w = 2.0 if rsi >= 78 else 1.5
        add("overbought", "trend", w, -1, f"RSI {rsi:.0f}",
            f"overbought at RSI {rsi:.0f}")
    if rsi == rsi and rsi <= 30:
        add("oversold", "trend", 1.5, 1, f"RSI {rsi:.0f}",
            f"oversold at RSI {rsi:.0f}")
    if ext == ext and ext >= 50:
        w = 1.5 if ext >= 100 else 1.0
        add("extended", "trend", w, -1, f"{ext:.0f}% >200DMA",
            f"stretched {ext:.0f}% above its 200-day")
    if r52 == r52 and r52 >= 90:
        add("near_high", "trend", 1.0, 0, "near 52w high", "near its 52-week high")
    if r52 == r52 and r52 <= 10:
        add("near_low", "trend", 1.0, -1, "near 52w low", "near its 52-week low")
    sig = str(signal or "").strip().lower()
    if sig in ("strong downtrend", "trending down"):
        add("downtrend", "trend", 1.0, -1, "downtrend", "in a downtrend")

    # ---- flow ----
    vr = _bb_num(q.get("vol_ratio")) if q is not None else float("nan")
    if vr == vr and vr >= 2.0:
        add("unusual_volume", "flow", 1.5, 0, f"{vr:.1f}x vol",
            f"trading on {vr:.1f}x average volume")
    if vr == vr and vr <= 0.6 and rsi == rsi and rsi >= 65:
        add("fading_volume", "flow", 1.0, -1, f"{vr:.1f}x vol",
            "running on thinning volume")
    w1 = _bb_num(row.get("1w_pct"))
    if w1 == w1 and abs(w1) >= 10:
        add("big_move_1w", "flow", 1.0, 1 if w1 > 0 else -1,
            f"{w1:+.0f}% 1w", f"moved {w1:+.0f}% this week")
    m1 = _bb_num(row.get("1m_pct"))
    m3 = _bb_num(row.get("3m_pct"))
    if (m1 == m1 and m3 == m3 and abs(m1) >= 4 and abs(m3) >= 4
            and (m1 > 0) != (m3 > 0)):
        add("reversal", "flow", 1.0, 0, "reversal",
            f"1m {m1:+.0f}% vs 3m {m3:+.0f}% — turning")

    # ---- street ----
    # rating_moves carries recommendation changes too, but their direction is
    # not signed; we use only target-price moves (signed) for up/down flags.
    target_moves = [m for m in moves_for_tkr if m.get("kind") == "target"]
    cuts = [_bb_num(m.get("pct_change")) for m in target_moves
            if _bb_num(m.get("pct_change")) <= -5]
    raises = [_bb_num(m.get("pct_change")) for m in target_moves
              if _bb_num(m.get("pct_change")) >= 5]
    if cuts:
        cut = min(cuts)
        add("downgrade", "street", 2.0, -1, f"target {cut:+.0f}%",
            f"the Street cut its target {cut:+.0f}%")
    if raises:
        rai = max(raises)
        add("upgrade", "street", 1.5, 1, f"target {rai:+.0f}%",
            f"the Street raised its target {rai:+.0f}%")
    if an is not None:
        tgt = _bb_num(an.get("target_mean"))
        # row["latest"] is in the base currency, the target in the listing's own:
        # compare with the native price when there is one.
        last = _bb_num(row.get("latest"))
        native = _bb_num(an.get("current_price"))
        if last == last and native == native:
            last = native
        if tgt == tgt and last == last and last > 0:
            upside = (tgt / last - 1) * 100
            if upside >= 25:
                add("big_upside", "street", 1.0, 1, f"+{upside:.0f}% to target",
                    f"{upside:.0f}% below the average analyst target")

    # ---- relational (universe only) ----
    if beats_sector_gap is not None and beats_sector_gap >= 10:
        label = sector_name or "sector"
        add("beats_your_sector", "relative", 1.5, 1,
            f"+{beats_sector_gap:.0f}pp vs your {label}",
            f"beating your {label} holdings by {beats_sector_gap:.0f}pp over 12 months")

    return flags


def _bb_sector_avg_returns(returns: pd.DataFrame, meta: pd.DataFrame,
                           prices_native: pd.DataFrame) -> dict:
    """Mean 12-month return of OPEN holdings grouped by industry (fallback
    sector): the same period and currency basis as the universe's ret_12m it is
    compared with, not the return since each purchase."""
    if returns is None or returns.empty or prices_native is None or prices_native.empty:
        return {}
    cutoff = prices_native.index[-1] - pd.DateOffset(months=12)
    op = returns[returns.status == "open"]
    out: dict[str, list] = {}
    for tkr in op.index:
        ind = ""
        if meta is not None and tkr in meta.index:
            ind = str(meta.loc[tkr, "industry"] or meta.loc[tkr, "sector"] or "").strip()
        if not ind:
            continue
        s = prices_native[tkr].dropna() if tkr in prices_native.columns else pd.Series(dtype=float)
        if s.empty or s.index[0] > cutoff + pd.Timedelta(days=7):
            continue                                  # listed for less than a year
        s = s[s.index >= cutoff]
        if len(s) >= 30 and float(s.iloc[0]) > 0:
            out.setdefault(ind, []).append((float(s.iloc[-1]) / float(s.iloc[0]) - 1) * 100)
    return {k: sum(vs) / len(vs) for k, vs in out.items() if vs}


def _bb_build_universe_observations(shortlist, quant_metrics, signals, analyst,
                                    ticker_news, sector_avg, outlook):
    """Stack-score deepened universe shortlist names -> idea observation dicts."""
    now = pd.Timestamp.now(tz="UTC")
    out = []
    for tkr in shortlist:
        q = quant_metrics.loc[tkr] if (quant_metrics is not None
                                       and tkr in quant_metrics.index) else None
        sig = (signals.loc[tkr, "signal"] if (signals is not None
               and tkr in signals.index) else "")
        an = analyst.loc[tkr] if (analyst is not None
                                  and tkr in analyst.index) else None
        items = []
        if ticker_news is not None and tkr in ticker_news.index:
            raw = ticker_news.loc[tkr, "items_json"]
            try:
                items = json.loads(raw) if isinstance(raw, str) and raw else []
            except (TypeError, ValueError):
                items = []
        # relational gap vs the holder's sector
        gap = None
        sector_name = ""
        if outlook is not None and tkr in outlook.index:
            sector_name = str(outlook.loc[tkr].get("industry") or "").strip()
            ret = _bb_num(outlook.loc[tkr].get("ret_12m"))
            if sector_name in sector_avg and ret == ret and ret > 0:   # falling less is no lead
                gap = ret - sector_avg[sector_name]
        row = pd.Series({"status": "universe", "latest": float("nan")})
        flags = _bb_flags_for(
            tkr, row, q, sig, an, [], items, weight_rank=None,
            is_top_contrib=False, is_bottom_contrib=False, now=now,
            beats_sector_gap=gap, sector_name=sector_name)
        if not flags:
            continue
        score, raw, _ = _bb_score(flags)
        archetype = _bb_match_archetype({f["id"] for f in flags})
        tag, body = _bb_narrative(tkr, flags, archetype, score=score)
        # Native price for the card (v2.5 #2). The universe is the S&P 500
        # (universe.csv), so current_price is USD.
        _px = _bb_num(outlook.loc[tkr].get("current_price")) \
            if (outlook is not None and tkr in outlook.index) else float("nan")
        out.append({
            "ticker": tkr, "ownership": "idea", "severity": _bb_severity(flags),
            # Neutral fallback tag: only an archetype (e.g. missing_idea from a
            # beats_your_sector match) earns the "Setup you're missing" claim.
            "title": tag if archetype else "On the radar", "body": body,
            "pills": [f["pill"] for f in sorted(flags, key=lambda f: -f["weight"])],
            "cite": _bb_news_cite(items, now),
            "price": (_px if _px == _px else None), "price_ccy": "$",
            "score": score, "raw": raw,
        })
    out.sort(key=lambda c: (-c["score"], -c["raw"], c["ticker"]))
    return out


def _bb_news_cite(news_items: list[dict], now: pd.Timestamp) -> dict | None:
    """Most-recent news item within _BB_NEWS_CITE_DAYS that has a title + link.
    Returns {title, link, publisher} or None."""
    best = None
    best_ts = None
    for it in news_items or []:
        title = str(it.get("title") or "").strip()
        link = str(it.get("link") or "").strip()
        if not title or not link:
            continue
        ts = pd.to_datetime(it.get("published"), utc=True, errors="coerce")
        if ts is None or ts != ts:
            continue
        if (now - ts).days > _BB_NEWS_CITE_DAYS:
            continue
        if best_ts is None or ts > best_ts:
            best, best_ts = it, ts
    if best is None:
        return None
    return {"title": str(best["title"]).strip(),
            "link": str(best["link"]).strip(),
            "publisher": str(best.get("publisher") or "").strip()}


def _bb_universe_shortlist(universe_outlook: "pd.DataFrame | None",
                           exclude: set[str], n: int = 40) -> list[str]:
    """Pre-rank the universe by a cheap 'can't-miss' composite using cached
    outlook fields only, excluding held/sold names. Returns top-n tickers."""
    if universe_outlook is None or universe_outlook.empty:
        return []
    df = universe_outlook[~universe_outlook.index.isin(exclude)].copy()
    if df.empty:
        return []

    def _norm(s):
        s = pd.to_numeric(s, errors="coerce")
        lo, hi = s.min(), s.max()
        if pd.isna(lo) or hi == lo:
            return s.fillna(0) * 0
        return ((s - lo) / (hi - lo)).fillna(0)

    upside = _norm(df.get("upside"))
    momentum = _norm(df.get("ret_12m"))
    coverage = _norm(df.get("num_analysts"))
    rec = df.get("recommendation").fillna("").str.lower() if "recommendation" in df else ""
    rec_bonus = rec.isin(["buy", "strong_buy"]).astype(float) * 0.2 if len(rec) else 0
    score = upside * (0.6 + 0.4 * coverage) + 0.6 * momentum + rec_bonus
    return list(score.sort_values(ascending=False).head(n).index)


_BB_THIN_SCORE = 3.0    # below this, a read rests on one weak/lonely signal
_BB_THIN_HEDGE = "Early read on a thin signal."


def _bb_narrative(tkr: str, flags: list[dict], archetype: str | None,
                  score: "float | None" = None) -> tuple[str, str]:
    """Return (title_tag, body). Archetype -> bespoke punchy sentence; else a
    fallback that lists the top fragments. Confident, specific, never advice.
    When ``score`` is below _BB_THIN_SCORE the body gets an honest hedge so a
    one-signal read doesn't sound as certain as a multi-domain stack (M-BB)."""
    by_id = {f["id"]: f for f in flags}

    def frag(fid, default=""):
        return by_id[fid]["frag"] if fid in by_id else default

    if archetype == "exhausted_winner":
        body = (f"{tkr} is {frag('overbought', 'overbought')} "
                f"{frag('near_high', 'near its highs')}. "
                f"Momentum trains don't run forever.")
    elif archetype == "heavy_bleeder":
        street = (f" and {frag('downgrade')}" if "downgrade" in by_id else "")
        body = (f"{tkr} is {frag('top_weight', 'a big position')} "
                f"{frag('downtrend', 'heading the wrong way')}{street}. "
                f"Thesis check, not hope.")
    elif archetype == "losing_ground":
        body = (f"{tkr} is {frag('downtrend', frag('near_low', 'falling'))} and "
                f"{frag('downgrade')}. Thesis check, not hope.")
    elif archetype == "divergence":
        body = (f"{tkr}: the tape and the Street disagree. "
                f"One of them is early.")
    elif archetype == "crowded_strength":
        body = (f"{tkr} is {frag('big_contributor', 'carrying the basket')} and "
                f"{frag('extended', 'stretched above its 200-day')}. "
                f"Great until it reverts.")
    elif archetype == "quiet_breakout":
        body = (f"{tkr} is breaking out — {frag('unusual_volume', 'heavy volume')} "
                f"with the Street still onside. The market's noticing.")
    elif archetype == "capitulation":
        body = (f"{tkr} is {frag('oversold', 'washed out')}, "
                f"{frag('near_low', 'near its lows')}. "
                f"Value entry or falling knife.")
    elif archetype == "catalyst":
        body = (f"{tkr} {frag('big_move_1w', 'moved hard')} on "
                f"{frag('unusual_volume', 'heavy volume')} — "
                f"and the news backs it up.")
    elif archetype == "ran_without_you":
        body = (f"You sold {tkr} — {frag('post_exit', 'it moved after you left')}. "
                f"Worth a look at whether the exit was early.")
    elif archetype == "missing_idea":
        body = (f"You don't own {tkr}, but it's {frag('beats_your_sector', 'beating your sector')} "
                f"and {frag('unusual_volume', frag('overbought', 'stacking signals'))}. "
                f"The one you're missing.")
    else:
        top = sorted(flags, key=lambda f: -f["weight"])[:3]
        frags = [f["frag"] for f in top if f.get("frag")]
        joined = "; ".join(frags) if frags else "multiple signals"
        n = len(flags)
        body = f"{tkr}: {n} signal{'s' if n != 1 else ''} stacking — {joined}."

    if score is not None and score < _BB_THIN_SCORE:
        body = f"{body} {_BB_THIN_HEDGE}"
    tag = _BB_TITLE_TAGS.get(archetype or "fallback", _BB_TITLE_TAGS["fallback"])
    return tag, body


def _bb_owned_price(base_px, ccy: str, fx) -> "tuple[float | None, str]":
    """Owned-position price in its NATIVE currency, reconstructed from the
    base-currency price and the latest FX rate (so GBp/pence never surface).
    Falls back to base currency when no rate is available. (v2.5 #2b)"""
    if base_px is None or base_px != base_px:
        return None, BASE_SYMBOL
    if ccy == BASE_CCY:
        return float(base_px), BASE_SYMBOL
    key = f"{ccy}{BASE_CCY}=X"
    if fx is not None and hasattr(fx, "columns") and key in fx.columns:
        rate = fx[key].dropna()
        if len(rate) and float(rate.iloc[-1]) > 0:
            return float(base_px) / float(rate.iloc[-1]), CCY_SYMBOLS.get(ccy, ccy + " ")
    return float(base_px), BASE_SYMBOL


def compute_bigbrain_observations(
    returns: pd.DataFrame,
    meta: pd.DataFrame,
    contrib: "pd.DataFrame | None" = None,
    quant_metrics: "pd.DataFrame | None" = None,
    signals: "pd.DataFrame | None" = None,
    analyst: "pd.DataFrame | None" = None,
    rating_moves: "list[dict] | None" = None,
    ticker_news: "pd.DataFrame | None" = None,
    universe_observations: "list[dict] | None" = None,
    fx: "pd.DataFrame | None" = None,
) -> list[dict]:
    """Discovery board engine. Two lanes: universe ideas (passed in, Phase 2)
    and portfolio (open + sold). Returns up to 4: 2 per lane, backfilled."""
    if returns is None or returns.empty:
        portfolio: list[dict] = []
    else:
        now = pd.Timestamp.now(tz="UTC")
        pool = returns[returns.status.isin(["open", "closed"])]
        open_pos = returns[returns.status == "open"]
        # A weight rank only means something when weights differ: under equal weight
        # every holding ties for first.
        weight_rank = open_pos["weight"].rank(ascending=False, method="min") \
            if open_pos["weight"].nunique() > 1 else pd.Series(dtype=float)
        top_contrib: set[str] = set()
        bottom_contrib: set[str] = set()
        if contrib is not None and not contrib.empty and "contribution_pp" in contrib:
            c_open = contrib[contrib.index.isin(open_pos.index)]
            top_contrib = set(c_open["contribution_pp"].nlargest(3).index)
            bottom_contrib = set(c_open["contribution_pp"].nsmallest(3).index)
        moves_by_tkr: dict[str, list] = {}
        for m in (rating_moves or []):
            moves_by_tkr.setdefault(m["ticker"], []).append(m)

        def news_items(tkr):
            if ticker_news is None or tkr not in ticker_news.index:
                return []
            raw = ticker_news.loc[tkr, "items_json"]
            try:
                return json.loads(raw) if isinstance(raw, str) and raw else []
            except (TypeError, ValueError):
                return []

        portfolio = []
        for tkr, row in pool.iterrows():
            q = quant_metrics.loc[tkr] if (quant_metrics is not None
                                           and tkr in quant_metrics.index) else None
            sig = (signals.loc[tkr, "signal"] if (signals is not None
                   and tkr in signals.index) else "")
            an = analyst.loc[tkr] if (analyst is not None
                                      and tkr in analyst.index) else None
            items = news_items(tkr)
            wr = int(weight_rank.get(tkr, 0)) or None
            flags = _bb_flags_for(
                tkr, row, q, sig, an, moves_by_tkr.get(tkr, []), items,
                weight_rank=wr, is_top_contrib=tkr in top_contrib,
                is_bottom_contrib=tkr in bottom_contrib, now=now)
            if not flags:
                continue
            score, raw, _ = _bb_score(flags)
            archetype = _bb_match_archetype({f["id"] for f in flags})
            tag, body = _bb_narrative(tkr, flags, archetype, score=score)
            # v2.5 #2b: show the holding in its NATIVE currency (Engie -> EUR,
            # US names -> USD) so the whole section is local-currency consistent
            # with the universe ideas. Reconstructed from base price / FX rate.
            _ccy = ticker_currency(meta, tkr)
            _px, _px_ccy = _bb_owned_price(_bb_num(row.get("latest")), _ccy, fx)
            portfolio.append({
                "ticker": tkr,
                "ownership": "sold" if row.get("status") == "closed" else "held",
                "severity": _bb_severity(flags),
                "title": tag, "body": body,
                "pills": [f["pill"] for f in sorted(flags, key=lambda f: -f["weight"])],
                "cite": _bb_news_cite(items, now),
                "price": _px, "price_ccy": _px_ccy,
                "score": score, "raw": raw,
            })
        portfolio.sort(key=lambda c: (-c["score"], -c["raw"], c["ticker"]))

    universe = list(universe_observations or [])
    universe.sort(key=lambda c: (-c["score"], -c.get("raw", 0), c["ticker"]))
    # v2.5 #9: up to 8 cards (4 idea + 4 owned), rendered 2:2 per couple page.
    return _bb_merge_lanes(universe, portfolio, n=8, per_lane=4)


def _bb_merge_lanes(universe: list[dict], portfolio: list[dict],
                    n: int = 4, per_lane: int = 2) -> list[dict]:
    """Take per_lane from each, then backfill remaining slots from whichever
    lane still has candidates. Universe first (top row of the 2x2)."""
    picked = universe[:per_lane] + portfolio[:per_lane]
    if len(picked) < n:
        rest = universe[per_lane:] + portfolio[per_lane:]
        rest.sort(key=lambda c: (-c["score"], c["ticker"]))
        picked += rest[: n - len(picked)]
    return picked[:n]


def log_bigbrain_flags(observations: list[dict], date_str: str,
                       prices: dict, path=None) -> None:
    """Append today's surfaced Big Brain cards to the flag log (real build
    only). De-duped per (date, ticker). Columns: date, ticker, ownership,
    price, label."""
    path = path or BIGBRAIN_LOG_CSV
    if not observations:
        return
    cols = ["date", "ticker", "ownership", "price", "label"]
    try:
        existing = pd.read_csv(path, dtype=str) if path.exists() else pd.DataFrame(columns=cols)
    except Exception:
        existing = pd.DataFrame(columns=cols)
    seen = set(zip(existing.get("date", []), existing.get("ticker", [])))
    new_rows = []
    for o in observations:
        tkr = o.get("ticker")
        if not tkr or (date_str, tkr) in seen:
            continue
        pr = prices.get(tkr)
        new_rows.append({"date": date_str, "ticker": tkr,
                         "ownership": o.get("ownership", ""),
                         "price": "" if pr is None else f"{float(pr):.4f}",
                         "label": o.get("title", "")})
    if not new_rows:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        pd.concat([existing, pd.DataFrame(new_rows)], ignore_index=True).to_csv(path, index=False)
    except Exception as e:
        print(f"WARN couldn't write bigbrain log: {e}", file=sys.stderr)


def _humanize_age(days: int) -> str:
    if days >= 60:
        return f"{days // 30} months"
    if days >= 14:
        return f"{days // 7} weeks"
    if days >= 7:
        return "1 week"
    if days <= 1:
        return "yesterday" if days == 1 else "today"
    return f"{days} days"


def compute_bigbrain_memory(log_df, current_prices: dict, today_str: str) -> dict:
    """For names flagged today that ALSO have an earlier log entry, return
    {ticker: 'flagged <age> ago - <+/-%> since'} using current price vs the
    OLDEST prior flag's price. Skips when no current/prior price."""
    if log_df is None or len(log_df) == 0:
        return {}
    df = log_df.copy()
    df["_d"] = pd.to_datetime(df["date"], errors="coerce")
    today = pd.to_datetime(today_str, errors="coerce")
    out = {}
    for tkr, g in df.groupby("ticker"):
        if not (g["date"] == today_str).any():
            continue                      # not flagged today
        prior = g[g["_d"] < today].sort_values("_d")
        if prior.empty:
            continue
        oldest = prior.iloc[0]
        prior_price = _bb_num(oldest["price"])
        cur = current_prices.get(tkr)
        cur = float(cur) if cur is not None else float("nan")
        if prior_price != prior_price or prior_price <= 0 or cur != cur:
            continue
        pct = (cur / prior_price - 1) * 100
        age = _humanize_age(int((today - oldest["_d"]).days))
        out[tkr] = f"flagged {age} ago &mdash; {pct:+.0f}% since"
    return out


def _quadrant_signal_score(q, signal_label, row):
    """(strength 0..100, direction +/-1) for one holding, from RSI distance,
    trend label, 200-DMA side, and momentum. NaN-safe.

    M-SIG: strength and direction are derived from ONE signed composite (each
    component carries its own sign), so they can't disagree — a name can't read
    'bullish' on the axis while its dominant inputs are falling. strength is the
    composite's magnitude; direction its sign. Conflicting drivers cancel toward
    the neutral middle (low strength) instead of piling into a confident extreme."""
    sig = str(signal_label or "").strip().lower()
    bull = any(w in sig for w in ("uptrend", "near 12m high", "trending up", "bouncing"))
    bear = any(w in sig for w in ("downtrend", "near 12m low", "trending down", "pullback"))
    rsi = _bb_num(q.get("rsi14")) if q is not None else float("nan")
    sma = _bb_num(q.get("sma200_dist_pct")) if q is not None else float("nan")
    m1 = _bb_num(row.get("1m_pct")) if row is not None else float("nan")
    # Signed components, each in [-1, 1] (bullish positive, bearish negative).
    c_rsi = max(-1.0, min(1.0, (rsi - 50) / 50)) if rsi == rsi else 0.0
    c_trend = (1.0 if bull else 0.0) - (1.0 if bear else 0.0)
    c_mom = max(-1.0, min(1.0, m1 / 15)) if m1 == m1 else 0.0
    c_sma = max(-1.0, min(1.0, sma / 50)) if sma == sma else 0.0
    composite = 0.35 * c_rsi + 0.25 * c_trend + 0.2 * c_mom + 0.2 * c_sma  # [-1, 1]
    strength = abs(composite) * 100
    direction = 1 if composite >= 0 else -1
    return strength, direction


def build_signal_strip_data(returns, quant_metrics, signals) -> list[dict]:
    """Per OPEN position: {ticker, signal (-100..+100 bearish->bullish), ret (%)}.

    v2.4: equal weight removed the old size/conviction axis, so this feeds a
    one-dimensional beeswarm — each open name placed along a bearish<->bullish
    technical-signal axis, coloured by its return. `signal` = direction x
    strength from `_quadrant_signal_score`; `ret` is total return to date."""
    if returns is None or returns.empty:
        return []
    op = returns[returns.status == "open"]
    if op.empty:
        return []
    out = []
    for tkr, row in op.iterrows():
        q = quant_metrics.loc[tkr] if (quant_metrics is not None
                                       and tkr in quant_metrics.index) else None
        sig = (signals.loc[tkr, "signal"] if (signals is not None
               and tkr in signals.index) else "")
        strength, direction = _quadrant_signal_score(q, sig, row)
        ret = _bb_num(row.get("total_pct"))
        out.append({"ticker": tkr,
                    "signal": float(direction) * float(min(100.0, strength)),
                    "ret": float(ret) if ret == ret else 0.0})
    return out


def _bb_deepen_universe(shortlist: list[str], meta: pd.DataFrame,
                        fx: pd.DataFrame):
    """Fetch OHLCV + news and compute quant/signals for the universe shortlist.
    Returns (quant_metrics, signals, ticker_news, ohlcv). Best-effort: failures
    just shrink the idea pool, never break the build."""
    if not shortlist:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
    try:
        ohlcv, _failed, _r = download_ohlcv(shortlist)
    except Exception as e:
        print(f"WARN bb universe OHLCV failed: {e}", file=sys.stderr)
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
    if ohlcv.empty:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
    try:
        ohlcv.to_parquet(BB_UNIVERSE_OHLCV_CACHE)
    except Exception:
        pass
    prices_close = ohlcv.xs("Close", axis=1, level=1).copy()
    meta2, _ = fetch_meta(list(prices_close.columns), meta)
    quant = compute_quant_metrics(ohlcv, fx, meta2)
    signals = compute_signals(prices_close)
    news, _ = fetch_ticker_news(list(prices_close.columns), load_ticker_news_cache())
    return quant, signals, news, ohlcv


_BB_NONEQUITY_HINTS = ("bond", "treasury", "gilt", "gold", "silver", "commodity",
                       "money market", "cash")


def _basket_equity_share(returns: pd.DataFrame, meta: pd.DataFrame) -> float | None:
    """Best-effort share of OPEN positions in equities (not bond/commodity/cash
    ETFs), classified by sector/industry keywords. Equal-weight (each open name
    counts once). None if unknowable."""
    if returns is None or returns.empty:
        return None
    op = returns[returns.status == "open"]
    if op.empty:
        return None
    total, equity = 0.0, 0.0
    for tkr, row in op.iterrows():
        w = _pred_num(row.get("weight"))
        if w != w or w <= 0:
            continue
        total += w
        label = ""
        if meta is not None and tkr in meta.index:
            label = (str(meta.loc[tkr, "industry"] or "") + " " +
                     str(meta.loc[tkr, "sector"] or "")).lower()
        if not any(h in label for h in _BB_NONEQUITY_HINTS):
            equity += w
    return (equity / total) if total > 0 else None


def render_bigbrain_macro(top_move: dict | None, equity_share: float | None) -> str:
    """Pinned macro callout for the Big Brain section head. Empty unless the
    sharpest tracked move clears BB_MACRO_DELTA_PP."""
    if not top_move:
        return ""
    d = top_move.get("delta_pp")
    if d is None or abs(d) < BB_MACRO_DELTA_PP:
        return ""
    arrow = "jumped" if d >= 0 else "fell"
    sign = "+" if d >= 0 else "&minus;"
    if equity_share is not None:
        exposure = f" Your basket is ~{equity_share * 100:.0f}% equities &mdash;"
    else:
        exposure = " For an equity-heavy basket like yours,"
    return (
        '<div class="bb-macro">'
        '<span class="bb-macro-tag">&#127760; Macro</span>'
        f'<span class="bb-macro-body">&ldquo;{_esc(top_move["theme"])}&rdquo; '
        f'{arrow} {sign}{abs(d):.0f}pp to {top_move["probability"]:.0f}% since the last build.'
        f'{exposure} worth knowing what the crowd is pricing.</span>'
        '</div>'
    )


_BB_OWN_BADGE = {"held": "held", "sold": "sold", "idea": "not owned"}


def render_bigbrain(observations: list[dict], as_of_str: str, macro_html: str = "",
                    memory: dict | None = None) -> str:
    """v2 discovery board: colour-coded cards (idea / held / sold). Up to 8
    cards (4 idea + 4 owned) shown 2:2 per "couple", with arrows to flip
    between couples (v2.5 #9)."""
    n = len(observations)
    head = (
        '<div class="bb-head">'
        '<h3>Big Brain says</h3>'
        f'<span class="bb-sub">{n} name{"s" if n != 1 else ""} punching above the noise this week</span>'
        f'<span class="bb-asof">as of {as_of_str}</span>'
        '</div>'
    )
    if not observations:
        body = ('<p class="bb-empty">Quiet week &mdash; nothing notable '
                'stacking across your basket or the market right now.</p>')
        return f'<section class="bigbrain-section">{head}{macro_html}{body}</section>'

    def render_card(o: dict) -> str:
        own = o.get("ownership", "held")
        tier = "idea" if own == "idea" else ("good" if own == "sold" else o["severity"])
        badge = _BB_OWN_BADGE.get(own, own)
        pills = "".join(f'<span class="bb-pill">{_esc(p)}</span>'
                        for p in o.get("pills", []))
        mem = (memory or {}).get(o["ticker"])
        mem_html = f'<div class="bb-memory">&#8617; {mem}</div>' if mem else ""
        # idea (universe) tickers have no modal payload -> not clickable
        if own == "idea":
            tkr_html = f'<span class="bb-ticker">{_esc(o["ticker"])}</span>'
        else:
            tkr_html = (f'<span class="bb-ticker ticker-clickable" '
                        f'data-ticker="{_esc(o["ticker"])}">{_esc(o["ticker"])}</span>')
        cite_html = ""
        c = o.get("cite")
        if c:
            pub = f' &mdash; {_esc(c["publisher"])}' if c.get("publisher") else ""
            title = _esc(c["title"][:80] + ("…" if len(c["title"]) > 80 else ""))
            cite_html = (f'<a class="bb-cite" href="{safe_url(c["link"])}" target="_blank" '
                         f'rel="noopener noreferrer">&#8599; {title}{pub}</a>')
        # v2.5 #2: current price next to the ticker (base ccy for held/sold,
        # native for universe ideas). Omitted when unavailable.
        price = o.get("price")
        price_html = (f'<span class="bb-price">{o.get("price_ccy", "")}{price:,.2f}</span>'
                      if price is not None and price == price else "")
        return (
            f'<div class="bb-card bb-tier-{tier}">'
            f'<div class="bb-card-hd">{tkr_html}{price_html}'
            f'<span class="bb-badge">{_esc(badge)}</span>'
            f'<span class="bb-tag">{_esc(o["title"])}</span></div>'
            f'<div class="bb-card-bd">'
            f'<div class="bb-body">{o["body"]}</div>'
            f'<div class="bb-pills">{pills}</div>'
            f'{mem_html}{cite_html}</div></div>'
        )

    # v2.6 #1: with a full board (>4 cards), page 1 = the names you DON'T own
    # (ideas), page 2 = the names you DO own — each flip is a clean
    # "discovery vs portfolio" switch. With <=4 cards there's nothing to flip.
    ideas = [o for o in observations if o.get("ownership") == "idea"]
    owned = [o for o in observations if o.get("ownership") != "idea"]
    if len(observations) <= 4:
        pages: list[list[dict]] = [observations]
    elif ideas and owned:
        pages = [ideas, owned]
    else:                                   # all one type -> chunk into pages of 4
        pages = [observations[i:i + 4] for i in range(0, len(observations), 4)]

    if len(pages) == 1:
        grid = f'<div class="bb-grid">{"".join(render_card(o) for o in pages[0])}</div>'
        return f'<section class="bigbrain-section">{head}{macro_html}{grid}</section>'

    page_divs = []
    for pi, page in enumerate(pages):
        active = " active" if pi == 0 else ""
        page_divs.append(
            f'<div class="bb-page{active}" data-page="{pi}">'
            f'<div class="bb-grid">{"".join(render_card(o) for o in page)}</div></div>'
        )
    nav = (
        '<div class="bb-nav">'
        '<button type="button" class="bb-arrow bb-prev" aria-label="Previous set">&#8249;</button>'
        f'<span class="bb-page-ind"><span class="bb-page-cur">1</span>&#8202;/&#8202;{len(pages)}</span>'
        '<button type="button" class="bb-arrow bb-next" aria-label="Next set">&#8250;</button>'
        '</div>'
    )
    return (f'<section class="bigbrain-section" data-bb-pages="{len(pages)}">{head}'
            f'{macro_html}{nav}<div class="bb-pages">{"".join(page_divs)}</div></section>')


def render_market_expectations(rows: list[dict], as_of_str: str) -> str:
    """Prediction-market sentiment: probability bars + since-last-build deltas,
    sorted by |delta| desc. Source-attributed per row. Shows PRED_WINDOW themes
    at a time with a "Reshuffle" button that cycles through the rest without
    repeats until exhausted (v2.5 #3)."""
    if not rows:
        head = (
            '<div class="me-head"><h3>Market expectations</h3>'
            '<span class="me-sub">what the crowd is pricing '
            f'&middot; as of {as_of_str}</span></div>'
        )
        return ('<section class="market-expectations-section">' + head +
                '<p class="me-empty">Tracking begins next build &mdash; first '
                'snapshot of the prediction markets.</p></section>')
    reshuffle = ('<button type="button" class="me-reshuffle" '
                 'aria-label="Show other themes">&#8635; Reshuffle</button>'
                 if len(rows) > PRED_WINDOW else '')
    head = (
        '<div class="me-head"><h3>Market expectations</h3>'
        f'{reshuffle}'
        '<span class="me-sub">what the crowd is pricing '
        f'&middot; as of {as_of_str}</span></div>'
    )
    legend = ('<p class="me-legend"><b>%</b> = market-implied probability '
              '&middot; the bar mirrors it &middot; '
              '<b>&#9650;/&#9660; pp</b> = change since the last build</p>')
    ordered = sorted(rows, key=lambda r: -abs(r.get("delta_pp") or 0))
    items = []
    for r in ordered:
        prob = r["probability"]
        d = r.get("delta_pp")
        if d is None:
            delta_html = '<span class="me-delta me-flat">&middot;</span>'   # no prior build
        elif abs(d) < 0.5:
            delta_html = '<span class="me-delta me-flat">0pp</span>'        # tracked, unchanged
        else:
            cls = "me-up" if d > 0 else "me-down"
            arrow = "&#9650;" if d > 0 else "&#9660;"
            delta_html = f'<span class="me-delta {cls}">{arrow} {abs(d):.0f}pp</span>'
        theme_html = (f'<a class="me-q" href="{safe_url(r["url"])}" target="_blank" '
                      f'rel="noopener noreferrer">{_esc(r["theme"])}</a>'
                      if r.get("url") else
                      f'<span class="me-q">{_esc(r["theme"])}</span>')
        # The specific market question gives the % meaning ("Fed rate decision"
        # alone is ambiguous; "...above 4.25% after Jun meeting? — 0%" is not).
        q = (r.get("question") or "").replace("**", "").strip()
        if len(q) > 78:
            q = q[:77].rstrip() + "…"
        qsub = f'<span class="me-qsub">{_esc(q)}</span>' if q else ""
        items.append(
            f'<div class="me-row"><div class="me-q-wrap">{theme_html}{qsub}</div>'
            f'<span class="me-prob">{"&lt;1" if 0 < prob < 1 else f"{prob:.0f}"}%</span>{delta_html}'
            f'<span class="me-bar"><i style="width:{max(0, min(100, prob)):.0f}%"></i></span>'
            f'<span class="me-src">{_esc(r["source"])}</span></div>'
        )
    return ('<section class="market-expectations-section">' + head + legend +
            f'<div class="me-list" data-me-window="{PRED_WINDOW}" '
            f'data-me-total="{len(items)}">' + "".join(items) + '</div></section>')


SIGNAL_MAG_FULL_PCT = 40.0   # |return| (%) at which a Signal-map dot reaches full opacity


def render_signal_strip(data: list[dict], as_of: str = "") -> str:
    """Beeswarm: every open position placed along a bearish<->bullish technical
    signal axis, jittered vertically so none overlap, coloured by return (green
    up / red down) with opacity scaling to the SIZE of the move (so a -1% and a
    -50% dot no longer read identically). Dots are clickable + carry a hover
    tooltip. The extremes get text labels. Renders nothing for <2 positions."""
    if not data or len(data) < 2:
        return ""
    W, H = 920, 300
    PX0, PX1, midY, R, GAP = 60, 880, 150, 7.0, 2.0
    step = 2 * R + GAP
    max_off = H / 2 - R - 26          # keep the swarm inside the band

    def x_of(s):                      # signal -100..+100 -> px
        return PX0 + (max(-100.0, min(100.0, s)) + 100) / 200 * (PX1 - PX0)

    # Greedy beeswarm: sort by signal, then place each dot at the y closest to
    # the centre line that doesn't collide with an already-placed neighbour.
    placed = []                       # (x, y, d)
    for d in sorted(data, key=lambda d: d["signal"]):
        x = x_of(d["signal"])
        y = midY
        for k in range(0, 80):
            done = False
            for off in ((0,) if k == 0 else (k * step, -k * step)):
                cand = midY + off
                if abs(off) > max_off:
                    continue
                if not any(abs(px - x) < step and abs(py - cand) < step
                           for px, py, _ in placed):
                    y, done = cand, True
                    break
            if done:
                break
        placed.append((x, y, d))

    # Label only the strongest few on each end so the strip stays clean.
    label_tkrs = {d["ticker"] for d in sorted(data, key=lambda d: -abs(d["signal"]))[:6]}
    dots = []
    for x, y, d in placed:
        cls = "dot-up" if d["ret"] >= 0 else "dot-down"
        tk = _esc(d["ticker"])
        tone = "bullish" if d["signal"] >= 0 else "bearish"
        tip = f'{d["ticker"]} · {tone} signal · {d["ret"]:+.1f}%'
        # Opacity encodes |return|: a flat name stays faint, a big mover saturates,
        # so the *magnitude* (not just direction) is legible. Fixed radius is kept
        # so the beeswarm packing — which assumes a constant r — is untouched.
        op = 0.40 + min(1.0, abs(float(d["ret"])) / SIGNAL_MAG_FULL_PCT) * 0.60
        dots.append(
            f'<circle class="q-dot {cls} ticker-clickable" data-ticker="{tk}" '
            f'cx="{x:.1f}" cy="{y:.1f}" r="{R:.0f}" style="opacity:{op:.2f}">'
            f'<title>{_esc(tip)}</title></circle>'
        )
        if d["ticker"] in label_tkrs:
            anchor = "start" if d["signal"] >= 0 else "end"
            dx = (R + 3) if d["signal"] >= 0 else -(R + 3)
            dots.append(f'<text class="q-tkr" x="{x + dx:.1f}" y="{y + 3:.1f}" '
                        f'text-anchor="{anchor}">{tk}</text>')
    midX = (PX0 + PX1) / 2
    svg = (
        f'<svg viewBox="0 0 {W} {H}" width="100%">'
        f'<line x1="{PX0}" y1="{midY}" x2="{PX1}" y2="{midY}" stroke="var(--border)"/>'
        f'<line x1="{midX:.0f}" y1="42" x2="{midX:.0f}" y2="{H - 42}" stroke="var(--border)" stroke-dasharray="3,4"/>'
        f'<text class="q-q" x="{PX0}" y="{H - 12}">&#9664; bearish tape</text>'
        f'<text class="q-q" x="{midX:.0f}" y="{H - 12}" text-anchor="middle">neutral</text>'
        f'<text class="q-q" x="{PX1}" y="{H - 12}" text-anchor="end">bullish tape &#9654;</text>'
        + "".join(dots) + '</svg>'
    )
    as_of_html = f' &middot; as of {as_of}' if as_of else ''
    return (
        '<section class="quadrant-section">'
        '<div class="q-head"><h3>Signal map</h3>'
        '<span class="q-sub">each open position by technical signal &middot; '
        'colour = return (green up / red down), depth = size of move &middot; '
        f'hover or tap a dot{as_of_html}</span></div>'
        + svg + '</section>'
    )


def render_basket_diversification(data: dict | None, meta: pd.DataFrame) -> str:
    """Three-panel + histogram view of pairwise correlation across open positions.

    Headline = mean of every pair's daily-return correlation; two side panels
    list the three most-correlated pairs (concentration risk) and the three
    most-independent positions (best diversifiers). A small bar chart shows
    the full distribution.
    """
    if not data:
        return ""
    avg = data["avg_corr"]
    n_pos = int(data.get("n_positions", 0))
    # Color the headline: low avg = well diversified (green), high = concentrated (red).
    if avg < 0.30:
        avg_cls, avg_meta = "pos", "well diversified"
    elif avg > 0.60:
        avg_cls, avg_meta = "neg", "highly correlated"
    else:
        avg_cls, avg_meta = "", "moderately diversified"
    # Count-aware honesty: a low average across only a handful of names is not
    # real diversification. Flag the small sample instead of asserting it.
    if n_pos and n_pos < 5 and avg < 0.30:
        avg_meta = f"low avg correlation &mdash; but only {n_pos} names"

    def _ind(t: str) -> str:
        return _industry_label(meta, t)

    # T13: each ticker symbol in the diversification panel gets the
    # `ticker-clickable` class -> opens its detail modal via the generic
    # handler we wired in Batch 2. Pair rows expose both tickers as
    # separately-clickable spans.
    most_rows = []
    for p in data["most_correlated"]:
        sec_a, sec_b = _ind(p["a"]), _ind(p["b"])
        sub = sec_a if sec_a == sec_b else f"{sec_a} / {sec_b}"
        most_rows.append(
            f'<li class="div-row">'
            f'<div class="div-pair">'
            f'<span class="div-pair-syms">'
            f'<span class="ticker-clickable" data-ticker="{_esc(p["a"])}">{_esc(p["a"])}</span>'
            f' &harr; '
            f'<span class="ticker-clickable" data-ticker="{_esc(p["b"])}">{_esc(p["b"])}</span>'
            f'</span>'
            f'<div class="div-pair-sub">{_esc(sub)}</div>'
            f'</div>'
            f'<span class="div-val div-val-hot">{p["corr"]:.2f}</span>'
            f'</li>'
        )

    div_rows = []
    for d in data["best_diversifiers"]:
        sec = _ind(d["ticker"])
        name = str(meta.loc[d["ticker"], "name"]) if d["ticker"] in meta.index else d["ticker"]
        sub = f"{name} &middot; {_esc(sec)}" if sec else _esc(name)
        div_rows.append(
            f'<li class="div-row">'
            f'<div class="div-pair">'
            f'<span class="div-pair-syms ticker-clickable" data-ticker="{_esc(d["ticker"])}">{_esc(d["ticker"])}</span>'
            f'<div class="div-pair-sub">{sub}</div>'
            f'</div>'
            f'<span class="div-val div-val-cool">{d["avg_corr"]:+.2f}</span>'
            f'</li>'
        )

    # Histogram: each bar's height = % of the tallest. Empty buckets get a
    # minimum 2% sliver so the x-axis stays anchored visually.
    # T14: each bar is wrapped in a full-height clickable column so even tiny
    # bars (e.g. one-pair buckets) get a usable click target. The visible bar
    # still scales with count; the parent column captures clicks.
    max_count = max((h["count"] for h in data["histogram"]), default=1) or 1
    bar_html_parts: list[str] = []
    xlabel_html_parts: list[str] = []
    for h in data["histogram"]:
        ratio = h["count"] / max_count
        height_pct = ratio * 100 if h["count"] > 0 else 2
        mid = (h["min"] + h["max"]) / 2
        tooltip = f'{h["min"]:+.2f} to {h["max"]:+.2f}: {h["count"]} pair' + ("s" if h["count"] != 1 else "")
        col_cls = "div-hist-col" + (" div-hist-col-clickable" if h["count"] > 0 else "")
        bar_html_parts.append(
            f'<div class="{col_cls}" '
            f'data-bucket-lo="{h["min"]:.2f}" data-bucket-hi="{h["max"]:.2f}" '
            f'title="{tooltip}">'
            f'<div class="div-hist-bar" style="height:{height_pct:.1f}%"></div>'
            f'</div>'
        )
        xlabel_html_parts.append(f'<span>{mid:+.2f}</span>')

    return f"""<section class="div-section">
  <div class="div-head">
    <h3>Basket diversification <span class="muted">({data["n_positions"]} open positions &middot; 6-month window)</span></h3>
    <p class="muted">How independent are the bets? Lower pairwise correlations
    = more diversification benefit; higher = redundant exposure. Computed on
    {data["n_pairs"]:,} unique pairs of native-currency daily returns.</p>
  </div>
  <div class="div-grid">
    <div class="div-card div-card-headline">
      <div class="div-label">Avg pairwise correlation</div>
      <div class="div-headline {avg_cls}">{avg:+.2f}</div>
      <div class="div-meta">{avg_meta}</div>
    </div>
    <div class="div-card">
      <div class="div-label">Most correlated &mdash; concentration risk</div>
      <ul class="div-list">{''.join(most_rows)}</ul>
    </div>
    <div class="div-card">
      <div class="div-label">Best diversifiers &mdash; lowest avg &rho; vs rest</div>
      <ul class="div-list">{''.join(div_rows)}</ul>
    </div>
  </div>
  <div class="div-histogram">
    <div class="div-hist-label">Distribution of pairwise correlations &mdash; {data["n_pairs"]:,} pairs</div>
    <div class="div-hist-bars">{''.join(bar_html_parts)}</div>
    <div class="div-hist-xlabels">{''.join(xlabel_html_parts)}</div>
  </div>
</section>"""


SECTOR_OUTLOOK_MIN_NAMES = 8   # v3.9: a sector needs this many non-held names to show


def build_industry_outlook(universe_outlook: pd.DataFrame | None,
                           log_tickers: set[str] | None = None,
                           min_holdings: int = 3,
                           top_industries: int = 6, top_stocks_per: int = 3,
                           group_by: str = "industry") -> list[dict]:
    """Group leaderboard built from the reference universe ONLY, with any
    ticker the user already holds (open or closed) filtered out so the section
    surfaces genuinely new ideas.

    Aggregates by `group_by` ("industry" or "sector"): 12-month return weighted
    by START-of-period market cap, plus top stocks by analyst upside. Requires
    min_holdings tickers per group so a single name can't dominate. The group
    label stays under the "industry" key for existing consumers (hero overlay,
    Doctor); "group_by" records which level it is.

    v3.9: weights are start-of-window caps, market_cap / (1 + ret/100). Today's
    cap let a moonshot -- huge now *because* it ran -- dominate its group
    ("Computer Hardware +1606%"); the start cap is what an index bought a year
    ago actually held. The page's Sector outlook uses group_by="sector" (broad
    groups); the hero overlay and Doctor keep industry-level groups.
    """
    if universe_outlook is None or universe_outlook.empty:
        return []
    skip = log_tickers or set()
    records: list[dict] = []
    for tkr, row in universe_outlook.iterrows():
        if tkr in skip:
            continue
        industry = str(row.get(group_by) or "").strip()
        if not industry:
            continue
        ret_12m = row.get("ret_12m")
        if ret_12m is None or pd.isna(ret_12m):
            continue
        up_val = row.get("upside")
        mc_val = row.get("market_cap")
        # v3.9: start-of-period cap = today's cap / growth factor. NaN when the
        # cap is missing/non-positive or the name lost ~everything (growth <=
        # 0), so it drops out of the weighting instead of dividing by ~0.
        growth = 1.0 + float(ret_12m) / 100.0
        start_cap = (float(mc_val) / growth
                     if mc_val is not None and pd.notna(mc_val) and float(mc_val) > 0
                     and growth > 1e-6 else float("nan"))
        records.append({
            "ticker": tkr, "industry": industry,
            "ret_12m": float(ret_12m),
            "market_cap": start_cap,
            "upside": (None if up_val is None or pd.isna(up_val) else float(up_val)),
            "rec": str(row.get("recommendation") or ""),
            "n_an": int(row["num_analysts"]) if pd.notna(row.get("num_analysts")) else 0,
            "cap_tier": str(row.get("cap_tier") or ""),
        })
    if not records:
        return []
    df = pd.DataFrame(records)
    # Aggregate by industry — require min_holdings tickers per industry so a
    # one-stock industry can't dominate the chart.
    groups = []
    for ind, g in df.groupby("industry"):
        if len(g) < min_holdings:
            continue
        # Cap-weighted 12mo return (v2.5 #1), on START-of-period caps (v3.9).
        # Falls back to the simple mean if no constituent has a usable cap.
        mc = g["market_cap"]
        mask = mc > 0
        if mask.any():
            avg_ret = float((g.loc[mask, "ret_12m"] * mc[mask]).sum() / mc[mask].sum())
        else:
            avg_ret = float(g["ret_12m"].mean())
        # Top stocks per industry: prefer those with analyst upside, sort by
        # upside; tiebreak with 12mo return so non-covered names still appear
        # if there's room.
        g_sorted = g.sort_values(
            by=["upside", "ret_12m"], ascending=[False, False],
            na_position="last",
        ).head(top_stocks_per)
        top = [{
            "ticker": r.ticker,
            "ret_12m": float(r.ret_12m),
            "upside": (None if r.upside is None or pd.isna(r.upside) else float(r.upside)),
            "rec": str(r.rec),
            "n_an": int(r.n_an),
            "cap_tier": str(getattr(r, "cap_tier", "") or ""),
        } for r in g_sorted.itertuples(index=False)]
        groups.append({
            "industry": ind,
            "group_by": group_by,
            "n_holdings": int(len(g)),
            "avg_ret_12m": avg_ret,
            "top_stocks": top,
        })
    groups.sort(key=lambda x: x["avg_ret_12m"], reverse=True)
    return groups[:top_industries]


def render_industry_outlook(groups: list[dict], universe_size: int, as_of: str = "") -> str:
    if not groups:
        return ""
    cards = []
    for g in groups:
        stock_rows = []
        for s in g["top_stocks"]:
            if s["upside"] is not None and s["rec"]:
                rec_label, rec_cls = _REC_LABELS.get(s["rec"], ("—", "an-rec-none"))
                up_cls = "pos" if s["upside"] >= 0 else "neg"
                meta_html = (f'<span class="an-rec {rec_cls}">{rec_label}</span>'
                             f'<span class="io-up {up_cls}">{s["upside"]:+.0f}% target</span>')
            else:
                meta_html = '<span class="io-no-cov">no analyst coverage</span>'
            # None/NaN guard: the data builder skips null ret_12m, but a stray
            # None here would TypeError on `>=` / format as "nan%".
            _r = s.get("ret_12m")
            _r_ok = _r is not None and _r == _r
            ret_cls = ("pos" if _r >= 0 else "neg") if _r_ok else ""
            ret_txt = f"{_r:+.0f}%" if _r_ok else "&mdash;"
            tier = s.get("cap_tier", "")
            tier_html = f'<span class="io-tier io-tier-{tier.lower()}">{tier}</span>' if tier else ""
            _tkr = _esc(s["ticker"])
            stock_rows.append(
                f'<div class="io-stock" data-ticker="{_tkr}">'
                f'<div class="io-tkr">{_tkr}{tier_html}</div>'
                f'<div class="io-ret {ret_cls}">{ret_txt}</div>'
                f'<div class="io-meta">{meta_html}</div>'
                f'</div>'
            )
        avg_cls = "pos" if g["avg_ret_12m"] >= 0 else "neg"
        # T11: each card is clickable -> opens "all tickers in this industry"
        # info-modal. The header carries a tiny "see all" hint so the
        # interaction is discoverable without cluttering the card body.
        grp = str(g.get("group_by") or "industry")
        cards.append(
            f'<div class="io-card industry-clickable" data-industry="{_esc(g["industry"])}" '
            f'data-group="{_esc(grp)}" '
            f'title="Click to see every tracked ticker in {_esc(g["industry"])}">'
            f'<div class="io-head">'
            f'<div class="io-industry">{_esc(g["industry"])}</div>'
            f'<div class="io-avg {avg_cls}" title="12-month return weighted by each company&#39;s '
            f'market cap at the start of the period (what an index bought a year ago held)">'
            f'{g["avg_ret_12m"]:+.0f}% 12mo</div>'
            f'</div>'
            f'<div class="io-sub muted">{g["n_holdings"]} tracked stocks <span class="io-expand-hint">&rarr; see all</span></div>'
            f'<div class="io-stocks">{"".join(stock_rows)}</div>'
            f'</div>'
        )
    as_of_note = f" &middot; as of {as_of}" if as_of else ""
    by_sector = bool(groups) and groups[0].get("group_by") == "sector"
    title = "Sector outlook" if by_sector else "Industry outlook"
    basis = ("weighted by each company's size at the start of the period, so a "
             "single runaway stock can't set the number" if by_sector else
             "start-of-period cap-weighted")
    return f"""<section class="industry-section">
  <div class="io-head-row">
    <h3>{title} <span class="muted">({len(groups)})</span></h3>
    <p class="muted">12-mo returns across <code>universe.csv</code> ({universe_size} stocks), {basis}; excludes everything you hold or held. Refreshed monthly{as_of_note}.</p>
  </div>
  <div class="io-grid">{''.join(cards)}</div>
</section>"""


# === v3.10 Bear watch: names several signals rate weak (short-side screen) ===
# Counterpart of the Value screen: universe names never held, where >= 3 signals
# agree, at least one from price/analysts (fundamentals alone are not a short
# case). Short interest drives a crowding badge, not the ranking: it confirms a
# bearish consensus but is also what powers a squeeze. See temp/bear-watch-spec.md.
BEAR_MIN_STRIKES    = 3
BEAR_MAX_ROWS       = 10
BEAR_TARGET_GAP     = -5.0    # analyst mean target this % (or more) below price
BEAR_DOWNTREND_RET  = -15.0   # 12m return at or below ...
BEAR_DOWNTREND_RNG  = 25.0    # ... and in the bottom quarter of the 52-week range
BEAR_MAX_DE         = 200.0   # yfinance D/E is a percent: > 200 = > 2.0x
BEAR_MAX_PE         = 60.0
BEAR_COUNTER_UPSIDE = 20.0    # analysts still see >= this upside -> caution chip
BEAR_MARKET_SIGNALS = ("target_below", "bearish_rating", "downtrend")
BEAR_SIGNAL_LABELS = {
    "target_below":   "Target below price",
    "bearish_rating": "Sell-side bearish",
    "downtrend":      "Downtrend",
    "rev_shrinking":  "Revenue shrinking",
    "cash_burn":      "Burning cash",
    "heavy_debt":     "Debt > 2x equity",
    "unprofitable":   "Loss-making (ROE < 0)",
    "very_expensive": "P/E > 60",
}


def _bear_num(v):
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def short_crowding(short_pct_float, short_ratio, shares_short=None,
                   shares_short_prior=None) -> dict:
    """Crowding tier from short interest. crowded: >= 15% of float or >= 7 days
    to cover; elevated: >= 7% or >= 4 days; light otherwise; na when both are
    missing (mostly non-US names). Pure; never raises."""
    pct, days = _bear_num(short_pct_float), _bear_num(short_ratio)
    cur, prior = _bear_num(shares_short), _bear_num(shares_short_prior)
    change = ((cur / prior - 1.0) * 100.0) if (cur is not None and prior) else None
    if pct is None and days is None:
        tier = "na"
    elif (pct or 0) >= 0.15 or (days or 0) >= 7:
        tier = "crowded"
    elif (pct or 0) >= 0.07 or (days or 0) >= 4:
        tier = "elevated"
    else:
        tier = "light"
    return {"tier": tier, "pct": pct, "days": days, "change_pct": change}


def build_bear_watch(universe_outlook: "pd.DataFrame | None",
                     log_tickers: "set[str] | None" = None) -> list[dict]:
    """Rows for the Bear watch, ranked by signal count, then most bearish analyst
    target, then weakest 12m return; capped at BEAR_MAX_ROWS. Pure; never raises."""
    if universe_outlook is None or len(universe_outlook) == 0:
        return []
    skip = log_tickers or set()
    out = []
    for tkr, r in universe_outlook.iterrows():
        if tkr in skip:
            continue
        up, ret = _bear_num(r.get("upside")), _bear_num(r.get("ret_12m"))
        rng = _bear_num(r.get("range52w_pct"))
        rev, fcf = _bear_num(r.get("rev_growth")), _bear_num(r.get("fcf"))
        de, roe, pe = (_bear_num(r.get("debt_to_equity")), _bear_num(r.get("roe")),
                       _bear_num(r.get("pe")))
        rec = str(r.get("recommendation") or "").lower()
        sig = []
        if up is not None and up <= BEAR_TARGET_GAP:
            sig.append("target_below")
        if rec in ("underperform", "sell", "strong_sell"):
            sig.append("bearish_rating")
        if (ret is not None and rng is not None and ret <= BEAR_DOWNTREND_RET
                and rng <= BEAR_DOWNTREND_RNG):
            sig.append("downtrend")
        if rev is not None and rev < 0:
            sig.append("rev_shrinking")
        if fcf is not None and fcf < 0:
            sig.append("cash_burn")
        if de is not None and de > BEAR_MAX_DE:
            sig.append("heavy_debt")
        if roe is not None and roe < 0:
            sig.append("unprofitable")
        if pe is not None and pe > BEAR_MAX_PE:
            sig.append("very_expensive")
        if len(sig) < BEAR_MIN_STRIKES or not any(x in BEAR_MARKET_SIGNALS for x in sig):
            continue
        counter = (f"analysts bullish {up:+.0f}%"
                   if up is not None and up >= BEAR_COUNTER_UPSIDE else None)
        out.append({
            "ticker": str(tkr), "name": str(r.get("name") or tkr),
            "sector": str(r.get("sector") or ""), "ret_12m": ret, "upside": up,
            "signals": sig, "n": len(sig), "counter": counter,
            "crowding": short_crowding(r.get("short_pct_float"), r.get("short_ratio"),
                                       r.get("shares_short"), r.get("shares_short_prior")),
        })
    out.sort(key=lambda x: (-x["n"],
                            x["upside"] if x["upside"] is not None else float("inf"),
                            x["ret_12m"] if x["ret_12m"] is not None else float("inf")))
    return out[:BEAR_MAX_ROWS]


_BEAR_RISK_NOTE = ("A screen, not advice. Shorting can lose more than 100% (a stock can "
                   "keep rising), costs a borrow fee, and the lender can recall the shares; "
                   "a crowded short can squeeze sharply. Prices only: no borrow costs or margin.")


def _bear_pct(v):
    return "&mdash;" if v is None else f"{v:+.0f}%"


def _bear_crowd_html(c: dict) -> str:
    if c["tier"] == "na":
        return ('<span class="bw-crowd bw-crowd-na" title="No short-interest data '
                '(common for non-US names)">n/a</span>')
    bits = []
    if c["pct"] is not None:
        bits.append(f'{c["pct"] * 100:.1f}%')
    if c["days"] is not None:
        bits.append(f'{c["days"]:.1f}d')
    arrow = ""
    if c["change_pct"] is not None and abs(c["change_pct"]) >= 1:
        arrow = (f' <span class="bw-chg">{"&uarr;" if c["change_pct"] > 0 else "&darr;"}'
                 f'{abs(c["change_pct"]):.0f}%</span>')
    label = {"crowded": "crowded &middot; squeeze risk", "elevated": "elevated",
             "light": "light"}[c["tier"]]
    return (f'<span class="bw-crowd bw-crowd-{c["tier"]}" title="Short interest: % of float '
            f'sold short &middot; days to cover &middot; change vs last month">{label}'
            f'<small>{" &middot; ".join(bits)}{arrow}</small></span>')


def render_bear_watch(rows: list[dict], as_of_str: str) -> str:
    head = ('<div class="bw-head"><h3>Bear watch</h3>'
            '<span class="bw-sub">names several signals rate weak &middot; S&amp;P 500, '
            f'never held &middot; as of {_esc(as_of_str)}</span></div>')
    risk = f'<p class="bw-risk">{_esc(_BEAR_RISK_NOTE)}</p>'
    if not rows:
        return (f'<section class="bear-watch-section">{head}'
                '<p class="bw-empty">No names met the bar this build (3+ weak signals, '
                f'at least one from price or analysts).</p>{risk}</section>')
    trs = []
    for r in rows:
        chips = "".join(
            f'<span class="bw-chip{" bw-mkt" if s in BEAR_MARKET_SIGNALS else ""}">'
            f'{_esc(BEAR_SIGNAL_LABELS.get(s, s))}</span>' for s in r["signals"])
        if r.get("counter"):
            chips += f'<span class="bw-chip bw-counter">{_esc(r["counter"])}</span>'
        ret_cls = "neg" if (r["ret_12m"] or 0) < 0 else "pos"
        up_cls = "neg" if (r["upside"] or 0) < 0 else "pos"
        trs.append(
            f'<tr><td class="bw-tkr"><span class="ticker-clickable" '
            f'data-ticker="{_esc(r["ticker"])}">{_esc(r["ticker"])}</span></td>'
            f'<td class="bw-name">{_esc(r["name"])}<small>{_esc(r["sector"])}</small></td>'
            f'<td class="num {ret_cls}">{_bear_pct(r["ret_12m"])}</td>'
            f'<td class="num {up_cls}">{_bear_pct(r["upside"])}</td>'
            f'<td class="bw-sigs">{chips}</td><td>{_bear_crowd_html(r["crowding"])}</td></tr>')
    table = ('<div class="bw-scroll"><table class="bw-table"><thead><tr><th>Ticker</th>'
             '<th>Name</th><th class="num">12-mo</th>'
             '<th class="num" title="Analyst mean target vs price">vs target</th>'
             '<th>Weak signals</th><th title="Short interest">Crowding</th></tr></thead>'
             f'<tbody>{"".join(trs)}</tbody></table></div>')
    return f'<section class="bear-watch-section">{head}{risk}{table}</section>'


def build_value_screen(universe_outlook: "pd.DataFrame | None",
                       log_tickers: "set[str] | None" = None,
                       bb_idea_tickers: "set[str] | None" = None,
                       min_pass: "int | None" = None,
                       near_low_pct: "float | None" = None) -> list[dict]:
    """v2.6 Value screen: quality+value names trading near their 52-week low.

    Six filters: #1 near-52w-low is a REQUIRED gate; #2 cheap vs sector (P/E
    below the sector's median P/E); #3 positive FCF; #4 ROE > threshold; #5
    positive revenue growth; #6 debt/equity below threshold. #2-#6 are scored;
    a name needs VALUE_MIN_PASS of 6 to appear. Universe-only: names in
    log_tickers (held/sold) are dropped (discovery-led). Returns the full
    filtered list sorted by (pass_count desc, P/E discount-to-sector desc);
    the renderer caps + paginates. See value-screen-spec.md.
    """
    if universe_outlook is None or len(universe_outlook) == 0:
        return []
    min_pass = VALUE_MIN_PASS if min_pass is None else min_pass
    near_low_pct = VALUE_NEAR_LOW_PCT if near_low_pct is None else near_low_pct
    skip = log_tickers or set()
    bb = bb_idea_tickers or set()
    df = universe_outlook[~universe_outlook.index.isin(skip)]

    def _n(v) -> float:
        try:
            f = float(v)
        except (TypeError, ValueError):
            return float("nan")
        return f if f == f else float("nan")

    # Sector-median P/E (positive P/E only), per sector with enough priced peers.
    sector_med: dict[str, float] = {}
    if "sector" in df.columns and "pe" in df.columns:
        peers = pd.DataFrame({"sector": df["sector"].astype(str),
                              "pe": pd.to_numeric(df["pe"], errors="coerce")})
        peers = peers[peers["pe"] > 0]
        for sec, g in peers.groupby("sector"):
            if len(g) >= VALUE_MIN_SECTOR_N:
                sector_med[sec] = float(g["pe"].median())

    rows: list[dict] = []
    for tkr, r in df.iterrows():
        r52 = _n(r.get("range52w_pct"))
        if not (r52 == r52 and r52 <= near_low_pct):
            continue                                          # #1 gate
        sec = str(r.get("sector") or "")
        pe = _n(r.get("pe"))
        med = sector_med.get(sec)
        f_cheap = bool(pe == pe and pe > 0 and med is not None and pe < med)
        pe_disc = ((med - pe) / med) if (med and pe == pe and pe > 0) else float("nan")
        fcf = _n(r.get("fcf"));         f_fcf = bool(fcf == fcf and fcf > 0)
        mc = _n(r.get("market_cap"))
        fcf_yield = (fcf / mc * 100.0) if (fcf == fcf and mc == mc and mc > 0) else float("nan")
        roe = _n(r.get("roe"));         f_roe = bool(roe == roe and roe > VALUE_MIN_ROE)
        rev = _n(r.get("rev_growth"));  f_rev = bool(rev == rev and rev > 0)
        de_raw = _n(r.get("debt_to_equity"))
        de = (de_raw / 100.0) if de_raw == de_raw else float("nan")  # yfinance D/E is a %
        f_de = bool(de == de and de < VALUE_MAX_DE)
        passed = {"near_low": True, "cheap": f_cheap, "fcf": f_fcf,
                  "roe": f_roe, "rev": f_rev, "de": f_de}
        pass_count = sum(1 for v in passed.values() if v)
        if pass_count < min_pass:
            continue
        rows.append({
            "ticker": tkr, "name": str(r.get("name") or tkr), "sector": sec,
            "price": _n(r.get("current_price")),
            "pe": pe, "sector_median_pe": med, "pe_discount": pe_disc,
            "pb": _n(r.get("pb")), "roe": roe, "rev_growth": rev,
            "fcf_positive": f_fcf, "fcf_yield": fcf_yield,
            "debt_to_equity": de, "range52w_pct": r52,
            "pass_count": pass_count, "passed": passed, "is_bb_idea": tkr in bb,
        })
    rows.sort(key=lambda x: (
        -x["pass_count"],
        -(x["pe_discount"] if x["pe_discount"] == x["pe_discount"] else float("-inf")),
    ))
    return rows


def render_value_screen(rows: list[dict], as_of_str: str) -> str:
    """Scorecard table of value-screen survivors. Price + optional BB tag next to
    the ticker; green cells = filter passed; up to VALUE_MAX_ROWS shown in pages
    of VALUE_PAGE with flip arrows. `as_of_str` is the universe cache's refresh
    date (the data is only as fresh as that monthly fetch). See value-screen-spec.md."""
    head_h3 = '<h3>Value screen</h3>'
    if not rows:
        return (f'<section class="value-screen-section"><div class="vs-head">{head_h3}'
                f'<span class="vs-sub">as of {as_of_str}</span></div>'
                '<p class="vs-empty">No S&amp;P 500 names cleared the value filters near a '
                '52-week low this build.</p></section>')

    total = len(rows)
    shown = rows[:VALUE_MAX_ROWS]
    plural = "name" if total == 1 else "names"
    cap_note = f' &middot; showing top {VALUE_MAX_ROWS}' if total > VALUE_MAX_ROWS else ''
    bar = ('passed all 6 filters' if VALUE_MIN_PASS >= 6
           else f'passed &ge;{VALUE_MIN_PASS}/6')
    sub = (f'<span class="vs-sub">{total} {plural} {bar} '
           f'&middot; S&amp;P 500 &middot; as of {as_of_str}{cap_note}</span>')
    legend = ('<p class="vs-legend"><b>Near a 52-week low</b> (required) + cheap vs sector, '
              'positive FCF, ROE&gt;10%, revenue growth, debt/equity&lt;1.5. '
              'Cells shade by strength vs the others shown &mdash; deeper = better; '
              'hover a column heading for what it measures. '
              'New ideas only &mdash; excludes names you already hold.</p>')

    def _num(v, d=1):
        return f'{v:.{d}f}' if (v is not None and v == v) else '&mdash;'

    def _pct(v):
        return f'{v * 100:.0f}%' if (v is not None and v == v) else '&mdash;'

    def _rng(key):
        vals = [r.get(key) for r in shown
                if r.get(key) is not None and r.get(key) == r.get(key)]
        return (min(vals), max(vals)) if vals else (None, None)

    def _heat(val, lo, hi, invert=False, rgb="52,211,153"):
        """Faint background whose opacity scales with where `val` sits in
        [lo,hi] across the shown rows, so a strong value reads deeper than a
        marginal one. invert=True for 'lower is better' columns (P/E, P/B,
        D/E, 52w distance)."""
        if val is None or val != val or lo is None or hi is None or hi <= lo:
            return ""
        t = (val - lo) / (hi - lo)
        if invert:
            t = 1 - t
        t = max(0.0, min(1.0, t))
        return f'background:rgba({rgb},{0.05 + t * 0.35:.2f})'

    pe_lo, pe_hi = _rng("pe");  pb_lo, pb_hi = _rng("pb");  roe_lo, roe_hi = _rng("roe")
    rev_lo, rev_hi = _rng("rev_growth");  de_lo, de_hi = _rng("debt_to_equity")
    w_lo, w_hi = _rng("range52w_pct");  fy_lo, fy_hi = _rng("fcf_yield")

    body = []
    for r in shown:
        bb_tag = '<span class="vs-bb-tag" title="Also a Big Brain idea">BB</span>' if r.get("is_bb_idea") else ''
        row_cls = 'vs-row vs-bb' if r.get("is_bb_idea") else 'vs-row'
        price = r.get("price")
        price_html = f'<span class="vs-price">${price:,.2f}</span>' if (price is not None and price == price) else ''
        fcf_y = r.get("fcf_yield")
        if fcf_y is not None and fcf_y == fcf_y:
            fy_cls = "vs-pass" if fcf_y > 0 else "vs-fail"
            fcf_html = f'<span class="{fy_cls}">{fcf_y:.1f}%</span>'
        else:
            fcf_html = '<span class="vs-fail">&mdash;</span>'
        pe, pb, roe = r.get("pe"), r.get("pb"), r.get("roe")
        rev, de, w = r.get("rev_growth"), r.get("debt_to_equity"), r.get("range52w_pct")
        pass_cls = "vs-pass" if r["pass_count"] >= 6 else "vs-mid"
        body.append(
            f'<tr class="{row_cls}">'
            f'<td class="vs-tkr"><span class="vs-sym">{_esc(r["ticker"])}</span>{bb_tag}{price_html}</td>'
            f'<td class="vs-sector">{_esc(r["sector"] or "&mdash;")}</td>'
            f'<td class="num vs-cell vs-c-pe" style="{_heat(pe, pe_lo, pe_hi, invert=True)}">{_num(pe)}</td>'
            f'<td class="num vs-cell vs-c-pb" style="{_heat(pb, pb_lo, pb_hi, invert=True)}">{_num(pb)}</td>'
            f'<td class="num vs-cell vs-c-roe" style="{_heat(roe, roe_lo, roe_hi)}">{_pct(roe)}</td>'
            f'<td class="num vs-cell vs-c-rev" style="{_heat(rev, rev_lo, rev_hi)}">{_pct(rev)}</td>'
            f'<td class="num vs-cell vs-c-fcf" style="{_heat(r.get("fcf_yield"), fy_lo, fy_hi)}">{fcf_html}</td>'
            f'<td class="num vs-cell vs-c-de" style="{_heat(de, de_lo, de_hi, invert=True)}">{_num(de, 2)}</td>'
            f'<td class="num vs-cell vs-c-52w" style="{_heat(w, w_lo, w_hi, invert=True, rgb="245,158,11")}">{_num(w, 0)}%</td>'
            f'<td class="num {pass_cls} vs-passcount vs-c-pass">{r["pass_count"]}/6</td>'
            f'</tr>'
        )

    n_shown = len(shown)
    nav, section_attr, table_attr = '', '', ''
    if n_shown > VALUE_PAGE:
        npages = (n_shown + VALUE_PAGE - 1) // VALUE_PAGE
        section_attr = f' data-vs-pages="{npages}"'
        table_attr = f' data-vs-page="{VALUE_PAGE}"'
        nav = ('<div class="vs-nav">'
               '<button type="button" class="vs-arrow vs-prev" aria-label="Previous set">&#8249;</button>'
               f'<span class="vs-page-ind"><span class="vs-page-cur">1</span>&#8202;/&#8202;{npages}</span>'
               '<button type="button" class="vs-arrow vs-next" aria-label="Next set">&#8250;</button>'
               '</div>')

    header = ('<thead><tr>'
              '<th>Ticker</th><th>Sector</th>'
              '<th class="num" title="Trailing price/earnings. Passes when positive and below its sector median (cheaper than peers).">P/E</th>'
              '<th class="num" title="Price/book ratio. Lower is cheaper relative to book value.">P/B</th>'
              '<th class="num" title="Return on equity — profitability. Passes above 10%.">ROE</th>'
              '<th class="num" title="Year-over-year revenue growth. Passes when positive.">Rev</th>'
              '<th class="num" title="Free-cash-flow yield = FCF / market cap. Higher = more cash generated per dollar of market value. The 6-filter gate still requires positive FCF.">FCF yld</th>'
              '<th class="num" title="Debt / equity. Passes below 1.5.">D/E</th>'
              '<th class="num" title="Where the price sits in its 52-week range: 0% = at the low. Required gate: within 10% of the low.">52w</th>'
              '<th class="num" title="How many of the six filters this name passed.">Pass</th>'
              '</tr></thead>')
    return (f'<section class="value-screen-section"{section_attr}>'
            f'<div class="vs-head">{head_h3}{sub}</div>{legend}{nav}'
            f'<div class="vs-scroll"><table class="vs-table"{table_attr}>'
            f'{header}<tbody>{"".join(body)}</tbody></table></div></section>')


def render_news(news_items: list[dict]) -> str:
    if not news_items:
        return """<section class="news-section">
  <div class="news-head"><h3>Market news</h3><span class="muted news-stale">unavailable at last build</span></div>
  <p class="muted">RSS feed unreachable when this page was generated.</p>
</section>"""
    rows = []
    sources_seen = []  # preserve order, dedupe
    for it in news_items:
        src = str(it["source"])
        if src not in sources_seen:
            sources_seen.append(src)
        rows.append(
            f'<a class="news-row" data-source="{_esc(src)}" href="{safe_url(it["link"])}" target="_blank" rel="noopener noreferrer">'
            f'  <div class="news-title">{_esc(it["title"])}</div>'
            f'  <div class="news-meta"><span class="news-src">{_esc(src)}</span>'
            f'  <span class="news-dot">·</span><span class="news-when">{_esc(it["published_pretty"])}</span></div>'
            f'</a>'
        )
    chips = ['<button class="news-chip active" data-src="*">All</button>']
    for src in sources_seen:
        chips.append(f'<button class="news-chip" data-src="{_esc(src)}">{_esc(src)}</button>')
    built = datetime.now(timezone.utc).strftime("%d %b %H:%M UTC")
    return f"""<section class="news-section">
  <div class="news-head">
    <h3>Market news</h3>
    <span class="muted news-stale">as of {built}</span>
  </div>
  <div class="news-chips" role="tablist">{''.join(chips)}</div>
  <div class="news-list">{''.join(rows)}</div>
</section>"""


def _rec_label(rec: str) -> "tuple[str, str]":
    """(display label, css class) for a normalized rec key."""
    return _REC_LABELS.get(_norm_rec(rec), ("&mdash;", "an-rec-none"))


_RM_GROUP_CAP = 10      # max rows per group
_RM_GROUP_RESERVE = 4   # slots kept for the opposite direction (cuts / downgrades)


def _cap_with_reserve(good: list, bad: list,
                      total: int = _RM_GROUP_CAP,
                      reserve: int = _RM_GROUP_RESERVE) -> list:
    """Show `good` first (priority), but reserve up to `reserve` slots for `bad`
    when any exist, so the opposite direction never fully disappears under the
    cap. Falls back to all-`good` when there's no `bad` (e.g. no target cuts)."""
    keep_bad = min(len(bad), reserve)
    good_show = good[: max(total - keep_bad, 0)]
    bad_show = bad[: total - len(good_show)]
    return good_show + bad_show


def _rm_target_row(m: dict) -> str:
    """A price-target row. Direct grid children so the $ columns align across
    rows: ticker | before | arrow | after | pct | rec(context)."""
    tkr = _esc(m["ticker"])
    pct = m["pct_change"]
    pcls = "pos" if pct >= 0 else "neg"
    sign = "+" if pct >= 0 else ""
    clabel, ccls = _rec_label(m.get("cur_rec", ""))
    return (
        f'<div class="rm-row rm-row--target" data-ticker="{tkr}">'
        f'<span class="rm-tkr ticker-clickable" data-ticker="{tkr}">{tkr}</span>'
        f'<span class="rm-from">${m["before"]:,.2f}</span>'
        f'<span class="rm-arrow">&rarr;</span>'
        f'<span class="rm-to">${m["after"]:,.2f}</span>'
        f'<span class="rm-pct {pcls}">{sign}{pct:.1f}%</span>'
        f'<span class="rm-rec rm-rec-static {ccls}">{clabel}</span>'
        f'</div>'
    )


def _rm_rec_row(m: dict) -> str:
    """A recommendation-change row. Grid children: ticker | target(context) |
    rec move (arrow + before -> after)."""
    tkr = _esc(m["ticker"])
    d = _rec_direction(m["before"], m["after"])
    if d == "up":
        dir_cls, arrow = "rm-up", "&uarr;"
    elif d == "down":
        dir_cls, arrow = "rm-down", "&darr;"
    else:
        dir_cls, arrow = "rm-lat", "&rarr;"
    blabel, _ = _rec_label(m["before"])
    alabel, _ = _rec_label(m["after"])
    ct = m.get("cur_target")
    tgt_ctx = (f'<span class="rm-target rm-target-static">${ct:,.2f}</span>'
               if ct is not None else
               '<span class="rm-target rm-target-static">&mdash;</span>')
    return (
        f'<div class="rm-row rm-row--rec" data-ticker="{tkr}">'
        f'<span class="rm-tkr ticker-clickable" data-ticker="{tkr}">{tkr}</span>'
        f'{tgt_ctx}'
        f'<span class="rm-rec rm-rec-move {dir_cls}">'
        f'<span class="rm-rec-arrow">{arrow}</span>'
        f'<span class="rm-rec-from">{blabel}</span>'
        f'<span class="rm-arrow">&rarr;</span>'
        f'<span class="rm-rec-to">{alabel}</span>'
        f'</span>'
        f'</div>'
    )


# === v3.4 #2: Signal stacking (non-owned recurrence memory) ==================
SIGNAL_STACK_MIN_DAYS = 2      # persistence: distinct days to qualify on recurrence
SIGNAL_STACK_MIN_ENGINES = 2   # agreement: distinct engines to qualify on breadth (day-one useful)
SIGNAL_STACK_CAP = 8           # rows shown
SIGNAL_STACK_HOT_WINDOW = 7    # "hot this week" lookback (days)
SIGNAL_STACK_HOT_MIN = 3       # distinct days in the window to flag hot
SIGNAL_STACK_KEEP_DAYS = 90    # history prune horizon
_SS_ENGINE_NAMES = {"BB": "Big Brain idea", "VS": "Value screen",
                    "RI": "Re-entry idea (buy-rated, 25%+ upside)",
                    "RM": "Rating move"}
# "RE" rows (until v3.13) listed every sold name every day, signal or not, and
# crowded out the rest. They are dropped from the history; "RI" replaces them.
_SS_RETIRED_SOURCES = {"RE"}
REENTRY_MIN_UPSIDE = 25.0      # % to the mean target, same bar as Big Brain


def reentry_signal_names(candidates, analyst) -> list[str]:
    """Sold names that show a re-entry signal today: analysts rate them a buy and
    their mean target is REENTRY_MIN_UPSIDE or more above the price."""
    out = []
    for t in candidates or []:
        if analyst is None or t not in analyst.index:
            continue
        a = analyst.loc[t]
        tgt, px = _bb_num(a.get("target_mean")), _bb_num(a.get("current_price"))
        if (_norm_rec(a.get("recommendation")) in ("strong_buy", "buy", "outperform")
                and tgt == tgt and px == px and px > 0
                and (tgt / px - 1) * 100 >= REENTRY_MIN_UPSIDE):
            out.append(t)
    return out


def record_signal_history(flagged, today, history_path=SIGNAL_HISTORY,
                          keep_days=SIGNAL_STACK_KEEP_DAYS):
    """Append today's non-owned signal flags to the rolling history parquet,
    replacing any existing same-day rows and pruning older than keep_days.
    ``flagged`` maps source key -> iterable of tickers. Long-form rows are
    [date, ticker, source]. Best-effort; never raises. Returns the frame."""
    today = pd.Timestamp(today).normalize()
    out_cols = ["date", "ticker", "source"]
    rows = []
    for source, tickers in (flagged or {}).items():
        for t in dict.fromkeys(tickers or []):   # de-dupe, preserve order
            if t:
                rows.append({"date": today, "ticker": str(t), "source": str(source)})
    cur = pd.DataFrame(rows, columns=out_cols)
    if history_path.exists():
        try:
            hist = pd.read_parquet(history_path)
        except Exception:
            hist = pd.DataFrame(columns=out_cols)
    else:
        hist = pd.DataFrame(columns=out_cols)
    if not hist.empty:
        hist["date"] = pd.to_datetime(hist["date"]).dt.normalize()
        hist = hist[hist["date"] != today]        # idempotent same-day replace
        hist = hist[~hist["source"].isin(_SS_RETIRED_SOURCES)]
    combined = pd.concat([hist, cur], ignore_index=True)
    if not combined.empty:
        combined["date"] = pd.to_datetime(combined["date"]).dt.normalize()
        cutoff = today - pd.Timedelta(days=keep_days)
        combined = combined[combined["date"] >= cutoff].reset_index(drop=True)
    try:
        history_path.parent.mkdir(parents=True, exist_ok=True)
        combined.to_parquet(history_path)
    except Exception as e:
        print(f"WARN couldn't write signal history: {e}", file=sys.stderr)
    return combined


def _is_rm_upgrade(m: dict) -> bool:
    """A Rating-moves entry that counts as a positive signal: a target hike or
    a recommendation upgrade."""
    if not isinstance(m, dict):
        return False
    if m.get("kind") == "target":
        try:
            return float(m.get("pct_change", 0.0)) > 0
        except (TypeError, ValueError):
            return False
    if m.get("kind") == "recommendation":
        return _rec_direction(m.get("before", ""), m.get("after", "")) == "up"
    return False


def compute_signal_stacking(history, as_of, price_lookup=None, name_lookup=None,
                            *, owned=None, min_days=SIGNAL_STACK_MIN_DAYS,
                            min_engines=SIGNAL_STACK_MIN_ENGINES,
                            cap=SIGNAL_STACK_CAP, hot_window=SIGNAL_STACK_HOT_WINDOW,
                            hot_min=SIGNAL_STACK_HOT_MIN):
    """Aggregate the rolling history into ranked 'signals stacking' rows for the
    current calendar month of ``as_of``. A name qualifies when signals STACK —
    either ``>= min_engines`` distinct engines flag it (agreement, available from
    day one) OR it recurs on ``>= min_days`` distinct days (persistence, builds
    over time). Ranked by engine breadth first, then days. ``price_lookup`` /
    ``name_lookup`` are dicts {ticker: (price, symbol)} / {ticker: name}. Pure;
    never raises. Returns a list of {ticker,name,price,ccy_symbol,days,engines,hot}."""
    if history is None or getattr(history, "empty", True):
        return []
    try:
        h = history.copy()
        h["date"] = pd.to_datetime(h["date"]).dt.normalize()
        asof = pd.Timestamp(as_of).normalize()
        month_start = asof.replace(day=1)
        h = h[(h["date"] >= month_start) & (h["date"] <= asof)]
        if h.empty:
            return []
        owned_set = set(owned or [])
        hot_cutoff = asof - pd.Timedelta(days=hot_window - 1)
        price_lookup = price_lookup or {}
        name_lookup = name_lookup or {}
        rows = []
        for tkr, g in h.groupby("ticker"):
            if tkr in owned_set:
                continue
            days = int(g["date"].nunique())
            engines = sorted(set(g["source"].astype(str).tolist()))
            # Signals stack via AGREEMENT (>= min_engines distinct engines, day-one
            # useful) OR PERSISTENCE (>= min_days distinct days, accrues over time).
            if len(engines) < min_engines and days < min_days:
                continue
            hot_days = int(g[g["date"] >= hot_cutoff]["date"].nunique())
            price, sym = None, "$"
            pv = price_lookup.get(tkr)
            if isinstance(pv, (tuple, list)) and len(pv) == 2:
                price, sym = float(pv[0]), str(pv[1])
            elif pv is not None:
                price = float(pv)
            rows.append({
                "ticker": tkr, "name": str(name_lookup.get(tkr, tkr)),
                "price": price, "ccy_symbol": sym, "days": days,
                "engines": engines, "hot": hot_days >= hot_min,
                "flags": int(len(g[["date", "source"]].drop_duplicates())),
            })
        # Ties go to the most flags in total, so the capped list is not just the
        # start of the alphabet.
        rows.sort(key=lambda r: (-len(r["engines"]), -r["days"], -r["flags"], r["ticker"]))
        return rows[:cap]
    except Exception:
        return []


def render_signal_stacking(rows, as_of) -> str:
    """Toggled inline panel (Doctor/Shockwave pattern): ranked recurring
    non-owned names. All dynamic text is _esc-escaped."""
    as_of_e = _esc(str(as_of or ""))
    if not rows:
        body = ('<p class="ss-empty muted">No stacked signals yet &mdash; names appear '
                'when 2+ engines flag the same non-owned stock, or one flags it on 2+ '
                'days this month.</p>')
    else:
        items = []
        for r in rows:
            tkr = _esc(str(r.get("ticker", "")))
            name = _esc(str(r.get("name", "")))
            sym = _esc(str(r.get("ccy_symbol", "$")))
            price = r.get("price")
            price_html = f"{sym}{price:,.2f}" if price is not None else "&mdash;"
            days = int(r.get("days", 0))
            hot = '<span class="ss-hot">hot</span>' if r.get("hot") else ""
            chips = "".join(
                f'<span class="ss-eng ss-eng-{_esc(str(e).lower())}" '
                f'title="{_esc(_SS_ENGINE_NAMES.get(e, str(e)))}">{_esc(str(e))}</span>'
                for e in (r.get("engines") or []))
            items.append(
                f'<div class="ss-row">'
                f'<span class="ss-tkr ticker-clickable" data-ticker="{tkr}">{tkr}</span>'
                f'<span class="ss-name">{name}</span>'
                f'<span class="ss-price">{price_html}</span>'
                f'<span class="ss-seen">Seen {days}d</span>'
                f'<span class="ss-engs">{chips}{hot}</span>'
                f'</div>')
        body = '<div class="ss-list">' + "".join(items) + "</div>"
    return f'''<section class="signal-stacking-wrap" id="signal-stacking-wrap" aria-hidden="true" aria-label="Signal stacking">
  <div class="signal-stacking-card">
    <div class="ss-head">
      <span class="ss-eyebrow">Signal stacking</span>
      <span class="ss-sub muted">non-owned names where signals stack up &mdash; multiple engines or repeat days</span>
      <span class="ss-asof">as of {as_of_e}</span>
    </div>
    {body}
  </div>
</section>'''


# === v3.4 #4: Industry overlay on the hero chart ============================
INDUSTRY_OVERLAY_N_OWNED = 3
INDUSTRY_OVERLAY_N_NONOWNED = 2
INDUSTRY_OVERLAY_COLORS = ["#5dcaa5", "#85b7eb", "#e09a85", "#d4537e", "#ef9f27"]
# Non-owned 12m returns beyond this (abs) are almost certainly a data glitch in
# a universe constituent (bad split/price) — skip so the chart isn't hijacked.
INDUSTRY_OVERLAY_MAX_ABS_RET = 200.0


def build_industry_overlay_series(transactions, prices, meta, returns,
                                  industry_groups, *,
                                  n_owned=INDUSTRY_OVERLAY_N_OWNED,
                                  n_nonowned=INDUSTRY_OVERLAY_N_NONOWNED,
                                  colors=INDUSTRY_OVERLAY_COLORS):
    """v3.4 #4: up to n_owned owned-industry equal-weight TWR series (built like
    the basket, ranked by window return) + up to n_nonowned non-owned industry
    12m endpoints from the outlook (excluding owned industries). Pure; never
    raises; returns [] when nothing to show."""
    out: list[dict] = []
    try:
        owned_industries: dict[str, list] = {}
        if (returns is not None and not returns.empty and meta is not None
                and "status" in returns.columns):
            for t in returns[returns.status == "open"].index:
                ind = (str(meta.loc[t, "industry"]).strip()
                       if t in meta.index and pd.notna(meta.loc[t, "industry"]) else "")
                if ind:
                    owned_industries.setdefault(ind, []).append(t)
        owned_series = []
        if transactions is not None and not transactions.empty:
            for ind, tkrs in owned_industries.items():
                sub = transactions[transactions["ticker"].isin(tkrs)]
                if sub.empty:
                    continue
                ser = compute_basket_mtm_series(sub, prices)
                if ser is None or ser.empty:
                    continue
                w = ser.resample("W-FRI").last().ffill().dropna()
                if w.empty:
                    continue
                owned_series.append((ind, float(w.iloc[-1]),
                                     [d.strftime("%Y-%m-%d") for d in w.index],
                                     [round(float(v), 4) for v in w.tolist()]))
        owned_series.sort(key=lambda x: x[1], reverse=True)
        owned_series = owned_series[:n_owned]
        ci = 0
        for ind, _fin, dates, vals in owned_series:
            out.append({"name": ind, "kind": "owned",
                        "color": colors[ci % len(colors)],
                        "series": {"dates": dates, "values": vals}})
            ci += 1
        picked = 0
        for g in (industry_groups or []):
            if picked >= n_nonowned:
                break
            ind = str(g.get("industry") or "").strip()
            if not ind or ind in owned_industries:
                continue
            ar = g.get("avg_ret_12m")
            if ar is None or pd.isna(ar):
                continue
            if abs(float(ar)) > INDUSTRY_OVERLAY_MAX_ABS_RET:
                continue                       # data-glitch outlier — skip
            out.append({"name": ind, "kind": "outlook",
                        "color": colors[ci % len(colors)],
                        "endpoint": round(float(ar), 4)})
            ci += 1
            picked += 1
        return out
    except Exception:
        return []


# === v3.4 #5: lightweight analyst modal for NON-OWNED Rating-moves names =====
# Owned/tracked tickers open the full chart modal (DATA payload). Names that
# appear in Rating moves but aren't in the basket (e.g. re-entry candidates like
# FANG) have no chart data, so they get a compact analyst-snapshot card drawn
# from the same analyst frame that generated the moves. Pure + escaped.

def _rmm_name(ticker, meta=None, universe=None, analyst=None):
    """Best display name for a non-owned ticker; falls back to the ticker."""
    for src in (meta, universe, analyst):
        idx = getattr(src, "index", None)
        if idx is not None and ticker in idx:
            row = src.loc[ticker]
            nm = row.get("name") if hasattr(row, "get") else None
            if nm is not None and str(nm).strip() and str(nm).strip() != ticker:
                return str(nm).strip()
    return ticker


def render_analyst_card(f: dict) -> str:
    """Escaped HTML body for the non-owned analyst-snapshot modal (v3.4 #5)."""
    sym = f.get("sym", "$")

    def money(v):
        return f"{sym}{v:,.2f}" if v is not None else "&mdash;"

    up = f.get("upside")
    up_html = (f'<span class="rmm-up {"pos" if up >= 0 else "neg"}">'
               f'{"+" if up >= 0 else ""}{up:.1f}%</span>'
               if up is not None else '')
    rlabel, rcls = _rec_label(str(f.get("rec", "")))
    n = f.get("n_analysts")
    n_html = (f'{n} analyst{"s" if n != 1 else ""}' if n is not None
              else "coverage n/a")
    thigh, tlow = f.get("target_high"), f.get("target_low")
    range_html = ""
    if thigh is not None and tlow is not None:
        range_html = ('<div class="rmm-row"><span class="rmm-k">Target range</span>'
                      f'<span class="rmm-v">{money(tlow)} &ndash; {money(thigh)}</span></div>')
    move_bits = []
    for m in (f.get("moves") or []):
        if m.get("kind") == "target":
            pc = float(m.get("pct_change", 0.0) or 0.0)
            move_bits.append(f'target {money(m.get("before"))} &rarr; '
                             f'{money(m.get("after"))} ({"+" if pc >= 0 else ""}{pc:.1f}%)')
        elif m.get("kind") == "recommendation":
            bl, _ = _rec_label(str(m.get("before", "")))
            al, _ = _rec_label(str(m.get("after", "")))
            move_bits.append(f'{bl} &rarr; {al}')
    move_html = ('<div class="rmm-move"><span class="rmm-k">Flagged</span> '
                 + " &middot; ".join(move_bits) + '</div>') if move_bits else ""
    return (
        '<div class="rmm-card">'
        '<div class="rmm-tag">discovery only &middot; no position</div>'
        '<div class="rmm-grid">'
        f'<div class="rmm-row"><span class="rmm-k">Price</span>'
        f'<span class="rmm-v">{money(f.get("price"))}</span></div>'
        f'<div class="rmm-row"><span class="rmm-k">Mean target</span>'
        f'<span class="rmm-v">{money(f.get("target"))} {up_html}</span></div>'
        f'{range_html}'
        f'<div class="rmm-row"><span class="rmm-k">Rating</span>'
        f'<span class="rmm-v {rcls}">{rlabel} '
        f'<span class="muted">&middot; {n_html}</span></span></div>'
        f'</div>{move_html}</div>'
    )


def build_rating_moves_modal_payload(moves, analyst, owned_tickers,
                                     meta=None, universe=None) -> dict:
    """Map non-owned Rating-moves tickers -> {name, title, sub, html}. Pure;
    tolerates None/empty inputs. Owned names are skipped (they keep the full
    modal); a ticker with no analyst row is skipped (nothing to show)."""
    if not moves or analyst is None or getattr(analyst, "empty", True):
        return {}
    owned = set(owned_tickers or [])
    by_tkr: dict[str, list] = {}
    for m in (moves or []):
        t = m.get("ticker")
        if not t or t in owned:
            continue
        by_tkr.setdefault(t, []).append(m)
    out: dict[str, dict] = {}
    for t, ms in by_tkr.items():
        if t not in analyst.index:
            continue
        row = analyst.loc[t]

        def _f(col):
            v = row.get(col) if hasattr(row, "get") else None
            try:
                return float(v) if v is not None and pd.notna(v) else None
            except (TypeError, ValueError):
                return None

        price, target = _f("current_price"), _f("target_mean")
        n_an = _f("num_analysts")
        rec = _norm_rec(row.get("recommendation") if hasattr(row, "get") else "")
        if price is None and target is None and not rec:
            continue
        upside = (((target / price) - 1.0) * 100.0
                  if (price and target and price > 0 and target > 0) else None)
        name = _rmm_name(t, meta, universe, analyst)
        ccy = "USD"
        if meta is not None and t in getattr(meta, "index", []):
            ccy = ticker_currency(meta, t) or "USD"
        fields = {
            "ticker": t, "name": name, "sym": CCY_SYMBOLS.get(ccy, "$"),
            "price": price, "target": target,
            "target_high": _f("target_high"), "target_low": _f("target_low"),
            "upside": upside, "rec": rec,
            "n_analysts": int(n_an) if n_an is not None else None, "moves": ms,
        }
        out[t] = {"name": name, "title": _esc(t),
                  "sub": f"{_esc(name)} &middot; not in your basket",
                  "html": render_analyst_card(fields)}
    return out


def build_signal_modal_cards(tickers, universe, analyst=None, owned=None,
                             meta=None) -> dict:
    """v3.4 #2: analyst-snapshot cards for non-owned Signal-stacking names,
    sourced from the universe outlook (preferred) then the portfolio analyst
    frame. Reuses render_analyst_card (range/flagged lines omit gracefully when
    the source lacks them). Pure; safe on None/empty. Returns {ticker: {...}}."""
    owned_set = set(owned or [])
    out: dict[str, dict] = {}
    for t in dict.fromkeys(tickers or []):
        if t in owned_set:
            continue
        row = None
        for src in (universe, analyst):
            if src is not None and t in getattr(src, "index", []):
                row = src.loc[t]
                break
        if row is None:
            continue

        def _f(col):
            v = row.get(col) if hasattr(row, "get") else None
            try:
                return float(v) if v is not None and pd.notna(v) else None
            except (TypeError, ValueError):
                return None

        price, target = _f("current_price"), _f("target_mean")
        rec = _norm_rec(row.get("recommendation") if hasattr(row, "get") else "")
        if price is None and target is None and not rec:
            continue
        n_an = _f("num_analysts")
        upside = (((target / price) - 1.0) * 100.0
                  if (price and target and price > 0 and target > 0) else None)
        name = _rmm_name(t, meta, universe, analyst)
        ccy = "USD"
        if meta is not None and t in getattr(meta, "index", []):
            ccy = ticker_currency(meta, t) or "USD"
        fields = {
            "ticker": t, "name": name, "sym": CCY_SYMBOLS.get(ccy, "$"),
            "price": price, "target": target,
            "target_high": _f("target_high"), "target_low": _f("target_low"),
            "upside": upside, "rec": rec,
            "n_analysts": int(n_an) if n_an is not None else None, "moves": [],
        }
        out[t] = {"name": name, "title": _esc(t),
                  "sub": f"{_esc(name)} &middot; not in your basket",
                  "html": render_analyst_card(fields)}
    return out


def render_rating_moves(moves: list[dict], prior_exists: bool,
                        baseline_date=None, baseline_seeded: bool = False) -> str:
    """v2.7 #4: split into two groups so BOTH kinds always show:
      - Price targets (upsides first, then cuts by magnitude) — each row also
        shows the current recommendation.
      - Recommendations (upgrades/initiations first, then downgrades) — each row
        flags direction (green up arrow / red down arrow) + the current target.
    v2.8: moves are measured against a rolling ~2-week baseline; when its date is
    known we show "since <date>" so the window is never a mystery (and a stale
    note if the baseline is unusually old). Empty-state copy depends on whether a
    baseline exists yet."""
    head = '<h3>Rating moves</h3>'
    if baseline_date is not None:
        _bd = pd.Timestamp(baseline_date)
        _label = f"{_bd.day} {_bd.strftime('%b')}"
        _age = (pd.Timestamp(datetime.now(timezone.utc).date()).normalize()
                - _bd.normalize()).days
        _stale = f' &middot; baseline {_age}d old' if _age > 16 else ''
        if baseline_seeded:
            # Cold-start: the baseline is a backdated copy of the legacy snapshot,
            # not a real measurement on that date — don't imply it was.
            sub = ('<span class="muted rm-sub">vs seeded baseline &middot; real '
                   '2-week history still building &middot; target &geq; 5% or rec change</span>')
        else:
            sub = (f'<span class="muted rm-sub">since {_label} &middot; '
                   f'target &geq; 5% or rec change{_stale}</span>')
    else:
        sub = ('<span class="muted rm-sub">rolling ~2-week window &middot; '
               'target &geq; 5% or rec change</span>')
    targets = [m for m in moves if m["kind"] == "target"]
    recs = [m for m in moves if m["kind"] == "recommendation"]
    if not targets and not recs:
        empty_msg = ("Building the 2-week history &mdash; rating moves appear as "
                     "daily analyst snapshots accumulate."
                     if not prior_exists
                     else "No material moves in the last ~2 weeks.")
        return f"""<section class="rating-moves-section">
  <div class="rm-head">{head}{sub}</div>
  <p class="muted rm-empty">{empty_msg}</p>
</section>"""
    # Price targets: upsides first (desc), then cuts by magnitude (desc) — but a
    # few slots are reserved for cuts so a big -X% never disappears under the cap.
    ups = sorted([m for m in targets if m["pct_change"] >= 0],
                 key=lambda m: (-m["pct_change"], m["ticker"]))
    cuts = sorted([m for m in targets if m["pct_change"] < 0],
                  key=lambda m: (m["pct_change"], m["ticker"]))   # most negative first
    targets_display = _cap_with_reserve(ups, cuts)
    # Recommendations: upgrades/initiations first, then downgrades; within a
    # group by resulting rating strength, then ticker. Downgrades get reserved
    # slots too, mirroring the targets group.
    def _rec_rank_key(m):
        return (_REC_RANK.get(_norm_rec(m["after"]), 9), m["ticker"])
    # Green upgrades must RESULT in buy or stronger (no "upgrade to hold").
    rec_up = sorted([m for m in recs
                     if _rec_direction(m["before"], m["after"]) == "up"
                     and _REC_RANK.get(_norm_rec(m["after"]), 9) <= 1],
                    key=_rec_rank_key)
    rec_down = sorted([m for m in recs
                       if _rec_direction(m["before"], m["after"]) == "down"],
                      key=_rec_rank_key)
    recs_display = _cap_with_reserve(rec_up, rec_down)

    groups = []
    if targets_display:
        rows = "".join(_rm_target_row(m) for m in targets_display)
        groups.append(
            '<div class="rm-group rm-group--targets">'
            '<div class="rm-group-label">Price targets '
            '<span class="muted">&middot; upsides first</span></div>'
            f'<div class="rm-list">{rows}</div></div>'
        )
    if recs_display:
        rows = "".join(_rm_rec_row(m) for m in recs_display)
        groups.append(
            '<div class="rm-group rm-group--recs">'
            '<div class="rm-group-label">Recommendations '
            '<span class="muted">&middot; upgrades first</span></div>'
            f'<div class="rm-list">{rows}</div></div>'
        )
    return f"""<section class="rating-moves-section">
  <div class="rm-head">{head}{sub}</div>
  <div class="rm-cols">{''.join(groups)}</div>
</section>"""


def render_toolbar(panel_n: int, n: int, returns: pd.DataFrame | None = None,
                   meta: pd.DataFrame | None = None) -> str:
    # Sector chips — derived from the GICS sectors actually present in returns.
    # Empty sector falls into "Other" so users can still reach those.
    sector_chips = ""
    if returns is not None and meta is not None and not returns.empty:
        sectors_seen: dict[str, int] = {}
        for tkr in returns.index:
            sec = (str(meta.loc[tkr, "sector"]).strip() if tkr in meta.index else "") or "Other"
            sectors_seen[sec] = sectors_seen.get(sec, 0) + 1
        ordered = sorted(sectors_seen.items(), key=lambda x: (-x[1], x[0]))
        chip_html = ['<button class="chip chip-sm chip-sec active" data-sector="*">All sectors</button>']
        for sec, count in ordered:
            chip_html.append(
                f'<button class="chip chip-sm chip-sec" data-sector="{_esc(sec)}">'
                f'{_esc(sec)} <span class="chip-count">{count}</span></button>'
            )
        sector_chips = f'<div class="chips chips-sectors" role="tablist">{"".join(chip_html)}</div>'
    return f"""<div class="toolbar">
  <input class="search" placeholder="Filter by ticker..." aria-label="Filter by ticker" />
  <div class="chips" role="tablist">
    <button class="chip active" data-filter="all">All {n}</button>
    <button class="chip" data-filter="basket">Open</button>
    <button class="chip" data-filter="closed">Closed</button>
    <button class="chip" data-filter="winners">Winners</button>
    <button class="chip" data-filter="losers">Losers</button>
    <button class="chip" data-filter="top10">Top 10</button>
    <button class="chip" data-filter="bottom10">Bottom 10</button>
  </div>
  {sector_chips}
</div>"""


# v1.8 T1: fixed-viewBox coordinate space for the modal chart. JS scales the
# viewBox to whatever the modal renders at via preserveAspectRatio="none", so
# the polyline + axis tick coordinates stay correct regardless of modal size.
# Padding chosen to match the legacy JS render (padL/padR/padT/padB) so the
# visual proportions are preserved.
MODAL_VB_W, MODAL_VB_H = 1000, 600
MODAL_VB_PAD_L, MODAL_VB_PAD_R = 56, 32
MODAL_VB_PAD_T, MODAL_VB_PAD_B = 28, 56


def _modal_polyline_d(rebased_values: list[float]) -> dict:
    """Pre-compute the modal chart's polyline + axis ticks in fixed viewBox
    coordinates (T1). Returns a dict that the JS render path consumes:

        {
          "points":  "x1,y1 x2,y2 ..." for the rebased polyline,
          "area_d":  "M ... Z" for the gradient-filled area under the line,
          "zero_y":  y-coordinate of the 0% baseline,
          "y_ticks": [{"v": pct, "y": y}, ...] 6 ticks,
          "x_ticks": [{"idx": i, "x": x}, ...] up to 5 ticks (idx into series),
          "xs":      [float, ...] per-point x coords (for hover indexing),
          "ys":      [float, ...] per-point y coords (for hover dot positioning),
          "vmin":    minimum rebased value (incl. 0% floor),
          "vmax":    maximum rebased value (incl. 0% floor),
        }

    JS uses `xs` + `ys` for hover snapping, and the other fields as-is to
    paint the chart at first open.
    """
    n = len(rebased_values)
    if n == 0:
        return {"points": "", "area_d": "", "zero_y": 0,
                "y_ticks": [], "x_ticks": [], "xs": [], "ys": [],
                "vmin": 0.0, "vmax": 0.0}
    vmin = min(0.0, min(rebased_values))
    vmax = max(0.0, max(rebased_values))
    span = max(vmax - vmin, 1e-9)
    inner_w = MODAL_VB_W - MODAL_VB_PAD_L - MODAL_VB_PAD_R
    inner_h = MODAL_VB_H - MODAL_VB_PAD_T - MODAL_VB_PAD_B

    def _x(i: int) -> float:
        if n == 1:
            return MODAL_VB_PAD_L + inner_w / 2
        return MODAL_VB_PAD_L + (i / (n - 1)) * inner_w

    def _y(v: float) -> float:
        return MODAL_VB_PAD_T + (1 - (v - vmin) / span) * inner_h

    xs = [_x(i) for i in range(n)]
    ys = [_y(v) for v in rebased_values]
    points = " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys))
    zero_y = _y(0.0)
    # 6 y-ticks (incl. endpoints) — matches the legacy JS render.
    y_ticks = []
    for i in range(6):
        v = vmin + (i / 5) * span
        y_ticks.append({"v": float(v), "y": float(_y(v))})
    # Up to 5 x-ticks, evenly spaced over the series (indices into the
    # weekly series so JS can label them with the matching date).
    x_tick_count = min(5, n)
    x_tick_idx = []
    for i in range(x_tick_count):
        if x_tick_count == 1:
            x_tick_idx.append(0)
        else:
            x_tick_idx.append(int(round((i / (x_tick_count - 1)) * (n - 1))))
    # v1.9 #2: per-segment color. Split the polyline into same-sign runs at
    # zero crossings so the JS render can color above-baseline portions green
    # and below-baseline portions red. Crossing x is linearly interpolated
    # against the rebased values so the color flip lands exactly on the
    # baseline, not the next data point. Single-segment outputs (positions
    # that never cross zero) are the common case for clean winners.
    segments: list[dict] = []
    if n >= 1:
        cur_above = rebased_values[0] >= 0
        cur_pts: list[tuple[float, float]] = [(xs[0], ys[0])]
        for i in range(1, n):
            prev_v, cur_v = rebased_values[i - 1], rebased_values[i]
            x_prev, x_cur = xs[i - 1], xs[i]
            if (prev_v >= 0) == (cur_v >= 0):
                cur_pts.append((x_cur, ys[i]))
            else:
                denom = abs(prev_v) + abs(cur_v)
                t = abs(prev_v) / denom if denom > 0 else 0.5
                x_cross = x_prev + t * (x_cur - x_prev)
                cur_pts.append((x_cross, zero_y))
                segments.append({
                    "pts": " ".join(f"{x:.1f},{y:.1f}" for x, y in cur_pts),
                    "above": cur_above,
                })
                cur_above = cur_v >= 0
                cur_pts = [(x_cross, zero_y), (x_cur, ys[i])]
        segments.append({
            "pts": " ".join(f"{x:.1f},{y:.1f}" for x, y in cur_pts),
            "above": cur_above,
        })
    # Slimmed payload: JS reconstructs xs/ys/area-path at render time
    # (cheap, sub-millisecond) which keeps the payload ~600 KB smaller across
    # the basket. Tick x-coords are derived in JS from `_x(idx)` mirror.
    return {
        "points": points,
        "segments": segments,
        "zero_y": float(zero_y),
        "y_ticks": y_ticks,
        "x_tick_idx": x_tick_idx,
        "n": n,
        "vmin": float(vmin),
        "vmax": float(vmax),
    }


# v2.0 lazy-modal: fields kept inline in docs/index.html (needed at first paint
# by the main table, sort/filter chips, contributors panel). Everything NOT in
# this set moves to docs/data/payload.json, fetched on idle and merged into
# DATA[tkr] on first modal-open.
# Conservative: includes a few fields (status, contribution) that the modal
# also uses but which the main-table render path needs at startup. Cost of
# duplication ~10 KB; cost of missing one = broken table at first paint.
LIGHT_KEYS: frozenset[str] = frozenset({
    "name", "sector", "industry", "currency",
    "weight", "total", "ytd", "w1", "m1", "m3",
    "status", "signal", "signal_tone", "signal_detail",
    "contribution",
})


def split_payload(full: dict) -> tuple[dict, dict]:
    """Split the per-ticker payload into light (inline) + heavy (sidecar).

    Light dict carries only LIGHT_KEYS that exist on each entry (handles
    watchlist entries gracefully — they may omit modal-only fields).
    Heavy dict carries everything else."""
    light, heavy = {}, {}
    for tkr, d in full.items():
        light[tkr] = {k: d[k] for k in LIGHT_KEYS if k in d}
        heavy_entry = {k: v for k, v in d.items() if k not in LIGHT_KEYS}
        if heavy_entry:
            heavy[tkr] = heavy_entry
    return light, heavy


def build_data_payload(returns: pd.DataFrame, prices: pd.DataFrame,
                       meta: pd.DataFrame, contrib: pd.DataFrame,
                       signals: pd.DataFrame,
                       prices_native: pd.DataFrame,
                       returns_native: pd.DataFrame,
                       quant_metrics: pd.DataFrame | None = None,
                       ticker_news: pd.DataFrame | None = None) -> dict:
    daily = prices.ffill()
    contrib_lookup = contrib["contribution_pp"].to_dict() if not contrib.empty else {}
    payload = {}
    for tkr, r in returns.iterrows():
        if tkr not in daily.columns:
            continue
        s = daily[tkr].dropna()
        if s.empty:
            continue
        # Draw the FULL holding path from the earliest buy across all cycles, so a
        # sold-then-rebought name (e.g. MSTR under the every-sell-resets snapshot)
        # shows its pre-re-buy history + trade markers. The 0%/baseline divisor
        # below stays r.baseline (active-cycle cost), so no displayed % moves.
        _chart_start = (r.first_acquired_date
                        if "first_acquired_date" in r.index and pd.notna(r.first_acquired_date)
                        else r.baseline_date)
        s_from_base = s.loc[s.index >= _chart_start]
        s_weekly = s_from_base.resample("W-FRI").last().ffill().dropna()
        if s_weekly.empty:
            s_weekly = s_from_base.tail(1)
        sig = signals.loc[tkr] if tkr in signals.index else None
        ccy = ticker_currency(meta, tkr)
        ccy_symbol = CCY_SYMBOLS.get(ccy, ccy + " ")

        # FX attribution: (1 + total_base) = (1 + total_native) * (1 + fx_change)
        # So fx_change = (1 + total_base) / (1 + total_native) - 1
        native_total = None
        native_baseline = None
        native_latest = None
        fx_change = None
        if ccy != BASE_CCY and tkr in returns_native.index:
            rn = returns_native.loc[tkr]
            native_total = float(rn.total_pct)
            native_baseline = float(rn.baseline)
            native_latest = float(rn.latest)
            denom = 1 + native_total / 100
            if abs(denom) > 1e-9:
                fx_change = ((1 + r.total_pct / 100) / denom - 1) * 100

        # NaN-safe number helper for JSON (Python's json doesn't allow NaN)
        def _safe(v):
            if v is None:
                return None
            try:
                fv = float(v)
                return None if (fv != fv) else fv  # NaN check
            except (TypeError, ValueError):
                return None

        payload[tkr] = {
            "name": str(meta.loc[tkr, "name"]) if tkr in meta.index else tkr,
            "sector": str(meta.loc[tkr, "sector"]) if tkr in meta.index else "",
            "industry": str(meta.loc[tkr, "industry"]) if tkr in meta.index else "",
            "currency": ccy,
            "ccy_symbol": ccy_symbol,
            "baseline": float(r.baseline),
            "baseline_date": r.baseline_date.strftime("%Y-%m-%d"),
            # v1.8.1 B4: expose last_action_date (most recent SELL for closed,
            # last txn for any status) so the modal can show "between buy and
            # sell" rather than the misleading "since buy" for closed positions.
            "last_action_date": (pd.Timestamp(r.last_action_date).strftime("%Y-%m-%d")
                                  if "last_action_date" in r.index and pd.notna(r.last_action_date)
                                  else None),
            "latest": float(r.latest),
            "total": float(r.total_pct),
            "w1": _safe(r["1w_pct"]),
            "m1": _safe(r["1m_pct"]),
            "m3": _safe(r["3m_pct"]),
            "ytd": _safe(r.ytd_pct),
            "weight": float(r.weight),
            "contribution": float(contrib_lookup.get(tkr, 0.0)) if r.weight > 0 else None,
            "signal": str(sig.signal) if sig is not None else "",
            "signal_tone": str(sig.tone) if sig is not None else "neutral",
            "signal_detail": str(sig.detail) if sig is not None else "",
            "native_total": native_total,
            "native_baseline": native_baseline,
            "native_latest": native_latest,
            "fx_change": fx_change,
            "status": str(r.status) if "status" in r.index else "open",
            "shares_held": float(r.shares_held) if "shares_held" in r.index else 0.0,
            "total_invested": float(r.total_invested) if "total_invested" in r.index else 0.0,
            "total_received": float(r.total_received) if "total_received" in r.index else 0.0,
            "realized_pnl": float(r.realized_pnl) if "realized_pnl" in r.index else 0.0,
            "unrealized_pnl": float(r.unrealized_pnl) if "unrealized_pnl" in r.index else 0.0,
            "post_exit": _safe(r.post_exit_pct) if "post_exit_pct" in r.index else None,
            "transactions": list(r.transactions) if "transactions" in r.index else [],
            "dates": [d.strftime("%Y-%m-%d") for d in s_weekly.index],
            "prices": [round(float(p), 4) for p in s_weekly.tolist()],
        }
        # T1: precompute the modal chart polyline in fixed-viewBox coordinates.
        # Rebased values are (p / baseline - 1) * 100 — the same formula the
        # legacy JS used at render time. Doing it here saves ~150-300 ms on
        # first modal-open and makes the chart resize-free (viewBox handles it).
        _baseline = float(r.baseline)
        if _baseline:
            _rebased = [(float(p) / _baseline - 1) * 100 for p in s_weekly.tolist()]
            payload[tkr]["chart"] = _modal_polyline_d(_rebased)
        if quant_metrics is not None and tkr in quant_metrics.index:
            q = quant_metrics.loc[tkr]
            payload[tkr]["quant"] = {
                "sma200_dist_pct": _safe(q.sma200_dist_pct),
                "atr14_gbp": _safe(q.atr14_gbp),
                "atr14_pct": _safe(q.atr14_pct),
                "rsi14": _safe(q.rsi14),
                "range52w_pct": _safe(q.range52w_pct),
                "vol_ratio": _safe(q.vol_ratio),
            }
        # Per-ticker recent news (top 5). Stored JSON-encoded in the cache;
        # decode once here, surface as a clean list in the payload.
        if ticker_news is not None and tkr in ticker_news.index:
            raw_json = ticker_news.loc[tkr, "items_json"]
            try:
                items = json.loads(raw_json) if isinstance(raw_json, str) and raw_json else []
            except (TypeError, ValueError):
                items = []
            if items:
                payload[tkr]["news"] = items
    return payload


def _hero_legend_html(has_nasdaq: bool, industries=None, what_if: bool = False) -> str:
    """Hero-chart legend items. Nasdaq + Industries are optional toggle buttons
    rendered only when their data is present; basket + SPY are fixed reference
    labels (they drive the vs-SPY area, delta badge and alpha sparkline, so they
    are not toggleable). v3.4 #4: the Industries toggle reveals the top owned
    industry lines + non-owned 12m markers, with a hidden name legend group."""
    items = [
        '<div class="leg"><span class="leg-swatch basket"></span>Basket</div>',
        '<div class="leg"><span class="leg-swatch spy"></span>SPY</div>',
    ]
    if has_nasdaq:
        items.append(
            '<button type="button" class="leg leg-toggle" data-series="nasdaq" '
            'aria-pressed="false" title="Show/hide the Nasdaq-100 (QQQ) line">'
            '<span class="leg-swatch nasdaq"></span>Nasdaq</button>'
        )
    if industries:
        items.append(
            '<button type="button" class="leg leg-toggle" data-series="industries" '
            'aria-pressed="false" title="Show top industries vs the basket '
            '(owned = trajectory, non-owned = 12m marker)">'
            '<span class="leg-swatch ind"></span>Industries</button>'
        )
        chips = "".join(
            (f'<span class="leg-ind-item">'
             f'<span class="leg-swatch" style="background:{_esc(str(e.get("color", "")))}"></span>'
             f'{_esc(str(e.get("name", "")))}'
             f'{" &#9671; 12m" if e.get("kind") == "outlook" else ""}</span>')
            for e in industries)
        items.append(f'<span class="hero-ind-legend" hidden>{chips}</span>')
    if what_if:
        items.append(
            '<button type="button" class="leg leg-toggle leg-wi" data-series="whatif" '
            'aria-pressed="false" title="Equal-weight line of your selected '
            'watchlist names (3M/1M only)">'
            '<span class="leg-swatch whatif"></span>What if</button>')
        items.append(
            '<button type="button" class="leg leg-toggle leg-wi" data-series="blended" '
            'aria-pressed="false" title="Existing basket blended with your '
            'selection (3M/1M only)">'
            '<span class="leg-swatch blended"></span>Blended</button>')
    items.append('<div class="leg"><span class="leg-swatch fx"></span>GBP/USD</div>')
    return "\n        ".join(items)


# === v3.7 AI build-out: is the AI infrastructure spend self-funded, and how much of the basket rides on it ===
# Cohort statements (capex, operating cash flow, debt) come from yfinance and are
# upserted into a committed history file, because yfinance only exposes 5-7
# quarters. The basket side reuses the page's own per-holding payload (industry,
# returns, contribution) -- no extra fetch. Equal-weight, returns-only; the $ figures
# are public company financials, never the author's money.
AI_COHORT = ("MSFT", "GOOGL", "AMZN", "META", "ORCL", "CRWV")   # biggest AI capex spenders + leading neocloud
AI_EXTRA_SPENDERS = ("GOOG", "NBIS")          # other share class / smaller neocloud, counted as spenders when held
AI_GROUPS = (                                 # first match wins; "spend" matches by ticker, the rest by industry
    {"key": "spend", "label": "Spenders", "why": "the AI spenders above: they buy the build-out", "industries": ()},
    {"key": "chips", "label": "Chips", "why": "Semiconductors, semiconductor equipment",
     "industries": ("Semiconductors", "Semiconductor Equipment & Materials")},
    {"key": "hw", "label": "Data-centre hardware",
     "why": "Computer hardware, communication equipment, electronic components",
     "industries": ("Computer Hardware", "Communication Equipment", "Electronic Components")},
    {"key": "power", "label": "Power & sites",
     "why": "Independent power, electrical equipment, industrial machinery, data-centre REITs",
     "industries": ("Utilities - Independent Power Producers", "Electrical Equipment & Parts",
                    "Specialty Industrial Machinery", "REIT - Specialty")},
)
AI_EXCLUDE = {"QBTS": "quantum computing", "EOSE": "grid-scale batteries", "IRM": "mostly records storage"}
AI_QUARTERS_SHOWN = 8          # trend length cap (history grows past yfinance's 5-7 quarters over time)
AI_MIN_COMPANIES = 3           # fewer companies with 4+ quarters -> honest empty state
AI_CAPEX_HISTORY = ROOT / "data" / "ai_capex_history.parquet"
AI_HISTORY_COLS = ["ticker", "quarter_end", "capex", "ocf", "debt"]
_AI_NUM_WORDS = {3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight"}


def _ai_empty_history() -> pd.DataFrame:
    return pd.DataFrame(columns=AI_HISTORY_COLS)


def fetch_ai_capex_statements(tickers=AI_COHORT) -> pd.DataFrame:
    """Quarterly capex (as positive spend), operating cash flow and total debt per
    cohort company, in $. A failing ticker is skipped with an ASCII warning."""
    rows = []
    for t in tickers:
        try:
            tk = yf.Ticker(t)
            cf, bs = tk.quarterly_cashflow, tk.quarterly_balance_sheet
            if cf is None or "Capital Expenditure" not in cf.index or "Operating Cash Flow" not in cf.index:
                raise KeyError("capex / operating cash flow not reported")
            cap, ocf = cf.loc["Capital Expenditure"], cf.loc["Operating Cash Flow"]
            debt = bs.loc["Total Debt"] if (bs is not None and "Total Debt" in bs.index) else pd.Series(dtype=float)
            for qe in cf.columns:
                c, o = cap.get(qe), ocf.get(qe)
                if c is None or o is None or pd.isna(c) or pd.isna(o):
                    continue
                d = debt.get(qe) if len(debt) else None
                rows.append({"ticker": t, "quarter_end": pd.Timestamp(qe).normalize(),
                             "capex": abs(float(c)), "ocf": float(o),
                             "debt": float(d) if d is not None and not pd.isna(d) else float("nan")})
        except Exception as e:
            msg = f"WARN AI capex: {t} skipped ({type(e).__name__}: {e})"
            print(msg.encode("ascii", "replace").decode("ascii"), file=sys.stderr)
    return pd.DataFrame(rows, columns=AI_HISTORY_COLS) if rows else _ai_empty_history()


def merge_ai_capex_history(history, fresh) -> pd.DataFrame:
    """Upsert fresh statements into the stored history; a restated quarter wins."""
    parts = [df[AI_HISTORY_COLS] for df in (history, fresh) if df is not None and not df.empty]
    if not parts:
        return _ai_empty_history()
    m = pd.concat(parts, ignore_index=True)
    m["quarter_end"] = pd.to_datetime(m["quarter_end"])
    m = m.drop_duplicates(subset=["ticker", "quarter_end"], keep="last")
    return m.sort_values(["ticker", "quarter_end"]).reset_index(drop=True)


def load_ai_capex_history(path=None) -> pd.DataFrame:
    p = Path(path) if path else AI_CAPEX_HISTORY
    if not p.exists():
        return _ai_empty_history()
    try:
        df = pd.read_parquet(p)
        if any(c not in df.columns for c in AI_HISTORY_COLS):
            return _ai_empty_history()
        df["quarter_end"] = pd.to_datetime(df["quarter_end"])
        return df[AI_HISTORY_COLS].reset_index(drop=True)
    except Exception as e:
        print(f"WARN couldn't read AI capex history: {e}", file=sys.stderr)
        return _ai_empty_history()


def save_ai_capex_history(df: pd.DataFrame, path=None) -> None:
    p = Path(path) if path else AI_CAPEX_HISTORY
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        df[AI_HISTORY_COLS].to_parquet(p, index=False)
    except Exception as e:
        print(f"WARN couldn't write AI capex history: {e}", file=sys.stderr)


def _ai_qlabel(ts) -> str:
    ts = pd.Timestamp(ts)
    return f"Q{(ts.month - 1) // 3 + 1} '{ts.strftime('%y')}"


def compute_ai_cohort(history, n_quarters: int = AI_QUARTERS_SHOWN,
                      min_companies: int = AI_MIN_COMPANIES, cohort=AI_COHORT):
    """Pure. Aggregate the cohort by each company's k-th latest reported quarter
    (fiscal calendars differ, e.g. Oracle's quarter ends a month earlier). Only
    companies with 4+ quarters (needed for trailing-year figures) are counted;
    a total that would need a missing value is None rather than a partial sum."""
    if history is None or len(history) == 0:
        return None
    h = history.copy()
    h["quarter_end"] = pd.to_datetime(h["quarter_end"])
    per = {}
    for t in cohort:
        rows = h[(h["ticker"] == t) & h["capex"].notna() & h["ocf"].notna()]
        rows = rows.sort_values("quarter_end", ascending=False).reset_index(drop=True)
        if len(rows) >= 4:
            per[t] = rows
    if len(per) < min_companies:
        return None
    n = min(n_quarters, min(len(r) for r in per.values()))

    def bn(v):
        return round(float(v) / 1e9, 1)

    quarters = []
    for k in range(n - 1, -1, -1):                       # oldest -> newest
        cap = sum(float(r["capex"].iloc[k]) for r in per.values())
        ocf = sum(float(r["ocf"].iloc[k]) for r in per.values())
        debts = [r["debt"].iloc[k] for r in per.values()]
        ends = [r["quarter_end"].iloc[k] for r in per.values()]
        labels = [_ai_qlabel(e) for e in ends]
        newest = _ai_qlabel(max(ends))
        label = max(set(labels), key=lambda lb: (labels.count(lb), lb == newest))
        quarters.append({
            "label": label, "end": max(ends).strftime("%Y-%m-%d"),
            "capex": bn(cap), "ocf": bn(ocf),
            "ratio": round(cap / ocf * 100) if ocf > 0 else None,
            "debt": None if any(pd.isna(d) for d in debts) else bn(sum(float(d) for d in debts)),
        })
    companies = []
    for t, r in per.items():
        c4, o4 = float(r["capex"].iloc[:4].sum()), float(r["ocf"].iloc[:4].sum())
        d0 = r["debt"].iloc[0]
        d1 = r["debt"].iloc[4] if len(r) > 4 else float("nan")
        companies.append({"ticker": t, "capex_ttm": bn(c4),
                          "ratio_ttm": round(c4 / o4 * 100) if o4 > 0 else None,
                          "debt": None if pd.isna(d0) else bn(d0),
                          "debt_1y": None if pd.isna(d1) else bn(d1)})
    companies.sort(key=lambda c: -(c["ratio_ttm"] if c["ratio_ttm"] is not None else -1e9))
    cap_t = sum(float(r["capex"].iloc[:4].sum()) for r in per.values())
    ocf_t = sum(float(r["ocf"].iloc[:4].sum()) for r in per.values())
    d_now = [c["debt"] for c in companies]
    d_1y = [c["debt_1y"] for c in companies]
    totals = {"capex_ttm": bn(cap_t), "ocf_ttm": bn(ocf_t),
              "ratio_ttm": round(cap_t / ocf_t * 100) if ocf_t > 0 else None,
              "debt": None if any(v is None for v in d_now) else round(sum(d_now), 1),
              "debt_1y": None if any(v is None for v in d_1y) else round(sum(d_1y), 1)}
    return {"quarters": quarters, "companies": companies, "totals": totals,
            "n_companies": len(per), "missing": [t for t in cohort if t not in per],
            "asof": max(r["quarter_end"].iloc[0] for r in per.values()).strftime("%Y-%m-%d")}


def classify_ai_exposure(data: dict) -> dict:
    """Pure. Which OPEN holdings ride the AI build-out, by the page's own industry
    labels (spenders by ticker), and what share of the open positions' combined
    return they account for. The share is None whenever the sign would make a
    percentage meaningless (open total <= 0, or the AI part outside 0-100%)."""
    data = data or {}
    spenders = set(AI_COHORT) | set(AI_EXTRA_SPENDERS)
    open_t = [t for t, d in data.items() if isinstance(d, dict) and d.get("status") == "open"]
    members = {g["key"]: [] for g in AI_GROUPS}
    excluded = []
    for t in open_t:
        if t in AI_EXCLUDE:
            excluded.append((t, AI_EXCLUDE[t]))
            continue
        if t in spenders:
            members["spend"].append(t)
            continue
        ind = str(data[t].get("industry") or "").strip()
        for g in AI_GROUPS[1:]:
            if ind in g["industries"]:
                members[g["key"]].append(t)
                break

    def num(v):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if f == f else None

    def tot(t):
        return num(data[t].get("total")) or 0.0

    def con(t):
        return num(data[t].get("contribution")) or 0.0

    def mean_m1(ts):
        vals = [v for v in (num(data[t].get("m1")) for t in ts) if v is not None]
        return sum(vals) / len(vals) if vals else None

    ai = [t for g in AI_GROUPS for t in members[g["key"]]]
    rest = [t for t in open_t if t not in ai]
    c_ai, c_rest = sum(con(t) for t in ai), sum(con(t) for t in rest)
    c_open = c_ai + c_rest
    share = c_ai / c_open * 100 if c_open > 0 else None
    if share is not None and not (0 <= share <= 100):
        share = None
    groups = []
    for g in AI_GROUPS:
        ts = sorted(members[g["key"]], key=lambda t: -tot(t))
        groups.append({"key": g["key"], "label": g["label"], "why": g["why"], "tickers": ts, "n": len(ts),
                       "avg_total": (sum(tot(t) for t in ts) / len(ts)) if ts else None,
                       "contrib_share": (sum(con(t) for t in ts) / c_open * 100) if (ts and c_open > 0) else None})
    return {"groups": groups, "ai_tickers": ai, "n_ai": len(ai), "n_open": len(open_t),
            "share_positions": (len(ai) / len(open_t) * 100) if open_t else 0.0,
            "contrib_ai": c_ai, "contrib_rest": c_rest, "contrib_share": share,
            "m1_ai": mean_m1(ai), "m1_rest": mean_m1(rest),
            "excluded": sorted(excluded),
            "returns": {t: tot(t) for t in ai},
            "names": {t: str(data[t].get("name") or t) for t in ai},
            "industries": {t: str(data[t].get("industry") or "") for t in ai}}


def _ai_pct(v) -> str:
    if v is None:
        return "n/a"
    s = f"{v:+.0f}%" if abs(v) >= 100 else f"{v:+.1f}%"
    return s.replace("-", "&minus;")


def _ai_pts(v) -> str:
    return f"{v:+.1f}".replace("-", "&minus;")


def _ai_exposure_sentence(e: dict) -> str:
    if not e["n_open"]:
        return "There are no open positions to compare."
    s = (f'<b>{e["n_ai"]} of your {e["n_open"]} open names</b> ({e["share_positions"]:.0f}%) '
         f'ride the AI build-out')
    if e["contrib_share"] is not None:
        return s + (f', and they account for <b>{e["contrib_share"]:.0f}%</b> of your open '
                    f'positions&rsquo; combined return.')
    return s + (f' &mdash; they added {_ai_pts(e["contrib_ai"])} pts of return, '
                f'your other names {_ai_pts(e["contrib_rest"])} pts.')


def _ai_chart_svg(quarters: list) -> str:
    W, H, pb, pt = 380, 210, 28, 22
    top = max(max(q["capex"], q["ocf"]) for q in quarters) * 1.12 or 1.0

    def y(v):
        return H - pb - (v / top) * (H - pb - pt)

    step = 200 if top > 600 else 100 if top > 200 else 50 if top > 80 else 10
    out = [f'<svg class="aib-chart" id="aib-chart" viewBox="0 0 {W} {H}" role="img" '
           f'aria-label="Quarterly capex versus operating cash flow for the AI-spender cohort">']
    v = 0
    while v <= top:
        out.append(f'<line class="g" x1="34" x2="{W}" y1="{y(v):.1f}" y2="{y(v):.1f}"/>'
                   f'<text class="ax" x="30" y="{y(v) + 4:.1f}" text-anchor="end">{v}</text>')
        v += step
    gw = (W - 40) / len(quarters)
    for i, q in enumerate(quarters):
        x0, bw = 40 + i * gw + gw * 0.16, gw * 0.32
        over = q["ratio"] is not None and q["ratio"] > 100
        out.append(f'<rect class="c" x="{x0:.1f}" y="{y(q["capex"]):.1f}" width="{bw:.1f}" '
                   f'height="{y(0) - y(q["capex"]):.1f}" rx="2"/>')
        out.append(f'<rect class="o" x="{x0 + bw + 3:.1f}" y="{y(q["ocf"]):.1f}" width="{bw:.1f}" '
                   f'height="{y(0) - y(q["ocf"]):.1f}" rx="2"/>')
        out.append(f'<text class="ql" x="{x0 + bw:.1f}" y="{H - 9}" text-anchor="middle">{_esc(q["label"])}</text>')
        if q["ratio"] is not None:
            out.append(f'<text class="rl{" over" if over else ""}" x="{x0 + bw:.1f}" '
                       f'y="{min(y(q["capex"]), y(q["ocf"])) - 6:.1f}" text-anchor="middle">{q["ratio"]}%</text>')
        tip = [q["label"], f'Capex ${q["capex"]:.1f}bn', f'Cash flow ${q["ocf"]:.1f}bn']
        if q["ratio"] is not None:
            tip.append(f'{q["ratio"]}% of cash flow')
        if q["debt"] is not None:
            tip.append(f'Debt ${q["debt"]:.0f}bn')
        cx = min(82, max(18, (40 + (i + 0.5) * gw) / W * 100))
        out.append(f'<rect class="aib-hit" x="{40 + i * gw:.1f}" y="0" width="{gw:.1f}" height="{H}" '
                   f'data-x="{cx:.0f}" data-tip="{_esc("|".join(tip))}"><title>{_esc(" - ".join(tip))}</title></rect>')
    out.append("</svg>")
    return "".join(out)


def render_ai_buildout(cohort, exposure) -> str:
    """Pure HTML for the AI build-out module (escaped). Chips and held cohort rows
    use the page's generic `.ticker-clickable[data-ticker]` modal handler."""
    e = exposure or classify_ai_exposure({})
    head = ('<div class="aib-head"><h3>AI build-out</h3><span class="aib-sub">who&rsquo;s spending '
            '&middot; how it&rsquo;s funded &middot; your exposure</span></div>')
    if cohort is None:
        body = ('<p class="aib-empty">Spending data for the AI cohort arrives after the next live build '
                '(pulled from company filings and kept in a history file). ')
        if e["n_open"]:
            body += _ai_exposure_sentence(e)
        return f'<section class="aib-section">{head}{body}</p></section>'

    q, t = cohort["quarters"], cohort["totals"]
    last, first = q[-1], q[0]
    over = last["ratio"] is not None and last["ratio"] > 100
    mult = (t["debt"] / t["debt_1y"]) if (t["debt"] and t["debt_1y"]) else None
    word = _AI_NUM_WORDS.get(cohort["n_companies"], str(cohort["n_companies"]))

    def ratio_txt(r):
        return "n/a" if r is None else f"{r}%"

    # --- tiles ---
    spark = "".join(
        f'<i class="{"over" if (d["ratio"] or 0) > 100 else ""}" '
        f'style="height:{max(3, round((d["ratio"] or 0) / 130 * 22))}px"></i>' for d in q)
    pill = '<span class="aib-pill">debt-funded</span>' if over else ''
    sub1 = f'{ratio_txt(first["ratio"])} in {_esc(first["label"])}'
    if mult:
        sub1 += f' &middot; debt {mult:.1f}&times; to ${t["debt"]:.0f}bn'
    tile1 = (f'<button type="button" class="aib-tile" aria-expanded="false" aria-controls="aib-detail">'
             f'<span class="aib-lbl">AI capex vs cash flow{pill}</span>'
             f'<span class="aib-val"><span class="{"aib-warn" if over else ""}">{ratio_txt(last["ratio"])}</span>'
             f'<small>in {_esc(last["label"])}</small></span>'
             f'<span class="aib-spark" aria-hidden="true">{spark}</span><span class="aib-tsub">{sub1}</span></button>')
    if e["contrib_share"] is not None:
        sub2 = f'{e["contrib_share"]:.0f}% of your open positions&rsquo; combined return'
    elif e["n_open"]:
        sub2 = f'{_ai_pts(e["contrib_ai"])} pts of return vs {_ai_pts(e["contrib_rest"])} pts for the rest'
    else:
        sub2 = "no open positions"
    tile2 = (f'<button type="button" class="aib-tile" aria-expanded="false" aria-controls="aib-detail">'
             f'<span class="aib-lbl">Your AI-cycle exposure</span>'
             f'<span class="aib-val">{e["n_ai"]}<small>of {e["n_open"]} names</small></span>'
             f'<span class="aib-tsub">{sub2}</span></button>')
    m1a, m1r = e["m1_ai"], e["m1_rest"]
    cls3 = "" if m1a is None else ("aib-pos" if m1a >= 0 else "aib-neg")
    tile3 = (f'<button type="button" class="aib-tile" aria-expanded="false" aria-controls="aib-detail">'
             f'<span class="aib-lbl">AI names &middot; past month</span>'
             f'<span class="aib-val"><span class="{cls3}">{_ai_pct(m1a)}</span><small>equal-weight</small></span>'
             f'<span class="aib-tsub">vs {_ai_pct(m1r)} for your other names</span></button>')

    # --- detail ---
    if over:
        headline = (f'The {word} biggest AI spenders now invest <em>more cash than their businesses make</em>'
                    + (' &mdash; and borrow the difference.' if mult and mult > 1 else '.'))
    else:
        headline = (f'The {word} biggest AI spenders now put <em>{ratio_txt(last["ratio"])} of their operating '
                    f'cash flow</em> into capex.')
    dsub = (f'Capex was {ratio_txt(last["ratio"])} of operating cash flow in {_esc(last["label"])} '
            f'({ratio_txt(t["ratio_ttm"])} over the past four quarters), versus {ratio_txt(first["ratio"])} '
            f'in {_esc(first["label"])}.')
    if t["debt"] is not None and t["debt_1y"] is not None:
        dsub += f' Combined debt went from ${t["debt_1y"]:.0f}bn to ${t["debt"]:.0f}bn in a year.'
    if cohort["missing"]:
        dsub += (f' {cohort["n_companies"]} of {len(AI_COHORT)} companies have enough reported quarters '
                 f'(missing: {_esc(", ".join(cohort["missing"]))}).')

    held = set(e["ai_tickers"])
    rows = []
    for c in cohort["companies"]:
        ch = (c["debt"] / c["debt_1y"] - 1) if (c["debt"] is not None and c["debt_1y"]) else None
        ch_cls = "" if ch is None else ("aib-neg" if ch > 0.5 else "aib-pos" if ch < 0 else "")
        ch_txt = "&ndash;" if ch is None else f"{ch * 100:+.0f}%".replace("-", "&minus;")
        tk = _esc(c["ticker"])
        tr = (f'<tr class="aib-held ticker-clickable" data-ticker="{tk}" title="Open {tk} detail">'
              if c["ticker"] in held else '<tr>')
        you = '<span class="aib-you">you hold</span>' if c["ticker"] in held else ''
        rows.append(f'{tr}<td class="aib-tk">{tk}{you}</td><td>${c["capex_ttm"]:.0f}bn</td>'
                    f'<td class="{"aib-warn" if (c["ratio_ttm"] or 0) > 100 else ""}">{ratio_txt(c["ratio_ttm"])}</td>'
                    f'<td>{"&ndash;" if c["debt"] is None else "$" + format(c["debt"], ".0f") + "bn"}</td>'
                    f'<td class="{ch_cls}">{ch_txt}</td></tr>')
    tot_ch = "&ndash;" if not mult else f"{(mult - 1) * 100:+.0f}%".replace("-", "&minus;")
    rows.append(f'<tr class="aib-tot"><td>All {word}</td><td>${t["capex_ttm"]:.0f}bn</td>'
                f'<td class="{"aib-warn" if (t["ratio_ttm"] or 0) > 100 else ""}">{ratio_txt(t["ratio_ttm"])}</td>'
                f'<td>{"&ndash;" if t["debt"] is None else "$" + format(t["debt"], ".0f") + "bn"}</td>'
                f'<td class="{"aib-neg" if mult and mult > 1.5 else ""}">{tot_ch}</td></tr>')
    table = ('<table><thead><tr><th>Company</th><th>Capex</th><th>vs cash</th><th>Debt</th><th>1y</th></tr></thead>'
             f'<tbody id="aib-cohort">{"".join(rows)}</tbody></table>')

    groups = []
    for g in e["groups"]:
        if not g["n"]:
            continue
        chips = "".join(
            f'<button type="button" class="aib-chip ticker-clickable{" sp" if g["key"] == "spend" else ""}" '
            f'data-ticker="{_esc(tk)}" title="{_esc(e["names"].get(tk, tk))} &middot; {_esc(e["industries"].get(tk, ""))}">'
            f'{_esc(tk)} <span class="{"aib-pos" if e["returns"].get(tk, 0) >= 0 else "aib-neg"}">'
            f'{_ai_pct(e["returns"].get(tk, 0))}</span></button>' for tk in g["tickers"])
        share = f' &middot; {g["contrib_share"]:.0f}% of open return' if g["contrib_share"] is not None else ''
        avg = g["avg_total"] or 0.0
        groups.append(f'<div class="aib-group"><div class="aib-g-head"><span class="aib-g-name">{_esc(g["label"])} '
                      f'&middot; {g["n"]}</span><span class="aib-g-stat">avg <span class="{"aib-pos" if avg >= 0 else "aib-neg"}">'
                      f'{_ai_pct(avg)}</span>{share}</span></div><p class="aib-g-why">{_esc(g["why"])}</p>'
                      f'<div class="aib-chips">{chips}</div></div>')
    excl = ""
    if e["excluded"]:
        excl = ('<p class="aib-excl">Not counted, though their industry matches: '
                + ", ".join(f'{_esc(tk)} ({_esc(why)})' for tk, why in e["excluded"]) + '.</p>')
    asof_txt = pd.Timestamp(cohort["asof"]).strftime("%d %b %Y")
    fine = (f'Company statements to {_esc(asof_txt)}: quarterly, so the cohort figures move after '
            'earnings, not daily. Source: company filings via Yahoo Finance; quarters aligned by each '
            "company&rsquo;s latest report (fiscal calendars differ). Your names and returns come from this page; "
            'AI-cycle membership follows its industry labels. Not investment advice.')

    detail = (f'<div class="aib-detail" id="aib-detail" hidden>'
              f'<button type="button" class="aib-close" id="aib-close" aria-label="Close detail">&times;</button>'
              f'<p class="aib-headline">{headline}</p><p class="aib-dsub">{dsub}</p>'
              f'<div class="aib-grid"><div class="aib-card"><h4>Capex vs operating cash flow &middot; per quarter, $bn</h4>'
              f'<div class="aib-chartwrap">{_ai_chart_svg(q)}<div class="aib-tip" id="aib-tip" hidden></div></div>'
              f'<div class="aib-legend"><span><i class="c"></i>Capex</span><span><i class="o"></i>Operating cash flow</span>'
              f'<span class="aib-hint">hover or tap a quarter</span></div></div>'
              f'<div class="aib-card"><h4>The {word} spenders &middot; trailing four quarters</h4>'
              f'<div class="aib-tbl">{table}</div></div></div>'
              f'<div class="aib-card aib-you-card"><h4>Your AI-cycle names</h4><p class="aib-you-sum">'
              f'{_ai_exposure_sentence(e)} Suppliers&rsquo; sales <em>are</em> the spenders&rsquo; capex, so a '
              f'pullback would reach them first.</p><div class="aib-groups" id="aib-groups">{"".join(groups)}</div>{excl}</div>'
              f'<p class="aib-fine">{fine}</p></div>')
    return (f'<section class="aib-section">{head}<div class="aib-tiles">{tile1}{tile2}{tile3}</div>'
            f'{detail}</section>')


# === v3.6 What-if: hindsight overlay of selected non-owned names ============
WHATIF_POOL_MAX = 60    # payload cap; newest-flagged history names dropped first
WHATIF_KEEP_DAYS = 90   # how long an unflagged name stays plottable


def build_what_if_pool(watchlist_df, signal_history, owned,
                       today, keep_days=WHATIF_KEEP_DAYS, cap=WHATIF_POOL_MAX):
    """Selection pool: current combined watchlist (order kept) then names seen
    in signal history within keep_days (newest last-flag first). Non-owned only.
    Returns [{ticker, flagged_now, last_flagged, sources}]. Pure, never raises."""
    owned = owned or set()
    rows, seen = [], set()
    hist_info = {}
    if signal_history is not None and len(signal_history) > 0:
        h = signal_history.copy()
        h["date"] = pd.to_datetime(h["date"])
        cutoff = pd.Timestamp(today) - pd.Timedelta(days=keep_days)
        h = h[h["date"] >= cutoff]
        for tkr, g in h.groupby("ticker"):
            hist_info[str(tkr)] = {
                "last": g["date"].max(),
                "sources": sorted(set(str(s) for s in g["source"])),
            }
    if watchlist_df is not None and len(watchlist_df) > 0:
        for tkr in watchlist_df["ticker"].astype(str):
            if tkr in owned or tkr in seen:
                continue
            seen.add(tkr)
            info = hist_info.get(tkr, {})
            rows.append({"ticker": tkr, "flagged_now": True,
                         "last_flagged": (info.get("last").strftime("%Y-%m-%d")
                                          if info.get("last") is not None else ""),
                         "sources": info.get("sources", [])})
    extras = sorted((t for t in hist_info if t not in seen and t not in owned),
                    key=lambda t: hist_info[t]["last"], reverse=True)
    for tkr in extras:
        rows.append({"ticker": tkr, "flagged_now": False,
                     "last_flagged": hist_info[tkr]["last"].strftime("%Y-%m-%d"),
                     "sources": hist_info[tkr]["sources"]})
    return rows[:cap]


def build_what_if_payload(pool, prices, short_dates, n_open, name_lookup=None):
    """Per pool name: cumulative-return-% series over short_dates from the
    GBP-converted daily prices frame. Requires a price at the first date and
    >=80 percent coverage; small gaps ffilled. Pure, never raises."""
    name_lookup = name_lookup or {}
    out = {"dates": list(short_dates or []), "n_open": int(n_open or 0), "names": {}}
    if not pool or prices is None or len(prices) == 0 or not short_dates:
        return out
    idx = pd.to_datetime(short_dates)
    for p in pool:
        tkr = p["ticker"]
        if tkr not in prices.columns:
            continue
        s = prices[tkr].reindex(idx)
        if s.notna().sum() < int(0.8 * len(idx)) or pd.isna(s.iloc[0]):
            continue
        s = s.ffill()
        base = float(s.iloc[0])
        if base <= 0:
            continue
        cum = [round((float(v) / base - 1.0) * 100.0, 4) for v in s]
        out["names"][tkr] = {
            "name": str(name_lookup.get(tkr, tkr)),
            "cum": cum,
            "flagged_now": bool(p.get("flagged_now")),
            "last_flagged": p.get("last_flagged", ""),
            "sources": list(p.get("sources", [])),
        }
    return out


SHORT_TERM_DAYS = 95   # daily slice horizon for the 1M/3M hero view (v3.4 #3)


def rebase_cumulative_returns(values, start_idx=0):
    """Rebase cumulative-return-% values so values[start_idx] becomes 0, using
    the growth-factor formula (returns compound, so this is NOT subtraction).
    Pure; safe on empty/short lists."""
    if not values or start_idx >= len(values):
        return list(values or [])
    base = 1.0 + float(values[start_idx]) / 100.0
    if base == 0:
        return [0.0 for _ in values]
    return [round(((1.0 + float(v) / 100.0) / base - 1.0) * 100.0, 4) for v in values]


def build_portfolio_payload(basket: pd.Series, bench: pd.Series,
                            first_purchase: pd.Timestamp,
                            fx: pd.DataFrame | None = None,
                            nasdaq: pd.Series | None = None) -> dict:
    # Resample to weekly to keep JSON small (~3KB vs ~25KB daily)
    def _weekly(s):
        if s.empty:
            return [], []
        w = s.resample("W-FRI").last().ffill().dropna()
        return [d.strftime("%Y-%m-%d") for d in w.index], [round(float(v), 4) for v in w.tolist()]

    # v3.4 #3: compact DAILY slice (last SHORT_TERM_DAYS) of basket + SPY for the
    # 1M/3M short-term view. Rebasing to the window start happens client-side.
    def _short_daily(bk, sp):
        if bk is None or sp is None or bk.empty or sp.empty:
            return {"dates": [], "basket": [], "spy": []}
        idx = bk.index.intersection(sp.index)
        if len(idx) == 0:
            return {"dates": [], "basket": [], "spy": []}
        cutoff = idx.max() - pd.Timedelta(days=SHORT_TERM_DAYS)
        idx = idx[idx >= cutoff]
        return {
            "dates": [d.strftime("%Y-%m-%d") for d in idx],
            "basket": [round(float(v), 4) for v in bk.reindex(idx).tolist()],
            "spy": [round(float(v), 4) for v in sp.reindex(idx).tolist()],
        }

    b_dates, b_values = _weekly(basket)
    s_dates, s_values = _weekly(bench)
    n_dates, n_values = (_weekly(nasdaq)
                         if nasdaq is not None and not nasdaq.empty else ([], []))
    # FX overlay: yfinance gives USDGBP=X (pounds per dollar, typical ~0.78).
    # Invert to GBP/USD (dollars per pound, typical ~1.28) so the bar chart
    # reads naturally: up bar = stronger GBP, down bar = weaker GBP.
    fx_dates: list[str] = []
    fx_values: list[float] = []
    if fx is not None and not fx.empty and "USDGBP=X" in fx.columns:
        fxs = fx["USDGBP=X"].dropna()
        if not fxs.empty:
            fxs = 1.0 / fxs   # invert to GBP/USD
            fx_dates, fx_values = _weekly(fxs)
    return {
        "first_purchase": first_purchase.strftime("%Y-%m-%d"),
        "basket": {"dates": b_dates, "values": b_values},
        "spy":    {"dates": s_dates, "values": s_values},
        "nasdaq": {"dates": n_dates, "values": n_values},
        "fx":     {"dates": fx_dates, "values": fx_values, "pair": "GBP/USD"},
        "short":  _short_daily(basket, bench),
    }


def build_aux_payload(returns: pd.DataFrame, prices: pd.DataFrame,
                      meta: pd.DataFrame, universe_outlook: pd.DataFrame | None,
                      diversification_data: dict | None,
                      basket_first_date: pd.Timestamp | None = None,
                      log_tickers: "set[str] | None" = None) -> dict:
    """T11/T12/T14/T15: pre-shape per-modal data so the JS click handlers can
    look up "what to show in the drill-down modal" by O(1) lookup.

    Returns four top-level keys:
      - industries:    dict[industry_label] -> [{ticker, name, return_12mo, cap_tier}, ...]
      - sectors:       dict[sector_label]   -> [{ticker, name, weight, total_pct, contribution_pp}, ...]
      - pairs:         [{a, b, corr}, ...] (sorted by abs(corr) desc)
      - weekly_movers: dict[date_str]       -> {up: [...], down: [...]}
    """
    out: dict = {"industries": {}, "sectors": {}, "universe_sectors": {},
                 "pairs": [], "weekly_movers": {}}

    # T11: every universe ticker grouped by industry (so a click on the
    # industry-outlook card opens "all tickers in this industry").
    # Schema note: universe_outlook uses `ret_12m` (not return_12m_pct), and
    # the ticker name lives in `meta` (joined by ticker index), not in the
    # universe frame itself.
    if universe_outlook is not None and not universe_outlook.empty:
        # v2.6 #3: match the industry-outlook card's count exactly — it excludes
        # held names (log.xlsx) and skips tickers without a 12-mo return, so the
        # "see all" modal must too (otherwise the card says 4 but lists 7).
        _skip = log_tickers or set()
        for tkr, row in universe_outlook.iterrows():
            if tkr in _skip:
                continue
            ind = str(row.get("industry") or "").strip()
            if not ind:
                continue
            r12 = row.get("ret_12m")
            if r12 is None or pd.isna(r12):
                continue
            tier = row.get("cap_tier")
            name = (str(meta.loc[tkr, "name"]).strip()
                    if (tkr in meta.index and pd.notna(meta.loc[tkr, "name"]))
                    else str(tkr))
            entry = {
                "ticker": str(tkr),
                "name": name or str(tkr),
                "return_12mo": (float(r12) if pd.notna(r12) else None),
                "cap_tier": (str(tier) if pd.notna(tier) and tier else ""),
            }
            out["industries"].setdefault(ind, []).append(entry)
            # v3.9: same entries grouped by sector for the Sector outlook cards.
            sec = str(row.get("sector") or "").strip()
            if sec:
                out["universe_sectors"].setdefault(sec, []).append(entry)
        for sec in out["universe_sectors"]:
            out["universe_sectors"][sec].sort(
                key=lambda e: (e["return_12mo"] is None, -(e["return_12mo"] or 0)))
        # Sort each industry by 12mo return descending (best at top).
        for ind in out["industries"]:
            out["industries"][ind].sort(
                key=lambda e: (e["return_12mo"] is None, -(e["return_12mo"] or 0)),
            )

    # T12: open positions grouped by INDUSTRY (matching the attribution row key
    # logic in build_industry_attribution: industry first, sector fallback,
    # "Other" if neither). The dict key here is named "sectors" in the payload
    # for forward-compat with potential future sector-only views but matches
    # whatever the attribution rows use as their group label.
    if not returns.empty:
        open_pos = returns[returns.status == "open"]
        total_weight = float(open_pos["weight"].sum()) if not open_pos.empty else 0.0
        for tkr, r in open_pos.iterrows():
            if tkr in meta.index:
                key = (str(meta.loc[tkr, "industry"] or meta.loc[tkr, "sector"] or "").strip()
                       or "Other")
                name = str(meta.loc[tkr, "name"] or tkr).strip()
            else:
                key, name = "Other", str(tkr)
            wt = float(r.weight) if pd.notna(r.weight) else 0.0
            wt_pct = (wt / total_weight * 100) if total_weight > 0 else 0.0
            tot = float(r.total_pct) if pd.notna(r.total_pct) else 0.0
            contrib_pp = (wt_pct / 100.0) * tot
            out["sectors"].setdefault(key, []).append({
                "ticker": str(tkr),
                "name": name,
                "weight_pct": wt_pct,
                "total_pct": tot,
                "contribution_pp": contrib_pp,
            })
        # Sort each group by contribution descending (most-positive at top).
        for k in out["sectors"]:
            out["sectors"][k].sort(key=lambda e: -e["contribution_pp"])

    # T14: full pair-correlation list (already sorted by abs(corr) desc).
    if diversification_data and "all_pairs" in diversification_data:
        out["pairs"] = diversification_data["all_pairs"]

    # T15: per-week top-5 and bottom-5 movers across all held tickers, keyed
    # by the week-ending date (Friday). Computed from the same `prices` frame
    # used elsewhere -- already in base currency (GBP), so percentages reflect
    # what the user would actually see in P&L terms.
    # v1.8.1 B3: filter per week by each ticker's hold window. Previously a
    # closed ticker (e.g. Corvus sold Jan 2025) still appeared in mover lists
    # for every later week because prices.ffill kept its price series alive.
    # Now: for each ticker, include only weeks within [first_buy_date,
    # last_action_date] for closed, or [first_buy_date, +inf) for open.
    if not prices.empty and not returns.empty:
        held_tickers = [t for t in returns.index if t in prices.columns]
        # Per-ticker hold window. None on either end means "no bound".
        holds: dict[str, tuple[pd.Timestamp | None, pd.Timestamp | None]] = {}
        for tkr in held_tickers:
            row = returns.loc[tkr]
            fbd = pd.Timestamp(row.first_buy_date) if "first_buy_date" in row.index and pd.notna(row.first_buy_date) else None
            lad = pd.Timestamp(row.last_action_date) if "last_action_date" in row.index and pd.notna(row.last_action_date) else None
            status = str(row.status) if "status" in row.index else "open"
            holds[tkr] = (fbd, lad if status == "closed" else None)
        if held_tickers:
            sub = prices[held_tickers].copy()
            weekly = sub.resample("W-FRI").last().ffill()
            weekly_pct = weekly.pct_change() * 100
            for date_idx in weekly_pct.index:
                row = weekly_pct.loc[date_idx].dropna()
                if row.empty:
                    continue
                date_ts = pd.Timestamp(date_idx)
                # Keep only tickers held as of this week-ending date.
                def _held(t: str) -> bool:
                    fbd, lad = holds.get(t, (None, None))
                    if fbd is not None and date_ts < fbd:
                        return False
                    if lad is not None and date_ts > lad:
                        return False
                    return True
                row = row[[t for t in row.index if _held(str(t))]]
                if row.empty:
                    continue
                ordered = row.sort_values()
                top = [(t, float(v)) for (t, v) in ordered.tail(5).iloc[::-1].items() if v > 0]
                bot = [(t, float(v)) for (t, v) in ordered.head(5).items() if v < 0]
                if not top and not bot:
                    continue
                key = date_ts.strftime("%Y-%m-%d")
                out["weekly_movers"][key] = {
                    "up":   [{"ticker": t, "pct": v} for (t, v) in top],
                    "down": [{"ticker": t, "pct": v} for (t, v) in bot],
                }
    return out


# ============================ v3.3 Shockwave ============================
# Interactive market stress-test. A per-name two-factor sensitivity (market +
# tech tilt) is computed at build time and baked inline; the client applies
# shock scenarios over it. Deterministic, zero extra fetch, equal-weight,
# returns-only. See temp/shockwave-spec.md.

SHOCKWAVE_MIN_OBS   = 60
SHOCKWAVE_R2_FLOOR  = 0.20
SHOCKWAVE_PULSE_PCT = -25.0
SHOCKWAVE_LABEL_TOP = 7
SHOCKWAVE_FX_CCY    = "USD"
# A daily move beyond +/-60% is treated as a bad price row, not data: a single
# pence/pounds unit glitch on a .L ticker (2374.7 -> 24.1 -> 1915) yields a
# -99% and a +7800% day that alone dominate the OLS fit (v3.7.1, NCLP.L).
SHOCKWAVE_MAX_DAILY_MOVE = 0.60

# Narrative scenarios mapped onto the 3 factors (an approximation, not literal
# instrument betas). Negative + positive; likelihood + historical recovery.
SHOCKWAVE_PRESETS = [
    {"label": "Tech correction",   "spy": -8,  "tech": -18, "usd": 0,  "likelihood": "occasional"},
    {"label": "Risk-off bear",     "spy": -22, "tech": -8,  "usd": 6,  "likelihood": "occasional"},
    {"label": "2008-style crash",  "spy": -45, "tech": -15, "usd": 10, "likelihood": "rare"},
    {"label": "Rate shock",        "spy": -12, "tech": -22, "usd": 8,  "likelihood": "occasional"},
    {"label": "Soft-landing rally","spy": 10,  "tech": 8,   "usd": 0,  "likelihood": "common"},
    {"label": "AI breakthrough",   "spy": 8,   "tech": 30,  "usd": 0,  "likelihood": "rare"},
    {"label": "Crypto mainstream", "spy": 6,   "tech": 18,  "usd": -5, "likelihood": "rare"},
]


def compute_stress_factors(prices_native, spy, qqq, meta, returns) -> list[dict]:
    """Per open position, a 2-factor sensitivity from native daily returns
    regressed on [SPY, QQQ-SPY]. Returns b_mkt, b_tech, r2 + ccy/ret/weight/name/
    sector/low_conf. Never raises; degrades to low_conf on thin/missing data."""
    if returns is None or returns.empty or "status" not in returns.columns:
        return []
    spy_r = spy.astype(float).pct_change() if (spy is not None and len(spy)) else pd.Series(dtype=float)
    have_qqq = qqq is not None and len(qqq) > 0
    qqq_r = qqq.astype(float).pct_change() if have_qqq else None
    out: list[dict] = []
    open_idx = returns[returns["status"] == "open"].index.tolist()
    for t in open_idx:
        name = str(meta.loc[t, "name"]) if (meta is not None and t in meta.index) else t
        sector = str(meta.loc[t, "sector"]) if (meta is not None and t in meta.index) else ""
        ccy = str(meta.loc[t, "currency"]) if (meta is not None and t in meta.index) else "USD"
        ret = float(pd.to_numeric(returns.loc[t].get("total_pct"), errors="coerce"))
        weight = float(pd.to_numeric(returns.loc[t].get("weight"), errors="coerce"))
        if weight != weight:
            weight = 1.0
        rec = {"ticker": t, "name": name, "sector": sector, "ccy": ccy,
               "ret": ret, "weight": weight,
               "b_mkt": float("nan"), "b_tech": float("nan"), "r2": float("nan"),
               "low_conf": True}
        if prices_native is None or t not in prices_native.columns:
            out.append(rec); continue
        name_r = prices_native[t].astype(float).pct_change()
        cols = {"y": name_r, "spy": spy_r}
        if qqq_r is not None:
            cols["qqq"] = qqq_r
        j = pd.concat(cols, axis=1).dropna()
        j = j[j["y"].abs() <= SHOCKWAVE_MAX_DAILY_MOVE]   # drop bad price rows
        if len(j) < SHOCKWAVE_MIN_OBS:
            out.append(rec); continue
        y = j["y"].to_numpy()
        s = j["spy"].to_numpy()
        tech = (j["qqq"].to_numpy() - s) if "qqq" in j else np.zeros_like(s)
        X = np.column_stack([np.ones_like(s), s, tech])
        coef, *_ = np.linalg.lstsq(X, y, rcond=None)
        pred = X @ coef
        ss_res = float(np.sum((y - pred) ** 2))
        ss_tot = float(np.sum((y - y.mean()) ** 2))
        r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 0.0
        rec["b_mkt"] = float(coef[1])
        rec["b_tech"] = float(coef[2]) if "qqq" in j else 0.0
        rec["r2"] = r2
        rec["low_conf"] = bool(("qqq" not in j) or r2 < SHOCKWAVE_R2_FLOOR)
        out.append(rec)
    return out


def estimate_move(factors: dict, scenario: dict, base_ccy: str = "GBP") -> float:
    """Per-name move (%) for a {spy, tech, usd} scenario. nan-safe.

    Falls compound: a stock that moves 5% for each 1% of the market loses 5% of
    what is LEFT each time, so sensitivities act as powers of the index move.
    Adding them up instead put high-beta names at -90% or worse in an ordinary
    tech correction. Gains stay linear, because compounding would inflate them.
    Checked on 2022, 2025 and Aug 2024 sell-offs: fits as well or better, with a
    less extreme worst case. The dollar term is added on top; floor -100%.
    Mirrored by swParts/move in dashboard.js."""
    def _n(v):
        try:
            f = float(v)
            return f if f == f else 0.0
        except (TypeError, ValueError):
            return 0.0
    bm, bt = _n(factors.get("b_mkt")), _n(factors.get("b_tech"))
    spy, tech = _n(scenario.get("spy")), _n(scenario.get("tech"))
    ls = np.log(max(1 + spy / 100, 0.01))
    lq = np.log(max(1 + (spy + tech) / 100, 0.01))
    move = float(np.expm1(bm * ls + bt * (lq - ls))) * 100
    if move > 0:
        move = min(move, max(bm * spy + bt * tech, 0.0))
    if str(factors.get("ccy") or base_ccy) == SHOCKWAVE_FX_CCY and SHOCKWAVE_FX_CCY != base_ccy:
        move += _n(scenario.get("usd"))
    return max(move, -100.0)


def basket_weighted_move(factors_list, scenario, base_ccy: str = "GBP") -> float:
    """Weight-weighted mean of per-name moves (uniform weights -> simple mean)."""
    tot_w = 0.0
    acc = 0.0
    for f in (factors_list or []):
        try:
            w = float(f.get("weight"))
        except (TypeError, ValueError):
            w = 1.0
        if w != w or w <= 0:
            w = 1.0
        acc += w * estimate_move(f, scenario, base_ccy)
        tot_w += w
    return acc / tot_w if tot_w > 0 else float("nan")


def recovery_estimate(basket_move: float) -> "str | None":
    """Historical rule-of-thumb recovery time by basket drawdown depth (S&P
    bear-market history). None for shallow/positive moves."""
    try:
        m = float(basket_move)
    except (TypeError, ValueError):
        return None
    if m != m or m >= -6:
        return None
    if m >= -15:
        return "~1 year"
    if m >= -25:
        return "~2 years"
    if m >= -40:
        return "~4 years"
    return "~5-6 years"


# v3.9: each preset's recovery is the model's estimate for that preset's MARKET
# move (hand-set strings had drifted from recovery_estimate, e.g. a -45% crash
# said "~4 yrs" vs the model's "~5-6 years"). The UI labels it "mkt"; the hero
# separately shows recovery for the user's own basket move.
for _p in SHOCKWAVE_PRESETS:
    _p["recovery"] = recovery_estimate(_p["spy"])


# --- v3.12 Shockwave hedge lens (short-side phase B) ----------------------
# How much of a -1x S&P 500 fund and a -1x Nasdaq-100 fund would offset the
# basket's fitted sensitivities, and what that does in a scenario. A -1x
# Nasdaq fund moves -(SPY + tech tilt), so it covers the tech exposure, capped
# at the basket's market sensitivity so the two funds together offset the
# market exactly once (uncapped, a tech-heavy basket ended up net SHORT -- a
# bet, not a hedge); the -1x S&P fund covers the rest. Funds are assumed priced
# in the investor's currency (currency-hedged), so the hedge carries no dollar
# bet. The hedge side is linear and ignores fees/tracking; the page takes the
# unhedged side from estimate_move (falls compound). Mirrored in the JS.
HEDGE_DECAY_DAYS = 63     # ~3 months of trading days for the decay example


def hedge_mix(factors, base_ccy: str = "GBP") -> dict:
    """Weighted basket exposures and the hedge units (per 1 unit of basket
    value) that cancel them. Pure; never raises."""
    def _n(v):
        try:
            f = float(v)
            return f if f == f else 0.0
        except (TypeError, ValueError):
            return 0.0
    tw = bm = bt = fxw = 0.0
    for f in (factors or []):
        w = _n(f.get("weight")) or 1.0
        if w <= 0:
            continue
        tw += w
        bm += w * _n(f.get("b_mkt"))
        bt += w * _n(f.get("b_tech"))
        if str(f.get("ccy") or base_ccy) == SHOCKWAVE_FX_CCY and SHOCKWAVE_FX_CCY != base_ccy:
            fxw += w
    if tw <= 0:
        return {"b_mkt": 0.0, "b_tech": 0.0, "fx_share": 0.0, "h_spx": 0.0, "h_ndx": 0.0,
                "tech_left": 0.0, "fx_applies": SHOCKWAVE_FX_CCY != base_ccy}
    b_mkt, b_tech = bm / tw, bt / tw
    h_ndx = max(0.0, min(b_tech, b_mkt))
    h_spx = max(0.0, b_mkt - h_ndx)
    return {"b_mkt": b_mkt, "b_tech": b_tech, "fx_share": fxw / tw,
            "h_spx": h_spx, "h_ndx": h_ndx, "tech_left": b_tech - h_ndx,
            "fx_applies": SHOCKWAVE_FX_CCY != base_ccy}


def hedged_move(mix: dict, scenario: dict) -> dict:
    """Unhedged basket move, the hedge's P&L and the hedged total (all % of
    basket value) for a {spy, tech, usd} scenario. Pure."""
    spy = float(scenario.get("spy") or 0)
    tech = float(scenario.get("tech") or 0)
    usd = float(scenario.get("usd") or 0) if mix.get("fx_applies") else 0.0
    unhedged = mix["b_mkt"] * spy + mix["b_tech"] * tech + mix["fx_share"] * usd
    hedge = mix["h_spx"] * -spy + mix["h_ndx"] * -(spy + tech)   # no currency term
    return {"unhedged": unhedged, "hedge": hedge, "hedged": unhedged + hedge}


def inverse_fund_decay(prices, days: int = HEDGE_DECAY_DAYS) -> "dict | None":
    """Simulate daily-reset -1x and -3x funds on an index's last `days`
    sessions. Returns % figures: index move, each fund's actual return, the
    naive -3x-the-period expectation and the gap (decay). None if thin."""
    try:
        s = pd.Series(prices).dropna().astype(float)
    except Exception:
        return None
    s = s[s > 0].tail(days + 1)
    if len(s) < 20:
        return None
    r = s.pct_change().dropna().to_numpy()
    idx = s.iloc[-1] / s.iloc[0] - 1.0
    def _fund(lev):
        return float(np.prod(np.maximum(1.0 + lev * r, 0.0)) - 1.0)
    inv1, inv3 = _fund(-1.0), _fund(-3.0)
    return {"days": int(len(r)), "index": idx * 100, "inv1": inv1 * 100,
            "inv3": inv3 * 100, "naive3": -3.0 * idx * 100,
            "decay3": (inv3 + 3.0 * idx) * 100}


def build_shockwave_payload(factors, presets, as_of, base_ccy,
                            mcap_by_ticker: "dict | None" = None,
                            hedge_decay: "dict | None" = None) -> dict:
    """Assemble the inline payload block. Enriches each factor with mcap (or
    None). Privacy-safe: weight is unitless, mcap is public company data; no
    shares or money amounts. size_default follows WEIGHT_MODE."""
    mc = mcap_by_ticker or {}
    keep = ("ticker", "name", "sector", "b_mkt", "b_tech", "r2", "ccy", "ret",
            "weight", "low_conf")
    out_factors = []
    for f in (factors or []):
        d = {k: f.get(k) for k in keep}
        raw = mc.get(f.get("ticker"))
        try:
            d["mcap"] = float(raw) if raw is not None and raw == raw else None
        except (TypeError, ValueError):
            d["mcap"] = None
        out_factors.append(d)
    return {
        "factors": out_factors,
        "presets": [dict(p) for p in (presets or [])],
        "base_ccy": base_ccy,
        "as_of": as_of,
        "fx_ccy": SHOCKWAVE_FX_CCY,
        "size_default": "eq" if WEIGHT_MODE == "equal" else "w",
        # v3.12 hedge lens: mix from the fitted sensitivities + decay example
        "hedge": {"mix": hedge_mix(factors, base_ccy),
                  "decay": hedge_decay or {}},
    }


def render_shockwave(payload: dict) -> str:
    """Static panel shell; the client JS fills chips/sliders/field/impact from
    the inline SHOCKWAVE const. All dynamic text (only as_of here) is escaped."""
    as_of = _esc(str(payload.get("as_of", "")))
    return f'''<section class="shockwave-wrap" id="shockwave-wrap" aria-hidden="true" aria-label="Shockwave stress test">
  <div class="shockwave-card">
    <div class="sw-head">
      <span class="sw-eyebrow">Shockwave</span>
      <span class="sw-asof">as of {as_of}</span>
    </div>
    <div class="sw-chips" id="sw-chips"></div>
    <div class="sw-controls">
      <div class="sw-sliders" id="sw-sliders"></div>
      <div class="sw-sizewrap"><span class="sw-sizelbl">Dot size</span><div class="sw-size" id="sw-size"></div></div>
    </div>
    <div class="sw-hero" id="sw-hero"></div>
    <div class="sw-action" id="sw-action"></div>
    <svg class="sw-field" id="sw-field" viewBox="0 0 900 350" preserveAspectRatio="xMidYMid meet" role="img" aria-label="Resilience field"></svg>
    <details class="sw-hedge" id="sw-hedge"><summary id="sw-hedge-sum">Hedge lens</summary><div id="sw-hedge-body"></div></details>
    <div class="sw-impact" id="sw-impact"></div>
    <div class="sw-note">Simple 2-factor estimate (falls compound); likelihood + recovery are historical rules of thumb, not predictions.</div>
  </div>
</section>'''


# ============================ v3.2 Doctor ============================
# A deterministic, build-time whole-basket check-up. Pure functions over data
# already computed in render_html (zero extra network fetch). See
# temp/doctor-checkup-spec.md.

# --- v3.2 Doctor thresholds (start sensible; tuned live) ---
DOCTOR_DD_FLAG_PCT        = -10.0
DOCTOR_ALPHA_FADE_PP      = 0.0
DOCTOR_BETA_HIGH          = 1.20
DOCTOR_THIN_ALPHA_PP      = 2.0
DOCTOR_UNDERWATER_FLAG    = 50.0
DOCTOR_EFFECTIVE_N_FLAG   = 3.0
DOCTOR_TOP_SECTOR_FLAG    = 0.35
DOCTOR_VOL_RISING_RATIO   = 1.20
DOCTOR_BREADTH_DOWN_FLAG  = 0.40
DOCTOR_DEFEND_SECTOR_MIN  = 0.30
DOCTOR_FIT_BONUS          = 0.25


def basket_beta(basket: pd.Series, bench: pd.Series) -> float:
    """Slope of basket daily returns regressed on benchmark daily returns
    (cov / var) over their shared dates. NaN when there are <2 overlapping
    return observations or the benchmark has zero variance."""
    if basket is None or bench is None or len(basket) < 2 or len(bench) < 2:
        return float("nan")
    a = basket.astype(float).pct_change()
    b = bench.astype(float).pct_change()
    joined = pd.concat([a, b], axis=1, join="inner").dropna()
    if len(joined) < 2:
        return float("nan")
    x = joined.iloc[:, 1].to_numpy()   # benchmark
    y = joined.iloc[:, 0].to_numpy()   # basket
    var = float(np.var(x))
    if var == 0.0 or not np.isfinite(var):
        return float("nan")
    cov = float(np.cov(y, x, ddof=0)[0, 1])
    return cov / var


def pct_open_underwater(returns: pd.DataFrame) -> float:
    """Share (0-100) of OPEN positions whose total return is below cost.
    NaN when there are no open positions."""
    if returns is None or returns.empty or "status" not in returns.columns:
        return float("nan")
    open_df = returns[returns["status"] == "open"]
    if open_df.empty:
        return float("nan")
    pct = pd.to_numeric(open_df["total_pct"], errors="coerce")
    n = int(pct.notna().sum())
    if n == 0:
        return float("nan")
    under = int((pct < 0).sum())
    return under / n * 100.0


def sector_effective_n(returns: pd.DataFrame, meta: pd.DataFrame) -> dict:
    """Herfindahl concentration over OPEN-position sector NAME-COUNTS (the
    basket is equal-weight, so each open name contributes 1 unit). Reports the
    effective number of sectors (1/HHI) plus the dominant sector + its share."""
    empty = {"hhi": float("nan"), "effective_n": float("nan"),
             "top_sector": "", "top_share": float("nan"), "n_sectors": 0}
    if returns is None or returns.empty or "status" not in returns.columns:
        return empty
    open_tickers = returns[returns["status"] == "open"].index.tolist()
    if not open_tickers:
        return empty
    counts: dict[str, int] = {}
    for t in open_tickers:
        sec = ""
        if meta is not None and t in meta.index:
            sec = str(meta.loc[t, "sector"] or "").strip()
        sec = sec or "Other"
        counts[sec] = counts.get(sec, 0) + 1
    total = sum(counts.values())
    weights = {s: c / total for s, c in counts.items()}
    hhi = sum(w * w for w in weights.values())
    top_sector, top_share = max(weights.items(), key=lambda kv: kv[1])
    return {"hhi": hhi, "effective_n": (1.0 / hhi if hhi > 0 else float("nan")),
            "top_sector": top_sector, "top_share": top_share,
            "n_sectors": len(counts)}


def basket_vol_trend(basket: pd.Series, recent_days: int = 30, ann: int = 252) -> dict:
    """Annualized realized volatility (%) of basket daily returns, plus whether
    the most recent `recent_days` window is choppier than the earlier baseline."""
    out = {"vol": float("nan"), "recent_vol": float("nan"),
           "baseline_vol": float("nan"), "rising": False}
    if basket is None or len(basket) < (recent_days + 5):
        return out
    rets = basket.astype(float).pct_change().dropna()
    if len(rets) < (recent_days + 2):
        return out
    scale = float(np.sqrt(ann)) * 100.0
    out["vol"] = float(rets.std(ddof=0)) * scale
    recent = rets.iloc[-recent_days:]
    baseline = rets.iloc[:-recent_days]
    if len(baseline) >= 2:
        out["recent_vol"] = float(recent.std(ddof=0)) * scale
        out["baseline_vol"] = float(baseline.std(ddof=0)) * scale
        out["rising"] = bool(out["recent_vol"] > out["baseline_vol"] * DOCTOR_VOL_RISING_RATIO)
    return out


def evaluate_health(metrics: dict) -> tuple[str, list[dict]]:
    """Transparent red-flag rubric. Each fired flag becomes a driver chip.
    0 flags -> Healthy, 1 -> Watch, 2+ -> Needs attention."""
    def _f(key):
        v = metrics.get(key)
        try:
            return float(v)
        except (TypeError, ValueError):
            return float("nan")

    drivers: list[dict] = []
    dd = _f("drawdown_pct")
    if dd == dd and dd < DOCTOR_DD_FLAG_PCT:
        drivers.append({"label": f"drawdown {dd:.0f}%", "tone": "danger"})
    a30 = _f("alpha_30d_pp")
    if a30 == a30 and a30 < DOCTOR_ALPHA_FADE_PP:
        drivers.append({"label": "30d alpha fading", "tone": "warning"})
    beta = _f("beta")
    if beta == beta and beta > DOCTOR_BETA_HIGH and a30 == a30 and a30 < DOCTOR_THIN_ALPHA_PP:
        drivers.append({"label": f"edge is leverage (beta {beta:.1f})", "tone": "warning"})
    uw = _f("pct_underwater")
    if uw == uw and uw > DOCTOR_UNDERWATER_FLAG:
        drivers.append({"label": f"{uw:.0f}% of names underwater", "tone": "warning"})
    eff = _f("effective_n")
    top_share = _f("top_share")
    top_sector = str(metrics.get("top_sector") or "")
    if (eff == eff and eff < DOCTOR_EFFECTIVE_N_FLAG) or \
       (top_share == top_share and top_share > DOCTOR_TOP_SECTOR_FLAG):
        share_txt = f" ({top_share*100:.0f}%)" if top_share == top_share else ""
        drivers.append({"label": f"{top_sector or 'one sector'} concentration{share_txt}",
                        "tone": "warning"})
    cluster = str(metrics.get("detractor_cluster_sector") or "")
    if cluster:
        drivers.append({"label": f"detractors cluster in {cluster}", "tone": "warning"})
    if bool(metrics.get("vol_rising")):
        drivers.append({"label": "volatility rising", "tone": "warning"})
    bd = _f("breadth_down_frac")
    if bd == bd and bd > DOCTOR_BREADTH_DOWN_FLAG:
        drivers.append({"label": f"{bd*100:.0f}% of names in a downtrend", "tone": "warning"})

    n = len(drivers)
    state = "Healthy" if n == 0 else ("Watch" if n == 1 else "Needs attention")
    return state, drivers


def _doctor_diagnosis(metrics: dict, drivers: list[dict]) -> str:
    """1-2 blunt-but-fair plain-text sentences. No HTML (the renderer escapes)."""
    beta = metrics.get("beta")
    beta_txt = f"{beta:.1f}" if isinstance(beta, (int, float)) and beta == beta else "n/a"
    if not drivers:
        return ("No red flags this build: drawdown shallow, breadth positive, "
                f"and the basket runs at about a {beta_txt} beta to SPY. Healthy.")
    lead = drivers[0]["label"]
    parts = [f"The main thing to watch is {lead}."]
    if len(drivers) > 1:
        rest = ", ".join(d["label"] for d in drivers[1:])
        parts.append(f"Also flagged: {rest}.")
    if any("leverage" in d["label"].lower() for d in drivers):
        parts.append(f"Much of the recent edge rides a ~{beta_txt} beta rather than stock-picking.")
    return " ".join(parts)


def _open_names_in_sector(returns, meta, sector, cap=3):
    out = []
    for t in returns[returns["status"] == "open"].index.tolist():
        sec = str(meta.loc[t, "sector"]).strip() if (meta is not None and t in meta.index) else ""
        if (sec or "Other") == sector:
            out.append(t)
        if len(out) >= cap:
            break
    return out


def _signal_label(signals, ticker) -> str:
    if signals is not None and ticker in signals.index and "signal" in signals.columns:
        return str(signals.loc[ticker, "signal"] or "")
    return ""


def pick_defend(returns, meta, signals, analyst, diversification_data,
                ccy_exposure_rows, industry_groups, metrics) -> dict | None:
    """The single most material structural risk, or an honest no-pick."""
    candidates: list[tuple] = []        # (severity, loss size as tie-break, card)

    top_sector = str(metrics.get("top_sector") or "")
    top_share = metrics.get("top_share")
    top_share = float(top_share) if isinstance(top_share, (int, float)) and top_share == top_share else 0.0
    if top_sector and top_share >= DOCTOR_DEFEND_SECTOR_MIN:
        tks = _open_names_in_sector(returns, meta, top_sector)
        if tks:
            candidates.append((top_share, 0.0, {
                "lens": "defend", "tickers": tks, "verb": "trim",
                "why": f"{top_sector} is {top_share*100:.0f}% of your open names - "
                       f"a single-sector shock would hit hard.",
                "module_key": "industry", "module_label": "Sector outlook"}))

    if returns is not None and not returns.empty:
        for t in returns[returns["status"] == "open"].index.tolist():
            lab = _signal_label(signals, t).lower()
            tp = pd.to_numeric(returns.loc[t, "total_pct"], errors="coerce")
            if ("downtrend" in lab or "trending down" in lab) and tp == tp and tp < 0:
                sev = min(1.0, abs(float(tp)) / 40.0)
                candidates.append((sev, abs(float(tp)), {
                    "lens": "defend", "tickers": [t], "verb": "exit",
                    "why": f"{t} is in a downtrend and down {abs(float(tp)):.0f}% - "
                           f"a clean exit candidate.",
                    "module_key": "exit", "module_label": "Exit strategy"}))

    for row in (ccy_exposure_rows or []):
        share = row.get("share") if isinstance(row, dict) else None
        share = float(share) if isinstance(share, (int, float)) and share == share else 0.0
        if share > 0.5:
            ccy = (row.get("ccy") or row.get("currency")) if isinstance(row, dict) else ""
            candidates.append((share, 0.0, {
                "lens": "defend", "tickers": [], "verb": "review",
                "why": f"{ccy} is {share*100:.0f}% of the basket - concentrated FX risk.",
                "module_key": "currency", "module_label": "Currency exposure"}))

    if not candidates:
        return {"lens": "defend",
                "none_reason": "No single structural risk stands out - concentration, "
                               "trend and FX all look balanced."}
    candidates.sort(key=lambda c: c[:2], reverse=True)
    return candidates[0][2]


def _q(df, ticker, col):
    if df is not None and ticker in df.index and col in df.columns:
        return pd.to_numeric(pd.Series([df.loc[ticker, col]]), errors="coerce").iloc[0]
    return float("nan")


def pick_tune(returns, quant_metrics, meta, metrics) -> dict | None:
    """Best 'adjust what you hold' move: take profit on an overbought winner,
    or review a round-tripped name. Honest no-pick when neither applies."""
    candidates: list[tuple[float, dict]] = []
    if returns is not None and not returns.empty:
        open_idx = returns[returns["status"] == "open"].index.tolist()
        for t in open_idx:
            tp = pd.to_numeric(returns.loc[t, "total_pct"], errors="coerce")
            rsi = _q(quant_metrics, t, "rsi14")
            if rsi == rsi and rsi >= 70 and tp == tp and tp > 0:
                candidates.append((float(rsi) / 100.0, {
                    "lens": "tune", "tickers": [t], "verb": "take profit",
                    "why": f"{t} is overbought (RSI {rsi:.0f}) and up {tp:.0f}% - "
                           f"consider banking some gains.",
                    "module_key": "signal", "module_label": "Signal map"}))
            m1 = pd.to_numeric(returns.loc[t].get("1m_pct"), errors="coerce")
            m3 = pd.to_numeric(returns.loc[t].get("3m_pct"), errors="coerce")
            if (tp == tp and -2.0 <= tp <= 2.0 and m3 == m3 and m3 > 0
                    and m1 == m1 and m1 < 0):
                candidates.append((0.4, {
                    "lens": "tune", "tickers": [t], "verb": "review",
                    "why": f"{t} round-tripped its gains (3m +{m3:.0f}%, last month "
                           f"{m1:.0f}%) - review the thesis.",
                    "module_key": "holdings", "module_label": "Holdings"}))
    if not candidates:
        return {"lens": "tune",
                "none_reason": "Nothing to tune - no positions are stretched or "
                               "stalling enough to act on."}
    candidates.sort(key=lambda kv: kv[0], reverse=True)
    return candidates[0][1]


def pick_grow(value_rows, auto_tickers, bb_universe_obs, watchlist_payload,
              analyst_rows, returns, meta, metrics) -> dict | None:
    """Gap-aware expansion: score a unified discovery pool by conviction plus a
    basket-fit bonus for filling a sector gap. Honest no-pick on an empty pool."""
    open_sectors = set()
    if returns is not None and not returns.empty and meta is not None:
        for t in returns[returns["status"] == "open"].index.tolist():
            if t in meta.index:
                open_sectors.add(str(meta.loc[t, "sector"] or "").strip() or "Other")

    pool: dict[str, dict] = {}   # ticker -> {name, sector, base, src}

    def _add(tkr, name, sector, base, src):
        if not tkr:
            return
        prev = pool.get(tkr)
        if prev is None or base > prev["base"]:
            pool[tkr] = {"name": name or tkr, "sector": sector or "", "base": base, "src": src}

    auto_set = set(auto_tickers or [])
    for r in (value_rows or []):
        t = r.get("ticker")
        base = (r.get("pass_count", 0) or 0) / 6.0
        if t in auto_set or r.get("is_bb_idea"):
            base = max(base, 1.0)
        _add(t, r.get("name"), r.get("sector"), base, "value")
    for o in (bb_universe_obs or []):
        t = o.get("ticker") if isinstance(o, dict) else None
        sec = str((meta.loc[t, "sector"] if (meta is not None and t in meta.index) else "") or "")
        _add(t, (o.get("name") if isinstance(o, dict) else t), sec, 0.6, "bb")
    for t, row in (watchlist_payload or {}).items():      # keyed by ticker
        _add(t, row.get("name"), row.get("sector"), 0.4, "watchlist")
    for r in (analyst_rows or []):
        t = r.get("ticker")
        _add(t, r.get("name"), r.get("sector"), 0.4, "reentry")

    if not pool:
        return {"lens": "grow",
                "none_reason": "Nothing compelling to add - the discovery pool is thin "
                               "right now."}

    best_t, best_score, best_gap = None, -1.0, False
    for t, d in pool.items():
        gap = bool(d["sector"]) and d["sector"] not in open_sectors
        score = d["base"] + (DOCTOR_FIT_BONUS if gap else 0.0)
        if score > best_score:
            best_t, best_score, best_gap = t, score, gap
    d = pool[best_t]
    module = "value" if d["src"] == "value" else "watchlist"
    why = f"{best_t} screens well on the {d['src']} surface"
    if best_gap:
        why += f" AND adds {d['sector']}, a sector you don't currently hold"
    why += "."
    return {"lens": "grow", "tickers": [best_t], "verb": "add", "why": why,
            "module_key": module,
            "module_label": "Value screen" if module == "value" else "Watchlist"}


def _pct_change_window(series: pd.Series, days: int) -> float:
    if series is None or series.empty:
        return float("nan")
    end = series.index[-1]
    cutoff = end - pd.Timedelta(days=days)
    sub = series.loc[:cutoff]
    if sub.empty:
        return float("nan")
    base = float(sub.iloc[-1])
    if base == 0:
        return float("nan")
    return (float(series.iloc[-1]) / base - 1) * 100.0


def _detractor_cluster_sector(contrib, meta) -> str:
    if contrib is None or contrib.empty or "contribution_pp" not in contrib.columns:
        return ""
    worst = contrib.sort_values("contribution_pp").head(3)
    secs = set()
    for t in worst.index.tolist():
        if meta is not None and t in meta.index:
            secs.add(str(meta.loc[t, "sector"] or "").strip() or "Other")
    return next(iter(secs)) if len(secs) == 1 and worst.shape[0] >= 3 else ""


def _breadth_down_frac(returns, signals) -> float:
    if returns is None or returns.empty or "status" not in returns.columns:
        return float("nan")
    open_idx = returns[returns["status"] == "open"].index.tolist()
    if not open_idx:
        return float("nan")
    down = 0
    for t in open_idx:
        if "down" in _signal_label(signals, t).lower():
            down += 1
    return down / len(open_idx)


def compute_doctor_report(*, returns, meta, basket, bench, contrib, signals,
                          analyst, quant_metrics, diversification_data,
                          ccy_exposure_rows, industry_groups, value_rows,
                          auto_tickers, bb_universe_obs, watchlist_payload,
                          analyst_rows, as_of: str) -> dict:
    """Pure whole-basket check-up. Never raises; degrades to honest no-picks."""
    # `basket` / `bench` arrive as CUMULATIVE-RETURN-PERCENT series (start at 0,
    # can cross zero) -- not price levels. Beta / vol / drawdown / alpha all need
    # a positive LEVEL series, so convert once here: level = 1 + pct/100. This
    # keeps `.pct_change()` finite (a 0.0 pct becomes level 1.0, never 0) and
    # lets the price-level-based helpers work correctly on real pipeline data.
    _basket_lvl = (1.0 + basket / 100.0) if (basket is not None and not basket.empty) else basket
    _bench_lvl = (1.0 + bench / 100.0) if (bench is not None and not bench.empty) else bench
    sec = sector_effective_n(returns, meta)
    vol = basket_vol_trend(_basket_lvl)
    dd = float("nan")
    if _basket_lvl is not None and not _basket_lvl.empty:
        peak = float(_basket_lvl.cummax().iloc[-1])
        if peak != 0:
            dd = (float(_basket_lvl.iloc[-1]) / peak - 1) * 100.0
    a30 = _pct_change_window(_basket_lvl, 30) - _pct_change_window(_bench_lvl, 30) \
        if (_basket_lvl is not None and _bench_lvl is not None) else float("nan")
    metrics = {
        "beta": basket_beta(_basket_lvl, _bench_lvl),
        "pct_underwater": pct_open_underwater(returns),
        "effective_n": sec["effective_n"], "top_sector": sec["top_sector"],
        "top_share": sec["top_share"], "hhi": sec["hhi"], "n_sectors": sec["n_sectors"],
        "vol": vol["vol"], "recent_vol": vol["recent_vol"], "vol_rising": vol["rising"],
        "drawdown_pct": dd, "alpha_30d_pp": a30,
        "detractor_cluster_sector": _detractor_cluster_sector(contrib, meta),
        "breadth_down_frac": _breadth_down_frac(returns, signals),
    }
    state, drivers = evaluate_health(metrics)
    diagnosis = _doctor_diagnosis(metrics, drivers)
    actions = {
        "defend": pick_defend(returns, meta, signals, analyst, diversification_data,
                              ccy_exposure_rows, industry_groups, metrics),
        "tune": pick_tune(returns, quant_metrics, meta, metrics),
        "grow": pick_grow(value_rows, auto_tickers, bb_universe_obs, watchlist_payload,
                          analyst_rows, returns, meta, metrics),
    }
    return {"state": state, "drivers": drivers, "diagnosis": diagnosis,
            "metrics": metrics, "actions": actions, "as_of": as_of}


# v3.4 #1: Doctor actions carry a `module_key` (the picker's semantic name);
# translate it to the DOM module id used in the stack (`data-module=` / the
# `id="module-<id>"` scroll target) so "see <module>" becomes a working link.
_DOCTOR_MODULE_DOM = {
    "industry": "outlook",
    "exit": "detractors",
    "currency": "ccy_exposure",
    "signal": "quadrant",
    "holdings": "holdings",
    "value": "value_screen",
    "watchlist": "watchlist",
}


def render_doctor(report: dict) -> str:
    """Toggled inline panel: header + state badge + driver chips + diagnosis +
    three action cards (Defend / Tune / Grow). All dynamic text is _esc-escaped."""
    state = _esc(str(report.get("state", "")))
    state_cls = {"Healthy": "ok", "Watch": "warn",
                 "Needs attention": "bad"}.get(report.get("state", ""), "warn")
    as_of = _esc(str(report.get("as_of", "")))
    chips = "".join(
        f'<span class="doc-chip doc-{_esc(d.get("tone","neutral"))}">{_esc(d.get("label",""))}</span>'
        for d in (report.get("drivers") or [])
    )
    diagnosis = _esc(str(report.get("diagnosis", "")))

    verb_tone = {"trim": "bad", "exit": "bad", "take profit": "warn",
                 "add": "ok", "review": "neutral"}
    lens_order = [("defend", "Defend"), ("tune", "Tune"), ("grow", "Grow")]
    cards = []
    for key, label in lens_order:
        a = (report.get("actions") or {}).get(key) or {}
        if a.get("none_reason"):
            cards.append(
                f'<div class="doc-card doc-card-none">'
                f'<div class="doc-lens">{_esc(label)}</div>'
                f'<div class="doc-none">{_esc(a["none_reason"])}</div></div>')
            continue
        verb = str(a.get("verb", ""))
        tickers = " ".join(_esc(str(t)) for t in (a.get("tickers") or []))
        head = f'<span class="doc-verb doc-{verb_tone.get(verb,"neutral")}">{_esc(verb)}</span>'
        if tickers:
            head += f' <span class="doc-tk">{tickers}</span>'
        link = ""
        mkey = a.get("module_key")
        dom_id = _DOCTOR_MODULE_DOM.get(str(mkey)) if mkey else None
        if dom_id and a.get("module_label"):
            # Real link: reveals (if hidden) + smooth-scrolls to the module.
            # dom_id is from a fixed internal map, so it needs no escaping.
            link = (f'<a class="doc-link" role="button" tabindex="0" '
                    f'href="#module-{dom_id}" data-module-target="{dom_id}">'
                    f'&rarr; see {_esc(str(a["module_label"]))}</a>')
        elif a.get("module_label"):
            link = (f'<div class="doc-link">&rarr; see '
                    f'{_esc(str(a["module_label"]))}</div>')
        cards.append(
            f'<div class="doc-card">'
            f'<div class="doc-lens">{_esc(label)}</div>'
            f'<div class="doc-head">{head}</div>'
            f'<div class="doc-why">{_esc(str(a.get("why","")))}</div>'
            f'{link}</div>')
    cards_html = "\n".join(cards)

    return f'''<section class="doctor-wrap" id="doctor-wrap" aria-hidden="true" aria-label="Basket check-up">
  <div class="doctor-card">
    <div class="doctor-head">
      <span class="doctor-eyebrow">Basket check-up</span>
      <span class="doctor-state doc-{state_cls}">{state}</span>
      <span class="doctor-asof">as of {as_of}</span>
    </div>
    <div class="doctor-chips">{chips}</div>
    <p class="doctor-diagnosis">{diagnosis}</p>
    <div class="doctor-actions">
{cards_html}
    </div>
  </div>
</section>'''


def last_settled_close_date(index, now=None, settled_hour_utc=21):
    """Date of the last SETTLED trading session in ``index``.

    A mixed London+US basket gets a row stamped for *today* (UTC) as soon as
    London opens (07:00 UTC), while the US session for that day has not closed
    yet (US close ~20:00 UTC summer / 21:00 UTC winter). Treating that row's
    date as a "close" is misleading — the bulk of the basket still carries the
    prior settled close. So a row dated today is only accepted once US markets
    have settled (``now`` hour >= ``settled_hour_utc``); otherwise we step back
    to the last strictly-earlier date. Returns ``None`` for an empty index, and
    falls back to the final row if every row is today's unsettled bar.
    """
    if len(index) == 0:
        return None
    if now is None:
        now = datetime.now(timezone.utc)
    today = now.date()
    today_settled = now.hour >= settled_hour_utc
    for ts in reversed(index):
        d = ts.date() if hasattr(ts, "date") else ts
        if d < today or (d == today and today_settled):
            return ts
    return index[-1]


def render_html(returns: pd.DataFrame, prices: pd.DataFrame, meta: pd.DataFrame,
                basket: pd.Series, bench: pd.Series, contrib: pd.DataFrame,
                transactions: pd.DataFrame, signals: pd.DataFrame,
                prices_native: pd.DataFrame, returns_native: pd.DataFrame,
                untracked: pd.DataFrame | None = None,
                watchlist: pd.DataFrame | None = None,
                news_items: list[dict] | None = None,
                analyst: pd.DataFrame | None = None,
                analyst_candidates: list[str] | None = None,
                fx: pd.DataFrame | None = None,
                universe_outlook: pd.DataFrame | None = None,
                quant_metrics: pd.DataFrame | None = None,
                ticker_news: pd.DataFrame | None = None,
                demo_mode: bool = False,
                watchlist_only: bool = False,
                sortable_inline_js: str | None = None,
                build_health: dict | None = None,
                rating_moves: list[dict] | None = None,
                prior_analyst_exists: bool = False,
                rating_baseline_date=None,
                rating_baseline_seeded: bool = False,
                unusual_vol: list[dict] | None = None,
                bb_universe_obs: list[dict] | None = None,
                prediction_rows: list[dict] | None = None,
                nasdaq_series: pd.Series | None = None,
                value_rows: "list[dict] | None" = None,
                auto_tickers: "list[str] | None" = None,
                stress_factors: "list[dict] | None" = None,
                hedge_decay: "dict | None" = None,
                signal_history: "pd.DataFrame | None" = None,
                ai_capex_history: "pd.DataFrame | None" = None) -> str:
    weekly = prices.resample("W-FRI").last().ffill()
    defs_html = render_svg_defs()
    # v3.1 #1: per-module "as of" dates. Price/return-derived modules (detractors,
    # re-entry, signal map) are as fresh as the last SETTLED close; universe-derived
    # modules (industry outlook, value screen) are only as fresh as the monthly
    # universe-cache fetch. Computed once here and reused (incl. the footer).
    _settled = last_settled_close_date(prices.index)
    close_as_of = (_settled if _settled is not None else prices.index[-1]).strftime("%d %b %Y")
    _uni_date = _universe_cache_date()
    uni_as_of = (_uni_date.strftime("%d %b %Y") if _uni_date is not None else close_as_of)
    table_html = render_table(returns, weekly, meta, signals,
                              analyst=analyst if analyst is not None else None)
    detractors_html = render_detractors_strategy(
        contrib, returns, signals,
        analyst if analyst is not None else pd.DataFrame(),
        meta,
        quant_metrics=quant_metrics,
        prices=prices,
        prices_native=prices_native,
        as_of=close_as_of,
    )
    attribution_rows, basket_avg = build_industry_attribution(returns, meta)
    attribution_html = render_industry_attribution(attribution_rows, basket_avg)
    regret_html = render_regret_tracker(returns, meta)
    # v2.7: revived + enriched watchlist. Base card data, then an entry-signal
    # layer (verdict + trigger chips + news cite) reusing already-computed
    # quant/analyst/news. The module is reinstated next to "Re-entry ideas".
    _two_signal_set = {r["ticker"] for r in (value_rows or []) if r.get("is_bb_idea")}
    _combined_watchlist = build_combined_watchlist(watchlist, auto_tickers or [], _two_signal_set)
    watchlist_payload = (build_watchlist_payload(_combined_watchlist, prices, prices_native, meta)
                         if not _combined_watchlist.empty else {})
    if watchlist_payload:
        watchlist_payload = build_watchlist_signals(
            watchlist_payload, quant_metrics, analyst, ticker_news, meta)
    watchlist_html = render_watchlist(watchlist_payload, meta)
    candidates = analyst_candidates or []
    analyst_rows = (build_analyst_payload(candidates, analyst, prices_native, meta,
                                          signals=signals, quant_metrics=quant_metrics)
                    if analyst is not None and not analyst.empty else [])
    analyst_html = render_analyst_signals(analyst_rows, len(candidates), as_of=close_as_of) if (analyst_rows or candidates) else ""
    # Industry outlook — universe-only, excluding everything in log.xlsx
    log_tickers_set = set(transactions.ticker.unique().tolist()) if not transactions.empty else set()
    # Industry-level groups still feed the hero overlay + Doctor (owned lines are
    # industries, so the "skip owned" match must stay at that level).
    industry_groups = build_industry_outlook(
        universe_outlook,
        log_tickers=log_tickers_set,
    )
    # v3.9: the page module shows SECTORS (broad, ~20-80 names each), so no
    # single name decides a group's number. SECTOR_OUTLOOK_MIN_NAMES keeps
    # thin sectors out.
    sector_groups = build_industry_outlook(
        universe_outlook, log_tickers=log_tickers_set,
        group_by="sector", min_holdings=SECTOR_OUTLOOK_MIN_NAMES,
    )
    universe_count = (len(universe_outlook) if universe_outlook is not None else 0)
    industry_html = render_industry_outlook(sector_groups, universe_count, as_of=uni_as_of)
    news_html = render_news(news_items or [])

    # Basket diversification — 6-month pairwise correlation summary across
    # open positions. Returns None (and renders nothing) if fewer than 2
    # open positions or insufficient overlapping history.
    diversification_data = compute_basket_correlation(returns, prices_native,
                                                       lookback_days=126)
    diversification_html = render_basket_diversification(diversification_data, meta) \
        if diversification_data else ""
    # v1.9 #3: currency exposure
    ccy_exposure_rows = compute_currency_exposure(returns, meta)
    ccy_exposure_html = render_currency_exposure(ccy_exposure_rows)

    # "last close" = the last SETTLED session (computed once up top as close_as_of),
    # not whatever row yfinance has stamped for today.
    latest_date = close_as_of
    built = datetime.now(timezone.utc).strftime("%d %b %Y &middot; %H:%M UTC")
    _dash_version = _dashboard_version()
    version_html = (f' &middot; <span class="build-ver">v{_esc(_dash_version)}</span>'
                    if _dash_version else "")

    # v2.2 rethink: per-ticker signal-stacking. Pure post-processing over
    # already-computed metrics; sits at the top of the module stack.
    bigbrain_observations = compute_bigbrain_observations(
        returns, meta, contrib=contrib, quant_metrics=quant_metrics,
        signals=signals, analyst=analyst, rating_moves=rating_moves,
        ticker_news=ticker_news, universe_observations=bb_universe_obs,
        fx=fx,
    )
    # v2.3 memory: log today's flags + compute "since" notes (real build only)
    bigbrain_memory = {}
    if not demo_mode:
        _obs_prices = {}
        for o in bigbrain_observations:
            t = o["ticker"]
            if t in returns.index:
                _obs_prices[t] = float(returns.loc[t, "latest"])
            elif universe_outlook is not None and t in universe_outlook.index:
                _obs_prices[t] = _bb_num(universe_outlook.loc[t].get("current_price"))
        _today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        log_bigbrain_flags(bigbrain_observations, _today, _obs_prices)
        try:
            _log = pd.read_csv(BIGBRAIN_LOG_CSV, dtype=str) if BIGBRAIN_LOG_CSV.exists() else None
            bigbrain_memory = compute_bigbrain_memory(_log, _obs_prices, _today) if _log is not None else {}
        except Exception:
            bigbrain_memory = {}
    _bb_top_move = max(prediction_rows or [],
                       key=lambda r: abs(r.get("delta_pp") or 0), default=None)
    _bb_macro_html = render_bigbrain_macro(_bb_top_move, _basket_equity_share(returns, meta))
    bigbrain_html = render_bigbrain(bigbrain_observations, latest_date,
                                    macro_html=_bb_macro_html, memory=bigbrain_memory)
    # "as of" the prediction-market fetch date carried in the data (honest for
    # both the live build and the committed-cache demo/CI path); fall back to the
    # price date only for legacy caches with no stamped fetch date.
    _pred_asof = next((r.get("fetched_at") for r in (prediction_rows or [])
                       if r.get("fetched_at")), latest_date)
    market_expectations_html = render_market_expectations(prediction_rows or [], _pred_asof)
    quadrant_html = render_signal_strip(build_signal_strip_data(returns, quant_metrics, signals), as_of=close_as_of)

    # v2.6 Value screen — fundamental quality+value names near a 52-week low.
    # New ideas only (excludes held); cross-tags names Big Brain also flagged.
    if value_rows is None:
        _bb_idea_tkrs = {o["ticker"] for o in bigbrain_observations
                         if o.get("ownership") == "idea"}
        value_rows = build_value_screen(universe_outlook, log_tickers=log_tickers_set,
                                        bb_idea_tickers=_bb_idea_tkrs)
    # "as of" = the universe cache's last refresh (the monthly fetch), not today,
    # since the screen's data is only as fresh as that fetch (computed once up top
    # as uni_as_of from the embedded cache_date, NOT mtime which CI resets).
    value_html = render_value_screen(value_rows, uni_as_of)
    # v3.10 Bear watch (short-side screen), same universe + exclusions.
    bear_html = (render_bear_watch(build_bear_watch(universe_outlook, log_tickers=log_tickers_set),
                                   uni_as_of)
                 if universe_outlook is not None and len(universe_outlook) else "")

    # v3.2 Doctor -- deterministic whole-basket check-up over already-computed
    # data (zero extra fetch). Toggled panel; pinned far-left in the topbar.
    _doctor_report = compute_doctor_report(
        returns=returns, meta=meta, basket=basket, bench=bench, contrib=contrib,
        signals=signals, analyst=analyst if analyst is not None else pd.DataFrame(),
        quant_metrics=quant_metrics, diversification_data=diversification_data,
        ccy_exposure_rows=ccy_exposure_rows, industry_groups=industry_groups,
        value_rows=value_rows, auto_tickers=auto_tickers or [],
        bb_universe_obs=[o for o in bigbrain_observations
                         if o.get("ownership") == "idea"],   # never "add" a holding
        watchlist_payload=watchlist_payload,
        analyst_rows=analyst_rows, as_of=close_as_of)
    doctor_html = render_doctor(_doctor_report)

    # v3.3 Shockwave -- 2-factor stress test over the baked per-name sensitivities.
    # mcap (for the "By market cap" size toggle) comes from the universe cache when
    # the held name is an S&P member; missing -> None (graceful uniform size).
    _mcap_by_ticker = {}
    if universe_outlook is not None and "market_cap" in getattr(universe_outlook, "columns", []):
        for _t in [f["ticker"] for f in (stress_factors or [])]:
            if _t in universe_outlook.index:
                _mv = universe_outlook.loc[_t, "market_cap"]
                if pd.notna(_mv):
                    _mcap_by_ticker[_t] = float(_mv)
    _shockwave_payload = build_shockwave_payload(
        stress_factors or [], SHOCKWAVE_PRESETS, close_as_of, BASE_CCY,
        mcap_by_ticker=_mcap_by_ticker, hedge_decay=hedge_decay)
    shockwave_html = render_shockwave(_shockwave_payload)
    shockwave_json = _json_for_script(_shockwave_payload, separators=(",", ":"), ensure_ascii=False)

    # v3.4 #5: lightweight analyst cards for non-owned Rating-moves names.
    _rm_analyst_payload = build_rating_moves_modal_payload(
        rating_moves, analyst,
        set(returns.index) if returns is not None and not returns.empty else set(),
        meta=meta, universe=universe_outlook)

    # v3.4 #2: Signal stacking — recurring non-owned names this month.
    _ss_price, _ss_name = {}, {}
    for _src in (analyst, universe_outlook):
        if _src is not None and not getattr(_src, "empty", True):
            for _t in _src.index:
                _row = _src.loc[_t]
                if _t not in _ss_price:
                    _cp = _row.get("current_price") if hasattr(_row, "get") else None
                    if _cp is not None and pd.notna(_cp):
                        _ccy = (ticker_currency(meta, _t)
                                if (meta is not None and _t in getattr(meta, "index", []))
                                else "USD") or "USD"
                        _ss_price[_t] = (float(_cp), CCY_SYMBOLS.get(_ccy, "$"))
                if _t not in _ss_name:
                    _nm = _row.get("name") if hasattr(_row, "get") else None
                    if _nm is not None and str(_nm).strip():
                        _ss_name[_t] = str(_nm).strip()
    _ss_open = (set(returns[returns.status == "open"].index)
                if returns is not None and not returns.empty else set())
    _ss_asof = _settled if _settled is not None else (
        prices.index[-1] if len(prices.index) else None)
    _ss_rows = compute_signal_stacking(signal_history, _ss_asof,
                                       price_lookup=_ss_price, name_lookup=_ss_name,
                                       owned=_ss_open)
    signal_stacking_html = render_signal_stacking(_ss_rows, close_as_of)
    # Make every non-owned Signal-stacking name clickable: build analyst cards
    # for those not already covered by the rating-moves payload, then merge
    # (rating-moves entries win — they carry the flagging-move context).
    _sig_cards = build_signal_modal_cards([r["ticker"] for r in _ss_rows],
                                          universe_outlook, analyst=analyst,
                                          owned=_ss_open, meta=meta)
    for _k, _v in _sig_cards.items():
        _rm_analyst_payload.setdefault(_k, _v)
    rm_analyst_json = _json_for_script(_rm_analyst_payload, separators=(",", ":"), ensure_ascii=False)

    n_total = len(returns)
    n_open = int((returns.status == "open").sum()) if not returns.empty else 0
    n_closed = int((returns.status == "closed").sum()) if not returns.empty else 0
    if not transactions.empty:
        first_purchase = pd.Timestamp(transactions[transactions.action == "BUY"].date.min())
    else:
        first_purchase = DEFAULT_BASELINE
    first_purchase_str = first_purchase.strftime("%d %b %Y")
    # Names used by surviving templating
    n_basket = n_open  # the eyebrow + filter counts still call this "in basket"
    n_watch = n_closed

    basket_final = float(basket.iloc[-1]) if not basket.empty else 0.0
    spy_final = float(bench.iloc[-1]) if not bench.empty else 0.0
    vs_spy = basket_final - spy_final

    # T4: total + geometric-annualized return for the hero subtitle.
    # basket_final is a percentage (e.g. 31.7 means +31.7%), so we divide by
    # 100 before compounding and multiply back at the end. Annualization is
    # suppressed below 3 months elapsed -- extrapolating from a tiny window
    # produces misleadingly large numbers.
    years_elapsed = max(0.0,
        (pd.Timestamp.now() - first_purchase).days / 365.25)
    _total_cls = "pos" if basket_final >= 0 else "neg"
    _total_html = f'<span class="{_total_cls}">{basket_final:+.1f}%</span>'
    _ann_html = ""
    if years_elapsed >= 0.25 and basket_final > -100:
        annualized_pct = ((1 + basket_final / 100) ** (1 / years_elapsed) - 1) * 100
        _ann_cls = "pos" if annualized_pct >= 0 else "neg"
        _ann_html = (f' <span class="hero-sub-sep">&middot;</span> '
                     f'<span class="{_ann_cls}">{annualized_pct:+.1f}%</span> annualized')

    # v1.8.1 B2: YTD return next to the annualized %. basket is cumulative-%,
    # so YTD = ((1 + final/100) / (1 + at_jan1/100) - 1) * 100 -- recovers the
    # true compounding return for the current calendar year rather than the
    # plain pp-delta on cumulative %. Skip rendering when the basket series
    # doesn't reach this year (e.g. first build in a new year before any data).
    _ytd_html = ""
    if not basket.empty:
        ytd_cutoff = pd.Timestamp(f"{basket.index[-1].year}-01-01")
        ytd_sub = basket.loc[basket.index <= ytd_cutoff]
        ytd_ref = float(ytd_sub.iloc[-1]) if not ytd_sub.empty else None
        if ytd_ref is not None and (1 + ytd_ref / 100) != 0:
            ytd_pct = ((1 + basket_final / 100) / (1 + ytd_ref / 100) - 1) * 100
            _ytd_cls = "pos" if ytd_pct >= 0 else "neg"
            _ytd_html = (f' <span class="hero-sub-sep">&middot;</span> '
                         f'<span class="{_ytd_cls}">{ytd_pct:+.1f}%</span> YTD')

    hero_sub_html = (
        f'{_total_html} total{_ann_html}{_ytd_html}'
        f' <span class="hero-sub-meta">&middot; equal-weight basket &middot; '
        f'avg per-position TWR, renormalized as positions enter</span>'
    )

    # T10: unusual-volume chips. Compose a small pinned row of pills for
    # held names trading on >2x average volume with non-trivial moves.
    # Empty when nothing qualifies (the whole row is suppressed).
    _uv = unusual_vol or []
    if _uv:
        _chips = []
        for u in _uv:
            tkr = _esc(u["ticker"])
            move_sign = "+" if u["daily_pct"] >= 0 else ""
            move_cls = "uv-up" if u["daily_pct"] >= 0 else "uv-down"
            _chips.append(
                f'<button type="button" class="uv-chip ticker-clickable {move_cls}" '
                f'data-ticker="{tkr}" '
                f'title="Click to open {tkr} detail">'
                f'<span class="uv-tkr">{tkr}</span>'
                f'<span class="uv-move">{move_sign}{u["daily_pct"]:.1f}%</span>'
                f'<span class="uv-vol">{u["vol_ratio"]:.1f}&times; vol</span>'
                f'</button>'
            )
        unusual_vol_html = (
            f'<div class="unusual-vol-row" role="region" aria-label="Unusual volume">'
            f'<span class="uv-label">Unusual volume today:</span>'
            f'{"".join(_chips)}'
            f'</div>'
        )
    else:
        unusual_vol_html = ""

    # T7: 30-day rolling alpha sparkline (basket excess over SPY, pp).
    # Server-side renders a small inline SVG; latest value is shown next to
    # the label for the at-a-glance "are we currently ahead?" signal. Cosmetic
    # follow-up: hover shows date + value at the nearest point via JS overlay
    # (data-dates / data-values attributes consumed by setupAlphaHover()).
    # v2.7 #6: shared calendar domain (basket start -> today) so the alpha +
    # drawdown sparklines map x by DATE over the same span as the main chart,
    # instead of each stretching its own length across the full width.
    _spark_dom_start = basket.index[0] if not basket.empty else None
    _spark_dom_end = basket.index[-1] if not basket.empty else None
    _spark_dom_iso = ("" if _spark_dom_start is None
                      else _spark_dom_start.strftime("%Y-%m-%d"))
    _spark_dom_end_iso = ("" if _spark_dom_end is None
                          else _spark_dom_end.strftime("%Y-%m-%d"))

    rolling_alpha = compute_rolling_alpha(basket, bench, window_days=30)
    if rolling_alpha.empty or len(rolling_alpha) < 5:
        alpha_sparkline_html = ""
    else:
        SW, SH = 240, 36  # viewBox in svg units
        # pad_x = 0: horizontal inset is handled by the .spark-plot CSS wrapper
        # (padding-left/right = the chart's padL/padR) so the plot area matches.
        pad_x, pad_y = 0, 4
        vals = rolling_alpha.tolist()
        dates = [d.strftime("%Y-%m-%d") for d in rolling_alpha.index]
        vmin, vmax = min(vals), max(vals)
        # Add a hair of headroom so flat-line edge cases don't divide-by-zero.
        vrange = max(vmax - vmin, 1e-9)
        zero_in_range = (vmin <= 0 <= vmax)
        n = len(vals)
        # Map each point to (x, y). x evenly spaced; y inverted (SVG down=+).
        def _y(v: float) -> float:
            return pad_y + (vmax - v) / vrange * (SH - 2 * pad_y)
        def _x(i: int) -> float:
            if _spark_dom_start is None or _spark_dom_end is None:
                return pad_x + i / max(n - 1, 1) * (SW - 2 * pad_x)
            f = _date_fraction(rolling_alpha.index[i], _spark_dom_start, _spark_dom_end)
            return pad_x + f * (SW - 2 * pad_x)
        points = " ".join(f"{_x(i):.1f},{_y(v):.2f}" for i, v in enumerate(vals))
        baseline_y = _y(0.0) if zero_in_range else None
        baseline_svg = (
            f'<line x1="0" y1="{baseline_y:.2f}" x2="{SW}" y2="{baseline_y:.2f}" '
            f'stroke="var(--text-dim)" stroke-width="0.5" stroke-dasharray="2,3" opacity="0.5"/>'
            if baseline_y is not None else ""
        )
        latest = vals[-1]
        latest_cls = "pos" if latest >= 0 else "neg"
        stroke_color = "var(--up)" if latest >= 0 else "var(--down)"
        # v1.8 T3: split into same-sign runs at zero crossings so the chart is
        # green where the basket led SPY and red where it trailed -- previously
        # the entire line used a single color picked from the LATEST value, so a
        # currently-leading line that had recently been deep red still read as
        # "all green". Interpolate the exact x at the y=0 crossing so the color
        # flip lands on the baseline, not the next data point.
        def _build_segmented_polylines() -> str:
            if not zero_in_range:
                # No crossing — emit one polyline at the sign of the run.
                color = "var(--up)" if vals[0] >= 0 else "var(--down)"
                return (f'<polyline points="{points}" fill="none" stroke="{color}" '
                        f'stroke-width="1.2" stroke-linejoin="round"/>')
            segments: list[tuple[list[tuple[float, float]], str]] = []
            cur_color = "var(--up)" if vals[0] >= 0 else "var(--down)"
            cur_pts: list[tuple[float, float]] = [(_x(0), _y(vals[0]))]
            for i in range(1, len(vals)):
                prev_v, cur_v = vals[i - 1], vals[i]
                x_prev, x_cur = _x(i - 1), _x(i)
                if (prev_v >= 0) == (cur_v >= 0):
                    cur_pts.append((x_cur, _y(cur_v)))
                else:
                    denom = abs(prev_v) + abs(cur_v)
                    t = abs(prev_v) / denom if denom > 0 else 0.5
                    x_cross = x_prev + t * (x_cur - x_prev)
                    y_zero = _y(0.0)
                    cur_pts.append((x_cross, y_zero))
                    segments.append((cur_pts, cur_color))
                    cur_color = "var(--up)" if cur_v >= 0 else "var(--down)"
                    cur_pts = [(x_cross, y_zero), (x_cur, _y(cur_v))]
            segments.append((cur_pts, cur_color))
            return "".join(
                f'<polyline points="{" ".join(f"{x:.1f},{y:.2f}" for x, y in pts)}" '
                f'fill="none" stroke="{color}" stroke-width="1.2" stroke-linejoin="round"/>'
                for pts, color in segments
            )
        polyline_svg = _build_segmented_polylines()
        # Embed dates + values for the hover layer. Comma-separated keeps the
        # attribute compact; JS parses on demand.
        dates_attr = ",".join(dates)
        values_attr = ",".join(f"{v:.3f}" for v in vals)
        alpha_sparkline_html = (
            f'<div class="alpha-sparkline-wrap" id="alpha-sparkline-wrap">'
            f'  <div class="alpha-sparkline-head spark-plot">'
            f'    <span class="alpha-sparkline-label" title="Raw excess return vs SPY &mdash; not beta-adjusted, so persistent green can reflect higher market exposure rather than stock-picking skill">30-day excess vs SPY</span>'
            f'    <span class="alpha-sparkline-latest {latest_cls}" id="alpha-sparkline-latest" '
            f'          data-default-text="{latest:+.1f} pp">{latest:+.1f} pp</span>'
            f'  </div>'
            f'  <div class="spark-plot">'
            f'  <svg class="alpha-sparkline" id="alpha-sparkline-svg" '
            f'       viewBox="0 0 {SW} {SH}" preserveAspectRatio="none" '
            f'       data-dates="{dates_attr}" data-values="{values_attr}" '
            f'       data-domain-start="{_spark_dom_iso}" data-domain-end="{_spark_dom_end_iso}" '
            f'       data-baseline-y="{baseline_y if baseline_y is not None else -1}">'
            f'    {baseline_svg}'
            f'    {polyline_svg}'
            f'    <line class="alpha-cross" x1="0" y1="0" x2="0" y2="{SH}" '
            f'          stroke="var(--text-dim)" stroke-width="0.5" opacity="0" pointer-events="none"/>'
            f'    <circle class="alpha-dot" cx="0" cy="0" r="2.2" '
            f'            fill="{stroke_color}" opacity="0" pointer-events="none"/>'
            f'  </svg>'
            f'  </div>'
            f'</div>'
        )

    # v1.8 T5: drawdown sparkline inset. Sits directly beneath the alpha
    # sparkline so the eye can compare "how often were we ahead of SPY?" with
    # "how deep are our drawdowns?" at a glance. Same fixed-viewBox approach
    # for crisp scaling. Single red polyline + light area fill underneath; the
    # current DD pill mirrors the alpha latest pill on the right.
    dd_series = compute_drawdown_series(basket)
    if dd_series.empty or len(dd_series) < 5:
        dd_sparkline_html = ""
    else:
        DW, DH = 240, 30
        dpad_x, dpad_y = 0, 3   # x inset via .spark-plot CSS wrapper (match chart)
        dd_vals = dd_series.tolist()
        # All values <= 0. Y axis goes from 0 at the top to min(dd) at the bottom.
        dd_min = min(dd_vals + [0.0])
        dd_range = max(abs(dd_min), 1e-9)
        nd = len(dd_vals)
        def _dy(v: float) -> float:
            # v in [dd_min, 0]; 0 -> top, dd_min -> bottom.
            return dpad_y + (-v) / dd_range * (DH - 2 * dpad_y)
        def _dx(i: int) -> float:
            if _spark_dom_start is None or _spark_dom_end is None:
                return dpad_x + i / max(nd - 1, 1) * (DW - 2 * dpad_x)
            f = _date_fraction(dd_series.index[i], _spark_dom_start, _spark_dom_end)
            return dpad_x + f * (DW - 2 * dpad_x)
        dd_dates = [d.strftime("%Y-%m-%d") for d in dd_series.index]
        dd_points = " ".join(f"{_dx(i):.1f},{_dy(v):.2f}" for i, v in enumerate(dd_vals))
        # Filled area: polyline + bottom-right + bottom-left corners.
        floor_y = DH - dpad_y
        dd_area = (f"M {_dx(0):.1f},{floor_y:.2f} "
                   + " ".join(f"L {_dx(i):.1f},{_dy(v):.2f}" for i, v in enumerate(dd_vals))
                   + f" L {_dx(nd - 1):.1f},{floor_y:.2f} Z")
        dd_latest = dd_vals[-1]
        dd_worst = min(dd_vals)
        dd_dates_attr = ",".join(dd_dates)
        dd_values_attr = ",".join(f"{v:.3f}" for v in dd_vals)
        dd_sparkline_html = (
            f'<div class="dd-sparkline-wrap" id="dd-sparkline-wrap">'
            f'  <div class="dd-sparkline-head spark-plot">'
            f'    <span class="dd-sparkline-label">Drawdown from prior peak '
            f'<span class="dd-sparkline-meta">&middot; worst {dd_worst:+.1f}%</span></span>'
            f'    <span class="dd-sparkline-latest" id="dd-sparkline-latest" '
            f'          data-default-text="{dd_latest:+.1f}%">{dd_latest:+.1f}%</span>'
            f'  </div>'
            f'  <div class="spark-plot">'
            f'  <svg class="dd-sparkline" id="dd-sparkline-svg" '
            f'       viewBox="0 0 {DW} {DH}" preserveAspectRatio="none" '
            f'       data-dates="{dd_dates_attr}" data-values="{dd_values_attr}" '
            f'       data-domain-start="{_spark_dom_iso}" data-domain-end="{_spark_dom_end_iso}">'
            f'    <path d="{dd_area}" class="dd-sparkline-fill"/>'
            f'    <polyline points="{dd_points}" fill="none" stroke="var(--down)" '
            f'              stroke-width="1.2" stroke-linejoin="round"/>'
            f'    <line class="dd-cross" x1="0" y1="0" x2="0" y2="{DH}" '
            f'          stroke="var(--text-dim)" stroke-width="0.5" opacity="0" pointer-events="none"/>'
            f'    <circle class="dd-dot" cx="0" cy="0" r="2.2" '
            f'            fill="var(--down)" opacity="0" pointer-events="none"/>'
            f'  </svg>'
            f'  </div>'
            f'</div>'
        )

    if not contrib.empty:
        best_contrib_name = contrib.iloc[0].name
        best_contrib_pp = float(contrib.iloc[0].contribution_pp)
        best_contrib_wt = float(contrib.iloc[0].weight)
        worst_contrib_name = contrib.iloc[-1].name
        worst_contrib_pp = float(contrib.iloc[-1].contribution_pp)
        worst_contrib_wt = float(contrib.iloc[-1].weight)
    else:
        best_contrib_name = worst_contrib_name = "&mdash;"
        best_contrib_pp = worst_contrib_pp = 0.0
        best_contrib_wt = worst_contrib_wt = 0.0

    # --- Replacement stats (replace Basket return + vs SPY in the stat strip) ---
    # 1. Win rate — share of closed positions that ended profitable
    closed_positions = returns[returns.status == "closed"] if not returns.empty else returns.iloc[0:0]
    n_closed_total = len(closed_positions)
    n_wins = int((closed_positions["total_pct"] > 0).sum()) if n_closed_total else 0
    win_rate = (n_wins / n_closed_total * 100) if n_closed_total else 0.0

    # T6 / v2.4: win/loss magnitude ratio, now EQUAL-WEIGHT. Each closed
    # position contributes its RETURN (total_pct, %) rather than a £ amount, so
    # no high-priced name dominates and nothing about position size leaks into
    # the UI. Ratio = avg win % / avg loss %; dimensionless and currency-neutral.
    avg_win_pct = 0.0
    avg_loss_pct = 0.0      # stored as a negative number
    win_loss_ratio: float | None = None
    if not closed_positions.empty:
        pnl = closed_positions["total_pct"]
        wins   = pnl[pnl > 0]
        losses = pnl[pnl < 0]
        avg_win_pct  = float(wins.mean())   if len(wins)   > 0 else 0.0
        avg_loss_pct = float(losses.mean()) if len(losses) > 0 else 0.0
        if avg_loss_pct < 0 and len(wins) > 0:
            win_loss_ratio = avg_win_pct / abs(avg_loss_pct)
        elif len(wins) > 0 and len(losses) == 0:
            win_loss_ratio = float("inf")
        elif len(losses) > 0 and len(wins) == 0:
            win_loss_ratio = 0.0
    if win_loss_ratio is None:
        wlr_value_str = "&mdash;"
        wlr_cls = "dim"
        wlr_meta_str = "no closed positions"
    elif win_loss_ratio == float("inf"):
        wlr_value_str = "&infin;"
        wlr_cls = "pos"
        wlr_meta_str = "no losers yet"
    else:
        wlr_value_str = f"{win_loss_ratio:.2f}&times;"
        if win_loss_ratio >= 1.5:
            wlr_cls = "pos"
        elif win_loss_ratio < 1:
            wlr_cls = "neg"
        else:
            wlr_cls = ""
        wlr_meta_str = (f"{avg_win_pct:+.1f}% avg win &middot; "
                        f"{avg_loss_pct:+.1f}% avg loss")

    # 2. Equal-weight average analyst upside across open positions. Uses the
    #    analyst cache directly (native ccy for both target and current_price,
    #    so the ratio is currency-neutral).
    open_positions = returns[returns.status == "open"] if not returns.empty else returns.iloc[0:0]
    upside_sum = 0.0
    upside_weight_sum = 0.0
    upsides: list[float] = []
    n_open_covered = 0
    if analyst is not None and not analyst.empty:
        for tkr, r in open_positions.iterrows():
            if tkr not in analyst.index:
                continue
            a = analyst.loc[tkr]
            target = a.get("target_mean")
            cur = a.get("current_price")
            if (target is None or pd.isna(target) or target <= 0
                or cur is None or pd.isna(cur) or cur <= 0):
                continue
            u = (float(target) / float(cur) - 1) * 100
            w = float(r.weight) if r.weight else 1.0
            upside_sum += u * w
            upsides.append(u)
            upside_weight_sum += w
            n_open_covered += 1
    avg_upside = (upside_sum / upside_weight_sum) if upside_weight_sum > 0 else 0.0
    # A few collapsed names with stale targets (+1000%) can double the mean.
    _upside_meta = ((f"median {np.median(upsides):+.0f}% &middot; " if upsides else "")
                    + f"{n_open_covered} of {n_open} open covered")

    # 3. Max drawdown on the basket NAV series. The basket values are already
    #    % returns over baseline, so convert to multipliers, take cummax, and
    #    measure each point's drop from that running peak.
    #    (Stays computed even though the hero card now shows Sharpe instead --
    #    T8's stats registry will offer Max DD as an opt-in choice.)
    max_drawdown = 0.0
    max_drawdown_date_str = ""
    if not basket.empty:
        mult = 1 + basket / 100.0
        running_peak = mult.cummax()
        dd_series = (mult / running_peak - 1) * 100
        max_drawdown = float(dd_series.min())
        if max_drawdown < 0:
            max_drawdown_date_str = pd.Timestamp(dd_series.idxmin()).strftime("%d %b %y")

    # T5: weekly-cadence Sharpe ratio.
    #   - Project convention: risk-free rate = 0 (matches the implicit TWR
    #     assumption used elsewhere in the dashboard).
    #   - Weekly log returns from W-FRI resample; std handles volatility.
    #   - Annualized by sqrt(52). Daily (sqrt(252)) would mechanically yield
    #     a higher number; we picked weekly to match the rest of the dashboard.
    #   - Suppressed when fewer than ~4 weekly returns exist (too few obs for
    #     std to be meaningful -- shows "--" instead of a misleading huge value).
    sharpe_ratio: float | None = None
    if not basket.empty:
        weekly_mult = (1 + basket / 100.0).resample("W-FRI").last().dropna()
        if len(weekly_mult) >= 5:
            weekly_log_rets = np.log(weekly_mult).diff().dropna()
            std = float(weekly_log_rets.std())
            if std > 0:
                sharpe_ratio = (float(weekly_log_rets.mean()) / std) * (52 ** 0.5)
    if sharpe_ratio is None:
        sharpe_value_str = "&mdash;"
        sharpe_cls = "dim"
        sharpe_meta_str = "needs &geq; 4 weeks of data"
    else:
        sharpe_value_str = f"{sharpe_ratio:.2f}"
        if sharpe_ratio >= 1:
            sharpe_cls = "pos"
        elif sharpe_ratio < 0:
            sharpe_cls = "neg"
        else:
            sharpe_cls = ""
        sharpe_meta_str = "vol-adjusted &middot; weekly &times; &radic;52 &middot; full history"

    # T8: Hero stats registry. Renders all 10 stat cards server-side; CSS hides
    # the ones not in the user's selection. Default selection matches what
    # T5/T6 left visible (annualized, sharpe, win_rate, win_loss_ratio,
    # avg_upside). User can pick a different 5 (or up to 10) via edit-mode.
    #
    # Each entry is (slug, label, value_html, value_class, meta_html) -- a
    # closure-free flat tuple so the registry stays a pure data structure.
    # ann_pct only exists when years_elapsed >= 0.25; provide a fallback.
    _ann_value_html = "&mdash;"
    _ann_meta = "needs &geq; 3 months of data"
    _ann_cls = "dim"
    if years_elapsed >= 0.25 and basket_final > -100:
        _ann_pct = ((1 + basket_final / 100) ** (1 / years_elapsed) - 1) * 100
        _ann_value_html = f"{_ann_pct:+.1f}%"
        _ann_cls = "pos" if _ann_pct >= 0 else "neg"
        _ann_meta = f"over {years_elapsed:.1f} years &middot; geometric"

    # L5: the contributor "weight" is just 1 unit in equal mode, so a "£1 basis"
    # tail invites a position-size misread. Only append a £ basis in value mode,
    # where the weight is a real cost basis; otherwise show just the name.
    if WEIGHT_MODE == "value":
        _top_contrib_meta = f"{best_contrib_name} &middot; {BASE_SYMBOL}{best_contrib_wt:,.0f} basis"
        _top_detract_meta = f"{worst_contrib_name} &middot; {BASE_SYMBOL}{worst_contrib_wt:,.0f} basis"
    else:
        _top_contrib_meta = best_contrib_name
        _top_detract_meta = worst_contrib_name

    _stats_registry = [
        # slug,             label,                value_html,                    cls,                                meta_html
        ("total_return",    "Total return",       f"{basket_final:+.1f}%",       _cls(basket_final),                 f"equal-weight &middot; since {first_purchase_str}"),
        ("annualized",      "Annualized",         _ann_value_html,               _ann_cls,                           _ann_meta),
        ("sharpe",          "Sharpe",             sharpe_value_str,              sharpe_cls,                         sharpe_meta_str),
        ("win_rate",        "Win rate",           f"{win_rate:.0f}%",            _cls(win_rate - 50),                f"{n_wins} of {n_closed_total} closed wins"),
        ("win_loss_ratio",  "Win / loss ratio",   wlr_value_str,                 wlr_cls,                            wlr_meta_str),
        ("avg_upside",      "Avg analyst upside", f"{avg_upside:+.1f}%",         _cls(avg_upside),                   _upside_meta),
        ("max_drawdown",    "Max drawdown",       f"{max_drawdown:.1f}%",        "neg",                              ("trough: " + max_drawdown_date_str) if max_drawdown_date_str else "no drawdown yet"),
        ("top_contributor", "Top contributor",    f"{best_contrib_pp:+.1f} pp",  "pos",                              _top_contrib_meta),
        ("top_detractor",   "Top detractor",      f"{worst_contrib_pp:+.1f} pp", "neg",                              _top_detract_meta),
        ("positions_open",  "Open positions",     f"{n_open}",                   "",                                 f"{n_closed} closed alongside"),
    ]

    # v2.4: 'annualized' dropped from the default set — it duplicates the return
    # the hero chart already shows. Still selectable in the stats picker.
    HERO_STATS_DEFAULT = ["sharpe", "win_rate", "win_loss_ratio", "avg_upside"]
    _stats_default_csv = ",".join(HERO_STATS_DEFAULT)
    _stats_all_csv = ",".join(slug for (slug, *_rest) in _stats_registry)

    # Render each stat card. data-stat-default-shown="1" lets the CSS-only
    # default state apply BEFORE the JS layout-state hydration runs (so the
    # page doesn't flash all 10 then collapse to 5 on first paint).
    _stat_cards = []
    for (slug, label, val_html, val_cls, meta_html) in _stats_registry:
        is_default = "1" if slug in HERO_STATS_DEFAULT else "0"
        _stat_cards.append(
            f'<div class="stat" data-stat="{slug}" data-stat-default-shown="{is_default}">'
            f'<div class="stat-bar">'
            f'<span class="stat-grip" aria-hidden="true">&#9776;</span>'
            f'<span class="stat-bar-name">{label}</span>'
            f'<label class="stat-vis"><input type="checkbox" class="stat-vis-cb"{" checked" if is_default == "1" else ""}>'
            f'<span class="stat-vis-txt">{"Shown" if is_default == "1" else "Hidden"}</span></label>'
            f'</div>'
            f'<div class="stat-label">{label}</div>'
            f'<div class="stat-value {val_cls}">{val_html}</div>'
            f'<div class="stat-meta">{meta_html}</div>'
            f'</div>'
        )
    stats_cards_html = "\n    ".join(_stat_cards)

    data_dict = build_data_payload(returns, prices, meta, contrib, signals,
                                   prices_native, returns_native,
                                   quant_metrics=quant_metrics,
                                   ticker_news=ticker_news)
    for tkr, entry in watchlist_payload.items():
        if tkr not in data_dict:
            data_dict[tkr] = entry
    # v2.0 lazy-modal split: demo.html stays self-contained (everything inline).
    # docs/index.html ships light fields inline + a sidecar payload.json with
    # modal-only fields, fetched on requestIdleCallback after first paint.
    build_timestamp = int(time.time())
    # v2.3 since-last-look: tiny snapshot the page JS diffs against localStorage.
    _idea_tickers = [o["ticker"] for o in bigbrain_observations
                     if o.get("ownership") == "idea"]
    _pred_probs = {r["theme"]: round(float(r["probability"]), 1)
                   for r in (prediction_rows or [])}
    # v2.7: also track the value-screen membership so "since your last visit"
    # surfaces newly-qualifying value names (parallel to new Big Brain ideas).
    _value_tickers = [r["ticker"] for r in (value_rows or [])]
    last_look_json = _json_for_script({
        "build_id": build_timestamp,
        "basket_return": round(float(basket_final), 2),
        "idea_tickers": _idea_tickers,
        "value_tickers": _value_tickers,
        "predictions": _pred_probs,
        "prediction_q": {r["theme"]: _pred_question(r) for r in (prediction_rows or [])},
    }, separators=(",", ":"))
    if demo_mode:
        data_json = _json_for_script(data_dict, separators=(",", ":"))
        heavy_url_js = "null"
    else:
        light, heavy = split_payload(data_dict)
        HEAVY_JSON.parent.mkdir(parents=True, exist_ok=True)
        _publish_fonts(HEAVY_JSON.parent.parent)   # v3.12 docs/fonts/
        HEAVY_JSON.write_text(           # fetched sidecar, not inlined -> plain dumps
            json.dumps(heavy, separators=(",", ":")), encoding="utf-8"
        )
        heavy_kb = HEAVY_JSON.stat().st_size / 1024
        print(f"Wrote {HEAVY_JSON} ({heavy_kb:.1f} KB) "
              f"-- lazy-modal sidecar, {len(heavy)} tickers")
        data_json = _json_for_script(light, separators=(",", ":"))
        heavy_url_js = _json_for_script(f"data/payload.json?v={build_timestamp}")
    # JSON-encode the Worker URL so quoting is always correct in the embedded JS,
    # and an unset URL becomes the literal `""` (falsy in the JS branch).
    news_worker_url_js = _json_for_script(NEWS_WORKER_URL or "")
    _portfolio_payload = build_portfolio_payload(basket, bench, first_purchase,
                                                 fx=fx, nasdaq=nasdaq_series)
    # v3.4 #4: top owned-industry trajectory lines + non-owned 12m markers.
    _industry_overlay = build_industry_overlay_series(
        transactions, prices, meta, returns, industry_groups)
    _portfolio_payload["industries"] = _industry_overlay
    has_nasdaq = bool(_portfolio_payload.get("nasdaq", {}).get("values"))
    portfolio_json = _json_for_script(_portfolio_payload, separators=(",", ":"))
    # v3.6 what-if: hindsight overlay pool + series for selected watchlist names
    _wi_owned = set(returns[returns.status == "open"].index) if not returns.empty else set()
    _wi_pool = build_what_if_pool(_combined_watchlist, signal_history,
                                  owned=_wi_owned, today=_ss_asof)
    _wi_names = ({t: str(meta.loc[t, "name"]) for t in meta.index}
                 if "name" in meta.columns else {})
    what_if_payload = build_what_if_payload(
        _wi_pool, prices, _portfolio_payload["short"]["dates"],
        n_open=n_open, name_lookup=_wi_names)
    whatif_json = _json_for_script(what_if_payload or {"dates": [], "n_open": 0, "names": {}},
                                   separators=(",", ":"), ensure_ascii=False)
    hero_legend_html = _hero_legend_html(
        has_nasdaq, industries=_industry_overlay,
        what_if=bool(what_if_payload and what_if_payload.get("names")))
    # T11/T12/T14/T15: aux payload for click-to-expand drill-down modals.
    # Reuses diversification_data (computed below) for the pair list -- this
    # block depends on it so we compute it inline first, then pass it.
    aux_payload = build_aux_payload(
        returns, prices, meta, universe_outlook,
        diversification_data=diversification_data,
        basket_first_date=first_purchase,
        log_tickers=log_tickers_set,
    )
    aux_json = _json_for_script(aux_payload, separators=(",", ":"))
    # v1.9 Pocket Lesson: bake the curated tip pool into the page payload.
    pocket_lessons_json = _json_for_script(POCKET_LESSONS, separators=(",", ":"), ensure_ascii=False)
    # v2.1 Quiz: 50-question pool, inline (~12 KB) so it's available immediately
    # on toolbar-button click without waiting for HEAVY fetch.
    quiz_pool_json = _json_for_script(QUIZ_POOL, separators=(",", ":"), ensure_ascii=False)

    # ---- Customizable module stack -----------------------------------------
    # Each top-level content section is wrapped as a draggable/hideable
    # "module". Order + visibility are persisted client-side (localStorage) by
    # setupLayout() in the page script, so the order defined here is only the
    # default that ships to anyone who clones the repo. Empty sections (e.g.
    # the analyst panel when there are no candidates) are dropped so we never
    # wrap a blank module.
    toolbar_html = render_toolbar(0, n_total, returns=returns, meta=meta)
    holdings_html = f'<section class="panel active" id="panel-0">{toolbar_html}{table_html}</section>'
    # Rating-moves panel sits directly under Re-entry ideas in the default
    # order -- both are analyst-signal modules, so they read as a pair.
    rating_moves_html = render_rating_moves(rating_moves or [], prior_analyst_exists,
                                            baseline_date=rating_baseline_date,
                                            baseline_seeded=rating_baseline_seeded)
    # v3.7 AI build-out: cohort capex/cash-flow/debt + the basket's AI-cycle exposure,
    # placed after the Outlook+News pair and before Market expectations (author's call).
    ai_buildout_html = render_ai_buildout(compute_ai_cohort(ai_capex_history),
                                          classify_ai_exposure(data_dict))
    _module_defs = [
        ("bigbrain", "Big Brain says", bigbrain_html),
        ("value_screen", "Value screen", value_html),
        ("bear_watch", "Bear watch", bear_html),
        ("outlook", "Sector outlook", industry_html),
        ("news", "News", news_html),
        ("ai_buildout", "AI build-out", ai_buildout_html),
        ("predictions", "Market expectations", market_expectations_html),
        ("holdings", "Holdings", holdings_html),
        ("analyst", "Re-entry ideas", analyst_html),
        ("watchlist", "Watchlist", watchlist_html),
        ("rating_moves", "Rating moves", rating_moves_html),
        ("detractors", "Exit strategy", detractors_html),
        ("diversification", "Basket diversification", diversification_html),
        ("quadrant", "Signal map", quadrant_html),
        ("attribution", "Industry attribution", attribution_html),
        ("ccy_exposure", "Currency exposure", ccy_exposure_html),
        ("regret", "Regret tracker", regret_html),
    ]
    _modules = [(mid, label, html) for (mid, label, html) in _module_defs if html and html.strip()]

    def _wrap_module(mid: str, label: str, inner: str) -> str:
        return (
            f'<div class="module" id="module-{mid}" data-module="{mid}">'
            f'<div class="module-bar">'
            f'<span class="module-grip" aria-hidden="true">⋮⋮</span>'
            f'<span class="module-name">{label}</span>'
            f'<label class="module-vis"><input type="checkbox" class="module-vis-cb" checked>'
            f'<span class="module-vis-txt">Shown</span></label>'
            f'</div>{inner}</div>'
        )

    default_order_csv = ",".join(mid for (mid, _, _) in _modules)
    module_stack_html = "\n".join(_wrap_module(mid, label, html) for (mid, label, html) in _modules)

    # Top-of-page banner shown only on the public/demo build (when log.xlsx
    # isn't present). Makes "this is sample data" unmissable for visitors.
    if watchlist_only:
        demo_banner_html = (
            '<div class="demo-banner">'
            '<span class="demo-banner-tag">WATCHLIST</span>'
            '<span class="demo-banner-text">Tracking a watchlist &mdash; no positions; each ticker '
            'is shown equal-weight from the start of its price window. '
            '<a href="https://github.com/newpov/stocks-dashboard" target="_blank" rel="noopener noreferrer">'
            'Fork the repo</a> to track your own.</span>'
            '</div>'
        )
    elif demo_mode:
        demo_banner_html = (
            '<div class="demo-banner">'
            '<span class="demo-banner-tag">DEMO MODE</span>'
            '<span class="demo-banner-text">This is a sample portfolio for illustration &mdash; not real holdings. '
            '<a href="https://github.com/newpov/stocks-dashboard" target="_blank" rel="noopener noreferrer">'
            'Fork the repo</a> to run it with your own broker export.</span>'
            '</div>'
        )
    else:
        demo_banner_html = ''

    # Hero eyebrow + title adapt to watchlist-only mode (no positions / P&L).
    if watchlist_only:
        hero_eyebrow = (f'{n_open} tracked <span class="dot">&middot;</span> watchlist '
                        f'<span class="dot">&middot;</span> in {BASE_CCY}')
        hero_h1 = 'Your <em>watchlist</em>'
    else:
        hero_eyebrow = (f'{n_open} open <span class="dot">&middot;</span> {n_closed} closed '
                        f'<span class="dot">&middot;</span> first buy {first_purchase_str} '
                        f'<span class="dot">&middot;</span> in {BASE_CCY}')
        # v3.6.2: forward-looking title (was "The basket since <first-buy month>");
        # the start date still shows in the eyebrow above ("first buy ...").
        hero_h1 = 'The basket and <em>the world ahead</em>'

    # SortableJS: either reference the vendored file (normal docs/index.html
    # build, served alongside docs/vendor/) or inline the whole library
    # (standalone demo.html — file:// users have no vendor/ adjacent).
    if sortable_inline_js:
        sortable_script_tag = f'<script>{sortable_inline_js}</script>'
    else:
        sortable_script_tag = '<script src="vendor/Sortable.min.js"></script>'

    # Build-health footer: surfaces silent yfinance failures (e.g. delisted
    # tickers returning 404) that the build keeps going through but would
    # otherwise only appear in stderr.
    if build_health:
        bh_ok      = build_health.get("succeeded", 0)
        bh_total   = build_health.get("attempted", 0)
        bh_held    = build_health.get("n_held", bh_total)
        bh_watch   = build_health.get("n_watch_only", 0)
        bh_failed  = build_health.get("failed", []) or []
        bh_retries = build_health.get("retries_recovered", 0)
        bh_seconds = build_health.get("build_seconds", 0)
        bh_status_cls = "bh-fail" if bh_failed else "bh-ok"
        bh_failed_html = (
            f' &middot; <span class="bh-fail">failed: {", ".join(bh_failed)}</span>'
            if bh_failed else ""
        )
        bh_retry_html = f" &middot; {bh_retries} retry-recovered" if bh_retries else ""
        # v1.9 D1: render breakdown so "187/187" reads as "185 held + 2 watch".
        # The basket eyebrow / position count elsewhere uses `n_held` -- this
        # makes the two numbers reconcile at a glance.
        if bh_watch > 0:
            bh_count_html = (
                f'<span class="{bh_status_cls}">{bh_ok}/{bh_total}</span> tickers '
                f'<span class="bh-breakdown">({bh_held} held + {bh_watch} watch-only)</span>'
            )
        else:
            bh_count_html = f'<span class="{bh_status_cls}">{bh_ok}/{bh_total}</span> tickers'
        build_health_html = (
            f'<div class="build-health">'
            f'Build: {bh_count_html}'
            f"{bh_retry_html} &middot; {bh_seconds}s{bh_failed_html}"
            f'</div>'
        )
    else:
        build_health_html = ""

    base_symbol_js = _json_for_script(BASE_SYMBOL)
    base_ccy_js = _json_for_script(BASE_CCY)
    # v3.12: self-hosted @font-face rules first (no Google Fonts requests).
    css_block = _font_face_css(demo_mode) + "\n" + _read_asset("dashboard.css")
    js_body = _read_asset("dashboard.js")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<!-- v1.9: inline SVG favicon so we silence the favicon.ico 404 without
     adding a binary file to the repo. Minimal line-chart glyph in the
     accent color -- looks reasonable at 16x16 in the tab. -->
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='6' fill='%230b0e17'/%3E%3Cpolyline points='5,22 11,17 16,20 21,11 27,6' fill='none' stroke='%23f59e0b' stroke-width='2.5' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E">
<title>Portfolio &middot; since {first_purchase_str}</title>
<style>
:root{{--watch-cols-desktop:{WATCH_COLS_DESKTOP};--watch-cols-mobile:{WATCH_COLS_MOBILE}}}
{css_block}</style>
</head>
<body>
{demo_banner_html}
{defs_html}
<div class="container">

<div class="topbar">
  <!-- v2.1: icon-only topbar. Each button shows a single SVG glyph + a
       data-tooltip that slides in on hover with the human-readable name.
       Saves ~70% horizontal space vs the v2.0 text labels. -->
  <!-- v3.2 Doctor: toggled whole-basket check-up. Pinned far-left (frequent use).
       State persisted in localStorage as `doctorOn` (default OFF). -->
  <button class="layout-toggle icon-btn doctor-btn" id="doctor-btn" type="button" aria-pressed="false"
          aria-label="Basket check-up" data-tooltip="Doctor">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <rect x="4" y="4" width="16" height="16" rx="3"/><path d="M12 9v6M9 12h6"/>
    </svg>
  </button>
  <!-- v3.4 #2 Signal stacking: toggled recurrence-memory panel. State localStorage `signalStackingOn` (default off). -->
  <button class="layout-toggle icon-btn signal-stacking-btn" id="signal-stacking-btn" type="button" aria-pressed="false"
          aria-label="Signal stacking" data-tooltip="Signal stacking">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <rect x="5" y="3" width="14" height="18" rx="2"/><path d="M9 3v18"/><path d="M12 8h4M12 12h4M12 16h2"/>
    </svg>
  </button>
  <button class="layout-toggle icon-btn desktop-mode-btn" id="desktop-mode-btn" type="button" aria-pressed="false"
          aria-label="Force desktop view" data-tooltip="Desktop view">
    <svg class="ic-desktop" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <rect x="2" y="3" width="20" height="14" rx="2"/>
      <line x1="8" y1="21" x2="16" y2="21"/>
      <line x1="12" y1="17" x2="12" y2="21"/>
    </svg>
    <svg class="ic-mobile" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <rect x="6" y="2" width="12" height="20" rx="2"/>
      <line x1="11" y1="18" x2="13" y2="18"/>
    </svg>
  </button>
  <!-- v1.9 Pocket Lesson: quick toggle for the educational tip card.
       State persisted in localStorage as `pocketLessonOn`. -->
  <button class="layout-toggle icon-btn pocket-lesson-btn" id="pocket-lesson-btn" type="button" aria-pressed="false"
          aria-label="Pocket lesson" data-tooltip="Pocket lesson">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <path d="M12 5a3 3 0 1 0-5.997.125 4 4 0 0 0-2.526 5.77 4 4 0 0 0 .556 6.588A4 4 0 1 0 12 18Z"/>
      <path d="M12 5a3 3 0 1 1 5.997.125 4 4 0 0 1 2.526 5.77 4 4 0 0 1-.556 6.588A4 4 0 1 1 12 18Z"/>
    </svg>
  </button>
  <!-- v2.1 Quiz: opens the finance-knowledge quiz modal. State (seen set,
       monthly score) persisted in localStorage as `quizSeen` + `quizMonthly`. -->
  <button class="layout-toggle icon-btn quiz-btn" id="quiz-btn" type="button"
          aria-label="Quiz — 5 categories, 50 questions" data-tooltip="Quiz">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <circle cx="12" cy="12" r="10"/>
      <path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/>
      <line x1="12" y1="17" x2="12.01" y2="17"/>
    </svg>
  </button>
  <!-- v3.3 Shockwave: toggled market stress-test. State localStorage `shockwaveOn` (default off). -->
  <button class="layout-toggle icon-btn shockwave-btn" id="shockwave-btn" type="button" aria-pressed="false"
          aria-label="Shockwave stress test" data-tooltip="Shockwave">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <path d="M13 3l0 7l6 0l-8 11l0 -7l-6 0l8 -11"/>
    </svg>
  </button>
  <!-- v2.1: 4 palette buttons collapsed to a single cycling button. Click
       advances Default -> Neon Coast -> Soft Dark -> Light -> Amber -> Classic -> Default. The icon
       is a filled circle in var(--accent) so the active palette is visible
       at a glance; data-tooltip carries the palette name (updated by JS). -->
  <button class="layout-toggle icon-btn palette-cycle-btn" id="palette-cycle-btn" type="button"
          data-palette="default" aria-label="Cycle color palette" data-tooltip="Default">
    <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
      <circle cx="12" cy="12" r="8.5"/>
    </svg>
  </button>
  <!-- v3.2: Edit layout + its Reset moved to the far right (a design control,
       like the palette/theme), leaving the frequently-used Doctor at far left. -->
  <button class="layout-reset icon-btn" id="reset-layout-btn" type="button" hidden
          aria-label="Reset layout" data-tooltip="Reset layout">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <path d="M3 7v6h6"/>
      <path d="M21 17a9 9 0 0 0-15-6.7L3 13"/>
    </svg>
  </button>
  <button class="layout-toggle icon-btn" id="edit-layout-btn" type="button" aria-pressed="false"
          aria-label="Edit layout" data-tooltip="Edit layout">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <line x1="4" y1="6" x2="13" y2="6"/><line x1="19" y1="6" x2="20" y2="6"/><circle cx="16" cy="6" r="2"/>
      <line x1="4" y1="12" x2="7" y2="12"/><line x1="13" y1="12" x2="20" y2="12"/><circle cx="10" cy="12" r="2"/>
      <line x1="4" y1="18" x2="15" y2="18"/><circle cx="18" cy="18" r="2"/>
    </svg>
  </button>
</div>

{doctor_html}

{shockwave_html}

{signal_stacking_html}

<!-- v1.9 Pocket Lesson card. Sits just below the topbar. Default state is
     collapsed (no `.is-open` class). JS reads localStorage on load and adds
     the class only if the user previously enabled it. Toggle from the topbar
     button slides the card open/closed via a max-height CSS transition. -->
<section class="pocket-lesson-wrap" id="pocket-lesson-wrap" aria-hidden="true" aria-label="Pocket lesson — investment concept of the moment">
  <div class="pocket-lesson-card">
    <div class="pocket-lesson-head">
      <span class="pocket-lesson-eyebrow">Pocket lesson</span>
      <span class="pocket-lesson-title" id="pocket-lesson-title">&mdash;</span>
      <span class="pocket-lesson-cat-pill" id="pocket-lesson-cat-pill"></span>
    </div>
    <p class="pocket-lesson-body" id="pocket-lesson-body">&mdash;</p>
    <div class="pocket-lesson-filters" id="pocket-lesson-filters" role="tablist" aria-label="Filter by category">
      <!-- JS populates with one chip per category + an All chip -->
    </div>
    <div class="pocket-lesson-actions">
      <button type="button" class="pocket-lesson-next" id="pocket-lesson-next"
              title="Show a different tip">Next tip &rarr;</button>
      <span class="pocket-lesson-counter" id="pocket-lesson-counter"></span>
    </div>
  </div>
</section>

<!-- One-time discovery tooltip for the Edit-layout button. Position is
     anchored absolutely (CSS) so its place in the DOM doesn't matter for
     visual layout. JS gates its visibility on the localStorage flag
     'edit-layout-discovered'. -->
<div class="edit-tooltip" id="edit-tooltip" hidden role="status" aria-live="polite">
  Try <strong>Edit layout</strong> &mdash; drag modules, hide what you don&rsquo;t need, reset anytime.
  <span class="edit-tooltip-dismiss">click to dismiss</span>
</div>

<header>
  <div class="eyebrow">{hero_eyebrow}</div>
  <h1>{hero_h1}</h1>

  <div class="hero-chart-wrap">
    <div class="hero-chart-head">
      <div class="hero-head-left">
        <div class="hero-title">Basket vs Benchmark</div>
        <div class="hero-sub">{hero_sub_html}</div>
        {unusual_vol_html}
      </div>
      <div class="hero-legend">
        {hero_legend_html}
      </div>
      <div class="hero-range" role="group" aria-label="Time range">
        <button type="button" class="hero-range-btn" data-range="all" aria-pressed="true">All</button>
        <button type="button" class="hero-range-btn" data-range="3m" aria-pressed="false">3M</button>
        <button type="button" class="hero-range-btn" data-range="1m" aria-pressed="false">1M</button>
      </div>
    </div>
    <div class="hero-chart-svg-wrap">
      <svg class="hero-chart-svg" id="hero-chart" preserveAspectRatio="none"></svg>
      <div class="hero-tip" id="hero-tip" hidden></div>
    </div>
    <div id="whatif-chips" class="whatif-chips" hidden></div>
    <div id="whatif-note" class="whatif-note" hidden>Hindsight view &mdash; what an equal-weight buy at window start would have returned. Not a forecast.</div>
    {alpha_sparkline_html}
    {dd_sparkline_html}
  </div>

  <div class="stats" id="stats-grid"
       data-stats-default="{_stats_default_csv}"
       data-stats-all="{_stats_all_csv}">
    {stats_cards_html}
  </div>

  <div id="last-look" hidden></div>

  <div class="build-info">
    <span class="live"></span>last close {latest_date} &middot; rebuilt {built}{version_html}
  </div>
</header>

<div id="module-stack" data-default-order="{default_order_csv}">
{module_stack_html}
</div>

<footer>Built locally &middot; built with Claude Opus 4.8 &middot; data via yfinance &middot; TWR basket vs SPY &middot; click any row for the full chart</footer>
{build_health_html}

</div>

<!-- Modal -->
<div class="modal" id="modal" hidden role="dialog" aria-modal="true">
  <div class="modal-card" role="document">
    <button class="modal-close" aria-label="Close">&times;</button>
    <div class="modal-head">
      <div>
        <h2 class="modal-ticker"></h2>
        <div class="modal-name"></div>
        <div class="modal-industry"></div>
      </div>
      <div class="modal-headline">
        <div class="modal-pct"></div>
        <div class="modal-since"></div>
      </div>
    </div>
    <div class="modal-signal" id="modal-signal">
      <span class="modal-signal-label">Signal</span>
      <span class="modal-signal-text"></span>
      <span class="modal-signal-detail"></span>
    </div>
    <div class="modal-fx" id="modal-fx" hidden>
      <span class="modal-fx-label">FX attribution</span>
      <div class="modal-fx-row">
        <span class="modal-fx-part"><em>Stock</em> <b id="fx-stock"></b></span>
        <span class="modal-fx-sep">·</span>
        <span class="modal-fx-part"><em>FX</em> <b id="fx-fx"></b></span>
        <span class="modal-fx-sep">·</span>
        <span class="modal-fx-part"><em>Total</em> <b id="fx-total"></b></span>
      </div>
    </div>
    <div class="modal-stats">
      <div class="modal-stat"><div class="modal-stat-label">Baseline</div><div class="modal-stat-val" data-key="baseline"></div></div>
      <div class="modal-stat"><div class="modal-stat-label">Latest</div><div class="modal-stat-val" data-key="latest"></div></div>
      <div class="modal-stat"><div class="modal-stat-label">1W</div><div class="modal-stat-val" data-key="w1"></div></div>
      <div class="modal-stat"><div class="modal-stat-label">1M</div><div class="modal-stat-val" data-key="m1"></div></div>
      <div class="modal-stat"><div class="modal-stat-label">3M</div><div class="modal-stat-val" data-key="m3"></div></div>
      <div class="modal-stat"><div class="modal-stat-label">YTD</div><div class="modal-stat-val" data-key="ytd"></div></div>
    </div>
    <div class="modal-quant-head">Quant signals</div>
    <div class="modal-quant-stats">
      <div class="modal-stat"><div class="modal-stat-label">vs 200d</div>
        <div class="modal-stat-val" data-qkey="sma200_dist_pct"></div>
        <div class="modal-stat-meta" data-qmeta="sma200_dist_pct"></div></div>
      <div class="modal-stat"><div class="modal-stat-label">ATR 14d</div>
        <div class="modal-stat-val" data-qkey="atr14_gbp"></div>
        <div class="modal-stat-meta" data-qmeta="atr14_gbp"></div></div>
      <div class="modal-stat"><div class="modal-stat-label">RSI 14d</div>
        <div class="modal-stat-val" data-qkey="rsi14"></div>
        <div class="modal-stat-meta" data-qmeta="rsi14"></div></div>
      <div class="modal-stat"><div class="modal-stat-label">52w pos</div>
        <div class="modal-stat-val" data-qkey="range52w_pct"></div>
        <div class="modal-stat-meta" data-qmeta="range52w_pct"></div></div>
      <div class="modal-stat"><div class="modal-stat-label">Volume</div>
        <div class="modal-stat-val" data-qkey="vol_ratio"></div>
        <div class="modal-stat-meta" data-qmeta="vol_ratio"></div></div>
    </div>
    <div class="modal-news" id="modal-news" hidden>
      <div class="modal-news-head">Recent news <span class="modal-news-staleness"></span></div>
      <div class="modal-news-list"></div>
    </div>
    <div class="modal-chart-wrap">
      <svg class="modal-chart" viewBox="0 0 {MODAL_VB_W} {MODAL_VB_H}" preserveAspectRatio="none"></svg>
      <div class="modal-chart-labels"></div>
      <div class="modal-tip" hidden></div>
      <div class="modal-loading" hidden>
        <div class="modal-spinner"></div>
        <div class="modal-loading-text">Loading chart…</div>
      </div>
    </div>
  </div>
</div>

<!-- T11/T12/T14/T15: shared "info" modal for industry / sector / pair-list /
     weekly-movers drill-downs. Lower z-index than the ticker modal so that
     ticker modals open ON TOP of the info modal (stacked modal behavior --
     closing the ticker modal returns the user to the still-open info modal). -->
<div class="modal info-modal" id="info-modal" hidden role="dialog" aria-modal="true">
  <div class="modal-card info-modal-card" role="document">
    <button class="modal-close" id="info-modal-close" aria-label="Close">&times;</button>
    <div class="info-modal-head">
      <h2 class="info-modal-title"></h2>
      <div class="info-modal-sub muted"></div>
    </div>
    <div class="info-modal-body"></div>
  </div>
</div>

<!-- v2.1 Quiz modal. Opens via the topbar Quiz button; closed by ESC, the X
     button, or clicking the backdrop. Renders one question at a time from
     QUIZ_POOL with 3 answer buttons; on answer reveal, the correct option
     flashes green and the explanation appears below. "Next" cycles to a
     fresh question. Score + seen-set persist via localStorage. -->
<div class="modal quiz-modal" id="quiz-modal" hidden role="dialog" aria-modal="true">
  <div class="modal-card quiz-modal-card" role="document">
    <button class="modal-close" id="quiz-modal-close" aria-label="Close">&times;</button>
    <div class="quiz-head">
      <div class="quiz-eyebrow">Quick quiz</div>
      <div class="quiz-cat-pill" id="quiz-cat-pill"></div>
    </div>
    <div class="quiz-question" id="quiz-question">&mdash;</div>
    <div class="quiz-options" id="quiz-options" role="radiogroup" aria-label="Answer choices">
      <!-- JS injects 3 <button class="quiz-option"> here -->
    </div>
    <div class="quiz-reveal" id="quiz-reveal" hidden>
      <div class="quiz-reveal-verdict" id="quiz-reveal-verdict"></div>
      <div class="quiz-reveal-text" id="quiz-reveal-text"></div>
    </div>
    <div class="quiz-foot">
      <div class="quiz-score">
        This month: <span class="quiz-score-num" id="quiz-score-num">0/0</span>
      </div>
      <div class="quiz-actions">
        <button type="button" class="quiz-next" id="quiz-next" disabled
                title="Show another question">Next &rarr;</button>
      </div>
    </div>
  </div>
</div>

{sortable_script_tag}
<script>
const DATA = {data_json};
// v2.0 lazy-modal: when non-null, points at docs/data/payload.json with modal-
// only fields for every ticker (~1.5 MB). Fetched on requestIdleCallback after
// first paint; merged into DATA[tkr] on first modal-open. For demo.html this
// is null and DATA already contains every field (single-file build).
const HEAVY_URL = {heavy_url_js};

// v2.0 lazy-modal: deferred load of per-ticker modal payload. When HEAVY_URL
// is non-null (real-data build), fetch once on requestIdleCallback after first
// paint and memoise the Promise; merge into DATA[tkr] on first openModal() so
// the existing modal render code keeps reading fields off `d` unchanged.
// Demo.html sets HEAVY_URL = null and DATA already contains every field.
let _heavyPromise = null;
function loadHeavy() {{
  if (_heavyPromise) return _heavyPromise;
  if (!HEAVY_URL) {{ _heavyPromise = Promise.resolve({{}}); return _heavyPromise; }}
  _heavyPromise = fetch(HEAVY_URL)
    .then(r => r.ok ? r.json() : Promise.reject(new Error('HTTP ' + r.status)))
    .catch(err => {{
      console.warn('[lazy-modal] payload fetch failed:', err);
      _heavyPromise = null;   // allow retry on next modal-open
      return null;
    }});
  return _heavyPromise;
}}
// Prefetch on idle so the common path -- user clicks a ticker within 5-30s of
// first paint -- finds the payload already cached. requestIdleCallback waits
// until the main thread AND network are idle, then the {{timeout:4000}}
// guarantees the fetch runs even on a hyper-busy page.
if (HEAVY_URL) {{
  if (window.requestIdleCallback) {{
    window.requestIdleCallback(() => loadHeavy(), {{timeout: 4000}});
  }} else {{
    setTimeout(() => loadHeavy(), 2000);
  }}
}}

const PORTFOLIO = {portfolio_json};
// T11/T12/T14/T15: pre-shaped drill-down data for click-to-expand modals
// (industries, sectors, correlation pairs, weekly movers).
const AUX_DATA = {aux_json};

// v1.9 Pocket Lesson: array of {{title, body}} tips, baked at build time from
// the POCKET_LESSONS list in build.py. JS picks one at random on each page
// load; a Next-tip button rotates without reloading.
const POCKET_LESSONS = {pocket_lessons_json};
const SHOCKWAVE = {shockwave_json};
const WHATIF = {whatif_json};
const RM_ANALYST = {rm_analyst_json};

// v2.1 Quiz: 50-question pool, 5 categories x 10 questions. Schema:
//   {{id, category, format ("cloze"|"direct"), question, options[3], correct, explanation}}
// State (seen set, monthly score) persisted via two localStorage keys:
//   "quizSeen"    - JSON array of seen question ids
//   "quizMonthly" - JSON {{month, answered, correct}} resetting on calendar month
const QUIZ_POOL = {quiz_pool_json};
const LAST_LOOK = {last_look_json};

// v3.5 build-config consts (generated; the static assets/dashboard.js
// references these by name — keep names in sync with the asset file).
const BASE_SYMBOL = {base_symbol_js};
const BASE_CCY = {base_ccy_js};
const NEWS_WORKER_URL = {news_worker_url_js};
const MODAL_VB_W = {MODAL_VB_W};
const MODAL_VB_H = {MODAL_VB_H};
const MODAL_VB_PAD_L = {MODAL_VB_PAD_L};
const MODAL_VB_PAD_T = {MODAL_VB_PAD_T};
const MODAL_VB_PAD_R = {MODAL_VB_PAD_R};
const MODAL_VB_PAD_B = {MODAL_VB_PAD_B};
const SHOCKWAVE_LABEL_TOP = {SHOCKWAVE_LABEL_TOP};
const SHOCKWAVE_PULSE_PCT = {SHOCKWAVE_PULSE_PCT};
{js_body}</script>

</body>
</html>
"""


def snapshot_latest_date(path: Path = BASKET_SNAPSHOT_CSV):
    """Latest transaction date in the committed snapshot (what CI publishes from),
    or None if the file is absent/unreadable."""
    if not path.exists():
        return None
    try:
        return pd.to_datetime(pd.read_csv(path)["date"], errors="coerce").max()
    except Exception:
        return None


def snapshot_is_behind_log(snapshot_date, log_date) -> bool:
    """True when log.xlsx has a newer trade than the committed snapshot — i.e. the
    published dashboard is stale relative to the author's real ledger. Pure helper
    so it's testable without the private log. (Both args may be None → False.)"""
    if snapshot_date is None or log_date is None:
        return False
    return pd.Timestamp(log_date).normalize() > pd.Timestamp(snapshot_date).normalize()


def validate_build_invariants(basket, prices_native, positions) -> None:
    """Cheap build-time invariants for the real publish build. Raise SystemExit
    (non-zero) so CI skips the commit and the last-good page stays live."""
    import math
    if prices_native is None or prices_native.empty:
        raise SystemExit("BUILD INVARIANT: no market prices fetched")
    if basket is None or len(basket) == 0:
        raise SystemExit("BUILD INVARIANT: empty basket MTM series")
    last = float(basket.iloc[-1])
    if math.isnan(last) or math.isinf(last):
        raise SystemExit("BUILD INVARIANT: basket MTM last value is not finite")
    if positions is None or positions.empty:
        raise SystemExit("BUILD INVARIANT: no positions")


def resolve_basket_source(demo: bool, watchlist_only: bool, from_snapshot: bool,
                          log_exists: bool, snapshot_exists: bool) -> str:
    """Decide which basket source a non-demo build renders from.

    Returns one of: "watchlist", "log", "snapshot", "csv".
    Forker safety: the committed snapshot is only used when log.xlsx is present
    (author) or --from-snapshot is passed (CI); a plain clone falls through to
    its own transactions.csv.
    """
    if watchlist_only:
        return "watchlist"
    if demo:
        return "csv"
    if log_exists:
        return "log"          # author: regenerate snapshot from log, then render it
    if from_snapshot and snapshot_exists:
        return "snapshot"     # CI: render the committed snapshot
    return "csv"              # forker / sample


def _is_sample_build(demo: bool, source: str) -> bool:
    """True when the page should show the DEMO/sample banner and self-inline its
    data (the bundled transactions.csv sample or an explicit --demo). The real
    author build ("log") and the CI publish build ("snapshot") are NOT sample
    builds — they render the real basket, so they get the sidecar payload and no
    banner. ("watchlist" has its own banner.) This is the guard that the v2.8 CI
    publish initially got wrong (log.xlsx absent in CI was mistaken for demo)."""
    return demo or source == "csv"


def source_health_warnings(news_items, pred_current, pred_themes, ai_fresh,
                           ticker_news=None, news_tickers=(), news_failed=(),
                           dead_feeds=()) -> list[str]:
    """v3.8.2: one ASCII message per outside source that returned nothing on a
    live build. Kalshi once dropped a JSON field and its whole feed went silent
    for weeks without any signal; main() prints these as GitHub Actions
    `::warning::` annotations so a silent source shows up on the run page.
    Pure; never raises."""
    out: list[str] = []
    if not news_items:
        out.append("News feeds returned no items (all RSS sources failed or changed format).")
    got = {str(r.get("source") or "").lower() for r in (pred_current or [])}
    wanted = sorted({str(t.get("source") or "").lower() for t in (pred_themes or [])} - {""})
    for src in wanted:
        if src not in got:
            out.append(f"Market expectations: no {src} markets parsed "
                       f"(API down, or a field it returns has changed).")
    if ai_fresh is None or getattr(ai_fresh, "empty", True):
        out.append("AI capex fetch returned nothing (yfinance statements); "
                   "the AI build-out module is showing stored history only.")
    for name in dead_feeds:
        out.append(f"News feed '{name}' failed, was empty or has stopped updating.")
    # v3.13.1: per-stock news died in Oct 2026 and nobody noticed for two months.
    asked = list(news_tickers)
    if asked and ticker_news is not None:
        have = sum(1 for t in asked if t in ticker_news.index
                   and ticker_news.loc[t, "items_json"] not in (None, "", "[]"))
        bad = len(set(news_failed))
        if have < len(asked) / 2 or bad >= max(10, len(asked) / 4):
            out.append(f"Stock news: {bad} fetches failed and only {have} of {len(asked)} "
                       f"stocks have headlines (yfinance may need an update).")
    return out


def main(demo: bool = False, watchlist_only: bool = False,
         from_snapshot: bool = False) -> None:
    # Source selection (see resolve_basket_source for forker safety):
    #   --demo            -> sample transactions.csv (self-contained demo.html)
    #   log.xlsx present  -> AUTHOR build: read the private log ONLY to regenerate
    #                        the public basket.snapshot.csv, then render FROM the
    #                        snapshot so local preview == what CI publishes.
    #   --from-snapshot   -> CI build: render the committed basket.snapshot.csv
    #                        (log.xlsx absent). Forkers (no log, no flag) fall
    #                        through to their own transactions.csv.
    t0 = time.time()
    source = resolve_basket_source(
        demo=demo, watchlist_only=watchlist_only, from_snapshot=from_snapshot,
        log_exists=LOG_XLSX.exists(), snapshot_exists=BASKET_SNAPSHOT_CSV.exists())
    untracked = pd.DataFrame()
    if source == "watchlist":
        print("Watchlist-only mode: ignoring log.xlsx / transactions.csv")
        transactions = pd.DataFrame(columns=["ticker", "date", "action", "shares"])
    elif source == "log":
        print(f"Loading transactions from {LOG_XLSX} (regenerating snapshot)")
        real_txns, untracked = load_transactions_from_log()
        # Drift check BEFORE we overwrite the committed snapshot: did the author
        # trade since the snapshot CI publishes from was last regenerated? (The
        # published page is only as current as basket.snapshot.csv.)
        _snap_was = snapshot_latest_date()
        _log_latest = (pd.to_datetime(real_txns["date"], errors="coerce").max()
                       if not real_txns.empty else None)
        if snapshot_is_behind_log(_snap_was, _log_latest):
            print(f"  NOTE: committed snapshot was behind log.xlsx "
                  f"({_snap_was.date()} -> {pd.Timestamp(_log_latest).date()}); regenerating now. "
                  f"Commit basket.snapshot.csv + push so CI republishes the update.",
                  file=sys.stderr)
        if not untracked.empty:
            print(f"  {len(untracked)} untracked manual-fund rows "
                  f"(no ticker/ISIN) — excluded from snapshot")
        write_basket_snapshot(real_txns)
        # Privacy guard on the freshly-written artifact BEFORE it can be committed
        # (CI runs the same check, but only after the author has already pushed).
        from sanity_check import assert_snapshot_is_clean
        try:
            assert_snapshot_is_clean(pd.read_csv(BASKET_SNAPSHOT_CSV))
        except AssertionError as e:
            raise SystemExit(f"ABORT: regenerated snapshot failed privacy guard ({e}) "
                             f"— not safe to commit")
        transactions = load_transactions_from_snapshot()
        untracked = pd.DataFrame()   # manual-fund rows are not in the snapshot
    elif source == "snapshot":
        print(f"Loading transactions from {BASKET_SNAPSHOT_CSV} (--from-snapshot)")
        transactions = load_transactions_from_snapshot()
    else:
        print(f"Loading transactions from {TRANSACTIONS_CSV}")
        transactions = load_transactions()
    if not watchlist_only:
        n_txns = len(transactions)
        n_buys = int((transactions.action == "BUY").sum())
        n_sells = int((transactions.action == "SELL").sum())
        print(f"  {n_txns} transactions ({n_buys} buys, {n_sells} sells) across "
              f"{transactions.ticker.nunique()} tickers")

    watchlist = load_watchlist()
    if not watchlist.empty:
        print(f"Watchlist: {len(watchlist)} ticker(s) from {WATCHLIST_CSV.name}")

    txn_tickers = set(transactions.ticker.unique().tolist())
    watch_tickers = set(watchlist.ticker.tolist()) if not watchlist.empty else set()
    ticker_list = sorted(txn_tickers | watch_tickers)
    print(f"Pulling {len(ticker_list)} tickers from yfinance (native currencies)"
          f" — {len(txn_tickers)} held + {len(watch_tickers - txn_tickers)} watch-only...")
    # One yfinance batch returns full OHLCV; we cache it for ATR/Volume metrics
    # and derive the close-only frame the rest of the pipeline already consumes.
    ohlcv_native, ohlcv_failed, retries_recovered = download_ohlcv(ticker_list)
    if ohlcv_native.empty:
        prices_native = pd.DataFrame()
    else:
        prices_native = ohlcv_native.xs("Close", axis=1, level=1).copy()
    print(f"Got native prices: {prices_native.shape[0]} rows x {prices_native.shape[1]} tickers")

    print(f"Pulling benchmark {BENCHMARK}...")
    bench_native = download_benchmark()
    print(f"Pulling Nasdaq overlay {BENCHMARK2}...")
    nasdaq_native = download_benchmark(BENCHMARK2)

    CACHE_PARQUET.parent.mkdir(parents=True, exist_ok=True)
    try:
        prices_native.to_parquet(CACHE_PARQUET)
        if not ohlcv_native.empty:
            try:
                ohlcv_native.to_parquet(OHLCV_CACHE)
                print(f"Cached OHLCV to {OHLCV_CACHE}")
            except Exception as e:
                print(f"WARN couldn't cache OHLCV: {e}", file=sys.stderr)
        if not bench_native.empty:
            bench_native.to_frame().to_parquet(BENCHMARK_CACHE)
        if not nasdaq_native.empty:
            nasdaq_native.to_frame().to_parquet(BENCHMARK2_CACHE)
        print(f"Cached native prices to {CACHE_PARQUET}")
    except ImportError:
        prices_native.to_csv(CACHE_PARQUET.with_suffix(".csv"))

    meta_cache = load_meta_cache()
    meta, meta_failed = fetch_meta(list(prices_native.columns), meta_cache)

    # Determine which FX pairs we need (every distinct non-base currency in the
    # universe + the benchmark currency).
    needed_ccys = set()
    for tkr in prices_native.columns:
        ccy = ticker_currency(meta, tkr)
        if ccy != BASE_CCY:
            needed_ccys.add(ccy)
    if BENCHMARK_CCY != BASE_CCY:
        needed_ccys.add(BENCHMARK_CCY)
    fx_pairs = sorted(f"{c}{BASE_CCY}=X" for c in needed_ccys)
    print(f"FX pairs needed: {fx_pairs or '(none)'}")
    fx = download_fx(fx_pairs)
    if not fx.empty:
        try:
            fx.to_parquet(FX_CACHE)
            print(f"Cached FX to {FX_CACHE}")
        except Exception as e:
            print(f"WARN couldn't cache FX: {e}", file=sys.stderr)

    # Blank rows Yahoo returned in the wrong unit. The parquet caches above keep
    # the raw feed: nothing in the build reads them back.
    ohlcv_native, bad_rows = drop_bad_price_rows(ohlcv_native, meta, fx)
    if bad_rows:
        prices_native = ohlcv_native.xs("Close", axis=1, level=1).copy()
        print(f"Dropped {len(bad_rows)} wrong-unit price row(s): "
              + ", ".join(f"{t} {d.date()}" for t, d in bad_rows))

    # Convert to base currency
    prices = convert_to_base(prices_native, meta, fx, base=BASE_CCY)
    bench_meta = pd.DataFrame({"currency": [BENCHMARK_CCY]}, index=[BENCHMARK])
    bench_df = convert_to_base(bench_native.to_frame(name=BENCHMARK), bench_meta, fx, base=BASE_CCY) \
               if not bench_native.empty else pd.DataFrame()
    bench = bench_df[BENCHMARK] if not bench_df.empty else pd.Series(dtype=float)
    nasdaq_meta = pd.DataFrame({"currency": [BENCHMARK2_CCY]}, index=[BENCHMARK2])
    nasdaq_df = convert_to_base(nasdaq_native.to_frame(name=BENCHMARK2), nasdaq_meta, fx, base=BASE_CCY) \
                if not nasdaq_native.empty else pd.DataFrame()
    nasdaq_b = nasdaq_df[BENCHMARK2] if not nasdaq_df.empty else pd.Series(dtype=float)

    if watchlist_only:
        transactions = _synthesize_watchlist_transactions(watchlist, prices)
        print(f"  synthesized {len(transactions)} watchlist tickers as equal-weight "
              f"positions (tracked from each ticker's window start)")
        watchlist = watchlist.iloc[0:0]   # rendered as the basket, not a separate panel

    returns = build_positions(transactions, prices)
    returns_native = build_positions(transactions, prices_native)
    print(f"Built {len(returns)} positions (base={BASE_CCY}) — "
          f"{int((returns.status == 'open').sum())} open, "
          f"{int((returns.status == 'closed').sum())} closed")

    basket = compute_basket_mtm_series(transactions, prices)
    if not demo and not watchlist_only:
        validate_build_invariants(basket, prices_native, returns)
    print(f"Basket series ({BASE_CCY}): {len(basket)} daily points "
          f"(range {basket.min():+.2f} to {basket.max():+.2f})")

    first_purchase = pd.Timestamp(transactions[transactions.action == "BUY"].date.min())
    bench_series = compute_benchmark_series(bench, first_purchase)
    print(f"Benchmark {BENCHMARK} series ({BASE_CCY}): {len(bench_series)} points")
    nasdaq_series = compute_benchmark_series(nasdaq_b, first_purchase)
    print(f"Nasdaq {BENCHMARK2} series ({BASE_CCY}): {len(nasdaq_series)} points")

    contrib = compute_contributors(returns)
    if not contrib.empty:
        print(f"Contributors: top {contrib.iloc[0].name} ({contrib.iloc[0].contribution_pp:+.2f} pp), "
              f"worst {contrib.iloc[-1].name} ({contrib.iloc[-1].contribution_pp:+.2f} pp)")
    else:
        print("Contributors: none (no open positions)")

    # Listing currency, like RSI / 52-week range / moving averages beside it: in
    # pounds, a weaker pound alone turned downtrends into "near 12M high".
    signals = compute_signals(prices_native)
    sig_counts = signals.signal.value_counts()
    print(f"Signals: {dict(sig_counts.head(5))}")

    # Quant signals (modal sub-row): 200d distance / ATR / RSI / 52w pos / Volume.
    # Derived from native OHLCV so ATR uses real H/L; ATR is then converted to
    # GBP using the same FX series the rest of the dashboard already uses.
    quant_metrics = compute_quant_metrics(ohlcv_native, fx, meta) \
        if not ohlcv_native.empty else pd.DataFrame()
    if not quant_metrics.empty:
        print(f"Quant metrics: {len(quant_metrics)} tickers (SMA200 / ATR / RSI / 52w / Volume)")

    # Analyst data: fetched for every tracked ticker (open + closed) so the
    # main table can surface target/upside/rec for all rows. The 7-day TTL
    # means typical builds refresh nothing — only ~one batch fetch per week.
    # `analyst_candidates` still drives the "Re-entry ideas" panel, which is
    # closed-positions-only ("should I buy back in?").
    # v2.7: include watch-only names so the enriched watchlist can show Street
    # upside + news cites (they already have technicals via signals/quant_metrics).
    all_fetch_tickers = sorted(set(returns.index.tolist()) | watch_tickers)
    analyst_candidates = sorted(returns[returns.status == "closed"].index.tolist()) \
        if not returns.empty else []
    analyst_cache = load_analyst_cache()
    if demo:
        # Demo keeps the simple "snapshot the cache before fetch overwrites it"
        # diff -- its rating moves are illustrative, not tracked over time.
        snapshot_prior_analyst()
    if all_fetch_tickers:
        analyst, analyst_failed = fetch_analyst_data(all_fetch_tickers, analyst_cache)
    else:
        analyst, analyst_failed = analyst_cache, set()
    # v2.8 rating-moves baseline. Real build: a rolling ~2-week window selected
    # from a committed analyst-snapshot history (survives stateless CI, unlike the
    # old mtime-based prior). Demo: the last-build prior cache.
    rating_baseline_date = None
    rating_baseline_seeded = False
    if not demo:
        _today = pd.Timestamp(datetime.now(timezone.utc).date())
        seed_rating_history(PRIOR_ANALYST_CACHE, _today)   # cold-start backfill
        _hist = append_analyst_history(analyst, _today)
        rating_baseline_date, _baseline_df = select_rating_baseline(_hist, _today)
        rating_baseline_seeded = rating_baseline_is_seeded(rating_baseline_date)
        rating_moves = compute_rating_moves(None, analyst, prior_df=_baseline_df)
    else:
        rating_moves = compute_rating_moves(PRIOR_ANALYST_CACHE, analyst)
    rating_prior_exists = ((rating_baseline_date is not None) if not demo
                           else PRIOR_ANALYST_CACHE.exists())
    if rating_moves:
        _since = (f" since {rating_baseline_date.date()}"
                  if rating_baseline_date is not None else "")
        print(f"Rating moves: {len(rating_moves)} material moves{_since}")
    elif not demo and rating_baseline_date is None:
        print("Rating moves: building history -- the 2-week window fills in over the next fortnight")

    # From here on upside is measured from the latest close, not from the price
    # saved with the (up to a week old) analyst row. Caches/history stay as fetched.
    analyst = with_latest_prices(analyst, prices_native)

    # Per-ticker news: same 7-day TTL pattern as analyst cache. Most builds
    # reuse the parquet; a fresh fetch happens roughly once per week per ticker.
    ticker_news_cache = load_ticker_news_cache()
    if all_fetch_tickers:
        ticker_news, news_failed = fetch_ticker_news(all_fetch_tickers, ticker_news_cache)
    else:
        ticker_news, news_failed = ticker_news_cache, set()

    # Industry outlook universe — loaded from universe.csv, cached with 30-day
    # TTL so daily builds reuse and only ~once a month does this run a fresh
    # yfinance batch for ~100 large-caps.
    universe_tickers = load_universe()
    if universe_tickers:
        # Reuse the freshly-updated meta_cache so newly-fetched universe meta
        # entries persist into the same meta.csv as the portfolio.
        meta_cache_for_universe = load_meta_cache()
        universe_outlook = with_latest_prices(
            fetch_universe_outlook(universe_tickers, meta_cache_for_universe), prices_native)
    else:
        universe_outlook = pd.DataFrame()

    dead_feeds: list[str] = []
    news_items = fetch_news(dead=dead_feeds)

    # In demo mode we inline SortableJS so the standalone demo.html works when
    # opened directly from disk (no vendor/ adjacent). Real builds keep the
    # external <script src="vendor/Sortable.min.js"> reference.
    sortable_inline_js: str | None = None
    if demo and SORTABLE_VENDOR.exists():
        sortable_inline_js = SORTABLE_VENDOR.read_text(encoding="utf-8")

    # T10: unusual-volume chips near the hero subtitle. Filter to open
    # positions where today's volume is >2x the 63-day average AND the
    # latest-day move is non-trivial (|move| > 1%). Sorted by abs(move),
    # capped at 3 pills (more would clutter the hero).
    unusual_vol = []
    if not quant_metrics.empty and not prices.empty and not returns.empty and len(prices.index) >= 2:
        open_tkrs = set(returns[returns.status == "open"].index.tolist())
        for tkr in quant_metrics.index:
            if tkr not in open_tkrs or tkr not in prices.columns:
                continue
            vr = quant_metrics.loc[tkr, "vol_ratio"]
            if pd.isna(vr) or float(vr) <= 2.0:
                continue
            # v1.8.1 B1: use each ticker's last 2 VALID prices instead of the
            # global index endpoints. When the build runs on a weekend/holiday
            # (latest_date = Sunday today) the latest row is NaN for US tickers
            # so the global-endpoint version silently dropped every match.
            s = prices[tkr].dropna()
            if len(s) < 2:
                continue
            last_px = float(s.iloc[-1])
            prev_px = float(s.iloc[-2])
            if not (last_px > 0 and prev_px > 0):
                continue
            daily_pct = (last_px / prev_px - 1) * 100
            if abs(daily_pct) <= 1:
                continue
            unusual_vol.append({
                "ticker":    str(tkr),
                "daily_pct": float(daily_pct),
                "vol_ratio": float(vr),
            })
        unusual_vol.sort(key=lambda x: abs(x["daily_pct"]), reverse=True)
        unusual_vol = unusual_vol[:3]
        if unusual_vol:
            print(f"Unusual volume: {len(unusual_vol)} open name(s) on >2x vol with >1% move")

    # Build-health: union of every fetcher's failed-ticker set so the footer
    # surfaces silent yfinance failures that would otherwise hide in stderr.
    # "attempted" is the held+watch universe (OHLCV is the gate — anything
    # missing here cascades). Meta/analyst/news failures are extra colour.
    all_failed = ohlcv_failed | meta_failed | analyst_failed | news_failed
    # v1.9 D1: split the count so the footer matches the basket size users see
    # elsewhere on the page. "attempted" is the full fetch (held + watch); the
    # extra `held` / `watch_only` fields let the footer render the breakdown
    # clearly ("185 held + 2 watch") rather than a confusing total.
    n_watch_only = len(watch_tickers - txn_tickers)
    n_held = len(ticker_list) - n_watch_only
    build_health = {
        "attempted": len(ticker_list),
        "succeeded": len(ticker_list) - len(ohlcv_failed),
        "n_held": n_held,
        "n_watch_only": n_watch_only,
        "failed": sorted(all_failed),
        "retries_recovered": retries_recovered,
        "build_seconds": int(time.time() - t0),
    }
    print(f"Build health: {build_health['succeeded']}/{build_health['attempted']} OK, "
          f"{retries_recovered} retry-recovered, {build_health['build_seconds']}s")
    if all_failed:
        print(f"  failed: {', '.join(sorted(all_failed))}")

    # v2.3 Market expectations: prediction-market sentiment. Live fetch only on
    # the real (local) build; demo/CI renders from the committed cache so the
    # daily cron makes no Kalshi/Polymarket calls.
    pred_themes = load_prediction_themes()
    if not demo and pred_themes:
        snapshot_prior_predictions()
        pred_current = fetch_predictions(pred_themes)
        if pred_current:
            save_predictions_cache(pred_current)
    else:
        pred_current = load_predictions_cache()
    pred_prior = load_predictions_cache(PRIOR_PREDICTIONS_CACHE)
    prediction_rows = compute_prediction_moves(pred_prior, pred_current)
    # v3.0 #6: drop far-dated markets (resolve > ~3 months out) so the panel
    # stays relevant; evaluated at render time so the window stays current.
    # Tail-risk/geopolitical themes (predictions.csv horizon=keep) are exempt —
    # they're live, market-moving risks now even when they resolve at year-end.
    # Derive the exempt set from the theme config so it also rescues cached
    # records that predate the horizon_exempt field (matched by theme label).
    _pred_exempt = {t["theme"] for t in pred_themes if t.get("horizon_exempt")}
    prediction_rows = filter_predictions_horizon(prediction_rows,
                                                 exempt_themes=_pred_exempt)
    if prediction_rows:
        print(f"Market expectations: {len(prediction_rows)} markets "
              f"({'live' if not demo else 'cached'})")

    # v3.7 AI build-out: cohort statements upserted into a committed history (live
    # build only; the demo reads the stored history, like predictions read their cache).
    ai_capex_history = load_ai_capex_history()
    if not demo:
        _ai_fresh = fetch_ai_capex_statements()
        if not _ai_fresh.empty:
            ai_capex_history = merge_ai_capex_history(ai_capex_history, _ai_fresh)
            save_ai_capex_history(ai_capex_history)
    print(f"AI build-out: {ai_capex_history['ticker'].nunique() if not ai_capex_history.empty else 0} "
          f"cohort companies, {len(ai_capex_history)} quarter rows "
          f"({'live' if not demo else 'stored'})")
    if not demo:   # demo reads caches, so only the live build can judge sources
        for _w in source_health_warnings(
                news_items, pred_current, pred_themes, _ai_fresh,
                ticker_news=ticker_news, news_tickers=all_fetch_tickers,
                news_failed=news_failed, dead_feeds=dead_feeds):
            print(f"::warning title=Source health::{_w}")

    # v2.2 Big Brain: universe discovery lane (shortlist + deepen)
    bb_universe_obs = []
    auto_value_rows = None          # v3.0 #5: value_rows shared with render_html
    auto_tickers: list[str] = []
    try:
        held_sold = set(returns.index.tolist()) if not returns.empty else set()
        bb_shortlist = _bb_universe_shortlist(universe_outlook, exclude=held_sold, n=40)
        if bb_shortlist:
            bb_q, bb_sig, bb_news, bb_ohlcv = _bb_deepen_universe(bb_shortlist, meta, fx)
            if not bb_ohlcv.empty:
                _bb_px = bb_ohlcv.xs("Close", axis=1, level=1)
                universe_outlook = with_latest_prices(universe_outlook, _bb_px)
                analyst = with_latest_prices(analyst, _bb_px)   # rows cached before
            bb_sector_avg = _bb_sector_avg_returns(returns, meta, prices_native)
            bb_universe_obs = _bb_build_universe_observations(
                bb_shortlist, bb_q, bb_sig, None, bb_news,
                sector_avg=bb_sector_avg, outlook=universe_outlook)
            print(f"Big Brain: {len(bb_shortlist)} universe shortlisted, "
                  f"{len(bb_universe_obs)} idea candidates")
            # v3.0 #5: auto-watchlist — names flagged by BOTH the value screen and
            # Big Brain. Reuse the BB-deepen OHLCV/quant/news + universe analyst
            # (already in memory) so these get full-parity cards with no extra fetch.
            bb_idea_set = {o.get("ticker") for o in bb_universe_obs}
            auto_value_rows = build_value_screen(universe_outlook, log_tickers=txn_tickers,
                                                 bb_idea_tickers=bb_idea_set)
            auto_tickers = select_auto_watchlist(auto_value_rows, watch_tickers)
            if auto_tickers and not bb_ohlcv.empty:
                bb_close = bb_ohlcv.xs("Close", axis=1, level=1)
                keep = [t for t in auto_tickers if t in bb_close.columns]
                if keep:
                    meta, _ = fetch_meta(keep, meta)          # industry label + currency
                    add_native = bb_close[keep].dropna(how="all")
                    add_base = convert_to_base(add_native, meta, fx, base=BASE_CCY)
                    new_n = [c for c in keep if c not in prices_native.columns]
                    new_b = [c for c in keep if c not in prices.columns]
                    if new_n:
                        prices_native = pd.concat([prices_native, add_native[new_n]], axis=1)
                    if new_b:
                        prices = pd.concat([prices, add_base[new_b]], axis=1)
                    if bb_q is not None and not bb_q.empty:
                        q_add = bb_q.loc[bb_q.index.intersection(keep)]
                        q_add = q_add[~q_add.index.isin(quant_metrics.index)]
                        if not q_add.empty:
                            quant_metrics = pd.concat([quant_metrics, q_add])
                    if bb_news is not None and not bb_news.empty and ticker_news is not None:
                        n_add = bb_news.loc[bb_news.index.intersection(keep)]
                        n_add = n_add[~n_add.index.isin(ticker_news.index)]
                        if not n_add.empty:
                            ticker_news = pd.concat([ticker_news, n_add])
                    acols = [c for c in ("target_mean", "current_price",
                                         "recommendation", "num_analysts")
                             if c in universe_outlook.columns]
                    if acols and analyst is not None:
                        a_add = universe_outlook.loc[
                            universe_outlook.index.intersection(keep), acols]
                        a_add = a_add[~a_add.index.isin(analyst.index)]
                        if not a_add.empty:
                            analyst = pd.concat([analyst, a_add])
                    print(f"Auto-watchlist: {len(keep)} Value/BB name(s): {', '.join(keep)}")
    except Exception as e:
        print(f"WARN Big Brain universe lane skipped: {e}", file=sys.stderr)

    # v3.3 Shockwave: per-name 2-factor sensitivities, native prices against the
    # indices in dollars. NOT bench / nasdaq_b: those are converted to the base
    # currency, which mixes the dollar into the market betas (it has its own slider).
    stress_factors = compute_stress_factors(prices_native, bench_native, nasdaq_native,
                                            meta, returns)
    # v3.12 hedge lens: daily-reset -1x/-3x decay on the same raw index prices.
    hedge_decay = {"spx": inverse_fund_decay(bench_native),
                   "ndx": inverse_fund_decay(nasdaq_native)}

    # v3.4 #2: record today's non-owned signal flags (real builds only) and load
    # the rolling history for the Signal-stacking panel. Demo reads only.
    _ss_open = set(returns[returns.status == "open"].index) \
        if not returns.empty else set()
    if not demo:
        _bb_ideas = {o.get("ticker") for o in (bb_universe_obs or []) if o.get("ticker")}
        _vs_pass = {r["ticker"] for r in (auto_value_rows or [])
                    if r.get("passed") and r.get("ticker")}
        _flagged = {
            "BB": [t for t in _bb_ideas if t not in _ss_open],
            "VS": [t for t in _vs_pass if t not in _ss_open],
            "RI": [t for t in reentry_signal_names(analyst_candidates, analyst)
                   if t not in _ss_open],
            "RM": [m["ticker"] for m in (rating_moves or [])
                   if _is_rm_upgrade(m) and m.get("ticker") not in _ss_open],
        }
        signal_history = record_signal_history(
            _flagged, pd.Timestamp(datetime.now(timezone.utc).date()))
        print(f"Signal stacking: recorded "
              f"{sum(len(v) for v in _flagged.values())} flags across 4 sources")
    else:
        signal_history = (pd.read_parquet(SIGNAL_HISTORY)
                          if SIGNAL_HISTORY.exists()
                          else pd.DataFrame(columns=["date", "ticker", "source"]))

    html = render_html(returns, prices, meta, basket, bench_series, contrib, transactions,
                       signals, prices_native, returns_native, untracked=untracked,
                       watchlist=watchlist, news_items=news_items, analyst=analyst,
                       analyst_candidates=analyst_candidates, fx=fx,
                       universe_outlook=universe_outlook,
                       quant_metrics=quant_metrics,
                       ticker_news=ticker_news,
                       demo_mode=_is_sample_build(demo, source),
                       watchlist_only=watchlist_only,
                       sortable_inline_js=sortable_inline_js,
                       build_health=build_health,
                       rating_moves=rating_moves,
                       prior_analyst_exists=rating_prior_exists,
                       rating_baseline_date=rating_baseline_date,
                       rating_baseline_seeded=rating_baseline_seeded,
                       unusual_vol=unusual_vol,
                       bb_universe_obs=bb_universe_obs,
                       prediction_rows=prediction_rows,
                       nasdaq_series=nasdaq_series,
                       value_rows=auto_value_rows,
                       auto_tickers=auto_tickers,
                       stress_factors=stress_factors,
                       hedge_decay=hedge_decay,
                       signal_history=signal_history,
                       ai_capex_history=ai_capex_history)

    out_path = DEMO_OUT_HTML if demo else OUT_HTML
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    print(f"Wrote {out_path} ({out_path.stat().st_size/1024:.1f} KB)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Build the stocks dashboard. Default writes docs/index.html "
                    "using log.xlsx if present; --demo writes a self-contained "
                    "demo.html using transactions.csv only."
    )
    parser.add_argument("--demo", action="store_true",
                        help="Force the standalone demo build (repo-root "
                             "demo.html, transactions.csv, inlined SortableJS).")
    parser.add_argument("--weight", choices=["equal", "value"], default=None,
                        help="Position weighting: 'equal' (default, one unit per "
                             "position) or 'value' (capital-weighted by real share "
                             "quantities). Overrides the WEIGHT_MODE env var.")
    parser.add_argument("--watchlist-only", action="store_true",
                        help="Build from watchlist.csv only (no positions): each "
                             "ticker is tracked equal-weight from its window start. "
                             "Lets someone use the dashboard with zero trade history.")
    parser.add_argument("--from-snapshot", action="store_true",
                        help="Render docs/index.html from the committed "
                             "basket.snapshot.csv (CI publish path; no log.xlsx).")
    parser.add_argument("--export-snapshot", action="store_true",
                        help="Fast path after a trade: regenerate basket.snapshot.csv "
                             "from log.xlsx and exit (no full build, no network). "
                             "Then commit basket.snapshot.csv and push; CI republishes.")
    args = parser.parse_args()
    if args.weight:
        WEIGHT_MODE = args.weight   # module-level rebind; functions read this global
    if args.export_snapshot:
        if not LOG_XLSX.exists():
            print(f"--export-snapshot needs {LOG_XLSX.name} (author-only); nothing to do.")
            sys.exit(1)
        _txns, _ = load_transactions_from_log()
        snap = write_basket_snapshot(_txns)
        # Privacy guard BEFORE the author commits the public file. CI runs the
        # same check, but only after this snapshot would already be pushed — so
        # catch a regressed export here, where a leak can still be stopped.
        from sanity_check import assert_snapshot_is_clean
        try:
            assert_snapshot_is_clean(pd.read_csv(BASKET_SNAPSHOT_CSV))
        except AssertionError as e:
            print(f"ABORT: snapshot failed privacy guard ({e}). NOT safe to commit.",
                  file=sys.stderr)
            sys.exit(2)
        print(f"Snapshot regenerated ({len(snap)} rows, privacy guard passed). Next:\n"
              f"  git add basket.snapshot.csv\n"
              f"  git commit -m \"trade update\"\n"
              f"  git push        # CI rebuilds + republishes")
        sys.exit(0)
    main(demo=args.demo, watchlist_only=args.watchlist_only,
         from_snapshot=args.from_snapshot)
