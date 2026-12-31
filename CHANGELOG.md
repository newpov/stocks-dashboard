# Changelog

A high-level history of features shipped to the dashboard. Format loosely
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); version
numbers are author-tagged milestones, not strict semver.

Dates are reconstructed from the public [Actions history](https://github.com/newpov/stocks-dashboard/actions),
with each version representing one substantive feature push (daily bot
rebuilds are excluded).

The dashboard had ~8 internal iterations privately before the first
public push; **v1.0 reflects that already-mature initial state** rather
than a barely-working prototype.

---

## v3.13.1 — Security update, and the news is back · 31 December 2026

### Security
- **`pyarrow` 26.0.1 and `curl_cffi` 0.17+.** Both carry their own copy of the
  Brotli decoder affected by CVE-2026-111497. The dashboard's own files don't
  use Brotli, but downloads can. `curl_cffi` isn't covered by the GitHub alert,
  so it now has a minimum version of its own, and a test keeps both in place.

### Fixed
- **Stock news had been empty since October.** Yahoo retired the address that
  `yfinance` 1.4.0 used. Now on 1.8.0, which uses the new one. Prices and
  analyst figures are the same with both versions.
- **A failed fetch no longer erases saved headlines.** It used to replace them
  with an empty list and wait a week before trying again. Saved headlines now
  stay for up to 30 days, and the stock is asked again on the next build.
- **Market headlines came from one source.** Yahoo's feed had closed. The panel
  now mixes Yahoo Finance, CNBC and MarketWatch, with up to four from each
  first. Three of the live-news worker's five feeds had closed or stopped
  updating, and were replaced.

### Added
- **Warnings when news goes quiet.** A build now reports a closed or stale feed,
  and an outage in the per-stock news.

---

## v3.13 — Data fixes: a full check of the page's figures · 27 December 2026

### Fixed
- **Analyst upside was measured from an old price.** Targets are cached for a
  week together with that day's share price, and "vs target" used the saved
  price. A stock that had moved since could show the wrong size, or even the
  wrong sign. Upside is now measured from the latest close wherever the build
  has one: holdings, watchlist, exit strategy, average upside, Big Brain and
  the auto-watchlist. Names that are only in the 500-stock universe keep the
  price from the weekly refresh.
- **Upside on pence-quoted UK stocks in Re-entry ideas** divided the target by
  100 but not the price, so it read about −99% and those names sorted last.
  Big Brain compared some targets with a price in a different currency.
- **Wrong-unit price rows.** The feed sometimes returns one day of a UK listing
  in dollars, or in pounds instead of pence, which showed up as a jump of about
  30% and straight back. Rows that match one of those two mix-ups and revert are
  now dropped; genuine moves are kept.
- **Shockwave overstated falls for volatile names.** Sensitivities were added
  up, which put some stocks at −90% or worse in an ordinary tech correction.
  Falls now compound. Against the 2022, 2025 and August 2024 sell-offs this fits
  as well as before or slightly better, and the basket figure moves by up to six
  points. Gains are still linear. The market / tech / FX split always adds up
  to the move shown.
- **The Doctor missed things.** Its "take profit" check and its "losses cluster
  in one sector" check looked for columns that don't exist, so neither could
  ever fire. The exit pick went to the first qualifying name alphabetically, not
  the biggest loss, and "Grow" could suggest a stock already held.
- **Stress-test sensitivities** were fitted against the indices converted to
  pounds, although the dollar has its own slider. They now use the indices in
  dollars. Preset results move by one to three points; the hedge lens's market
  and inverse-fund figures change more.
- **Signal stacking counted every sold name every day** as a re-entry signal and
  listed ties alphabetically. A sold name now needs a buy rating and 25%+ upside,
  and ties go to the names with the most flags.
- **Big Brain compared different periods**: a stock's 12-month return against
  the return since each holding was bought. Both are now 12 months, and a stock
  that is falling is no longer "the one you're missing". The "#1 weight" tag is
  gone under equal weight, where every holding ties for first.
- **Market expectations showed moves that never happened** when a theme switched
  to another threshold or week ("above 4.1%" to "above 3.9%"). A change is now
  shown only for the same question, and tiny odds read "<1%" instead of "0%".
- **Rating moves** treated a blank rating in the feed as coverage dropped or
  started. More than half of the listed rating changes were these blanks.
- **Technical signals** were computed on prices in pounds, so a weaker pound
  could turn a downtrend into "near 12M high". They now use the listing currency.
- Average analyst upside also shows the median, volatile names no longer get a
  stop below zero, and the hero's "not owned" industry markers skip every
  industry held.

---

## v3.12 — Shockwave "hedge lens" · 21 November 2026

Short-side phase B (phase A was the v3.10 Bear watch).

### Added
- **Hedge lens in Shockwave** (expand it under the projected move). It shows
  how much of a −1× S&P 500 fund and a −1× Nasdaq-100 fund would offset the
  basket's fitted market and tech sensitivities, then, for whichever scenario
  is selected, the move unhedged vs hedged, plus the same if markets move the
  other way (a hedge gives up the upside too). The summary line updates live
  ("−27% → −5% hedged").
- **The hedge never turns into a bet.** The Nasdaq fund covers the tech tilt
  only up to the basket's market sensitivity, so the funds offset the market
  exactly once; any extra tech tilt is shown as left unhedged. (Covering it
  all would have left a tech-heavy basket net short, "hedged" +31% in a crash.)
  Funds are assumed priced in your currency, so the hedge carries no dollar bet.
- **Leveraged-fund decay from real prices:** over the last ~3 months of daily
  S&P and Nasdaq closes, what a daily-reset −3× fund actually returned vs the
  naive −3× of the move (e.g. Nasdaq −10%: the fund +22%, not +30%).
- Risk note: illustration, not advice; daily resets, fees, lost upside.

### Fixed
- Shockwave's headline figure and the Doctor's diagnosis line used a
  hard-coded serif font; they now follow the theme (serif only in Classic).
- Shockwave's advice line read "~4years": the code stripped every space from
  "~4 years" rather than just the leading "~".
- On phones, the hero chart's "FY25/26 +x%" stat no longer overprints the
  dashed fiscal-year marker's label; a marker that falls inside the stat's
  space drops its label one line below.
- **Every palette now meets the 4.5:1 small-text contrast minimum.** Only the
  default did in v3.11; Soft Dark, Light, Amber and Classic grey labels were
  3.0-4.1:1 and are now lightened (darkened on Light) just enough, keeping
  each palette's hue.

### Privacy
- **Fonts are self-hosted.** The page no longer loads Google Fonts, which sent
  every visitor's IP address to Google. Inter, Geist Mono, Geist, Anton and
  Instrument Serif (Latin subset, ~156 KB, SIL Open Font License, licences
  included) ship in `assets/fonts/` and are published to `docs/fonts/`.
  Browsers download a face only when text uses it, so Neon Coast's and
  Classic's fonts still load only when chosen.

## v3.11 — new default look · 21 November 2026

### Changed
- **A fresh, more readable default theme.** Neutral near-black greys with a
  blue accent (shadcn/ui colours, MIT) and Inter for all text, Geist Mono for
  figures (both OFL), with numbers aligned in columns. The May default's
  secondary labels (axis labels, subtitles, "as of" dates) contrasted at 3.5:1,
  below the 4.5:1 small-text minimum; they are now about 6.9:1. Headings use a
  weight token so sans-serif titles read solid rather than thin.
- **Chart colours follow the palette.** The hero chart's axis labels, S&P line,
  shaded areas and labels, plus sparkline and Shockwave gain/loss colours, were
  hard-coded to the May palette; they now come from the active theme.
- **Palette order:** Default → Neon Coast (temporarily second) → Soft Dark →
  Light → Amber → **Classic**. Classic is the May look (dark + amber,
  Instrument Serif headings); its fonts download only when it's chosen.

## v3.10.1 — 2026-11-21

### Changed
- **CI now runs Python 3.14** (was 3.11), the same version the author uses
  locally, so what passes locally is exactly what the nightly build runs.
  3.11 rejected some newer f-string syntax and set a version floor for one
  dependency. The hashed lock was regenerated for 3.14 (only change: numpy
  2.4.6 → 2.5.4, its 3.14 build) and still checks clean against osv.dev.
  Verified in a clean 3.14 environment with the CI versions: full test suite,
  demo build, live build and sanity gate all pass.

## v3.10 — "Bear watch" short-side screen · 21 November 2026

### Added
- **Bear watch module** (right after the Value screen): the short-side
  counterpart of the Value screen. It lists S&P 500 names you have never held
  where at least three independent signals agree the stock looks weak, at
  least one of them from price action or analysts (fundamentals alone are not
  treated as a short case). Signals: analyst target below price, sell-side
  bearish rating, downtrend (12-month loss in the bottom quarter of the
  52-week range), shrinking revenue, cash burn, debt over 2× equity,
  loss-making, P/E above 60. Ranked by how many agree, then by how far below
  the price analysts' targets sit; up to 10 names.
- **Counter-evidence stays visible.** When analysts still see 20%+ upside, the
  row carries an "analysts bullish" chip instead of being hidden.
- **Crowding badge from short interest** (share of float sold short, days to
  cover, change on last month), read from the same data call the universe
  already makes. Heavily shorted names are flagged "crowded · squeeze risk":
  short interest confirms a bearish consensus but is also what powers a
  squeeze, so it informs rather than ranks.
- **Risk framing is part of the module:** a screen, not advice; shorting can
  lose more than 100%, costs a borrow fee, can be recalled and can squeeze; the
  dashboard models prices only.
- The universe cache now counts as stale when it lacks the short-interest
  columns, forcing one refresh instead of waiting up to a month.

## v3.9.1 — 2026-11-21

### Security
- **CI lock: `soupsieve` 2.10 → 4.0.1**, clearing the three advisories GitHub
  flagged (2 high, 1 moderate: GHSA-6655-6qjp-jx7x, GHSA-7g44-g9rc-x53w,
  GHSA-mmhr-3c5m-f64f). All are denial-of-service bugs triggered by hostile
  CSS-selector strings; here the selectors are fixed strings inside yfinance,
  so the build was not practically exposed. The whole lock now checks clean
  against osv.dev (0 of 27 packages with advisories). Verified on Python 3.11.

## v3.9 — "Sector outlook" + honest labels · 21 November 2026

### Changed
- **Industry outlook is now Sector outlook, with credible numbers.** It used
  to group the universe into 3-7-company industries weighted by today's market
  cap, so one stock whose value had exploded set its whole group's figure
  ("Computer Hardware +1606%"). It now groups by sector (16-62 companies each)
  and weights each company by its size at the start of the 12 months, which is
  what an index bought a year ago actually held. No cap on the result: a
  booming sector still reads high (Energy +61% is a genuine sector-wide move,
  median stock +52%). Clicking a sector lists its companies. The hero's
  industry overlay and the Doctor keep industry-level groups, now on the same
  start-of-period weights.

### Fixed
- **Shockwave recovery times no longer contradict the projected move.** Preset
  chips showed hand-written market recovery times that the headline then
  repeated beside the basket's (often much deeper) fall: "Tech correction"
  showed a −27% basket move with "~1 yr". Chips now show the market's
  recovery from the model ("mkt ~1 year"), and the headline always shows
  recovery for your basket's own move ("est. basket recovery ~4 years"). Two
  hand-written figures had also drifted from the model (a 2008-style crash now
  reads ~5-6 years, matching history).
- **Market expectations theme names no longer state a level the question
  doesn't.** Since Kalshi strikes are picked near 50/50, "Bitcoin above $110k"
  and "CPI inflation above 4.5%" sat over different levels; they are now
  "Bitcoin price by year-end" and "Annual CPI inflation".

## v3.8.4 — 2026-11-21

CI supply-chain hardening (from the deeper security review).

### Security
- **The nightly build can no longer read the publish token.** The checkout
  step used to leave GitHub's write token in the repository config for the
  whole job, readable by the build, which runs third-party packages. Only the
  final push step receives it now.
- **Every CI package is locked to an exact version and checksum.**
  `requirements-ci.txt` (generated from `requirements-ci.in`) pins all 27
  packages, including their dependencies, with sha256 hashes, and ignores
  releases from the two weeks before the lock was made. A new or tampered
  release can't slip into the nightly build. Local and forker installs keep
  using the looser `requirements.txt`.
- **GitHub Actions pinned to commit hashes** (same versions as before).
- Verified on a real Python 3.11 environment with the pinned versions: full
  test suite, demo build, live build and sanity gate all pass.

## v3.8.3 — 2026-11-21

### Removed
- The panel listing manual funds without a ticker, which had not been shown
  on the page since an early version (dropped deliberately), along with its
  styles. Such rows are still kept out of the basket.

### Docs
- Worker README now lists the five allowlisted feeds (it said two).

## v3.8.2 — 2026-11-21

Fixes from a code and security review.

### Security
- **Live-news links could inject script.** The browser-side escaper used for
  news fetched through the Cloudflare Worker didn't escape quotes, yet its
  output went into `href="…"` attributes. A feed link containing a quote could
  break out of the attribute and add an event handler (reproduced against the
  published page). It now escapes quotes exactly like the Python side.
- **Inline JSON also neutralises `<!--`**, which could otherwise make the HTML
  parser swallow the page's own closing `</script>` tag.
- **News worker cache can't be bypassed with query strings.** `/news?x=1`,
  `/news?x=2`, … each missed the edge cache and triggered five upstream feed
  fetches; the cache now keys on the path only. *(Takes effect when the worker
  is redeployed.)*

### Fixed
- **A silent outside source now raises a warning.** When news, Kalshi,
  Polymarket or the AI-capex statements return nothing on a live build, the
  build prints a "Source health" warning that appears on the GitHub Actions run
  page (Kalshi once went silent for weeks unnoticed).
- **CI runs no longer race.** A push-triggered rebuild and the nightly one are
  queued instead of both building and racing to push.

### Reviewed, no change needed
- The news worker only fetches its fixed list of feeds, so it is not an open
  proxy. Build-time HTML escapes every third-party string (`_esc`, `safe_url`),
  and all inline payloads go through `_json_for_script`. The workflow takes no
  untrusted input (no pull-request triggers) and its write permission is only
  what publishing needs.

## v3.8.1 — 2026-11-20

### Fixed
- **"Desktop view" button on phones.** The button became icon-only in v2.1,
  but its script still wrote the words "Desktop view" into it on every load,
  wiping the icon and cramming clipped text into the small box. It now keeps
  the icon (a monitor; a phone while desktop view is on, showing what a tap
  switches to) with the label in its tooltip and accessible name.
- **Getting back from desktop view on a phone.** With desktop view forced, the
  phone lays the page out ~1,100px wide and the pinned toolbar anchored to
  that width, landing ~700px off-screen to the right; on the demo it was also
  under the DEMO MODE banner. The toolbar now pins to the left edge, below the
  banner, so the way back is always on screen.

## v3.8 — "Neon Coast" skin · 20 November 2026

A fifth stop on the palette button: an 80s neon-coast sunset look.

### Added
- **Neon Coast palette.** Deep purple background with a sunset glow, hot-pink
  accent, cyan gains and orange-red losses (three distinct hues, so up/down
  never read as the accent). On desktop a striped sun sets behind the hero
  card next to a palm silhouette; the title switches to a condensed poster
  typeface (Anton, fetched only when this palette is chosen) and the hero's
  basket line gets a soft neon glow. Pure CSS decoration; phones skip the
  sun and palm.
- **"New skin" card for a week.** A small card (bottom-right; full-width on
  phones) announces Neon Coast with a **Try it** button. It disappears on its
  own after 27 November 2026 (checked in the browser, no rebuild needed), and
  stays gone once dismissed, tried, or reached with the palette dot.
- The hero's basket-line colour now comes from the palette (`--hero-basket`),
  so a skin can recolour it; every other palette keeps the original amber.

## v3.7.1 — 2026-11-20

Small fixes to the mobile layout, Market expectations and Shockwave.

### Fixed
- **Phone layout no longer wider than the screen.** On a 390px phone the hero
  chart's legend didn't wrap (the right edge was cut off), and the full-bleed
  table scroller plus the page padding made Chrome widen the layout by ~12px.
  The legend now wraps, the page clips that edge, and the narrow 3-column
  watchlist cards keep a large move (e.g. +123%) inside the card.
- **Market expectations shows the informative Kalshi strike.** Ladder series
  (Brent above $X, Fed above Y%) list many strikes on one expiry; the panel
  took the first one and often showed an extreme like "Brent > $98.99 · 0.5%".
  It now takes the strike closest to 50/50 among those liquid enough to clear
  the volume floor, still on the soonest expiry.
- **Shockwave no longer shows a name at −100% in every scenario.** One price
  row quoted in pounds instead of pence (NCLP.L: 2374.7 → 24.1 → 1915) created
  a −99% day and a +7,800% day that dominated the factor fit (market beta −13,
  tech +52). Daily moves beyond ±60% are now treated as bad price rows and left
  out of the fit (NCLP.L: 0.27 / 1.68).

## v3.7 — "AI build-out" module · 20 November 2026

A topic-specific module asking two questions: is the AI infrastructure build-out still self-funded, and how much of the basket rides on it? Shaped over three prototype rounds; the author chose a standalone stack module placed after Industry outlook · News and before Market expectations (it drags, hides and persists like any module).

- **Cohort spending vs cash flow.** For Microsoft, Alphabet, Amazon, Meta, Oracle and CoreWeave, quarterly capex as a share of operating cash flow, plus combined debt. Above 100% the spenders invest more cash than their businesses make, and the gap is borrowed. At launch: **63% → 120%** over five quarters, combined debt **$404bn → $808bn** in a year.
- **Your AI-cycle exposure.** Open positions grouped by the page's own industry labels (Spenders, Chips, Data-centre hardware, Power & sites), with a short exclusion list for names whose industry matches but whose business mostly isn't AI. Reports how many names that is and what share of the open positions' combined equal-weight return they account for (worded in points instead whenever the sign would make a percentage meaningless).
- **AI names · past month** — the AI-cycle names' equal-weight 1-month return against the rest of the basket: the one part that moves daily, since the statements move quarterly.
- Three tiles stay visible; tapping one opens the detail (quarterly chart with tooltips, cohort table, every AI-cycle name as a chip that opens its stock card through the existing modal handler).
- **Data.** Statements come from yfinance on the live build only. Because yfinance exposes just 5–7 quarters, each build upserts them into a new `data/ai_capex_history.parquet` (public company data), so the trend grows over time. A failing company is skipped with a warning; no data at all shows an honest empty state. Quarters are aligned by each company's latest report (fiscal calendars differ).
- **Tests.** `tests/test_ai_buildout.py` (22, no network). The v3.5 asset guard now checks its real intent — no single string literal in `build.py` big enough to be a re-embedded CSS/JS block — instead of a total line count that also tripped on ordinary feature code.

---

## v3.6.2 — Kalshi feed restored, chart fix, new title · 20 November 2026

A maintenance patch (all author-flagged).

- **Kalshi markets are back in Market expectations.** Kalshi dropped the `expiration_time` field from its API; markets now carry `expected_expiration_time` (the real resolution date) and `latest_expiration_time` (a +7-day safety deadline). Reading only the old field made every Kalshi market look undated, so all were skipped and the panel silently fell back to Polymarket only (8 markets, 0 from Kalshi). A new `_kalshi_expiry()` reads the current fields, falling back to the legacy key and `close_time`; it also feeds the 150-day horizon filter. Against the live APIs the panel goes from 8 to 18 markets (10 Kalshi + 8 Polymarket).
- **Hero chart no longer stretches in Chrome's "Desktop site" mode on a phone.** The chart sizes its drawing to its container when drawn and stretches to fill it, and only redrew on a window `resize` event, which that mode doesn't usefully send after switching to its 980px layout. The chart now watches its own container (`ResizeObserver`) and redraws whenever its size really changes; the window event stays as a fallback.
- **New hero title:** "The basket and *the world ahead*" (was "The basket since &lt;first-buy month&gt;"). The first-buy date still shows in the line above it.
- **Tests:** `tests/test_predictions.py` covers the current Kalshi market shape and the expiry fallbacks; the picker test now uses dates relative to today (its fixed "upcoming" date had slipped into the past).

---

## v3.6.1 — What-if polish + more Market-expectations topics · 18 July 2026

A small follow-up to v3.6 (all author-flagged).

- **What-if checkbox no longer opens the stock card.** The "what if" tick sits inside a watchlist card whose own click opens the modal, so ticking it also opened the card. The tick now stops the click bubbling — it only toggles the selection.
- **More Kalshi topics in Market expectations.** Added Brent crude, natural gas, weekly jobless claims, and the 30-year mortgage rate to `predictions.csv` (the "Oil and energy" / "Econ Weekly" groups were previously uncovered — we only had recession, Fed, CPI, GDP, and unemployment). Energy markets are live now; the weekly-econ ones populate when Kalshi re-lists them.
- **Prediction fetch now retries.** `_pred_http_get_json` makes up to `PRED_HTTP_ATTEMPTS = 3` attempts with a short backoff. Previously a single transient per-theme failure silently dropped that market from the pool — which is exactly why the new energy themes intermittently failed to appear (the docs build live-fetches every build, so a flaky call = a missing theme). The retry makes new and existing themes surface reliably.
- The header version reads from the CHANGELOG's top heading, so this entry also lifts the displayed version to **v3.6.1** (matching the tag). `tests/test_predictions.py` gains retry tests.

---

## v3.6 — "What if" hero overlay · 17 July 2026

A hindsight what-if tool built into the hero chart. Tick names on the watchlist and see what an equal-weight basket of them would have returned over the visible short-term window — and how it would have moved the existing basket. Deterministic, build-time, zero extra fetch; equal-weight and returns-only like everything else.

- **What-if + blended lines (3M/1M only)** — two new hero legend toggles, both **off by default**, rendered only in the short-term window (the inverse of the All-only Nasdaq/industry overlays). **What if** (teal, dashed) is the equal-weight custom basket of the selected names, rebased to the window start. **Blended** (purple, dotted) is the existing basket combined with the selection — `(N·r_basket + k·r_custom)/(N+k)` per day, exact under the equal-weight model — answering "how would adding these have moved my basket". Both drive the y-scale and carry window-Δ end labels. `build_what_if_pool` / `build_what_if_payload`; client math (`computeWhatIfSeries` / `computeBlendedSeries`) mirrors the Python and is cross-checked by a reference test.
- **Selection via the watchlist** — each watchlist card gains a "what if" checkbox; a compact chip row under the hero echoes the active set with ×-remove and a **+ add** picker. Selection persists in `localStorage` (`whatIfSelection`), so it survives daily rebuilds.
- **90-day durability** — the payload pool is the current watchlist ∪ every non-owned name seen in `signal_history.parquet` within 90 days (cap 60). A name that drops out of the Value+BB flags stays plottable, its chip dimmed to "unflagged Nd ago"; after 90 days it ages out and the chip reads "no longer tracked" and is excluded from the math (never silently vanishes).
- **Honesty framing** — a subtitle states it plainly: *"Hindsight view — what an equal-weight buy at window start would have returned. Not a forecast."* This is a backtest of names picked because they already looked good, not a prediction.
- Built via subagent-driven TDD (engine tasks) + inline hero-JS wiring on branch `v3.6-whatif`. `tests/test_what_if.py` (18 tests); **448 tests** total. *(Browser-verified: window alignment WHATIF.dates === PORTFOLIO.short.dates, both lines render with finite math, dead-chip exclusion, localStorage persistence. Discovered the basket line is hardcoded amber `#f59e0b`, so what-if uses teal `#2dd4bf` / blended purple `#c084fc` to stay distinct rather than the mock's amber.)* Spec/plan in gitignored `temp/` (`what-if-spec.md`, `what-if-plan.md`).

---

## v3.5 — Lintable CSS/JS assets (v2.9.7-lite) · 4 July 2026

A maintainability release with **zero user-visible change** — and a deliberate
de-scoping. The long-deferred v2.9.7 plan was a full structural split of
`build.py` into `fetch`/`positions`/`render`/`cli` modules. On an honest
risk/benefit review (proposed and implemented by Claude Fable 5), the full
split scored poorly: most of its payoff for a single-author, agent-maintained
codebase came from **making the embedded CSS/JS lintable**, while most of its
risk came from moving imports and restructuring modules. So v3.5 ships the
milder hybrid — "extract, don't restructure" — and the module split stays
deferred indefinitely rather than pretending it's imminent.

- **The page's CSS (~1.8k lines) and JS (~2.5k lines) are now real files** —
  `assets/dashboard.css` + `assets/dashboard.js` — read back and **inlined at
  build time**, so `demo.html` stays fully self-contained and the published
  page structure is byte-identical. `build.py` shrinks ~14.0k → ~9.7k lines.
- **A small generated prelude keeps the per-build values** (payload JSON,
  `HEAVY_URL`, base-currency symbols, modal/shockwave geometry consts); the
  static JS references them by name, so the asset files contain zero
  build-specific content.
- **The bug-class this kills is the one that kept biting:** brace-escaping and
  encoding errors inside the giant template f-string previously surfaced only
  in the browser. The JS asset is now guarded by `node --check` in the suite,
  and asset reads mandate UTF-8 (the v3.0 cp1252 lesson).
- New `tests/test_assets.py` (extraction integrity: no f-string remnants,
  valid JS syntax, assets stay out of `build.py`); page-source tests now read
  the template plus the inlined assets. CI also rebuilds on `assets/**`
  changes. **430 tests.**
- **Plus one behaviour fix (author-flagged in testing):** clicking the hero
  chart in the **3M/1M views** always said "no movers recorded" — those views
  plot *daily* points while the movers data is keyed by *week-ending* date, so
  the exact lookup could never hit. The click handler now maps a daily date to
  its containing week (nearest key on/after the day, within 7 days); the modal
  title names the week actually shown. Fittingly, this was the first edit made
  directly in the new `assets/dashboard.js`.

---

## v3.4.1 — Signal-stacking breadth + topbar polish · 4 July 2026

A small follow-up to v3.4 (all author-flagged): one relevance fix and two topbar fixes.

- **Signal stacking now scores engine breadth, not just recurrence.** The panel felt unhelpful (often empty for stretches) because it only counted how many distinct *days* a name recurred — so a name flagged by three different engines on a single day showed nothing. It now qualifies a name on **either** 2+ engines agreeing (even same-day) **or** 2+ distinct days, and ranks by **engine breadth first, then persistence** (`SIGNAL_STACK_MIN_ENGINES = 2`). The empty-state and subtitle copy now explain the "multiple engines or repeat days" rule. `compute_signal_stacking` reworked; `tests/test_signal_stacking.py` extended.
- **Doctor / Shockwave "as of" no longer hidden behind the topbar.** Those cards are full-width, so their right-aligned `as of …` (via `margin-left:auto`) sat directly beneath the absolute top-right topbar buttons. Dropped the auto-margin so it left-aligns and clears them.
- **Signal-stacking button now highlights when its panel is open.** It was missing the `[aria-pressed="true"]` accent rule the Doctor/Shockwave buttons already carry; added it so the pressed state reads accent + ink like the others.
- The version field now surfaces the patch segment (`_dashboard_version` captures `vX.Y.Z`), so the header reads **v3.4.1**. **418 tests.**

---

## v3.4 — Signal memory, industry overlay & short-term view · 3 July 2026

A fixes-and-relevance release (all author-flagged): three new ways to read the
basket plus three targeted fixes. Everything stays deterministic, build-time,
and zero-extra-fetch — reusing data the other modules already compute.

- **#2 Signal stacking** — a new toggled top panel (notepad button next to the Doctor, `localStorage signalStackingOn`, default off) that remembers which *non-owned* names keep getting flagged. Names churn build-to-build as things recompute; this keeps a monthly reference. Four engines feed it — Big Brain ideas, Value screen, Re-entry ideas, Rating-moves upgrades — captured daily to a committed `data/signal_history.parquet` (`{date, ticker, source}`, non-owned only, pruned to 90d, public-safe like the analyst history). The panel ranks names by **distinct days seen this month** + engine breadth, with a **"hot this week"** flag (≥3 of those days in the last 7). Rows show `ticker · name · price · Seen Nd · engine chips`; clicking opens the full modal (tracked names) or the #5 analyst card (universe names). `record_signal_history` / `compute_signal_stacking` / `render_signal_stacking`; `tests/test_signal_stacking.py`.
- **#4 Industry overlay on the hero** — an optional **Industries** legend toggle (Nasdaq pattern, default off) draws the top **3 owned industries** as real equal-weight trajectory lines (built like the basket via `compute_basket_mtm_series` on each industry's held tickers, ranked by window return) plus the top **2 non-owned industries** as **hollow-diamond "12m" markers** from the Industry outlook. Honest about the horizon mismatch (owned = since-inception lines, non-owned = 12-month markers, clearly tagged); non-owned 12m returns beyond ±200% are treated as outliers and never drive the y-scale (they clamp into the plot). `build_industry_overlay_series`; `tests/test_industry_overlay.py`.
- **#3 Short-term view** — a segmented **`All · 3M · 1M`** control on the hero (default All, transient). Switching **rebases** basket + SPY to the window start (proper growth-factor rebase via `rebase_cumulative_returns`, mirrored in the client JS) from a compact ~95-day daily payload slice, with a slide transition. The since-inception decorations (vs-SPY area, alpha/drawdown sparklines, FX band, fiscal-year stat) hide in short-term mode and return on All; the Δ badge becomes the window Δ. `tests/test_short_term_view.py`.
- **#5 Lightweight analyst modal** — non-owned names in **Rating moves** (e.g. FANG = Diamondback Energy) used to click into nothing (no positions payload). They now open a compact **analyst-snapshot card** in the info-modal — price, mean target + implied upside, **target range**, rating + coverage depth, and the flagging move — sourced from the same analyst frame that generated the moves. `build_rating_moves_modal_payload` / `render_analyst_card` / `build_signal_modal_cards`.
- **#1 Doctor "see &lt;module&gt;" links now work** — each Doctor action's `→ see …` is a real link that reveals the target module (un-hiding it if it was toggled off in the stack) and smooth-scrolls with a brief highlight. Previously dead text; the picker's `module_key` is now mapped to the DOM module id.
- **#6 Losers / Bottom 10 sort fixed** — those filters now lead with the **biggest loss** (ascending on since-baseline) instead of the smallest; extracted a shared `sortTable(col, asc)` so per-mode sort direction is deterministic. Winners / Top 10 unchanged.
- **Polish** — the industry-legend name chips no longer eat hero-legend space when Industries is off (a `.hero-ind-legend{display:flex}` rule had been overriding the `hidden` attribute). **413 tests.**
- **Deferred (its own release):** the Industry-outlook module's inflated group returns (e.g. "Computer Hardware +1606%") — diagnosed as *real* feed data (the memory/semi sector genuinely ran 8–40× in this data), mis-aggregated by **current**-cap weighting on 3–7-name sub-industries. Validated fix for the follow-up: group by **sector** (~15-name minimum) with **start-of-period** cap weighting (`market_cap / (1 + ret/100)`) → credible numbers (Technology +34%) with no caps.

---

## v3.3 — Shockwave: interactive market stress-test · 2 July 2026

A new top-level **Shockwave** panel — the what-if counterpart to the Doctor. You
apply market/tech/currency shocks and every open position reacts by its **own
historical sensitivity**, rendered as an animated resilience field plus a weighted
impact list. It surfaces *hidden fragilities* (names that are both highly sensitive
and already underwater) that no per-name module shows. Deterministic, computed at
build time, zero extra network fetch; equal-weight and returns-only (never £).

- **Toggled panel, lightning-bolt button** placed after Quiz / before the theme button (default off, `localStorage shockwaveOn`). Pairs with the Doctor as the two "centrepiece" tools.
- **Two-factor engine** — each open name's native daily returns are regressed on `[SPY, QQQ−SPY]` for a market beta (`b_mkt`) and a tech-tilt loading (`b_tech`) plus fit quality (`r2`); an **exact USD-vs-GBP FX overlay** adds the currency leg. So a shock moves each name by its own sensitivity, not uniformly. Reuses the SPY + QQQ series already fetched — nothing new downloaded.
- **Scenario presets, positive and negative** — Tech correction, Risk-off bear, 2008-style crash, Rate shock, Soft-landing rally, AI breakthrough, Crypto mainstream — each with a **likelihood** dot (common / occasional / rare) and, for drawdowns, an **estimated historical recovery time** ("~2 yrs"). Three live sliders (Market / Tech / USD) drive it too.
- **Resilience field** — x = market sensitivity, y = *projected* return under the shock (dots sink as it lands), colour = estimated move, a shaded **danger quadrant** (sensitive AND projected-underwater); the hardest-hit dots **pulse**. A live **recommended-action sentence** names the most-exposed holding and what to do. Ranked **impact bars** (by weighted contribution) sit beneath with a "show all" expander.
- **Objective density handling** — every open name is plotted (the aggregate never filters); only the top contributors + danger names are labelled (hover for the rest). Dot **size** follows `WEIGHT_MODE` with an **Equal / By weight / By market cap** toggle — market cap is available but never the author's equal-weight default.
- **Honest by construction** — first-order linear estimate (labelled, not a forecast), low-fit names de-emphasised, per-name moves **floored at −100%** (a position can't overshoot a total loss), and likelihood/recovery framed as historical rules of thumb. `compute_stress_factors` + `estimate_move` (pure, mirrored by the client JS) + `build_shockwave_payload` + `render_shockwave`; `tests/test_shockwave.py` (16 tests). *(Bug caught in browser verification: the linear model showed −109% under an extreme crash; floored at −100%.)*
- **Auto-watchlist cap lifted** — the Value ∩ Big Brain "two-signal" auto-adds are no longer capped at 4 (`AUTO_WATCH_MAX = None`); **all** flagged names surface first, then the manual `watchlist.csv` names.

---

## v3.2 — Doctor: basket check-up · 1 July 2026

A new top-level **Doctor** panel that synthesises the whole basket into an
honest verdict plus three concrete next actions — the one thing the dashboard
was missing, since every other module is a per-name slice, a discovery feed, or
a single diagnostic. Deterministic Python, computed at build time, zero extra
network fetch (it reuses signals the other modules already compute), so it works
identically in the demo build and carries an "as of &lt;settled-close date&gt;" stamp.

- **Toggled panel, pinned far-left** — a stethoscope button at the left end of the topbar opens/closes the check-up inline (same pattern as Pocket lesson; state persists in `localStorage` as `doctorOn`, default off). To make room, **Edit layout + Reset move to the far right** — a design control alongside the palette.
- **Honest health verdict** — a one-word state (**Healthy / Watch / Needs attention**) from a transparent red-flag rubric, shown with the **driver chips** that set it (e.g. "Tech concentration (75%)", "edge is leverage (beta 1.3)") and a 1–2 sentence serif diagnosis. Never a black box.
- **Three action cards — Defend / Tune / Grow** — each names the specific ticker(s), a directional verb (`trim` · `exit` · `take profit` · `add` · `review`), a one-line data-backed *why*, and a "→ see &lt;module&gt;" link into the deeper panel. Defend surfaces the single most material structural risk (sector over-tilt / a downtrend exit / FX concentration); Tune the best adjust-what-you-hold move (take profit on an overbought winner, or review a round-tripped name); **Grow is gap-aware** — it scores a unified discovery pool (value screen ∪ auto-watchlist ∪ Big-Brain ideas ∪ watchlist ∪ re-entry) by conviction **plus a basket-fit bonus** for filling a sector you don't hold.
- **Honesty guarantee** — when a lens has no genuine candidate, its card says so plainly ("Nothing compelling to add — the discovery pool is thin right now") rather than manufacturing a weak pick. Explicitly tested.
- **Four new basket-level metrics** (all reuse in-memory data, no new fetch): **beta vs SPY** (separates skill from market leverage), **% of open names underwater**, **sector concentration** (HHI / effective-N), and **basket realized vol + rising-trend** — feeding both the rubric and the diagnosis.
- `compute_doctor_report` (pure, never raises — degrades to honest no-picks) + `render_doctor` (escaped) + `tests/test_doctor.py` (33 tests: metric helpers, rubric states, each lens, gap-aware bonus, degenerate/no-pick, XSS). The report dict is deliberately structured as a future LLM-enrichment substrate (v4), with the deterministic engine as the no-key fallback.

---

## v3.1 — Freshness honesty + relevance fixes · 30 June 2026

A small, user-flagged correctness + clarity pass.

- **"Last close" label honesty + cron** — the footer now reads the last *settled* session via `last_settled_close_date()`, not whatever row yfinance has stamped for today. A mixed London+US basket gets a same-day row the moment London opens (07:00 UTC) while the US session is still pending, so an early build would mislabel an intraday/provisional bar a "close". The daily CI cron also moves `0 8` → `0 22` UTC (after the US close) so the latest bar is always a fully settled session.
- **Market expectations: tail-risk markets restored** — every Polymarket geopolitical market (China–Taiwan, Iran, Ukraine, …) was being silently dropped by the v3.0 150-day horizon filter because they all resolve 31 Dec 2026. A new `horizon` column in `predictions.csv` (`keep`) exempts tail-risk/geopolitical themes — live, market-moving risks now even when they resolve at year-end — while macro stays horizon-filtered for relevance. `filter_predictions_horizon(exempt_themes=…)` also rescues cached records by theme label. Panel: 6 → 15 markets.
- **Per-module "as of" dates** — industry outlook (universe-cache fetch date) plus re-entry, detractors and the signal map (settled-close date) now carry an honest "as of &lt;date&gt;", so each panel states its own data freshness instead of leaving the reader to guess.
- **Value screen: FCF yield** — the FCF column now shows a real **yield** (FCF / market cap, e.g. 4.2%) with strength shading, instead of a bare "+" for every row. Header → "FCF yld".
- **Signal map: magnitude via opacity** — dot opacity now scales with |return| (a −1% and a −50% red dot no longer read identically); fixed radius is kept so the beeswarm packing and readability are untouched. Subtitle: "depth = size of move".
- **Repo tidy** — the 25 `test_*.py` files moved into `tests/` (with a minimal `pytest.ini`: `testpaths = tests`, `pythonpath = .`) so the repo root — and the README — sit near the top when browsing. `python -m pytest -q` still runs from the root unchanged (313 tests).
- Quiz "This month" performance tracking confirmed already resetting on calendar-month flip — no change needed.

---

## v3.0 — UX polish + relevance · 28 June 2026

A UX-polish + relevance release. The header now shows this version, read live from
the top of this changelog. (The deferred v2.9.7 structural `build.py` refactor is
*not* part of this tag — it ships separately, with no user-visible change.)

### Changed
- **Watchlist is arrow-paged.** Instead of spilling 6+ names onto a second row,
  the watchlist shows one full row at a time with `‹ ›` arrows and a page
  indicator, filling the row before paging (about 6 per page on desktop, 3 on
  mobile) and re-flowing on resize.
- **Market expectations shows only near-term markets.** Prediction markets that
  resolve more than ~5 months out (year-end geopolitical bets, long-horizon
  climate markets, …) are filtered out, so the panel stays focused on the
  near-term macro events that actually move — Fed decision, CPI, GDP, and
  unemployment. Uses the resolution date already in the fetched data; no rotation.

### Fixed
- **Hero chart x-axis dates no longer crowd on mobile.** Axis ticks now read
  `Oct '24` (month + year, no day-of-month, which was noise on a multi-month
  axis) and drop from 5 to 4 labels on narrow screens, so they stop overlapping.

### Added
- **Auto-watchlist for 2-signal names.** Stocks flagged by *both* the Value screen
  and Big Brain are now surfaced automatically in the Watchlist (up to 4), shaded
  and badged **Value + BB**, ahead of your manually-added names — no `watchlist.csv`
  edit needed. A name you already track that also qualifies keeps its place but
  gains the validation badge. Reuses data the build already fetched (no extra
  network calls); nothing is written to `watchlist.csv`.
- **Nasdaq overlay on the hero chart.** An optional Nasdaq-100 (`QQQ`) line can be
  toggled on from the chart legend — the basket is tech-heavy, so the Nasdaq is
  often a more relevant comparator than the S&P 500. It's off by default (one tap
  to show, tap again to hide; the choice is remembered and works on mobile). SPY
  stays *the* benchmark for every number — the Δ badge, the green/red vs-SPY shading
  and the alpha sparkline are unchanged; QQQ is a display-only reference line,
  fetched and rebased exactly like SPY so the comparison is fair.
- **Dashboard version in the header**, next to "last close … · rebuilt …",
  read dynamically from this changelog's latest entry.

---

## v2.9 — Review hardening pass · 27 June 2026

A correctness, robustness, and label-honesty pass driven by a structured
methodology + code review of the whole pipeline. There is **no single `v2.9`
git tag**: the fixes shipped incrementally as a series of commits that the daily
CI publish rolled out as they landed. This entry consolidates them.

### Fixed — CI / publish robustness
- **Publish step is now strictly gated on a green build.** The GitHub Actions
  publish step carries an explicit `if: success()` so a failed test/sanity gate
  can never push a stale or half-built page (the last-good page stays live).
- **Snapshot-staleness build guard.** The local build now warns when
  `basket.snapshot.csv` is behind `log.xlsx` (`snapshot_is_behind_log` /
  `snapshot_latest_date`), so a forgotten `--export-snapshot` after a trade is
  caught instead of silently publishing an out-of-date basket.
- **Universe-cache freshness keys off an embedded date, not file mtime.** A git
  checkout resets file mtimes every CI run, so the old mtime-based freshness
  check thought the cache was always brand-new. The cache now carries a
  `cache_date` column and freshness is computed from that
  (`_universe_cache_date` / `_universe_cache_is_fresh`).
- **Sanity gate widened.** `sanity_check.py` also checks `demo.html` output
  size, tolerates a missing/corrupt publish-meta file with a warning rather than
  a hard fail, and `assert_snapshot_is_clean` now additionally rejects NaN and
  non-whole-number share values in the committed snapshot.

### Fixed — data robustness
- **Fetch failures degrade cleanly.** A failed metadata fetch yields an empty
  currency (not a crash), and a failed analyst fetch records `NaT` for its
  fetch time — so downstream "as of" labels and currency conversion handle the
  gap instead of propagating a bad value.
- **Benchmark close extraction is layout-robust.** `_benchmark_close_from_df`
  handles both yfinance MultiIndex column orderings and a single-level frame, so
  an SPY-shape change can't silently null the benchmark.
- **FX edge-fill (M4).** `convert_to_base` keeps interior/trailing forward-fill,
  adds a **bounded** back-fill (≤7 days) for short start-of-series gaps, and for
  a genuine long leading gap falls back to the earliest available rate **with a
  warning** rather than dropping an early-bought non-base ticker. A missing pair
  is still left in native currency (its percentage return stays correct).

### Fixed — output escaping / safety
- **JSON-in-HTML and URL hardening.** Inline JSON payloads are emitted via
  `_json_for_script` (escapes `</` so a `</script>` in data can't break out),
  and news/source hrefs pass through an http(s)-only allowlist
  (`safe_url` / `safeUrl`) — anything else renders inert. `_esc` now also
  escapes quotes, and ticker text/`data-ticker` attributes route through it
  across the render layer (table, cards, exit, re-entry, watchlist,
  diversification, analyst, unusual-volume).

### Fixed — module correctness
- **Rating moves sort by real magnitude (H7).** Move size is derived from the
  recommendation-rank distance (`_rec_move_magnitude`) instead of a hardcoded
  constant, so the biggest upgrades/downgrades actually lead.
- **Recommendation parsing tolerates real-world strings (M9).** `_norm_rec`
  handles spaced/hyphenated/synonym rec labels via an alias map + longest-first
  fallback, eliminating phantom "to/from none" moves.
- **Big Brain archetype + tone (H8 / M-BB).** The richer current-tape archetypes
  are matched before the `post_exit` fallback (so sold names don't all collapse
  to "Ran without you"); idea severity is computed from its flags, and a
  thin-signal hedge softens the narrative when conviction is low.
- **Signal map can't contradict itself (M-SIG).** Strength and direction now come
  from one signed composite, so a name can't read "bullish" while falling;
  conflicting drivers cancel toward neutral.
- **Industry attribution NaN guard (M10).** NaN weights coerce to equal-unit and
  NaN-return names drop out, removing a holdings-count vs average mismatch and
  phantom 0.0% industries.
- **Per-source prediction volume floors (M1).** Kalshi (contracts) and Polymarket
  (USD) get their own liquidity thresholds instead of one incommensurable number.

### Fixed — hero chart / cost basis
- **Hero basket line uses the same active-cycle basis as the table (H5).** A
  sold-then-rebought name now rebases the basket MTM line at the **re-buy** price
  (active cycle), matching the holdings-table baseline. Previously the chart
  averaged every historical buy while the table used the active cycle, so the two
  disagreed (chart ~+33% vs table flat) for the same name. Both now read from a
  shared `_active_cycle_basis` helper.

### Added — single-stock modal: full holding path
- **The modal chart now draws the full price journey from the first-ever buy**,
  not just the active cycle. A name traded in and out (e.g. MSTR under the
  every-sell-resets snapshot) previously started at its most recent re-buy, hiding
  the earlier history; it now extends back to the earliest transaction
  (`build_positions.first_acquired_date`) so the whole arc and every trade marker
  are visible. The baseline / headline % stay anchored at the active-cycle cost
  (last buy) — the divisor is unchanged, so **no displayed number moves**; only
  the chart's left edge does. A faint amber **"cost" tick** marks the baseline
  date on the longer path, and buy/sell markers that snap to the same week are
  de-duplicated so rapid in-and-out trades don't stack into one blob. Rendering
  only — `_active_cycle_basis` and forker baselines are untouched.

### Changed — labels (honesty pass)
- Hero subtitle clarified to "equal-weight basket · avg per-position TWR";
  Sharpe label de-scoped (dropped the misleading "(1y)"); alpha relabelled
  "30-day excess vs SPY"; analyst card shows the target **range**; market
  expectations and rating-moves panels show their data's **as-of date**
  (prediction fetch time / seeded-baseline note); currency, diversification, and
  cost-basis tooltips reworded to avoid implying a monetary scale that the
  equal-weight basket doesn't carry. The non-default hero contributor/detractor
  cards no longer print a misleading per-unit "basis" symbol in equal mode (L5).

### Notes
- **Snapshot cost-basis rule → Option B.** For a name traded in and out without a
  clean full exit, the snapshot now treats **every SELL as a cost-basis cycle
  reset** (baseline = buys since the last sell), matching the author's "current
  position = my most recent entries" intuition. Scoped to the snapshot exporter
  only — value-mode and forker math (`_active_cycle_basis`) are unchanged. On the
  current basket only 4 of 185 names move (MSTR, APLD, BBAI, SMCI), open/closed
  stays 107/78, and the headline shifts ≈-1.3pp. This is a deliberate convention,
  not an accounting "truth": without share quantities the snapshot genuinely
  cannot distinguish a partial trim from a full exit.
- **Performance.** The three per-ticker transaction-price loops are vectorized
  (`_txn_prices`, one sorted `get_indexer` lookup); the real build's basket series
  is byte-identical (perf-only).
- **Tests:** ~224 → ~245, green throughout; demo + real builds render clean.
- **Deferred to v3.0:** the **v2.9.7 structural refactor** (shared fetch helpers
  `_ttl_to_fetch` / `_merge_and_persist` + table-driven prediction sources, and
  splitting the ~11k-line `build.py` into `fetch` / `positions` / `modules` /
  `render` modules with the embedded HTML/CSS/JS moved to `templates/`). It is a
  day-plus, zero-functional-change maintainability investment with refactor risk,
  so it is intentionally held for a deliberate pass behind the test suite rather
  than rushed in here.

---

## v2.8 — CI snapshot publish · 25 June 2026

The dashboard now rebuilds and publishes itself daily without the author's
laptop. A committed, privacy-safe `basket.snapshot.csv` becomes the single
source of truth for CI; `log.xlsx` stays local and is only ever used to
regenerate that file.

### Added
- **`basket.snapshot.csv`** — a committed privacy-safe snapshot of the basket:
  tickers + trade dates, normalized to equal-weight units. No £ amounts, no real
  share quantities. The author regenerates it locally with `python build.py`
  (which reads `log.xlsx` as before), then commits only this file. CI and the
  local build both render from the snapshot, so local preview and the published
  page are built from exactly the same input.
- **CI publishes `docs/index.html` daily.** The GitHub Actions workflow (daily
  08:00 UTC cron + manual `workflow_dispatch` + push of source/snapshot files)
  now renders `docs/index.html` from `basket.snapshot.csv` with fresh market
  data and commits + pushes it. The laptop dependency for routine dashboard
  refreshes is gone.
- **Snapshot path gating.** `build.py` uses the snapshot when `log.xlsx` is
  present (author's machine) or when `--from-snapshot` is passed (CI). A forker
  who clones and runs plain `python build.py` or `python build.py --demo`
  continues to build from their own `transactions.csv` — the committed snapshot
  is inert for them.
- **Sanity gate (privacy guard + sanity checks).** Before publishing, CI runs two
  separate checks: `test_snapshot_privacy.py` (the privacy guard — confirms the
  committed snapshot carries no monetary amounts or real share quantities) and
  `sanity_check.py` (position-count floor **and a band vs the last published
  count**, so an accidentally-truncated basket can't publish + output-file
  existence/size/JSON checks). The build itself also runs
  `validate_build_invariants` (non-empty prices and positions, finite basket
  series). A failed gate skips the publish step and leaves the last-good page live.
- **Rating moves: rolling ~2-week baseline.** Under daily CI the old mtime-based
  "weekly baseline" broke (git checkout resets file mtimes every run, so the
  baseline never aged). Replaced with a committed history of daily analyst
  snapshots (`data/analyst_history.parquet`) + a sliding ~14-day baseline, and
  the panel now shows the baseline date ("since 11 Jun") so the comparison window
  is never a mystery. A cold-start seed backfills the prior baseline so moves show
  immediately rather than staying blank while the history accrues.
- **`snapshot_baseline_diff.py`** — a diagnostic helper that compares the
  snapshot against the author's local build so regressions from the strict-
  privacy normalization are easy to spot before committing.
- **New test files:** `test_snapshot_export.py`, `test_snapshot_privacy.py`,
  `test_snapshot_source.py`, `test_sanity_check.py`.

### Fixed (post-launch)
- **`--export-snapshot` fast path.** Regenerates `basket.snapshot.csv` from
  `log.xlsx` in seconds (no full build, no network) — the routine post-trade step.
- **DEMO MODE banner on the real CI page.** The sample-build gate keyed off
  "`log.xlsx` absent", which is also true for the CI snapshot build, so the real
  dashboard wrongly showed the demo banner (and inlined its payload + skipped the
  Big-Brain "since" memory). Now gated on the resolved source via
  `_is_sample_build`, with a regression test pinning `source=="snapshot"` as a
  real build.
- **CI gate needs no pytest.** The privacy guard now lives in `sanity_check.py`,
  so the gate is a single `python sanity_check.py` (CI's `requirements.txt` has no
  pytest; the first run failed there and the fail-safe correctly skipped publish).

### Notes
- **Strict-privacy normalization side effects.** Generating a privacy-safe
  snapshot from `log.xlsx` means quantities are dropped and positions are
  normalized to equal weight. For a scaled-in name the snapshot records each
  buy-date close independently, so the effective baseline becomes a simple
  average of those closes (not quantity-weighted as it would be with real
  shares). Partial trims are omitted from the snapshot (only the surviving open
  lots are recorded). These are expected, documented differences versus a
  quantity-aware local build.
- **Forker note.** A forker who enables CI on their fork will find the
  `--from-snapshot` step rendering the committed snapshot — which is the
  author's basket, not theirs. To publish their own basket via CI they should
  commit their own snapshot (generated from their `transactions.csv`) or repoint
  that CI step to build from their `transactions.csv` directly.

---

## v2.7 — Watchlist revived + enriched · 21 June 2026

The Watchlist module comes back as an actionable entry funnel, plus a "chart
time-axis" pass (FY markers + sparkline alignment), a rating-moves redesign, and
the value screen joins the "since your last visit" diff.

### Added
- **Watchlist module reinstated**, placed next to **Re-entry ideas** (its natural
  "entry vs re-entry" counterpart), visible by default and draggable/hideable like
  any module. Dormant since the analyst panel took its left-rail slot.
- **Per-name entry signal** on each watchlist card: a tone-coloured **verdict**
  (**Buy zone** = near low *and* oversold or with Street upside · **Cooling off** =
  overbought / stretched above the 200-day · **Watching** = default), a row of
  **trigger chips** (near 52-week low, oversold, unusual volume, below/above the
  200-day, `+N% to target`), and a one-line **news cite**. Thresholds reuse the
  Big Brain engine; chips read off the technicals already computed per ticker.
  Analyst + news fetch is extended to watch-only tickers (`all_fetch_tickers`
  unions the watchlist; closed-only Re-entry candidates unchanged).
- **Rating moves, redesigned (#4).** Now **two side-by-side columns** (stacking on
  mobile) so the section reads as a tidy grid instead of a sparse single list:
  **Price targets** (upsides first, then cuts by magnitude — each row aligns
  `$before → $after  ±%` and shows the current rec) and **Recommendations**
  (green ↑ upgrades first, red ↓ downgrades — each shows the current target).
  Capped at **10 per column**, with a few slots **reserved for the opposite
  direction** so a big cut/downgrade never disappears. Green upgrades must
  **result in BUY or stronger** (no "upgrade to hold"). Big Brain still consumes
  the raw per-kind rows.
- **Hero chart: last-completed fiscal-year return.** A fourth figure (top-left,
  e.g. `FY25/26 +37.0%`) showing the basket's return over the last finished UK
  fiscal year (6 Apr → 6 Apr), alongside the FY-start markers.
- **UK fiscal-year markers on the hero chart (#2).** Faint dashed verticals at
  ~6 Apr each year (`FY25/26`, `FY26/27`), placed by interpolating the chart's
  own date→x grid.
- **Sparkline calendar alignment (#6).** The 30-day rolling-alpha and drawdown
  sparklines now map x by **date** over the basket's full span (shared with the
  main chart) and inset their plot area to match the chart's padding — so a given
  calendar date lands at the same x in all three. The alpha line now starts
  partway across (where its rolling window begins) instead of stretching from the
  left edge. New `_date_fraction` helper; hover crosshairs updated to match.
- **Value screen joins "since your last visit."** The localStorage diff now
  surfaces **new value-screen names** alongside new Big Brain ideas.

### Fixed
- **Cost basis resets on a full exit + re-entry.** `build_positions` now splits a
  ticker's history into trade cycles separated by full exits (running net units →
  0) and takes the baseline/return from the **active cycle only**. Previously a
  name bought, fully sold, then rebought later kept averaging the long-closed
  original entry into the cost basis — so the baseline (and modal chart) showed a
  large gain even when the *current* lot was roughly flat (e.g. CSCO). A partial
  trim (net stays > 0) is not a full exit, so it still keeps both buys. Also fixes
  the modal chart start date (now the re-buy) and unrealized P&L for re-entered
  names. (Prices remain trade-date market closes — a proxy, not real fills.)

### Notes
- **Discovery-only / shapes-not-amounts.** Watch names carry no position, so no
  share counts or amounts surface. Missing data for a name (no analyst coverage,
  a delisted symbol) drops that chip gracefully — the card never breaks.
- `watchlist.csv` schema is unchanged: `ticker` required, `note` optional. The
  separate `--watchlist-only` build mode (track a watchlist's performance
  equal-weighted) is untouched.
- New `QUICKSTART.md` — a concise fork-and-build guide for people who don't want
  the full README.
- New `test_watchlist_signals.py` + `test_chart_align.py`; `test_rating_moves.py`
  rewritten for the split two-column model; `test_positions.py` gains cost-basis
  reset cases. Suite now ~135 tests.

## v2.6 — Value screen · 20 June 2026

A new discovery lens. Where Big Brain reads *technical* signal-stacking and
Industry outlook reads *returns*, the **Value screen** reads **fundamentals**:
it surfaces S&P 500 names trading **near their 52-week low** that also clear a
set of quality/value checks — the "quality on sale" idea, built transparently
from public data (no proprietary black-box rating).

### Added
- **Value screen** — a new module below Big Brain, above Industry outlook. Six
  filters: **near a 52-week low** (a required gate — it's what makes this *this*
  screen), then scored on **cheap vs sector** (P/E below the sector's median P/E),
  **positive free cash flow**, **ROE &gt; 10%**, **positive revenue growth**, and
  **debt/equity &lt; 1.5**. A name must pass **all 6** (the near-low gate uses a
  tight &le;10% band, tuned against real counts); results are a scorecard table
  (P/E, P/B, ROE, Rev, FCF, D/E, 52w, pass-count) whose **cells shade by strength
  vs the others shown** (deeper = better; column headings carry hover
  explanations), ranked by deepest discount to sector peers, **up to 20 names in
  pages of 10** with flip arrows. Each row shows the price next to the ticker and
  a **`BB` tag** when Big Brain also flagged the name (fundamental-cheap *and*
  technically-stacking agree).
- **Universe fundamentals** — the monthly universe fetch now also caches
  `trailingPE`, `priceToBook`, `returnOnEquity`, `revenueGrowth`, `freeCashflow`,
  and `debtToEquity` (plus each name's 52-week-range position and sector), so the
  screen costs nothing per build. (ROE stands in for ROIC, which yfinance doesn't
  expose; "intrinsic value" is approximated by the sector-relative multiple — no
  DCF.)

### Notes
- **Discovery-only — excludes names you already hold.** Like Industry outlook and
  the Big Brain universe lane, this screen surfaces *new* ideas; it does not
  surface or re-rank your open positions. If you're sizing up a name you already
  own, this isn't the panel for it (by design).
- **Refreshed monthly.** The screen rides the universe cache (~30-day TTL), so the
  subtitle reads "as of {date}" — the data is only as fresh as that monthly fetch,
  not today's build.

### Also in v2.6
- **Big Brain pages by ownership** — with a full board, page 1 is now the names
  you *don't* own (ideas) and page 2 the names you *do*, so each arrow flip is a
  clean discovery-vs-portfolio switch (was 2-ideas-+-2-owned per page).
- **Industry-outlook count fix** — the "see all" drill-down modal now matches the
  card's headline count: it excludes held names and names without a 12-month
  return, so a card saying "4 tracked stocks" no longer opens a list of 7.
- **README setup rewrite** — the fork-and-build instructions are now a clean,
  beginner-friendly numbered walkthrough (fork → clone → install → add data →
  build → open), with GitHub Pages and advanced options split out separately.

### Tests
- `test_value_screen.py` — filters, the 52w-low gate, scoring, sector-median P/E
  (incl. the small-sector fallback), the all-6 floor + 20-row cap, sort order,
  held-name exclusion, `BB` tagging, and the render (table, pagination, subtitle,
  column-header tooltips, strength shading, empty state). Suite now 105 tests.

---

## v2.5 — Deeper market expectations, 8-card Big Brain, cap-weighted outlook · 20 June 2026

A breadth-and-polish pass driven by use. **Market expectations** stopped showing
the same handful of (often dull) Fed markets &mdash; the theme pool is now **20
markets** spanning macro *and* geopolitics/shocks, with a **Reshuffle** button
that cycles a 5-at-a-time window through them without repeats. **Big Brain**
doubled to **8 cards** (4 ideas + 4 owned) browsable two-couples-at-a-time, now
showing each name's **price in its native currency**. **Industry outlook** moved
from a straight average to a **market-cap-weighted** one, and **Rating moves**
stopped listing new ratings alphabetically.

### Added
- **Market expectations &mdash; Reshuffle + 20-theme pool** &mdash; `predictions.csv`
  broadened from 8 to 20 markets: macro (recession, rate cuts, CPI, GDP,
  unemployment, BTC) plus geopolitics/shocks (Taiwan, Iran, Ukraine, China&ndash;India/
  Philippines, G7, Israel&ndash;Indonesia). `PRED_MAX_ROWS` 8&rarr;20; the panel renders
  `PRED_WINDOW` (5) at a time and a **Reshuffle** button slides the window with no
  repeats until the pool is exhausted, then wraps. (Demo renders from the committed
  cache, now 20 rows.)
- **Big Brain &mdash; 8 cards with couple-flip arrows** &mdash; the board now carries up
  to 4 ideas + 4 owned (`_bb_merge_lanes` `n=8, per_lane=4`), shown 2:2 per "couple"
  with `&lsaquo; 1/2 &rsaquo;` arrows that swap to the alternate pair.
- **Big Brain &mdash; price on every card** &mdash; current price next to each ticker,
  shown in the name's **native currency** (Engie &rarr; &euro;, US names &rarr; $,
  UK &rarr; &pound;), reconstructed from the base price &divide; FX rate so the whole
  section is local-currency consistent with the universe ideas.

### Changed
- **Industry outlook is market-cap-weighted** &mdash; the per-group 12-month return is
  now `&Sigma;(ret &times; market_cap) / &Sigma; market_cap` (bigger companies count more),
  not a straight mean that let a small, volatile name dominate. Falls back to the
  simple mean if a group has no usable caps.
- **Rating moves ordered by resulting rating** &mdash; target-price moves still lead
  (by magnitude); the recommendation rows below now sort **strong buy &rarr; buy &rarr;
  hold &rarr; sell &rarr; coverage-dropped** instead of alphabetically. Panel cap 8&rarr;12
  so the ordered list stays visible on high-target-churn days.
- **Hero title is dynamic** &mdash; "The basket since &lt;month&gt;" now derives from the
  first transaction (was hardcoded "October &rsquo;24"), so a fork shows its own start.
- **Attribution credits Opus 4.8** &mdash; footer reads "built with Claude Opus 4.8";
  README body text updated 4.7&rarr;4.8 (notes 4.7 as the initial model).

### Fixed
- **Mobile: industry-attribution contribution bar renders** &mdash; it was
  `display:none` below 900px, which hid the cell but not the column header, leaving
  a blank column. The bar now renders compactly (120px) and rides the section's
  existing horizontal scroll.

### Tests
- 91 passing (up from 78). New: market-cap weighting, native-currency cards,
  rating-moves ordering, market-expectations reshuffle, 8-card pagination.

---

## v2.4 — Equal-weight basket, value-weight mode, Signal map, mobile fix, +50 quiz · 13 June 2026

A methodology pass and a readability pass. The basket is now **equal-weighted**
(each position = one unit), removing a rebase bias where a stock split or heavy
scale-in could make a name look like a 10&times; position and drag the headline
return down. An opt-in **value-weight mode** restores capital-weighting for
anyone who supplies real share quantities. The conviction quadrant is replaced
by a far more legible **Signal map**, and one CSS root-cause fix ends the mobile
horizontal-overflow that was clipping every section.

### Added
- **Value-weight mode** (`WEIGHT_MODE` env var or `--weight value`) &mdash;
  opt-in capital weighting by real `shares &times; price`. Reads real quantities
  from `transactions.csv` (`shares`) or a quantity column in `log.xlsx` if one is
  present; otherwise falls back to one unit per position. Default stays **equal**
  (privacy-driven, no monetary scale). `build_positions` and the basket MTM both
  branch on the mode; everything downstream reads `weight` and follows.
- **Signal map** &mdash; replaces the conviction-vs-signal quadrant with a
  **beeswarm**: every open position placed along a bearish&harr;bullish technical
  axis, jittered vertically so none overlap, coloured by return (green up / red
  down), with hover tooltips and only the extremes labelled. (Equal weight
  removed the old size axis and a holding-tenure axis clustered badly &mdash; the
  beeswarm is collision-free by construction.)
- **Market expectations &mdash; question subtitles** &mdash; each row now shows
  the underlying market question beneath the theme ("Fed rate decision" &rarr;
  "Will the upper bound&hellip; be above 5.25%? &mdash; 0%"), so the % has
  meaning. Themes expanded toward **political / shock** markets (Fed emergency
  meeting, government shutdown, debt ceiling, tariffs, China&ndash;Taiwan).
- **+50 quiz questions** (50 &rarr; 100) &mdash; 5 entry-level + 5 hard per
  category (25 + 25), same cloze/direct mix, plus an optional `difficulty` field.
- **Watchlist-only mode** (`--watchlist-only`) &mdash; build the whole dashboard
  from `watchlist.csv` with **no trade history**: each ticker is tracked
  equal-weight from its window start, so a newcomer gets the full per-ticker
  briefing (signals, analyst, news, Big Brain, Signal map) without modelling a
  single trade. Banner + hero relabel to "Your watchlist". Lowers the
  barrier-to-try for forkers.
- **Broker-agnostic CSV import** &mdash; `transactions.csv` now accepts common
  header variants (`symbol`/`quantity`/`side`/&hellip;) and free-text actions
  ("Market buy", "Sold", "B"); only ticker/date/action are required (no quantity
  column &rarr; one unit per row), so most brokers' exports work with little
  editing.

### Changed
- **Equal-weight basket** &mdash; `build_positions` collapses every position to
  one unit; the basket series is the equal-weight mean of per-position returns
  (closed positions frozen at their realized return so closing a winner doesn't
  drop the line). Currency exposure, contribution, industry attribution and
  analyst-upside all follow. The **win/loss ratio is now %-based** (no &pound; in
  the hero stat). The badge tooltip still shows the raw buy/sell counts.
- **Hero stats** &mdash; `Annualized` dropped from the default set (it
  duplicated the chart's return); still selectable in the picker. The
  **since-you-last-looked** banner is now a compact pill directly under the stat
  strip &mdash; and a latent bug where `display:flex` overrode the `hidden`
  attribute (an empty orange bar on first visits) is fixed.

### Fixed
- **Mobile horizontal overflow** &mdash; a wide table forced the single grid
  track to its min-content, blowing the whole page past the viewport and
  clipping every section (Big Brain included). `min-width:0` on the module grid
  items lets the inner scrollers scroll instead; the 2-column regret +
  diversification grids collapse to one column; the news feed caps to half the
  screen height.
- **Market expectations** &mdash; theme links point to the Kalshi **series**
  page (the raw event-ticker path 404'd); a **0pp** delta now renders neutral
  instead of misleading green/red.

## v2.3 — Market expectations, Big Brain memory, since-you-last-looked, conviction quadrant · 13 June 2026

Extends the v2.2 decision surface with a forward-looking **sentiment** layer,
a sense of **memory** (how past calls played out), a **welcome-back** diff, and
a portfolio-wide **conviction-vs-signal** lens. Plus three fixes surfaced in
day-to-day use.

### Added
- **Market expectations module** — prediction-market sentiment from **Kalshi +
  Polymarket**. A row per curated theme (Fed decision, recession, S&amp;P range,
  market-crash, &hellip;): implied-probability % + a bar that mirrors it +
  **since-last-build &Delta;** + a source badge, sorted by |&Delta;| so the
  biggest movers lead. Curation is a single committed `predictions.csv`
  (theme + an explicit `source` column, which dissolves multi-source dedup);
  the build auto-resolves the current open market per theme. Two fetchers
  behind one normalized record via stdlib `urllib` (no new runtime dep), each
  graceful-skip on failure. **Build-time only** &mdash; the daily demo/CI
  rebuild renders from the committed cache and makes **no** network calls to
  the prediction APIs. A one-line legend explains what the %, bar and &Delta;
  mean. Frame: market-implied odds, shapes-not-amounts, not advice.
- **Big Brain macro callout** &mdash; a pinned full-width strip above the
  Big Brain 2&times;2 when a tracked prediction market moves &geq; 8pp
  build-over-build, related to the basket's equity exposure
  ("recession odds +8pp &rarr; you're ~95% equities").
- **Big Brain memory** &mdash; when a name Big Brain flags now was flagged
  before, the card carries a small "flagged 3 weeks ago &mdash; +12% since"
  line, so the board becomes accountable for its past calls. Backed by a
  committed `data/bigbrain_log.csv` (date / ticker / price / archetype &mdash;
  no &pound;, no shares); the real build appends, the demo skips.
- **"Since you last looked" banner** &mdash; a dismissible strip below the hero
  that diffs the current page against a `localStorage` snapshot from your last
  visit: basket &Delta;pp, new Big Brain idea names, and any tracked prediction
  market that shifted. Shows once per new build; nothing on a first visit.
  Pure client-side.
- **Conviction-vs-signal quadrant module** &mdash; a full-width SVG scatter of
  every open position: **x** = a 0&ndash;100 technical signal score
  (RSI distance-from-50 + trend + momentum), **y** = position weight, dot
  **colour** = bullish/bearish. Surfaces the mismatches a table hides &mdash;
  a big position with a quiet signal (top-left), a small position screaming
  (bottom-right). Only the ~12 standouts are labelled so a 100+-name basket
  stays readable; every dot clicks through to its modal.
- **`test_predictions.py`** (15 `pytest` cases) for the prediction layer;
  `test_bigbrain.py` expanded to 50 (memory, quadrant score/data/render,
  analyst-snapshot age-gate). 65 tests total.

### Changed
- **Rating-moves baseline is now stable (~weekly).** The "prior" analyst
  snapshot only refreshes when it's missing or &gt; ~6 days old, instead of
  being overwritten every build. Previously the baseline reset to *current* on
  every run, so target/recommendation moves only ever flashed for a single
  build and then vanished; they now measure against a meaningful reference and
  accumulate over time.

### Fixed
- **News panel could render empty.** A saved source-filter
  (`localStorage`) that no longer matched the live worker's feed set (which has
  narrowed over time) hid every headline until you clicked a chip.
  `applyNewsFilter` now falls back to "All" when the chosen source matches no
  rendered rows, and re-persists `*` so it self-heals.
- **Lazy modal could stay permanently blank.** A transient failure of the v2.0
  sidecar fetch (e.g. during a GitHub Pages redeploy window) marked the ticker
  "hydrated" with no data, so reopening never retried. The ticker is now only
  marked hydrated when the fetch actually succeeds.
- **Quiz repeated the same question.** The picker now excludes the
  last-shown question, so you never get the same one twice in a row across
  opens or "Next".

---

## v2.2 — "Big Brain says" discovery board · 5 June 2026

Turns the dashboard from a data display into a **decision surface**. A new
top-of-stack module reads every metric the build already computes and surfaces
the four names where the most is happening — leaning toward **discovery**
(stocks the author doesn't own yet) rather than restating the current basket.
Ships with the project's first automated test suite.

### Added
- **"Big Brain says" discovery board** — a full-width 2&times;2 of four
  colour-coded cards, pinned at the top of the module stack. Two cards come
  from a **universe-discovery lane** and two from the author's **live basket**;
  a sold position can steal a basket slot when it out-signals an open one.
  Each card carries a punchy one-line verdict, evidence "pills" (e.g.
  `RSI 71`, `#2 weight`, `2.3x vol`, `target -9%`), and a best-effort **real
  news headline** (title + publisher, linked out) when a recent one exists.
  - **Signal-stacking engine.** Per ticker, ~18 flag detectors across five
    domains (position, trend, flow, street, news) fire from the existing
    `quant_metrics` / `signals` / `contrib` / `rating_moves` data. A stack
    score sums flag weights and applies a **domain-diversity multiplier**
    (`1 + 0.25 &times; (distinct_domains - 1)`, capped at 2.0), so a name
    flagged across four different panels outranks one with four flags from a
    single panel — surfacing cross-panel correlations a daily scan misses.
  - **Universe shortlist + deepen.** The ~500-name reference universe is
    pre-ranked on already-cached outlook fields (analyst upside &times;
    coverage + 12-month momentum + recommendation); the top ~40 are then
    "deepened" — OHLCV + news fetched, quant/signals computed — so unowned
    names stack signals on equal footing. Cached to
    `data/bb_universe_ohlcv_cache.parquet` (TTL-style reuse) to keep builds
    fast. A `beats_your_sector` relational flag ("outpacing every semi you
    own") keeps idea cards distinct from the Industry-outlook leaderboard.
  - **Colour-coded card types**: red `Bleeding` / amber `Running hot` /
    green for constructive held names; blue `Setup you're missing` (or the
    neutral `On the radar` when no portfolio relationship is computed) for
    unowned ideas; green `Ran without you` for sold names that kept climbing.
    An ownership badge (`held` / `not owned` / `sold`) sits on every card.
    The 2&times;2 collapses to a single column under 760px.
  - **Privacy preserved.** Cards use shapes not amounts throughout — RSI, %,
    pp, weight *rank*, volume ratio, holding-period days — never £ figures or
    share counts, consistent with the rest of the dashboard.
- **First automated tests** — `test_bigbrain.py` (38 `pytest` cases) locks the
  pure Big Brain logic: flag detectors, the diversity-weighted scorer,
  severity mapping, archetype matching, the two-lane 2+2 selection with
  backfill, the universe shortlist ranking, the relational flag, and the
  render markup. New `requirements-dev.txt` pins `pytest`.

### Changed
- **Module order**: `Rating moves` now sits directly under `Re-entry ideas`
  (both are analyst-signal modules), and `Industry attribution` now sits
  directly under `Basket diversification` (both are portfolio-level lenses).
  Saved per-visitor layouts are unaffected; only the shipped default changed.

---

## v2.1 — Quiz feature, modal axis polish, closed-list signal triage · 3 June 2026

A UX-polish release that also extends the v1.9 educational layer with a
50-question finance-knowledge quiz (5 categories, medium difficulty,
practical tone). Four other friction points noticed during day-to-day use
get closed, including the visible text-stretch in the modal chart axis
labels (the visual cost of v1.8 T1's `preserveAspectRatio="none"`
decision — now isolated rather than reverted).

### Added
- **Finance-knowledge quiz** (`Quiz` button in the top-right cluster).
  50 medium-difficulty questions across 5 categories complementary to
  the Pocket Lesson topics: **Market mechanics** (settlement, order
  types, dark pools, IPO mechanics, exchange structure), **Corporate
  actions** (splits, spinoffs, M&amp;A, rights, buybacks, DRIP, tender,
  ex-div), **Beyond equities** (yield curve, credit spreads, ratings,
  ETF vs MF, commodities, TIPS, callable bonds, money market),
  **Derivatives** (covered call, Greeks, IV, futures vs forwards,
  straddle, cash-secured put, put-call parity), **History &amp; regs**
  (1929, 1987, 2008, Glass-Steagall, circuit breakers, Dodd-Frank,
  MiFID II, SEC, FCA, Sarbanes-Oxley). Each question is 3-option
  multiple choice with a 1-sentence explanation revealed on answer.
  Correct answers flash green via a `@keyframes flashCorrect` pulse;
  the monthly score (e.g. `7/10`) bumps with a `@keyframes scorePop`
  scale + color punch. State (seen set, monthly counters) persists in
  `localStorage` as `quizSeen` + `quizMonthly`, with auto-reset of
  monthly counters on each calendar-month flip and seen-set recycle
  when 90%+ of the pool has been answered. Authoring cost: 10 questions
  per category, balanced topic coverage within each.
- **HTML overlay for modal chart axis labels.** Y-axis percentages,
  x-axis dates, and the `B` / `S` characters inside transaction markers
  now render via an `.modal-chart-labels` div positioned absolutely on
  top of the SVG, with label positions computed in CSS percentages
  mapped from the same viewBox coordinates the SVG uses. The SVG keeps
  geometry (polyline, grid lines, baseline, area gradient, hover
  crosshair, transaction circles); HTML carries everything text-bearing.
  Result: axis labels render at native browser DPI instead of inheriting
  the SVG's ~1.93× non-uniform horizontal stretch. v1.8 T1's
  precomputed-geometry win (resize-free chart, ~150-300ms saved on first
  modal-open) is preserved — only the visible cost (distorted text) was
  isolated and fixed.
- **Closed-positions default sort by Signal** (col 4). Clicking the
  Closed filter chip now re-sorts the table by Signal instead of the
  Open-mode default (Since-baseline, col 9). Like-signal rows group
  together for fast pattern-spotting — eight consecutive "Trending up"
  closed positions at the top of the list make it obvious which exit
  pattern recurs most often. Switching back to Open restores the
  original sort. Sector chips don't trigger the resort; only the status
  chips do.
- **Industry attribution bar labels**: each bar in the Industry
  attribution table now carries an inline numeric label at its tip
  (e.g. `+29.88`). Short bars place the label outside (right of the
  bar tip, color-matched to the fill); long bars (~30%+ of the
  half-width, typically the top 1–2 contributors) flip the label
  INSIDE the bar in dark text on the bright fill, so the dominant
  contributor's number never overflows the scroll container. The
  Contrib column still carries the exact `pp` figure for tabular reading.
- **Quant signal hover interpretations**: each of the five modal quant
  cells (VS 200D, ATR 14D, RSI 14D, 52W POS, Volume) now exposes a
  native HTML `title` tooltip with a value-aware reading. RSI 82 →
  "Overbought (>70) — strong recent buying; momentum may exhaust soon",
  52W POS 100% → "Near 52-week high — potential resistance or strong
  momentum signal", etc. Interpretation is generated client-side from
  the value + threshold zones (zero bytes added to the per-ticker HEAVY
  payload).

### Changed
- **Top-right control toolbar consolidated + iconified**: the four-button
  palette switcher (Default / Soft Dark / Light / Amber) collapses to a
  single button that cycles through the four palettes on each click. All
  topbar buttons are now icon-only — a sliders glyph for Edit layout,
  a brain for Pocket lesson, a question-mark-in-circle for Quiz, and a
  filled circle in `var(--accent)` for Palette (the circle's color
  follows the active palette so the active theme is visible at a
  glance). Hovering any button slides a 150ms-faded `data-tooltip`
  pseudo-element below with the human-readable name (e.g.
  POCKET LESSON, QUIZ). Reset (undo arrow) and Desktop view (monitor)
  also gain icons for visual consistency. Topbar horizontal footprint
  drops ~67% vs the v2.0 text buttons. State persistence unchanged —
  `stocks-dashboard-palette` localStorage key still holds the chosen
  palette name across page loads. `aria-label` retained on every
  button for screen-reader access.
- **Industry-attribution label format**: dropped the redundant `+`
  prefix from positive labels (color carries the sign), and labels now
  anchor at the axis line on the side opposite the bar tip (positives
  right-aligned to the left of axis, negatives left-aligned to the
  right). Same-sign labels form a tight vertical column at the axis;
  digit count (e.g. `1.49` vs `29.88`) is visible by horizontal extent
  rather than label position. Bars and labels never overlap regardless
  of magnitude — the v2.1 part-1's inside/outside conditional became
  unnecessary and was removed.

### Internal
- New constant `QUIZ_POOL` (50 entries × ~250 bytes ≈ 12 KB inline so
  the quiz works immediately on toolbar click without waiting for HEAVY
  fetch). Schema: `{id, category, format, question, options[3], correct,
  explanation}`.
- New IIFE `setupQuiz()` carrying the state engine (load / save /
  pickNext / recordAnswer) plus modal show/hide/answer wiring. ~150
  lines including the rendering + animation triggers.
- New helper `quantTitle(k, v)` in the modal render path builds the
  threshold-aware interpretation strings on demand.
- New CSS classes: `.modal-chart-labels` (axis-label overlay container),
  `.y-tick`, `.x-tick`, `.txn-marker` (HTML label positioning), plus
  refreshed `.ia-bar-label` / `.pos` / `.neg` (no longer needs inside
  variants).
- `renderBigChart` now builds `labelsHtml` alongside the SVG inner HTML
  and writes to `.modal-chart-labels.innerHTML` after the SVG is set.
  Cleared on every render so prior-ticker labels don't bleed into the
  loading state.
- The sort-on-mode-change logic in the chip-click handler checks for
  the `.chips-sectors` parent class so sector-filter chip clicks don't
  trigger a resort — only status chips do.

### Deferred (v2.2 or later)
- **`Purchased` → `Sold` column for closed positions** — user-flagged
  consistency concern. Header label change per-filter is unusual UX;
  needs a sit-down to decide between (a) per-filter header rewriting,
  (b) a separate "Sold" column visible only in Closed mode, or (c) a
  neutral "Last action" column with status-dependent date.

---

## v2.0 — Lazy-loaded modal data + code-review fixes · 2 June 2026

The dashboard had grown to a 2.44 MB single-file payload by the end of
v1.9. v2.0 splits that into a 1.38 MB lean shell + a 1.07 MB sidecar
payload fetched on idle &mdash; the browser parses 43% fewer bytes
before first paint. Modal opens stay instant (the sidecar is usually
already cached by the time the user clicks). Paired with two fixes
surfaced by a code-review pass against the v1.9 baseline.

### Added
- **Lazy-loaded modal data**: per-ticker fields used only inside the
  ticker-detail modal (chart polyline, transactions, FX attribution,
  P&amp;L breakdown, news, quant signals) now live in
  `docs/data/payload.json` rather than inline. The page ships only the
  light fields needed by the main table (`name`, `sector`, `total`,
  `ytd`, `signal`, &hellip;), then `requestIdleCallback` prefetches the
  sidecar after first paint. First modal-open merges the heavy fields
  into `DATA[tkr]` &mdash; subsequent opens are instant via Promise
  memoisation. Cold-path fallback (user clicks before prefetch resolves)
  shows a brief loading spinner in the chart area. Cache-busted with
  `?v={build_timestamp}` so post-rebuild visitors always see fresh data.
- **Spinner + "Loading chart…" overlay** inside `.modal-chart-wrap` for
  the cold-path case, animated via a CSS `@keyframes modalSpin`.

### Fixed
- **Desktop-mode toggle leaving the topbar off-screen** (pre-existing
  bug since v1.7, surfaced during v2.1 verification). On viewports
  &le; 900px wide, clicking the "Desktop view" icon sets
  `body.force-desktop` which gives the page `min-width: 1100px` —
  making it wider than the viewport. The topbar was positioned
  `right: 28px` from the (now 1100px) container's right edge,
  which is ~120px past the viewport edge on a 950px window,
  so the controls became invisible. Fixed by switching the
  topbar to `position: fixed` only when `body.force-desktop`
  is active, anchoring it to the viewport rather than the
  container. Tapping the same icon again exits desktop view
  normally.
- **Empty-contributors crash (H1)**: `main()` printed
  `Contributors: top {contrib.iloc[0].name}` without guarding for an
  empty `contrib` DataFrame. Triggers only when every position is closed
  (no open positions left). Render path was already guarded; only the
  stdout log was exposed. Now prints `Contributors: none (no open
  positions)` instead of `IndexError`-ing.
- **YTD silently wrong for tickers with &lt;1y of history (M1)**: the
  fallback when `ytd_sub` was empty used `avg_buy_price`, which means
  "YTD" displayed return-since-buy rather than return-since-Jan-1
  &mdash; a misleading number for any future recent-IPO ticker. Changed
  the fallback to `NaN` so the column renders as `&mdash;` instead. No
  current basket ticker hits the fallback (every position predates
  `START_DATE = 2024-10-14`); the fix is forward-looking.

### Internal
- **Code-review subagent pass** against the v1.9 baseline using the
  `code-reviewer` subagent from the Claude Code [`feature-dev`
  plugin](https://github.com/anthropics/claude-code) (official
  marketplace `claude-plugins-official`). Other Claude Code users can
  enable it via the in-app plugin manager (`/plugin`) and then dispatch
  it on any repo via the `Agent` tool with
  `subagent_type: "feature-dev:code-reviewer"`. The pass surfaced 4
  findings (1 HIGH, 3 MEDIUM), 2 fixed (H1, M1), 2 deferred (Atom feed
  link extraction in the Worker &mdash; no current Atom feeds, dead
  path; `yfinance` single-pair MultiIndex handling &mdash; doesn't
  trigger on the pinned 1.4.0). Privacy audit: clean across the board
  &mdash; `shares = 1.0` convention holds, `r.weight` resolves to price
  not invested capital, no author-name strings in code paths.
- **New constants**: `HEAVY_JSON` (sidecar path), `LIGHT_KEYS`
  (frozenset of fields kept inline).
- **New helpers**: `split_payload(full) -&gt; (light, heavy)` runs at
  render time to partition the per-ticker payload dict.
- **`HEAVY_URL` JS const** controls the lazy/inline branch &mdash;
  non-null for `docs/index.html`, `null` for `demo.html` (which keeps
  the single-file model so forkers can copy one file and run).
- **CI workflow unchanged** &mdash; per the v1.5 architecture decision,
  CI only rebuilds `demo.html` + `data/*.parquet`. The new
  `docs/data/payload.json` is committed by the author on feature
  rebuilds, same publishing pattern as `docs/index.html`. Expected repo
  growth ~15 MB/year (1 MB per shipped feature × ~10 ships).
- **`daily_rebuild.ps1` updated for v2.0**: the local scheduled-task
  script that auto-rebuilds + auto-pushes nightly now classifies
  `docs/data/*` as "safe to discard before rebuild" (otherwise the
  pre-flight check would abort on a modified `payload.json`) and stages
  `docs/data/` alongside `docs/index.html` + `data/` for the nightly
  commit. Without this, the daily auto-refresh would have broken on the
  first run after the v2.0 push.
- **`docs/index.html`**: 2444 KB &rarr; 1378 KB. **Initial-paint
  parsing cost**: ~200 ms &rarr; ~80 ms estimated. Total wire bytes
  basically unchanged (sidecar adds back what HTML lost).

### Deferred
- **Atom feed link extraction** in `worker/index.js` (no current Atom
  feeds in `FEEDS`).
- **`download_fx` MultiIndex defensiveness** in `build.py` (the
  pinned `yfinance 1.4.0` doesn't trigger the edge case).
- **Structural refactor of `build.py`** into modules &mdash; deferred
  again; the file is now ~7220 lines and pushes against the threshold
  where a split starts paying off.
- **Dividend tracking, sector heatmap** &mdash; still in the backlog.

---

## v1.9 — Educational layer + polish · 2 June 2026

A new opt-in educational layer (Pocket lesson card) gives 100
beginner-friendly explainers tied to dashboard concepts, plus a
currency exposure section and a sweep of polish: drawdown sparkline
hover, per-segment colour on the modal chart, build-health footer
breakdown, and a silenced favicon 404.

### Added
- **Pocket lesson card**: opt-in toggleable card with 100 hand-curated
  3&ndash;4 sentence lessons tied to dashboard concepts &mdash; TWR,
  Sharpe, drawdown, alpha, RSI, sector concentration, the 2&times; ATR
  stop, and more. Category filter chips (Returns / Risk / Behavioural /
  Technical / Analyst / Macro / Trading / Diversification / Dashboard /
  Concepts) narrow the pool; random pick on load + Next-tip rotation.
  Default off; preference persists in `localStorage`.
- **Currency exposure section**: horizontal stacked bar showing
  open-position cost basis split by FX currency, with a per-currency
  legend and a concentration warning above 80%. Useful as a reality
  check against the "I just hold international stocks" framing &mdash;
  most baskets are 70&ndash;90% USD by cost basis even when they look
  diversified by name.
- **Drawdown sparkline hover**: crosshair + dot + date/value tooltip
  mirroring the alpha-sparkline hover.

### Changed
- **Per-segment colour on the modal chart**: each per-ticker modal
  polyline now splits at every zero crossing &mdash; green where the
  position was above its baseline, red where it was below. Interpolation
  lands the colour flip exactly on the baseline. Closed losers that
  recovered (and now total positive) show the period-by-period story at
  a glance rather than hiding under a single "green = profitable" stroke.
- **Build-health footer breakdown**: the footer reads
  `Build: 187/187 tickers (185 held + 2 watch-only)` instead of the bare
  `187/187` that didn't reconcile with the basket size shown elsewhere.

### Fixed
- **Favicon 404**: every page load was logging a single
  `favicon.ico 404` console error. Replaced with an inline SVG
  data-URL favicon (small line-chart glyph in the accent colour);
  no new file, no build pipeline change.

### Internal
- New helpers: `compute_currency_exposure()`, `render_currency_exposure()`,
  `_pocket_lesson_category()`, plus a `segments` field added to the
  `_modal_polyline_d()` payload.
- `POCKET_LESSONS` constant: 100 entries authored inline, retro-tagged
  with categories at module load via title-prefix mapping
  (`POCKET_LESSON_CATEGORIES`).
- README screenshots refreshed end-to-end against v1.8/v1.9 visuals:
  hero, modal, outlook+news, edit-layout. Added pocket-lesson and
  currency-exposure shots.
- `docs/index.html` grows from ~2.18 MB to ~2.44 MB (+12%) on the
  combined feature additions.

### Deferred to later
- Lazy-loaded modal data &mdash; spec written, held for v2.0 audit
  pass when the structural changes can land together (see local
  `lazy-modal-spec.md`).
- Dividend tracking, sector heatmap.

---

## v1.8 — Tighter and broader · 1 June 2026

The polish debt from v1.7 closes (T1&ndash;T3), the universe layer widens
from 150 hand-picked names to the full S&P 500 (T4), and the hero gains
one new visualization &mdash; an inline drawdown sparkline (T5). Then a
follow-up bug-fix pass (B1&ndash;B6) cleared a number of edge cases that
only surfaced once the new data was rendering.

### Added
- **Drawdown sparkline inset**: a thin red line beneath the alpha
  sparkline plots peak-to-trough drawdown at each date over the full
  basket history. The header pill shows the current drawdown (e.g.
  `-0.1%`) and the worst seen (`worst -15.6%`) so the eye can answer
  "how close are we to the prior trough?" without scrolling.
- **YTD return in the hero subtitle**: alongside total + annualized,
  a new YTD % uses true compounding from the last basket value before
  Jan 1 to the latest (`((1+final/100)/(1+jan1/100) - 1) * 100`), not
  the pp-delta on cumulative %.

### Changed
- **Universe expanded to S&P 500**: `universe.csv` jumps from 153
  hand-picked names to the full S&P 500 (503 tickers across 112
  industries). The industry-outlook section now reflects a much richer
  industry mix &mdash; utilities, specialty machinery, regulated
  industrials &mdash; that were thinly sampled before. Class-share
  symbols normalized (`BRK.B` &rarr; `BRK-B`) so yfinance resolves them.
- **Alpha sparkline per-segment color**: the 30-day rolling alpha line
  now splits at every zero crossing &mdash; green above the baseline,
  red below &mdash; instead of using one single color picked from the
  *latest* value. Interpolation lands the color flip exactly on the
  baseline, not the next data point.
- **Closed-position modal label**: closed positions now read
  "between [first buy] and [last sell]" instead of "since [first buy]"
  so the headline % is clearly buy-to-sell, not a current-date return.

### Fixed
- **Hero vs-SPY shading alignment** (T2 / B6): two bugs collapsed
  into one symptom. First, the SPY polyline string was built *before*
  the date-grid remap while the vs-SPY polygons were built *after*, so
  the polyline used SPY's own evenly-spaced x grid and the polygons
  used basket's grid &mdash; visible as a 0.3&ndash;0.5 px gap between
  the dashed gray line and the shading boundary. Remap now runs first.
  Second, when basket has trailing dates SPY doesn't (weekend builds
  where European tickers extend basket past SPY's Friday close), the
  shading had a visible gap at the right edge. The polygon iterator
  now extends one final segment using SPY's last value held flat &mdash;
  the SPY polyline itself stops honestly at its real last data point.
- **Unusual-volume chips disappeared on weekend/holiday builds** (B1):
  the chip detector compared `prices.at[last_idx, tkr]` to
  `prices.at[prev_idx, tkr]`. On a Monday-before-US-open or weekend
  build, `last_idx` falls on a date with no US ticker prices, so all
  32 cache-flagged candidates returned NaN and the row rendered empty.
  Each ticker now uses its own last 2 *valid* prices.
- **Weekly-movers list included closed positions** (B3): the per-week
  top/bottom-5 mover lists walked every ticker in `returns`, but
  `prices.ffill()` keeps a closed ticker's series alive forever. A
  ticker sold in Jan 2025 still topped/bottomed weekly movers for
  every week after. Now each week filters by the ticker's
  `[first_buy_date, last_action_date]` hold window.
- **Modal scroll didn't reset on filter or ticker change** (B5):
  switching from the "Open" filter chip to "Closed" left the table
  scrolled to wherever you'd been; opening a new ticker modal opened
  it scrolled to the previous ticker's last position. Both now reset
  to top.

### Internal
- **Modal chart polylines precomputed in Python** (T1): coordinate
  mapping for the per-ticker modal chart moves out of JS into a fixed
  1000&times;600 viewBox. The SVG uses `preserveAspectRatio="none"`, so
  the browser natively scales to whatever size the modal renders at and
  the resize handler is gone entirely. Saves ~150&ndash;300 ms on first
  modal-open and removes one source of layout coupling. Per-ticker
  payload gains a `chart` field (points string, zero_y, axis ticks);
  the JS render uses these directly with a defensive fallback for any
  ticker missing the field.
- New helpers: `_modal_polyline_d()`, `compute_drawdown_series()`.
- No new dependencies. `docs/index.html` grows from ~1.93 MB to ~2.18 MB
  (+13%) on the precomputed polyline data &mdash; trade for simpler JS.

### Deferred to v1.9
- Drawdown sparkline hover layer (currently static; no date/value
  tooltip on mouseover).
- Per-segment color on the modal chart itself (today still a single
  color based on the position's total return sign).

---

## v1.7 — Customizable stats + drill-down modals · 31 May 2026

The hero stats become user-pickable, and most numbers on the page now
drill into a focused info modal showing the breakdown.

### Added
- **Configurable hero stats**: pick 5 of 10 stats via edit-mode (drag to
  reorder, checkbox to toggle, persisted to `localStorage`). Default
  selection = annualized return, Sharpe, win rate, win/loss ratio, avg
  analyst upside; the rest (total return, max drawdown, top contributor,
  top detractor, open positions count) are opt-in.
- **Rating-moves panel**: diff of this build's analyst cache vs last
  build's surfaces target-price changes &geq; 5% and recommendation
  shifts since the last refresh. Stored as `data/prior_analyst_cache.parquet`,
  refreshed automatically.
- **Unusual-volume chips**: pinned amber pills near the hero subtitle
  for open positions trading on >2&times; their 63-day average volume
  with a &gt;1% day move. Up to 3 chips; click any to drill into the
  ticker modal.
- **Click-to-expand drill-down modals** (T11&ndash;T15) via a new shared
  info-modal element layered under the existing ticker modal:
  - Industry-outlook cards &rarr; modal listing every ticker in that
    industry from the universe, sorted by 12-mo return.
  - Industry-attribution rows &rarr; modal listing every open position
    in that industry with weight, return, contribution.
  - Diversification "Best diversifiers" + "Most correlated pairs" ticker
    symbols &rarr; ticker modal.
  - Histogram-bar columns &rarr; modal listing every pair whose
    correlation falls in the clicked bucket.
  - Hero-chart weekly clicks &rarr; modal with that week's top 5 up &amp;
    down movers across held tickers.
- **Stacked modal semantics**: clicking a ticker inside an info modal
  opens the ticker modal *on top*; Escape closes the topmost first,
  then the underlying info modal on the next press.
- **30-day alpha sparkline hover**: shows date + value at the nearest
  point on mouse-move; crosshair + dot mark the position.
- **Mobile detractor cards**: below 700px, the 7-column "Exit strategy"
  table collapses to a 3-card stack with just the actionable tags
  (signal &middot; analyst &middot; suggested action); tap opens the
  ticker modal for full numbers.
- **Desktop-view override toggle**: a "Desktop view" button (visible on
  narrow viewports) forces the full desktop layout via `min-width:1100px`
  on the body -- the page becomes horizontally scrollable on phones for
  users who want full information density. Wikipedia / Reddit pattern.
  Persisted in `localStorage`.

### Changed
- Universe-only tickers (in `universe.csv` but not in your basket /
  watchlist) now open a "universe only" fallback info-modal instead of
  silently failing, showing the limited fields we have (name, industry,
  12-mo return, cap tier).
- `compute_basket_correlation` now returns the full pair list alongside
  the histogram and summary stats so T14's bucket-drill-down can filter
  in JS without a round-trip.
- Edit-layout discovery tooltip now positions itself dynamically against
  the Edit button's actual viewport rect (was hardcoded to `right:24px`,
  which misaligned with the palette toggle).

### Internal
- New `build_aux_payload()` helper assembles per-modal lookup tables
  (`industries`, `sectors`, `pairs`, `weekly_movers`) into a single JSON
  payload (`AUX_DATA`) consumed by the modal click handlers.
- New `_safeOpenTicker()` JS helper routes ticker-clickable elements
  through the universe-fallback path automatically.
- Stack-aware Escape handler consolidates ticker + info modal close
  routing into a single keydown listener.

### Deferred to v1.8
- **T16 precomputed modal chart polylines**: a perf optimization (&sim;200ms
  saved on first modal open) that requires migrating the modal chart
  to a fixed-viewBox coordinate system. Reverted from v1.7 scope as the
  visual-regression risk outweighed the marginal benefit.
- **Hero chart SPY-shading polygon alignment**: the green/red area
  between basket and SPY can mis-align with the SPY polyline by ~1 px
  near crossover points. Fix likely involves z-ordering the SPY line
  on top of the shading polygon.

---

## v1.6 — Risk-adjusted metrics + UX polish · 31 May 2026

Hero numbers get smarter (vol-adjusted, magnitude-aware, alpha-trended) and
the edit-mode UX stops looking glitched. Backing fetch layer also gets a
small observability boost.

### Added
- **Annualized return** in the hero subtitle alongside total return
  (geometric, gated below 3 months elapsed to avoid extrapolation noise).
- **Sharpe (1y)** stat card replacing Max Drawdown -- weekly log returns
  annualized via &times; &radic;52, risk-free = 0 (project convention).
  Color-banded green &geq; 1, red &lt; 0.
- **Win / loss ratio** stat card replacing Top Contributor -- realized
  &pound; magnitude of average win vs average loss. Distinguishes "70% win
  rate with tiny wins and huge losses" from genuinely good strategies.
- **30-day rolling &alpha; sparkline** beneath the hero chart -- excess
  basket return over SPY in trailing pp, with current value color-coded.
- **Build-health footer line**: surfaces silent yfinance failures
  (e.g. delisted tickers) that previously hid in stderr.
- **One-time edit-layout discovery hint**: pulse + tooltip on first ever
  page load, gated by `localStorage["edit-layout-discovered"]`.

### Changed
- **Hidden modules in edit mode** now collapse to a slim strikethrough
  placeholder bar instead of full-width dimmed content -- removes the
  "page looks broken" impression first-time visitors had.
- Hero subtitle wording: lead with the performance numbers, push the
  methodology note ("TWR, renormalized") to a dimmer secondary tier.
- Max Drawdown + Top Contributor stats stay computed in scope (no
  observable card) -- forthcoming v1.7 stats registry makes them
  opt-in via the edit-mode UI.

### Internal
- Every yfinance fetcher (`download_ohlcv`, `fetch_meta`,
  `fetch_analyst_data`, `fetch_ticker_news`) now returns its failed-ticker
  set as part of a tuple so `main()` can aggregate for the build-health
  footer. Two callers inside `fetch_universe_outlook` updated to unpack.

---

## v1.5 — Per-ticker context + GitHub-ready · 30 May 2026

Two threads landed together: extending the modal with stock-specific
news, and getting the repo polished for public consumption.

### Added
- **Per-ticker recent news** at the bottom of every modal — 5 headlines
  from yfinance, 7-day TTL parquet cache, publisher + relative-time
  subtext.
- **Hero chart redesign**: subtle red wash below the 0% baseline, green /
  red area shading between basket and SPY lines, brighter dashed zero
  line, `Δ +X.Xpp` delta badge.
- **MIT License** (`LICENSE`).
- **Standalone `demo.html`** at repo root — fully self-contained (~430 KB,
  SortableJS inlined), built daily by CI from `transactions.csv`. Downloads
  and runs without any setup. Replaces the previous CI behaviour of
  overwriting the live dashboard with sample data.
- **README screenshots** in `docs/assets/` (hero, modal, outlook+news,
  edit-layout) + status badges + acknowledgements section crediting
  yfinance, SortableJS, Cloudflare Workers, feedparser, Claude Opus 4.7.
- **`dashboard-audit.md`** + this **`CHANGELOG.md`**.

### Changed
- Outlook + News restored to **side-by-side layout** when both visible
  and adjacent (auto-paired via CSS Grid + JS).
- SPY benchmark line re-aligned to basket's date grid for precise visual
  overlay at any week.
- CI workflow now writes to `demo.html` only — never touches
  `docs/index.html`, so the author's locally-built dashboard stops
  getting silently overwritten by the daily bot.

---

## v1.4 — Customizable layout + quant deep-dive · 29 May 2026

Commit: `3b004b3`. The biggest feature push so far, bundling the
personalisation layer and a full quant-metric breakdown into one shipment.

### Added
- **Customizable module layout** — every section below the hero is a
  draggable, hideable "module". Edit-layout mode reveals drag handles
  and Shown/Hidden toggles per module; **localStorage persistence** for
  order + hidden state. SortableJS vendored into `docs/vendor/`.
- **Forward-compatible reconciliation** — when a new section ships later,
  it slots into its default position for users who already customised.
- **Quant-signals sub-row in the modal** — 200-day SMA distance, ATR
  (14d, GBP), RSI (14d), 52-week range position, volume ratio. Each
  color-coded with subtext context.
- **2× ATR suggested stops** on every Exit-strategy row (`£X.XX ($Y.YY)`
  dual currency) — turns categorical CUT LOSS / EXIT / TRIM labels into
  concrete broker-ready price levels.
- **RSI pill** on every Re-entry idea card, color-coded for oversold /
  overbought / neutral timing.
- **Basket diversification module** — avg pairwise correlation, top 3
  most-correlated pairs (concentration risk), top 3 best diversifiers,
  6-month correlation distribution histogram.
- **Full OHLCV cache** (`data/ohlcv_cache.parquet`) feeding ATR + volume
  metrics — single yfinance batch per build, no extra API calls.

---

## v1.3 — 5-stat strip + comprehensive README · ~27-28 May 2026

Commit: `825d034`. Hero stats expansion plus the first proper docs.

### Added
- **5-stat hero grid** replacing the original 3 cards: Win Rate · Avg
  Analyst Upside · Max Drawdown · Top Contributor · Top Detractor.
- **Win rate** computation (% of closed positions that ended profitable).
- **Avg analyst upside** (cost-weighted across covered open positions).
- **Max drawdown** with peak-to-trough date tracking.
- **Comprehensive README** covering architecture, design decisions, file
  structure, data flow, setup, refresh cadence — the first proper guide
  for anyone landing on the repo.

---

## v1.2 — Wire live news to Worker · ~26 May 2026

Late polish on the news pipeline shipped in v1.1.

### Added
- **Browser-side fetch** from the Cloudflare Worker on page load so the
  news feed refreshes every visit rather than only at build time.
- **Graceful degradation** — static build-time fallback shows if the
  Worker is unreachable; no visible breakage.
- **Source filter chips** on the news panel (All / Yahoo Finance /
  Motley Fool / CNBC).

### Fixed
- HTML-entity decoding in news titles (numeric `&#x2018;`, named `&apos;`
  etc.) so headlines render cleanly.

---

## v1.1 — Watchlist + Re-entry analyst + Worker plumbing · 25 May 2026

The first big content expansion beyond the basket itself.

### Added
- **Watchlist support** (`watchlist.csv`) — tickers tracked but not held,
  fetched alongside the portfolio so the modal can open them too.
- **Re-entry ideas** module — Wall Street consensus targets and upside
  for closed positions, ranked by upside. Answers "of stocks I've held
  before, where do analysts now see most room?".
- **Exit-strategy detractors module** — 3×3 grid joining technical
  signal tone × analyst recommendation → suggested action (`HOLD` /
  `TRIM` / `EXIT` / `REVIEW THESIS` / `CUT LOSS`).
- **Analyst data layer** — yfinance target prices + recommendations,
  7-day TTL parquet cache.
- **Cloudflare Worker** (`worker/`) — CORS-headed RSS proxy with
  hand-picked finance feeds. Replaced the build-time static news with a
  live feed.
- **Industry outlook module** — 12-month return leaders from a 150-name
  reference universe (`universe.csv`), with mega/large/mid/small cap
  badges. Refreshed monthly.
- **Industry attribution module** — cost-weighted contribution per
  sector for the current open positions.
- **Signal column + Target/Upside/Analyst columns** in the holdings
  table.
- **Sector chip filter** above the holdings table.
- **GBP/USD bar chart** beneath the basket line in the hero.
- **4-palette toggle** (Default · Soft Dark · Light · Bloomberg).

### Changed
- Open/closed classification switched from share-net-math to
  **transactional recency** (last action = SELL → closed). Robust to
  partial exits and multi-cycle tickers.

---

## v1.0 — Initial v9 dashboard · 24 May 2026

First public push. The dashboard had been privately iterated to "v9"
before this, so the genesis already shipped a mature feature set rather
than a barebones prototype.

### Added
- **Time-weighted return (TWR)** for the basket vs SPY, in GBP.
- **Multi-currency normalisation** (USD, EUR, GBp pence handling) via
  daily FX rates from yfinance.
- **Hero line chart** — basket vs SPY benchmark since the first
  purchase (24 Oct 2024).
- **Holdings table** with weights, returns, cost basis, % moves over
  1W / 1M / 3M / YTD, with sort + search.
- **Per-stock modal** with detail chart and headline stats.
- **Regret tracker** — post-exit price moves for closed positions
  (regret = sold too early, escape = sold before a drop).
- **Contributor/detractor stats** in the hero header.
- **Static-site architecture**: GitHub Actions daily cron + GitHub
  Pages, zero backend, zero auth, zero API keys, **$0/month** to run.

---

*Maintained as a hand-curated narrative rather than auto-generated from
git log — the commit history is dominated by daily bot rebuilds, which
don't change features.*
