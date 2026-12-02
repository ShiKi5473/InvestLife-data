from __future__ import annotations

import html
import logging
import re
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from src.common import (
    INDEX_RETURN_SYMBOL,
    is_eligible_security,
    is_etf_symbol,
    normalize_decimal,
    parse_decimal_or_none,
    write_gzip_json,
)
from src.etf_rules import DEFAULT_INDUSTRY_NAMES, classify_etf
from src.http_client import BlockedOrFetchError, PoliteHttpClient

logger = logging.getLogger(__name__)

TWSE_INDUSTRY_URL = "https://mis.twse.com.tw/stock/api/getIndustry.jsp"
TWSE_COMPANY_INFO_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
TPEX_COMPANY_INFO_URL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"
TWSE_ETF_BASIC_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap47_L"
TWSE_ALL_ETF_URL = "https://mis.twse.com.tw/stock/data/all_etf.txt"
TWSE_ETF_RANK_URL = "https://openapi.twse.com.tw/v1/ETFReport/ETFRank"
MONEYDJ_HOLDINGS_URL = "https://www.moneydj.com/ETF/X/Basic/Basic0007B.xdjhtm"

_HOLDING_ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
_HOLDING_CELL_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_TW_CODE_RE = re.compile(r"\(([0-9A-Z]{4,6})\.TW\)")


def fetch_industry_map(client: PoliteHttpClient) -> dict[str, str]:
    """Build industryCode -> Chinese industry name mapping from live MIS endpoint + built-in fallback."""
    mapping = dict(DEFAULT_INDUSTRY_NAMES)
    try:
        payload = client.get_json(TWSE_INDUSTRY_URL)
        if isinstance(payload, dict):
            for market_key in ("tse", "otc"):
                for item in payload.get(market_key, []):
                    if not isinstance(item, dict):
                        continue
                    code = str(item.get("code", "")).strip()
                    name = str(item.get("name", "")).strip()
                    if code and name and code not in mapping:
                        mapping[code] = name
    except BlockedOrFetchError as exc:
        logger.warning("Failed to fetch live getIndustry.jsp, using built-in map: %s", exc)
    return mapping


def parse_moneydj_holdings_html(body: str) -> list[tuple[str, Decimal]]:
    """Parse MoneyDJ Basic0007B HTML holdings table into [(symbol, weight_ratio)]."""
    holdings_by_symbol: dict[str, Decimal] = {}
    for row_html in _HOLDING_ROW_RE.findall(body):
        cells = [_TAG_RE.sub("", c).strip() for c in _HOLDING_CELL_RE.findall(row_html)]
        if len(cells) < 2:
            continue
        match = _TW_CODE_RE.search(html.unescape(cells[0]))
        if not match:
            continue
        sym = match.group(1).strip().upper()
        pct = parse_decimal_or_none(cells[1].replace("%", ""))
        if pct is None or pct <= 0 or pct > Decimal("100"):
            continue
        ratio = pct / Decimal("100")
        holdings_by_symbol[sym] = holdings_by_symbol.get(sym, Decimal("0")) + ratio

    return sorted(holdings_by_symbol.items(), key=lambda x: x[1], reverse=True)


def aggregate_etf_holdings(
    holdings: list[tuple[str, Decimal]],
    stock_industry_map: dict[str, str],
) -> tuple[dict[str, str] | None, list[dict[str, str]] | None]:
    """Compute sectorWeights and topHoldings from parsed ETF constituent weights."""
    if not holdings:
        return None, None

    total_weight = sum((w for _, w in holdings), Decimal("0"))
    if total_weight < Decimal("0.85") or total_weight > Decimal("1.05"):
        return None, None

    sector_totals: dict[str, Decimal] = defaultdict(Decimal)
    for sym, weight in holdings:
        sector = stock_industry_map.get(sym) or "其他"
        sector_totals[sector] += weight

    # Normalize sector weights slightly if cash/derivatives sit around 5-15% so sectorWeights sums cleanly to 1.0000
    factor = Decimal("1") if Decimal("0.95") <= total_weight <= Decimal("1.05") else (Decimal("1") / total_weight)
    sector_weights: dict[str, str] = {}
    for sector, amt in sorted(sector_totals.items(), key=lambda item: item[1], reverse=True):
        scaled = (amt * factor).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        if scaled > 0:
            sector_weights[sector] = normalize_decimal(scaled)

    top_holdings = [
        {"symbol": sym, "weight": normalize_decimal(w.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))}
        for sym, w in holdings[:10]
    ]
    return sector_weights, top_holdings


