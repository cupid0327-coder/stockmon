"""调度器：状态同步不被抹、周六基线重算可达、邮件摘要在锁外发送。"""
import json
from datetime import date, datetime

from webapp import scheduler
from webapp.scheduler import Scheduler, status_label


def _add_instrument(conn, user_id, market="cn_stock", code="600519",
                    sina="sh600519", secid="1.600519"):
    cur = conn.execute(
        "INSERT INTO instruments (user_id, market, code, name, sina_code, "
        "secid, created_at) VALUES (?,?,?,?,?,?,?)",
        (user_id, market, code, "测试标的", sina, secid, "2026-01-01T00:00:00"))
    return cur.lastrowid


def _add_user(conn, name="u1"):
    cur = conn.execute(
        "INSERT INTO users (username, password_hash, role, approved, created_at) "
        "VALUES (?,?,?,?,?)", (name, "x", "user", 1, "2026-01-01T00:00:00"))
    return cur.lastrowid


def _set_status(conn, iid, side, status, below_days=0):
    conn.execute(
        "INSERT INTO instrument_status (instrument_id, side, status, below_days, "
        "updated_at) VALUES (?,?,?,?,?)", (iid, side, status, below_days,
                                           "2026-01-01T00:00:00"))
    conn.commit()


def test_status_label():
    assert status_label("above", False, 0) == "above"
    assert status_label("below", False, 0) == "pending"
    assert status_label("below", True, 1) == "day1"
    assert status_label("below", True, 3) == "effective"


def test_state_lookup_missing_entry():
    assert Scheduler._state_entry({}, "cn_stock", "600519") is None
    assert Scheduler._state_entry({"stocks": {}}, "cn_stock", "600519") is None
    state = {"stocks": {"600519": {"side": "below", "day1": True, "below_days": 2}}}
    assert Scheduler._state_entry(state, "cn_stock", "600519")["below_days"] == 2
    # 分组按市场：美股看 us_items，指数看 indices
    assert Scheduler._state_entry({"us_items": {"NVDA": {"side": "below"}}},
                                  "us_stock", "NVDA")["side"] == "below"
    assert Scheduler._state_entry({"indices": {"000300": {"side": "below"}}},
                                  "cn_index", "000300")["side"] == "below"


def test_sync_status_keeps_unknown_instruments(conn, monkeypatch, tmp_path):
    """状态文件里没有的标的：保留最后已知状态，不能被默认抹成 above。"""
    uid = _add_user(conn)
    iid_known = _add_instrument(conn, uid, code="600519", sina="sh600519")
    iid_gone = _add_instrument(conn, uid, code="000001", sina="sz000001")
    _set_status(conn, iid_known, "below", "day2", 2)
    _set_status(conn, iid_gone, "below", "day3", 3)

    state_file = tmp_path / "detector_state.json"
    state_file.write_text(json.dumps({
        "stocks": {"600519": {"side": "below", "day1": True, "below_days": 3}}
    }), encoding="utf-8")
    monkeypatch.setattr(scheduler.config, "DETECTOR_STATE_PATH", state_file)

    Scheduler()._sync_status_from_state(conn, "2026-11-06T15:05:00")
    conn.commit()

    known = conn.execute("SELECT side, status, below_days FROM instrument_status "
                         "WHERE instrument_id = ?", (iid_known,)).fetchone()
    assert (known["side"], known["status"], known["below_days"]) == ("below", "effective", 3)
    gone = conn.execute("SELECT side, status, below_days FROM instrument_status "
                        "WHERE instrument_id = ?", (iid_gone,)).fetchone()
    assert (gone["side"], gone["status"], gone["below_days"]) == ("below", "day3", 3)


def test_weekly_refresh_due_window():
    s = Scheduler()
    tz = scheduler.TZ
    assert s._weekly_refresh_due(datetime(2026, 11, 7, 6, 0, tzinfo=tz)) is True
    assert s._weekly_refresh_due(datetime(2026, 11, 7, 11, 59, tzinfo=tz)) is True
    assert s._weekly_refresh_due(datetime(2026, 11, 7, 12, 0, tzinfo=tz)) is False
    assert s._weekly_refresh_due(datetime(2026, 11, 7, 5, 59, tzinfo=tz)) is False
    assert s._weekly_refresh_due(datetime(2026, 11, 6, 9, 0, tzinfo=tz)) is False  # 周五


