from __future__ import annotations

import argparse
import json
import logging
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable

from src.common import (
    INDEX_RETURN_SYMBOL,
    is_eligible_security,
    parse_price,
    parse_roc_or_iso_date,
    read_gzip_csv_rows,
    taipei_now,
)
from src.fetch_eod import TWSE_MFI94U_RWD_URL, group_rows_by_period, merge_and_write_eod
from src.http_client import BlockedOrFetchError, PoliteHttpClient

logger = logging.getLogger(__name__)

TWSE_MI_INDEX_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
TPEX_DAILY_QUOTES_URL = "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes"


def _find_header_index(fields: list[str], candidates: Iterable[str]) -> int | None:
    normalized = [f.strip().replace("\u3000", "").replace(" ", "") for f in fields]
    for cand in candidates:
        for idx, col in enumerate(normalized):
            if cand in col:
                return idx
    return None


def parse_twse_mi_index(payload: dict, target_date: date) -> tuple[dict[str, str], str | None]:
    """Parse TWSE MI_INDEX ALLBUT0999 JSON into (symbol -> close, ir0001_close)."""
    if str(payload.get("stat", "")).upper() != "OK":
        return {}, None

    prices: dict[str, str] = {}
    ir0001: str | None = None

    for table in payload.get("tables", []):
        if not isinstance(table, dict):
            continue
        title = str(table.get("title", ""))
        fields = [str(f) for f in table.get("fields", [])]
        rows = table.get("data", [])

        if "報酬指數" in title and "臺灣證券交易所" in title:
            name_idx = _find_header_index(fields, ("報酬指數",)) or 0
            val_idx = _find_header_index(fields, ("收盤指數",)) or 1
            for row in rows:
                if not isinstance(row, list) or len(row) <= max(name_idx, val_idx):
                    continue
                if "發行量加權股價報酬指數" in str(row[name_idx]):
                    ir0001 = parse_price(row[val_idx])
                    break

        elif "每日收盤行情" in title:
            sym_idx = _find_header_index(fields, ("證券代號",))
            close_idx = _find_header_index(fields, ("收盤價",))
            if sym_idx is None or close_idx is None:
                continue
            for row in rows:
                if not isinstance(row, list) or len(row) <= max(sym_idx, close_idx):
                    continue
                code = str(row[sym_idx]).strip().upper()
                if not is_eligible_security(code):
                    continue
                price = parse_price(row[close_idx])
                if price is not None:
                    prices[code] = price

    return prices, ir0001


def parse_tpex_daily_quotes(payload: dict) -> dict[str, str]:
    """Parse TPEx dailyQuotes JSON into symbol -> close."""
    stat = str(payload.get("stat", "")).lower()
    if stat and stat not in ("ok", "0"):
        return {}
    prices: dict[str, str] = {}
    for table in payload.get("tables", []):
        if not isinstance(table, dict):
            continue
        title = str(table.get("title", ""))
        if title and "管理股票" in title:
            continue
        fields = [str(f) for f in table.get("fields", [])]
        sym_idx = _find_header_index(fields, ("代號",)) or 0
        close_idx = _find_header_index(fields, ("收盤",)) or 2
        for row in table.get("data", []):
            if not isinstance(row, list) or len(row) <= max(sym_idx, close_idx):
                continue
            code = str(row[sym_idx]).strip().upper()
            if not is_eligible_security(code):
                continue
            price = parse_price(row[close_idx])
            if price is not None:
                prices[code] = price
    return prices


def _fetch_monthly_ir0001_map(client: PoliteHttpClient, month_start: date) -> dict[str, str]:
    rwd = client.get_json(
        TWSE_MFI94U_RWD_URL,
        params={"date": month_start.strftime("%Y%m01"), "response": "json"},
    )
    out: dict[str, str] = {}
    if isinstance(rwd, dict) and str(rwd.get("stat", "")).upper() == "OK":
        for row in rwd.get("data", []):
            if not isinstance(row, list) or len(row) < 2:
                continue
            d = parse_roc_or_iso_date(str(row[0]))
            val = parse_price(row[1])
            if d is not None and val is not None:
                out[d.isoformat()] = val
    return out


