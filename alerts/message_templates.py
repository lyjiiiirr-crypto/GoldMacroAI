"""Telegram 消息模板（HTML parse_mode）。"""
from __future__ import annotations

import html
import re
from datetime import datetime, timedelta, timezone

from analysis.gold_bias import DISCLAIMER, bias_label, score_bar
from analysis.tech_gex_fusion import fuse, gex_bias
from config import CHINA_TIMEZONE_OFFSET_HOURS, SERIES
from data.crt import p6_vs_candles

ESC = html.escape


GEX_SYMBOL_LABELS = {
    "GLD": "GLD 黄金ETF代理",
    "SPY": "SPY 大盘风险偏好",
}


def render_gex_lines(gex: list[dict], *, limit: int = 2) -> list[str]:
    """渲染 GEX / Gamma flip 摘要，日报与 /gex 命令共用。"""
    lines = ["<b>GEX / Gamma 翻转点（延迟近似）</b>"]
    if not gex:
        lines.append("  - 暂无 GEX 数据（运行 --sync-only 或 --import-gex 导入）")
        return lines
    for row in gex[:limit]:
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        symbol = str(row.get("symbol") or payload.get("symbol") or "")
        label = payload.get("label") or GEX_SYMBOL_LABELS.get(symbol, symbol)
        as_of = row.get("as_of_date") or payload.get("as_of") or ""
        regime = row.get("regime") or payload.get("regime") or ""
        bias = gex_bias(row)
        head = (
            f"- {ESC(str(label))}（{ESC(str(as_of))}）：{ESC(str(regime))} "
            f"<b>{bias['icon']}{ESC(bias['label'])}</b>"
        )
        lines.append(head)
        lines.append("  " + ESC(bias["reason"]))
        spot = row.get("spot") if row.get("spot") is not None else payload.get("spot")
        flip = row.get("gamma_flip") if row.get("gamma_flip") is not None else payload.get("gamma_flip")
        call_wall = row.get("call_wall") if row.get("call_wall") is not None else payload.get("call_wall")
        put_wall = row.get("put_wall") if row.get("put_wall") is not None else payload.get("put_wall")
        bits = []
        if spot is not None:
            bits.append(f"现价 {float(spot):.2f}")
        if flip is not None:
            bits.append(f"flip {float(flip):.2f}")
        if call_wall is not None:
            bits.append(f"Call墙 {float(call_wall):.2f}")
        if put_wall is not None:
            bits.append(f"Put墙 {float(put_wall):.2f}")
        if bits:
            lines.append("  " + ESC("；".join(bits)))
    return lines


def render_fusion_lines(fusion: dict) -> list[str]:
    """渲染「技术面 × GEX 融合方向」结论（日报 /report 共用）。"""
    direction = str(fusion.get("direction") or "中性震荡")
    icon = {"偏多": "🟢", "偏空": "🔴", "中性震荡": "⚪"}.get(direction, "⚪")
    score = fusion.get("score")
    strength = fusion.get("strength") or ""
    lines = ["<b>技术面 × GEX 融合方向（延迟近似，未回测）</b>"]
    conclusion = f"- 结论：<b>{icon} {ESC(direction)}</b>"
    if score is not None:
        conclusion += f"（融合分 {float(score):+.2f}，强度 {ESC(str(strength))}）"
    lines.append(conclusion)
    if fusion.get("reason"):
        lines.append("  " + ESC(str(fusion["reason"])))
    return lines