def test_tick_runs_weekly_refresh_on_saturday(monkeypatch):
    """周六 06:00-12:00 全在交易窗口之外：tick 必须先处理每周分支，
    否则这段逻辑永远不可达（window_of 返回 None 会被直接 skip）。"""
    s = Scheduler()
    ran = []
    monkeypatch.setattr(scheduler, "_load_detector", lambda: None)
    monkeypatch.setattr(s, "_weekly_refresh", lambda conn, now: ran.append(now))
    monkeypatch.setattr(s, "_tick_locked",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("周六分支不该跑检测器")))
    saturday = datetime(2026, 11, 7, 7, 30, tzinfo=scheduler.TZ)
    monkeypatch.setattr(scheduler, "datetime",
                        type("F", (datetime,), {"now": classmethod(
                            lambda cls, tz=None: saturday)}))
    out = s.tick()
    assert out["status"] == "ok" and out["reason"] == "weekly baseline refresh"
    assert len(ran) == 1


def test_tick_skips_outside_window(monkeypatch):
    s = Scheduler()
    monkeypatch.setattr(scheduler, "_load_detector",
                        lambda: type("D", (), {"window_of": staticmethod(lambda n: None)}))
    monday = datetime(2026, 11, 9, 3, 0, tzinfo=scheduler.TZ)
    monkeypatch.setattr(scheduler, "datetime",
                        type("F", (datetime,), {"now": classmethod(
                            lambda cls, tz=None: monday)}))
    out = s.tick()
    assert out["status"] == "skipped"


def test_tick_skips_cn_windows_on_statutory_holiday(monkeypatch):
    """法定休市日多在周一至周五：window_of 只认周末，照样返回 intraday / close。
    当日没有行情，不该每 5 分钟空跑一轮（全量行情 + 子进程）。"""
    s = Scheduler()
    monkeypatch.setattr(scheduler, "_load_detector",
                        lambda: type("D", (), {"window_of": staticmethod(lambda n: "close")}))
    monkeypatch.setattr(s, "_tick_locked",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("休市日不该跑检测器")))
    holiday = datetime(2026, 10, 5, 15, 10, tzinfo=scheduler.TZ)   # 国庆休市（周一）
    monkeypatch.setattr(scheduler, "datetime",
                        type("F", (datetime,), {"now": classmethod(
                            lambda cls, tz=None: holiday)}))
    out = s.tick()
    assert out["status"] == "skipped"
    assert out["reason"] == "cn market closed (holiday)"

    # 手动「立即检测」照常执行
    ran = []
    monkeypatch.setattr(s, "_tick_locked",
                        lambda *a, **k: ran.append(a[1]) or {"status": "ok"})
    assert s.tick(force=True)["status"] == "ok"
    assert ran == ["close"]

    # 当晚美股窗口照常（A 股休市不影响美股）
    monkeypatch.setattr(scheduler, "datetime",
                        type("F", (datetime,), {"now": classmethod(
                            lambda cls, tz=None: holiday.replace(hour=22, minute=30))}))
    monkeypatch.setattr(scheduler, "_load_detector",
                        lambda: type("D", (), {"window_of": staticmethod(lambda n: "us_intraday")}))
    assert s.tick()["status"] == "ok"
    assert ran == ["close", "us_intraday"]


