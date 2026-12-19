"""检测器主流程：逐标的判新鲜度（不再一票否决）、双源价差 ≥0.5% 搁置结论。"""
import json
import sys

import a_share_breakdown as det


def _stock(code, ma=10.0, side="above", macd="dead_cross"):
    return {"code": code, "name": code,
            "sina": ("sh" if code.startswith("6") else "sz") + code,
            "secid": ("1." if code.startswith("6") else "0.") + code,
            "ma250": ma, "weekly_macd": macd, "ma250_is_proxy": False,
            "side": side, "status": side}


def _us_item(code, kind="stock"):
    return {"code": code, "name": code, "sina": "gb_" + code.lower(),
            "secid": ("105." if kind == "stock" else "100.") + code, "ma250": 100.0,
            "weekly_macd": "dead_cross", "kind": kind, "side": "above",
            "status": "above", "volume_waived": kind == "index"}


_FLAT_KLINES = [{"date": f"2026-{i // 28 + 1:02d}-{i % 28 + 1:02d}", "open": 9.5,
                 "close": 9.5, "high": 9.6, "low": 9.4, "volume": 1000}
                for i in range(80)]


def _run(monkeypatch, tmp_path, capsys, stocks, snapshot=None,
         at="2026-12-16T15:10:00", indices=(), us_items=None, kcalls=None):
    """跑一轮检测器。收盘窗口会取日K评估止赢/加仓：用例内一律不走网络，
    用一根横盘序列代替（不触发止赢/加仓/短线事件）。"""
    bdir = tmp_path / "baselines"
    bdir.mkdir(exist_ok=True)
    (bdir / "hook_baseline.json").write_text(json.dumps(
        {"baseline_date": "2026-12-16", "stocks": list(stocks)}), encoding="utf-8")
    (bdir / "hook_baseline_indices.json").write_text(json.dumps(
        {"baseline_date": "2026-12-16", "indices": list(indices)}), encoding="utf-8")
    if us_items is not None:
        (bdir / "hook_baseline_us.json").write_text(json.dumps(
            {"baseline_date": "2026-12-16", "items": list(us_items)}), encoding="utf-8")
    monkeypatch.setattr(det, "BASELINE_PATH", str(bdir / "hook_baseline.json"))
    monkeypatch.setattr(det, "INDEX_BASELINE_PATH", str(bdir / "hook_baseline_indices.json"))
    monkeypatch.setattr(det, "US_BASELINE_PATH", str(bdir / "hook_baseline_us.json"))

    def fake_klines(secid, now, days=300):
        if kcalls is not None:
            kcalls.append(secid)
        return _FLAT_KLINES

    monkeypatch.setattr(det, "fetch_daily_klines_cached", fake_klines)
    argv = ["det", "--at", at, "--state", str(tmp_path / "state.json"), "--no-write"]
    if snapshot is not None:
        snap = tmp_path / "snap.json"
        snap.write_text(json.dumps(snapshot), encoding="utf-8")
        argv += ["--snapshot", str(snap)]
    monkeypatch.setattr(sys, "argv", argv)
    det.main()
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def _events_by_code(out):
    res = {}
    for ev in out["payload"].get("events", []):
        res.setdefault(ev["code"], []).append(ev["type"])
    return res


# ---------------------------------------------------------------- 双源价差

def test_close_window_holds_when_dual_sources_disagree(monkeypatch, tmp_path, capsys):
    """新浪 vs 东财价差 ≥0.5%：分不清哪边错 → 当天不结算，止赢/加仓也不评估。"""
    kcalls = []
    out = _run(monkeypatch, tmp_path, capsys, [_stock("600000"), _stock("600519")],
               snapshot={
                   # 9.50 vs 9.60：价差 1.05% → 搁置
                   "600000": {"price": 9.50, "prev_close": 9.90, "volume_ratio": 1.8,
                              "em_price": 9.60},
                   # 9.50 vs 9.51：价差 0.1% → 正常结算
                   "600519": {"price": 9.50, "prev_close": 9.90, "volume_ratio": 1.8,
                              "em_price": 9.51},
               }, kcalls=kcalls)
    assert out["decision"] == "wake" and out["payload"]["kind"] == "close"
    ev = _events_by_code(out)
    assert "close_break_day1" in ev["600519"]
    assert ev.get("600000", []) == []            # 没有破位 / 止赢 / 加仓任何事件
    # 被搁置的标的只在短线评估（只看日K，不依赖报价）时取一次日K：
    # 止赢 / 加仓那两次取数不再发生（正常结算的标的是 3 次）
    assert kcalls.count("1.600000") == 1 and kcalls.count("1.600519") == 3
    rows = {r["code"]: r for r in out["payload"]["rows"]}
    assert rows["600000"]["dual_source_ok"] is False
    assert rows["600519"]["dual_source_ok"] is True


def test_close_window_settles_held_stock_once_sources_agree(monkeypatch, tmp_path,
                                                             capsys):
    """下一轮两源一致 → 照常结算（搁置只针对价差存在的那一轮）。"""
    out = _run(monkeypatch, tmp_path, capsys, [_stock("600000")], snapshot={
        "600000": {"price": 9.50, "prev_close": 9.90, "volume_ratio": 1.8,
                   "em_price": 9.52},
    })
    assert "close_break_day1" in _events_by_code(out)["600000"]


