from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from src.common import parse_roc_or_iso_date, write_json
from src.http_client import BlockedOrFetchError, PoliteHttpClient

logger = logging.getLogger(__name__)

TWSE_HOLIDAY_RWD_URL = "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule"
TWSE_HOLIDAY_OPEN_URL = "https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule"

_NON_HOLIDAY_MARKERS = ("開始交易日", "最後交易日")


def load_manual_holiday_overrides(config_path: Path | None, year: int) -> dict[str, str]:
    """Load ad-hoc closure overrides (e.g., typhoon days) from config/manual_holidays.json."""
    if config_path is None or not config_path.exists():
        return {}
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    overrides = raw.get("overrides", {}).get(str(year), [])
    out: dict[str, str] = {}
    for item in overrides:
        if not isinstance(item, dict):
            continue
        d = parse_roc_or_iso_date(str(item.get("date", "")))
        if d is not None and d.year == year:
            out[d.isoformat()] = str(item.get("name", "臨時休市")).strip() or "臨時休市"
    return out


def parse_rwd_holiday_rows(rows: list[list[Any]], target_year: int) -> dict[str, str]:
    """Extract official market closures (excluding '開始交易日'/'最後交易日' informational rows)."""
    holidays: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 2:
            continue
        d = parse_roc_or_iso_date(str(row[0]))
        name = str(row[1]).strip()
        if d is None or d.year != target_year:
            continue
        if any(marker in name for marker in _NON_HOLIDAY_MARKERS):
            continue
        holidays[d.isoformat()] = name
    return holidays


def build_year_calendar(
    year: int,
    holidays_map: dict[str, str],
) -> dict[str, Any]:
    """Build {year, holidays, holidayDetails, tradingDays} for a calendar year."""
    holiday_set = {d for d in holidays_map if d.startswith(f"{year:04d}-")}
    trading_days: list[str] = []
    cur = date(year, 1, 1)
    end = date(year, 12, 31)
    while cur <= end:
        iso = cur.isoformat()
        if cur.weekday() < 5 and iso not in holiday_set:
            trading_days.append(iso)
        cur += timedelta(days=1)

    return {
        "year": year,
        "holidays": sorted(holiday_set),
        "holidayDetails": [{"date": d, "name": holidays_map[d]} for d in sorted(holiday_set)],
        "tradingDays": trading_days,
    }


def fetch_and_write_calendars(
    client: PoliteHttpClient,
    years: list[int],
    out_dir: Path,
    manual_config_path: Path | None = None,
) -> list[Path]:
    """Fetch TWSE holiday schedule for requested years and write calendar/YYYY.json."""
    written: list[Path] = []
    open_rows: list[dict[str, Any]] | None = None

    for year in years:
        holidays: dict[str, str] = {}
        try:
            payload = client.get_json(
                TWSE_HOLIDAY_RWD_URL,
                params={"date": f"{year:04d}0101", "response": "json"},
            )
            if isinstance(payload, dict) and str(payload.get("stat", "")).lower() == "ok":
                holidays.update(parse_rwd_holiday_rows(payload.get("data", []), year))
        except BlockedOrFetchError as exc:
            logger.warning("RWD holidaySchedule failed for %d (%s), trying OpenAPI", year, exc)

        if not holidays:
            if open_rows is None:
                try:
                    raw = client.get_json(TWSE_HOLIDAY_OPEN_URL)
                    open_rows = raw if isinstance(raw, list) else []
                except BlockedOrFetchError:
                    open_rows = []
            for item in open_rows:
                if not isinstance(item, dict):
                    continue
                d = parse_roc_or_iso_date(str(item.get("Date", "")))
                name = str(item.get("Name", "")).strip()
                if d is not None and d.year == year and not any(m in name for m in _NON_HOLIDAY_MARKERS):
                    holidays[d.isoformat()] = name

        holidays.update(load_manual_holiday_overrides(manual_config_path, year))

        if not holidays:
            logger.info("Skipping calendar/%d.json: TWSE has not published %d holidays yet", year, year)
            continue

        cal_payload = build_year_calendar(year, holidays)
        out_path = out_dir / "calendar" / f"{year:04d}.json"
        write_json(out_path, cal_payload)
        written.append(out_path)
        logger.info("Wrote %s: %d holidays, %d trading days", out_path, len(cal_payload["holidays"]), len(cal_payload["tradingDays"]))

    return written