def _crt_p6_view(row: dict) -> dict:
    """取 CRT 快照的 P6/信号根视图；旧规则快照缺 rule_version 时用 6 根重算。"""
    data = row.get("payload") if isinstance(row.get("payload"), dict) else {}

    def pick(key, default=None):
        value = row.get(key)
        return value if value is not None else data.get(key, default)

    view = {
        "label": pick("label") or row.get("symbol") or "",
        "as_of": pick("as_of"),
        "scenario": pick("scenario") or "待确认",
        "bias": pick("bias") or "中性",
        "target": pick("target"),
        "stop_ref": pick("stop_ref"),
        "summary": pick("summary"),
        "range_high": pick("range_high", pick("prev_high")),
        "range_low": pick("range_low", pick("prev_low")),
        "equilibrium": pick("equilibrium"),
        "crt_valid": pick("crt_valid"),
    }
    for key in (
        "p6_high", "p6_low", "p6_open", "p6_close",
        "signal_index", "signal_label", "signal_open", "signal_high",
        "signal_low", "signal_close", "swept_high", "swept_low", "swept_side",
        "open_in_wick", "close_in_wick", "reclaimed_wick", "reclaim_text",
        "dist_p6_high_to_signal_high", "dist_p6_low_to_signal_low",
        "dist_p6_open_to_signal_high", "dist_p6_open_to_signal_low",
        "h4_required", "h4_available", "h4_confirmed", "h4_end_ts", "h4_time",
        "h4_open", "h4_high", "h4_low", "h4_close", "h4_swept_high",
        "h4_swept_low", "h4_swept_side", "h4_close_in_range", "h4_reason",
    ):
        view[key] = pick(key)
    if view["p6_high"] is None:
        view["p6_high"] = pick("current_high")
    if view["p6_low"] is None:
        view["p6_low"] = pick("current_low")
    if view["p6_open"] is None:
        view["p6_open"] = pick("current_open")
    if view["p6_close"] is None:
        view["p6_close"] = pick("current_close")

    version = pick("rule_version")
    try:
        view["legacy"] = version is None or float(version) < 4
    except (TypeError, ValueError):
        view["legacy"] = True
    if view["legacy"]:
        candles = pick("candles") or []
        if len(candles) >= 6:
            try:
                computed = p6_vs_candles(candles[-6:])
            except (TypeError, ValueError, KeyError):
                computed = None
            if computed:
                for key in (
                    "range_high", "range_low", "p6_high", "p6_low", "p6_open", "p6_close",
                    "signal_index", "signal_label", "signal_open", "signal_high",
                    "signal_low", "signal_close", "swept_high", "swept_low",
                    "swept_side", "open_in_wick", "close_in_wick",
                    "reclaimed_wick", "reclaim_text",
                    "dist_p6_high_to_signal_high", "dist_p6_low_to_signal_low",
                    "dist_p6_open_to_signal_high", "dist_p6_open_to_signal_low",
                    "h4_required", "h4_available", "h4_confirmed", "h4_end_ts",
                    "h4_time", "h4_open", "h4_high", "h4_low", "h4_close",
                    "h4_swept_high", "h4_swept_low", "h4_swept_side",
                    "h4_close_in_range", "h4_reason",
                ):
                    if view[key] is None:
                        view[key] = computed[key]
                # 旧规则的情景/方向与新规则冲突，以重算结果为准
                view["scenario"] = computed["p6_scenario"]
                view["bias"] = computed["p6_bias"]
                view["target"] = computed["p6_target"]
                view["stop_ref"] = computed["p6_stop_ref"]
                view["crt_valid"] = computed["crt_valid"]
                view["legacy"] = False
    return view


def _p6_sweep_text(view: dict) -> str:
    """供 /crt 与执行提醒共用的逐根扫荡描述。"""
    label = view.get("signal_label") or "P1-P5 任一 K 线"
    swept_high = bool(view.get("swept_high"))
    swept_low = bool(view.get("swept_low"))
    if swept_high and swept_low:
        return f"同时扫过 {ESC(str(label))} 高低点"
    if swept_high:
        return f"扫过 {ESC(str(label))} 高点"
    if swept_low:
        return f"扫过 {ESC(str(label))} 低点"
    if view.get("legacy"):
        return "旧版快照，扫荡状态未记录"
    return "未扫过 P1-P5 任一 K 线高低点"


def _p6_open_text(view: dict) -> str:
    """供 /crt 与执行提醒共用的 P6 开盘位置描述。"""
    if view.get("open_in_wick") is True:
        return "开盘在信号根区间内"
    if view.get("open_in_wick") is False:
        return "开盘在信号根区间外（CRT 不成立）"
    if view.get("legacy"):
        return "旧版快照，开盘位置未记录"
    return "开盘位置未记录"


