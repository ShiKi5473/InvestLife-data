from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from src.backfill_history import parse_tpex_daily_quotes, parse_twse_mi_index
from src.common import (
    INDEX_RETURN_SYMBOL,
    is_eligible_security,
    is_etf_symbol,
    parse_price,
    parse_roc_or_iso_date,
    write_gzip_csv,
    write_gzip_json,
)
from src.etf_rules import classify_etf
from src.fetch_calendar import build_year_calendar, load_manual_holiday_overrides, parse_rwd_holiday_rows
from src.fetch_eod import (
    TPEX_DAILY_CLOSE_URL,
    TWSE_DAILY_ALL_URL,
    TWSE_MI_INDEX_URL,
    fetch_daily_eod,
)
from src.fetch_metadata import (
    MONEYDJ_HOLDINGS_URL,
    TWSE_ALL_ETF_URL,
    TWSE_COMPANY_INFO_URL,
    TWSE_ETF_BASIC_URL,
    TWSE_ETF_RANK_URL,
    TWSE_INDUSTRY_URL,
    TPEX_COMPANY_INFO_URL,
    aggregate_etf_holdings,
    build_metadata,
    compute_taiex_benchmark_weights,
    parse_moneydj_holdings_html,
)
from src.manifest import build_manifest
from src.validate import validate_bundle


