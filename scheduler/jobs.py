"""定时任务主流程：采集 -> 评分 -> AI解读 -> 报告 -> 提醒 -> 落库。"""
from __future__ import annotations

import json
import time
from datetime import date, datetime, timezone

from analysis.ai_interpreter import generate_analysis
from analysis.data_cleaner import age_days, change_by_days, pct_change
from analysis.macro_score import compute_score
from alerts.alert_rules import evaluate, send_alerts
from alerts.crt_chart import build_crt_chart
from alerts.message_templates import render_alert, render_daily_report
from alerts.notifier import channel_status, notify, notify_photo
from config import SERIES
from data.calendar import format_calendar, upcoming_events
from data.cot import collect as collect_cot
from data.crt import collect as collect_crt
from data.dxy import collect as collect_dxy
from data.etf import collect as collect_etf
from data.fedwatch import change_pp, format_snapshot
from data.fedwatch_auto import collect as collect_fedwatch
from data.fomc import collect as collect_fomc
from data.fred import collect as collect_fred
from data.gex import collect as collect_gex
from data.macro_auto import collect as collect_macro
from data.polymarket import collect as collect_polymarket
from data.technical import collect as collect_technical
from database.models import Database

RATE_SERIES = {"DFII10", "DGS2", "DGS10", "DFF", "T10YIE"}
MACRO_KEYS = ("CPI_YOY", "CORE_CPI_YOY", "NFP_CHG", "PCEPI", "PCEPILFE", "ICSA")
GOLD_TECH_SYMBOLS = {"GC=F", "XAUUSD", "XAUUSD=X", "OANDA:XAUUSD", "xau"}