def _h4_confirmation_text(view: dict) -> str | None:
    """非相邻信号根（P1~P4）的上一根 H4 扫荡收回确认摘要。"""
    if not view.get("h4_required"):
        return None

    def fmt(value) -> str:
        try:
            return f"{float(value):.2f}"
        except (TypeError, ValueError):
            return "—"

    stamp = str(view.get("h4_time") or "")
    clock = stamp[11:16] + "Z" if len(stamp) >= 16 else "未知时刻"
    head = (
        f"上一根 H4（{ESC(clock)} 收线）高 {fmt(view.get('h4_high'))}"
        f" / 低 {fmt(view.get('h4_low'))}"
    )
    if view.get("h4_confirmed") is True:
        side = ESC(str(view.get("h4_swept_side") or ""))
        return f"{head}：P6 已扫 H4 {side}点并收在 H4 区间内 · H4 确认"
    reason = ESC(str(view.get("h4_reason") or "H4 未扫过并收回"))
    return f"{head}：{reason} · H4 未确认，CRT 不成立"


def render_crt_lines(crt: list[dict], *, limit: int = 2) -> list[str]:
    """渲染 1H CRT 六根结构摘要（/crt 命令用，日报在执行提醒中引用）。"""
    lines = ["<b>1H CRT 六根结构（每小时整点收线，近似）</b>"]
    if not crt:
        lines.append("  - 暂无 CRT 数据（运行 --sync-only 或 --import-crt 导入）")
        return lines

    def num(value, fallback: str = "—") -> str:
        try:
            return f"{float(value):.2f}"
        except (TypeError, ValueError):
            return fallback

    def signed(value) -> str:
        try:
            return f"{float(value):+.2f}"
        except (TypeError, ValueError):
            return "—"

    for row in crt[:limit]:
        view = _crt_p6_view(row)
        as_of = str(view["as_of"] or "")[:16]
        lines.append(
            f"- {ESC(str(view['label']))}（{ESC(as_of)}）："
            f"{ESC(str(view['scenario']))}（{ESC(str(view['bias']))}）"
        )
        lines.append(
            f"  P1-P5 背景区间 高 {num(view['range_high'])} / 低 {num(view['range_low'])}"
        )
        if view["signal_label"]:
            lines.append(
                f"  信号根 {ESC(str(view['signal_label']))}（最靠近 P6）："
                f"高 {num(view['signal_high'])} / 低 {num(view['signal_low'])} / "
                f"收 {num(view['signal_close'])}"
            )
        h4_text = _h4_confirmation_text(view)
        if h4_text:
            lines.append("  " + h4_text)
        lines.append(
            f"  P6 高 {num(view['p6_high'])}（距信号根高点 "
            f"{signed(view['dist_p6_high_to_signal_high'])} 点）/ "
            f"低 {num(view['p6_low'])}（距信号根低点 "
            f"{signed(view['dist_p6_low_to_signal_low'])} 点）：{_p6_sweep_text(view)}"
        )
        lines.append(
            f"  P6 开盘 {num(view['p6_open'])}（距信号根低点 "
            f"{signed(view['dist_p6_open_to_signal_low'])} 点）：{_p6_open_text(view)}"
        )
        lines.append(
            f"  P6 收盘 {num(view['p6_close'])}："
            f"{ESC(str(view['reclaim_text'] or view.get('p6_reclaim_text') or '收回状态未记录'))}；"
            f"CRT {'成立' if view['crt_valid'] else '未成立'}"
        )
        refs = []
        if view["target"] is not None:
            refs.append(f"目标 {num(view['target'])}")
        if view["stop_ref"] is not None:
            refs.append(f"失效参考 {num(view['stop_ref'])}")
        if refs:
            lines.append("  结构参考：" + "；".join(refs))
        if view["summary"]:
            lines.append("  " + ESC(str(view["summary"])))
    return lines