class PipelineUnitTests(unittest.TestCase):
    def test_security_symbol_filter_excludes_warrants_and_etns(self) -> None:
        # Eligible stocks & ETFs
        for sym in ("2330", "1101", "0050", "006208", "00631L", "00632R", "00679B", "00400A", "00715L", "00693U", "2881A"):
            self.assertTrue(is_eligible_security(sym), f"Expected eligible: {sym}")

        # Excluded warrants, ETNs, bull/bear certs
        for sym in ("030001", "089123", "700001", "71234P", "020001", "03001C", "04001B", ""):
            self.assertFalse(is_eligible_security(sym), f"Expected excluded: {sym}")

        self.assertTrue(is_etf_symbol("0050"))
        self.assertTrue(is_etf_symbol("00679B"))
        self.assertTrue(is_etf_symbol("00400A"))
        self.assertFalse(is_etf_symbol("2330"))
        self.assertFalse(is_etf_symbol("020001"))

    def test_date_and_price_parsing(self) -> None:
        self.assertEqual(date(2026, 12, 1), parse_roc_or_iso_date("1151201"))
        self.assertEqual(date(2026, 12, 1), parse_roc_or_iso_date("115/12/01"))
        self.assertEqual(date(2026, 12, 1), parse_roc_or_iso_date("2026-12-01"))
        self.assertEqual(date(2026, 12, 1), parse_roc_or_iso_date("20261201"))
        self.assertIsNone(parse_roc_or_iso_date("--"))

        self.assertEqual("1050.5", parse_price("1,050.50"))
        self.assertEqual("96064.46", parse_price("96,064.46"))
        self.assertIsNone(parse_price("--"))
        self.assertIsNone(parse_price("0"))
        self.assertIsNone(parse_price("-3.5"))

    def test_holiday_parsing_excludes_trading_markers_and_merges_overrides(self) -> None:
        raw_rows = [
            ["2026-01-01", "中華民國開國紀念日", "依規定放假1日。"],
            ["2026-01-02", "國曆新年開始交易日", "國曆新年開始交易。"],
            ["2026-02-11", "農曆春節前最後交易日", "最後交易。"],
            ["2026-02-12", "市場無交易，僅辦理結算交割作業", ""],
        ]
        parsed = parse_rwd_holiday_rows(raw_rows, 2026)
        self.assertEqual({"2026-01-01", "2026-02-12"}, set(parsed.keys()))

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "manual_holidays.json"
            cfg.write_text(
                json.dumps({"overrides": {"2026": [{"date": "2026-07-24", "name": "凱米颱風停市"}]}}),
                encoding="utf-8",
            )
            parsed.update(load_manual_holiday_overrides(cfg, 2026))
        cal = build_year_calendar(2026, parsed)
        self.assertIn("2026-07-24", cal["holidays"])
        self.assertNotIn("2026-07-24", cal["tradingDays"])
        self.assertIn("2026-01-02", cal["tradingDays"])
        self.assertNotIn("2026-01-01", cal["tradingDays"])

    def test_etf_rule_classification_for_leveraged_inverse_and_thematic(self) -> None:
        self.assertEqual(
            ("BROAD_EQUITY", "2", "0050"),
            classify_etf("00631L", "元大台灣50正2", "槓桿／反向ETF", "臺灣50指數"),
        )
        self.assertEqual(
            ("BROAD_EQUITY", "-1", "IR0001"),
            classify_etf("00664R", "國泰臺灣加權反1", "槓桿／反向ETF", "發行量加權股價日報酬反向一倍指數"),
        )
        self.assertEqual(
            ("BROAD_EQUITY", "2", "IR0001"),
            classify_etf("00685L", "群益臺灣加權正2", "槓桿／反向ETF", "發行量加權股價日報酬正向兩倍指數"),
        )
        self.assertEqual(
            ("BOND", "2", "00679B"),
            classify_etf("00680L", "元大美債20正2", "槓桿／反向ETF", "ICE美國政府20+年期債券2倍槓桿指數"),
        )
        self.assertEqual(
            ("BOND", "1", None),
            classify_etf("00679B", "元大美債20年", "債券型ETF", "ICE美國政府20+年期債券指數"),
        )
        self.assertEqual(
            ("THEMATIC_SECTOR", "1", None),
            classify_etf("00891", "中信關鍵半導體", "國內成分證券ETF", "臺灣ESG低碳半導體指數"),
        )

    def test_moneydj_holdings_parsing_and_sector_aggregation(self) -> None:
        sample_html = """
        <table>
          <tr><td><a href="#">台積電(2330.TW)</a></td><td>60.00</td><td>1000</td></tr>
          <tr><td><a href="#">聯發科(2454.TW)</a></td><td>20.00</td><td>200</td></tr>
          <tr><td><a href="#">國泰金(2882.TW)</a></td><td>10.00</td><td>500</td></tr>
          <tr><td><a href="#">環球晶(6488.TWO)</a></td><td>8.00</td><td>100</td></tr>
        </table>
        """
        parsed = parse_moneydj_holdings_html(sample_html)
        self.assertEqual(4, len(parsed))
        sector_weights, top_holdings = aggregate_etf_holdings(
            parsed,
            {"2330": "半導體業", "2454": "半導體業", "2882": "金融保險業", "6488": "半導體業"},
        )
        self.assertIsNotNone(sector_weights)
        self.assertEqual("0.88", sector_weights["半導體業"])
        self.assertEqual("0.1", sector_weights["金融保險業"])
        self.assertEqual("2330", top_holdings[0]["symbol"])
        self.assertEqual("0.6", top_holdings[0]["weight"])

    def test_taiex_benchmark_weights_and_metadata_cache_reuse(self) -> None:
        twse_shares = {
            "2330": Decimal("100"),
            "2882": Decimal("100"),
            "0050": Decimal("9999"),  # ETF excluded from TAIEX
            "9103": Decimal("9999"),  # TDR excluded from TAIEX
        }
        eod_prices = {"2330": "10", "2882": "5", "0050": "200", "9103": "20"}
        industry_map = {"2330": "半導體業", "2882": "金融保險業"}
        sector_w, top_h = compute_taiex_benchmark_weights(twse_shares, eod_prices, industry_map)
        self.assertIsNotNone(sector_w)
        # Market cap: 2330=1000 (2/3), 2882=500 (1/3)
        self.assertEqual("0.6667", sector_w["半導體業"])
        self.assertEqual("0.3333", sector_w["金融保險業"])
        self.assertEqual(["2330", "2882"], [h["symbol"] for h in top_h])

        class StubClient:
            def __init__(self) -> None:
                self.moneydj_calls = 0

            def get_json(self, url: str, params: dict | None = None):
                if url == TWSE_INDUSTRY_URL:
                    return {"tse": [{"code": "24", "name": "半導體業"}, {"code": "17", "name": "金融保險業"}], "otc": []}
                if url == TWSE_COMPANY_INFO_URL:
                    return [
                        {"公司代號": "2330", "公司簡稱": "台積電", "產業別": "24", "已發行普通股數或TDR原股發行股數": "100"},
                        {"公司代號": "2882", "公司簡稱": "國泰金", "產業別": "17", "已發行普通股數或TDR原股發行股數": "100"},
                    ]
                if url == TPEX_COMPANY_INFO_URL:
                    return []
                if url == TWSE_ETF_BASIC_URL:
                    return [
                        {"基金代號": "0050", "基金簡稱": "元大台灣50", "基金類型": "國內成分證券ETF", "標的指數/追蹤指數名稱": "臺灣50", "是否包含國外成分股": "否"},
                        {"基金代號": "00685L", "基金簡稱": "群益臺灣加權正2", "基金類型": "槓桿/反向ETF", "標的指數/追蹤指數名稱": "發行量加權股價", "是否包含國外成分股": "否"},
                    ]
                if url in (TWSE_ALL_ETF_URL, TWSE_ETF_RANK_URL):
                    raise AssertionError("Should skip ETF rank calls when reusing cache")
                raise AssertionError(f"Unexpected JSON URL: {url}")

            def get_text(self, url: str, params: dict | None = None, encoding: str = "utf-8"):
                if url == MONEYDJ_HOLDINGS_URL:
                    self.moneydj_calls += 1
                raise AssertionError("Should not call MoneyDJ when refresh_etf_holdings=False")

        with tempfile.TemporaryDirectory() as tmp:
            prev_path = Path(tmp) / "prev_metadata.json.gz"
            out_path = Path(tmp) / "metadata.json.gz"
            write_gzip_json(
                prev_path,
                {
                    "stocks": [
                        {
                            "symbol": "0050",
                            "sectorWeights": {"半導體業": "0.60", "金融保險業": "0.40"},
                            "topHoldings": [{"symbol": "2330", "weight": "0.55"}],
                        }
                    ]
                },
            )
            stub = StubClient()
            payload = build_metadata(
                client=stub,
                symbol_directory={"2330": ("台積電", "TSE"), "2882": ("國泰金", "TSE")},
                out_path=out_path,
                eod_prices={"2330": "10", "2882": "5"},
                prev_metadata_path=prev_path,
                refresh_etf_holdings=False,
            )
            self.assertEqual(0, stub.moneydj_calls)
            by_sym = {item["symbol"]: item for item in payload["stocks"]}
            self.assertEqual("0.60", by_sym["0050"]["sectorWeights"]["半導體業"])
            self.assertEqual("IR0001", by_sym["00685L"]["proxySymbol"])
            self.assertEqual("0.6667", by_sym["IR0001"]["sectorWeights"]["半導體業"])
            self.assertEqual("2330", by_sym["IR0001"]["topHoldings"][0]["symbol"])

    def test_historical_parsers(self) -> None:
        twse_json = {
            "stat": "OK",
            "tables": [
                {
                    "title": "報酬指數(臺灣證券交易所)",
                    "fields": ["報酬指數", "收盤指數"],
                    "data": [["發行量加權股價報酬指數", "96,064.46"]],
                },
                {
                    "title": "每日收盤行情(全部)",
                    "fields": ["證券代號", "證券名稱", "收盤價"],
                    "data": [
                        ["2330", "台積電", "1,050.00"],
                        ["030001", "權證甲", "1.20"],
                        ["2317", "鴻海", "--"],
                    ],
                },
            ],
        }
        prices, ir0001 = parse_twse_mi_index(twse_json, date(2026, 12, 1))
        self.assertEqual({"2330": "1050"}, prices)
        self.assertEqual("96064.46", ir0001)

        tpex_json = {
            "stat": "ok",
            "tables": [
                {
                    "title": "上櫃股票行情",
                    "fields": ["代號", "名稱", "收盤"],
                    "data": [["6488", "環球晶", "420.50"], ["700001", "櫃權證", "0.55"]],
                }
            ],
        }
        self.assertEqual({"6488": "420.5"}, parse_tpex_daily_quotes(tpex_json))

    def test_fetch_daily_eod_falls_back_to_mi_index_when_twse_openapi_lags(self) -> None:
        test_case = self

        class StubEodClient:
            def get_json(self, url: str, params: dict | None = None):
                if url == TWSE_DAILY_ALL_URL:
                    return [{"Date": "1151202", "Code": "2330", "Name": "台積電", "ClosingPrice": "1040.00"}]
                if url == TPEX_DAILY_CLOSE_URL:
                    return [{"Date": "1151203", "SecuritiesCompanyCode": "6488", "CompanyName": "環球晶", "Close": "425.00"}]
                if url == TWSE_MI_INDEX_URL:
                    test_case.assertEqual({"date": "20261203", "type": "ALLBUT0999", "response": "json"}, params)
                    return {
                        "stat": "OK",
                        "date": "20261203",
                        "tables": [
                            {
                                "title": "報酬指數(臺灣證券交易所)",
                                "fields": ["報酬指數", "收盤指數"],
                                "data": [["發行量加權股價報酬指數", "97,227.89"]],
                            },
                            {
                                "title": "115年12月03日 每日收盤行情(全部(不含權證、牛熊證、可展延牛熊證))",
                                "fields": ["證券代號", "證券名稱", "收盤價"],
                                "data": [["2330", "台積電", "1,060.00"]],
                            },
                        ],
                    }
                raise AssertionError(f"Unexpected JSON URL: {url}")

        target_date, rows, directory = fetch_daily_eod(StubEodClient())
        self.assertEqual(date(2026, 12, 3), target_date)
        by_sym = {sym: close for _, sym, close in rows}
        self.assertEqual("1060", by_sym["2330"])
        self.assertEqual("425", by_sym["6488"])
        self.assertEqual("97227.89", by_sym[INDEX_RETURN_SYMBOL])
        self.assertEqual(("台積電", "TSE"), directory["2330"])
        self.assertEqual(("環球晶", "OTC"), directory["6488"])

    def _create_valid_bundle(self, root: Path, row_count: int = 1550) -> None:
        rows = [("2026-12-01", f"{i:04d}", "100") for i in range(1000, 1000 + row_count)]
        rows.append(("2026-12-01", INDEX_RETURN_SYMBOL, "96064.46"))
        rows.sort()
        write_gzip_csv(root / "eod" / "2026-12.csv.gz", ("date", "symbol", "close"), rows)
        stocks = [
            {
                "symbol": f"{i:04d}",
                "name": f"公司{i}",
                "exchange": "TSE",
                "market": "TW",
                "currency": "TWD",
                "assetType": "STOCK",
                "industryCode": "24",
                "industryName": "半導體業",
                "exposureMultiplier": "1",
            }
            for i in range(1000, 1000 + row_count)
        ]
        stocks[0] = {
            "symbol": "0050",
            "name": "元大台灣50",
            "exchange": "TSE",
            "market": "TW",
            "currency": "TWD",
            "assetType": "ETF",
            "industryCode": "B0",
            "industryName": "ETF",
            "etfScope": "BROAD_EQUITY",
            "exposureMultiplier": "1",
            "sectorWeights": {"半導體業": "0.70", "金融保險業": "0.30"},
        }
        write_gzip_json(root / "metadata.json.gz", {"stocks": stocks})
        build_manifest(root, generated_at="2026-12-01T15:00:00+08:00")

    def test_validate_bundle_passes_valid_and_rejects_every_violation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bundle"
            self._create_valid_bundle(root, row_count=1550)
            self.assertEqual([], validate_bundle(root))

            # Violation: < 1500 rows/day
            low_dir = Path(tmp) / "low"
            self._create_valid_bundle(low_dir, row_count=200)
            self.assertTrue(any("only 201 rows" in e for e in validate_bundle(low_dir)))

            # Violation: missing IR0001
            no_ir = Path(tmp) / "noir"
            self._create_valid_bundle(no_ir, row_count=1550)
            rows_no_ir = [("2026-12-01", f"{i:04d}", "100") for i in range(1000, 2550)]
            write_gzip_csv(no_ir / "eod" / "2026-12.csv.gz", ("date", "symbol", "close"), rows_no_ir)
            build_manifest(no_ir)
            self.assertTrue(any(INDEX_RETURN_SYMBOL in e for e in validate_bundle(no_ir)))

            # Violation: bad sectorWeights sum
            bad_w = Path(tmp) / "badw"
            self._create_valid_bundle(bad_w, row_count=1550)
            write_gzip_json(
                bad_w / "metadata.json.gz",
                {"stocks": [{"symbol": "0050", "sectorWeights": {"半導體業": "0.50"}}]},
            )
            build_manifest(bad_w)
            self.assertTrue(any("sectorWeights" in e for e in validate_bundle(bad_w)))

            # Violation: > 5% stock count drop vs prev_metadata
            prev_meta = Path(tmp) / "prev_meta.json.gz"
            write_gzip_json(prev_meta, {"stocks": [{"symbol": str(i)} for i in range(2000)]})
            errs = validate_bundle(root, prev_metadata_path=prev_meta)
            self.assertTrue(any("dropped by" in e for e in errs))

            # Violation: sha256 mismatch
            (root / "metadata.json.gz").write_bytes(b"corrupted")
            self.assertTrue(any("sha256 mismatch" in e for e in validate_bundle(root)))


if __name__ == "__main__":
    unittest.main()
