from __future__ import annotations

import argparse
import json
import logging
from collections import Counter
from decimal import Decimal
import gzip
from pathlib import Path

from src.common import (
    INDEX_RETURN_SYMBOL,
    MAX_STOCK_DROP_RATIO,
    MIN_EOD_ROWS_PER_DAY,
    parse_decimal_or_none,
    read_gzip_csv_rows,
    read_gzip_json,
    sha256_file,
)

logger = logging.getLogger(__name__)


def validate_bundle(dist_dir: Path, prev_metadata_path: Path | None = None) -> list[str]:
    """Validate all bundle invariants; return list of human-readable error strings (empty = valid)."""
    errors: list[str] = []

    manifest_path = dist_dir / "manifest.json"
    if not manifest_path.exists():
        return [f"Missing manifest.json in {dist_dir}"]

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = manifest.get("files", [])
    if not isinstance(files, list) or not files:
        errors.append("manifest.json contains no files")

    # Rule 5: Manifest sha256 and byte sizes match files on disk
    for entry in files:
        rel = entry.get("path")
        if not rel:
            errors.append("manifest entry missing path")
            continue
        target = dist_dir / rel
        if not target.exists():
            errors.append(f"manifest lists missing file: {rel}")
            continue
        actual_size = target.stat().st_size
        actual_sha = sha256_file(target)
        if actual_size != entry.get("bytes"):
            errors.append(f"byte size mismatch for {rel}: manifest={entry.get('bytes')} actual={actual_size}")
        if actual_sha != entry.get("sha256"):
            errors.append(f"sha256 mismatch for {rel}: manifest={entry.get('sha256')} actual={actual_sha}")

    # Rules 1 & 4: EOD files ascending date, no duplicates, >= 1,500 rows/day, IR0001 on every trading day
    eod_paths = sorted((dist_dir / "eod").glob("*.csv.gz")) if (dist_dir / "eod").exists() else []
    if not eod_paths:
        errors.append("No EOD files found under eod/")
    for eod_path in eod_paths:
        try:
            rows = read_gzip_csv_rows(eod_path)
        except (OSError, gzip.BadGzipFile, KeyError, ValueError) as exc:
            errors.append(f"Unreadable EOD file {eod_path.name}: {exc}")
            continue
        if not rows:
            errors.append(f"EOD file is empty: {eod_path.name}")
            continue
        prev_date: str | None = None
        seen_keys: set[tuple[str, str]] = set()
        rows_per_day: Counter[str] = Counter()
        ir0001_dates: set[str] = set()

        for d, sym, close_str in rows:
            if prev_date is not None and d < prev_date:
                errors.append(f"{eod_path.name}: dates not non-decreasing ({d} after {prev_date})")
                break
            prev_date = d
            key = (d, sym)
            if key in seen_keys:
                errors.append(f"{eod_path.name}: duplicate (date, symbol) {key}")
                continue
            seen_keys.add(key)
            dec = parse_decimal_or_none(close_str)
            if dec is None or dec <= 0:
                errors.append(f"{eod_path.name}: invalid close price for {key}: {close_str!r}")
            rows_per_day[d] += 1
            if sym == INDEX_RETURN_SYMBOL:
                ir0001_dates.add(d)

        for d, count in sorted(rows_per_day.items()):
            if count < MIN_EOD_ROWS_PER_DAY:
                errors.append(f"{eod_path.name}: {d} has only {count} rows (< {MIN_EOD_ROWS_PER_DAY})")
            if d not in ir0001_dates:
                errors.append(f"{eod_path.name}: missing {INDEX_RETURN_SYMBOL} on {d}")

    # Rules 2 & 3: Metadata stock count drop <= 5%, ETF sectorWeights sum in [0.95, 1.05]
    meta_path = dist_dir / "metadata.json.gz"
    if not meta_path.exists():
        errors.append("Missing metadata.json.gz")
    else:
        try:
            meta = read_gzip_json(meta_path)
        except (OSError, gzip.BadGzipFile, json.JSONDecodeError) as exc:
            errors.append(f"Unreadable metadata.json.gz: {exc}")
            meta = None
        if meta is None:
            stocks = []
        else:
            stocks = meta.get("stocks", []) if isinstance(meta, dict) else []
            if not stocks:
                errors.append("metadata.json.gz contains empty stocks list")
        if prev_metadata_path is not None and prev_metadata_path.exists():
            prev_meta = read_gzip_json(prev_metadata_path)
            prev_stocks = prev_meta.get("stocks", []) if isinstance(prev_meta, dict) else []
            if prev_stocks:
                drop_ratio = Decimal(len(prev_stocks) - len(stocks)) / Decimal(len(prev_stocks))
                if drop_ratio > MAX_STOCK_DROP_RATIO:
                    errors.append(
                        f"Stock count dropped by {drop_ratio:.2%} ({len(prev_stocks)} -> {len(stocks)}), "
                        f"exceeds {MAX_STOCK_DROP_RATIO:.0%} limit"
                    )

        for item in stocks:
            sector_weights = item.get("sectorWeights")
            if sector_weights is not None:
                if not isinstance(sector_weights, dict) or not sector_weights:
                    errors.append(f"{item.get('symbol')}: empty sectorWeights")
                    continue
                total = sum((Decimal(str(v)) for v in sector_weights.values()), Decimal("0"))
                if total < Decimal("0.95") or total > Decimal("1.05"):
                    errors.append(f"{item.get('symbol')}: sectorWeights sum={total} outside [0.95, 1.05]")

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate generated InvestLife static data bundle.")
    parser.add_argument("--dist-dir", required=True, help="Directory containing manifest.json, eod/, metadata.json.gz")
    parser.add_argument("--prev-metadata", default=None, help="Optional previous metadata.json.gz for drop check")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    errors = validate_bundle(
        dist_dir=Path(args.dist_dir),
        prev_metadata_path=Path(args.prev_metadata) if args.prev_metadata else None,
    )
    if errors:
        for err in errors:
            logger.error("VALIDATION FAILED: %s", err)
        return 1
    logger.info("Validation passed for %s", args.dist_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
