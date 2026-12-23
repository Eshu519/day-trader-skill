import unittest
import json
import os
import sys
import tempfile
import types
import datetime
from contextlib import ExitStack
from unittest.mock import patch, mock_open

from _load import load

auto_loop = load("scripts", "auto_signal_loop")


class ActiveOrderGuard(unittest.TestCase):
    def test_megabull_pending_order_blocks_same_symbol(self):
        connector = type("Connector", (), {
            "resolve_token": lambda self, symbol: "123",
            "get_orders": lambda self: {"open": [{"instrumentName": "IDEA", "status": "PENDING"}],
                                        "executed": []},
            "get_positions": lambda self: [],
            "get_holdings": lambda self: [],
        })()
        with patch.object(auto_loop, "load_connector", return_value=connector):
            active, reason = auto_loop.has_in_progress_order("IDEA.NS", "megabull")
        self.assertTrue(active)
        self.assertEqual(reason, "an active broker order")

    def test_groww_open_position_blocks_same_symbol(self):
        connector = type("Connector", (), {
            "get_orders": lambda self: {"order_list": []},
            "get_positions": lambda self: {"positions": [{"trading_symbol": "IDEA", "quantity": 9999}]},
            "get_holdings": lambda self: {"holdings": []},
        })()
        with patch.object(auto_loop, "load_connector", return_value=connector):
            active, reason = auto_loop.has_in_progress_order("IDEA.NS", "groww")
        self.assertTrue(active)
        self.assertEqual(reason, "an open broker position")

    def test_refresh_signal_price_returns_and_records_broker_quote(self):
        with patch.object(auto_loop, "get_broker_ltp", return_value=12.55), \
             patch.object(auto_loop, "record_broker_ltp") as record:
            price = auto_loop.refresh_signal_price("IDEA.NS", "megabull")
        self.assertEqual(price, 12.55)
        record.assert_called_once_with("IDEA.NS", 12.55, "megabull")

    def test_broker_price_update_preserves_other_prices_and_their_age(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "prices.json")
            original = {
                "as_of": "2026-11-05T10:00:00Z",
                "prices": {"RELIANCE.NS": 1500.0},
                "detail": {"RELIANCE.NS": {"time": "2026-11-05T10:00:00Z"}},
            }
            with open(path, "w") as f:
                json.dump(original, f)

            auto_loop.record_broker_ltp("IDEA.NS", 12.55, "megabull", path)

            with open(path, "r") as f:
                updated = json.load(f)
            self.assertEqual(updated["prices"]["RELIANCE.NS"], 1500.0)
            self.assertEqual(updated["as_of"], original["as_of"])
            self.assertEqual(updated["prices"]["IDEA.NS"], 12.55)
            self.assertEqual(updated["detail"]["IDEA.NS"]["source"], "megabull")
            self.assertTrue(updated["detail"]["IDEA.NS"]["time"].endswith("Z"))

    def test_invalid_live_price_is_refused(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "prices.json")
            with self.assertRaisesRegex(ValueError, "invalid LTP"):
                auto_loop.record_broker_ltp("IDEA.NS", 0, "megabull", path)
            self.assertFalse(os.path.exists(path))

    def test_select_signal_falls_through_to_next_best(self):
        hits = [
            {"symbol": "AAA.NS", "price": 10.0, "volume": 300, "rsi": 50},
            {"symbol": "BBB.NS", "price": 20.0, "volume": 200, "rsi": 50},
            {"symbol": "CCC.NS", "price": 30.0, "volume": 100, "rsi": 50},
        ]
        active_map = {"AAA.NS": (True, "an active broker order"),
                      "BBB.NS": (False, ""),
                      "CCC.NS": (False, "")}
        with patch.object(auto_loop, "has_in_progress_order",
                          side_effect=lambda s, b: active_map[s]):
            best, skipped = auto_loop.select_signal(hits, "megabull", top_n=3)
        self.assertEqual(best["symbol"], "BBB.NS")
        self.assertEqual([s["symbol"] for s in skipped], ["AAA.NS"])

    def test_select_signal_returns_none_when_all_top3_open(self):
        hits = [
            {"symbol": "AAA.NS", "price": 10.0, "volume": 300, "rsi": 50},
            {"symbol": "BBB.NS", "price": 20.0, "volume": 200, "rsi": 50},
            {"symbol": "CCC.NS", "price": 30.0, "volume": 100, "rsi": 50},
            {"symbol": "DDD.NS", "price": 40.0, "volume": 50, "rsi": 50},
        ]
        with patch.object(auto_loop, "has_in_progress_order",
                          return_value=(True, "an open broker position")):
            best, skipped = auto_loop.select_signal(hits, "megabull", top_n=3)
        self.assertIsNone(best)
        self.assertEqual([s["symbol"] for s in skipped], ["AAA.NS", "BBB.NS", "CCC.NS"])

    def test_select_signal_ignores_hits_beyond_top3(self):
        hits = [
            {"symbol": "AAA.NS", "price": 10.0, "volume": 400, "rsi": 50},
            {"symbol": "BBB.NS", "price": 20.0, "volume": 300, "rsi": 50},
            {"symbol": "CCC.NS", "price": 30.0, "volume": 200, "rsi": 50},
            {"symbol": "DDD.NS", "price": 40.0, "volume": 100, "rsi": 50},
        ]
        with patch.object(auto_loop, "has_in_progress_order",
                          return_value=(True, "an active broker order")):
            best, skipped = auto_loop.select_signal(hits, "megabull", top_n=3)
        self.assertIsNone(best)
        self.assertNotIn("DDD.NS", [s["symbol"] for s in skipped])

    def test_select_signal_tries_next_on_check_failure(self):
        hits = [
            {"symbol": "AAA.NS", "price": 10.0, "volume": 300, "rsi": 50},
            {"symbol": "BBB.NS", "price": 20.0, "volume": 200, "rsi": 50},
        ]
        def fake_check(symbol, broker):
            if symbol == "AAA.NS":
                raise RuntimeError("API unavailable")
            return False, ""
        with patch.object(auto_loop, "has_in_progress_order", side_effect=fake_check), \
             patch("builtins.open", mock_open()), \
             patch("os.makedirs"):
            best, skipped = auto_loop.select_signal(hits, "megabull", top_n=3)
        self.assertEqual(best["symbol"], "BBB.NS")
        self.assertEqual(skipped[0]["symbol"], "AAA.NS")

    def test_rank_hits_orders_by_volume_with_rsi_penalty(self):
        hits = [
            {"symbol": "LOWVOL.NS", "volume": 100, "rsi": 50},
            {"symbol": "HIGHVOL.NS", "volume": 500, "rsi": 50},
            {"symbol": "EXTREME.NS", "volume": 500, "rsi": 95},
        ]
        ranked = auto_loop.rank_hits(hits)
        self.assertEqual(ranked[0]["symbol"], "HIGHVOL.NS")
        self.assertEqual(ranked[-1]["symbol"], "LOWVOL.NS")

    def test_groww_ltp_uses_quote_last_price_and_exchange_symbol(self):
        class FakeGrowwAPI:
            EXCHANGE_NSE = "NSE"
            SEGMENT_CASH = "CASH"
            PRODUCT_CNC = "CNC"
            ORDER_TYPE_LIMIT = "LIMIT"
            ORDER_TYPE_MARKET = "MARKET"
            TRANSACTION_TYPE_BUY = "BUY"
            TRANSACTION_TYPE_SELL = "SELL"
            VALIDITY_DAY = "DAY"
            PRODUCT_MIS = "MIS"
            PRODUCT_NRML = "NRML"

        sdk = types.ModuleType("growwapi")
        sdk.GrowwAPI = FakeGrowwAPI

        class FakeClient:
            def get_quote(self, **kwargs):
                self.request = kwargs
                return {"last_price": 12.55}

        fake_client = FakeClient()
        empty_credentials = {
            "GROWW_API_KEY": "",
            "GROWW_SECRET_KEY": "",
            "GROWW_API_TOKEN": "",
            "GROWW_TOTP": "",
        }
        with patch.dict(os.environ, empty_credentials), patch.dict(sys.modules, {"growwapi": sdk}):
            connector = load("trader-broker", "groww_connector")
            connector.groww = fake_client
            price = connector.get_ltp("IDEA.NS")

        self.assertEqual(price, 12.55)
        self.assertEqual(fake_client.request, {
            "exchange": "NSE", "segment": "CASH", "trading_symbol": "IDEA"
        })

    def test_different_instrument_is_not_blocked(self):
        connector = type("Connector", (), {
            "resolve_token": lambda self, symbol: "123",
            "get_orders": lambda self: {"open": [{"instrumentName": "IDEA", "status": "PENDING"}]},
            "get_positions": lambda self: [],
            "get_holdings": lambda self: [],
        })()
        with patch.object(auto_loop, "load_connector", return_value=connector):
            active, reason = auto_loop.has_in_progress_order("RELIANCE.NS", "megabull")
        self.assertFalse(active)
        self.assertEqual(reason, "")

    def test_broker_check_errors_propagate(self):
        connector = type("Connector", (), {
            "resolve_token": lambda self, symbol: "123",
            "get_orders": lambda self: (_ for _ in ()).throw(RuntimeError("API unavailable")),
        })()
        with patch.object(auto_loop, "load_connector", return_value=connector):
            with self.assertRaisesRegex(RuntimeError, "API unavailable"):
                auto_loop.has_in_progress_order("IDEA.NS", "megabull")

    def test_megabull_matches_positions_by_instrument_token(self):
        connector = type("Connector", (), {
            "resolve_token": lambda self, symbol: "123",
            "get_orders": lambda self: {"open": [], "executed": []},
            "get_positions": lambda self: [{"instrumentToken": "123", "qty": 9999}],
            "get_holdings": lambda self: [],
        })()
        with patch.object(auto_loop, "load_connector", return_value=connector):
            active, reason = auto_loop.has_in_progress_order("IDEA.NS", "megabull")
        self.assertTrue(active)
        self.assertEqual(reason, "an open broker position")


