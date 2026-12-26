"""Economic-calendar ACTUAL figures from official sources (26 Dec 2026, board Q14.10; replaces the Apify actors).

The surprise layer needs actual against forecast. Forecasts keep coming from the free Forex Factory weekly feed
(events_ingest, source 'ff_weekly'), stored before each release. The Apify actors that supplied actual figures
both broke (romajure about 17 Nov 2026; scrapemint returned blank actuals from December), so the actual figure is
now taken from the statistics publisher itself and stored beside Forex Factory's own event title:

    econ_calendar(source = 'official'): event_date, event_time_utc, currency, impact and event copied from the
    ff_weekly row, forecast and previous copied too, actual from the official source.

Downstream: research.macro_surprise_src reads source IN ('ff_actuals', 'official'), preferring 'official'.

Sources (phase 1, US and UK; phase 2, Australia and euro area, 26 Dec 2026):
  * US  - ALFRED (FRED's vintage archive, St. Louis Fed), the figure AS FIRST PUBLISHED: observations are read
          for the vintage dated on the release day, and the release day must be one of the series' vintage
          dates, otherwise the event is left for a later night. Needs FRED_API_KEY (already a secret).
  * UK  - ONS time-series JSON (no key). The ONS keeps no vintages, so the value is the one for the release's
          reference period as published now: first estimate when read on release night (the nightly case);
          possibly revised when an older event is filled late. Nothing is stored until the series' release date
          has reached the event date.

  * AUD - RBA statistical tables G4, H5, H1, H4 (no key), which republish the ABS figures on release day. The
          column is found by its title; if no column matches, the error lists every column so the map can be
          fixed. Nothing is stored until the column's publication date has reached the event date.
  * EUR - Eurostat flash HICP (prc_hicp_minr, headline and core), the month 10 days before the release.
          First-release on flash night; a late fill takes today's figure (possibly the final, not the flash).
  Not yet covered: German prelim CPI and GDP (Destatis), Spanish flash CPI (INE).

Each figure is worked out the way Forex Factory shows it (m/m or y/y %, change in thousands, level) and rounded to
Forex Factory's precision, so actual and forecast compare like for like (research.econ_num parses both).
Private surveys (PMIs, ISM, UoM, Conference Board, ADP, ZEW, ifo, Caixin) have no official source and are not
covered; their archive history stays.

Nightly it looks at Forex Factory events from seven days before the latest stored official actual (at most 60
days back; on the first run from the start of ff_weekly), and fills any covered event with no official actual
yet. A source that fails is logged and the rest carry on; the step fails only if every lookup failed.

    python -m helios_data.official_actuals_ingest                    # nightly
    python -m helios_data.official_actuals_ingest --since 2026-11-20 # fill from a date
    python -m helios_data.official_actuals_ingest --redo             # recompute events already stored
"""
from __future__ import annotations

import argparse
import csv
import io
import logging
import os
import time
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

import pandas as pd
import requests

log = logging.getLogger("official_actuals")
UA = {"User-Agent": "Mozilla/5.0 (helios-data research; contact via GitHub)"}
FRED_OBS = "https://api.stlouisfed.org/fred/series/observations"
FRED_VINTAGES = "https://api.stlouisfed.org/fred/series/vintagedates"
SOURCE = "official"
NIGHTLY_BACK_DAYS = 7
NIGHTLY_MAX_DAYS = 60
COLUMNS = ["event_date", "event_time_utc", "currency", "impact", "event", "actual", "forecast", "previous", "source"]


@dataclass(frozen=True)
class Fred:
    """A US release from ALFRED. how: level, mom, yoy, diff, qlevel (quarterly level, e.g. GDP % saar)."""
    series: str
    how: str
    fmt: str            # pct1 '0.3%', lvl1 '12.3', k0 '92K' (series in thousands), kcount '220K' (series in units), m2 '7.44M' (series in thousands)


