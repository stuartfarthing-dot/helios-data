"""UK macro series into the warehouse table fred_series (12 Dec 2026, theme T10: UK diverges from the US).

Two free official sources, no keys:

* Bank of England Statistical Interactive Database (IADB), CSV endpoint, daily series:
    BOE_IUDBEDR  Official Bank Rate, %
    BOE_IUDSOIA  SONIA overnight rate, %
    BOE_IUDSNPY  5-year nominal gilt par yield, %
    BOE_IUDMNPY  10-year nominal gilt par yield, %
    BOE_IUDLNPY  20-year nominal gilt par yield, %
  The IADB answers some failures with an HTML page and HTTP 200, so a response that is not CSV is an error.

* Office for National Statistics time series (JSON), monthly or quarterly:
    ONS_D7G7  CPI, 12-month rate, % (MM23)
    ONS_DKO8  CPI excluding energy, food, alcohol and tobacco (core), 12-month rate, % (MM23)
    ONS_MGSX  Unemployment rate, 16 and over, %, 3-month average (LMS)
    ONS_KAI9  Average weekly earnings, regular pay, 3-month average, % y/y (LMS)
    ONS_ECY2  Monthly GDP index (MGDP)
    ONS_IHYQ  Real GDP, quarter on quarter growth, % (QNA)
  Fetched from the website's /data JSON; if that address is retired, from the beta API's /v1/data?uri=.
  Monthly values are dated the first of the month; quarterly values the first day of the quarter.

Each series is stored with its prefix in fred_series, beside the FRED and OFR series. A source that fails is
logged and skipped; the others still load. Safe to re-run: each series' rows from its earliest new date are
replaced (the ONS revises recent months).

    python -m helios_data.uk_ingest            # all series
    python -m helios_data.uk_ingest --only BOE_IUDBEDR ONS_D7G7
"""
from __future__ import annotations

import argparse
import io
import logging
import re
from datetime import date

import pandas as pd
import requests

log = logging.getLogger("uk_ingest")
UA = {"User-Agent": "Mozilla/5.0 (helios-data research; contact via GitHub)"}

BOE_URL = "https://www.bankofengland.co.uk/boeapps/database/_iadb-fromshowcolumns.asp"
BOE_SERIES = {
    "IUDBEDR": "Official Bank Rate, %",
    "IUDSOIA": "SONIA, %",
    "IUDSNPY": "5-year nominal gilt par yield, %",
    "IUDMNPY": "10-year nominal gilt par yield, %",
    "IUDLNPY": "20-year nominal gilt par yield, %",
}
BOE_FROM = date(1990, 1, 1)

