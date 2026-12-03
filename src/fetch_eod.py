from __future__ import annotations

import csv
import io
import logging
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Iterable

from src.common import (
    INDEX_RETURN_SYMBOL,
    is_eligible_security,
    parse_price,
    parse_roc_or_iso_date,
    read_gzip_csv_rows,
    write_gzip_csv,
)
from src.http_client import BlockedOrFetchError, PoliteHttpClient

logger = logging.getLogger(__name__)

TWSE_DAILY_ALL_URL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TPEX_DAILY_CLOSE_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
TWSE_DAILY_ALL_RWD_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY_ALL"
TWSE_MFI94U_OPEN_URL = "https://openapi.twse.com.tw/v1/indicesReport/MFI94U"
TWSE_MFI94U_RWD_URL = "https://www.twse.com.tw/rwd/zh/TAIEX/MFI94U"


class EodRow(tuple):
    """(date_iso, symbol, close, exchange, name)"""


def fetch_daily_eod(client: PoliteHttpClient) -> tuple[date, list[tuple[str, str, str]], dict[str, tuple[str, str]]]:
    """Fetch latest daily closing prices for TWSE, TPEx, and IR0001.

    Returns:
        target_date: Verified single trading date shared across sources.
        rows: Sorted list of (date_iso, symbol, close) including IR0001.
        symbol_directory: symbol -> (name, exchange) from EOD quotes for metadata completeness.
    """
    twse_raw = client.get_json(TWSE_DAILY_ALL_URL)
    if not isinstance(twse_raw, list) or not twse_raw:
        raise BlockedOrFetchError("Empty or invalid TWSE STOCK_DAY_ALL payload", TWSE_DAILY_ALL_URL)

    tpex_raw = client.get_json(TPEX_DAILY_CLOSE_URL)
    if not isinstance(tpex_raw, list) or not tpex_raw:
        raise BlockedOrFetchError("Empty or invalid TPEx daily close payload", TPEX_DAILY_CLOSE_URL)

    twse_raw = _refresh_twse_if_stale(client, twse_raw, tpex_raw)

    twse_dates: set[date] = set()
    tpex_dates: set[date] = set()
    by_symbol: dict[str, str] = {}
    symbol_directory: dict[str, tuple[str, str]] = {}

    for item in twse_raw:
        if not isinstance(item, dict):
            continue
        d = parse_roc_or_iso_date(str(item.get("Date", "")))
        if d is not None:
            twse_dates.add(d)
        code = str(item.get("Code", "")).strip().upper()
        name = str(item.get("Name", "")).strip()
        if not is_eligible_security(code):
            continue
        symbol_directory.setdefault(code, (name, "TSE"))
        price = parse_price(item.get("ClosingPrice"))
        if price is not None:
            by_symbol[code] = price

    for item in tpex_raw:
        if not isinstance(item, dict):
            continue
        d = parse_roc_or_iso_date(str(item.get("Date", "")))
        if d is not None:
            tpex_dates.add(d)
        code = str(item.get("SecuritiesCompanyCode", "")).strip().upper()
        name = str(item.get("CompanyName", "")).strip()
        if not is_eligible_security(code):
            continue
        symbol_directory.setdefault(code, (name, "OTC"))
        price = parse_price(item.get("Close"))
        if price is not None and code not in by_symbol:
            by_symbol[code] = price

    if len(twse_dates) != 1 or len(tpex_dates) != 1:
        raise BlockedOrFetchError(
            f"Ambiguous EOD dates: TWSE={sorted(map(str, twse_dates))}, TPEx={sorted(map(str, tpex_dates))}",
            TWSE_DAILY_ALL_URL,
        )

    twse_date = next(iter(twse_dates))
    tpex_date = next(iter(tpex_dates))
    if twse_date != tpex_date:
        raise BlockedOrFetchError(
            f"Exchange EOD date mismatch (TWSE={twse_date}, TPEx={tpex_date}); exchange may still be updating",
            TPEX_DAILY_CLOSE_URL,
        )

    ir0001_close = _fetch_ir0001_for_date(client, twse_date)
    by_symbol[INDEX_RETURN_SYMBOL] = ir0001_close

    date_iso = twse_date.isoformat()
    rows = [(date_iso, symbol, by_symbol[symbol]) for symbol in sorted(by_symbol)]
    logger.info("Fetched EOD %s: %d symbols (incl. %s)", date_iso, len(rows), INDEX_RETURN_SYMBOL)
    return twse_date, rows, symbol_directory


def _payload_dates(raw: list) -> set[date]:
    dates: set[date] = set()
    for item in raw:
        if isinstance(item, dict):
            d = parse_roc_or_iso_date(str(item.get("Date", "")))
            if d is not None:
                dates.add(d)
    return dates