@dataclass(frozen=True)
class Ons:
    """A UK release from the ONS. lag: months between the reference month and the release month;
    'q' means the latest quarter that ended at least 30 days before the release."""
    cdid: str
    datasets: tuple
    path: str
    lag: int | str
    fmt: str = "pct1"


@dataclass(frozen=True)
class Rba:
    """An Australian release from an RBA statistical table (the RBA republishes ABS figures on release day).
    The column is found by its title (normalised: lower case, plain hyphens): `titles` are exact matches tried
    in order; otherwise every word in `contains` and none in `exclude` must appear, with `kind` in the Type row.
    how: level or diff (change on the previous observation). ref: 'm' = previous month, 'q' = latest quarter
    that ended at least 30 days before the release."""
    table: str
    titles: tuple = ()
    contains: tuple = ()
    exclude: tuple = ()
    kind: str = ""
    how: str = "level"
    fmt: str = "pct1"
    ref: str = "m"


@dataclass(frozen=True)
class Euro:
    """A euro-area release from Eurostat (JSON-stat API). `params` select one series (geo, classification,
    unit); the reference month of a flash estimate is the month 10 days before the release."""
    dataset: str
    params: tuple
    fmt: str = "pct1"


INFL = "economy/inflationandpriceindices"
LMS_EARN = "employmentandlabourmarket/peopleinwork/earningsandworkinghours"
LMS_UNEMP = "employmentandlabourmarket/peoplenotinwork/unemployment"
GDP = "economy/grossdomesticproductgdp"
RETAIL = "businessindustryandtrade/retailindustry"

