import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import accumulation_radar as radar


class IndicatorTests(unittest.TestCase):
    def test_safe_float_rejects_non_finite_values(self):
        self.assertEqual(radar.safe_float("nan"), 0.0)
        self.assertEqual(radar.safe_float("inf"), 0.0)

    def test_oi_quantity_delta_ignores_price_inflation(self):
        history = []
        for index in range(25):
            history.append({
                "timestamp": str((index + 1) * 3_600_000),
                "sumOpenInterest": str(100 + index),
                "sumOpenInterestValue": str(100 + index * 5),
                "CMCCirculatingSupply": "1000",
            })

        metrics = radar.compute_oi_metrics(history, current_price=2.0)

        self.assertAlmostEqual(metrics["d24h_qty"], 24.0)
        self.assertGreater(metrics["d24h_value"], 100.0)

    def test_price_changes_use_synchronous_hourly_anchors(self):
        rows = []
        for index in range(25):
            close = 100 + index
            rows.append([
                index, close - 0.5, close + 1, close - 1, close,
                0, (index + 1) * 3_600_000 - 1, 0,
            ])

        changes = radar.price_changes_from_klines(rows, current_price=125)

        self.assertAlmostEqual(changes["d1h"], (125 / 123 - 1) * 100)
        self.assertAlmostEqual(changes["d6h"], (125 / 118 - 1) * 100)
        self.assertAlmostEqual(changes["d24h"], 25.0)

    def test_oi_regime_requires_positive_oi_for_accumulation(self):
        dark = radar.classify_oi_regime(4.0, 1.0)
        unwind = radar.classify_oi_regime(-8.0, 5.0)
        short_build = radar.classify_oi_regime(5.0, -4.0)

        self.assertEqual(dark["code"], "dark_flow")
        self.assertEqual(unwind["code"], "short_squeeze")
        self.assertFalse(unwind["scoreable"])
        self.assertEqual(short_build["code"], "short_build")

    def test_funding_trend_distinguishes_crossing_from_recovery(self):
        crossed, _ = radar.funding_trend(-0.02, 0.01)
        accelerating, _ = radar.funding_trend(-0.08, -0.03)
        recovering, _ = radar.funding_trend(-0.02, -0.06)

        self.assertEqual(crossed, "转负")
        self.assertEqual(accelerating, "加速")
        self.assertEqual(recovering, "回升")

    def test_funding_annualization_handles_non_eight_hour_contracts(self):
        eight_hour = radar.annualized_funding_pct(-0.01, 8)
        one_hour = radar.annualized_funding_pct(-0.01, 1)
        normalized = radar.normalized_funding_pct(-0.01, 1)

        self.assertAlmostEqual(one_hour, eight_hour * 8)
        self.assertAlmostEqual(normalized, -0.08)

    def test_positive_oi_score_rejects_oi_decline(self):
        self.assertEqual(radar.score_positive_oi(-10, 25), 0)
        self.assertGreater(radar.score_positive_oi(10, 25), 20)
        self.assertEqual(
            radar.score_oi_accumulation(10, "short_build", 25), 0
        )
        self.assertGreater(
            radar.score_oi_accumulation(10, "dark_flow", 25), 20
        )


class TradabilityTests(unittest.TestCase):
    def test_tradability_rejects_low_volume_and_wide_spread(self):
        common = {
            "price": 1.0,
            "vol": 5_000_000,
            "risk_flags": [],
            "market_cap": 50_000_000,
            "dilution_ratio": 1.0,
            "listing_days": 100,
            "pool_age_days": 1,
            "in_pool": True,
        }
        coin_data = {
            "GOODUSDT": {**common, "risk_flags": []},
            "WIDEUSDT": {**common, "vol": 4_000_000, "risk_flags": []},
            "THINUSDT": {**common, "vol": 1_000_000, "risk_flags": []},
        }
        books = {
            "GOODUSDT": {"spread_bps": 10},
            "WIDEUSDT": {"spread_bps": 100},
            "THINUSDT": {"spread_bps": 10},
        }

        result = radar.apply_tradability(coin_data, books)

        self.assertTrue(result["GOODUSDT"]["tradeable"])
        self.assertFalse(result["WIDEUSDT"]["tradeable"])
        self.assertIn("点差过宽", result["WIDEUSDT"]["risk_flags"])
        self.assertFalse(result["THINUSDT"]["tradeable"])
        self.assertIn("24h成交额不足", result["THINUSDT"]["risk_flags"])


