from __future__ import annotations

import html
import re

# Fallback TWSE/TPEx standard two-digit industry code map (also merged with live getIndustry.jsp)
DEFAULT_INDUSTRY_NAMES: dict[str, str] = {
    "01": "水泥工業",
    "02": "食品工業",
    "03": "塑膠工業",
    "04": "紡織纖維",
    "05": "電機機械",
    "06": "電器電纜",
    "08": "玻璃陶瓷",
    "09": "造紙工業",
    "10": "鋼鐵工業",
    "11": "橡膠工業",
    "12": "汽車工業",
    "14": "建材營造",
    "15": "航運業",
    "16": "觀光餐旅",
    "17": "金融保險業",
    "18": "貿易百貨",
    "19": "綜合",
    "20": "其他",
    "21": "化學工業",
    "22": "生技醫療業",
    "23": "油電燃氣業",
    "24": "半導體業",
    "25": "電腦及週邊設備業",
    "26": "光電業",
    "27": "通信網路業",
    "28": "電子零組件業",
    "29": "電子通路業",
    "30": "資訊服務業",
    "31": "其他電子業",
    "32": "文化創意業",
    "33": "農業科技業",
    "34": "電子商務",
    "35": "綠能環保",
    "36": "數位雲端",
    "37": "運動休閒",
    "38": "居家生活",
    "80": "管理股票",
    "B0": "ETF",
}

# Objective tracking-index rules -> (etfScope, proxySymbol)
# Covers leveraged/inverse ETFs (L/R suffixes) and unleveraged index lookups using public index metadata.
_LEVERAGED_INDEX_PROXY_RULES: list[tuple[tuple[str, ...], str, str | None]] = [
    (("臺灣50", "台灣50"), "BROAD_EQUITY", "0050"),
    (("發行量加權股價", "臺灣加權", "台灣加權"), "BROAD_EQUITY", "IR0001"),
    (("MSCI台灣", "MSCI臺灣"), "BROAD_EQUITY", "006203"),
    (("藍籌30", "藍籌"), "BROAD_EQUITY", "00690"),
    (("工業菁英30", "工業30"), "THEMATIC_SECTOR", "00728"),
    (("NASDAQ-100", "NASDAQ 100", "NASDAQ"), "BROAD_EQUITY", "00662"),
    (("標普500", "S&P 500", "S&P500"), "BROAD_EQUITY", "00646"),
    (("道瓊工業", "道瓊"), "BROAD_EQUITY", "00646"),
    (("上証180", "上證180"), "BROAD_EQUITY", "006205"),
    (("滬深300",), "BROAD_EQUITY", "006207"),
    (("富時中國A50", "中國A50"), "BROAD_EQUITY", "00636"),
    (("MSCI中國", "中國50"), "BROAD_EQUITY", "00752"),
    (("恒生國企", "恒指", "恆生", "香港"), "BROAD_EQUITY", "00649"),
    (("東証", "東證", "日經", "富時日本"), "BROAD_EQUITY", "00645"),
    (("NIFTY", "印度"), "BROAD_EQUITY", "00652"),
    (("20+年期債券", "20年期(以上)美國公債", "美國政府20"), "BOND", "00679B"),
    (("7-10年期債券", "美國政府7-10", "美債7-10"), "BOND", "00697B"),
    (("黃金",), "COMMODITY", "00635U"),
    (("原油", "布蘭特"), "COMMODITY", "00642U"),
    (("黃豆",), "COMMODITY", None),
    (("美元", "日圓"), "OTHER", None),
]

_THEMATIC_KEYWORDS = (
    "半導體",
    "晶片",
    "科技",
    "AI",
    "人工智慧",
    "5G",
    "通訊",
    "網路",
    "電動車",
    "智能車",
    "金融",
    "航運",
    "生技",
    "醫療",
    "綠能",
    "電動",
    "關鍵",
    "不動產",
    "REIT",
    "元宇宙",
    "太空",
    "衛星",
    "電池",
    "機器人",
    "防衛",
    "軍工",
    "中小",
)

