"""v3.13.1: a failed news fetch must not erase saved headlines, and dead news
sources must be reported. Yahoo retired the address yfinance 1.4.0 used in
October 2026; every stock then failed, and each failure overwrote good rows."""
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

import build

ROOT = Path(__file__).resolve().parent.parent
NOW = pd.Timestamp.now(tz="UTC")
ITEM = [{"title": "Old", "link": "https://x.test/1", "publisher": "P", "published": ""}]
RAW = [{"content": {"title": "New", "canonicalUrl": {"url": "https://x.test/2"},
                    "provider": {"displayName": "Q"}, "pubDate": "2026-12-30T10:00:00Z"}}]


def _cache(**rows):
    return pd.DataFrame([{"ticker": t, "items_json": json.dumps(i),
                          "fetched_at": NOW - pd.Timedelta(days=age)}
                         for t, (i, age) in rows.items()]).set_index("ticker")


@pytest.fixture
def yahoo(monkeypatch, tmp_path):
    """yahoo(reply) makes every Ticker(t).news return or raise `reply`."""
    monkeypatch.setattr(build, "TICKER_NEWS_CACHE", tmp_path / "data" / "news.parquet")
    asked = []

    def use(reply):
        class T:
            def __init__(self, t):
                asked.append(t)

            @property
            def news(self):
                if isinstance(reply, Exception):
                    raise reply
                return reply
        monkeypatch.setattr(build, "yf", SimpleNamespace(Ticker=T))
        return asked
    return use


def _items(df, t):
    return json.loads(df.loc[t, "items_json"])


def test_failed_fetch_keeps_saved_headlines_and_retries_next_build(yahoo):
    asked = yahoo(RuntimeError("404"))
    out, failed = build.fetch_ticker_news(["AAA", "BBB"], _cache(AAA=(ITEM, 8)))
    assert failed == {"AAA", "BBB"}
    assert _items(out, "AAA") == ITEM
    assert "BBB" not in out.index            # nothing saved, so it is asked again
    build.fetch_ticker_news(["AAA", "BBB"], build.load_ticker_news_cache())
    assert sorted(asked) == ["AAA", "AAA", "BBB", "BBB"]


def test_empty_reply_does_not_erase_saved_headlines(yahoo):
    yahoo([])
    out, failed = build.fetch_ticker_news(["AAA", "FUND"], _cache(AAA=(ITEM, 8)))
    assert _items(out, "AAA") == ITEM and "AAA" in failed
    assert _items(out, "FUND") == [] and "FUND" not in failed


def test_headlines_are_dropped_after_a_month_of_failures(yahoo):
    yahoo(RuntimeError("404"))
    out, _ = build.fetch_ticker_news(["AAA"], _cache(AAA=(ITEM, build.TICKER_NEWS_KEEP_DAYS + 1)))
    assert "AAA" not in out.index


def test_empty_rows_are_asked_again_after_a_day_full_rows_after_a_week(yahoo):
    asked = yahoo(RAW)
    out, _ = build.fetch_ticker_news(["EMPTY", "FULL", "OLD"],
                                     _cache(EMPTY=([], 2), FULL=(ITEM, 2), OLD=(ITEM, 8)))
    assert sorted(asked) == ["EMPTY", "OLD"]
    assert _items(out, "EMPTY")[0]["title"] == "New" and _items(out, "FULL") == ITEM


def test_other_tickers_rows_survive(yahoo):
    yahoo(RuntimeError("404"))
    out, _ = build.fetch_ticker_news(["AAA"], _cache(AAA=(ITEM, 8), ZZZ=(ITEM, 1)))
    assert set(out.index) == {"AAA", "ZZZ"}


def _health(**kw):
    return build.source_health_warnings([{"title": "x"}], [], [], pd.DataFrame({"a": [1]}), **kw)


def test_health_reports_stock_news_outage_and_low_coverage():
    names = [f"T{i}" for i in range(40)]
    full, empty = _cache(**{t: (ITEM, 1) for t in names}), _cache(**{t: ([], 1) for t in names})
    assert _health(ticker_news=full, news_tickers=names, news_failed=set()) == []
    assert _health(ticker_news=full, news_tickers=names, news_failed={"T1"}) == []
    assert "Stock news" in _health(ticker_news=full, news_tickers=names, news_failed=set(names[:12]))[0]
    assert "Stock news" in _health(ticker_news=empty, news_tickers=names, news_failed=set())[0]


def test_health_names_each_dead_or_stale_feed():
    w = _health(dead_feeds=["Yahoo Finance"])
    assert len(w) == 1 and "Yahoo Finance" in w[0]


def _feed(n, days, prefix):
    t = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=days)).timetuple()
    return SimpleNamespace(entries=[{"title": f"{prefix}{i}", "link": f"https://{prefix}.test/{i}",
                                     "published_parsed": t} for i in range(n)])


def test_market_headlines_mix_sources_and_report_dead_ones(monkeypatch):
    import feedparser
    feeds = {"u1": _feed(20, 0, "a"), "u2": _feed(20, 1, "b"), "u3": _feed(0, 0, "c"), "u4": _feed(9, 400, "d")}
    monkeypatch.setattr(build, "NEWS_FEEDS", [("A", "u1"), ("B", "u2"), ("C", "u3"), ("D", "u4")])
    monkeypatch.setattr(feedparser, "parse", lambda u: feeds[u])
    dead = []
    out = build.fetch_news(12, dead=dead)
    got = [x["source"] for x in out]
    assert dead == ["C", "D"] and "D" not in got
    assert len(out) == 12 and got.count("B") >= build.NEWS_MAX_PER_SOURCE
    assert [x["published"] for x in out] == sorted((x["published"] for x in out), reverse=True)


def test_retired_feeds_are_gone():
    dead = r"news/rssindex|rss/topstories|mw_marketpulse|mw_realtimeheadlines"
    assert not re.search(dead, " ".join(u for _, u in build.NEWS_FEEDS))
    assert not re.search(dead, (ROOT / "worker" / "index.js").read_text(encoding="utf-8"))


def test_patched_brotli_versions_stay_pinned():
    lock = (ROOT / "requirements-ci.txt").read_text(encoding="utf-8")
    v = lambda n: tuple(int(x) for x in re.search(rf"^{n}==([\d.]+)", lock, re.M)[1].split("."))
    assert v("pyarrow") >= (26, 0, 1) and v("curl-cffi") >= (0, 17, 0) and v("yfinance") >= (1, 8, 0)