def test_close_window_does_not_hold_when_eastmoney_price_missing(monkeypatch, tmp_path,
                                                                 capsys):
    """东财整体不可达（em_price 缺失）不搁置，否则一次故障会让所有标的不判定。"""
    out = _run(monkeypatch, tmp_path, capsys, [_stock("600000")], snapshot={
        "600000": {"price": 9.50, "prev_close": 9.90, "volume_ratio": 1.8},
    })
    assert "close_break_day1" in _events_by_code(out)["600000"]


def test_intraday_warning_not_gated_by_dual_source(monkeypatch, tmp_path, capsys):
    """盘中只预警不确认，不受双源搁置影响（东财延迟报价盘中常与实时价有偏差）。"""
    out = _run(monkeypatch, tmp_path, capsys, [_stock("600000")],
               at="2026-12-16T10:10:00", snapshot={
                   "600000": {"price": 9.50, "prev_close": 9.90, "em_price": 9.60},
               })
    assert out["decision"] == "wake" and out["payload"]["kind"] == "intraday"
    assert _events_by_code(out)["600000"] == ["intraday_warning"]


# ---------------------------------------------------------------- 新鲜度（A 股）

def _sina_quote(price, qdate="2026-12-16"):
    return {"price": price, "prev_close": 9.90, "volume_shares": 1e6,
            "quote_date": qdate, "quote_time": "15:00:03"}


def test_close_window_skips_only_stale_or_suspended_quotes(monkeypatch, tmp_path,
                                                           capsys):
    """停牌（价格 0）/ 漏报价的标的单独跳过，其余照常判定——不再一票否决。"""
    stocks = [_stock("600000"), _stock("600519"), _stock("000001")]
    monkeypatch.setattr(det, "fetch_sina", lambda stocks: {
        "600000": _sina_quote(9.5),                 # 正常
        "600519": _sina_quote(0.0),                 # 停牌：今天日期但价格 0
        # 000001 整个漏报
    })
    monkeypatch.setattr(det, "fetch_em", lambda stocks: {
        "600000": {"price": 9.5, "volume_ratio": 1.8}})
    out = _run(monkeypatch, tmp_path, capsys, stocks)
    assert out["decision"] == "wake" and out["payload"]["kind"] == "close"
    assert [r["code"] for r in out["payload"]["rows"]] == ["600000"]
    assert "skipped 2 stale/suspended" in out["payload"]["source"]
    assert "close_break_day1" in _events_by_code(out)["600000"]


def test_close_window_silent_only_when_no_quote_is_fresh(monkeypatch, tmp_path, capsys):
    """全部不是今天的行情（节假日 / 数据源未更新）才整轮静默。"""
    monkeypatch.setattr(det, "fetch_sina",
                        lambda stocks: {"600000": _sina_quote(9.5, "2026-12-15"),
                                        "600519": _sina_quote(9.5, "2026-12-15")})
    monkeypatch.setattr(det, "fetch_em", lambda stocks: {})
    out = _run(monkeypatch, tmp_path, capsys, [_stock("600000"), _stock("600519")])
    assert out["decision"] == "silent"
    assert "holiday/stale" in out["reason"] and "2026-12-15" in out["reason"]


def test_intraday_skips_only_stale_quotes(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(det, "fetch_sina", lambda stocks: {
        "600000": _sina_quote(9.5), "600519": _sina_quote(9.5, "2026-12-15")})
    monkeypatch.setattr(det, "fetch_em", lambda stocks: {})
    out = _run(monkeypatch, tmp_path, capsys, [_stock("600000"), _stock("600519")],
               at="2026-12-16T10:10:00")
    assert out["decision"] == "wake" and out["payload"]["kind"] == "intraday"
    assert [e["code"] for e in out["payload"]["events"]] == ["600000"]


# ---------------------------------------------------------------- 新鲜度（美股）

def _us_quote(price, stamp="Dec 16 04:00PM EST"):
    return {"price": price, "day_change_pct": -2.0, "volume_shares": 1e6,
            "prev_close": 92.0, "et_stamp": stamp}


def test_us_close_skips_only_stale_quotes(monkeypatch, tmp_path, capsys):
    """美股指数行情冻结在上一交易日（休市）→ 只跳过它，个股照常判定。"""
    monkeypatch.setattr(det, "fetch_sina_us", lambda items: {
        "NVDA": _us_quote(90.0), "DJI": _us_quote(35000.0, "Dec 15 04:00PM EST")})
    monkeypatch.setattr(det, "fetch_us_close_vr",
                        lambda item, us_date, sina_volume: None)
    monkeypatch.setattr(det, "fetch_us_klines",
                        lambda secid, end_date, days=60: [])
    out = _run(monkeypatch, tmp_path, capsys, [], us_items=[_us_item("NVDA"),
                                                            _us_item("DJI", "index")],
               at="2026-12-17T05:10:00")          # 北京周四 05:10 = 美东周三 16:10
    assert out["decision"] == "wake" and out["payload"]["kind"] == "us_close"
    assert [r["code"] for r in out["payload"]["rows"]] == ["NVDA"]
    assert "skipped 1 stale/suspended" in out["payload"]["source"]
    assert _events_by_code(out)["NVDA"] == ["us_close_break_pending"]


def test_us_close_silent_only_when_no_quote_is_fresh(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(det, "fetch_sina_us", lambda items: {
        "NVDA": _us_quote(90.0, "Dec 15 04:00PM EST")})
    out = _run(monkeypatch, tmp_path, capsys, [], us_items=[_us_item("NVDA")],
               at="2026-12-17T05:10:00")
    assert out["decision"] == "silent" and "holiday/stale" in out["reason"]
