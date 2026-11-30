import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from alerts.crt_chart import build_crt_chart, render_crt_png
from alerts.message_templates import (
    _polymarket_bias, render_crt_lines, render_daily_report, render_execution_lines,
)
from alerts.telegram_bot import COMMANDS
from analysis.macro_score import compute_score
from data.crt import (
    MIXED_SOURCE, XAUS_SOURCE, _collect_one, _consecutive_1h_tail,
    _previous_h4_from_1h, crt_snapshot, drop_unclosed_bars, parse_tv_candles,
    parse_tv_scan, parse_yahoo_intraday, snapshot_from_data,
)
from data.polymarket import build_snapshot, extract_markets, parse_rate_markets, snapshot_from_data as poly_from_data
from database.models import Database


def ts(day, hour, minute=0):
    return int(datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc).timestamp())


def bar(start, open_, high, low, close):
    """原始小时 K 线：ts 为起始时刻，end_ts/time 为收线时刻。"""
    end = start + 3600
    return {
        "ts": start, "end_ts": end,
        "time": datetime.fromtimestamp(end, tz=timezone.utc).isoformat(),
        "open": open_, "high": high, "low": low, "close": close,
    }


def chart_payload(bars):
    return {"chart": {"result": [{
        "timestamp": [b["ts"] for b in bars],
        "indicators": {"quote": [{
            "open": [b["open"] for b in bars],
            "high": [b["high"] for b in bars],
            "low": [b["low"] for b in bars],
            "close": [b["close"] for b in bars],
        }]},
    }]}}


def six_bars():
    """P5 高 100 / 低 95.5；P6 扫 P5 高点 103 后收回 P5 影线内（收 100）。"""
    return [
        bar(ts(20, 2), 95, 100, 94, 99),
        bar(ts(20, 3), 99, 101, 95, 99),
        bar(ts(20, 4), 99, 100, 96, 99),
        bar(ts(20, 5), 99, 99.5, 97, 99),
        bar(ts(20, 6), 99, 100, 95.5, 99),
        bar(ts(20, 7), 99, 103, 96, 100),
    ]


def with_sixth(low, high, close, open_=99):
    rows = six_bars()[:-1]
    rows.append(bar(ts(20, 7), open_, high, low, close))
    return rows


def p6_open_outside_bars(open_=95):
    """Only P5 can reclaim: earlier bars are far above P6's close."""
    rows = [bar(ts(20, hour), 115, 120, 110, 115) for hour in range(2, 6)]
    rows.append(bar(ts(20, 6), 99, 100, 95.5, 99))
    rows.append(bar(ts(20, 7), open_, 100, 92, 97))
    return rows


