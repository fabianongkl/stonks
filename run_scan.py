"""Run one full daily scan.  Entry point:

    python run_scan.py                 # full universe (~5,000 stocks)
    python run_scan.py --sample 100    # quick test on a random subsample
    python run_scan.py --no-cache      # force re-download of all data

Pipeline: universe -> fundamentals (SEC EDGAR) -> prices (Yahoo) -> factor
scores -> SQLite record -> outcome evaluation of past scans -> weight
learning -> HTML dashboard + journal entry.
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, datetime
from datetime import time as dtime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from screener import config, db, factors, learning, report, universe
from screener.data import fundamentals, insider, prices, sectors

log = logging.getLogger("scan")


def drop_unfinished_bar(px: pd.DataFrame, ny_now: datetime) -> tuple[pd.DataFrame, bool]:
    """Drop today's bar when it is not yet a close (weekday, before 16:15
    New York time).  Returns the panel and whether anything was dropped."""
    ny_today = ny_now.date().isoformat()
    today_rows = px["date"].astype(str) == ny_today
    if ny_now.weekday() < 5 and ny_now.time() < dtime(16, 15) and today_rows.any():
        log.warning("Run started during the US session (%s New York): dropping "
                    "%d unfinished %s bars", ny_now.strftime("%H:%M"),
                    int(today_rows.sum()), ny_today)
        return px[~today_rows], True
    return px, False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=0,
                    help="scan only N randomly chosen stocks (testing)")
    ap.add_argument("--no-cache", action="store_true",
                    help="ignore cached universe/price/fundamental data")
    ap.add_argument("--skip-dashboard", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")

    today = date.today().isoformat()
    use_cache = not args.no_cache

    # 1. Universe -----------------------------------------------------------
    uni = universe.build_universe(use_cache=use_cache)
    universe_size = len(uni)
    if args.sample:
        uni = uni.sample(min(args.sample, len(uni)), random_state=42)
        log.info("SAMPLE MODE: scanning %d of %d stocks", len(uni), universe_size)

    # 2. Sectors (SIC codes; cached permanently after the first run) --------
    sec = sectors.get_sectors(uni["cik"].tolist())
    uni = uni.merge(sec[["cik", "sector"]], on="cik", how="left")
    uni["sector"] = uni["sector"].fillna("Other")

    # 3. Fundamentals (bulk EDGAR frames — see data/fundamentals.py) --------
    funda = fundamentals.fetch_fundamentals(use_cache=use_cache)

    # 4. Prices -------------------------------------------------------------
    # SPY is fetched inside the same batched, retried download as the stocks
    # rather than by a separate one-off call afterwards.  That separate call
    # was throttled on the cloud runner and silently missed the benchmark on
    # 20 of the first 42 snapshot days (2026-11 review).  SPY is not in the
    # universe, so the inner merge below keeps it out of scoring.
    px = prices.fetch_prices(uni["symbol"].tolist() + ["SPY"], use_cache=use_cache)
    # The scan is labelled with the TRADING DATE of its prices, not the
    # runner's clock.  GitHub's scheduler routinely fires the 21:30 UTC job
    # after midnight, which labelled 21 of the first 43 scans a day late and
    # set up a collision: one on-time run would have reused the previous
    # night's label and same-date replacement would have deleted that scan.
    # Price dates are unique per trading day, so labels now are too.
    #
    # The date is the MOST COMMON latest date across symbols, and the panel is
    # cut at it, so every stock is priced on one and the same day.  The
    # 2026-11-05 audit found that runs starting ~00:00-01:40 UTC received the
    # previous day's bars for most stocks but the current day for a few
    # (SPY among them); max(date) would have labelled those scans a day ahead
    # of their prices, as 20 earlier scans effectively were.
    if px.empty:
        log.error("No price data retrieved — aborting scan.")
        return 1
    # US-session guard (2026-12-09).  GitHub started the 2026-12-01 job at
    # 20:26 UTC, 34 minutes before the close: Yahoo served that day's
    # UNFINISHED bar, the scan recorded intraday prices, and three outcomes
    # maturing that day were evaluated on them.  Before 16:15 New York time
    # on a weekday, today's bar is not a close: drop it, so the scan is priced
    # on the last finished session.  (On early-close days this skips a
    # finished bar; the next run picks the session up.)
    px, unfinished = drop_unfinished_bar(px, datetime.now(ZoneInfo("America/New_York")))
    last_dates = px.groupby("symbol")["date"].max()
    scan_date_ = last_dates.mode().max()
    ahead = int((last_dates > scan_date_).sum())
    if ahead:
        log.warning("%d symbols have bars after %s (the date most symbols end "
                    "on); cut back so the scan is priced on one day",
                    ahead, scan_date_)
        px = px[px["date"] <= scan_date_]
    scan_label = str(scan_date_)
    if unfinished and not args.sample:
        with db.connect() as c0:
            done = c0.execute("SELECT 1 FROM scans WHERE scan_date=?",
                              (scan_label,)).fetchone()
        if done:
            log.warning("The last finished session (%s) is already scanned; "
                        "nothing new to record. Exiting without a scan.", scan_label)
            return 0
    if scan_label != today:
        log.info("Prices are as of %s (runner date %s); labelling scan %s",
                 scan_label, today, scan_label)
    # Dividends and splits ride in the same download (proposal A/B, 2026-11)
    actions = prices.corporate_actions(px)
    spy_series = px[px["symbol"] == "SPY"].sort_values("date")["close"]
    spy_last = float(spy_series.iloc[-1]) if len(spy_series) else None
    if spy_last is None:
        log.warning("SPY missing from the price panel; benchmark will fall back")
    priced = px["symbol"].nunique()
    if not args.sample and priced < config.MIN_PRICED_FRACTION * len(uni):
        log.error("DATA-QUALITY ABORT: only %d/%d symbols priced (< %.0f%%). "
                  "The price source is throttled or down — refusing to record "
                  "a degraded scan. Nothing was saved.",
                  priced, len(uni), config.MIN_PRICED_FRACTION * 100)
        return 1

    # 5. Metrics ------------------------------------------------------------
    pm = factors.price_metrics(px)
    df = uni.merge(pm, on="symbol", how="inner")
    # One row per company: multi-class listings (GOOG/GOOGL) share a CIK and
    # would otherwise be scored twice; keep the most liquid class.
    df = (df.sort_values("dollar_volume", ascending=False)
            .drop_duplicates("cik").reset_index(drop=True))
    df = df.merge(funda, left_on="cik", right_index=True, how="left")

    # 6. Tradability filter (documented in config.py / METHODOLOGY.md) ------
    before = len(df)
    df = df[df["last_close"] >= config.MIN_PRICE]
    df = df[df["dollar_volume"].fillna(0) >= config.MIN_DOLLAR_VOLUME]

    # 6b. Targeted companyfacts fallback for tradable stocks the bulk frames
    #     missed (odd fiscal years, multi-class share structures)
    need = df[df["shares_out"].isna() | df["assets"].isna()
              | (df["net_income"].isna() & df["revenue"].isna())]["cik"].tolist()
    if need:
        fill = fundamentals.companyfacts_fill(
            funda.reindex(df["cik"].unique()), need)
        # take every fundamental column the fallback produced, including
        # reporting_standard, which a cached bulk frame may predate
        fund_cols = [c for c in fill.columns
                     if c in funda.columns or c == "reporting_standard"]
        df = df.drop(columns=[c for c in fund_cols if c in df.columns]).merge(
            fill[fund_cols], left_on="cik", right_index=True, how="left")

    if "reporting_standard" not in df.columns:
        df["reporting_standard"] = pd.NA
    df["reporting_standard"] = df["reporting_standard"].fillna("unknown")

    df["market_cap"] = df["last_close"] * df["shares_out"]
    df = df[~(df["market_cap"] < config.MIN_MARKET_CAP)]   # keeps NaN mcap
    log.info("Tradability filter: %d -> %d stocks", before, len(df))
    if len(df) < 30:
        log.error("Too few stocks after filtering — aborting scan.")
        return 1

    # 6c. Insider transactions (net open-market buying; skipped gracefully
    #     if the SEC data set is unavailable)
    ins = insider.fetch_insider_net()
    if not ins.empty:
        df["insider_net"] = df["cik"].map(ins).fillna(0.0)

    # 7. Score --------------------------------------------------------------
    # Split-adjust the prior share count before issuance is computed.
    df["split_ratio"] = factors.split_ratios(df, actions).to_numpy()
    n_adj = int((df["split_ratio"] != 1.0).sum())
    if n_adj:
        log.info("Issuance: prior share count split-adjusted for %d stocks", n_adj)
    df = factors.fundamental_metrics(df)
    conn = db.connect()
    db.save_corporate_actions(conn, actions)
    weights = db.get_current_weights(conn)
    scored = factors.score(df, weights)
    scored = scored.rename(columns={"last_close": "close"})

    # 8. Persist ------------------------------------------------------------
    # Never replace an existing same-date scan with a clearly worse one.
    existing = conn.execute(
        "SELECT scored_size, notes FROM scans WHERE scan_date=?",
        (scan_label,)).fetchone()
    if args.sample and existing and (existing[1] or "") != "sample run":
        log.error("Refusing to let a --sample run replace the full scan "
                  "already recorded for %s.", scan_label)
        conn.close()
        return 1
    if (not args.sample and existing
            and len(scored) < config.MAX_SHRINK_VS_EXISTING * existing[0]):
        log.error("DATA-QUALITY ABORT: this run scored %d stocks but a scan "
                  "for %s already exists with %d — refusing to overwrite good "
                  "data with a degraded rerun.", len(scored), scan_label, existing[0])
        conn.close()
        return 1
    scan_id = db.save_scan(conn, scan_label, universe_size, scored, weights,
                           notes="sample run" if args.sample else "",
                           spy_close=spy_last)
    log.info("Scan %d saved: %s, %d scored, %d eligible (full factors and "
             "enough metrics behind each)",
             scan_id, scan_label, len(scored), int(factors.eligible_mask(scored).sum()))

    # 9. Evaluate matured past scans & maybe learn --------------------------
    # Latest close from the FULL price panel (not just scored stocks), so
    # stocks that fell below today's tradability filters still get honest
    # outcome marks instead of vanishing from the evaluation.
    latest_close = (px.sort_values("date").groupby("symbol")["close"].last())
    learning.update_outcomes(conn, latest_close, scan_label)
    new_w = learning.maybe_update_weights(conn)
    if new_w:
        log.info("Factor weights adapted: %s", new_w)

    # 10. Report ------------------------------------------------------------
    report.write_journal_entry(conn, scan_id, scan_label)
    if not args.skip_dashboard:
        path = report.generate_dashboard(conn, scan_id)
        log.info("Dashboard written: %s", path)

    conn.close()
    print(f"\nScan complete. {len(scored)} stocks scored. "
          f"Dashboard: {config.DASHBOARD_DIR / 'index.html'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