def _refresh_twse_if_stale(client: PoliteHttpClient, twse_raw: list, tpex_raw: list) -> list:
    """TWSE OpenAPI STOCK_DAY_ALL often lags hours (sometimes until next morning) behind TPEx.

    When TWSE is older than TPEx, fall back to the www.twse.com.tw RWD endpoint (CSV),
    converted to the OpenAPI field shape.
    """
    twse_dates = _payload_dates(twse_raw)
    tpex_dates = _payload_dates(tpex_raw)
    if not twse_dates or not tpex_dates or max(twse_dates) >= max(tpex_dates):
        return twse_raw
    logger.warning(
        "TWSE OpenAPI stale (%s < TPEx %s); falling back to RWD STOCK_DAY_ALL",
        max(twse_dates), max(tpex_dates),
    )
    try:
        text = client.get_text(TWSE_DAILY_ALL_RWD_URL, params={"response": "csv"}, encoding="utf-8")
    except BlockedOrFetchError as exc:
        logger.warning("TWSE RWD fallback failed: %s", exc)
        return twse_raw
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    header_idx = next((i for i, r in enumerate(rows) if "證券代號" in r and "收盤價" in r), None)
    if header_idx is None:
        logger.warning("TWSE RWD fallback: unexpected CSV layout")
        return twse_raw
    header = [h.strip() for h in rows[header_idx]]
    col = {name: header.index(name) for name in ("證券代號", "證券名稱", "收盤價")}
    date_col = header.index("日期") if "日期" in header else None
    converted: list[dict] = []
    for r in rows[header_idx + 1:]:
        if len(r) < len(header) or not r[col["證券代號"]].strip():
            continue
        converted.append({
            "Date": r[date_col].strip() if date_col is not None else "",
            "Code": r[col["證券代號"]].strip(),
            "Name": r[col["證券名稱"]].strip(),
            "ClosingPrice": r[col["收盤價"]].strip(),
        })
    if not converted or _payload_dates(converted) != {max(tpex_dates)}:
        logger.warning("TWSE RWD fallback did not yield TPEx date; keeping OpenAPI payload")
        return twse_raw
    return converted


def _fetch_ir0001_for_date(client: PoliteHttpClient, target_date: date) -> str:
    open_raw = client.get_json(TWSE_MFI94U_OPEN_URL)
    if isinstance(open_raw, list):
        for item in open_raw:
            if not isinstance(item, dict):
                continue
            d = parse_roc_or_iso_date(str(item.get("Date", "")))
            if d == target_date:
                val = parse_price(item.get("TAIEXTotalReturnIndex"))
                if val is not None:
                    return val

    # Fallback to monthly historical MFI94U endpoint for target_date
    month_param = target_date.strftime("%Y%m01")
    rwd = client.get_json(TWSE_MFI94U_RWD_URL, params={"date": month_param, "response": "json"})
    if isinstance(rwd, dict) and str(rwd.get("stat", "")).upper() == "OK":
        for row in rwd.get("data", []):
            if not isinstance(row, list) or len(row) < 2:
                continue
            d = parse_roc_or_iso_date(str(row[0]))
            if d == target_date:
                val = parse_price(row[1])
                if val is not None:
                    return val

    raise BlockedOrFetchError(
        f"Missing {INDEX_RETURN_SYMBOL} total return index for {target_date.isoformat()}",
        TWSE_MFI94U_RWD_URL,
    )


def merge_and_write_eod(
    target_path: Path,
    new_rows: Iterable[tuple[str, str, str]],
    existing_path: Path | None = None,
) -> tuple[str, str]:
    """Merge new (date, symbol, close) rows into existing gzipped CSV and write sorted output."""
    merged: dict[tuple[str, str], str] = {}
    src_path = existing_path if (existing_path is not None and existing_path.exists()) else (
        target_path if target_path.exists() else None
    )
    if src_path is not None:
        for d, sym, close in read_gzip_csv_rows(src_path):
            merged[(d, sym)] = close

    for d, sym, close in new_rows:
        merged[(d, sym.strip().upper())] = close

    sorted_rows = [(d, sym, merged[(d, sym)]) for (d, sym) in sorted(merged)]
    if not sorted_rows:
        raise ValueError(f"Refusing to write empty EOD file: {target_path}")

    write_gzip_csv(target_path, ("date", "symbol", "close"), sorted_rows)
    return sorted_rows[0][0], sorted_rows[-1][0]


def group_rows_by_period(
    rows: Iterable[tuple[str, str, str]],
    current_year: int,
) -> dict[Path, list[tuple[str, str, str]]]:
    """Group (YYYY-MM-DD, symbol, close) into eod/YYYY.csv.gz (past years) or eod/YYYY-MM.csv.gz (current year)."""
    grouped: dict[Path, list[tuple[str, str, str]]] = defaultdict(list)
    for d, sym, close in rows:
        yr = int(d[0:4])
        if yr < current_year:
            rel = Path("eod") / f"{d[0:4]}.csv.gz"
        else:
            rel = Path("eod") / f"{d[0:7]}.csv.gz"
        grouped[rel].append((d, sym, close))
    return dict(grouped)
