from __future__ import annotations

import argparse
import json
import logging
import shutil
import tempfile
from pathlib import Path

from src.common import taipei_now
from src.fetch_calendar import fetch_and_write_calendars
from src.fetch_eod import fetch_daily_eod, merge_and_write_eod
from src.fetch_metadata import build_metadata
from src.http_client import PoliteHttpClient
from src.manifest import build_manifest
from src.validate import validate_bundle

logger = logging.getLogger(__name__)


def build_daily_bundle(
    out_dir: Path,
    client: PoliteHttpClient,
    prev_manifest_path: Path | None = None,
    prev_metadata_path: Path | None = None,
    prev_month_eod_path: Path | None = None,
    skip_if_unchanged: bool = False,
    calendar_years: list[int] | None = None,
    manual_holidays_path: Path | None = None,
    top_etf_count: int = 100,
    refresh_etf_holdings: bool = False,
) -> int:
    """Build daily static bundle into a staging dir, validate strictly, and promote only on success.

    Exit codes:
        0: Updated bundle built & validated cleanly.
        1: Fetch or validation failure (existing out_dir untouched).
        2: Skipped because latestEodDate already matches prev_manifest (--skip-if-unchanged).
    """
    target_date, eod_rows, symbol_directory = fetch_daily_eod(client)
    date_iso = target_date.isoformat()

    if skip_if_unchanged and prev_manifest_path is not None and prev_manifest_path.exists():
        prev_manifest = json.loads(prev_manifest_path.read_text(encoding="utf-8"))
        if prev_manifest.get("latestEodDate") == date_iso:
            logger.info("Skipping publish: latestEodDate=%s already published", date_iso)
            return 2

    years = calendar_years or [target_date.year, target_date.year + 1]

    with tempfile.TemporaryDirectory(prefix="investlife_stage_") as tmp_name:
        stage_dir = Path(tmp_name)
        month_rel = Path("eod") / f"{target_date.strftime('%Y-%m')}.csv.gz"
        existing_month = (
            prev_month_eod_path
            if (prev_month_eod_path is not None and prev_month_eod_path.exists())
            else (out_dir / month_rel if (out_dir / month_rel).exists() else None)
        )
        merge_and_write_eod(stage_dir / month_rel, eod_rows, existing_path=existing_month)

        eod_prices = {sym: close for _, sym, close in eod_rows}
        build_metadata(
            client=client,
            symbol_directory=symbol_directory,
            out_path=stage_dir / "metadata.json.gz",
            top_etf_count=top_etf_count,
            eod_prices=eod_prices,
            prev_metadata_path=prev_metadata_path,
            refresh_etf_holdings=refresh_etf_holdings,
        )
        fetch_and_write_calendars(
            client=client,
            years=years,
            out_dir=stage_dir,
            manual_config_path=manual_holidays_path,
        )
        build_manifest(stage_dir)

        errors = validate_bundle(stage_dir, prev_metadata_path=prev_metadata_path)
        if errors:
            for err in errors:
                logger.error("VALIDATION ERROR: %s", err)
            return 1

        out_dir.mkdir(parents=True, exist_ok=True)
        for src_file in stage_dir.rglob("*"):
            if not src_file.is_file():
                continue
            rel = src_file.relative_to(stage_dir)
            dest = out_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dest)

    logger.info("Successfully built and validated static data bundle for %s at %s", date_iso, out_dir)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build daily InvestLife static data bundle.")
    parser.add_argument("--out-dir", default="dist", help="Destination output directory")
    parser.add_argument("--prev-manifest", default=None, help="Previous manifest.json for same-day skip check")
    parser.add_argument("--prev-metadata", default=None, help="Previous metadata.json.gz for stock drop validation")
    parser.add_argument("--prev-month-eod", default=None, help="Previous eod/YYYY-MM.csv.gz to append/merge into")
    parser.add_argument("--skip-if-unchanged", action="store_true", help="Exit cleanly without writing if latestEodDate unchanged")
    parser.add_argument("--interval", type=float, default=3.1, help="Minimum HTTP interval seconds (>= 3.0)")
    parser.add_argument("--calendar-years", nargs="*", type=int, default=None, help="Specific calendar years to fetch")
    parser.add_argument("--manual-holidays", default="config/manual_holidays.json", help="Manual closure overrides JSON")
    parser.add_argument("--top-etf-count", type=int, default=100, help="Max top domestic equity ETFs to cover")
    parser.add_argument(
        "--refresh-etf-holdings",
        action="store_true",
        help="Re-fetch ETF holdings from MoneyDJ instead of reusing prev-metadata cache",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    client = PoliteHttpClient(min_interval_sec=max(args.interval, 3.0))

    rc = build_daily_bundle(
        out_dir=Path(args.out_dir),
        client=client,
        prev_manifest_path=Path(args.prev_manifest) if args.prev_manifest else None,
        prev_metadata_path=Path(args.prev_metadata) if args.prev_metadata else None,
        prev_month_eod_path=Path(args.prev_month_eod) if args.prev_month_eod else None,
        skip_if_unchanged=args.skip_if_unchanged,
        calendar_years=args.calendar_years,
        manual_holidays_path=Path(args.manual_holidays) if args.manual_holidays else None,
        top_etf_count=args.top_etf_count,
        refresh_etf_holdings=args.refresh_etf_holdings,
    )
    # Exit 0 on skip-if-unchanged so scheduled fallback slots exit cleanly unless caller checks flag
    if rc == 2:
        skip_flag = Path(args.out_dir) / ".skipped"
        skip_flag.parent.mkdir(parents=True, exist_ok=True)
        skip_flag.write_text("unchanged\n", encoding="utf-8")
        return 0
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
