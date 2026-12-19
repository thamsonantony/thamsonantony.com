#!/usr/bin/env python3
"""Refresh the data behind the "When Banks Fail" dashboard.

Pulls three public sources and writes small CSV files the page reads:
  * FDIC BankFind failures API  -> failures.csv  (every failure since 1934)
  * FDIC BankFind summary API   -> industry.csv  (industry totals per year)
  * FRED (St. Louis Fed)        -> rates.csv     (monthly rates + recessions)

FRED: set FRED_API_KEY (free key from fred.stlouisfed.org) to use the official
API. Without it the script falls back to the fredgraph.csv download, which FRED
now often blocks from scripts; if FRED fails either way, the previous rates.csv
is kept and the FDIC files are still refreshed.

Standard library only, so it runs on a bare GitHub Actions runner.
Usage: python scripts/bank_failures/fetch_data.py [output_dir]
"""
import csv
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[2] / "projects" / "bank-failures" / "data"
UA = {"User-Agent": "thamsonantony.com bank-failures dashboard (github actions)"}

RESOLUTION = {
    "PA": "Acquired (purchase & assumption)", "P&A": "Acquired (purchase & assumption)", "PI": "Acquired (purchase & assumption)",
    "PO": "Depositors paid out", "IDT": "Insured deposits transferred", "DINB": "Insured deposits transferred",
    "A/A": "Open-bank assistance", "OBAM": "Open-bank assistance", "MGR": "Open-bank assistance",
    "ABT": "Open-bank assistance", "REP": "Open-bank assistance",
}
CHARTER = {
    "N": "National bank", "SM": "State member bank", "NM": "State non-member bank", "SB": "Savings bank",
    "SL": "Savings & loan", "SI": "Savings institution", "MI": "Mutual institution",
}
FRED_SERIES = [("FEDFUNDS", "fed_funds"), ("T10Y2Y", "spread_10y_2y"), ("DGS10", "ten_year"),
               ("UNRATE", "unemployment"), ("MORTGAGE30US", "mortgage_30y"), ("USREC", "recession")]


def get(url, tries=4):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=90) as r:
                return r.read().decode("utf-8")
        except Exception as e:  # network hiccup: back off and retry
            if i == tries - 1:
                raise
            print(f"retry {i + 1} for {re.sub(r'api_key=[^&]+', 'api_key=***', url)}: {e}", file=sys.stderr)
            time.sleep(5 * (i + 1))


def num(x):
    try:
        return float(x) if x not in ("", None) else None
    except ValueError:
        return None


def fmt(x):
    if x is None:
        return ""
    return str(int(x)) if float(x).is_integer() and abs(x) < 1e15 and not isinstance(x, float) else repr(x)


def r1(x):
    return "" if x is None else repr(round(x, 1))


def write(name, header, rows):
    OUT.mkdir(parents=True, exist_ok=True)
    with open(OUT / name, "w", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)
    print(f"wrote {name}: {len(rows)} rows")


def failures():
    fields = "NAME,CITYST,PSTALP,FAILDATE,FAILYR,QBFASSET,QBFDEP,COST,RESTYPE,RESTYPE1,CHCLASS1,SAVR,ID"
    text = get(f"https://api.fdic.gov/banks/failures?fields={fields}&limit=10000&format=csv")
    rows = []
    for r in csv.DictReader(io.StringIO(text)):
        m, d, y = r["FAILDATE"].split("/")
        a, dep, cost = num(r["QBFASSET"]), num(r["QBFDEP"]), num(r["COST"])
        rows.append([
            r["ID"], r["NAME"].strip(), r["CITYST"].strip(), r["PSTALP"], f"{y}-{int(m):02d}-{int(d):02d}", r["FAILYR"],
            r1(a / 1000 if a is not None else None), r1(dep / 1000 if dep is not None else None),
            r1(cost / 1000 if cost is not None else None),
            {"FAILURE": "Failure", "ASSISTANCE": "Assistance"}.get(r["RESTYPE"], r["RESTYPE"].title()),
            RESOLUTION.get(r["RESTYPE1"], r["RESTYPE1"]), r["RESTYPE1"], CHARTER.get(r["CHCLASS1"], r["CHCLASS1"]), r["SAVR"],
        ])
    if len(rows) < 4000:
        raise SystemExit(f"FDIC failures looks incomplete ({len(rows)} rows); keeping the old file")
    rows.sort(key=lambda r: r[4])
    write("failures.csv", ["id", "bank", "city_state", "state", "fail_date", "year", "assets_musd", "deposits_musd",
                           "cost_musd", "type", "resolution", "resolution_code", "charter", "insurance_fund"], rows)
    return rows