def test_weekly_refresh_repairs_truncated_names(conn, monkeypatch):
    """名称只在添加那一刻落库：除权除息日前后加的自选会一直显示交易所标签
    "XD贵州茅"。每周基线重算顺手把自选与同名持仓换成干净的证券简称；
    名字本来就干净的不动。"""
    uid = _add_user(conn)
    bad = _add_instrument(conn, uid, code="600519", sina="sh600519", secid="1.600519")
    good = _add_instrument(conn, uid, code="600000", sina="sh600000", secid="1.600000")
    conn.execute("UPDATE instruments SET name='XD贵州茅' WHERE id=?", (bad,))
    conn.execute("UPDATE instruments SET name='浦发银行' WHERE id=?", (good,))
    conn.execute(
        "INSERT INTO review_holdings (user_id, market, code, name, sina_code, "
        "secid, cost, shares, stop_loss, take_profit, thesis, note, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (uid, "cn_stock", "600519", "XD贵州茅", "sh600519", "1.600519",
         10.0, 100, 9.0, 12.0, "", "", "2026-01-01T00:00:00"))
    conn.commit()
    names = {"600519": "贵州茅台", "600000": "浦发银行"}

    def fake_build(market, code):
        return {"name": names[code], "ma250": 10.0, "ma250_asof": "2026-12-19",
                "weekly_macd": "alive", "last_price": 10.0, "bars": 300}

    monkeypatch.setattr(scheduler.baseline_gen, "build_instrument", fake_build)
    Scheduler()._weekly_refresh(
        conn, datetime(2026, 12, 19, 7, 0, tzinfo=scheduler.TZ))
    conn.commit()

    def inst_name(iid):
        return conn.execute("SELECT name FROM instruments WHERE id=?",
                            (iid,)).fetchone()["name"]

    assert inst_name(bad) == "贵州茅台"
    assert inst_name(good) == "浦发银行"
    assert conn.execute("SELECT name FROM review_holdings WHERE user_id=?",
                        (uid,)).fetchone()["name"] == "贵州茅台"

    # 解析到的名字本身还是脏的（雪球也不可用）：保持原样，不拿脏名覆盖
    names["600519"] = "XR贵州茅"
    conn.execute("UPDATE instruments SET name='XD贵州茅' WHERE id=?", (bad,))
    conn.commit()
    Scheduler()._weekly_refresh(
        conn, datetime(2026, 12, 19, 7, 0, tzinfo=scheduler.TZ))
    conn.commit()
    assert inst_name(bad) == "XD贵州茅"


def test_send_mail_digests_uses_own_conn(conn, monkeypatch):
    """邮件摘要在 _run_lock 之外发送：函数自己建连接读邮箱。"""
    uid = _add_user(conn, "mailuser")
    conn.execute("UPDATE users SET email = ? WHERE id = ?", ("a@example.com", uid))
    conn.commit()
    sent = []
    monkeypatch.setattr(scheduler.mailer, "send_event_digest",
                        lambda email, evs: sent.append((email, len(evs))) or True)
    Scheduler()._send_mail_digests([
        {"user_id": uid, "event_type": "close_break_day1", "code": "600519",
         "name": "测试标的", "price": 1.0, "dist_pct": -1.0,
         "day_change_pct": -2.0, "ts": "2026-11-06T15:05:00"},
    ])
    assert sent == [("a@example.com", 1)]


def test_tick_pops_emitted_from_result(conn, monkeypatch):
    """tick 返回给接口层的结果里不含 emitted（含全部用户的明细）。"""
    s = Scheduler()
    tuesday = datetime(2026, 11, 10, 10, 30, tzinfo=scheduler.TZ)
    monkeypatch.setattr(scheduler, "datetime",
                        type("F", (datetime,), {"now": classmethod(
                            lambda cls, tz=None: tuesday)}))
    monkeypatch.setattr(scheduler, "_load_detector",
                        lambda: type("D", (), {"window_of": staticmethod(lambda n: "intraday")}))
    monkeypatch.setattr(s, "_tick_locked", lambda *a, **k: {
        "status": "ok", "decision": "wake", "reason": "r", "events": 1,
        "emitted": [{"user_id": 1, "code": "600519", "price": 1.0}]})
    mails = []
    monkeypatch.setattr(s, "_send_mail_digests", lambda emitted: mails.append(emitted))
    out = s.tick()
    assert "emitted" not in out
    assert out["status"] == "ok"
    assert len(mails) == 1   # 摘要在锁外发出


def test_archive_review_writes_once_after_close(conn, monkeypatch):
    """A 股收盘窗口自动留档当日复盘快照：15:05 前不写，写成功后当日只做一次。"""
    from webapp import review
    s = Scheduler()
    calls = []

    def fake_get_auto(c, d, force=False):
        calls.append(d)
        return {"notes": []}, False

    monkeypatch.setattr(review, "get_auto", fake_get_auto)
    tz = scheduler.TZ
    # 15:02：review_date 仍指向上一交易日 → 不写
    s._archive_review(conn, datetime(2026, 12, 16, 15, 2, tzinfo=tz))
    assert calls == []
    # 15:06：写当日
    s._archive_review(conn, datetime(2026, 12, 16, 15, 6, tzinfo=tz))
    assert calls == [date(2026, 12, 16)]
    # 同一窗口内后续轮次不再重复采集
    s._archive_review(conn, datetime(2026, 12, 16, 15, 11, tzinfo=tz))
    assert calls == [date(2026, 12, 16)]