# (currency, Forex Factory title) -> source. Titles exactly as Forex Factory writes them.
MAP: dict[tuple[str, str], Fred | Ons] = {
    # --- US inflation
    ("USD", "CPI m/m"): Fred("CPIAUCSL", "mom", "pct1"),
    ("USD", "CPI y/y"): Fred("CPIAUCNS", "yoy", "pct1"),
    ("USD", "Core CPI m/m"): Fred("CPILFESL", "mom", "pct1"),
    ("USD", "Core CPI y/y"): Fred("CPILFENS", "yoy", "pct1"),
    ("USD", "PPI m/m"): Fred("PPIFIS", "mom", "pct1"),
    ("USD", "Core PPI m/m"): Fred("PPIFES", "mom", "pct1"),
    ("USD", "Core PCE Price Index m/m"): Fred("PCEPILFE", "mom", "pct1"),
    ("USD", "Average Hourly Earnings m/m"): Fred("CES0500000003", "mom", "pct1"),
    ("USD", "Advance GDP Price Index q/q"): Fred("A191RI1Q225SBEA", "qlevel", "pct1"),
    ("USD", "Prelim GDP Price Index q/q"): Fred("A191RI1Q225SBEA", "qlevel", "pct1"),
    ("USD", "Final GDP Price Index q/q"): Fred("A191RI1Q225SBEA", "qlevel", "pct1"),
    # --- US jobs
    ("USD", "Non-Farm Employment Change"): Fred("PAYEMS", "diff", "k0"),
    ("USD", "Unemployment Rate"): Fred("UNRATE", "level", "pct1"),
    ("USD", "Unemployment Claims"): Fred("ICSA", "level", "kcount"),
    ("USD", "JOLTS Job Openings"): Fred("JTSJOL", "level", "m2"),
    # --- US growth
    ("USD", "Retail Sales m/m"): Fred("RSAFS", "mom", "pct1"),
    ("USD", "Core Retail Sales m/m"): Fred("RSFSXMV", "mom", "pct1"),
    ("USD", "Durable Goods Orders m/m"): Fred("DGORDER", "mom", "pct1"),
    ("USD", "Core Durable Goods Orders m/m"): Fred("ADXTNO", "mom", "pct1"),
    ("USD", "Industrial Production m/m"): Fred("INDPRO", "mom", "pct1"),
    ("USD", "Advance GDP q/q"): Fred("A191RL1Q225SBEA", "qlevel", "pct1"),
    ("USD", "Prelim GDP q/q"): Fred("A191RL1Q225SBEA", "qlevel", "pct1"),
    ("USD", "Final GDP q/q"): Fred("A191RL1Q225SBEA", "qlevel", "pct1"),
    ("USD", "Empire State Manufacturing Index"): Fred("GACDISA066MSFRBNY", "level", "lvl1"),   # seasonally adjusted headline
    ("USD", "Philly Fed Manufacturing Index"): Fred("GACDFSA066MSFRBPHI", "level", "lvl1"),
    # --- UK
    ("GBP", "CPI y/y"): Ons("D7G7", ("mm23",), INFL, 1),
    ("GBP", "Average Earnings Index 3m/y"): Ons("KAC3", ("lms",), LMS_EARN, 2),
    ("GBP", "Unemployment Rate"): Ons("MGSX", ("lms",), LMS_UNEMP, 3),   # ONS dates the 3 months by the middle one
    ("GBP", "GDP m/m"): Ons("ECYX", ("mgdp",), GDP, 2),
    ("GBP", "Prelim GDP q/q"): Ons("IHYQ", ("pn2", "qna"), GDP, "q"),
    ("GBP", "Retail Sales m/m"): Ons("J5EC", ("drsi",), RETAIL, 1),
    # --- Australia (phase 2): RBA tables G4 (monthly CPI, from Jan 2026), H5 (labour force), H1 (GDP), H4 (wages)
    ("AUD", "CPI m/m"): Rba("g4", titles=("monthly inflation",)),
    ("AUD", "CPI y/y"): Rba("g4", titles=("year-ended inflation",)),
    ("AUD", "Trimmed Mean CPI m/m"): Rba("g4", titles=("monthly trimmed mean inflation",)),
    ("AUD", "Employment Change"): Rba("h5", contains=("employ",), kind="seasonally",
                                      exclude=("unemploy", "full", "part", "rate", "ratio", "hours", "under", "population"),
                                      how="diff", fmt="k1"),
    ("AUD", "Unemployment Rate"): Rba("h5", titles=("unemployment rate",), kind="seasonally"),
    ("AUD", "GDP q/q"): Rba("h1", contains=("gdp", "growth"), exclude=("year", "capita", "nominal", "income"),
                            kind="seasonally", ref="q"),
    ("AUD", "Wage Price Index q/q"): Rba("h4", contains=("wage price index",), exclude=("year",),
                                         kind="seasonally", ref="q"),
    # --- Euro area (phase 2): Eurostat flash HICP (prc_hicp_minr carries the flash estimate from Jan 2026)
    ("EUR", "CPI Flash Estimate y/y"): Euro("prc_hicp_minr", (("geo", "EA"), ("coicop18", "TOTAL"), ("unit", "RCH_A"))),
    ("EUR", "Core CPI Flash Estimate y/y"): Euro("prc_hicp_minr", (("geo", "EA"), ("coicop18", "TOT_X_NRG_FOOD"), ("unit", "RCH_A"))),
}


# ---------------------------------------------------------------------------- formatting
def _round(x: float, places: int) -> Decimal:
    q = Decimal(1).scaleb(-places)
    return Decimal(repr(round(float(x), 9))).quantize(q, rounding=ROUND_HALF_UP)


def fmt(x: float, how: str) -> str:
    """Write a number the way Forex Factory shows it."""
    if how == "pct1":
        return f"{_round(x, 1)}%"
    if how == "lvl1":
        return f"{_round(x, 1)}"
    if how == "k0":                          # series in thousands, change shown as e.g. 92K / -12K
        return f"{_round(x, 0)}K"
    if how == "k1":                          # series in thousands, change shown as e.g. 21.5K
        return f"{_round(x, 1)}K"
    if how == "kcount":                      # series in units (claims), shown in thousands
        return f"{_round(x / 1000, 0)}K"
    if how == "m2":                          # series in thousands (JOLTS), shown in millions
        return f"{_round(x / 1000, 2)}M"
    raise ValueError(how)


