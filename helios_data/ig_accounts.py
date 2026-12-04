"""Read every IG account under Stuart's login, not just the default one (read-only).

The nightly jobs log in to IG and, until now, only read the login's default account (the UK spread
bet account). Stuart also holds a CFD account, a crypto account and a share dealing account under the
same login. This module lists them, switches to each in turn and copies its deals and open positions
into three tables that carry the account id:

  ig_accounts          one row per account per run: id, name, type, status, balance, available, currency
  ig_activity_all      every deal event, as ig_activity, plus account_id
  ig_transactions_all  every closed trade, as ig_transactions, plus account_id
  ig_positions_all     open positions snapshot, as ig_positions, plus account_id

The existing tables (ig_activity, ig_transactions, ig_positions) are left exactly as they were, so
nothing that reads them changes. Accounts that IG's trading API cannot read (share dealing is usually
one) are listed in ig_accounts with a note and skipped.

Read-only: GET /accounts, PUT /session (switch account - this changes which account the API session
looks at, nothing else), GET /history/activity, GET /history/transactions, GET /positions. Nothing
is ever placed, changed or closed. The session is switched back to the account it started on.

    python -m helios_data.ig_accounts            # deals for the last 7 days and a positions snapshot
    python -m helios_data.ig_accounts --days 60  # back-fill further
"""

from __future__ import annotations

import argparse
import logging
from datetime import datetime, timedelta, timezone

import pandas as pd

from .ig_positions import COLS as POS_COLS, parse_positions
from .ig_trades import fetch_activity, fetch_transactions, parse_activity, parse_transactions

log = logging.getLogger("ig_accounts")

SCHEMA = """
CREATE TABLE IF NOT EXISTS ig_accounts (
  run_utc TIMESTAMP, account_id VARCHAR, account_name VARCHAR, account_alias VARCHAR, account_type VARCHAR,
  status VARCHAR, preferred BOOLEAN, balance DOUBLE, deposit DOUBLE, profit_loss DOUBLE, available DOUBLE,
  currency VARCHAR, read_ok BOOLEAN, note VARCHAR
);
CREATE TABLE IF NOT EXISTS ig_activity_all (
  account_id VARCHAR, ts_utc TIMESTAMP, epic VARCHAR, market VARCHAR, deal_id VARCHAR, deal_ref VARCHAR,
  type VARCHAR, status VARCHAR, description VARCHAR, channel VARCHAR,
  direction VARCHAR, size DOUBLE, level DOUBLE, stop_level DOUBLE, limit_level DOUBLE,
  actions VARCHAR, raw JSON, loaded_at TIMESTAMP DEFAULT current_timestamp
);
CREATE TABLE IF NOT EXISTS ig_transactions_all (
  account_id VARCHAR, ts_utc TIMESTAMP, open_ts_utc TIMESTAMP, market VARCHAR, reference VARCHAR,
  transaction_type VARCHAR, size DOUBLE, open_level DOUBLE, close_level DOUBLE, pnl_gbp DOUBLE, currency VARCHAR,
  raw JSON, loaded_at TIMESTAMP DEFAULT current_timestamp
);
CREATE TABLE IF NOT EXISTS ig_positions_all (
  account_id VARCHAR, snap_utc TIMESTAMP, deal_id VARCHAR, epic VARCHAR, market VARCHAR, direction VARCHAR,
  size DOUBLE, level DOUBLE, stop_level DOUBLE, limit_level DOUBLE, trailing_stop BOOLEAN,
  created_utc TIMESTAMP, bid DOUBLE, offer DOUBLE, currency VARCHAR, raw JSON
);
"""

ACCOUNT_COLS = ["run_utc", "account_id", "account_name", "account_alias", "account_type", "status", "preferred",
                "balance", "deposit", "profit_loss", "available", "currency", "read_ok", "note"]