class ISTGateTests(unittest.TestCase):
    """Tests for IST market-hours and entry-window gating."""

    def _ist(self, hour, minute):
        """Build a naive IST datetime (2026-12-14 is a Monday, non-holiday)."""
        return datetime.datetime(2026, 12, 14, hour, minute)

    def test_is_market_hours_weekday_within_range(self):
        t = self._ist(10, 0)
        with patch.object(auto_loop, "current_ist_datetime", return_value=t):
            self.assertTrue(auto_loop.is_market_hours(t))

    def test_is_market_hours_before_open(self):
        t = self._ist(9, 10)
        with patch.object(auto_loop, "current_ist_datetime", return_value=t):
            self.assertFalse(auto_loop.is_market_hours(t))

    def test_is_market_hours_after_close(self):
        t = self._ist(15, 35)
        with patch.object(auto_loop, "current_ist_datetime", return_value=t):
            self.assertFalse(auto_loop.is_market_hours(t))

    def test_is_market_hours_weekend(self):
        # 2026-12-12 is a Saturday
        t = datetime.datetime(2026, 12, 12, 10, 0)
        with patch.object(auto_loop, "current_ist_datetime", return_value=t):
            self.assertFalse(auto_loop.is_market_hours(t))

    def test_is_market_hours_nse_holiday(self):
        # 2026-10-02 is Gandhi Jayanti (NSE holiday, a Friday)
        t = datetime.datetime(2026, 10, 2, 10, 0)
        with patch.object(auto_loop, "current_ist_datetime", return_value=t), \
             patch.object(auto_loop, "NSE_HOLIDAYS", {"2026-10-02": "Mahatma Gandhi Jayanti"}):
            self.assertFalse(auto_loop.is_market_hours(t))

    def test_is_entry_window_within_range(self):
        t = self._ist(10, 0)
        with patch.object(auto_loop, "current_ist_datetime", return_value=t):
            self.assertTrue(auto_loop.is_entry_window_open(t))

    def test_is_entry_window_before_0935(self):
        t = self._ist(9, 30)
        with patch.object(auto_loop, "current_ist_datetime", return_value=t):
            self.assertFalse(auto_loop.is_entry_window_open(t))

    def test_is_entry_window_after_1430(self):
        t = self._ist(14, 35)
        with patch.object(auto_loop, "current_ist_datetime", return_value=t):
            self.assertFalse(auto_loop.is_entry_window_open(t))