def _fix_neg_zero(s: str) -> str:
    return s[1:] if s.startswith("-0") and set(s[1:].rstrip("%KM").replace(".", "")) <= {"0"} else s


# ---------------------------------------------------------------------------- ALFRED (US)
def fetch_fred_obs(series: str, key: str, vintage: date) -> pd.DataFrame:
    """Observations as they stood on `vintage` (ALFRED real-time period = that day)."""
    params = {"series_id": series, "api_key": key, "file_type": "json",
              "realtime_start": vintage.isoformat(), "realtime_end": vintage.isoformat(),
              "observation_start": (vintage - timedelta(days=800)).isoformat()}
    r = requests.get(FRED_OBS, params=params, timeout=60)
    r.raise_for_status()
    obs = r.json().get("observations", [])
    df = pd.DataFrame(obs, columns=["date", "value"]) if obs else pd.DataFrame(columns=["date", "value"])
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df = df.dropna(subset=["value"])
    return pd.DataFrame({"d": pd.to_datetime(df["date"]).dt.date, "value": df["value"].astype(float)})


def fetch_fred_vintages(series: str, key: str, since: date) -> set[date]:
    params = {"series_id": series, "api_key": key, "file_type": "json", "realtime_start": since.isoformat()}
    r = requests.get(FRED_VINTAGES, params=params, timeout=60)
    r.raise_for_status()
    return {date.fromisoformat(v) for v in r.json().get("vintage_dates", [])}


def fred_value(obs: pd.DataFrame, how: str) -> float | None:
    """The released figure from one vintage's observations (sorted by date, latest = the new release)."""
    obs = obs.sort_values("d").reset_index(drop=True)
    if obs.empty:
        return None
    last = obs.iloc[-1]
    if how in ("level", "qlevel"):
        return float(last["value"])
    if how in ("mom", "diff"):
        if len(obs) < 2:
            return None
        prev = float(obs.iloc[-2]["value"])
        return (last["value"] / prev - 1) * 100 if how == "mom" else last["value"] - prev
    if how == "yoy":
        d0 = last["d"]
        ago = obs[obs["d"] == date(d0.year - 1, d0.month, d0.day)]
        if ago.empty:
            return None
        return (last["value"] / float(ago.iloc[0]["value"]) - 1) * 100
    raise ValueError(how)


# ---------------------------------------------------------------------------- ONS (UK)
MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def ons_ref_label(src: Ons, release: date) -> str:
    """The ONS period label ('2026 OCT' or '2026 Q3') that a release on `release` reports."""
    if src.lag == "q":
        d = release - timedelta(days=30)
        q = (d.month - 1) // 3                  # number of quarters of d's year already finished by d
        y, q = (d.year, q) if q > 0 else (d.year - 1, 4)
        return f"{y} Q{q}"
    y, m = release.year, release.month - int(src.lag)
    while m < 1:
        y, m = y - 1, m + 12
    return f"{y} {list(MONTHS)[m - 1]}"


def fetch_ons(src: Ons, dataset: str) -> dict:
    uri = f"/{src.path}/timeseries/{src.cdid.lower()}/{dataset}"
    last = None
    for url in (f"https://www.ons.gov.uk{uri}/data", f"https://api.beta.ons.gov.uk/v1/data?uri={uri}"):
        try:
            r = requests.get(url, timeout=90, headers=UA)
            r.raise_for_status()
            return r.json()
        except Exception as exc:                     # try the next address
            last = exc
    raise RuntimeError(f"ONS {src.cdid}/{dataset}: no address worked ({last})")


def ons_value(js: dict, label: str, release: date) -> float | None:
    """Value for the reference period, once the series' release date has reached the event date."""
    rel = str((js.get("description") or {}).get("releaseDate") or "")[:10]
    if not rel or date.fromisoformat(rel) < release:
        return None                                   # this release is not out yet
    for r in (js.get("months") or []) + (js.get("quarters") or []):
        if str(r.get("date", "")).strip().upper() == label:
            try:
                return float(str(r.get("value", "")).strip())
            except ValueError:
                return None
    return None