def parse_accounts(resp: dict, run_utc: datetime) -> pd.DataFrame:
    rows = []
    for a in resp.get("accounts", []):
        b = a.get("balance") or {}
        rows.append({
            "run_utc": run_utc.replace(tzinfo=None), "account_id": a.get("accountId"),
            "account_name": a.get("accountName"), "account_alias": a.get("accountAlias"),
            "account_type": a.get("accountType"), "status": a.get("status"), "preferred": bool(a.get("preferred")),
            "balance": b.get("balance"), "deposit": b.get("deposit"), "profit_loss": b.get("profitLoss"),
            "available": b.get("available"), "currency": a.get("currency"), "read_ok": None, "note": None,
        })
    return pd.DataFrame(rows, columns=ACCOUNT_COLS)


def _insert(con, table: str, df: pd.DataFrame) -> int:
    if df.empty:
        return 0
    con.register("new_rows", df)
    cols = ", ".join(df.columns)
    con.execute(f"INSERT INTO {table} ({cols}) SELECT {cols} FROM new_rows")
    con.unregister("new_rows")
    return len(df)


def _replace_window(con, table: str, account_id: str, df: pd.DataFrame, start: datetime, end: datetime) -> int:
    con.execute(f"DELETE FROM {table} WHERE account_id = ? AND ts_utc >= ? AND ts_utc <= ?",
                [account_id, start.replace(tzinfo=None), end.replace(tzinfo=None)])
    if df.empty:
        return 0
    df = df.copy()
    df.insert(0, "account_id", account_id)
    return _insert(con, table, df)


def read_account(con, ig, account_id: str, start: datetime, end: datetime, now: datetime) -> tuple[int, int, int]:
    """Copy one account's deals (window start..end) and open positions. The session must already be on it."""
    n_act = _replace_window(con, "ig_activity_all", account_id,
                            parse_activity(fetch_activity(ig, start, end)), start, end)
    n_tx = _replace_window(con, "ig_transactions_all", account_id,
                           parse_transactions(fetch_transactions(ig, start, end)), start, end)
    pos = parse_positions(ig._req("GET", "/positions", "2").json(), now)
    if pos.empty:  # record an empty snapshot so "nothing open" differs from "not checked"
        pos = pd.DataFrame([{c: None for c in POS_COLS} | {"snap_utc": now.replace(tzinfo=None)}], columns=POS_COLS)
    pos.insert(0, "account_id", account_id)
    _insert(con, "ig_positions_all", pos)
    n_pos = int(pos["deal_id"].notna().sum())
    return n_act, n_tx, n_pos


def update_all(con, ig, days: int = 7, now: datetime | None = None) -> pd.DataFrame:
    """Read every account under the login. Returns the ig_accounts rows written for this run."""
    con.execute(SCHEMA)
    now = now or datetime.now(timezone.utc)
    start, end = now - timedelta(days=days), now
    accounts = parse_accounts(ig.accounts(), now)
    home = ig.current_account
    try:
        for i, a in accounts.iterrows():
            acc = a["account_id"]
            try:
                if acc != ig.current_account:
                    ig.switch_account(acc)
                n_act, n_tx, n_pos = read_account(con, ig, acc, start, end, now)
                accounts.at[i, "read_ok"] = True
                accounts.at[i, "note"] = f"{n_act} activity, {n_tx} transactions ({days} days), {n_pos} open"
                log.info("IG account %s (%s): %s", acc, a["account_type"], accounts.at[i, "note"])
            except Exception as e:  # e.g. share dealing accounts are not open to the trading API
                accounts.at[i, "read_ok"] = False
                accounts.at[i, "note"] = f"not read: {str(e)[:300]}"
                log.warning("IG account %s (%s) not read: %s", acc, a["account_type"], e)
    finally:
        if home and ig.current_account != home:
            try:
                ig.switch_account(home)
            except Exception as e:
                log.warning("Could not switch back to %s: %s", home, e)
    _insert(con, "ig_accounts", accounts)
    return accounts


def main(argv=None):
    from . import db
    from .ig_ingest import IG
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--days", type=int, default=7)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    ig = IG()
    ig.login()
    try:
        update_all(db.connect(), ig, args.days)
    finally:
        ig.logout()


if __name__ == "__main__":
    main()