class SchemaExtractionTests(unittest.TestCase):
    """Tests for stop_price / target_price schema extraction in place_order()."""

    def _make_order(self, **overrides):
        base = {
            "symbol": "WIPRO.NS",
            "qty": "3",
            "side": "buy",
            "type": "market",
            "stop_loss_stop_price": "201.37",
            "take_profit_limit_price": "205.43",
        }
        base.update(overrides)
        return base

    def _groww_connector(self, groww_side_effect=None):
        if groww_side_effect is None:
            groww_side_effect = lambda self, ticket_json, stop_price, target_price, delay_seconds=10: {
                "entry": {"groww_order_id": "ORD1"},
                "stop_loss": {"groww_order_id": "ORD2"},
                "take_profit": {"groww_order_id": "ORD3"},
            }
        gw = type("Groww", (), {
            "place_order_with_stops": lambda self, ticket_json, stop_price, target_price, delay_seconds=10: groww_side_effect(self, ticket_json, stop_price, target_price, delay_seconds)
        })()
        return gw

    def test_place_order_uses_stop_loss_stop_price_and_take_profit_limit_price(self):
        order = self._make_order()
        gw = self._groww_connector()
        with patch.object(auto_loop, "current_broker", return_value="groww"), \
             patch.object(auto_loop, "load_connector", return_value=gw), \
             patch("builtins.open", mock_open(read_data=json.dumps({"orders": [order]}))):
            ok, msg, meta = auto_loop.place_order()
        self.assertTrue(ok)
        self.assertEqual(meta["stop_price"], 201.37)
        self.assertEqual(meta["target_price"], 205.43)
        self.assertEqual(meta["ticket"]["product"], "MIS")
        self.assertIn("ticket", meta)
        self.assertIn("raw_result", meta)

    def test_place_order_falls_back_to_plan_stop_and_target(self):
        order = self._make_order(stop_loss_stop_price=None, take_profit_limit_price=None,
                                 plan={"stop": 201.37, "target": 205.43})
        gw = self._groww_connector()
        with patch.object(auto_loop, "current_broker", return_value="groww"), \
             patch.object(auto_loop, "load_connector", return_value=gw), \
             patch("builtins.open", mock_open(read_data=json.dumps({"orders": [order]}))):
            ok, msg, meta = auto_loop.place_order()
        self.assertTrue(ok)
        self.assertEqual(meta["stop_price"], 201.37)
        self.assertEqual(meta["target_price"], 205.43)

    def test_place_order_aborts_when_stop_price_missing_or_zero(self):
        order = self._make_order(stop_loss_stop_price=0, take_profit_limit_price=205.43)
        gw = self._groww_connector()
        with patch.object(auto_loop, "current_broker", return_value="groww"), \
             patch.object(auto_loop, "load_connector", return_value=gw), \
             patch("builtins.open", mock_open(read_data=json.dumps({"orders": [order]}))):
            ok, msg, meta = auto_loop.place_order()
        self.assertFalse(ok)
        self.assertIn("stop_price", msg.lower())
        self.assertEqual(meta, {})

    def test_place_order_aborts_when_target_price_missing_or_zero(self):
        order = self._make_order(stop_loss_stop_price=201.37, take_profit_limit_price=0)
        gw = self._groww_connector()
        with patch.object(auto_loop, "current_broker", return_value="groww"), \
             patch.object(auto_loop, "load_connector", return_value=gw), \
             patch("builtins.open", mock_open(read_data=json.dumps({"orders": [order]}))):
            ok, msg, meta = auto_loop.place_order()
        self.assertFalse(ok)
        self.assertIn("target_price", msg.lower())
        self.assertEqual(meta, {})

    def test_place_order_returns_execution_meta(self):
        order = self._make_order()
        gw = self._groww_connector()
        with patch.object(auto_loop, "current_broker", return_value="groww"), \
             patch.object(auto_loop, "load_connector", return_value=gw), \
             patch("builtins.open", mock_open(read_data=json.dumps({"orders": [order]}))):
            ok, msg, meta = auto_loop.place_order()
        self.assertTrue(ok)
        self.assertIsInstance(meta, dict)
        self.assertIn("ticket", meta)
        self.assertIn("stop_price", meta)
        self.assertIn("target_price", meta)
        self.assertIn("raw_result", meta)