def _load_known_holidays(out_dir: Path) -> set[str]:
    holidays: set[str] = set()
    cal_dir = out_dir / "calendar"
    if cal_dir.exists():
        for p in cal_dir.glob("*.json"):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                for h in data.get("holidays", []):
                    holidays.add(str(h))
            except Exception:
                continue
    return holidays


def _load_existing_dates(out_dir: Path) -> set[str]:
    dates: set[str] = set()
    eod_dir = out_dir / "eod"
    if eod_dir.exists():
        for p in eod_dir.glob("*.csv.gz"):
            for d, _, _ in read_gzip_csv_rows(p):
                dates.add(d)
    return dates


def backfill_range(
    from_date: date,
    to_date: date,
    out_dir: Path,
    client: PoliteHttpClient,
    resume: bool = True,
) -> list[tuple[str, str, str]]:
    """Backfill historical daily EOD prices locally (not meant for GitHub Actions)."""
    holidays = _load_known_holidays(out_dir)
    existing_dates = _load_existing_dates(out_dir) if resume else set()

    collected_rows: list[tuple[str, str, str]] = []
    ir0001_month_cache: dict[str, dict[str, str]] = {}

    cur = from_date
    while cur <= to_date:
        iso = cur.isoformat()
        if cur.weekday() >= 5 or iso in holidays or iso in existing_dates:
            cur += timedelta(days=1)
            continue

        twse_payload = client.get_json(
            TWSE_MI_INDEX_URL,
            params={"date": cur.strftime("%Y%m%d"), "type": "ALLBUT0999", "response": "json"},
        )
        twse_prices, ir0001 = parse_twse_mi_index(twse_payload, cur)
        if not twse_prices:
            logger.info("%s: no TWSE trading rows (likely holiday), skipping", iso)
            cur += timedelta(days=1)
            continue

        tpex_payload = client.get_json(
            TPEX_DAILY_QUOTES_URL,
            params={"date": f"{cur.year}/{cur.month:02d}/{cur.day:02d}", "response": "json"},
        )
        tpex_prices = parse_tpex_daily_quotes(tpex_payload)

        merged = dict(tpex_prices)
        merged.update(twse_prices)

        if ir0001 is None:
            ym = cur.strftime("%Y-%m")
            if ym not in ir0001_month_cache:
                ir0001_month_cache[ym] = _fetch_monthly_ir0001_map(client, cur)
            ir0001 = ir0001_month_cache[ym].get(iso)
        if ir0001 is None:
            raise BlockedOrFetchError(f"Missing {INDEX_RETURN_SYMBOL} on historical trading day {iso}", TWSE_MFI94U_RWD_URL)

        merged[INDEX_RETURN_SYMBOL] = ir0001
        day_rows = [(iso, sym, merged[sym]) for sym in sorted(merged)]
        collected_rows.extend(day_rows)
        logger.info("Backfilled %s: %d rows", iso, len(day_rows))

        cur += timedelta(days=1)

    if collected_rows:
        current_year = taipei_now().year
        grouped = group_rows_by_period(collected_rows, current_year=current_year)
        for rel_path, rows in grouped.items():
            merge_and_write_eod(out_dir / rel_path, rows)

    return collected_rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backfill historical TWSE/TPEx daily closes locally.")
    parser.add_argument("--from", dest="from_date", required=True, help="Start date (YYYY-MM-DD)")
    parser.add_argument("--to", dest="to_date", required=True, help="End date (YYYY-MM-DD)")
    parser.add_argument("--out-dir", default="dist", help="Output bundle directory")
    parser.add_argument("--interval", type=float, default=3.2, help="Minimum seconds between HTTP requests (>= 3.0)")
    parser.add_argument("--no-resume", action="store_true", help="Re-fetch dates already in out-dir/eod")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    start = date.fromisoformat(args.from_date)
    end = date.fromisoformat(args.to_date)
    if start > end:
        raise SystemExit("--from must be <= --to")

    client = PoliteHttpClient(min_interval_sec=max(args.interval, 3.0))
    rows = backfill_range(start, end, Path(args.out_dir), client, resume=not args.no_resume)
    logger.info("Done historical backfill: %d total rows", len(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