_BROAD_EQUITY_KEYWORDS = (
    "臺灣50",
    "台灣50",
    "加權",
    "中型100",
    "摩台",
    "公司治理",
    "永續",
    "ESG",
    "高股息",
    "優息",
    "高息",
    "動能",
    "價值",
    "成長",
    "低波",
    "大盤",
    "S&P 500",
    "S&P500",
    "標普500",
    "NASDAQ",
    "那斯達克",
    "道瓊",
    "費城",
    "MSCI台灣",
    "MSCI臺灣",
    "FTSE",
    "全球",
    "美股",
    "日經",
    "東證",
    "TOP",
)


def classify_etf(
    symbol: str,
    name: str,
    fund_type: str = "",
    tracking_index: str = "",
) -> tuple[str, str, str | None]:
    """Classify an ETF using objective exchange rules into (etfScope, exposureMultiplier, proxySymbol)."""
    sym = symbol.strip().upper()
    clean_name = html.unescape(name).strip()
    clean_type = html.unescape(fund_type).strip()
    clean_index = html.unescape(tracking_index).strip()
    combined = f"{clean_name} {clean_index} {clean_type}"

    # 1. Leveraged / Inverse ETFs (all L / R suffix ETFs + name/index direction checks)
    # Note: fund_type often says "槓桿/反向", so direction must check symbol suffix (L/R) and fund name/index, NOT fund_type.
    is_leveraged_sym = sym.endswith("L")
    is_inverse_sym = sym.endswith("R")
    name_and_index = f"{clean_name} {clean_index}"
    is_leveraged_name = not is_inverse_sym and ("正向2倍" in name_and_index or "正2" in clean_name or "兩倍" in name_and_index or "2倍" in name_and_index)
    is_inverse_name = not is_leveraged_sym and ("反向" in name_and_index or "反1" in clean_name or "反一" in clean_name)

    if is_leveraged_sym or is_inverse_sym or is_leveraged_name or is_inverse_name:
        if is_inverse_sym or (not is_leveraged_sym and is_inverse_name):
            multiplier = "-2" if ("反向2倍" in name_and_index or "反向二倍" in name_and_index or "反2" in clean_name) else "-1"
        else:
            multiplier = "2"

        for keywords, scope, proxy in _LEVERAGED_INDEX_PROXY_RULES:
            if any(kw.upper() in combined.upper() for kw in keywords):
                proxy_val = proxy if proxy != sym else None
                return scope, multiplier, proxy_val

        # Fallback scope if leveraged/inverse index isn't in known table
        if "債" in combined:
            return "BOND", multiplier, None
        if any(k in combined for k in ("期貨", "原油", "黃金", "黃豆", "白銀", "銅")):
            return "COMMODITY", multiplier, None
        return "OTHER", multiplier, None

    # 2. Bond ETFs
    if sym.endswith("B") or "債" in clean_name or "債券" in clean_type:
        return "BOND", "1", None

    # 3. Commodity / Futures ETFs
    if sym.endswith("U") or "期貨" in clean_type or any(
        k in clean_name for k in ("黃金", "原油", "布蘭特", "白銀", "黃豆", "期元大", "期街口")
    ):
        if any(k in clean_name for k in ("美元", "日圓")):
            return "OTHER", "1", None
        return "COMMODITY", "1", None

    # 4. Thematic / Sector vs Broad Equity
    # Sector-specific keywords take precedence when the ETF targets an industry/theme
    # (note: exclude broad multi-sector ESG/dividend ETFs like 00878/0056/00919/00713)
    if any(k.upper() in combined.upper() for k in _THEMATIC_KEYWORDS) and not (
        "高股息" in clean_name or "永續" in clean_name or "台灣50" in clean_name or "臺灣50" in clean_name
    ):
        return "THEMATIC_SECTOR", "1", None

    if any(k.upper() in combined.upper() for k in _BROAD_EQUITY_KEYWORDS) or "國內成分證券" in clean_type:
        # Check if domestic active ETF with thematic naming (e.g. 主動科技 -> already handled above)
        if re.search(r"(半導體|科技|金融|航運|生技|AI|綠能|電動車|中小)", clean_name):
            return "THEMATIC_SECTOR", "1", None
        return "BROAD_EQUITY", "1", None

    return "OTHER", "1", None