class SameDayCooldownTests(unittest.TestCase):
    """Tests for same-day symbol cooldown and daily trade cap."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.path = os.path.join(self.tmpdir.name, "traded_today.json")

    def _write_traded(self, date, symbols):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w") as f:
            json.dump({date: symbols}, f)

    def test_is_symbol_traded_today_blocks_reentry(self):
        today = "2026-12-14"
        self._write_traded(today, ["WIPRO", "RELIANCE"])
        with patch.object(auto_loop, "TRADED_TODAY_PATH", self.path), \
             patch.object(auto_loop, "ist_date_str", return_value=today):
            self.assertTrue(auto_loop.is_symbol_traded_today("WIPRO.NS"))
            self.assertFalse(auto_loop.is_symbol_traded_today("TCS.NS"))

    def test_record_traded_today_persists_symbol(self):
        today = "2026-12-14"
        self._write_traded(today, ["WIPRO"])
        with patch.object(auto_loop, "TRADED_TODAY_PATH", self.path), \
             patch.object(auto_loop, "ist_date_str", return_value=today):
            auto_loop.record_traded_today("TCS.NS")
            self.assertTrue(auto_loop.is_symbol_traded_today("TCS.NS"))
            self.assertTrue(auto_loop.is_symbol_traded_today("WIPRO.NS"))

    def test_daily_cap_blocks_after_max_entries(self):
        today = "2026-12-14"
        self._write_traded(today, ["A", "B", "C"])
        with patch.object(auto_loop, "TRADED_TODAY_PATH", self.path), \
             patch.object(auto_loop, "ist_date_str", return_value=today):
            traded = auto_loop.load_traded_today()
            self.assertEqual(len(traded), auto_loop._max_daily_entries())
            self.assertTrue(len(traded) >= auto_loop._max_daily_entries())


class MISProductTests(unittest.TestCase):
    """Tests that Groww intraday trades use MIS product."""

    def test_fetch_balance_reads_mis_balance_available_with_cnc_fallback(self):
        # mis_balance_available present
        gw = type("Groww", (), {
            "get_available_margin": lambda self: {
                "equity_margin_details": {"mis_balance_available": 1234.5, "cnc_balance_available": 100.0}
            }
        })()
        with patch.object(auto_loop, "current_broker", return_value="groww"), \
             patch.object(auto_loop, "load_connector", return_value=gw):
            ok, cash = auto_loop.fetch_balance()
        self.assertTrue(ok)
        self.assertEqual(cash, 1234.5)

    def test_fetch_balance_falls_back_to_cnc_balance_available(self):
        gw = type("Groww", (), {
            "get_available_margin": lambda self: {
                "equity_margin_details": {"cnc_balance_available": 500.0}
            }
        })()
        with patch.object(auto_loop, "current_broker", return_value="groww"), \
             patch.object(auto_loop, "load_connector", return_value=gw):
            ok, cash = auto_loop.fetch_balance()
        self.assertTrue(ok)
        self.assertEqual(cash, 500.0)

    def test_place_order_ticket_uses_mis_product(self):
        order = {
            "symbol": "WIPRO.NS",
            "qty": "3",
            "side": "buy",
            "type": "market",
            "stop_loss_stop_price": "201.37",
            "take_profit_limit_price": "205.43",
        }
        with patch.object(auto_loop, "current_broker", return_value="groww"), \
             patch.object(auto_loop, "load_connector") as load_connector, \
             patch.object(auto_loop, "open", mock_open(read_data=json.dumps({"orders": [order]}))), \
             patch.object(auto_loop.os.path, "exists", return_value=True):
            captured = {}
            gw = type("Groww", (), {
                "place_order_with_stops": lambda self, ticket_json, stop_price, target_price, delay_seconds=10: (
                    captured.update(ticket=ticket_json) or {"entry": {"groww_order_id": "ORD1"}}
                )
            })()
            load_connector.return_value = gw
            ok, out, meta = auto_loop.place_order()
        self.assertTrue(ok)
        self.assertEqual(captured["ticket"]["product"], "MIS")


class PriceDriftTests(unittest.TestCase):
    """Tests for the anti-chase price-drift guard."""

    def test_price_drift_above_1_5_percent(self):
        from _load import load
        auto_loop = load("scripts", "auto_signal_loop")
        signal_price = 100.0
        ltp = 102.0  # +2% > +1.5%
        drift_pct = (ltp / signal_price - 1) * 100.0
        self.assertGreater(drift_pct, auto_loop.PRICE_DRIFT_MAX_UP)

    def test_price_drift_below_minus_0_75_percent(self):
        from _load import load
        auto_loop = load("scripts", "auto_signal_loop")
        signal_price = 100.0
        ltp = 99.0  # -1% < -0.75%
        drift_pct = (ltp / signal_price - 1) * 100.0
        self.assertLess(drift_pct, auto_loop.PRICE_DRIFT_MAX_DOWN)

    def test_price_drift_within_band(self):
        from _load import load
        auto_loop = load("scripts", "auto_signal_loop")
        signal_price = 100.0
        ltp = 101.0  # +1% within +1.5%
        drift_pct = (ltp / signal_price - 1) * 100.0
        self.assertLessEqual(drift_pct, auto_loop.PRICE_DRIFT_MAX_UP)
        self.assertGreaterEqual(drift_pct, auto_loop.PRICE_DRIFT_MAX_DOWN)


class NewsGateTests(unittest.TestCase):
    """Tests for the news catalyst gate."""

    def test_check_news_blocks_high_risk_tags(self):
        from _load import load
        auto_loop = load("scripts", "auto_signal_loop")
        news_json = json.dumps({"items": [{"tags": ["earnings"], "title": "Q2 results"}], "notes": []})
        with patch.object(auto_loop, "run", return_value=type("R", (), {"stdout": news_json, "returncode": 0})()):
            out, ok, blocked = auto_loop.check_news("X.NS")
        self.assertTrue(blocked)

    def test_check_news_allows_safe_tags(self):
        from _load import load
        auto_loop = load("scripts", "auto_signal_loop")
        news_json = json.dumps({"items": [{"tags": ["deal", "analyst"], "title": "Merger talks"}], "notes": []})
        with patch.object(auto_loop, "run", return_value=type("R", (), {"stdout": news_json, "returncode": 0})()):
            out, ok, blocked = auto_loop.check_news("X.NS")
        self.assertFalse(blocked)


class MegabullOrderFlowTests(unittest.TestCase):
    def test_successful_megabull_order_records_trade_and_fill_details(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        original_cwd = os.getcwd()
        os.chdir(temp_dir.name)
        self.addCleanup(os.chdir, original_cwd)
        os.makedirs("trader")

        order = {
            "symbol": "HDFCBANK.NS",
            "qty": "389",
            "side": "buy",
            "type": "market",
            "stop_loss_stop_price": "873.92",
            "take_profit_limit_price": "891.58",
        }
        with open("trader/orders.json", "w") as f:
            json.dump({"orders": [order]}, f)
        with open("trader/plan.json", "w") as f:
            json.dump({"symbol": "HDFCBANK.NS"}, f)

        connector = type("MegaBull", (), {
            "place_order": lambda self, ticket, product="MIS": {
                "id": 929298,
                "instrumentName": "HDFCBANK",
                "qty": 389,
                "price": 882.65,
                "status": "COMPLETE",
            }
        })()
        hit = {"symbol": "HDFCBANK.NS", "price": 875.0, "rsi": 67, "setups": ["breakout_20d"]}
        with ExitStack() as patches:
            patches.enter_context(patch.object(auto_loop, "SKILL_DIR", temp_dir.name))
            patches.enter_context(patch.object(
                auto_loop, "current_ist_datetime", return_value=datetime.datetime(2026, 12, 15, 9, 46)))
            for name, value in (
                ("is_market_hours", True),
                ("scan_universe", [hit]),
                ("current_broker", "megabull"),
                ("rank_hits", [hit]),
                ("select_signal", (hit, [])),
                ("check_news", ("Nothing new.", True, False)),
                ("refresh_signal_price", 882.75),
                ("create_plan", (True, "Exit plan")),
                ("add_alerts", (True, "Alerts added")),
                ("fetch_balance", (True, 458914.0)),
                ("run_budget", (True, "Budget sized")),
                ("run_risk", (True, "Risk passed")),
                ("is_entry_window_open", True),
                ("is_symbol_traded_today", False),
                ("load_traded_today", []),
                ("run_entry_check", (True, "triggered", "triggered")),
                ("load_connector", connector),
                ("record_broker_result", (True, "")),
            ):
                patches.enter_context(patch.object(
                    auto_loop, name, return_value=value))
            record_traded_today = patches.enter_context(
                patch.object(auto_loop, "record_traded_today"))
            patches.enter_context(
                patch.object(auto_loop.time, "sleep", side_effect=KeyboardInterrupt))
            with self.assertRaises(KeyboardInterrupt):
                auto_loop.main()

        record_traded_today.assert_called_once_with("HDFCBANK.NS")
        with open("trader/plan.json", "r") as f:
            plan = json.load(f)
        self.assertEqual(plan["orders"][0]["symbol"], "HDFCBANK.NS")
        self.assertEqual(plan["orders"][0]["qty"], 389)
        self.assertEqual(plan["orders"][0]["price"], 882.65)
        self.assertEqual(plan["orders"][0]["order_id"], 929298)
        self.assertEqual(plan["orders"][1]["price"], 873.92)
        self.assertEqual(plan["orders"][2]["price"], 891.58)


class CreatePlanTests(unittest.TestCase):
    """Tests for create_plan(): ATR stop, 2R target, flat-by 15:10 IST."""

    def test_create_plan_uses_atr_stop_and_2r_target(self):
        captured = {}
        def fake_run(cmd):
            captured["cmd"] = cmd
            return type("R", (), {"returncode": 0, "stdout": "plan written"})()
        with patch.object(auto_loop, "run", side_effect=fake_run):
            ok, out = auto_loop.create_plan("RELIANCE.NS", 2500.0)
        self.assertTrue(ok)
        self.assertIn("--stop atr:1.5", captured["cmd"])
        self.assertIn("--target 2R", captured["cmd"])
        self.assertIn("--flat-by 15:10", captured["cmd"])
        self.assertIn("--from trader/entry.json", captured["cmd"])
        self.assertIn("--entry 2500.0", captured["cmd"])
        self.assertIn("--write trader/plan.json", captured["cmd"])

    def test_create_plan_falls_back_to_pct_stop(self):
        calls = []
        def fake_run(cmd):
            calls.append(cmd)
            r = type("R", (), {"returncode": 0 if len(calls) == 2 else 1,
                               "stdout": "plan written"})()
            return r
        with patch.object(auto_loop, "run", side_effect=fake_run):
            ok, out = auto_loop.create_plan("RELIANCE.NS", 2500.0)
        self.assertTrue(ok)
        self.assertEqual(len(calls), 2)
        self.assertIn("--stop atr:1.5", calls[0])
        self.assertIn("--entry 2500.0", calls[0])
        self.assertIn("--stop pct:1.5", calls[1])
        self.assertIn("--entry 2500.0", calls[1])


class ManageOpenPositionsTests(unittest.TestCase):
    """Tests for manage_open_positions(): breakeven trailing at 1.0R."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.cwd = os.getcwd()
        os.chdir(self.tmpdir.name)
        os.makedirs("trader")
        self.skill_dir_patch = patch.object(auto_loop, "SKILL_DIR", self.tmpdir.name)
        self.skill_dir_patch.start()

    def tearDown(self):
        self.skill_dir_patch.stop()
        os.chdir(self.cwd)

    def _plan(self, entry=100.0, risk=2.0, stop_id="SL1", qty=10):
        return {"symbol": "RELIANCE.NS", "entry": entry, "risk_per_share": risk,
                "orders": [
                    {"type": "ENTRY", "qty": qty, "order_id": "E1"},
                    {"type": "STOP_LOSS", "qty": qty, "order_id": stop_id},
                    {"type": "TAKE_PROFIT", "qty": qty, "order_id": "TP1"},
                ]}

    def test_trails_stop_to_breakeven_plus_0_15_percent_at_1r(self):
        plan = self._plan(entry=100.0, risk=2.0)
        with open("trader/plan.json", "w") as f:
            json.dump(plan, f)

        class FakeGroww:
            def __init__(self):
                self.modified = None
            def modify_order(self, order_id, qty, order_type, price=None, trigger_price=None, segment="CASH"):
                self.modified = (order_id, qty, order_type, price, trigger_price)
                return {}

        connector = FakeGroww()
        with patch.object(auto_loop, "current_ist_datetime",
                          return_value=datetime.datetime(2026, 12, 14, 10, 0)), \
             patch.object(auto_loop, "has_in_progress_order", return_value=(True, "open")), \
             patch.object(auto_loop, "get_broker_ltp", return_value=102.0), \
             patch.object(auto_loop, "load_connector", return_value=connector):
            auto_loop.manage_open_positions("groww")
        self.assertIsNotNone(connector.modified)
        self.assertEqual(connector.modified[0], "SL1")
        self.assertEqual(connector.modified[2], "LIMIT")
        self.assertAlmostEqual(connector.modified[3], 100.0 * 1.0015, places=4)  # breakeven + 0.15%
        self.assertAlmostEqual(connector.modified[4], 100.0 * 1.0015, places=4)

    def test_no_trail_before_1r(self):
        plan = self._plan(entry=100.0, risk=2.0)
        with open("trader/plan.json", "w") as f:
            json.dump(plan, f)
        connector = type("Groww", (), {"modify_order": lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not modify"))})()
        with patch.object(auto_loop, "current_ist_datetime",
                          return_value=datetime.datetime(2026, 12, 14, 10, 0)), \
             patch.object(auto_loop, "has_in_progress_order", return_value=(True, "open")), \
             patch.object(auto_loop, "get_broker_ltp", return_value=101.9), \
             patch.object(auto_loop, "load_connector", return_value=connector):
            auto_loop.manage_open_positions("groww")

    def test_no_position_means_no_trail(self):
        connector = type("Groww", (), {"modify_order": lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not modify"))})()
        with patch.object(auto_loop, "current_ist_datetime",
                          return_value=datetime.datetime(2026, 12, 14, 10, 0)), \
             patch.object(auto_loop, "has_in_progress_order", return_value=(False, "")), \
             patch.object(auto_loop, "load_connector", return_value=connector):
            auto_loop.manage_open_positions("groww")

    def test_flattens_on_take_profit_hit(self):
        plan = {"symbol": "RELIANCE.NS", "entry": 100.0, "risk_per_share": 2.0, "target": 105.0,
                "orders": [
                    {"type": "ENTRY", "qty": 10, "order_id": "E1"},
                    {"type": "STOP_LOSS", "qty": 10, "order_id": "SL1", "price": 98.0},
                    {"type": "TAKE_PROFIT", "qty": 10, "order_id": "TP1", "price": 105.0},
                ]}
        with open("trader/plan.json", "w") as f:
            json.dump(plan, f)

        flattened = []

        class FakeGroww:
            def flatten_position(self, sym, qty):
                flattened.append((sym, qty))

        connector = FakeGroww()
        with patch.object(auto_loop, "current_ist_datetime",
                          return_value=datetime.datetime(2026, 12, 14, 10, 0)), \
             patch.object(auto_loop, "has_in_progress_order", return_value=(True, "open")), \
             patch.object(auto_loop, "get_broker_ltp", return_value=105.0), \
             patch.object(auto_loop, "load_connector", return_value=connector):
            auto_loop.manage_open_positions("groww")
        self.assertEqual(flattened, [("RELIANCE", 10)])

    def test_no_flatten_before_take_profit(self):
        plan = {"symbol": "RELIANCE.NS", "entry": 100.0, "risk_per_share": 2.0, "target": 105.0,
                "orders": [
                    {"type": "ENTRY", "qty": 10, "order_id": "E1"},
                    {"type": "STOP_LOSS", "qty": 10, "order_id": "SL1", "price": 98.0},
                    {"type": "TAKE_PROFIT", "qty": 10, "order_id": "TP1", "price": 105.0},
                ]}
        with open("trader/plan.json", "w") as f:
            json.dump(plan, f)

        flattened = []

        class FakeGroww:
            def flatten_position(self, sym, qty):
                flattened.append((sym, qty))

        connector = FakeGroww()
        with patch.object(auto_loop, "current_ist_datetime",
                          return_value=datetime.datetime(2026, 12, 14, 10, 0)), \
             patch.object(auto_loop, "has_in_progress_order", return_value=(True, "open")), \
             patch.object(auto_loop, "get_broker_ltp", return_value=104.9), \
             patch.object(auto_loop, "load_connector", return_value=connector):
            auto_loop.manage_open_positions("groww")
        self.assertEqual(flattened, [])


class SquareOffTests(unittest.TestCase):
    """Tests for 15:10 IST mandatory MIS square-off."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.cwd = os.getcwd()
        os.chdir(self.tmpdir.name)
        os.makedirs("trader")
        self.skill_dir_patch = patch.object(auto_loop, "SKILL_DIR", self.tmpdir.name)
        self.skill_dir_patch.start()

    def tearDown(self):
        self.skill_dir_patch.stop()
        os.chdir(self.cwd)

    def test_square_off_cancels_sl_tp_and_flattens_market_sell(self):
        plan = {"symbol": "RELIANCE.NS", "entry": 100.0, "risk_per_share": 2.0,
                "orders": [
                    {"type": "ENTRY", "qty": 10, "order_id": "E1"},
                    {"type": "STOP_LOSS", "qty": 10, "order_id": "SL1"},
                    {"type": "TAKE_PROFIT", "qty": 10, "order_id": "TP1"},
                ]}
        with open("trader/plan.json", "w") as f:
            json.dump(plan, f)
        cancelled = []
        flattened = []

        class FakeGroww:
            def cancel_order(self, oid):
                cancelled.append(oid)
            def flatten_position(self, sym, qty):
                flattened.append((sym, qty))

        connector = FakeGroww()
        with patch.object(auto_loop, "current_ist_datetime",
                          return_value=datetime.datetime(2026, 12, 14, 15, 10)), \
             patch.object(auto_loop, "load_connector", return_value=connector):
            auto_loop.square_off_open_positions("groww")
        self.assertIn("SL1", cancelled)
        self.assertIn("TP1", cancelled)
        self.assertEqual(flattened, [("RELIANCE", 10)])

    def test_manage_open_positions_triggers_square_off_at_1510(self):
        plan = {"symbol": "RELIANCE.NS", "entry": 100.0, "risk_per_share": 2.0,
                "orders": [
                    {"type": "ENTRY", "qty": 10, "order_id": "E1"},
                    {"type": "STOP_LOSS", "qty": 10, "order_id": "SL1"},
                    {"type": "TAKE_PROFIT", "qty": 10, "order_id": "TP1"},
                ]}
        with open("trader/plan.json", "w") as f:
            json.dump(plan, f)
        flattened = []

        class FakeGroww:
            def cancel_order(self, oid):
                pass
            def flatten_position(self, sym, qty):
                flattened.append((sym, qty))

        connector = FakeGroww()
        with patch.object(auto_loop, "current_ist_datetime",
                          return_value=datetime.datetime(2026, 12, 14, 15, 10)), \
             patch.object(auto_loop, "has_in_progress_order", return_value=(True, "open")), \
             patch.object(auto_loop, "load_connector", return_value=connector):
            auto_loop.manage_open_positions("groww")
        self.assertEqual(flattened, [("RELIANCE", 10)])

    def test_no_square_off_before_1510(self):
        plan = {"symbol": "RELIANCE.NS", "entry": 100.0, "risk_per_share": 2.0,
                "orders": [
                    {"type": "ENTRY", "qty": 10, "order_id": "E1"},
                    {"type": "STOP_LOSS", "qty": 10, "order_id": "SL1"},
                    {"type": "TAKE_PROFIT", "qty": 10, "order_id": "TP1"},
                ]}
        with open("trader/plan.json", "w") as f:
            json.dump(plan, f)

        class FakeGroww:
            def cancel_order(self, oid):
                raise AssertionError("should not cancel")
            def flatten_position(self, sym, qty):
                raise AssertionError("should not flatten")

        connector = FakeGroww()
        with patch.object(auto_loop, "current_ist_datetime",
                          return_value=datetime.datetime(2026, 12, 14, 15, 9)), \
             patch.object(auto_loop, "has_in_progress_order", return_value=(True, "open")), \
             patch.object(auto_loop, "load_connector", return_value=connector):
            auto_loop.manage_open_positions("groww")


class ScanManageTimingTests(unittest.TestCase):
    """Tests that manage runs every 60s and scan runs every 600s."""

    def test_manage_runs_every_60s_scan_every_600s(self):
        """Simulate main loop timing: manage every 60s, scan every 600s."""
        manage_call_times = []
        scan_call_times = []
        sleep_count = [0]
        fake_now = [0.0]

        def fake_time_time():
            return fake_now[0]

        def fake_time_sleep(seconds):
            fake_now[0] += seconds
            sleep_count[0] += 1
            if sleep_count[0] >= 12:  # 12 * 60s = 720s simulated
                raise StopIteration

        with patch.object(auto_loop.time, "time", fake_time_time), \
             patch.object(auto_loop.time, "sleep", fake_time_sleep), \
             patch.object(auto_loop, "is_market_hours", return_value=True), \
             patch.object(auto_loop, "current_broker", return_value="groww"), \
             patch.object(auto_loop, "manage_open_positions",
                          side_effect=lambda b: manage_call_times.append(fake_now[0])), \
             patch.object(auto_loop, "scan_universe",
                          side_effect=lambda *a, **k: (scan_call_times.append(fake_now[0]), [])[1]), \
             patch.object(auto_loop, "rank_hits", return_value=[]), \
             patch.object(auto_loop, "select_signal", return_value=(None, [])):
            try:
                auto_loop.main()
            except StopIteration:
                pass

        # Manage runs every 60s: cycles 2-12 (11 times in 720s window)
        self.assertEqual(len(manage_call_times), 11)
        # Scan runs every 600s: only at 600s (1 time in 720s window)
        self.assertEqual(len(scan_call_times), 1)
        self.assertEqual(scan_call_times[0], 600.0)


if __name__ == "__main__":
    unittest.main()