# ---------------------------------------------------------------------------- RBA (Australia)
RBA_URL = "https://www.rba.gov.au/statistics/tables/csv/{}-data.csv"


def fetch_rba(table: str) -> str:
    r = requests.get(RBA_URL.format(table), timeout=60, headers=UA)
    r.raise_for_status()
    return r.content.decode("utf-8-sig", errors="replace")


def _norm(t: str) -> str:
    return " ".join(t.lower().replace("\u2013", "-").replace("\u2014", "-").replace("\u2012", "-").split())


def parse_rba(text: str) -> list[dict]:
    """One dict per column: its header rows (title, type, units, publication date, series id) and observations."""
    rows = list(csv.reader(io.StringIO(text.replace("\r\n", "\n").replace("\r", "\n"))))
    meta = {_norm(r[0]): r for r in rows if r and r[0].strip() and pd.isna(pd.to_datetime(r[0].strip(), format="%d-%b-%Y", errors="coerce"))}
    ids = meta.get("series id")
    if ids is None:
        raise ValueError("RBA table: no 'Series ID' row")
    cols = []
    for j in range(1, len(ids)):
        if not ids[j].strip():
            continue
        get = lambda k: (meta.get(k) or [])[j].strip() if j < len(meta.get(k) or []) else ""
        cols.append({"id": ids[j].strip(), "title": get("title"), "type": get("type"), "units": get("units"),
                     "published": pd.to_datetime(get("publication date"), format="%d-%b-%Y", errors="coerce"), "obs": {}})
    for r in rows:
        if not r or not r[0].strip():
            continue
        d = pd.to_datetime(r[0].strip(), format="%d-%b-%Y", errors="coerce")
        if pd.isna(d):
            continue
        for c, j in zip(cols, [j for j in range(1, len(ids)) if ids[j].strip()]):
            try:
                c["obs"][(d.year, d.month)] = float(r[j].strip())
            except (ValueError, IndexError):
                continue
    return cols


def rba_column(cols: list[dict], src: Rba) -> dict:
    ok = [c for c in cols if not src.kind or src.kind in c["type"].lower()]
    for t in src.titles:
        hit = [c for c in ok if _norm(c["title"]) == t]
        if hit:
            return hit[0]
    if src.contains:
        hit = [c for c in ok if all(w in _norm(c["title"]) for w in src.contains)
               and not any(w in _norm(c["title"]) for w in src.exclude)]
        if len(hit) == 1:
            return hit[0]
        if len(hit) > 1:
            raise ValueError(f"RBA {src.table}: {len(hit)} columns match: " + "; ".join(f"{c['id']} '{c['title']}' ({c['type']})" for c in hit))
    raise ValueError(f"RBA {src.table}: no column matches; columns are: " + "; ".join(f"{c['id']} '{c['title']}' ({c['type']})" for c in cols))


def rba_ref(src: Rba, release: date) -> tuple[int, int]:
    """(year, month) of the observation a release reports; quarters are dated by their last month."""
    if src.ref == "q":
        d = release - timedelta(days=30)
        q = (d.month - 1) // 3
        return (d.year, 3 * q) if q > 0 else (d.year - 1, 12)
    y, m = release.year, release.month - 1
    return (y, m) if m >= 1 else (y - 1, 12)


def rba_value(col: dict, src: Rba, release: date) -> float | None:
    if pd.notna(col["published"]) and col["published"].date() < release:
        return None                                    # table not yet updated for this release
    ym = rba_ref(src, release)
    if ym not in col["obs"]:
        return None
    if src.how == "level":
        return col["obs"][ym]
    earlier = [k for k in col["obs"] if k < ym]
    return col["obs"][ym] - col["obs"][max(earlier)] if earlier else None