# cdid: (dataset or datasets to try, website path, label). With several datasets the one reaching the latest
# period wins: quarterly GDP appears first in PN2 (first estimate) and only later in QNA.
ONS_SERIES = {
    "D7G7": ("mm23", "economy/inflationandpriceindices", "CPI 12-month rate, %"),
    "DKO8": ("mm23", "economy/inflationandpriceindices", "Core CPI (ex energy, food, alcohol, tobacco) 12-month rate, %"),
    "MGSX": ("lms", "employmentandlabourmarket/peoplenotinwork/unemployment", "Unemployment rate 16+, %"),
    "KAI9": ("lms", "employmentandlabourmarket/peopleinwork/earningsandworkinghours", "AWE regular pay, 3m avg, % y/y"),
    "ECY2": ("mgdp", "economy/grossdomesticproductgdp", "Monthly GDP index"),
    "IHYQ": (("pn2", "qna"), "economy/grossdomesticproductgdp", "Real GDP q/q growth, %"),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS fred_series (
  series_id VARCHAR, d DATE, value DOUBLE, loaded_at TIMESTAMP DEFAULT current_timestamp,
  PRIMARY KEY (series_id, d)
);
"""
MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


# ---------------------------------------------------------------- Bank of England
def boe_url(code: str, start: date = BOE_FROM, end: date | None = None) -> str:
    end = end or date.today()
    f = lambda d: d.strftime("%d/%b/%Y")
    return (f"{BOE_URL}?csv.x=yes&SeriesCodes={code}&UsingCodes=Y&CSVF=TN"
            f"&Datefrom={f(start)}&Dateto={f(end)}")


def fetch_boe(code: str) -> str:
    r = requests.get(boe_url(code), timeout=90, headers=UA)
    r.raise_for_status()
    return r.text


def parse_boe(text: str, code: str) -> pd.DataFrame:
    if "<html" in text[:500].lower():
        raise ValueError(f"BoE {code}: the database returned a web page, not CSV")
    df = pd.read_csv(io.StringIO(text))
    if df.shape[1] < 2:
        raise ValueError(f"BoE {code}: unexpected CSV ({df.shape[1]} columns)")
    dcol = df.columns[0]
    vcol = next((c for c in df.columns[1:] if code.upper() in str(c).upper()), df.columns[1])
    d = pd.to_datetime(df[dcol], dayfirst=True, errors="coerce")
    v = pd.to_numeric(df[vcol], errors="coerce")
    out = pd.DataFrame({"series_id": f"BOE_{code}", "d": d.dt.date, "value": v}).dropna()
    return out.drop_duplicates(subset=["series_id", "d"], keep="last")


# ---------------------------------------------------------------- ONS
def ons_datasets(cdid: str) -> tuple:
    ds = ONS_SERIES[cdid][0]
    return ds if isinstance(ds, tuple) else (ds,)


def ons_urls(cdid: str, ds: str | None = None) -> list[str]:
    _, path, _ = ONS_SERIES[cdid]
    ds = ds or ons_datasets(cdid)[0]
    uri = f"/{path}/timeseries/{cdid.lower()}/{ds}"
    return [f"https://www.ons.gov.uk{uri}/data", f"https://api.beta.ons.gov.uk/v1/data?uri={uri}"]


def fetch_ons(cdid: str, ds: str | None = None) -> dict:
    last = None
    for url in ons_urls(cdid, ds):
        try:
            r = requests.get(url, timeout=90, headers=UA)
            r.raise_for_status()
            return r.json()
        except Exception as exc:                       # try the next address
            last = exc
            log.info("ONS %s: %s failed (%s)", cdid, url, exc)
    raise RuntimeError(f"ONS {cdid}: no address worked ({last})")


def _ons_date(s: str) -> date | None:
    s = s.strip().upper()
    m = re.fullmatch(r"(\d{4}) ([A-Z]{3})", s)
    if m and m.group(2) in MONTHS:
        return date(int(m.group(1)), MONTHS[m.group(2)], 1)
    q = re.fullmatch(r"(\d{4}) Q([1-4])", s)
    if q:
        return date(int(q.group(1)), 3 * (int(q.group(2)) - 1) + 1, 1)
    return None


def parse_ons(js: dict, cdid: str) -> pd.DataFrame:
    rows = js.get("months") or js.get("quarters") or []
    out = []
    for r in rows:
        d = _ons_date(str(r.get("date", "")))
        try:
            v = float(str(r.get("value", "")).strip())
        except ValueError:
            continue
        if d is not None:
            out.append({"series_id": f"ONS_{cdid}", "d": d, "value": v})
    df = pd.DataFrame(out, columns=["series_id", "d", "value"])
    return df.drop_duplicates(subset=["series_id", "d"], keep="last")


# ---------------------------------------------------------------- storage
def write(con, df: pd.DataFrame) -> int:
    con.execute(SCHEMA)
    if df.empty:
        return 0
    con.register("uk_new", df)
    con.execute("""DELETE FROM fred_series f USING (SELECT series_id, min(d) AS d0 FROM uk_new GROUP BY 1) n
                   WHERE f.series_id = n.series_id AND f.d >= n.d0""")
    con.execute("INSERT INTO fred_series (series_id, d, value) SELECT series_id, d, value FROM uk_new")
    con.unregister("uk_new")
    return len(df)


def update(con, only=None, fetch_b=fetch_boe, fetch_o=fetch_ons) -> dict:
    con.execute(SCHEMA)
    res = {}
    for code in BOE_SERIES:
        sid = f"BOE_{code}"
        if only and sid not in only:
            continue
        try:
            res[sid] = write(con, parse_boe(fetch_b(code), code))
        except Exception as exc:                       # one failing series must not stop the rest
            log.warning("%s failed: %s", sid, exc)
            res[sid] = None
    for cdid in ONS_SERIES:
        sid = f"ONS_{cdid}"
        if only and sid not in only:
            continue
        best = None
        for ds in ons_datasets(cdid):
            try:
                js = fetch_o(cdid) if len(ons_datasets(cdid)) == 1 else fetch_o(cdid, ds)
                df = parse_ons(js, cdid)
            except Exception as exc:
                log.warning("%s (%s) failed: %s", sid, ds, exc)
                continue
            if not df.empty and (best is None or df["d"].max() > best["d"].max()):
                best = df
        res[sid] = write(con, best) if best is not None else None
    log.info("uk_ingest: %s", res)
    return res


def main(argv=None):
    from . import db
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--only", nargs="*", help="series ids to load, e.g. BOE_IUDBEDR ONS_D7G7")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    con = db.connect()
    res = update(con, only=set(args.only) if args.only else None)
    con.close()
    failed = [k for k, v in res.items() if v is None]
    if failed and len(failed) == len(res):
        raise SystemExit(f"uk_ingest: every series failed ({failed})")
    if failed:
        log.warning("uk_ingest: some series failed: %s", failed)


if __name__ == "__main__":
    main()