def _beijing_clock(value) -> str:
    """把 UTC ISO 时间转成北京时间 HH:MM（用于标注 1H 收线时刻）。"""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(
            timezone(timedelta(hours=CHINA_TIMEZONE_OFFSET_HOURS))
        ).strftime("%H:%M")
    except (TypeError, ValueError):
        return str(value or "")[11:16]


def render_execution_lines(market: dict, fusion: dict | None = None,
                           macro_bias: str | None = None) -> list[str]:
    """交易执行提醒：1H 六根 CRT 结构定关键位，1H/15M LTF 参与 P6 扫荡。"""
    lines = ["<b>交易执行提醒（1H CRT 六根结构 → 1H/15M 执行）</b>"]

    def num(value, fallback: str = "—") -> str:
        try:
            return f"{float(value):.2f}"
        except (TypeError, ValueError):
            return fallback

    def signed(value) -> str:
        try:
            return f"{float(value):+.2f}"
        except (TypeError, ValueError):
            return "—"

    crt = market.get("crt") or []
    if crt:
        view = _crt_p6_view(crt[0])
        lines.append(
            f"- 1H 结构（北京 {ESC(_beijing_clock(view['as_of']))} 收线）："
            f"{ESC(str(view['scenario']))}（{ESC(str(view['bias']))}）"
        )
        background = (
            f"- P1-P5 背景区间：高 {num(view['range_high'])}"
            f" / 低 {num(view['range_low'])}"
        )
        if view["signal_label"]:
            background += (
                f"；信号根 {ESC(str(view['signal_label']))}（最靠近 P6，逐根判定）："
                f"高 {num(view['signal_high'])} / 低 {num(view['signal_low'])}"
            )
        h4_text = _h4_confirmation_text(view)
        if h4_text:
            background += "；" + h4_text
        lines.append(background)
        p6_text = (
            f"- P6 高低点距信号根边界：高点距该根高点 "
            f"{signed(view['dist_p6_high_to_signal_high'])} 点"
            f"（{'已扫过' if view['swept_high'] else '未扫过'}），"
            f"低点距该根低点 {signed(view['dist_p6_low_to_signal_low'])} 点"
            f"（{'已扫过' if view['swept_low'] else '未扫过'}）"
        )
        p6_text += (
            f"；P6 开盘 {num(view['p6_open'])}（距信号根低点 "
            f"{signed(view['dist_p6_open_to_signal_low'])} 点）：{_p6_open_text(view)}"
        )
        p6_text += (
            f"；P6 收盘 {num(view['p6_close'])}："
            f"{ESC(str(view['reclaim_text'] or view.get('p6_reclaim_text') or '收回状态未记录'))}；"
            f"CRT {'成立' if view['crt_valid'] else '未成立'}"
        )
        lines.append(p6_text)
        refs = []
        if view["target"] is not None:
            refs.append(f"目标 {num(view['target'])}")
        if view["stop_ref"] is not None:
            refs.append(f"失效参考 {num(view['stop_ref'])}")
        if refs:
            lines.append(
                "- 结构参考：" + "；".join(refs) + "（仅为结构位，非挂单建议）"
            )
    else:
        lines.append("- 1H CRT：暂无数据（运行 --sync-only 或 --import-crt 导入）")
        lines.append(
            "- 1H 结构：等待至少 6 根已收盘 1H K 线后逐根判断 P6 扫荡与收回"
        )

    if fusion and fusion.get("direction"):
        try:
            score_text = f"{float(fusion.get('score') or 0):+.2f}"
        except (TypeError, ValueError):
            score_text = "—"
        lines.append(
            f"- 融合方向：{ESC(str(fusion['direction']))}（{score_text}）"
            " → 与 1H 情景冲突时降级观望，先等结构确认"
        )
    lines.append(
        f"- 宏观（{macro_bias or '方向'}）≠ 入场信号；止损先行，单笔风险可控"
    )
    return lines


def _xau_bias_mark(bias: str) -> str:
    return {"偏多": "🟢偏多", "偏空": "🔴偏空"}.get(bias, "⚪中性")