# ---------------------------------------------------------------------------- Eurostat (euro area)
EUROSTAT = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/{}"


def fetch_euro(src: Euro) -> dict:
    params = dict(src.params) | {"format": "JSON", "lastTimePeriod": 6}
    r = requests.get(EUROSTAT.format(src.dataset), params=params, timeout=90, headers=UA)
    r.raise_for_status()
    return r.json()


def euro_value(js: dict, release: date) -> float | None:
    """The flash month's value from a one-series JSON-stat answer (only the time dimension has several values)."""
    d = release - timedelta(days=10)
    label = f"{d.year}-{d.month:02d}"
    sizes, ids = js.get("size") or [], js.get("id") or []
    if "time" not in ids:
        return None
    if any(n != 1 for k, n in zip(ids, sizes) if k != "time"):
        raise ValueError("Eurostat answer holds more than one series")
    tindex = js["dimension"]["time"]["category"]["index"]
    if label not in tindex:
        return None
    v = (js.get("value") or {}).get(str(tindex[label]))
    return None if v is None else float(v)


# ---------------------------------------------------------------------------- engine
def candidates(con, start: date, end: date, redo: bool = False) -> pd.DataFrame:
    """Forex Factory events in [start, end] that this module covers and that have no official actual yet."""
    keys = pd.DataFrame(list(MAP), columns=["currency", "event"])
    con.register("oa_keys", keys)
    df = con.execute(f"""
        SELECT w.event_date, any_value(w.event_time_utc) AS event_time_utc, w.currency,
               any_value(w.impact) AS impact, w.event, any_value(w.forecast) AS forecast,
               any_value(w.previous) AS previous
        FROM econ_calendar w JOIN oa_keys k USING (currency, event)
        WHERE w.source = 'ff_weekly' AND w.event_date BETWEEN ? AND ?
          {'' if redo else "AND NOT EXISTS (SELECT 1 FROM econ_calendar o WHERE o.source = 'official' AND o.actual IS NOT NULL AND o.event_date = w.event_date AND o.currency = w.currency AND o.event = w.event)"}
        GROUP BY w.event_date, w.currency, w.event ORDER BY w.event_date""", [start, end]).df()
    con.unregister("oa_keys")
    return df


def actual_for(ev, key: str | None, fred_obs=fetch_fred_obs, fred_vint=fetch_fred_vintages, ons=fetch_ons,
               rba=fetch_rba, euro=fetch_euro, cache: dict | None = None) -> str | None:
    """The official figure for one Forex Factory event, formatted like Forex Factory, or None if not out yet."""
    cache = {} if cache is None else cache
    src = MAP[(ev["currency"], ev["event"])]
    day = pd.Timestamp(ev["event_date"]).date()
    if isinstance(src, Fred):
        if not key:
            raise RuntimeError("FRED_API_KEY is not set")
        vk = ("vint", src.series)
        if vk not in cache:
            cache[vk] = fred_vint(src.series, key, day - timedelta(days=NIGHTLY_MAX_DAYS + 120))
        if day not in cache[vk]:
            return None                                # no ALFRED vintage on the release day (yet)
        ok = ("obs", src.series, day)
        if ok not in cache:
            cache[ok] = fred_obs(src.series, key, day)
        x = fred_value(cache[ok], src.how)
        return None if x is None else _fix_neg_zero(fmt(x, src.fmt))
    if isinstance(src, Rba):
        ck = ("rba", src.table)
        if ck not in cache:
            cache[ck] = parse_rba(rba(src.table))
        x = rba_value(rba_column(cache[ck], src), src, day)
        return None if x is None else _fix_neg_zero(fmt(x, src.fmt))
    if isinstance(src, Euro):
        ck = ("euro", src.dataset, src.params)
        if ck not in cache:
            cache[ck] = euro(src)
        x = euro_value(cache[ck], day)
        return None if x is None else _fix_neg_zero(fmt(x, src.fmt))
    label = ons_ref_label(src, day)
    for ds in src.datasets:
        ck = ("ons", src.cdid, ds)
        if ck not in cache:
            try:
                cache[ck] = ons(src, ds)
            except Exception as exc:
                cache[ck] = exc
        if isinstance(cache[ck], Exception):
            continue
        x = ons_value(cache[ck], label, day)
        if x is not None:
            return _fix_neg_zero(fmt(x, src.fmt))
    if all(isinstance(cache.get(("ons", src.cdid, ds)), Exception) for ds in src.datasets):
        raise cache[("ons", src.cdid, src.datasets[-1])]
    return None