def _snapshot_time(value) -> int | None:
    """Parse an ISO timestamp or epoch value into whole seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp())


def _crt_is_current_hour(latest_crt: dict, *, now_ts: int | float | None = None) -> bool:
    """Only allow a CRT that closes on the just-finished UTC hour.

    A stale but valid snapshot (e.g. the last bar before a weekend closure)
    must not be re-pushed every hour after the market reopens. The scheduled
    run happens at hh:01, so the expected P6 close is the current UTC hour.
    """
    payload = latest_crt.get("payload") if isinstance(latest_crt, dict) else {}
    candles = payload.get("candles") if isinstance(payload, dict) else None
    end_ts = None
    if candles:
        end_ts = _snapshot_time((candles[-1] or {}).get("end_ts")
                                or (candles[-1] or {}).get("time"))
    if end_ts is None and isinstance(latest_crt, dict):
        end_ts = _snapshot_time(latest_crt.get("as_of"))
    if end_ts is None:
        return False
    expected = (int(now_ts if now_ts is not None else time.time()) // 3600) * 3600
    return end_ts == expected


def _technical_row_key(row: dict) -> tuple[str, str]:
    """按报告日期排序；同一天用入库时间兜底。"""
    return (
        str(row.get("report_date") or row.get("as_of") or ""),
        str(row.get("created_at") or ""),
    )


def prefer_fresh_gold_technical(rows: list[dict]) -> list[dict]:
    """黄金自动技术面按标的只保留最新一条；人工导入始终保留。

    XAUS 与 Yahoo 同为自动来源，按报告日期比较新鲜度，避免旧的 XAUS 快照
    把更新的 Yahoo 报告压掉；日期相同时优先 XAUS。这样日报不会再并列展示
    同一标的的多天旧报告。
    """
    kept: list[dict] = []
    gold_auto: dict[str, list[dict]] = {}
    for row in rows:
        source = str(row.get("source") or "")
        is_auto = not source.lower().startswith("manual")
        if row.get("symbol") in GOLD_TECH_SYMBOLS and is_auto:
            gold_auto.setdefault(str(row["symbol"]), []).append(row)
        else:
            kept.append(row)
    for group in gold_auto.values():
        newest = max(
            group,
            key=lambda row: (
                *_technical_row_key(row),
                1 if str(row.get("source") or "").startswith("XAUS") else 0,
            ),
        )
        kept.append(newest)
    kept.sort(key=_technical_row_key, reverse=True)
    return kept


# ---- 采集 ----
def collect_all(db: Database) -> dict:
    """运行全部免费采集器；单个来源失败不影响其他来源。"""
    summary: dict[str, dict] = {}
    try:
        summary.update(collect_fred(db))
    except Exception as exc:  # noqa: BLE001
        summary["FRED"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    collectors = (
        ("DXY", collect_dxy),
        ("FedWatch", collect_fedwatch),
        ("Polymarket", collect_polymarket),
        ("BLS", collect_macro),
        ("COT", collect_cot),
        ("WGC_ETF", collect_etf),
        ("FOMC", collect_fomc),
        ("Technical", collect_technical),
        ("GEX", collect_gex),
        ("CRT", collect_crt),
    )
    for name, func in collectors:
        try:
            result = func(db)
            result.setdefault("ok", True)
            summary[name] = result
        except Exception as exc:  # noqa: BLE001 - 单源失败不阻断日报
            summary[name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    try:
        db.prune_history()
    except Exception as exc:  # noqa: BLE001 - 清理失败不影响本次报告
        summary["Prune"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return summary


def describe_collection(summary: dict) -> str:
    """生成跨数据源的采集日志。"""
    lines = []
    for name, result in summary.items():
        if not result.get("ok"):
            lines.append(f"  [FAIL] {name}: {result.get('error')}")
            continue
        parts = [f"[OK] {name}"]
        if result.get("source"):
            parts.append(f"[{result['source']}]")
        for key, label in (("fetched", "抓取"), ("saved", "写入"),
                           ("snapshots", "快照"), ("weeks", "周"),
                           ("documents", "文件"), ("reports", "报告"),
                           ("high", "高"), ("low", "低")):
            if result.get(key) is not None:
                parts.append(f"{label} {result[key]}")
        if isinstance(result.get("series"), dict):
            parts.append(f"{len(result['series'])} 个序列")
        latest = result.get("latest")
        if isinstance(latest, dict):
            if latest.get("date"):
                parts.append(f"最新 {latest['date']}")
            if latest.get("value") is not None:
                parts.append(f"= {latest['value']}")
            if latest.get("cut") is not None:
                parts.append(f"降息 {latest['cut']}% / 加息 {latest.get('hike')}%")
            if latest.get("symbol"):
                parts.append(f"{latest['symbol']} {latest.get('bias', '')}")
            if latest.get("close") is not None:
                price_label = ("盘中价" if latest.get("bar_status") == "未收盘/盘中近似"
                               else "收盘")
                parts.append(f"{price_label} {latest['close']}")
            if latest.get("scenario"):
                parts.append(f"情景 {latest['scenario']}")
        lines.append("  " + " ".join(parts))
    return "\n".join(lines)


# ---- 市场快照 ----
def build_market(db: Database) -> tuple[dict, dict]:
    """从数据库构造市场快照与评分输入。"""
    market: dict = {}
    inputs: dict = {}

    for series_id, meta in SERIES.items():
        rows = db.observations(series_id, limit=400)
        if not rows:
            continue
        latest = rows[0]
        change = change_by_days(rows, days=5)
        delta = change["delta"] if change else None
        stale = age_days(latest["date"]) > meta["stale_days"]
        label = meta.get("change_label", "5日")
        if series_id in RATE_SERIES:
            change_text = f"{label} {delta * 100:+.1f} bp" if delta is not None else ""
        elif delta is not None and abs(delta) >= 1000:
            change_text = f"{label} {delta:+,.0f}"
        else:
            change_text = f"{label} {delta:+.2f}" if delta is not None else ""
        info = {
            "value": float(latest["value"]), "date": latest["date"],
            "delta": delta, "change_text": change_text, "stale": stale,
        }
        if series_id in ("DTWEXBGS", "DXY"):
            info["pct"] = pct_change(change)
        market[series_id] = info

    real = market.get("DFII10")
    if real:
        inputs["real_rate"] = {
            "delta_bp": (real.get("delta") or 0.0) * 100,
            "as_of": real["date"], "stale": real["stale"],
        }
    # 用户优先关注 ICE DXY；缺失时回退到 FRED 美元广义指数
    dollar, dollar_source = market.get("DXY"), "DXY"
    if not dollar or dollar.get("pct") is None:
        dollar, dollar_source = market.get("DTWEXBGS"), "DTWEXBGS"
    if dollar and dollar.get("pct") is not None:
        inputs["dollar"] = {
            "pct": dollar["pct"], "as_of": dollar["date"],
            "stale": dollar["stale"], "source": dollar_source,
        }

    fed = change_pp(db.fedwatch_snapshots(), days=7)
    market["fedwatch"] = {"text": format_snapshot(fed), **(fed or {})}
    if fed:
        inputs["fed_policy"] = {
            "change_pp": fed["change_pp"], "dovish_pp": fed.get("dovish_pp"),
            "as_of": fed["as_of"], "stale": False,
        }

    poly_rows = db.polymarket_snapshots(limit=1)
    if poly_rows:
        market["polymarket"] = poly_rows[0].get("payload") or {}

    events = []
    for row in db.events(limit=50):
        raw_surprise = float(row["actual"]) - float(row["expected"])
        direction = str(row.get("direction") or "normal")
        # 初请失业金等数据：数值高于预期意味着就业走弱，对黄金反而偏多
        surprise = -raw_surprise if direction == "inverse" else raw_surprise
        events.append({
            "name": row["event_name"], "actual": row["actual"],
            "expected": row["expected"], "previous": row.get("previous"),
            "release_date": row["release_date"], "scale": row["scale"],
            "direction": direction, "source": row.get("source"),
            "surprise": round(surprise, 4),
            "stale": age_days(row["release_date"]) > 20,
        })
    market["events"] = [
        {k: e[k] for k in ("name", "actual", "expected", "release_date", "surprise")}
        for e in events
    ]
    fresh_events = [e for e in events if not e["stale"]]
    if fresh_events:
        inputs["econ_data"] = fresh_events

    flows = []
    seen: set[str] = set()
    all_flows = db.flows(limit=200)
    for row in all_flows:
        kind = row["flow_type"]
        if kind in seen:
            continue
        seen.add(kind)
        same_type = [f for f in all_flows if f["flow_type"] == kind]
        earlier = same_type[1] if len(same_type) > 1 else None
        change = row["value"] - earlier["value"] if earlier else 0.0
        label = {"COT": "COT净多头", "ETF": "黄金ETF持仓"}.get(kind, kind)
        text = (f"变化 {change:+,.0f}（截至 {row['as_of_date']}）" if earlier
                else f"最新值 {row['value']:,.0f}（截至 {row['as_of_date']}，暂无历史对比）")
        detail = {}
        if row.get("raw_json"):
            try:
                detail = json.loads(row["raw_json"])
            except (TypeError, ValueError):
                detail = {}
        flows.append({
            "name": label, "change": change, "scale": row["scale"],
            "as_of": row["as_of_date"], "stale": age_days(row["as_of_date"]) > 30,
            "text": text, "source": row.get("source"), "detail": detail,
        })
    market["flows"] = flows
    fresh_flows = [f for f in flows if not f["stale"] and f["change"] != 0.0]
    if fresh_flows:
        inputs["flows"] = fresh_flows

    macro = []
    for key in MACRO_KEYS:
        item = market.get(key)
        if not item:
            continue
        meta = SERIES[key]
        macro.append({
            "key": key, "name": meta["name"], "unit": meta["unit"],
            "value": item["value"], "date": item["date"],
            "change_text": item["change_text"], "stale": item["stale"],
            "agency": meta.get("agency", ""),
        })
    market["macro"] = macro

    docs = db.fomc_documents(limit=8)
    market["fomc"] = {
        "next_meeting": (fed or {}).get("meeting_date", ""),
        "documents": docs,
    }
    # 技术面 / GEX / CRT 只作为报告上下文展示，不参与宏观评分
    market["technical"] = prefer_fresh_gold_technical(db.technical_reports(limit=12))
    market["gex"] = db.gex_snapshots(limit=8)
    crt_rows = db.crt_snapshots(limit=8)
    # 旧版三根快照没有完整 6 根结构，优先展示可用的六根（截图也依赖它）
    six_candle = [
        row for row in crt_rows
        if len((row.get("payload") or {}).get("candles") or []) >= 6
    ]
    market["crt"] = six_candle or crt_rows
    market["calendar"] = upcoming_events(hours=24)
    return market, inputs


def demo_market() -> tuple[dict, dict]:
    """无密钥时的演示数据：用于本地查看完整报告格式。"""
    today = date.today().isoformat()
    market = {
        "DFII10": {"value": 1.85, "date": today, "delta": -0.12,
                   "change_text": "5日 -12.0 bp", "stale": False},
        "DGS2": {"value": 3.55, "date": today, "delta": -0.08,
                 "change_text": "5日 -8.0 bp", "stale": False},
        "DGS10": {"value": 4.12, "date": today, "delta": -0.05,
                  "change_text": "5日 -5.0 bp", "stale": False},
        "DTWEXBGS": {"value": 120.4, "date": today, "delta": -0.85, "pct": -0.70,
                     "change_text": "5日 -0.85", "stale": False},
        "DXY": {"value": 99.8, "date": today, "delta": -0.62, "pct": -0.62,
                "change_text": "5日 -0.62", "stale": False},
        "fedwatch": {"text": "下次会议降息概率 68.0%（较 7 天前 鹰鸽净变化 上升 10.0 个百分点）",
                     "cut_probability": 68.0, "change_pp": 10.0, "dovish_pp": 10.0,
                     "metric_pp": 10.0, "metric_name": "鹰鸽净变化",
                     "compared_with": "7天前", "as_of": today},
        "polymarket": {
            "source": "Polymarket 公开预测市场（Gamma API）",
            "as_of": f"{today}T08:00:00+00:00",
            "markets": [{
                "question": "美联储下次会议降息 25bp?", "label": "Yes",
                "yes_probability": 68.0, "volume": 1250000.0,
                "end_date": "", "url": "",
            }],
            "text": "美联储下次会议降息 25bp?: Yes 68.0%",
            "disclaimer": "Polymarket 赔率为公开预测市场定价，非官方利率数据；仅作报告上下文，不构成交易信号。",
        },
        "events": [{"name": "CPI 同比", "actual": 2.7, "expected": 2.8,
                     "release_date": today, "surprise": -0.1}],
        "flows": [{"name": "COT净多头", "change": 18000, "scale": 30000,
                   "text": f"变化 +18,000（截至 {today}）", "stale": False}],
        "macro": [
            {"name": "CPI同比", "value": 2.7, "unit": "%", "date": today,
             "change_text": "月度变化 -0.10", "stale": False},
            {"name": "初请失业金人数", "value": 203.0, "unit": "千人", "date": today,
             "change_text": "周度变化 +2,000", "stale": False},
        ],
        "fomc": {
            "next_meeting": "",
            "documents": [{"doc_type": "Statement", "doc_date": today,
                           "title": f"FOMC Statement {today}",
                           "url": "https://www.federalreserve.gov/"}],
        },
        "technical": [{
            "source": "Yahoo Finance 公开行情 + 本地规则计算",
            "symbol": "GC=F", "label": "COMEX黄金期货", "report_date": today,
            "as_of": today, "bias": "偏多", "close": 3623.5,
            "summary": f"日线偏多：收盘 3623.50，RSI14 58.2；MACD 柱 +12.40；支撑 3560.00 / 3520.00，阻力 3680.00 / 3720.00。",
            "disclaimer": "本地自算技术面，数据来自 Yahoo Finance 公开行情；非 Trading Central 官方研报，不构成投资建议。",
        }],
        "gex": [
            {
                "source": "Cboe 免费延迟期权报价（本地 GEX 估算）",
                "symbol": "GLD", "as_of_date": today, "spot": 322.87,
                "net_gex": 185_000_000, "gamma_flip": 318.4,
                "call_wall": 330.0, "put_wall": 315.0, "regime": "正Gamma",
                "summary": "净GEX +185M/1%，flip 318.40，现价高于 flip 1.40%；上涨中卖出对冲（压涨），下跌中买入对冲（托底）。",
                "payload": {
                    "label": "GLD 黄金ETF代理", "as_of": today, "spot": 322.87,
                    "net_gex": 185_000_000, "gamma_flip": 318.4,
                    "call_wall": 330.0, "put_wall": 315.0, "regime": "正Gamma",
                    "hedging_pressure": "上涨中卖出对冲（压涨），下跌中买入对冲（托底）",
                    "distance_pct": 1.4, "summary": "净GEX +185M/1%，flip 318.40，现价高于 flip 1.40%；上涨中卖出对冲（压涨），下跌中买入对冲（托底）。",
                    "gex_map": [],
                    "disclaimer": "GEX 基于 Cboe 免费延迟期权报价与本地 Black-Scholes 估算，未包含真实交易方向与做市商库存，非交易信号。",
                },
            },
            {
                "source": "Cboe 免费延迟期权报价（本地 GEX 估算）",
                "symbol": "SPY", "as_of_date": today, "spot": 585.2,
                "net_gex": -240_000_000, "gamma_flip": 592.1,
                "call_wall": 600.0, "put_wall": 575.0, "regime": "负Gamma",
                "summary": "净GEX -240M/1%，flip 592.10，现价低于 flip 1.16%；上涨中买入对冲（助推），下跌中卖出对冲（杀跌）。",
                "payload": {
                    "label": "SPY 大盘风险偏好", "as_of": today, "spot": 585.2,
                    "net_gex": -240_000_000, "gamma_flip": 592.1,
                    "call_wall": 600.0, "put_wall": 575.0, "regime": "负Gamma",
                    "hedging_pressure": "上涨中买入对冲（助推），下跌中卖出对冲（杀跌）",
                    "distance_pct": -1.16, "summary": "净GEX -240M/1%，flip 592.10，现价低于 flip 1.16%；上涨中买入对冲（助推），下跌中卖出对冲（杀跌）。",
                    "gex_map": [],
                    "disclaimer": "GEX 基于 Cboe 免费延迟期权报价与本地 Black-Scholes 估算，未包含真实交易方向与做市商库存，非交易信号。",
                },
            },
        ],
        "crt": [{
            "source": "TradingView 公开行情（1H CRT）",
            "symbol": "XAUUSD", "as_of": f"{today}T10:00:00+00:00",
            "timeframe": "1h", "current_close": 3605.80,
            "current_high": 3620.50, "current_low": 3580.20,
            "range_high": 3610.00, "range_low": 3568.00,
            "prev_high": 3607.00, "prev_low": 3578.00, "equilibrium": 3592.50,
            "sweep_high": 3607.00, "sweep_low": 3578.00,
            "dist_high_to_resistance": -13.50, "dist_low_to_support": 2.20,
            "sweep_side": "高", "swept_prev_high": True, "swept_prev_low": False,
            "p6_high": 3620.50, "p6_low": 3580.20, "p6_open": 3598.00,
            "p6_close": 3605.80,
            "signal_index": 5, "signal_label": "P5",
            "signal_open": 3604.00, "signal_high": 3607.00,
            "signal_low": 3578.00, "signal_close": 3598.00,
            "swept_high": True, "swept_low": False, "swept_side": "高",
            "open_in_wick": True, "close_in_wick": True,
            "reclaimed_wick": True,
            "reclaim_text": "开盘 3598.00 在信号根区间内；收盘收回 P5 影线内（3578.00~3607.00）",
            "p6_sweep_side": "高", "p6_swept_range_high": True,
            "p6_swept_range_low": False, "p6_reclaimed_range": True,
            "dist_p6_high_to_signal_high": 13.50, "dist_p6_low_to_signal_low": 2.20,
            "dist_p6_open_to_signal_high": -9.00, "dist_p6_open_to_signal_low": 20.00,
            "dist_p6_high_to_range_high": 13.50, "dist_p6_low_to_range_low": 2.20,
            "crt_valid": True, "rule_version": 4,
            "h4_required": False, "h4_available": None, "h4_confirmed": None,
            "h4_end_ts": None, "h4_time": None, "h4_open": None,
            "h4_high": None, "h4_low": None, "h4_close": None,
            "h4_swept_high": False, "h4_swept_low": False,
            "h4_swept_side": None, "h4_close_in_range": False,
            "h4_reason": None,
            "scenario": "P6 扫 P5 高点后收回该根影线内 · CRT 成立 · 偏空反转确认",
            "bias": "偏空", "target": 3578.00, "stop_ref": 3620.50,
            "summary": f"P1-P5 背景区间 高 3610.00 / 低 3568.00；"
                       f"信号根 P5 高 3607.00 / 低 3578.00；"
                       f"P6 扫 P5 高点（高 3620.50 / 低 3580.20 / 开 3598.00 / 收 3605.80），"
                       f"开盘在信号根区间内；收盘收回 P5 影线内（3578.00~3607.00）；"
                       f"情景 P6 扫 P5 高点后收回该根影线内 · CRT 成立 · 偏空反转确认（偏空）。",
            "payload": {
                "label": "现货黄金 XAUUSD", "as_of": f"{today}T10:00:00+00:00",
                "candles": [
                    {"time": f"{today}T05:00:00+00:00", "open": 3580.0,
                     "high": 3610.0, "low": 3575.4, "close": 3590.0},
                    {"time": f"{today}T06:00:00+00:00", "open": 3590.0,
                     "high": 3608.0, "low": 3568.0, "close": 3595.0},
                    {"time": f"{today}T07:00:00+00:00", "open": 3595.0,
                     "high": 3605.0, "low": 3572.0, "close": 3600.0},
                    {"time": f"{today}T08:00:00+00:00", "open": 3600.0,
                     "high": 3609.0, "low": 3580.0, "close": 3604.0},
                    {"time": f"{today}T09:00:00+00:00", "open": 3604.0,
                     "high": 3607.0, "low": 3578.0, "close": 3598.0},
                    {"time": f"{today}T10:00:00+00:00", "open": 3598.0,
                     "high": 3620.5, "low": 3580.2, "close": 3605.8},
                ],
            },
        }],
        "calendar": [],
    }
    inputs = {
        "fed_policy": {"change_pp": 10.0, "dovish_pp": 10.0, "stale": False},
        "real_rate": {"delta_bp": -12.0, "stale": False},
        "dollar": {"pct": -0.62, "source": "DXY", "stale": False},
        "econ_data": [{"name": "CPI 同比", "surprise": -0.1, "scale": 0.3, "stale": False}],
        "flows": [{"name": "COT净多头", "change": 18000, "scale": 30000, "stale": False}],
    }
    return market, inputs


# ---- 主流程 ----
def run_once(db: Database | None = None, *, dry_run: bool = False, send: bool = False,
             demo: bool = False, collect_data: bool = True,
             sync_only: bool = False) -> dict:
    db = db or Database()
    db.init_schema()

    if demo:
        market, inputs = demo_market()
        collection = {}
    else:
        collection = collect_all(db) if collect_data else {}
        if collection:
            print("[collect] 采集结果：\n" + describe_collection(collection))
        market, inputs = build_market(db)

    if sync_only:
        return {"collection": collection, "synced": True}
    if not collection:
        print("[collect] 本次跳过联网采集，仅使用本地缓存（--no-collect）")

    score = compute_score(inputs)
    analysis = generate_analysis(score, market)
    report = render_daily_report(score, analysis, market)
    print("\n" + report + "\n")

    crt_rows = market.get("crt") or []
    # 只看最新一条 CRT 快照；历史窗口里旧的成立快照不能触发本次推送
    latest_crt = crt_rows[0] if crt_rows else {}
    latest_payload = latest_crt.get("payload") or {}
    crt_valid = bool(
        latest_crt.get("crt_valid")
        if latest_crt.get("crt_valid") is not None
        else latest_payload.get("crt_valid")
    )
    crt_fresh = _crt_is_current_hour(latest_crt)
    result = {"score": score, "analysis": analysis, "report": report, "sent": [],
              "collection": collection, "crt_valid": crt_valid,
              "crt_fresh": crt_fresh}

    if demo or dry_run:
        return result

    previous_reports = db.reports(limit=2)
    previous = None
    if len(previous_reports) > 1:
        prev_payload = previous_reports[1].get("payload", {})
        previous = _score_from_payload(prev_payload)
    db.save_report(score.total, score.bias, {"score": score.as_dict(), "market": market,
                                             "analysis": analysis})

    if send:
        if not crt_valid:
            print("[notify] CRT 未成立，本次保持静默（不推送日报/图表/提醒）。")
            return result
        if not crt_fresh:
            as_of = latest_crt.get("as_of") or "未知"
            print(f"[notify] CRT 快照 {as_of} 不是刚收线的 1H K 线，"
                  "本次保持静默，避免重复推送旧信号。")
            return result
        delivered, channel = notify(report, title="XAUUSD 宏观日报")
        if delivered:
            result["sent"].append(f"daily_report({channel})")
            alerts = evaluate(score, previous, market)

            def _send_alert(title: str, body: str) -> bool:
                ok, _ = notify(render_alert("alert", title, body), title=title)
                return ok

            result["sent"] += send_alerts(alerts, db, _send_alert)

            # 执行提醒后附 6 根 1H K 线截图；失败不影响文本报告与提醒
            try:
                chart = build_crt_chart(market)
            except Exception as exc:  # noqa: BLE001
                chart = None
                print(f"[chart] 6 根 1H 截图生成失败: {exc}")
            if chart:
                photo_ok, photo_channel = notify_photo(chart, title="1H CRT K线")
                if photo_ok:
                    result["sent"].append(f"crt_chart({photo_channel})")
        else:
            print(f"[notify] 推送通道不可用（{channel or channel_status()}），跳过全部推送。"
                  "配置 Telegram Bot 或设置 NTFY_TOPIC 即可启用")
    return result


def _score_from_payload(payload: dict):
    from analysis.macro_score import ScoreResult, Signal
    try:
        raw = payload["score"]
        signals = [Signal(**s) for s in raw.get("signals", [])]
        return ScoreResult(
            total=float(raw["total"]), bias=str(raw["bias"]),
            confidence=float(raw.get("confidence", 0)), signals=signals,
            warnings=list(raw.get("warnings", [])), sufficient=bool(raw.get("sufficient")),
        )
    except (KeyError, TypeError, ValueError):
        return None
