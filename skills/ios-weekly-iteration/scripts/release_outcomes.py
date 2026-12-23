#!/usr/bin/env python3
import argparse
import csv
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")


def windows(released_at, days):
    released = datetime.fromisoformat(released_at.replace("Z", "+00:00"))
    if released.tzinfo is None:
        raise ValueError("released_at needs a UTC offset")
    day = released.astimezone(PACIFIC).date()
    return (
        [day - timedelta(days=offset) for offset in range(days, 0, -1)],
        [day + timedelta(days=offset) for offset in range(1, days + 1)],
    )


def read_report(path):
    with path.open(encoding="utf-8", newline="") as handle:
        return [
            {key: (value or "").strip() for key, value in row.items() if key}
            for row in csv.DictReader(handle, delimiter="\t")
        ]


def download(day, directory, vendor):
    subprocess.run([
        "asc", "analytics", "sales", "--vendor", vendor, "--type", "SALES", "--subtype", "SUMMARY",
        "--frequency", "DAILY", "--date", day.isoformat(), "--allow-missing", "--decompress",
        "--output", str(directory / f"{day}.tsv.gz"),
    ], check=True, stdout=subprocess.DEVNULL)


def summarize(days, reports, app_id, sku):
    result = {
        "from": days[0].isoformat(), "to": days[-1].isoformat(),
        "first_downloads": 0, "redownloads": 0, "purchases": 0,
        "free_starts": 0, "renewals": 0, "refunds": 0, "proceeds": {},
    }
    for day in days:
        for row in reports.get(day, []):
            kind = row["Product Type Identifier"]
            units = int(float(row["Units"]))
            is_app = row["Apple Identifier"] == app_id
            if not is_app and row["Parent Identifier"] != sku:
                continue
            if is_app and kind.startswith("3"):
                result["redownloads"] += units
            elif is_app and kind.startswith(("1", "F1")):
                result["first_downloads"] += units
            elif not is_app:
                if units < 0:
                    result["refunds"] -= units
                elif row.get("Subscription") == "Renewal":
                    result["renewals"] += units
                elif float(row["Customer Price"] or 0) == 0:
                    result["free_starts"] += units
                else:
                    result["purchases"] += units
            amount = abs(float(row["Developer Proceeds"] or 0)) * units
            if amount:
                currency = row["Currency of Proceeds"]
                result["proceeds"][currency] = round(result["proceeds"].get(currency, 0) + amount, 2)
    return result


def outcome(app_id, version, released_at, days, directory, sku=None):
    before, after = windows(released_at, days)
    reports = {
        day: read_report(directory / f"{day}.tsv")
        for day in before + after if (directory / f"{day}.tsv").is_file()
    }
    sku = sku or next((
        row["SKU"] for rows in reports.values() for row in rows if row["Apple Identifier"] == app_id
    ), None)
    if not sku:
        raise ValueError(f"App {app_id} is not in these reports. Pass --sku to match its purchases.")
    missing = [day.isoformat() for day in before + after if day not in reports]
    return {
        "version": version, "released_at": released_at, "days": days,
        "before": summarize(before, reports, app_id, sku),
        "after": summarize(after, reports, app_id, sku),
        "missing_days": missing, "partial": bool(missing), "overlaps": [],
    }


def main():
    parser = argparse.ArgumentParser(description="Compare App Store sales before and after a release.")
    parser.add_argument("--app-id", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--released-at", required=True, help="Public release time in UTC")
    parser.add_argument("--days", type=int, choices=(14, 28), default=14)
    parser.add_argument("--reports", required=True, type=Path, help="Folder of daily reports named YYYY-MM-DD.tsv")
    parser.add_argument("--vendor", help="Download missing days with asc for this vendor number")
    parser.add_argument("--sku", help="App SKU, when the reports hold no row for the app itself")
    args = parser.parse_args()
    before, after = windows(args.released_at, args.days)
    if after[-1] >= datetime.now(PACIFIC).date():
        print(f"Window still open. The last day is {after[-1]} Pacific.", file=sys.stderr)
        raise SystemExit(4)
    if args.vendor:
        args.reports.mkdir(parents=True, exist_ok=True)
        wanted = [day for day in before + after if not (args.reports / f"{day}.tsv").is_file()]
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda day: download(day, args.reports, args.vendor), wanted))
    try:
        result = outcome(args.app_id, args.version, args.released_at, args.days, args.reports, args.sku)
    except ValueError as error:
        print(error, file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
