from __future__ import annotations

import csv
import gzip
import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable, Sequence

SCHEMA_VERSION = 1
TAIPEI_TZ = timezone(timedelta(hours=8))
MIN_EOD_ROWS_PER_DAY = 1500
MAX_STOCK_DROP_RATIO = Decimal("0.05")
INDEX_RETURN_SYMBOL = "IR0001"

# TWSE / TPEx eligible securities:
# - 4-digit stocks & early ETFs (e.g. 2330, 0050, 0056)
# - 5-6 char ETFs starting with "00" and optional suffix letter A/B/L/R/U/K (e.g. 006208, 00631L, 00679B, 00400A, 00715L)
# - Special stocks (4 digits + optional 1 letter? Wait: prefer excludes warrants like 03xxxx..08xxxx, 7xxxxx, 02xxxx ETNs)
_STOCK_RE = re.compile(r"^\d{4}$")
_ETF_RE = re.compile(r"^00\d{3,4}[A-Z]?$")
_PREFERRED_RE = re.compile(r"^\d{4}[A-Z]$")


def is_eligible_security(symbol: str) -> bool:
    """Keep listed/OTC stocks, preferred shares, and ETFs; exclude warrants, ETNs, and bull/bear certs."""
    code = symbol.strip().upper()
    if not code:
        return False
    if _STOCK_RE.match(code) or _ETF_RE.match(code) or _PREFERRED_RE.match(code):
        return True
    return False


def is_etf_symbol(symbol: str) -> bool:
    """Taiwan ETFs start with 00 and have 4 to 6 characters (with optional L/R/B/U/A/K suffix)."""
    code = symbol.strip().upper()
    if not code.startswith("00"):
        return False
    return bool(_STOCK_RE.match(code) or _ETF_RE.match(code))


def parse_roc_or_iso_date(raw: str) -> date | None:
    """Parse ROC (1151201, 115/12/01) or Gregorian (2026-12-01, 2026/12/01, 20261201) date."""
    text = raw.strip()
    if not text:
        return None

    for sep in ("-", "/"):
        if sep in text:
            parts = text.split(sep)
            if len(parts) != 3:
                return None
            try:
                year = int(parts[0])
                if year < 1911:
                    year += 1911
                return date(year, int(parts[1]), int(parts[2]))
            except ValueError:
                return None

    digits = "".join(ch for ch in text if ch.isdigit())
    try:
        if len(digits) == 8:
            return date(int(digits[0:4]), int(digits[4:6]), int(digits[6:8]))
        if len(digits) == 7:
            return date(int(digits[0:3]) + 1911, int(digits[3:5]), int(digits[5:7]))
    except ValueError:
        return None
    return None


def normalize_decimal(value: Decimal) -> str:
    """Format Decimal cleanly as plain non-scientific string."""
    normalized = value.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text in ("-0", ""):
        return "0"
    return text


def parse_price(raw: str | int | float | None) -> str | None:
    """Parse positive closing price; return None for '--', blanks, or non-positive values."""
    if raw is None:
        return None
    text = str(raw).strip().replace(",", "")
    if not text or all(ch == "-" for ch in text):
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    if dec <= 0:
        return None
    return normalize_decimal(dec)


def parse_decimal_or_none(raw: str | int | float | None) -> Decimal | None:
    if raw is None:
        return None
    text = str(raw).strip().replace(",", "")
    if not text or all(ch == "-" for ch in text):
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def write_json(path: Path, payload: object, indent: int = 2) -> None:
    ensure_parent(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, ensure_ascii=False, indent=indent)
        f.write("\n")
    tmp.replace(path)


def write_gzip_json(path: Path, payload: object) -> None:
    ensure_parent(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with tmp.open("wb") as raw_f:
        with gzip.GzipFile(fileobj=raw_f, mode="wb", mtime=0) as gz:
            gz.write(raw)
    tmp.replace(path)


def read_gzip_json(path: Path) -> object:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def write_gzip_csv(path: Path, header: Sequence[str], rows: Iterable[Sequence[str]]) -> None:
    ensure_parent(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("wb") as raw_f:
        with gzip.GzipFile(fileobj=raw_f, mode="wb", mtime=0) as gz:
            text_stream = gzip.io.TextIOWrapper(gz, encoding="utf-8", newline="\n") if hasattr(gzip, "io") else None
            if text_stream is None:
                import io
                text_stream = io.TextIOWrapper(gz, encoding="utf-8", newline="")
            writer = csv.writer(text_stream, lineterminator="\n")
            writer.writerow(header)
            for row in rows:
                writer.writerow(row)
            text_stream.flush()
            text_stream.detach()
    tmp.replace(path)


def read_gzip_csv_rows(path: Path) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for rec in reader:
            rows.append((rec["date"].strip(), rec["symbol"].strip().upper(), rec["close"].strip()))
    return rows


def taipei_now() -> datetime:
    return datetime.now(TAIPEI_TZ)