def _polymarket_bias(question: str, probability) -> str:
    """按利率市场问法与 Yes 概率给出 XAUUSD 偏向（仅报告标注）。"""
    try:
        value = float(probability)
    except (TypeError, ValueError):
        return "中性"
    if value < 50:
        return "中性"
    text = str(question or "").lower()
    # 用单词边界，避免 "ease" 命中 "increase"（加息）这类子串误判
    dovish = re.search(
        r"\b(cut|cuts|cutting|ease|easing|lower|lowers|lowering|decrease|decreases|"
        r"decreasing|dovish)\b", text
    )
    hawkish = re.search(
        r"\b(hike|hikes|hiking|raise|raises|raising|increase|increases|increasing|hawkish)\b",
        text,
    )
    if dovish or any(key in text for key in ("降息", "宽松", "下调")):
        return "偏多"
    if hawkish or any(key in text for key in ("加息", "收紧", "上调")):
        return "偏空"
    return "中性"


def _macro_xau_bias(key: str, item: dict) -> str:
    """根据宏观数据的变化方向给出对 XAUUSD 的简化偏向（仅报告标注）。"""
    delta = item.get("delta") or item.get("pct") or 0.0
    pct = item.get("pct") or 0.0
    try:
        delta, pct = float(delta), float(pct)
    except (TypeError, ValueError):
        delta, pct = 0.0, 0.0
    if key in {"DFII10", "DGS2", "DGS10", "DXY", "DTWEXBGS", "DFF"}:
        if delta > 0 or pct > 0:
            return "偏空"
        if delta < 0 or pct < 0:
            return "偏多"
    if key == "T10YIE":
        if delta > 0:
            return "偏空"
        if delta < 0:
            return "偏多"
    return "中性"