def test_archive_review_retries_when_degraded(conn, monkeypatch):
    """有降级提示的快照不算完成：下一轮窗口继续重试。"""
    from webapp import review
    s = Scheduler()
    calls = []
    monkeypatch.setattr(review, "get_auto",
                        lambda c, d, force=False: (calls.append(d) or {"notes": ["降级"]}, False))
    tz = scheduler.TZ
    s._archive_review(conn, datetime(2026, 12, 16, 15, 6, tzinfo=tz))
    s._archive_review(conn, datetime(2026, 12, 16, 15, 11, tzinfo=tz))
    assert len(calls) == 2


def test_tick_locked_archives_review_only_on_close(monkeypatch):
    """只有 A 股 close 窗口才触发复盘留档，盘中不触发。"""
    s = Scheduler()
    archived = []
    monkeypatch.setattr(s, "_archive_review", lambda conn, now: archived.append(now))
    monkeypatch.setattr(scheduler.baseline_gen, "generate_baseline_files",
                        lambda conn, asof=None: {})
    proc = type("P", (), {"stdout": '{"decision": "silent", "reason": "r"}',
                          "stderr": "", "returncode": 0})
    monkeypatch.setattr(scheduler.subprocess, "run", lambda *a, **k: proc)
    tz = scheduler.TZ
    s._tick_locked(datetime(2026, 12, 16, 10, 0, tzinfo=tz), "intraday", False)
    assert archived == []
    now = datetime(2026, 12, 16, 15, 6, tzinfo=tz)
    s._tick_locked(now, "close", False)
    assert archived == [now]


def _seed_etf_row(conn, d):
    """给某日塞一行 ETF 资金数据（模拟当日有行情）。"""
    conn.execute(
        "INSERT OR REPLACE INTO etf_flow_daily (date, code, name, grp, verdict, "
        "source, ok, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (d, "510300", "沪深300ETF", "沪深300", "中性", "tencent+1m", 1,
         f"{d}T16:00:00"))
    conn.commit()


def test_postclose_refresh_due_window():
    """盘后复盘刷新窗口：交易日 16:00 起 30 分钟内，周末不触发。"""
    s = Scheduler()
    tz = scheduler.TZ
    assert s._postclose_refresh_due(datetime(2026, 12, 18, 15, 59, tzinfo=tz)) is False
    assert s._postclose_refresh_due(datetime(2026, 12, 18, 16, 0, tzinfo=tz)) is True
    assert s._postclose_refresh_due(datetime(2026, 12, 18, 16, 29, tzinfo=tz)) is True
    assert s._postclose_refresh_due(datetime(2026, 12, 18, 16, 30, tzinfo=tz)) is False
    assert s._postclose_refresh_due(datetime(2026, 12, 19, 16, 5, tzinfo=tz)) is False
    assert s._postclose_refresh_due(datetime(2026, 10, 1, 16, 5, tzinfo=tz)) is False  # 国庆休市


def test_midday_refresh_due_window():
    """午间刷新窗口：A 股交易日 12:00 起 30 分钟内，周末与法定休市日不触发。"""
    s = Scheduler()
    tz = scheduler.TZ
    assert s._midday_refresh_due(datetime(2026, 12, 18, 11, 59, tzinfo=tz)) is False
    assert s._midday_refresh_due(datetime(2026, 12, 18, 12, 0, tzinfo=tz)) is True
    assert s._midday_refresh_due(datetime(2026, 12, 18, 12, 29, tzinfo=tz)) is True
    assert s._midday_refresh_due(datetime(2026, 12, 18, 12, 30, tzinfo=tz)) is False
    assert s._midday_refresh_due(datetime(2026, 12, 19, 12, 5, tzinfo=tz)) is False
    assert s._midday_refresh_due(datetime(2026, 10, 1, 12, 5, tzinfo=tz)) is False  # 国庆休市