def fresh_six_bars():
    """Same CRT shape as six_bars(), ending on the current UTC hour."""
    end = (int(time.time()) // 3600) * 3600
    start = end - 6 * 3600
    values = [
        (95, 100, 94, 99), (99, 101, 95, 99), (99, 100, 96, 99),
        (99, 99.5, 97, 99), (99, 100, 95.5, 99), (99, 103, 96, 100),
    ]
    return [bar(start + i * 3600, *values[i]) for i in range(6)]


def with_h4_prefix(rows, *, high=100.0, low=97.5):
    """给 6 根窗口补齐严格上一根完整 H4 所需的 4 根 1H。"""
    p6_end = rows[-1]["end_ts"]
    h4_end = ((p6_end - 1) // 14400) * 14400
    prefix = [bar(h4_end - 4 * 3600 + i * 3600, 99, high, low, 99)
              for i in range(2)]
    full = prefix + [dict(c) for c in rows]
    for candle in full:
        if candle["end_ts"] in (h4_end - 3600, h4_end):
            candle["high"] = max(candle["high"], high)
            candle["low"] = low
    return full


def p3_bars(*, h4_confirmed=True, p6_end=None):
    """P6 扫 P3 低点并收回；P5/P4 未被扫，便于测试非相邻 H4 确认。

    选 P6 收线落在 H4 桶的第 4 或第 1 个小时，这样上一根 H4 不含 P4/P5，
    能在不让 P4/P5 成为更近信号根的前提下构造 H4 扫荡收回。
    """
    end = p6_end if p6_end is not None else ts(20, 7)
    values = [
        (101, 104, 100, 102),    # P1
        (102, 103, 98.5, 101),   # P2
        (100, 102, 98, 99),      # P3：信号根
        (99, 101, 97, 99),       # P4：低点低于 P6，不参与扫荡
        (99, 101, 97, 99),       # P5：低点低于 P6，不参与扫荡
        (99, 99.5, 97.5, 99),    # P6
    ]
    rows = [bar(end - (6 - i) * 3600, *values[i]) for i in range(6)]
    # 补两根更早的 1H，保证严格上一根 H4 的 4 根 1H 完整
    all_rows = [bar(end - 7 * 3600, 99, 104, 95, 99),
                bar(end - 6 * 3600, 99, 104, 95, 99)] + rows
    h4_end = ((end - 1) // 14400) * 14400
    required = [h4_end - offset * 3600 for offset in (3, 2, 1, 0)]
    signal_end = end - 3 * 3600
    for candle in all_rows:
        if candle["end_ts"] not in required:
            continue
        if h4_confirmed:
            # H4 低点 98 > P6 低点 97.5，收盘 99 仍在 H4 区间内
            candle["low"] = 98.0
            candle["high"] = max(candle["high"], 100.0)
        elif candle["end_ts"] == signal_end:
            # 保留 P3 被 P6 扫低点并收回，只让 H4 本身不满足扫荡
            candle["low"] = 98.0
            candle["high"] = 102.0
        else:
            candle["low"] = min(candle["low"], 96.0)
            candle["high"] = max(candle["high"], 104.0)
    return all_rows


def xaus_payload(hours=8):
    """当前小时之前 hours 根完整 1H，最后一根结束于当前整点。"""
    base = (int(time.time()) // 3600) * 3600
    points = [{
        "t": base - (hours - i) * 3600, "o": 100 + i,
        "h": 102 + i, "l": 99 + i, "c": 101 + i, "v": 10,
    } for i in range(hours)]
    return {
        "points": points,
        "data_state": {
            "status": "fresh",
            "as_of": datetime.now(timezone.utc).isoformat(),
            "source": "upstream", "age_seconds": 0,
        },
    }


class CrtMathTests(unittest.TestCase):
    def test_parse_yahoo_intraday_keeps_hourly_timestamps(self):
        bars = [bar(ts(20, 0), 10, 12, 9, 11), bar(ts(20, 1), 11, 13, 10, 12)]
        rows = parse_yahoo_intraday(chart_payload(bars))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["ts"], ts(20, 1))
        self.assertEqual(rows[1]["close"], 12)

    def test_parse_yahoo_intraday_filters_bad_payload(self):
        self.assertEqual(parse_yahoo_intraday({}), [])
        self.assertEqual(parse_yahoo_intraday({"chart": {"result": []}}), [])

    def test_drop_unclosed_bars_rejects_in_progress_hour(self):
        bars = [bar(ts(20, h), 10 + h, 12 + h, 9 + h, 11 + h) for h in range(1, 4)]
        with patch("data.crt.time.time", return_value=ts(20, 3, 30)):
            rows = drop_unclosed_bars(bars)
        self.assertEqual([b["end_ts"] for b in rows], [ts(20, 2), ts(20, 3)])

    def test_collect_prefers_xaus_realtime_source(self):
        with patch("data.crt.fetch_chart", return_value=xaus_payload()), \
                patch("data.crt.fetch_json", return_value={"data": []}):
            snap = _collect_one(None, "XAUUSD")
        self.assertEqual(snap["source"], XAUS_SOURCE)
        self.assertEqual(snap["timeframe"], "1h")
        self.assertEqual(len(snap["candles"]), 6)
        self.assertEqual(snap["current_close"], 108.0)
        self.assertNotIn("close_source", snap["candles"][-1])

    def test_collect_overrides_p6_with_closed_tv_offset(self):
        # 免费 TV scanner 常见响应：当前未完成根 + `[1]` 已收盘 P6
        tv_payload = {"data": [{"d": [
            3530.16, 3537.635, 3527.675, 3529.17,
            3523.39, 3540.5, 3512.58, 3530.27,
            None, None, None, None, None, None, None, None,
        ]}]}
        with patch("data.crt.fetch_chart", return_value=xaus_payload()), \
                patch("data.crt.fetch_json", return_value=tv_payload):
            snap = _collect_one(None, "XAUUSD")
        self.assertEqual(snap["source"], MIXED_SOURCE)
        self.assertEqual(snap["range_high"], 108.0)
        self.assertEqual(snap["range_low"], 101.0)
        self.assertEqual(snap["p6_low"], 3512.58)
        self.assertEqual(snap["p6_close"], 3530.27)
        self.assertEqual(snap["candles"][-1]["source"], MIXED_SOURCE)
        self.assertEqual(snap["candles"][-1]["close_source"], "TradingView 已收盘 [1]")

    def test_collect_rejects_stale_xaus_and_falls_back(self):
        from data.common import FetchError
        yahoo = chart_payload([bar(ts(20, h), 95, 100, 94, 99) for h in range(12)])
        with patch("data.crt.fetch_chart", side_effect=FetchError("stale")), \
                patch("data.crt.fetch_intraday", side_effect=FetchError("stale")), \
                patch("data.crt.fetch_json", return_value={"data": []}), \
                patch("data.crt.fetch_yahoo_texts", return_value=[json.dumps(yahoo)]), \
                patch("data.crt.time.time", return_value=ts(20, 12, 30)):
            snap = _collect_one(None, "XAUUSD")
        self.assertEqual(snap["timeframe"], "1h")
        self.assertEqual(len(snap["candles"]), 6)

    def test_collect_rejects_stale_fallback_candles(self):
        from data.common import FetchError
        yahoo = chart_payload([bar(ts(20, h), 95, 100, 94, 99) for h in range(12)])
        with patch("data.crt.fetch_chart", side_effect=FetchError("stale")), \
                patch("data.crt.fetch_intraday", side_effect=FetchError("stale")), \
                patch("data.crt.fetch_json", return_value={"data": []}), \
                patch("data.crt.fetch_yahoo_texts", return_value=[json.dumps(yahoo)]), \
                patch("data.crt.time.time", return_value=ts(25, 12, 30)):
            with self.assertRaises(ValueError):
                _collect_one(None, "XAUUSD")

    def test_aggregate_intraday_to_1h_builds_closed_bars(self):
        from data.crt import _aggregate_intraday_to_1h
        points = []
        for h in range(6):
            base = ts(20, h)
            for m in range(5, 61, 5):  # 12 samples, within hour ending h+1
                points.append({"ts": base + m * 60, "price": 100 + h + (m / 60)})
        bars = _aggregate_intraday_to_1h(points, now_ts=ts(20, 7, 30))
        self.assertEqual(len(bars), 6)
        self.assertEqual(bars[0]["end_ts"], ts(20, 1))
        self.assertEqual(bars[-1]["end_ts"], ts(20, 6))
        self.assertGreater(bars[0]["high"], bars[0]["low"])

    def test_collect_falls_back_to_fresh_intraday_when_chart_stale(self):
        from data.common import FetchError
        points = []
        for h in range(6):
            base = ts(20, h)
            for m in range(5, 61, 5):
                points.append({"t": base + m * 60, "p": 100 + h + (m / 60)})
        intraday_payload = {"data_state": {"status": "fresh"}, "points": points}
        with patch("data.crt.fetch_chart", side_effect=FetchError("stale")), \
                patch("data.crt.fetch_intraday", return_value=intraday_payload), \
                patch("data.crt.fetch_json", return_value={"data": []}), \
                patch("data.crt.time.time", return_value=ts(20, 7, 30)):
            snap = _collect_one(None, "XAUUSD")
        self.assertEqual(len(snap["candles"]), 6)
        self.assertIn("5m采样聚合", snap["source"])
        self.assertTrue(all(c.get("end_ts") <= ts(20, 7) for c in snap["candles"]))

    def test_collect_falls_back_to_biquote_when_chart_stale(self):
        from data.common import FetchError
        bars = []
        for h in range(6):
            start = datetime(2026, 11, 20, h, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
            bars.append({"openTime": start, "open": 100+h, "high": 101+h, "low": 99+h, "close": 100.5+h, "isOpen": False})
        biquote_payload = {"bars": bars}
        # fetch_json will be called: first for TV scan, then for biquote
        calls = {"n": 0}
        def fake_fetch_json(url, *args, **kwargs):
            calls["n"] += 1
            if "biquote.io" in str(url):
                return biquote_payload
            return {"data": []}
        with patch("data.crt.fetch_chart", side_effect=FetchError("stale")), \
                patch("data.crt.fetch_json", side_effect=fake_fetch_json), \
                patch("data.crt.time.time", return_value=ts(20, 7, 30)):
            snap = _collect_one(None, "XAUUSD")
        self.assertEqual(len(snap["candles"]), 6)
        self.assertIn("Biquote", snap["source"])
        self.assertEqual(snap["candles"][-1]["end_ts"], ts(20, 6))

    def test_collect_rejects_half_hour_aligned_xaus_chart(self):
        from data.common import FetchError
        # XAUS chart returns 60m bars ending at hh:30 - should be rejected as misaligned.
        points = []
        for h in range(6):
            start = datetime(2026, 11, 27, h, 30, tzinfo=timezone.utc)
            points.append({"t": int(start.timestamp()), "o": 100+h, "h": 101+h, "l": 99+h, "c": 100.5+h})
        chart_payload = {"data_state": {"status": "fresh"}, "points": points}
        bars = []
        for h in range(6):
            st = datetime(2026, 11, 27, h, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
            bars.append({"openTime": st, "open": 200+h, "high": 201+h, "low": 199+h, "close": 200.5+h, "isOpen": False})
        def fake_fetch_json(url, *args, **kwargs):
            if "biquote.io" in str(url):
                return {"bars": bars}
            return {"data": []}
        with patch("data.crt.fetch_chart", return_value=chart_payload),                 patch("data.crt.fetch_json", side_effect=fake_fetch_json),                 patch("data.crt.time.time", return_value=ts(27, 7, 30)):
            snap = _collect_one(None, "XAUUSD")
        self.assertIn("Biquote", snap["source"])
        self.assertTrue(all(c["end_ts"] % 3600 == 0 for c in snap["candles"]))

    def test_crt_sweep_signal_high_then_reclaim_is_bearish(self):
        snap = crt_snapshot("XAUUSD", six_bars())
        self.assertEqual(snap["rule_version"], 4)
        self.assertFalse(snap["h4_required"])
        self.assertIsNone(snap["h4_confirmed"])
        self.assertEqual(snap["p6_open"], 99.0)
        self.assertTrue(snap["open_in_wick"])
        self.assertTrue(snap["close_in_wick"])
        # P1~P5 最高/最低只作背景区间
        self.assertEqual(snap["range_high"], 101.0)
        self.assertEqual(snap["range_low"], 94.0)
        self.assertEqual(snap["signal_label"], "P5")
        self.assertEqual(snap["signal_index"], 5)
        self.assertEqual(snap["signal_high"], 100.0)
        self.assertEqual(snap["signal_low"], 95.5)
        self.assertTrue(snap["swept_high"])
        self.assertFalse(snap["swept_low"])
        self.assertEqual(snap["swept_side"], "高")
        self.assertTrue(snap["reclaimed_wick"])
        self.assertTrue(snap["crt_valid"])
        self.assertEqual(snap["scenario"],
                         "P6 扫 P5 高点后收回该根影线内 · CRT 成立 · 偏空反转确认")
        self.assertEqual(snap["bias"], "偏空")
        self.assertEqual(snap["target"], 95.5)
        self.assertEqual(snap["stop_ref"], 103.0)
        self.assertEqual(snap["dist_p6_high_to_signal_high"], 3.0)
        self.assertEqual(snap["dist_p6_low_to_signal_low"], 0.5)
        # 旧字段别名仍指向主信号根
        self.assertTrue(snap["p6_swept_range_high"])
        self.assertTrue(snap["p6_reclaimed_range"])
        self.assertEqual(snap["dist_p6_high_to_range_high"], 3.0)
        self.assertEqual(len(snap["candles"]), 6)
        self.assertEqual(snap["timeframe"], "1h")

    def test_crt_sweep_signal_low_then_reclaim_is_bullish(self):
        snap = crt_snapshot("XAUUSD", with_sixth(92, 100, 97))
        self.assertEqual(snap["signal_label"], "P5")
        self.assertTrue(snap["swept_low"])
        self.assertTrue(snap["reclaimed_wick"])
        self.assertTrue(snap["crt_valid"])
        self.assertEqual(snap["scenario"],
                         "P6 扫 P5 低点后收回该根影线内 · CRT 成立 · 偏多反转确认")
        self.assertEqual(snap["bias"], "偏多")
        self.assertEqual(snap["target"], 100.0)
        self.assertEqual(snap["stop_ref"], 92.0)

    def test_crt_reclaim_invalid_when_p6_open_outside_signal(self):
        # P6 扫 P5 低点且收盘在根内，但开盘 95.00 低于信号根低点 95.50。
        snap = crt_snapshot("XAUUSD", p6_open_outside_bars(open_=95))
        self.assertEqual(snap["signal_label"], "P5")
        self.assertTrue(snap["swept_low"])
        self.assertFalse(snap["swept_high"])
        self.assertFalse(snap["open_in_wick"])
        self.assertTrue(snap["close_in_wick"])
        self.assertFalse(snap["reclaimed_wick"])
        self.assertFalse(snap["crt_valid"])
        self.assertIn("开盘在信号根区间外", snap["scenario"])
        self.assertIn("CRT 未成立", snap["scenario"])
        self.assertNotIn("偏多反转确认", snap["scenario"])
        self.assertIsNone(snap["target"])
        self.assertIsNone(snap["stop_ref"])

    def test_crt_reclaim_invalid_when_p6_open_above_signal_high(self):
        # 开盘高于信号根高点时同样不成立；P6 高点需覆盖开盘价。
        rows = p6_open_outside_bars(open_=101)
        rows[-1]["high"] = 103
        snap = crt_snapshot("XAUUSD", rows)
        self.assertEqual(snap["signal_label"], "P5")
        self.assertFalse(snap["open_in_wick"])
        self.assertTrue(snap["close_in_wick"])
        self.assertFalse(snap["crt_valid"])
        self.assertIn("开盘在信号根区间外", snap["scenario"])

    def test_crt_sweep_high_without_reclaim_stays_invalid(self):
        snap = crt_snapshot("XAUUSD", with_sixth(98, 104, 102))
        self.assertEqual(snap["signal_label"], "P5")
        self.assertTrue(snap["swept_high"])
        self.assertFalse(snap["reclaimed_wick"])
        self.assertFalse(snap["crt_valid"])
        self.assertEqual(snap["bias"], "偏多")
        self.assertIsNone(snap["target"])
        self.assertEqual(snap["stop_ref"], 100.0)

    def test_crt_sweep_low_without_reclaim_stays_invalid(self):
        snap = crt_snapshot("XAUUSD", with_sixth(90, 100, 93))
        self.assertEqual(snap["signal_label"], "P5")
        self.assertTrue(snap["swept_low"])
        self.assertFalse(snap["crt_valid"])
        self.assertEqual(snap["bias"], "偏空")
        self.assertEqual(snap["stop_ref"], 95.5)

    def test_crt_both_sides_swept_is_neutral(self):
        snap = crt_snapshot("XAUUSD", with_sixth(92, 103, 97))
        self.assertEqual(snap["signal_label"], "P5")
        self.assertTrue(snap["swept_high"])
        self.assertTrue(snap["swept_low"])
        self.assertEqual(snap["swept_side"], "双")
        self.assertTrue(snap["crt_valid"])
        self.assertEqual(snap["bias"], "中性")
        self.assertIsNone(snap["target"])
        self.assertIn("同时扫 P5 高低点", snap["summary"])

    def test_crt_pending_when_no_candle_swept(self):
        # P6 高 99.5 / 低 97：不越过任何一根 P1~P5 的高/低点
        snap = crt_snapshot("XAUUSD", with_sixth(97, 99.5, 98))
        self.assertIsNone(snap["signal_label"])
        self.assertFalse(snap["swept_high"])
        self.assertFalse(snap["swept_low"])
        self.assertFalse(snap["crt_valid"])
        self.assertIn("未扫 P1-P5 任一 K 线高低点", snap["scenario"])
        self.assertEqual(snap["bias"], "中性")
        self.assertIsNone(snap["target"])
        self.assertIsNone(snap["dist_p6_high_to_signal_high"])

    def test_crt_prefers_closest_qualifying_candle_p5_over_p4(self):
        # P5 与 P4 均被扫且收回；P5 离 P6 最近，应作为主信号
        snap = crt_snapshot("XAUUSD", with_sixth(96, 103, 99))
        self.assertEqual(snap["signal_label"], "P5")
        self.assertIn("P6 扫 P5 高点", snap["scenario"])
        self.assertNotIn("P4", snap["scenario"])

    def test_crt_falls_back_to_p4_when_p5_not_swept(self):
        # P5 高 100/低 95.5 未被扫；P4 高 99.5 被扫且收 98 收回影线内
        full = with_h4_prefix(with_sixth(97, 99.8, 98), high=100, low=97.5)
        snap = crt_snapshot("XAUUSD", full[-6:], all_candles=full)
        self.assertEqual(snap["signal_label"], "P4")
        self.assertEqual(snap["signal_index"], 4)
        self.assertEqual(snap["signal_high"], 99.5)
        self.assertEqual(snap["signal_low"], 97.0)
        self.assertTrue(snap["h4_required"])
        self.assertTrue(snap["h4_confirmed"])
        self.assertTrue(snap["crt_valid"])
        self.assertEqual(snap["bias"], "偏空")
        self.assertEqual(snap["target"], 97.0)
        self.assertEqual(snap["stop_ref"], 99.8)

    def test_crt_non_adjacent_p3_with_h4_confirmation_is_valid(self):
        full = p3_bars(h4_confirmed=True)
        snap = crt_snapshot("XAUUSD", full[-6:], all_candles=full)
        self.assertEqual(snap["signal_label"], "P3")
        self.assertEqual(snap["signal_index"], 3)
        self.assertTrue(snap["swept_low"])
        self.assertTrue(snap["h4_required"])
        self.assertTrue(snap["h4_available"])
        self.assertTrue(snap["h4_confirmed"])
        self.assertTrue(snap["h4_swept_low"])
        self.assertTrue(snap["h4_close_in_range"])
        self.assertEqual(snap["h4_end_ts"], ts(20, 4))
        self.assertTrue(snap["crt_valid"])
        self.assertEqual(snap["bias"], "偏多")
        self.assertEqual(snap["target"], 102.0)
        self.assertEqual(snap["stop_ref"], 97.5)

    def test_crt_non_adjacent_p3_without_h4_sweep_is_invalid(self):
        full = p3_bars(h4_confirmed=False)
        snap = crt_snapshot("XAUUSD", full[-6:], all_candles=full)
        self.assertEqual(snap["signal_label"], "P3")
        self.assertTrue(snap["swept_low"])
        self.assertTrue(snap["h4_required"])
        self.assertFalse(snap["h4_confirmed"])
        self.assertIn("未扫过该 H4", snap["h4_reason"])
        self.assertFalse(snap["crt_valid"])
        self.assertIn("H4", snap["scenario"])
        self.assertIn("CRT 未成立", snap["scenario"])
        self.assertNotIn("偏多反转确认", snap["scenario"])
        self.assertEqual(snap["bias"], "中性")
        self.assertIsNone(snap["target"])
        self.assertIsNone(snap["stop_ref"])

    def test_crt_non_adjacent_without_h4_data_is_invalid(self):
        # P6=04:00Z 的严格上一根 H4 收于 00:00Z；只给 6 根窗口时缺 21~23Z。
        full = p3_bars(p6_end=ts(20, 4))
        snap = crt_snapshot("XAUUSD", full[-6:])
        self.assertEqual(snap["signal_label"], "P3")
        self.assertFalse(snap["h4_available"])
        self.assertFalse(snap["h4_confirmed"])
        self.assertFalse(snap["crt_valid"])
        self.assertIn("4 根 1H K 线不足", snap["h4_reason"])

    def test_previous_h4_uses_strict_prior_bucket(self):
        candles = [bar(ts(20, h), 99, 100, 98, 99) for h in range(20, 24)]
        candles += [bar(ts(21, h), 99, 100, 98, 99) for h in range(0, 6)]
        h4_at_04 = _previous_h4_from_1h(candles, ts(21, 4))
        h4_at_05 = _previous_h4_from_1h(candles, ts(21, 5))
        self.assertIsNotNone(h4_at_04)
        self.assertIsNotNone(h4_at_05)
        self.assertEqual(h4_at_04["end_ts"], ts(21, 0))
        self.assertEqual(h4_at_05["end_ts"], ts(21, 4))

    def test_crt_needs_six_closed_candles(self):
        with self.assertRaises(ValueError):
            crt_snapshot("XAUUSD", six_bars()[:5])


class TradingViewCrtTests(unittest.TestCase):
    def test_parse_tv_candles_returns_closed_bars(self):
        values = [
            100, 101, 99, 100,             # 当前（未完成），不用
            99, 100, 92, 93,              # [1] = P6，10:00 收线
            99, 101, 95, 99,              # [2] = 09:00
            95, 100, 94, 99,              # [3] = 08:00
        ]
        candles = parse_tv_candles(
            {"data": [{"d": values}]}, now_ts=ts(20, 10, 1)
        )
        self.assertEqual(len(candles), 3)
        self.assertEqual([c["time"][11:16] for c in candles],
                         ["08:00", "09:00", "10:00"])
        self.assertEqual(candles[0]["high"], 100.0)
        self.assertEqual(candles[-1]["low"], 92.0)

    def test_parse_tv_candles_accepts_partial_closed_offset(self):
        values = [
            100, 101, 99, 100,
            3523.39, 3540.5, 3512.58, 3530.27,  # [1] = 最近已收盘 P6
        ] + [None] * 8
        candles = parse_tv_candles(
            {"data": [{"d": values}]}, now_ts=ts(20, 10, 1)
        )
        self.assertEqual(len(candles), 1)
        self.assertEqual(candles[0]["time"][11:16], "10:00")
        self.assertEqual(candles[0]["low"], 3512.58)
        self.assertEqual(candles[0]["close"], 3530.27)

    def test_parse_tv_candles_rejects_bad_payload(self):
        self.assertEqual(parse_tv_candles({}), [])
        self.assertEqual(parse_tv_candles({"data": [{"d": [1, 2, 3]}]}), [])
        self.assertEqual(parse_tv_candles({"data": [{"d": [None] * 16}]}), [])

    def test_parse_tv_scan_uses_tradingview_close_alignment(self):
        bar = parse_tv_scan(
            {"data": [{"d": [100.0, 105.0, 98.0, 103.5]}]},
            now_ts=ts(20, 10, 1),
        )
        self.assertIsNotNone(bar)
        self.assertEqual(bar["time"][11:16], "11:00")  # 当前根预计收线
        self.assertEqual(bar["open"], 100.0)
        self.assertEqual(bar["high"], 105.0)


class CrtImportTests(unittest.TestCase):
    def test_snapshot_from_chart_payload(self):
        bars = [bar(ts(20, h), 95 + h, 100 + h, 90 + h, 96 + h)
                for h in range(2, 10)]
        snap = snapshot_from_data("XAUUSD", chart_payload(bars))
        self.assertEqual(len(snap["candles"]), 6)
        self.assertEqual(snap["as_of"][11:16], "10:00")

    def test_snapshot_from_six_candle_fields(self):
        fields = {}
        for i, item in enumerate(six_bars(), start=1):
            fields[f"candle{i}"] = {
                "open": item["open"], "high": item["high"],
                "low": item["low"], "close": item["close"],
                "time": item["time"],
            }
        snap = snapshot_from_data("XAUUSD", fields)
        self.assertEqual(snap["range_high"], 101.0)
        self.assertEqual(snap["p6_high"], 103.0)
        self.assertTrue(snap["crt_valid"])

    def test_snapshot_from_legacy_three_candle_fields(self):
        snap = snapshot_from_data("XAUUSD", {
            "candle1": {"open": 95, "high": 100, "low": 94, "close": 99},
            "candle2": {"open": 99, "high": 101, "low": 95, "close": 99},
            "candle3": {"open": 99, "high": 103, "low": 92, "close": 97,
                        "time": "2026-11-20T07:00:00+00:00"},
            "scenario": "旧版结论",
        })
        self.assertTrue(snap.get("legacy_import"))
        self.assertEqual(len(snap["candles"]), 6)
        self.assertEqual(snap["scenario"], "旧版结论")

    def test_snapshot_from_legacy_range_fields(self):
        snap = snapshot_from_data("XAUUSD", {
            "as_of": "2026-11-20T07:00:00+00:00",
            "range_high": 3629.6, "range_low": 3567.8,
            "sweep_high": 3636.4, "sweep_low": 3560.2,
            "current_high": 3640.1, "current_low": 3590.0,
            "current_close": 3630.0,
        })
        self.assertTrue(snap.get("legacy_import"))
        self.assertEqual(len(snap["candles"]), 6)
        self.assertEqual(snap["current_high"], 3640.1)

    def test_snapshot_from_legacy_two_candle_fields(self):
        snap = snapshot_from_data("XAUUSD", {
            "as_of": "2026-11-20T07:00:00+00:00",
            "current_high": 3620.5, "current_low": 3580.2,
            "prev_high": 3610.0, "prev_low": 3575.4,
            "current_open": 3585.0, "current_close": 3615.0,
        })
        self.assertTrue(snap.get("legacy_import"))
        self.assertEqual(snap["current_high"], 3620.5)
        self.assertEqual(len(snap["candles"]), 6)

    def test_snapshot_rejects_missing_fields(self):
        with self.assertRaises(ValueError):
            snapshot_from_data("XAUUSD", {"current_high": 10})


class CrtDatabaseTests(unittest.TestCase):
    def test_upsert_and_read_crt_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Database(Path(folder) / "test.db")
            db.init_schema()
            snap = crt_snapshot("XAUUSD", six_bars())
            db.upsert_crt_snapshot(
                source=snap["source"], symbol="XAUUSD", as_of=snap["as_of"],
                timeframe=snap["timeframe"], current_high=snap["current_high"],
                current_low=snap["current_low"], prev_high=snap["prev_high"],
                prev_low=snap["prev_low"], equilibrium=snap["equilibrium"],
                scenario=snap["scenario"], bias=snap["bias"],
                summary=snap["summary"], payload=snap,
            )
            rows = db.crt_snapshots()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["payload"]["bias"], "偏空")
            self.assertEqual(len(rows[0]["payload"]["candles"]), 6)

    def test_manual_and_auto_sources_coexist(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Database(Path(folder) / "test.db")
            db.init_schema()
            snap = crt_snapshot("XAUUSD", six_bars())
            for source in ("auto", "manual"):
                db.upsert_crt_snapshot(
                    source=source, symbol="XAUUSD", as_of=snap["as_of"],
                    timeframe="1h", current_high=snap["current_high"],
                    current_low=snap["current_low"], prev_high=snap["prev_high"],
                    prev_low=snap["prev_low"], equilibrium=snap["equilibrium"],
                    scenario=snap["scenario"], bias=snap["bias"],
                    summary=snap["summary"], payload=snap,
                )
            self.assertEqual(len(db.crt_snapshots()), 2)


class CrtReportTests(unittest.TestCase):
    def setUp(self):
        self.snap = crt_snapshot("XAUUSD", six_bars())

    def test_execution_lines_focus_on_p6_vs_signal_candle(self):
        text = "\n".join(render_execution_lines({"crt": [self.snap]}))
        self.assertIn("1H CRT 六根结构", text)
        self.assertIn("P1-P5 背景区间", text)
        self.assertIn("P6 高低点距信号根边界", text)
        self.assertIn("高点距该根高点", text)
        self.assertIn("低点距该根低点", text)
        self.assertIn("信号根 P5（最靠近 P6，逐根判定）", text)
        self.assertIn("P6 开盘", text)
        self.assertIn("开盘在信号根区间内", text)
        self.assertIn("P6 收盘", text)
        self.assertIn("CRT 成立", text)
        self.assertIn("失效参考", text)
        self.assertIn("1H/15M", text)
        self.assertNotIn("P2 区间（当前参考）", text)
        self.assertNotIn("目标看 P1 远端", text)
        self.assertNotIn("CRT 均衡位", text)

    def test_execution_lines_report_reclaim_and_target(self):
        text = "\n".join(render_execution_lines({"crt": [self.snap]}))
        self.assertIn("收盘收回 P5 影线内（95.50~100.00）", text)
        self.assertIn("偏空反转确认", text)
        self.assertIn("目标 95.50", text)

    def test_execution_lines_flag_p6_open_outside_signal(self):
        snap = crt_snapshot("XAUUSD", p6_open_outside_bars(open_=95))
        text = "\n".join(render_execution_lines({"crt": [snap]}))
        self.assertIn("P6 开盘 95.00", text)
        self.assertIn("开盘在信号根区间外", text)
        self.assertIn("CRT 未成立", text)
        self.assertNotIn("CRT 成立 · 偏多反转确认", text)

    def test_execution_lines_do_not_use_distance_to_current_price(self):
        text = "\n".join(render_execution_lines({"crt": [self.snap]}))
        self.assertNotIn("距现价", text)
        self.assertNotIn("距阻力", text)
        self.assertNotIn("距支撑", text)

    def test_execution_lines_without_data_degrades(self):
        text = "\n".join(render_execution_lines({}))
        self.assertIn("暂无数据", text)
        self.assertIn("6 根已收盘 1H K 线", text)

    def test_execution_lines_include_fusion_conflict_note(self):
        text = "\n".join(render_execution_lines(
            {"crt": [self.snap]}, {"direction": "偏多", "score": 0.8}
        ))
        self.assertIn("融合方向", text)
        self.assertIn("冲突时降级观望", text)

    def test_execution_lines_reflect_actual_macro_bias(self):
        text = "\n".join(render_execution_lines({"crt": [self.snap]}, None, "中性震荡"))
        self.assertIn("宏观（中性震荡）≠ 入场信号", text)

    def test_daily_report_marks_macro_bias_and_drops_fomc(self):
        market = {
            "DFII10": {"value": 2.1, "date": "2026-11-23", "delta": 0.12,
                       "change_text": "5日 +12 bp", "stale": False},
            "fedwatch": {"text": "下次会议加息概率上升", "dovish_pp": -5.0},
            "polymarket": {
                "markets": [{"question": "Fed cuts rates at next meeting?",
                             "yes_probability": 68.0, "volume": 1000}],
                "disclaimer": "预测市场赔率，仅供参考。",
            },
            "fomc": {"documents": [{"url": "https://example.com", "doc_type": "Statement",
                                    "doc_date": "2026-11-23"}]},
            "crt": [self.snap],
        }
        report = render_daily_report(
            compute_score({}), {"text": "测试", "source": "rule"}, market
        )
        self.assertIn("关键市场数据（对 XAUUSD 偏向）", report)
        self.assertIn("XAUUSD 🔴偏空", report)
        self.assertIn("Polymarket", report)
        self.assertIn("XAUUSD 🟢偏多", report)
        self.assertNotIn("FOMC 官方文件", report)

    def test_crt_lines_and_command_registered(self):
        text = "\n".join(render_crt_lines([self.snap]))
        self.assertIn("1H CRT 六根结构", text)
        self.assertIn("P1-P5 背景区间", text)
        self.assertIn("信号根 P5（最靠近 P6）", text)
        self.assertIn("距信号根高点 +3.00 点", text)
        self.assertIn("P6 开盘", text)
        self.assertIn("开盘在信号根区间内", text)
        self.assertIn("P6 收盘", text)
        self.assertIn("收盘收回 P5 影线内（95.50~100.00）", text)
        self.assertIn("扫过 P5 高点", text)
        self.assertIn("/crt", COMMANDS)

    def test_crt_lines_recompute_legacy_snapshot_from_candles(self):
        # v2 快照情景/方向字段与新规则冲突，应按 6 根重算；v3 规则含 P6 开盘条件
        legacy = dict(self.snap)
        legacy["rule_version"] = 2
        legacy["scenario"] = "旧版结论"
        legacy["bias"] = "旧版方向"
        legacy["signal_label"] = None
        legacy["swept_high"] = None
        text = "\n".join(render_crt_lines([legacy]))
        self.assertIn("信号根 P5（最靠近 P6）", text)
        self.assertIn("偏空反转确认", text)
        self.assertNotIn("旧版结论", text)
        self.assertNotIn("旧版方向", text)


class CrtChartTests(unittest.TestCase):
    def test_render_png_has_valid_signature(self):
        png = render_crt_png(
            six_bars(), range_high=101, range_low=94,
            target=95.5, stop=103, crt_valid=True,
            signal_high=100, signal_low=95.5, signal_index=5,
        )
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertGreater(len(png), 1000)

    def test_build_chart_from_market(self):
        snap = crt_snapshot("XAUUSD", six_bars())
        png = build_crt_chart({"crt": [snap]})
        self.assertIsNotNone(png)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_build_chart_skips_rows_without_candles(self):
        snap = crt_snapshot("XAUUSD", six_bars())
        png = build_crt_chart({"crt": [{"candles": []}, snap]})
        self.assertIsNotNone(png)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_build_chart_degrades_without_candles(self):
        self.assertIsNone(build_crt_chart({}))
        self.assertIsNone(build_crt_chart({"crt": [{"candles": []}]}))


class CrtPushGateTests(unittest.TestCase):
    def test_run_once_send_silent_when_crt_not_valid(self):
        from scheduler import jobs

        market = {
            "crt": [{
                "crt_valid": False, "signal_label": "P5", "scenario": "未成立",
                "payload": {"crt_valid": False, "candles": six_bars()},
            }],
            "technical": [], "gex": [], "calendar": [],
        }
        inputs = {"real_rate": {"delta_bp": -1, "stale": False}}
        score = type("S", (), {"total": 0.0, "bias": "中性震荡", "confidence": 0.5,
                               "signals": [], "warnings": [], "sufficient": True,
                               "as_dict": lambda self=None: {}})()
        sent = []

        with tempfile.TemporaryDirectory() as folder:
            db = Database(Path(folder) / "test.db")
            db.init_schema()
            with patch.object(jobs, "collect_all", return_value={}), \
                    patch.object(jobs, "build_market", return_value=(market, inputs)), \
                    patch.object(jobs, "compute_score", return_value=score), \
                    patch.object(jobs, "generate_analysis", return_value={"text": "t", "source": "rule"}), \
                    patch.object(jobs, "render_daily_report", return_value="report"), \
                    patch.object(jobs, "notify", side_effect=lambda *a, **k: sent.append("notify") or (True, "telegram")), \
                    patch.object(jobs, "notify_photo", side_effect=lambda *a, **k: sent.append("photo") or (True, "telegram")):
                result = jobs.run_once(db=db, send=True, collect_data=False)
        self.assertFalse(result["crt_valid"])
        self.assertEqual(result["sent"], [])
        self.assertEqual(sent, [])

    def test_run_once_send_silent_when_latest_invalid_but_older_valid(self):
        from scheduler import jobs

        market = {
            "crt": [
                {"crt_valid": False, "payload": {"crt_valid": False, "candles": six_bars()}},
                {"crt_valid": True, "payload": {"crt_valid": True, "candles": six_bars()}},
            ],
            "technical": [], "gex": [], "calendar": [],
        }
        inputs = {"real_rate": {"delta_bp": -1, "stale": False}}
        score = type("S", (), {"total": 0.0, "bias": "中性震荡", "confidence": 0.5,
                               "signals": [], "warnings": [], "sufficient": True,
                               "as_dict": lambda self=None: {}})()
        sent = []
        with tempfile.TemporaryDirectory() as folder:
            db = Database(Path(folder) / "test.db")
            db.init_schema()
            with patch.object(jobs, "collect_all", return_value={}), \
                    patch.object(jobs, "build_market", return_value=(market, inputs)), \
                    patch.object(jobs, "compute_score", return_value=score), \
                    patch.object(jobs, "generate_analysis", return_value={"text": "t", "source": "rule"}), \
                    patch.object(jobs, "render_daily_report", return_value="report"), \
                    patch.object(jobs, "notify", side_effect=lambda *a, **k: sent.append("notify") or (True, "telegram")):
                result = jobs.run_once(db=db, send=True, collect_data=False)
        self.assertFalse(result["crt_valid"])
        self.assertEqual(result["sent"], [])
        self.assertEqual(sent, [])

    def test_run_once_send_pushes_when_crt_valid_and_fresh(self):
        from scheduler import jobs

        market = {
            "crt": [{
                "crt_valid": True, "signal_label": "P5", "scenario": "成立",
                "payload": {"crt_valid": True, "candles": fresh_six_bars()},
            }],
            "technical": [], "gex": [], "calendar": [],
        }
        inputs = {"real_rate": {"delta_bp": -1, "stale": False}}
        score = type("S", (), {"total": 0.0, "bias": "中性震荡", "confidence": 0.5,
                               "signals": [], "warnings": [], "sufficient": True,
                               "as_dict": lambda self=None: {"total": 0.0}})()
        with tempfile.TemporaryDirectory() as folder:
            db = Database(Path(folder) / "test.db")
            db.init_schema()
            with patch.object(jobs, "collect_all", return_value={}), \
                    patch.object(jobs, "build_market", return_value=(market, inputs)), \
                    patch.object(jobs, "compute_score", return_value=score), \
                    patch.object(jobs, "generate_analysis", return_value={"text": "t", "source": "rule"}), \
                    patch.object(jobs, "render_daily_report", return_value="report"), \
                    patch.object(jobs, "notify", return_value=(True, "telegram")), \
                    patch.object(jobs, "evaluate", return_value=[]), \
                    patch.object(jobs, "send_alerts", return_value=[]), \
                    patch.object(jobs, "build_crt_chart", return_value=b"\x89PNG\r\n\x1a\n"), \
                    patch.object(jobs, "notify_photo", return_value=(True, "telegram")):
                result = jobs.run_once(db=db, send=True, collect_data=False)
        self.assertTrue(result["crt_valid"])
        self.assertTrue(result["crt_fresh"])
        self.assertIn("daily_report(telegram)", result["sent"])
        self.assertIn("crt_chart(telegram)", result["sent"])

    def test_run_once_send_silent_when_valid_but_stale(self):
        from scheduler import jobs

        # Old fixed-date snapshot: valid by rule but not the just-closed hour.
        market = {
            "crt": [{
                "as_of": "2026-11-27T19:00:00+00:00",
                "crt_valid": True, "signal_label": "P5", "scenario": "成立",
                "payload": {"crt_valid": True, "candles": six_bars()},
            }],
            "technical": [], "gex": [], "calendar": [],
        }
        inputs = {"real_rate": {"delta_bp": -1, "stale": False}}
        score = type("S", (), {"total": 0.0, "bias": "中性震荡", "confidence": 0.5,
                               "signals": [], "warnings": [], "sufficient": True,
                               "as_dict": lambda self=None: {"total": 0.0}})()
        sent = []
        with tempfile.TemporaryDirectory() as folder:
            db = Database(Path(folder) / "test.db")
            db.init_schema()
            with patch.object(jobs, "collect_all", return_value={}), \
                    patch.object(jobs, "build_market", return_value=(market, inputs)), \
                    patch.object(jobs, "compute_score", return_value=score), \
                    patch.object(jobs, "generate_analysis", return_value={"text": "t", "source": "rule"}), \
                    patch.object(jobs, "render_daily_report", return_value="report"), \
                    patch.object(jobs, "notify", side_effect=lambda *a, **k: sent.append("notify") or (True, "telegram")), \
                    patch.object(jobs, "notify_photo", side_effect=lambda *a, **k: sent.append("photo") or (True, "telegram")):
                result = jobs.run_once(db=db, send=True, collect_data=False)
        self.assertTrue(result["crt_valid"])
        self.assertFalse(result["crt_fresh"])
        self.assertEqual(result["sent"], [])
        self.assertEqual(sent, [])

    def test_run_once_send_silent_when_non_adjacent_h4_invalid(self):
        from scheduler import jobs

        full = p3_bars(h4_confirmed=False, p6_end=ts(20, 8))
        snap = crt_snapshot("XAUUSD", full[-6:], all_candles=full)
        self.assertFalse(snap["crt_valid"])
        row = dict(snap)
        row["payload"] = snap
        market = {
            "crt": [row], "technical": [], "gex": [], "calendar": [],
        }
        inputs = {"real_rate": {"delta_bp": -1, "stale": False}}
        score = type("S", (), {"total": 0.0, "bias": "中性震荡", "confidence": 0.5,
                               "signals": [], "warnings": [], "sufficient": True,
                               "as_dict": lambda self=None: {"total": 0.0}})()
        sent = []
        with tempfile.TemporaryDirectory() as folder:
            db = Database(Path(folder) / "test.db")
            db.init_schema()
            with patch.object(jobs.time, "time", return_value=ts(20, 8, 1)), \
                    patch.object(jobs, "collect_all", return_value={}), \
                    patch.object(jobs, "build_market", return_value=(market, inputs)), \
                    patch.object(jobs, "compute_score", return_value=score), \
                    patch.object(jobs, "generate_analysis", return_value={"text": "t", "source": "rule"}), \
                    patch.object(jobs, "render_daily_report", return_value="report"), \
                    patch.object(jobs, "notify", side_effect=lambda *a, **k: sent.append("notify") or (True, "telegram")), \
                    patch.object(jobs, "notify_photo", side_effect=lambda *a, **k: sent.append("photo") or (True, "telegram")):
                result = jobs.run_once(db=db, send=True, collect_data=False)
        self.assertFalse(result["crt_valid"])
        self.assertTrue(result["crt_fresh"])
        self.assertEqual(result["sent"], [])
        self.assertEqual(sent, [])

    def test_consecutive_tail_prefers_latest_run_after_weekend_gap(self):
        old = [bar(ts(27, h), 100 + h, 101 + h, 99 + h, 100.5 + h)
               for h in range(12)]  # long stale run before the weekend
        fresh = fresh_six_bars()
        tail = _consecutive_1h_tail(old + fresh)
        self.assertEqual(len(tail), 6)
        self.assertEqual(tail[-1]["end_ts"], fresh[-1]["end_ts"])
        self.assertTrue(all(c["end_ts"] >= fresh[0]["end_ts"] for c in tail))

    def test_consecutive_tail_allows_first_monday_bar_after_weekend(self):
        friday = [bar(ts(27, h), 99, 100 + (h - 15), 95, 99)
                  for h in range(15, 20)]  # ends 16:00~20:00Z Friday
        monday_start = int(datetime(2026, 11, 29, 23, tzinfo=timezone.utc).timestamp())
        monday = [bar(monday_start, 99, 103, 96, 100)]  # ends 00:00Z Monday
        tail = _consecutive_1h_tail(friday + monday)
        self.assertEqual(len(tail), 6)
        self.assertEqual(tail[0]["end_ts"], ts(27, 16))
        self.assertEqual(tail[-1]["end_ts"], ts(30, 0))

    def test_collect_accepts_first_monday_bar_against_friday_p1_to_p5(self):
        from data.common import FetchError

        bars = []
        for h in range(15, 20):
            start = datetime(2026, 11, 27, h, tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
            bars.append({"openTime": start, "open": 99,
                         "high": 102.5 if h == 19 else 100 + (h - 15),
                         "low": 95, "close": 99, "isOpen": False})
        monday_start = datetime(2026, 11, 29, 23, tzinfo=timezone.utc)
        bars.append({
            "openTime": monday_start.isoformat().replace("+00:00", "Z"),
            "open": 99, "high": 103, "low": 96, "close": 100, "isOpen": False,
        })

        def fake_fetch_json(url, *args, **kwargs):
            if "biquote.io" in str(url):
                return {"bars": bars}
            return {"data": []}

        with patch("data.crt.fetch_chart", side_effect=FetchError("stale")), \
                patch("data.crt.fetch_json", side_effect=fake_fetch_json), \
                patch("data.crt.time.time", return_value=ts(30, 0, 30)):
            snap = _collect_one(None, "XAUUSD")
        self.assertIn("Biquote", snap["source"])
        self.assertEqual(len(snap["candles"]), 6)
        self.assertEqual(snap["candles"][0]["end_ts"], ts(27, 16))
        self.assertEqual(snap["candles"][-1]["end_ts"], ts(30, 0))
        self.assertTrue(snap["crt_valid"])


class PolymarketTests(unittest.TestCase):
    def sample_markets(self):
        return [
            {"question": "Fed cuts rates by 25 bps in December?",
             "slug": "fed-cuts-25bp-december", "outcomes": '["Yes","No"]',
             "outcomePrices": '["0.68","0.32"]',
             "volume24hr": 1250000, "endDate": "2026-12-18T00:00:00Z"},
            {"question": "Will Bitcoin hit 100k?",
             "slug": "btc-100k", "outcomes": '["Yes","No"]',
             "outcomePrices": '["0.42","0.58"]', "volume24hr": 900000},
            {"question": "美联储下次会议加息?", "slug": "fed-hike",
             "outcomes": ["Yes", "No"], "outcomePrices": ["0.22", "0.78"],
             "volume24hr": 500000},
        ]

    def test_extract_markets_from_events(self):
        payload = {"events": [{"markets": [{"question": "Fed rate?"}]}]}
        self.assertEqual(extract_markets(payload), [{"question": "Fed rate?"}])

    def test_parse_rate_markets_filters_and_sorts(self):
        items = parse_rate_markets(self.sample_markets())
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["yes_probability"], 68.0)
        self.assertEqual(items[0]["volume"], 1250000.0)
        self.assertTrue(items[0]["url"].startswith("https://polymarket.com/"))
        self.assertTrue(all("Bitcoin" not in item["question"] for item in items))

    def test_parse_rate_markets_skips_closed_and_expired(self):
        markets = [
            {"question": "Fed cuts rates (closed)?", "outcomePrices": ["1", "0"],
             "closed": True, "volume24hr": 999999},
            {"question": "Fed cuts rates (expired)?", "outcomePrices": ["1", "0"],
             "endDate": "2020-01-01", "volume24hr": 888888},
            self.sample_markets()[0],
        ]
        items = parse_rate_markets(markets)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["yes_probability"], 68.0)

    def test_parse_rate_markets_uses_yes_position(self):
        items = parse_rate_markets([{
            "question": "Fed hikes rates?", "outcomes": ["No", "Yes"],
            "outcomePrices": ["0.9", "0.1"], "volume24hr": 100,
        }])
        self.assertEqual(items[0]["yes_probability"], 10.0)
        self.assertEqual(items[0]["label"], "Yes")

    def test_polymarket_bias_does_not_treat_increase_as_easing(self):
        self.assertEqual(
            _polymarket_bias(
                "Will the Fed increase interest rates by 25 bps after the December 2026 meeting?",
                92.5,
            ),
            "偏空",
        )
        self.assertEqual(
            _polymarket_bias("Will the Fed decrease interest rates?", 68.0), "偏多"
        )
        self.assertEqual(_polymarket_bias("Fed rate decision", 20.0), "中性")

    def test_build_snapshot_and_manual_import(self):
        snap = build_snapshot(self.sample_markets())
        self.assertIn("Fed cuts", snap["text"])
        self.assertEqual(len(snap["markets"]), 2)
        self.assertIn("预测市场", snap["disclaimer"])
        manual = poly_from_data({"markets": [self.sample_markets()[0]]})
        self.assertEqual(manual["markets"][0]["yes_probability"], 68.0)
        with self.assertRaises(ValueError):
            poly_from_data({"unexpected": "payload"})

    def test_database_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Database(Path(folder) / "test.db")
            db.init_schema()
            snap = build_snapshot(self.sample_markets())
            db.upsert_polymarket_snapshot(
                source=snap["source"], as_of_date=snap["as_of"][:10],
                question=snap["text"],
                yes_probability=snap["markets"][0]["yes_probability"],
                volume=snap["markets"][0]["volume"],
                payload=snap, raw_json=json.dumps(self.sample_markets()),
            )
            rows = db.polymarket_snapshots()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["payload"]["markets"][0]["yes_probability"], 68.0)


if __name__ == "__main__":
    unittest.main()
