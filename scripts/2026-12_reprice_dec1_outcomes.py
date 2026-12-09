"""One-time correction, 2026-12-09: re-price three outcomes evaluated on
intraday prices.

GitHub started the 2026-12-01 nightly job at 20:26 UTC, 34 minutes before
the US close.  Its scan (79) recorded intraday prices and was correctly
replaced by the next run's scan 80 (true Dec 1 close, checked against Yahoo
on a 150-stock sample: 99.3% exact).  But update_outcomes had already run in
scan 79's job, and three (scan, horizon) evaluations whose exit date was
2026-12-01 used those intraday prices as exit prices (100% match to scan 79;
median gap to the true close 0.35%):

    scan 11 (2026-09-02) at 63d, scan 12 (2026-09-03) at 63d,
    scan 59 (2026-11-02) at 21d.

This rebuilds them with the true 2026-12-01 close as the exit price:
scan 80's close where the stock was scored, otherwise its 2026-12-01 Yahoo
"Close" (split-adjusted, not dividend-adjusted: the price it closed at),
otherwise the exit price already recorded (intraday; for a few names Yahoo no
longer serves, it beats a stale close), otherwise the survivorship guard.  Entry prices,
elapsed days and the dividend/split windows are unchanged.  The previous
evaluations are kept in scan_eval_superseded.  run_scan.py now drops an
unfinished same-day bar, so this cannot recur.

Idempotent: re-running reproduces the same values.

    python scripts/2026-12_reprice_dec1_outcomes.py [db]
"""
import sqlite3
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from screener import db, learning  # noqa: E402

DB = sys.argv[1] if len(sys.argv) > 1 else "data/screener.db"
EXIT_DAY, TRUE_SCAN, INTRADAY_SCAN = "2026-12-01", 80, 79
TARGETS = [(11, 63), (12, 63), (59, 21)]

c = sqlite3.connect(DB)
c.execute("CREATE TABLE IF NOT EXISTS scan_eval_superseded AS "
          "SELECT *, '' AS reason FROM scan_eval WHERE 0")
true_close = pd.read_sql_query("SELECT symbol, close FROM scores WHERE scan_id=?",
                               c, params=(TRUE_SCAN,)).set_index("symbol")["close"]

need = set()
for sid, h in TARGETS:
    syms = [r[0] for r in c.execute("SELECT symbol FROM outcomes WHERE scan_id=? "
                                    "AND horizon_days=?", (sid, h))]
    need |= {s for s in syms if s not in true_close.index}
yahoo: dict[str, float] = {}
if need:
    import yfinance as yf
    raw = yf.download(sorted(need), start="2026-11-24", end="2026-12-02",
                      auto_adjust=False, progress=False, group_by="ticker",
                      threads=True)
    for s in need:
        try:
            sub = raw[s] if isinstance(raw.columns, pd.MultiIndex) else raw
            ser = sub["Close"].dropna()
            ser = ser[ser.index.strftime("%Y-%m-%d") == EXIT_DAY]
            if len(ser):
                yahoo[s] = float(ser.iloc[-1])
        except Exception:
            continue
print(f"{len(need)} exit prices not in scan {TRUE_SCAN}: {len(yahoo)} from Yahoo")

for sid, h in TARGETS:
    asof = c.execute("SELECT price_asof FROM scans WHERE scan_id=?", (sid,)).fetchone()[0]
    o = pd.read_sql_query("SELECT symbol, elapsed_days FROM outcomes WHERE scan_id=? "
                          "AND horizon_days=?", c, params=(sid, h)).set_index("symbol")
    elapsed = int(o["elapsed_days"].iloc[0])
    assert learning._trading_days_between(asof, EXIT_DAY) == elapsed
    scores = db.get_scores(c, sid).set_index("symbol")
    # the exit price already recorded (intraday, 27 min before the close):
    # better than a weeks-stale close for the few names Yahoo no longer
    # serves a 2026-12-01 bar for (BNT's last scored close is from October)
    recorded = (scores["close"].reindex(o.index)
                * (1 + pd.read_sql_query(
                    "SELECT symbol, price_return FROM outcomes WHERE scan_id=? AND "
                    "horizon_days=?", c, params=(sid, h)).set_index("symbol")
                   ["price_return"].reindex(o.index)))
    exit_px = (true_close.reindex(o.index)
               .combine_first(pd.Series(yahoo, dtype=float).reindex(o.index))
               .combine_first(recorded))
    missing = exit_px[exit_px.isna()].index.tolist()
    if missing:   # same survivorship guard as learning._evaluate
        ph = ",".join("?" * len(missing))
        lk = pd.read_sql_query(
            f"SELECT symbol, close FROM scores s JOIN scans c USING (scan_id) "
            f"WHERE symbol IN ({ph}) AND c.scan_date<=? ORDER BY c.scan_date",
            c, params=(*missing, EXIT_DAY))
        exit_px = exit_px.combine_first(lk.drop_duplicates("symbol", keep="last")
                                          .set_index("symbol")["close"])
    pr = (exit_px / scores["close"].reindex(o.index) - 1).dropna()
    f = db.action_factors(c, asof, EXIT_DAY, pr.index)
    fwd = (1 + pr) * f.reindex(pr.index).fillna(1.0) - 1

    old = c.execute("SELECT spread, p_value FROM scan_eval WHERE scan_id=? AND "
                    "horizon_days=?", (sid, h)).fetchone()
    if not c.execute("SELECT 1 FROM scan_eval_superseded WHERE scan_id=? AND "
                     "horizon_days=?", (sid, h)).fetchone():
        c.execute("INSERT INTO scan_eval_superseded SELECT *, ? FROM scan_eval "
                  "WHERE scan_id=? AND horizon_days=?",
                  (f"exit prices intraday (scan {INTRADAY_SCAN}, 2026-12-01 20:33 UTC run); "
                   f"re-priced 2026-12-09", sid, h))
    c.execute("DELETE FROM outcomes WHERE scan_id=? AND horizon_days=?", (sid, h))
    c.executemany(
        "INSERT INTO outcomes (scan_id, symbol, horizon_days, elapsed_days,"
        " fwd_return, price_return) VALUES (?,?,?,?,?,?)",
        [(sid, s, h, elapsed, float(fwd[s]), float(pr[s])) for s in pr.index])
    learning.record_eval(c, sid, h, scores, fwd)
    new = c.execute("SELECT spread, p_value FROM scan_eval WHERE scan_id=? AND "
                    "horizon_days=?", (sid, h)).fetchone()
    print(f"scan {sid} @{h}d: {len(fwd)} outcomes ({len(missing)} via survivorship "
          f"guard); spread {old[0]:+.4%} -> {new[0]:+.4%}, p {old[1]} -> {new[1]}")

c.commit()