def render_daily_report(score, analysis: dict, market: dict | None = None) -> str:
    market = market or {}
    lines = [
        "<b>📊 GOLD MACRO BOT · XAUUSD 宏观日报</b>",
        "",
        f"宏观方向：<b>{ESC(bias_label(score))}</b>",
        f"<b>{score.total:+.1f} / 100</b>  置信度 {score.confidence:.0%}",
        f"<code>{score_bar(score.total)}</code>",
        "",
        "<b>关键市场数据（对 XAUUSD 偏向）</b>",
    ]
    for series_id, label in (
        ("DFII10", "10Y实际收益率"), ("DXY", "DXY"),
        ("T10YIE", "10Y通胀预期"), ("DFF", "联邦基金利率"),
    ):
        item = market.get(series_id)
        if not item or item.get("value") is None:
            continue
        unit = SERIES[series_id]["unit"]
        direction = _macro_xau_bias(series_id, item)
        delta_text = f"（{item['change_text']}）" if item.get("change_text") else ""
        stale = " ⚠️过期" if item.get("stale") else ""
        lines.append(
            f"- {label} {item['value']:.2f}{unit}{delta_text} → XAUUSD {_xau_bias_mark(direction)}{stale}"
        )
    if not any(market.get(k) for k in SERIES):
        lines.append("- 暂无 FRED 数据（配置 FRED_API_KEY 后自动采集）")

    fed = market.get("fedwatch")
    lines += ["", "<b>美联储政策预期</b>"]
    if fed:
        dovish = fed.get("dovish_pp")
        if dovish is None:
            dovish = fed.get("change_pp") or 0.0
        try:
            fed_bias = "偏多" if float(dovish) > 0 else "偏空" if float(dovish) < 0 else "中性"
        except (TypeError, ValueError):
            fed_bias = "中性"
        lines.append(
            f"- {ESC(fed.get('text', '无 FedWatch 快照'))} → XAUUSD {_xau_bias_mark(fed_bias)}"
        )
    else:
        lines.append("- 无 FedWatch 快照（自动采集失败时可用 --import-fedwatch 录入）")

    poly = market.get("polymarket") or {}
    for item in (poly.get("markets") or [])[:2]:
        question = str(item.get("question") or "利率预测")
        probability = item.get("yes_probability")
        volume = item.get("volume")
        vol_text = ""
        try:
            if volume and float(volume) > 0:
                vol_text = f"，24h 成交额 ${float(volume):,.0f}"
        except (TypeError, ValueError):
            pass
        bias = _polymarket_bias(question, probability)
        prob_text = f"{float(probability):.1f}%" if probability is not None else "—"
        lines.append(
            f"- Polymarket「{ESC(question)}」Yes {prob_text}{vol_text}"
            f" → XAUUSD {_xau_bias_mark(bias)}"
        )

    events = market.get("events") or []
    if events:
        lines += ["", "<b>经济数据意外</b>"]
        for e in events[:3]:
            surprise = e.get("surprise") or 0.0
            try:
                surprise = float(surprise)
            except (TypeError, ValueError):
                surprise = 0.0
            name = str(e.get("name") or "")
            if "CPI" in name or "PCE" in name:
                bias = "偏多" if surprise < 0 else "偏空" if surprise > 0 else "中性"
            elif "失业" in name or "非农" in name or "NFP" in name:
                bias = "偏空" if surprise > 0 else "偏多" if surprise < 0 else "中性"
            else:
                bias = "中性"
            lines.append(
                f"- {ESC(e['name'])}：实际 {e['actual']}，预期 {e['expected']}"
                f" → XAUUSD {_xau_bias_mark(bias)}"
            )

    flows = market.get("flows") or []
    if flows:
        lines += ["", "<b>资金流向</b>"]
        for f in flows[:3]:
            try:
                change = float(f.get("change") or 0.0)
            except (TypeError, ValueError):
                change = 0.0
            bias = "偏多" if change > 0 else "偏空" if change < 0 else "中性"
            lines.append(
                f"- {ESC(f['name'])}：{f['text']} → XAUUSD {_xau_bias_mark(bias)}"
            )

    technical = market.get("technical") or []
    if technical:
        lines += ["", "<b>技术面（本地自算）</b>"]
        for report in technical[:2]:
            label = report.get("label") or report.get("symbol") or "技术面"
            as_of = report.get("as_of") or report.get("report_date") or ""
            payload = report.get("payload")
            payload_dict = payload if isinstance(payload, dict) else {}
            provisional = bool(
                report.get("provisional") or payload_dict.get("provisional")
            )
            status = "，未收盘/盘中近似" if provisional else ""
            head = (f"- {ESC(str(label))}（{ESC(str(as_of))}{status}）："
                    f"{ESC(str(report.get('bias') or '中性震荡'))}")
            close = report.get("close")
            if close is not None:
                price_word = "盘中价" if provisional else "收盘"
                head += f"，{price_word} {float(close):.2f}"
            lines.append(head)
            if report.get("summary"):
                lines.append("  " + ESC(str(report["summary"])))

    gex = market.get("gex") or []
    if gex:
        lines += [""] + render_gex_lines(gex, limit=2)

    # 技术面 × GEX 融合方向：只作报告上下文，不参与宏观评分
    fusion = None
    if technical or gex:
        fusion = fuse(market.get("technical") or [], market.get("gex") or [])
        lines += [""] + render_fusion_lines(fusion)

    calendar = market.get("calendar") or []
    if calendar:
        lines += ["", "<b>未来24小时事件</b>"]
        lines += [f"- {ESC(e['time'])} {ESC(e['name'])}" for e in calendar[:5]]

    source = {"ollama": "本地Ollama", "cloud": "云端备用模型", "rule": "规则模板"}.get(analysis.get("source", ""), "规则模板")
    lines += [
        "", f"<b>AI 综合判断（{source}）</b>",
        ESC(analysis.get("text", "")),
        "",
    ]
    lines += render_execution_lines(market, fusion, bias_label(score))
    lines += ["", f"⚠️ {ESC(DISCLAIMER)}"]
    if score.warnings:
        lines.append("⚠️ 数据提示：" + ESC("；".join(score.warnings)))
    return "\n".join(lines)


def render_alert(kind: str, title: str, body: str) -> str:
    return f"<b>⚡ {ESC(title)}</b>\n{ESC(body)}\n\n⚠️ {ESC(DISCLAIMER)}"