def _select_top_domestic_equity_etfs(
    etf_info: dict[str, dict[str, str]],
    all_etf_payload: dict[str, Any] | None,
    etf_rank_payload: list[dict[str, Any]] | None,
    eod_etf_symbols: set[str],
    top_n: int = 20,
) -> list[str]:
    """Select top N domestic equity ETFs strictly using objective AUM / official rank (no personal list)."""
    aum_by_symbol: dict[str, Decimal] = {}
    if isinstance(all_etf_payload, dict):
        for group in all_etf_payload.get("a1", []):
            if not isinstance(group, dict):
                continue
            for item in group.get("msgArray", []):
                if not isinstance(item, dict):
                    continue
                code = str(item.get("a", "")).strip().upper()
                units = parse_decimal_or_none(item.get("c"))
                nav = parse_decimal_or_none(item.get("f"))
                if code and units is not None and nav is not None and units > 0 and nav > 0:
                    aum_by_symbol[code] = units * nav

    rank_bonus: dict[str, int] = {}
    if isinstance(etf_rank_payload, list):
        for row in etf_rank_payload:
            if not isinstance(row, dict):
                continue
            code = str(row.get("ETFsSecurityCode", "")).strip().upper()
            no_val = parse_decimal_or_none(row.get("No"))
            if code and no_val is not None:
                rank_bonus[code] = int(no_val)

    candidates: list[tuple[Decimal, int, str]] = []
    for sym, info in etf_info.items():
        if sym not in eod_etf_symbols:
            continue
        if sym.endswith(("L", "R", "B", "U")):
            continue
        fund_type = info.get("fund_type", "")
        has_foreign = info.get("has_foreign", "")
        if has_foreign != "否" and "國內成分證券" not in fund_type:
            continue
        if "債" in info.get("name", "") or "債" in fund_type:
            continue
        aum = aum_by_symbol.get(sym, Decimal("0"))
        rank = rank_bonus.get(sym, 9999)
        candidates.append((aum, -rank, sym))

    candidates.sort(reverse=True)
    return [sym for _, _, sym in candidates[:top_n]]