def test_tick_routes_midday_refresh(conn, monkeypatch):
    """12 点档 tick 走午间刷新；同日完成后不再触发，且不占用盘后标记。"""
    s = Scheduler()
    calls = []
    monkeypatch.setattr(s, "_tick_midday",
                        lambda now: calls.append(now) or {"status": "ok"})
    tz = scheduler.TZ
    s.tick(now=datetime(2026, 12, 18, 12, 2, tzinfo=tz))
    assert len(calls) == 1
    s._last_midday_refresh = "2026-12-18"
    s.tick(now=datetime(2026, 12, 18, 12, 7, tzinfo=tz))
    assert len(calls) == 1
    assert s._last_review_refresh is None


def test_midday_refresh_forces_both_and_marks_done(conn, monkeypatch):
    """午间刷新强制重采 ETF 资金与复盘快照，成功后当日只做一次并留跑批记录。"""
    from webapp import etf_flow, review
    s = Scheduler()
    tz = scheduler.TZ
    now = datetime(2026, 12, 18, 12, 2, tzinfo=tz)
    calls = []

    def fake_flow(c, d=None, force=False):
        calls.append(("etf", d, force))
        _seed_etf_row(conn, d.isoformat())
        return {"notes": []}

    def fake_auto(c, d, force=False):
        calls.append(("review", d, force))
        return {"notes": []}, False

    monkeypatch.setattr(etf_flow, "get_flow", fake_flow)
    monkeypatch.setattr(review, "get_auto", fake_auto)
    monkeypatch.setattr(review, "archive_all_pnl", lambda c, d: {})
    r = s._tick_midday(now)
    assert r["status"] == "ok" and r["degraded"] is False
    assert calls == [("etf", date(2026, 12, 18), True),
                     ("review", date(2026, 12, 18), True)]
    assert s._last_midday_refresh == "2026-12-18"
    assert s._last_review_refresh is None
    row = conn.execute("SELECT window, reason FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    assert row["window"] == "midday" and "午间自动刷新" in row["reason"]


def test_tick_routes_postclose_refresh(conn, monkeypatch):
    """16 点档 tick 走盘后刷新；同日刷新成功后不再触发；窗口外/周末不触发。"""
    s = Scheduler()
    calls = []
    monkeypatch.setattr(s, "_tick_postclose",
                        lambda now: calls.append(now) or {"status": "ok"})
    tz = scheduler.TZ
    s.tick(now=datetime(2026, 12, 18, 16, 2, tzinfo=tz))
    assert len(calls) == 1
    # 同日已完成刷新 → 不再进入
    s._last_review_refresh = "2026-12-18"
    s.tick(now=datetime(2026, 12, 18, 16, 7, tzinfo=tz))
    assert len(calls) == 1
    # 窗口外与周末都不触发（且不会落到检测器）
    s._last_review_refresh = None
    assert s.tick(now=datetime(2026, 12, 18, 15, 40, tzinfo=tz))["status"] == "skipped"
    assert s.tick(now=datetime(2026, 12, 19, 16, 2, tzinfo=tz))["status"] == "skipped"
    assert len(calls) == 1


def test_postclose_refresh_skips_when_no_session(conn, monkeypatch):
    """当日无 ETF 行情（节假日）：不写复盘快照，也不标记完成，留给下一轮重试。"""
    from webapp import etf_flow, review
    s = Scheduler()
    seen = []
    monkeypatch.setattr(etf_flow, "get_flow",
                        lambda c, d=None, force=False: {"notes": []})
    monkeypatch.setattr(review, "get_auto",
                        lambda c, d, force=False: (seen.append(d) or {"notes": []}, False))
    tz = scheduler.TZ
    r = s._tick_postclose(datetime(2026, 12, 18, 16, 2, tzinfo=tz))
    assert r["status"] == "skipped"
    assert seen == []
    assert s._last_review_refresh is None


def test_postclose_refresh_forces_both_and_marks_done(conn, monkeypatch):
    """16 点档强制重采 ETF 资金与复盘快照，成功后当日只做一次并留跑批记录。"""
    from webapp import etf_flow, review
    s = Scheduler()
    tz = scheduler.TZ
    now = datetime(2026, 12, 18, 16, 2, tzinfo=tz)
    calls = []

    def fake_flow(c, d=None, force=False):
        calls.append(("etf", d, force))
        _seed_etf_row(conn, d.isoformat())
        return {"notes": []}

    def fake_auto(c, d, force=False):
        calls.append(("review", d, force))
        return {"notes": []}, False

    monkeypatch.setattr(etf_flow, "get_flow", fake_flow)
    monkeypatch.setattr(review, "get_auto", fake_auto)
    r = s._tick_postclose(now)
    assert r["status"] == "ok" and r["degraded"] is False
    assert calls == [("etf", date(2026, 12, 18), True),
                     ("review", date(2026, 12, 18), True)]
    assert s._last_review_refresh == "2026-12-18"
    row = conn.execute("SELECT window, reason FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    assert row["window"] == "postclose" and "盘后复盘自动刷新" in row["reason"]


def test_postclose_refresh_retries_when_degraded(conn, monkeypatch):
    """有降级提示时不算完成：下一轮窗口（5 分钟后）重试，直到干净为止。"""
    from webapp import etf_flow, review
    s = Scheduler()
    tz = scheduler.TZ
    now = datetime(2026, 12, 18, 16, 2, tzinfo=tz)
    state = {"notes": ["板块排行部分不可用"]}
    monkeypatch.setattr(etf_flow, "get_flow", lambda c, d=None, force=False: (
        _seed_etf_row(conn, d.isoformat()) or {"notes": []}))
    monkeypatch.setattr(review, "get_auto",
                        lambda c, d, force=False: ({"notes": state["notes"]}, False))
    r = s._tick_postclose(now)
    assert r["degraded"] is True
    assert s._last_review_refresh is None
    state["notes"] = []
    r = s._tick_postclose(now)
    assert r["degraded"] is False
    assert s._last_review_refresh == "2026-12-18"


def test_archive_review_archives_holdings_pnl_once(conn, monkeypatch):
    """收盘窗口留档持仓每日盈亏：15:05 前不留，同日只留一次。"""
    from webapp import review
    s = Scheduler()
    calls = []
    monkeypatch.setattr(review, "get_auto",
                        lambda c, d, force=False: ({"notes": []}, False))
    monkeypatch.setattr(review, "archive_all_pnl",
                        lambda c, d: calls.append(d) or {})
    tz = scheduler.TZ
    s._archive_review(conn, datetime(2026, 12, 16, 15, 2, tzinfo=tz))
    assert calls == []
    s._archive_review(conn, datetime(2026, 12, 16, 15, 6, tzinfo=tz))
    s._archive_review(conn, datetime(2026, 12, 16, 15, 11, tzinfo=tz))
    assert calls == [date(2026, 12, 16)]


def test_postclose_refresh_archives_holdings_pnl(conn, monkeypatch):
    """盘后 16 点刷新同时按最终价再留档一次持仓盈亏。"""
    from webapp import etf_flow, review
    s = Scheduler()
    calls = []
    monkeypatch.setattr(etf_flow, "get_flow", lambda c, d=None, force=False: (
        _seed_etf_row(conn, d.isoformat()) or {"notes": []}))
    monkeypatch.setattr(review, "get_auto",
                        lambda c, d, force=False: ({"notes": []}, False))
    monkeypatch.setattr(review, "archive_all_pnl",
                        lambda c, d: calls.append(d) or {})
    tz = scheduler.TZ
    s._tick_postclose(datetime(2026, 12, 18, 16, 2, tzinfo=tz))
    assert calls == [date(2026, 12, 18)]


def test_ingest_intraday_index_event_not_misattributed_to_same_code_stock(conn):
    """盘中 payload 的 events 含指数事件：不能按裸代码串挂到同代码个股。

    000001 既是上证指数（cn_index）也是平安银行（cn_stock）。旧实现把指数事件
    先写到了平安银行上，随后唯一索引又把上证指数那条去重掉。"""
    uid = _add_user(conn)
    iid_stock = _add_instrument(conn, uid, market="cn_stock", code="000001",
                                sina="sz000001", secid="0.000001")
    iid_idx = _add_instrument(conn, uid, market="cn_index", code="000001",
                              sina="sh000001", secid="1.000001")
    run_id = conn.execute(
        "INSERT INTO runs (ts, window, decision, reason) VALUES (?,?,?,?)",
        ("2026-12-16T10:00:00+08:00", "intraday", "wake", "x")).lastrowid
    conn.commit()
    idx_ev = {"type": "index_intraday_warning", "code": "000001",
              "name": "上证指数", "kind": "index", "price": 3590.0,
              "ma250": 3600.0, "dist_pct": -0.28, "day_change_pct": -1.2,
              "side": "below"}
    stk_ev = {"type": "intraday_warning", "code": "000001", "name": "平安银行",
              "price": 11.0, "ma250": 11.5, "dist_pct": -4.3,
              "day_change_pct": -0.5, "side": "below"}
    # 检测器盘中口径："events" = 个股 + 指数，"index_events" 单列
    payload = {"kind": "intraday", "date": "2026-12-16",
               "events": [stk_ev, idx_ev], "index_events": [idx_ev]}
    Scheduler()._ingest(conn, run_id, "2026-12-16T10:00:00+08:00", payload)
    conn.commit()
    rows = {(r["event_type"], r["instrument_id"], r["market"])
            for r in conn.execute(
                "SELECT event_type, instrument_id, market FROM events")}
    assert rows == {("intraday_warning", iid_stock, "cn_stock"),
                    ("index_intraday_warning", iid_idx, "cn_index")}


def test_apply_rows_and_events_cover_cn_etf(conn, monkeypatch, tmp_path):
    """ETF 走检测器 A 股个股通道：收盘行 / 事件要同时落到 cn_etf 自选，
    状态从 stocks 分组读取。"""
    uid = _add_user(conn)
    # 真实的同代码组合：股票 600000 + ETF 510300（事件按 code 归属到各自标的）
    iid_stock = _add_instrument(conn, uid, market="cn_stock", code="600000",
                                sina="sh600000", secid="1.600000")
    iid_etf = _add_instrument(conn, uid, market="cn_etf", code="510300",
                              sina="sh510300", secid="1.510300")
    state_file = tmp_path / "detector_state.json"
    state_file.write_text(json.dumps({
        "stocks": {
            "600000": {"side": "below", "day1": True, "below_days": 3},
            "510300": {"side": "below", "day1": True, "below_days": 3},
        }
    }), encoding="utf-8")
    monkeypatch.setattr(scheduler.config, "DETECTOR_STATE_PATH", state_file)

    conn.execute("INSERT INTO runs (ts, window, decision, reason) VALUES "
                 "(?,?,?,?)", ("2026-12-18T15:05:00", "close", "wake", "test"))
    run_id = conn.execute("SELECT MAX(id) FROM runs").fetchone()[0]
    conn.commit()
    s = Scheduler()
    s._ingest_events(conn, run_id, "2026-12-18T15:05:00", [
        {"type": "effective_break", "code": "600000", "name": "浦发银行",
         "price": 10.0, "ma250": 10.5, "dist_pct": -4.76, "weekly_macd": "dead_cross"},
        {"type": "effective_break", "code": "510300", "name": "沪深300ETF",
         "price": 4.0, "ma250": 4.2, "dist_pct": -4.76, "weekly_macd": "dead_cross"},
    ], "cn_stock")
    s._apply_rows(conn, "2026-12-18T15:05:00", [
        {"code": "600000", "side": "below", "price": 10.0, "day_change_pct": -1.2,
         "volume_ratio": 1.8, "weekly_macd": "dead_cross", "st_macd": "golden",
         "st_rsi": "normal"},
        {"code": "510300", "side": "below", "price": 4.0, "day_change_pct": -1.2,
         "volume_ratio": 1.8, "weekly_macd": "dead_cross", "st_macd": "golden",
         "st_rsi": "normal"},
    ], "cn_stock")
    conn.commit()

    ev_etf = conn.execute("SELECT market, instrument_id FROM events "
                          "WHERE code='510300'").fetchall()
    assert [(r["market"], r["instrument_id"]) for r in ev_etf] == [("cn_etf", iid_etf)]
    ev_stock = conn.execute("SELECT market, instrument_id FROM events "
                            "WHERE code='600000'").fetchall()
    assert [(r["market"], r["instrument_id"]) for r in ev_stock] == [("cn_stock", iid_stock)]
    for iid, px in ((iid_stock, 10.0), (iid_etf, 4.0)):
        st = conn.execute("SELECT status, below_days, price, volume_ratio "
                          "FROM instrument_status WHERE instrument_id=?",
                          (iid,)).fetchone()
        assert st and st["status"] == "effective" and st["below_days"] == 3
        assert st["price"] == px and st["volume_ratio"] == 1.8