def write(con, rows: pd.DataFrame) -> int:
    con.execute("""CREATE TABLE IF NOT EXISTS econ_calendar (
      event_date DATE, event_time_utc TIMESTAMP, currency VARCHAR, impact VARCHAR, event VARCHAR,
      actual VARCHAR, forecast VARCHAR, previous VARCHAR, source VARCHAR)""")
    if rows.empty:
        return 0
    con.register("oa_new", rows[COLUMNS])
    con.execute("""DELETE FROM econ_calendar e USING oa_new n WHERE e.source = 'official'
                   AND e.event_date = n.event_date AND e.currency = n.currency AND e.event = n.event""")
    con.execute("INSERT INTO econ_calendar SELECT * FROM oa_new")
    con.unregister("oa_new")
    return len(rows)


def nightly_start(con, today: date) -> date:
    floor = today - timedelta(days=NIGHTLY_MAX_DAYS)
    last = con.execute("SELECT max(event_date) FROM econ_calendar WHERE source = 'official' AND actual IS NOT NULL").fetchone()[0]
    if last is None:
        first = con.execute("SELECT min(event_date) FROM econ_calendar WHERE source = 'ff_weekly'").fetchone()[0]
        return max(first or floor, floor)
    return max(last - timedelta(days=NIGHTLY_BACK_DAYS), floor)


def run(con, key: str | None, start: date, end: date, redo: bool = False, pause: float = 0.6, **fetchers) -> dict:
    evs = candidates(con, start, end, redo)
    cache: dict = {}
    out, waiting, failed = [], 0, 0
    for _, ev in evs.iterrows():
        try:
            a = actual_for(ev, key, cache=cache, **fetchers)
        except Exception as exc:                       # one failing source must not stop the rest
            log.warning("%s %s %s: %s", ev["event_date"], ev["currency"], ev["event"], exc)
            failed += 1
            continue
        if a is None:
            waiting += 1
            log.info("%s %s %s: not published yet", ev["event_date"], ev["currency"], ev["event"])
            continue
        out.append({**{c: ev[c] for c in ("event_date", "event_time_utc", "currency", "impact", "event",
                                          "forecast", "previous")}, "actual": a, "source": SOURCE})
        log.info("%s %s %s: actual %s (forecast %s)", ev["event_date"], ev["currency"], ev["event"], a, ev["forecast"])
        if pause:
            time.sleep(pause)                          # FRED allows 120 requests a minute
    n = write(con, pd.DataFrame(out, columns=COLUMNS))
    return {"events": len(evs), "stored": n, "waiting": waiting, "failed": failed}


def main(argv=None):
    from . import db
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--since", type=date.fromisoformat, help="first event date to look at (default: nightly window)")
    p.add_argument("--redo", action="store_true", help="recompute events that already have an official actual")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    key = os.getenv("FRED_API_KEY")
    if not key:
        log.warning("FRED_API_KEY is not set: US releases will fail, UK releases still load")
    con = db.connect()
    today = date.today()
    start = args.since or nightly_start(con, today)
    res = run(con, key, start, today, redo=args.redo)
    con.close()
    print(f"official actuals {start} to {today}: {res['events']} events, {res['stored']} stored, "
          f"{res['waiting']} not published yet, {res['failed']} failed")
    if res["events"] and res["failed"] == res["events"]:
        raise SystemExit("every official lookup failed")


if __name__ == "__main__":
    main()