def build_metadata(
    client: PoliteHttpClient,
    symbol_directory: dict[str, tuple[str, str]],
    out_path: Path,
    top_etf_count: int = 20,
) -> dict[str, Any]:
    """Fetch company industry metadata + objective top-N ETF holdings and write metadata.json.gz."""
    industry_names = fetch_industry_map(client)

    twse_companies = client.get_json(TWSE_COMPANY_INFO_URL)
    tpex_companies = client.get_json(TPEX_COMPANY_INFO_URL)
    etf_basic = client.get_json(TWSE_ETF_BASIC_URL)

    try:
        all_etf_payload = client.get_json(TWSE_ALL_ETF_URL)
    except BlockedOrFetchError as exc:
        logger.warning("all_etf.txt unavailable, will rely on ETFRank: %s", exc)
        all_etf_payload = None

    try:
        etf_rank_payload = client.get_json(TWSE_ETF_RANK_URL)
    except BlockedOrFetchError as exc:
        logger.warning("ETFRank unavailable: %s", exc)
        etf_rank_payload = None

    company_map: dict[str, tuple[str, str, str]] = {}  # symbol -> (name, exchange, industryCode)
    if isinstance(twse_companies, list):
        for row in twse_companies:
            if not isinstance(row, dict):
                continue
            code = str(row.get("公司代號", "")).strip().upper()
            if not code or not is_eligible_security(code):
                continue
            name = str(row.get("公司簡稱") or row.get("公司名稱") or "").strip()
            ind_code = str(row.get("產業別", "")).strip()
            company_map[code] = (name, "TSE", ind_code)

    if isinstance(tpex_companies, list):
        for row in tpex_companies:
            if not isinstance(row, dict):
                continue
            code = str(row.get("SecuritiesCompanyCode", "")).strip().upper()
            if not code or not is_eligible_security(code):
                continue
            name = str(row.get("CompanyAbbreviation") or row.get("CompanyName") or "").strip()
            ind_code = str(row.get("SecuritiesIndustryCode", "")).strip()
            company_map.setdefault(code, (name, "OTC", ind_code))

    etf_info: dict[str, dict[str, str]] = {}
    if isinstance(etf_basic, list):
        for row in etf_basic:
            if not isinstance(row, dict):
                continue
            code = str(row.get("基金代號", "")).strip().upper()
            if not code or not is_eligible_security(code):
                continue
            etf_info[code] = {
                "name": html.unescape(str(row.get("基金簡稱") or row.get("基金中文名稱") or "")).strip(),
                "fund_type": html.unescape(str(row.get("基金類型", ""))).strip(),
                "tracking_index": html.unescape(str(row.get("標的指數/追蹤指數名稱", ""))).strip(),
                "has_foreign": str(row.get("是否包含國外成分股", "")).strip(),
            }

    all_symbols = sorted((set(symbol_directory.keys()) | set(company_map.keys()) | set(etf_info.keys())) - {INDEX_RETURN_SYMBOL})
    stock_industry_map: dict[str, str] = {}
    for sym in all_symbols:
        if sym in company_map:
            ind_code = company_map[sym][2]
            stock_industry_map[sym] = industry_names.get(ind_code) or "其他"

    eod_etf_symbols = {sym for sym in all_symbols if is_etf_symbol(sym)}
    top_etfs = _select_top_domestic_equity_etfs(
        etf_info=etf_info,
        all_etf_payload=all_etf_payload,
        etf_rank_payload=etf_rank_payload,
        eod_etf_symbols=eod_etf_symbols,
        top_n=top_etf_count,
    )
    logger.info("Selected top %d domestic equity ETFs for PCF holdings: %s", len(top_etfs), ", ".join(top_etfs))

    etf_constituents: dict[str, tuple[dict[str, str] | None, list[dict[str, str]] | None]] = {}
    for etf_sym in top_etfs:
        try:
            body = client.get_text(MONEYDJ_HOLDINGS_URL, params={"etfid": f"{etf_sym}.TW"}, encoding="utf-8")
            parsed = parse_moneydj_holdings_html(body)
            sector_w, top_h = aggregate_etf_holdings(parsed, stock_industry_map)
            etf_constituents[etf_sym] = (sector_w, top_h)
            if sector_w:
                logger.info("  %s: %d holdings, sectorWeights sum=%s", etf_sym, len(parsed), sum(Decimal(v) for v in sector_w.values()))
            else:
                logger.warning("  %s: skipped sectorWeights (parsed=%d)", etf_sym, len(parsed))
        except BlockedOrFetchError as exc:
            logger.warning("  %s: failed to fetch MoneyDJ holdings (%s)", etf_sym, exc)

    stocks_out: list[dict[str, Any]] = []
    for sym in all_symbols:
        dir_name, dir_ex = symbol_directory.get(sym, ("", ""))
        comp = company_map.get(sym)
        etf_meta = etf_info.get(sym)

        is_etf = is_etf_symbol(sym) or (etf_meta is not None and comp is None)
        exchange = dir_ex or (comp[1] if comp else "TSE")
        if is_etf:
            name = dir_name or (etf_meta["name"] if etf_meta else sym)
            ind_code = "B0"
            ind_name = "ETF"
            scope, multiplier, proxy = classify_etf(
                symbol=sym,
                name=name,
                fund_type=etf_meta["fund_type"] if etf_meta else "",
                tracking_index=etf_meta["tracking_index"] if etf_meta else "",
            )
            entry: dict[str, Any] = {
                "symbol": sym,
                "name": name,
                "exchange": exchange,
                "market": "TW",
                "currency": "TWD",
                "assetType": "ETF",
                "industryCode": ind_code,
                "industryName": ind_name,
                "etfScope": scope,
                "exposureMultiplier": multiplier,
            }
            if proxy:
                entry["proxySymbol"] = proxy
            sector_w, top_h = etf_constituents.get(sym, (None, None))
            if sector_w:
                entry["sectorWeights"] = sector_w
            if top_h:
                entry["topHoldings"] = top_h
            stocks_out.append(entry)
        else:
            name = dir_name or (comp[0] if comp else sym)
            ind_code = (comp[2] if comp else "") or "20"
            ind_name = industry_names.get(ind_code) or "其他"
            stocks_out.append(
                {
                    "symbol": sym,
                    "name": name,
                    "exchange": exchange,
                    "market": "TW",
                    "currency": "TWD",
                    "assetType": "STOCK",
                    "industryCode": ind_code,
                    "industryName": ind_name,
                    "exposureMultiplier": "1",
                }
            )

    payload = {"stocks": stocks_out}
    write_gzip_json(out_path, payload)
    logger.info("Wrote metadata for %d securities to %s", len(stocks_out), out_path)
    return payload