def fred_monthly(sid):
    """One FRED series as {"YYYY-MM-01": monthly average}."""
    key = os.environ.get("FRED_API_KEY", "").strip()
    if key:
        q = urllib.parse.urlencode({"series_id": sid, "api_key": key, "file_type": "json",
                                    "frequency": "m", "aggregation_method": "avg"})
        obs = json.loads(get(f"https://api.stlouisfed.org/fred/series/observations?{q}"))["observations"]
        return {o["date"]: num(o["value"]) for o in obs}  # missing values are "."
    # No key: fredgraph.csv answers 403 when asked to aggregate (fq/fam), so take
    # the native daily/weekly/monthly series and average it into months here.
    rd = csv.reader(io.StringIO(get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}")))
    next(rd)
    buckets = {}
    for d, v in rd:
        x = num(v)
        if d and x is not None:
            buckets.setdefault(d[:7] + "-01", []).append(x)
    return {m: sum(xs) / len(xs) for m, xs in buckets.items()}


def rates():
    series = {col: fred_monthly(sid) for sid, col in FRED_SERIES}
    last_ff = max(d for d, v in series["fed_funds"].items() if v is not None)
    months = sorted(m for m in set().union(*[s.keys() for s in series.values()]) if "1954-07-01" <= m <= last_ff)
    rows = []
    for m in months:
        row = [m]
        for _, col in FRED_SERIES:
            v = series[col].get(m)
            row.append("" if v is None else (str(int(v)) if col == "recession" else repr(round(v, 2))))
        rows.append(row)
    write("rates.csv", ["month"] + [c for _, c in FRED_SERIES], rows)
    return rows


def industry():
    text = get("https://api.fdic.gov/banks/summary?fields=YEAR,STNAME,CB_SI,BANKS,SAVINGS,ASSET,DEP,NETINC,EQ&limit=10000&format=csv")
    years = {}
    for r in csv.DictReader(io.StringIO(text)):
        if r["STNAME"] != "All States and Territories":
            continue
        y = years.setdefault(int(r["YEAR"]), {"cb": None, "ASSET": 0.0, "DEP": 0.0, "NETINC": 0.0, "EQ": 0.0})
        for k in ("ASSET", "DEP", "NETINC", "EQ"):
            y[k] += num(r[k]) or 0.0
        if r["CB_SI"] == "CB":
            y["cb"] = r
    rows = []
    for yr in sorted(years):
        y = years[yr]
        if not y["cb"]:
            continue
        cb, si = int(float(y["cb"]["BANKS"])), int(float(y["cb"]["SAVINGS"] or 0))
        eq = round(y["EQ"] / 1e6, 2)
        rows.append([yr, cb + si, cb, si, repr(round(y["ASSET"] / 1e6, 2)), repr(round(y["DEP"] / 1e6, 2)),
                     repr(round(y["NETINC"] / 1e6, 2)), repr(eq) if eq > 0 else ""])
    write("industry.csv", ["year", "institutions", "commercial_banks", "savings_institutions", "assets_busd",
                           "deposits_busd", "net_income_busd", "equity_busd"], rows)
    return rows


if __name__ == "__main__":
    f = failures()
    try:
        r = rates()
    except Exception as e:
        if not (OUT / "rates.csv").exists():
            raise
        # FRED blocked or down: keep the last good rates.csv so the FDIC data still refreshes.
        print(f"::warning::FRED download failed ({e}); kept the previous rates.csv")
        with open(OUT / "rates.csv", newline="") as fh:
            r = list(csv.reader(fh))[1:]
    i = industry()
    meta = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "latest_failure": f[-1][4] if f else None,
        "latest_rates_month": r[-1][0] if r else None,
        "latest_industry_year": i[-1][0] if i else None,
        "rows": {"failures": len(f), "rates": len(r), "industry": len(i)},
    }
    (OUT / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    print(json.dumps(meta))