class StrategyTests(unittest.TestCase):
    def _item(self, **overrides):
        item = {
            "coin": "TEST",
            "sym": "TESTUSDT",
            "price": 1.0,
            "px_chg": 5.0,
            "px_chg_6h": 1.0,
            "vol": 10_000_000,
            "fr_pct": -0.05,
            "fr_8h_pct": -0.05,
            "funding_interval_hours": 8,
            "annual_funding_pct": -54.75,
            "market_cap": 50_000_000,
            "dilution_ratio": 1.0,
            "sw_days": 75,
            "pool_fresh": True,
            "in_pool": True,
            "tradeable": True,
            "oi_d6h": 8.0,
            "has_oi": True,
            "oi_regime": {
                "code": "dark_flow", "label": "暗流吸筹", "scoreable": True,
            },
            "oi_usd": 5_000_000,
            "oi_value_d6h": 8.0,
            "fdv": 50_000_000,
            "spread_bps": 10.0,
            "risk_flags": [],
            "pool_status": "收筹中",
        }
        item.update(overrides)
        return item

    def test_recovering_funding_is_not_chased_and_negative_oi_gets_zero(self):
        item = self._item(oi_d6h=-8, oi_regime={
            "code": "deleveraging", "label": "去杠杆下跌", "scoreable": False,
        })
        history = [
            {"fundingTime": "2", "fundingRate": "-0.0006"},
            {"fundingTime": "3", "fundingRate": "-0.0003"},
        ]

        with patch.object(radar, "api_get", return_value=history):
            chase, combined, _ = radar.build_strategies({
                "TESTUSDT": item,
            })

        self.assertEqual(chase, [])
        self.assertEqual(combined[0]["o_sc"], 0.0)

    def test_build_coin_data_normalizes_funding_and_keeps_unknown_mcap_at_zero(self):
        pool = {
            "TESTUSDT": {
                "pool_score": 50,
                "sideways_days": 60,
                "status": "收筹中",
                "age_days": 1,
            }
        }
        oi = {
            "TESTUSDT": {
                "oi_qty": 1000,
                "oi_usd": 2_000_000,
                "circ_supply": 0,
                "d1h_qty": 1,
                "d6h_qty": 4,
                "d24h_qty": 8,
                "d6h_value": 7,
                "d1h": 1,
                "d6h": 2,
                "d24h": 3,
                "oi_regime": {
                    "code": "dark_flow", "label": "暗流吸筹", "scoreable": True,
                },
            }
        }
        ticker = {
            "TESTUSDT": {"price": 2.0, "vol": 5_000_000, "px_chg": 3.0}
        }
        heat = {
            "heat_map": {},
            "trending": set(),
            "volume_surge": set(),
        }

        data = radar.build_coin_data(
            pool,
            oi,
            ticker,
            {"TESTUSDT": -0.01},
            {"TESTUSDT": 1},
            {},
            heat,
        )
        item = data["TESTUSDT"]

        self.assertAlmostEqual(item["fr_pct"], -1.0)
        self.assertAlmostEqual(item["fr_8h_pct"], -8.0)
        self.assertAlmostEqual(item["annual_funding_pct"], -8760.0)
        self.assertEqual(item["market_cap"], 0)
        self.assertTrue(item["has_oi"])


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_db_path = radar.DB_PATH
        radar.DB_PATH = Path(self.temp_dir.name) / "test.db"

    def tearDown(self):
        radar.DB_PATH = self.old_db_path
        self.temp_dir.cleanup()

    def _result(self, symbol):
        return {
            "symbol": symbol,
            "coin": symbol.replace("USDT", ""),
            "sideways_days": 60,
            "range_pct": 20,
            "avg_vol": 1_000_000,
            "low_price": 0.9,
            "high_price": 1.1,
            "current_price": 1.0,
            "score": 50,
            "status": "收筹中",
        }

    def test_save_watchlist_replaces_removed_symbols(self):
        conn = radar.init_db()
        try:
            radar.save_watchlist(conn, [self._result("OLDUSDT")])
            radar.save_watchlist(conn, [self._result("NEWUSDT")])

            active = conn.execute(
                "SELECT symbol FROM watchlist WHERE status != 'removed'"
            ).fetchall()
            removed = conn.execute(
                "SELECT status FROM watchlist WHERE symbol = 'OLDUSDT'"
            ).fetchone()

            self.assertEqual(active, [("NEWUSDT",)])
            self.assertEqual(removed[0], "removed")
        finally:
            conn.close()

    def test_signal_tables_are_created(self):
        conn = radar.init_db()
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }

        self.assertIn("signal_snapshots", tables)
        self.assertIn("signal_outcomes", tables)
        conn.close()

    def test_signal_snapshot_persists_strategy_metrics(self):
        conn = radar.init_db()
        item = {
            "sym": "TESTUSDT",
            "price": 1.0,
            "px_chg": 5.0,
            "px_chg_6h": 2.0,
            "fr_pct": -0.05,
            "annual_funding_pct": -54.75,
            "oi_usd": 5_000_000,
            "oi_d6h": 8.0,
            "oi_value_d6h": 10.0,
            "market_cap": 50_000_000,
            "fdv": 80_000_000,
            "vol": 10_000_000,
            "spread_bps": 10.0,
            "total": 70.0,
            "oi_regime": {"code": "dark_flow"},
            "risk_flags": [],
            "pool_status": "收筹中",
        }
        try:
            radar.record_signal_snapshots(conn, [], [item], [])
            row = conn.execute(
                """SELECT strategy, symbol, score, oi_qty_delta_6h
                   FROM signal_snapshots"""
            ).fetchone()
            self.assertEqual(row, ("combined", "TESTUSDT", 70.0, 8.0))
        finally:
            conn.close()

    def test_strategy_report_renders_all_sections(self):
        conn = radar.init_db()
        item = {
            "coin": "TEST",
            "sym": "TESTUSDT",
            "price": 1.0,
            "px_chg": 5.0,
            "px_chg_6h": 2.0,
            "vol": 10_000_000,
            "fr_pct": -0.05,
            "fr_8h_pct": -0.05,
            "fr_trend": "加速",
            "annual_funding_pct": -54.75,
            "market_cap": 50_000_000,
            "sw_days": 75,
            "oi_d6h": 8.0,
            "oi_regime": {"code": "dark_flow"},
            "heat": 0,
            "in_cg": False,
            "vol_surge": False,
            "in_pool": True,
            "tradeable": True,
            "spread_bps": 10.0,
            "f_sc": 20,
            "m_sc": 20,
            "s_sc": 18,
            "o_sc": 15,
            "total": 73,
            "risk_flags": [],
            "pool_status": "收筹中",
        }
        try:
            report, _ = radar.build_strategy_report(
                conn,
                {"TESTUSDT": item},
                [item],
                [item],
                [item],
                {},
            )
        finally:
            conn.close()

        self.assertIn("追多", report)
        self.assertIn("综合", report)
        self.assertIn("埋伏", report)

    def test_oi_mode_runs_end_to_end_with_market_data_stubs(self):
        conn = radar.init_db()
        radar.save_watchlist(conn, [self._result("TESTUSDT")])
        now_ms = int(time.time() * 1000)
        context = {
            "ticker_map": {
                "TESTUSDT": {"px_chg": 5.0, "vol": 10_000_000, "price": 1.0}
            },
            "funding_map": {"TESTUSDT": -0.0005},
            "funding_intervals": {"TESTUSDT": 8},
            "book_map": {"TESTUSDT": {"spread_bps": 10.0}},
            "metadata": {
                "TEST": {
                    "market_cap": 50_000_000,
                    "fdv": 60_000_000,
                    "listing_ms": now_ms - 100 * 86_400_000,
                }
            },
            "heat": {
                "heat_map": {},
                "trending": set(),
                "volume_surge": set(),
                "dual": set(),
            },
        }
        oi_map = {
            "TESTUSDT": {
                "oi_qty": 1_000_000,
                "oi_usd": 5_000_000,
                "d1h_qty": 2.0,
                "d6h_qty": 8.0,
                "d24h_qty": 12.0,
                "d6h_value": 10.0,
                "d1h": 1.0,
                "d6h": 2.0,
                "d24h": 4.0,
                "oi_regime": {
                    "code": "dark_flow", "label": "暗流吸筹", "scoreable": True,
                },
            }
        }
        funding_history = [
            {"fundingTime": "1", "fundingRate": "-0.0003"},
            {"fundingTime": "2", "fundingRate": "-0.0005"},
        ]
        try:
            with patch.object(
                radar, "load_market_context", return_value=context
            ), patch.object(
                radar, "scan_oi_metrics", return_value=oi_map
            ), patch.object(
                radar, "api_get", return_value=funding_history
            ), patch.object(
                radar, "send_telegram"
            ) as send:
                result = radar.run_oi_mode(conn)

            snapshot_count = conn.execute(
                "SELECT COUNT(*) FROM signal_snapshots"
            ).fetchone()[0]
            self.assertTrue(result)
            self.assertGreater(snapshot_count, 0)
            send.assert_called_once()
        finally:
            conn.close()

    def test_signal_outcomes_add_24h_return_and_benchmark(self):
        conn = radar.init_db()
        now_ts = int(time.time())
        signal_ts = now_ts - 26 * 3600
        conn.execute(
            """INSERT INTO signal_snapshots
               (signal_ts, signal_time, strategy, symbol, price)
               VALUES (?, ?, ?, ?, ?)""",
            (
                signal_ts,
                "2026-01-01 00:00:00",
                "ambush",
                "TESTUSDT",
                1.0,
            ),
        )
        conn.commit()

        def kline_rows(start_ts, base_price):
            rows = []
            for index in range(28):
                open_ts = (start_ts + index * 3600) * 1000
                close = base_price + index * 0.01
                rows.append([
                    open_ts, close, close + 0.02, close - 0.02, close,
                    0, open_ts + 3_600_000 - 1, 0,
                ])
            return rows

        def fake_api(endpoint, params=None):
            start_ts = int(params["startTime"] / 1000)
            if params["symbol"] == "BTCUSDT":
                return kline_rows(start_ts, 100.0)
            return kline_rows(start_ts, 1.0)

        try:
            with patch.object(radar, "api_get", side_effect=fake_api):
                evaluated = radar.evaluate_signal_outcomes(conn, limit=10)
            outcome = conn.execute(
                """SELECT horizon_hours, return_pct, benchmark_return_pct
                   FROM signal_outcomes"""
            ).fetchone()

            self.assertEqual(evaluated, 1)
            self.assertEqual(outcome[0], 24)
            self.assertGreater(outcome[1], 0)
            self.assertGreater(outcome[2], 0)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
