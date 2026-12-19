"""每日复盘五步法：规则引擎、快照缓存、持仓/计划接口契约。"""
import json
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient

from webapp import app as app_mod, auth, baseline_gen, db, quotes as quotes_mod, review

CN = review.CN_TZ


# ---------------------------------------------------------------- rules

def test_review_date_rolls_back_before_close_and_on_weekend():
    # 交易日 15:05 前 → 上一交易日
    assert review.review_date(datetime(2026, 12, 16, 10, 0, tzinfo=CN)) == date(2026, 12, 15)
    # 收盘后 → 当日
    assert review.review_date(datetime(2026, 12, 16, 16, 0, tzinfo=CN)) == date(2026, 12, 16)
    # 周六 → 周五
    assert review.review_date(datetime(2026, 12, 19, 12, 0, tzinfo=CN)) == date(2026, 12, 18)
    # 周一开盘前 → 上周五
    assert review.review_date(datetime(2026, 12, 21, 9, 0, tzinfo=CN)) == date(2026, 12, 18)


def test_prev_trading_day_skips_weekend():
    assert review.prev_trading_day(date(2026, 12, 21)) == date(2026, 12, 18)
    assert review.prev_trading_day(date(2026, 12, 16)) == date(2026, 12, 15)


def test_parse_sina_index_fields_and_pct():
    raw = ('var hq_str_sh000001="上证指数,3608.43,3627.56,3622.14,3638.81,'
           '3606.47,0,0,413067795,662028251960,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,'
           '0,0,0,0,0,2026-12-16,15:35:57,00";')
    out = review._parse_sina_index(raw.encode("gbk"))
    q = out["sh000001"]
    assert q["price"] == 3622.14
    assert q["change_pct"] == -0.15
    assert q["amount"] == 662028251960.0
    assert q["date"] == "2026-12-16"


def test_parse_tencent_index_fallback_amount_unit():
    raw = ('v_sh000001="1~上证指数~000001~3622.14~3627.56~3608.43~413067795~0~0~0.00~'
           '0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~'
           '0~~20261216161427~-5.42~-0.15~3638.81~3606.47~3622.14/413067795/662028251960~'
           '413067795~66202825~0.85";')
    q = review._parse_tencent_index(raw)["sh000001"]
    assert q["price"] == 3622.14
    assert q["change_pct"] == -0.15
    assert q["amount"] == 662028251960.0
    # 复合字段缺失时不报错，成交额退化为 0
    raw2 = raw.replace("3622.14/413067795/662028251960", "x")
    assert review._parse_tencent_index(raw2)["sh000001"]["amount"] == 0.0


def test_summarize_pools_ladder_height_and_zb_rate():
    raw = {
        "zt": {"tc": 3, "pool": [
            {"c": "600001", "n": "甲", "p": 11000, "zdp": 10.0, "lbc": 3,
             "fbt": 92501, "fund": 1e8, "hybk": "半导体"},
            {"c": "600002", "n": "乙", "p": 5500, "zdp": 9.99, "lbc": 2,
             "fbt": 93500, "fund": 5e7, "hybk": "算力"},
            {"c": "000003", "n": "丙", "p": 3300, "zdp": 10.0, "lbc": 1,
             "fbt": 100000, "fund": 1e7, "hybk": "算力"},
        ]},
        "dt": {"tc": 1, "pool": [
            {"c": "600009", "n": "丁", "p": 48500, "zdp": -10.0, "days": 2,
             "hybk": "汽车"},
        ]},
        "zb": {"tc": 2, "pool": [
            {"c": "600008", "n": "戊", "p": 1000, "zdp": 5.0, "zbc": 1},
        ]},
    }
    s = review.summarize_pools(raw)
    assert s["zt"] == 3 and s["dt"] == 1 and s["zb"] == 2
    assert s["height"] == 3
    assert s["ladder"] == [{"lbc": 3, "count": 1}, {"lbc": 2, "count": 1},
                           {"lbc": 1, "count": 1}]
    assert s["zb_rate"] == 40.0            # 2 / (3 + 2)
    assert s["high"][0]["name"] == "甲"
    assert s["zt_codes"] == ["600001", "600002", "000003"]
    assert review.summarize_pools({"zt": None, "dt": None, "zb": None}) is None


def test_grade_market_levels():
    idx = [
        {"code": "000001", "change_pct": 1.8},
        {"code": "399001", "change_pct": 2.0},
        {"code": "399006", "change_pct": 2.2},
        {"code": "000300", "change_pct": 1.6},
    ]
    breadth = {"up_ratio": 0.78}
    pools = {"zt": 90, "dt": 2}
    g = review.grade_market(idx, breadth, pools)
    assert g["label"] == "强势" and g["cls"] == "up" and g["score"] >= 4

    idx_down = [{"code": c, "change_pct": -2.0} for c in
                ("000001", "399001", "399006", "000300")]
    g2 = review.grade_market(idx_down, {"up_ratio": 0.2}, {"zt": 8, "dt": 30})
    assert g2["label"] == "弱势" and g2["cls"] == "down"

    # 广度缺失时仍可只用指数判定，并在理由里注明
    g3 = review.grade_market([{"code": "000001", "change_pct": 0.1}], None, None)
    assert g3["label"] == "震荡"
    assert any("涨跌家数不可用" in r for r in g3["reasons"])


def test_grade_sentiment_extremes_and_missing():
    hot_pools = {"zt": 90, "dt": 0, "zb_rate": 10.0, "height": 7}
    hot = review.grade_sentiment(hot_pools, {"avg_chg": 5.0, "promote_rate": 40.0,
                                             "promote": 10, "count": 25}, {"up_ratio": 0.8})
    assert hot["label"] == "亢奋" and hot["score"] >= 80
    cold_pools = {"zt": 10, "dt": 25, "zb_rate": 50.0, "height": 2}
    cold = review.grade_sentiment(cold_pools, {"avg_chg": -3.0, "promote_rate": 5.0,
                                               "promote": 1, "count": 20}, {"up_ratio": 0.2})
    assert cold["label"] == "冰点" and cold["score"] <= 30
    missing = review.grade_sentiment(None, None, None)
    assert missing["score"] is None and missing["label"] == "数据不足"


def _board(code, name, chg, fund, up, down):
    return {"code": code, "name": name, "chg": chg, "fund": fund,
            "up": up, "down": down, "up_ratio": round(up / (up + down), 4) if up + down else None,
            "leader": "领涨股", "leader_chg": 10.0, "leader_code": "600000"}


def test_pick_mainlines_requires_all_three_conditions():
    sectors = {
        "industries": [
            _board("BK1", "半导体", 3.2, 6e8, 40, 5),     # 全满足
            _board("BK2", "煤炭", 2.5, -2e8, 20, 5),      # 资金净流出 → 淘汰
            _board("BK3", "银行", 0.8, 3e8, 30, 2),       # 涨幅不足 → 淘汰
            _board("BK4", "地产", 2.2, 1e8, 8, 12),       # 上涨占比 <60% → 淘汰
        ],
        "concepts": [
            _board("BK5", "机器人", 4.1, 1.2e9, 45, 3),
        ],
    }
    cands = review.pick_mainlines(sectors)
    assert [c["name"] for c in cands] == ["机器人", "半导体"]
    assert "主力大幅净流入" in cands[0]["tags"]
    assert cands[0]["streak"] == 1
    # 连续两日上榜 → streak=2 且带「连续2日」标签
    cands2 = review.pick_mainlines(sectors, [{"BK5"}])
    assert cands2[0]["streak"] == 2
    assert "连续2日" in cands2[0]["tags"]
    assert cands2[1]["streak"] == 1


# ---------------------------------------------------------------- snapshot cache

def _auto_fixture(indices=True):
    return {
        "date": "2026-12-16", "asof": "2026-12-16 16:00", "notes": [],
        "step1": {"title": "看大盘", "indices": [{"code": "000001", "name": "上证指数",
                                                  "price": 3600.0, "change_pct": 1.0,
                                                  "amount": 1e12}] if indices else [],
                  "us_indices": [], "turnover": None, "breadth": None,
                  "pools": None,
                  "grade": {"label": "偏强", "cls": "up", "score": 2,
                            "avg_chg": 1.0, "reasons": []}},
        "step2": {"title": "找主线", "industries": [], "concepts": [],
                  "losers": [], "candidates": [], "conclusion": ""},
        "step3": {"title": "辨情绪", "temperature": {"score": 55, "label": "中性",
                                                     "cls": "flat", "reasons": []},
                  "zt": None, "dt": None, "zb": None, "zb_rate": None,
                  "height": None, "ladder": [], "high": [], "zt_top": [],
                  "dt_top": [], "prev_zt": None},
    }


def test_get_auto_caches_snapshot_and_serves_past_dates(conn, monkeypatch, cn_clock):
    calls = []

    def fake_collect(c, d):
        calls.append(d)
        return _auto_fixture()

    monkeypatch.setattr(review, "collect_auto", fake_collect)
    today = cn_clock(datetime(2026, 12, 16, 16, 0, tzinfo=CN))
    a1, cached1 = review.get_auto(conn, today)
    assert cached1 is False and len(calls) == 1
    a2, cached2 = review.get_auto(conn, today)
    assert cached2 is True and len(calls) == 1      # 10 分钟内不重复拉取
    # 历史日期：有快照直接回放，不再取数
    past = date(2026, 1, 5)
    conn.execute("INSERT INTO review_snapshots (date, payload_json, created_at) "
                 "VALUES (?,?,?)", ("2026-01-05", __import__("json").dumps(_auto_fixture()),
                                    "2026-01-05T16:00:00"))
    conn.commit()
    a3, cached3 = review.get_auto(conn, past)
    assert cached3 is True and a3["step1"]["grade"]["label"] == "偏强"
    assert len(calls) == 1
    # 历史日期无快照 → LookupError
    with pytest.raises(LookupError):
        review.get_auto(conn, date(2026, 1, 6))
    # 未来日期 → ValueError
    with pytest.raises(ValueError):
        review.get_auto(conn, date(2099, 1, 1))


def test_get_auto_degraded_snapshot_retries_quickly(conn, monkeypatch, cn_clock):
    calls = []

    def fake_collect(c, d):
        calls.append(d)
        out = _auto_fixture()
        out["notes"] = ["涨跌家数暂不可用"]
        return out

    monkeypatch.setattr(review, "collect_auto", fake_collect)
    today = cn_clock(datetime(2026, 12, 16, 16, 0, tzinfo=CN))
    review.get_auto(conn, today)
    # 把快照时间改到 2 分钟前：正常快照仍有效，降级快照（有 notes）应重试
    stale = (datetime(2026, 12, 16, 15, 58, tzinfo=CN)).isoformat(timespec="seconds")
    conn.execute("UPDATE review_snapshots SET created_at = ?", (stale,))
    conn.commit()
    _, cached = review.get_auto(conn, today)
    assert cached is False and len(calls) == 2
    # 完整快照 2 分钟前采的 → 仍在 10 分钟有效期内，不重采
    conn.execute("UPDATE review_snapshots SET payload_json = ?", (__import__("json").dumps(_auto_fixture()),))
    conn.execute("UPDATE review_snapshots SET created_at = ?", (stale,))
    conn.commit()
    _, cached = review.get_auto(conn, today)
    assert cached is True and len(calls) == 2


def test_to_beijing_handles_naive_and_offset_timestamps():
    """库内时间戳统一换算到北京时间：旧数据（服务器本地裸时间）与带偏移的新数据。"""
    bj = review.to_beijing("2026-12-18T07:06:00+00:00")
    assert bj.hour == 15 and bj.minute == 6 and bj.utcoffset().total_seconds() == 8 * 3600
    assert review.to_beijing("2026-12-18T15:06:00+08:00").hour == 15
    assert review.iso_beijing("2026-12-18T15:06:00+08:00") == "2026-12-18T15:06:00+08:00"
    # 裸时间按写入时的服务器本地时间还原：机器时区是什么就是什么，不能丢字段
    naive = review.to_beijing("2026-12-18 15:06:00")
    assert naive is not None and naive.utcoffset() is not None
    assert review.to_beijing(None) is None and review.to_beijing("x") is None
    assert review.iso_beijing("x") == "x"


def test_get_auto_concurrent_calls_collect_once(conn, monkeypatch, cn_clock):
    """多个请求同时打开复盘页：当日快照只采一次（其余等锁后吃缓存）。"""
    import threading

    today = cn_clock(datetime(2026, 12, 16, 16, 0, tzinfo=CN))
    calls = []

    def fake_collect(c, d):
        calls.append(d)
        return _auto_fixture()

    monkeypatch.setattr(review, "collect_auto", fake_collect)
    barrier = threading.Barrier(4)
    errors = []

    def worker():
        c = db.connect()
        try:
            barrier.wait(timeout=10)
            review.get_auto(c, today)
        except Exception as e:      # pragma: no cover - 诊断用
            errors.append(e)
        finally:
            c.close()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors and len(calls) == 1


# ---------------------------------------------------------------- API contract

@pytest.fixture
def client():
    from webapp.app import app
    return TestClient(app)


def _make_user(username="admin01", password="supersecret", role="admin", approved=1):
    conn = db.connect()
    try:
        cur = conn.execute(
            "INSERT INTO users (username, password_hash, role, approved, created_at) "
            "VALUES (?,?,?,?,?)",
            (username, auth.hash_password(password), role, approved,
             auth._now().isoformat()))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _login(client, username="admin01", password="supersecret"):
    auth._login_hits.clear()      # 不受其它用例的登录限流计数影响
    r = client.post("/api/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return client


def test_review_requires_login(client):
    assert client.get("/api/review").status_code == 401
    assert client.get("/api/review/holdings").status_code in (401, 405)
    assert client.post("/api/review/holdings", json={"code": "600519"}).status_code == 401


def test_review_get_shape_and_plan_roundtrip(client, monkeypatch):
    _make_user()
    _login(client)
    monkeypatch.setattr(review, "collect_auto", lambda c, d: _auto_fixture())
    monkeypatch.setattr(review.quotes_mod, "fetch_quotes",
                        lambda rows: ({}, False))
    r = client.get("/api/review")
    assert r.status_code == 200, r.text
    body = r.json()
    for k in ("date", "step1", "step2", "step3", "step4", "step5"):
        assert k in body
    assert body["step1"]["grade"]["label"] == "偏强"
    assert body["step4"]["holdings"] == []
    assert body["step5"]["plan"]["summary"] == ""

    # 保存计划与各步备注
    r = client.put("/api/review/plan", json={
        "date": body["date"], "summary": "指数强、情绪中性",
        "watch_items": "上证 3600\n半导体持续性",
        "if_then": "如果高开缩量，不追",
        "notes": {"market": "量能一般", "holding": "无持仓"}})
    assert r.status_code == 200, r.text
    r2 = client.get("/api/review")
    plan = r2.json()["step5"]["plan"]
    assert plan["summary"] == "指数强、情绪中性"
    assert plan["watch_items"].startswith("上证 3600")
    assert plan["if_then"] == "如果高开缩量，不追"
    assert plan["notes"]["market"] == "量能一般"
    # 历史列表包含当日且标记已写计划
    hist = client.get("/api/review/history").json()["items"]
    assert hist and hist[0]["date"] == body["date"] and hist[0]["has_plan"] is True
    assert hist[0]["market_grade"] == "偏强"


def test_review_holdings_crud_and_evaluation(client, monkeypatch):
    _make_user()
    _login(client)
    monkeypatch.setattr(review, "collect_auto", lambda c, d: _auto_fixture())

    def fake_resolve(market, code):
        if market == "cn_stock" and code == "600519":
            return {"code": "600519", "name": "贵州茅台", "sina_code": "sh600519",
                    "secid": "1.600519", "volume_waived": 0}
        raise baseline_gen.BaselineError("未找到该代码")

    monkeypatch.setattr(baseline_gen, "resolve", fake_resolve)
    monkeypatch.setattr(review.quotes_mod, "fetch_quotes", lambda rows: ({
        "sh600519": {"price": 1200.0, "day_change_pct": -2.5, "volume_ratio": 1.8},
    }, False))

    # 非法参数
    assert client.post("/api/review/holdings", json={"code": "600519", "cost": -1}).status_code == 400
    assert client.post("/api/review/holdings", json={"code": "999999"}).status_code == 400

    r = client.post("/api/review/holdings", json={
        "market": "cn_stock", "code": "600519", "cost": 1300,
        "stop_loss": 1250, "take_profit": 1800, "thesis": "跌破年线止损"})
    assert r.status_code == 200, r.text
    hid = r.json()["holding"]["id"]
    assert r.json()["holding"]["name"] == "贵州茅台"
    # 重复添加 → 409
    assert client.post("/api/review/holdings", json={"code": "600519"}).status_code == 409

    # 复盘里能看到持仓评估：现价 1200 ≤ 止损 1250 → 触发止损
    body = client.get("/api/review").json()
    h = body["step4"]["holdings"][0]
    assert h["price"] == 1200.0 and h["pnl_pct"] == pytest.approx(-7.69, abs=0.01)
    assert h["stop_hit"] is True and h["state"] == "触发止损"
    assert h["stop_dist_pct"] == pytest.approx(-4.0, abs=0.01)
    assert body["step4"]["summary"]["stopped"] == 1
    assert any("已触发止损" in s for s in body["step5"]["suggestions"])

    # 修改止损价到 1100 → 不再触发
    r = client.patch(f"/api/review/holdings/{hid}", json={"stop_loss": 1100})
    assert r.status_code == 200 and r.json()["holding"]["stop_loss"] == 1100
    body = client.get("/api/review").json()
    assert body["step4"]["holdings"][0]["stop_hit"] is False

    # 删除
    assert client.delete(f"/api/review/holdings/{hid}").status_code == 200
    assert client.delete(f"/api/review/holdings/{hid}").status_code == 404
    assert client.get("/api/review").json()["step4"]["holdings"] == []


def test_review_holdings_are_per_user(client, monkeypatch):
    _make_user("admin01")
    _make_user("user02", role="user")
    monkeypatch.setattr(review, "collect_auto", lambda c, d: _auto_fixture())
    monkeypatch.setattr(baseline_gen, "resolve", lambda m, c: {
        "code": c, "name": "测试股", "sina_code": "sh" + c,
        "secid": "1." + c, "volume_waived": 0})
    monkeypatch.setattr(review.quotes_mod, "fetch_quotes",
                        lambda rows: ({}, False))
    _login(client, "admin01")
    r = client.post("/api/review/holdings", json={"code": "600000"})
    assert r.status_code == 200
    hid = r.json()["holding"]["id"]
    client.post("/api/logout")
    _login(client, "user02", "supersecret")
    assert client.get("/api/review").json()["step4"]["holdings"] == []
    assert client.patch(f"/api/review/holdings/{hid}", json={"cost": 1}).status_code == 404
    assert client.delete(f"/api/review/holdings/{hid}").status_code == 404


def _patch_holdings_env(monkeypatch, quotes):
    monkeypatch.setattr(review, "collect_auto", lambda c, d: _auto_fixture())
    monkeypatch.setattr(baseline_gen, "resolve", lambda m, c: {
        "code": c, "name": "测试股" + c, "sina_code": "sh" + c,
        "secid": "1." + c, "volume_waived": 0})
    monkeypatch.setattr(review.quotes_mod, "fetch_quotes",
                        lambda rows: (quotes, False))


def test_holdings_shares_defaults_and_daily_pnl(client, monkeypatch):
    """持仓数量 + 默认止损/止盈 + 当日/累计盈亏 + 每日盈亏统计。"""
    _make_user()
    _login(client)
    quotes = {
        "sh600519": {"price": 110.0, "prev_close": 105.0, "day_change_pct": 4.76},
        "sh600000": {"price": 50.0, "prev_close": 49.0, "day_change_pct": 2.04},
    }
    _patch_holdings_env(monkeypatch, quotes)

    # 默认止损/止盈：-8% / +15%
    d = client.get("/api/review/holdings/defaults").json()
    assert d == {"stop_loss_pct": 8.0, "take_profit_pct": 15.0}

    # 成本 100、数量 1000，止损/止盈留空 → 自动套用默认比例
    r = client.post("/api/review/holdings", json={
        "code": "600519", "cost": 100, "shares": 1000})
    assert r.status_code == 200, r.text
    hrow = r.json()["holding"]
    assert hrow["shares"] == 1000
    assert hrow["stop_loss"] == pytest.approx(92.0)
    assert hrow["take_profit"] == pytest.approx(115.0)

    body = client.get("/api/review").json()
    h = body["step4"]["holdings"][0]
    assert h["shares"] == 1000 and h["prev_close"] == 105.0
    assert h["market_value"] == pytest.approx(110000.0)
    assert h["cost_value"] == pytest.approx(100000.0)
    assert h["today_pnl"] == pytest.approx(5000.0)     # (110-105)*1000
    assert h["total_pnl"] == pytest.approx(10000.0)    # (110-100)*1000
    assert h["pnl_pct"] == pytest.approx(10.0)
    s = body["step4"]["summary"]
    assert s["today_pnl"] == pytest.approx(5000.0)
    assert s["today_pnl_pct"] == pytest.approx(4.76, abs=0.01)   # 5000 / (110000-5000)
    assert s["total_pnl"] == pytest.approx(10000.0)
    assert s["total_pnl_pct"] == pytest.approx(10.0)
    assert s["market_value"] == pytest.approx(110000.0)
    assert s["shares_missing"] == 0
    assert body["step4"]["defaults"] == {"stop_loss_pct": 8.0, "take_profit_pct": 15.0}

    # 打开复盘页即留档当日盈亏，并可按区间查询
    hist = body["step4"]["pnl_history"]
    assert hist["count"] == 1
    row = hist["items"][0]
    assert row["date"] == body["date"]
    assert row["today_pnl"] == pytest.approx(5000.0)
    assert row["total_pnl"] == pytest.approx(10000.0)
    assert row["today_pnl_pct"] == pytest.approx(4.76, abs=0.01)
    assert row["total_pnl_pct"] == pytest.approx(10.0)
    assert row["detail"][0]["code"] == "600519"
    assert row["detail"][0]["today_pnl"] == pytest.approx(5000.0)
    api_hist = client.get("/api/review/holdings/pnl-history?days=7").json()
    assert api_hist["count"] == 1
    assert api_hist["items"][0]["market_value"] == pytest.approx(110000.0)

    # 修改默认比例 → 新持仓按新比例；非法值 400
    r = client.put("/api/review/holdings/defaults",
                   json={"stop_loss_pct": 10, "take_profit_pct": 20})
    assert r.status_code == 200
    assert r.json() == {"stop_loss_pct": 10.0, "take_profit_pct": 20.0}
    assert client.put("/api/review/holdings/defaults", json={"stop_loss_pct": 0}).status_code == 400
    assert client.put("/api/review/holdings/defaults", json={"stop_loss_pct": 60}).status_code == 400
    assert client.put("/api/review/holdings/defaults", json={"take_profit_pct": -1}).status_code == 400
    r = client.post("/api/review/holdings", json={"code": "600000", "cost": 50, "shares": 200})
    assert r.status_code == 200
    assert r.json()["holding"]["stop_loss"] == pytest.approx(45.0)
    assert r.json()["holding"]["take_profit"] == pytest.approx(60.0)
    # 显式填写的止损/止盈不被默认覆盖
    r = client.post("/api/review/holdings", json={
        "code": "600036", "cost": 30, "stop_loss": 28, "take_profit": 36})
    assert r.json()["holding"]["stop_loss"] == 28 and r.json()["holding"]["take_profit"] == 36

    body = client.get("/api/review").json()
    s = body["step4"]["summary"]
    # 600000：今日 (50-49)*200=200，累计 (50-50)*200=0，市值 10000；600036 无数量不计金额
    assert s["today_pnl"] == pytest.approx(5200.0)
    assert s["total_pnl"] == pytest.approx(10000.0)
    assert s["market_value"] == pytest.approx(120000.0)
    assert s["shares_missing"] == 1
    assert body["step4"]["holdings"][2]["today_pnl"] is None


def test_holdings_patch_cost_fills_defaults_and_shares(client, monkeypatch):
    """后补成本价时按默认比例补齐空的止损/止盈；显式清空不再自动补。"""
    _make_user()
    _login(client)
    _patch_holdings_env(monkeypatch, {})
    r = client.post("/api/review/holdings", json={"code": "600000"})
    hid = r.json()["holding"]["id"]
    assert r.json()["holding"]["stop_loss"] is None
    assert r.json()["holding"]["take_profit"] is None
    r = client.patch(f"/api/review/holdings/{hid}", json={"cost": 50, "shares": 100})
    h = r.json()["holding"]
    assert h["shares"] == 100 and h["cost"] == 50
    assert h["stop_loss"] == pytest.approx(46.0) and h["take_profit"] == pytest.approx(57.5)
    # 改成本价：自动生成的止损/止盈跟随新成本重算
    r = client.patch(f"/api/review/holdings/{hid}", json={"cost": 100})
    h = r.json()["holding"]
    assert h["stop_loss"] == pytest.approx(92.0) and h["take_profit"] == pytest.approx(115.0)
    # 显式清空止损价 → 保留为空，不再自动补
    r = client.patch(f"/api/review/holdings/{hid}", json={"stop_loss": None})
    assert r.json()["holding"]["stop_loss"] is None
    # 手工改过的止盈价不跟随成本变动，空的止损也不补
    r = client.patch(f"/api/review/holdings/{hid}", json={"take_profit": 130})
    r = client.patch(f"/api/review/holdings/{hid}", json={"cost": 200})
    h = r.json()["holding"]
    assert h["stop_loss"] is None and h["take_profit"] == pytest.approx(130.0)
    # 持仓数量必须为正数
    assert client.patch(f"/api/review/holdings/{hid}", json={"shares": -5}).status_code == 400


def test_archive_all_pnl_overwrites_same_day(conn, monkeypatch):
    """每日盈亏按用户+日期一行覆盖写：同日多次留档不产生多行。"""
    uid = _make_user()
    conn.execute(
        "INSERT INTO review_holdings (user_id, market, code, name, sina_code, "
        "secid, cost, shares, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (uid, "cn_stock", "600519", "贵州茅台", "sh600519", "1.600519",
         100, 1000, "2026-12-18T00:00:00"))
    conn.commit()
    monkeypatch.setattr(review.quotes_mod, "fetch_quotes", lambda rows: ({
        "sh600519": {"price": 110.0, "prev_close": 105.0, "day_change_pct": 4.76},
    }, False))
    s = review.archive_all_pnl(conn, date(2026, 12, 18))
    assert s[uid]["today_pnl"] == pytest.approx(5000.0)
    monkeypatch.setattr(review.quotes_mod, "fetch_quotes", lambda rows: ({
        "sh600519": {"price": 112.0, "prev_close": 110.0, "day_change_pct": 1.82},
    }, False))
    s = review.archive_all_pnl(conn, date(2026, 12, 18))
    assert s[uid]["today_pnl"] == pytest.approx(2000.0)
    rows = conn.execute("SELECT * FROM review_pnl_daily WHERE user_id = ?",
                        (uid,)).fetchall()
    assert len(rows) == 1 and rows[0]["today_pnl"] == pytest.approx(2000.0)
    # 区间查询：命中当天，区间外不返回
    assert review.pnl_history(conn, uid, 7, date(2026, 12, 18))["count"] == 1
    assert review.pnl_history(conn, uid, 7, date(2027, 1, 20))["count"] == 0


def _seed_holding(conn, uid, **kw):
    vals = {"cost": 100.0, "shares": 1000.0, "stop_loss": 92.0, "take_profit": 115.0}
    vals.update(kw)
    conn.execute(
        "INSERT INTO review_holdings (user_id, market, code, name, sina_code, "
        "secid, cost, shares, stop_loss, take_profit, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (uid, "cn_stock", "600519", "贵州茅台", "sh600519", "1.600519",
         vals["cost"], vals["shares"], vals["stop_loss"], vals["take_profit"],
         "2026-12-18T00:00:00"))
    conn.commit()


def test_build_review_does_not_archive_intraday_into_previous_day(conn, monkeypatch):
    """交易日 15:05 前打开复盘页：默认显示当天（盘中口径），但 review_date 还是
    上一交易日，不能把当日盘中盈亏写进去。"""
    uid = _make_user()
    _seed_holding(conn, uid)
    monkeypatch.setattr(review, "collect_auto", lambda c, d: _auto_fixture())
    monkeypatch.setattr(review.quotes_mod, "fetch_quotes", lambda rows: ({
        "sh600519": {"price": 110.0, "prev_close": 105.0, "day_change_pct": 4.76,
                     "date": "2026-12-16"},
    }, False))
    # 周三 10:00 → review_date = 周二 12-15；预置周二留档
    monkeypatch.setattr(review, "cn_now", lambda: datetime(2026, 12, 16, 10, 0, tzinfo=CN))
    conn.execute(
        "INSERT INTO review_pnl_daily (user_id, date, market_value, cost_value, "
        "today_pnl, total_pnl, detail_json, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (uid, "2026-12-15", 105000.0, 100000.0, 111.0, 5000.0, "[]",
         "2026-12-15T16:00:00"))
    conn.commit()
    body = review.build_review(conn, uid)
    assert body["date"] == "2026-12-16" and body["today"] == "2026-12-16"
    row = conn.execute("SELECT today_pnl FROM review_pnl_daily WHERE user_id=? AND date=?",
                       (uid, "2026-12-15")).fetchone()
    assert row["today_pnl"] == pytest.approx(111.0)     # 上一交易日留档未被盘中数据覆盖
    assert conn.execute("SELECT COUNT(*) c FROM review_pnl_daily WHERE date=?",
                        ("2026-12-16",)).fetchone()["c"] == 0
    # 15:06 之后（review_date 已是当日）再打开 → 才留档当日
    monkeypatch.setattr(review, "cn_now", lambda: datetime(2026, 12, 16, 15, 6, tzinfo=CN))
    body = review.build_review(conn, uid, force=True)
    assert body["date"] == "2026-12-16"
    row = conn.execute("SELECT today_pnl FROM review_pnl_daily WHERE user_id=? AND date=?",
                       (uid, "2026-12-16")).fetchone()
    assert row["today_pnl"] == pytest.approx(5000.0)


def test_archive_pnl_skips_when_quotes_missing(conn, monkeypatch):
    """行情全部缺失时不覆盖已有留档（断网时打开页面不能把留档清成空）。"""
    uid = _make_user()
    _seed_holding(conn, uid)
    conn.execute(
        "INSERT INTO review_pnl_daily (user_id, date, market_value, cost_value, "
        "today_pnl, total_pnl, detail_json, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (uid, "2026-12-18", 110000.0, 100000.0, 5000.0, 10000.0, "[]",
         "2026-12-18T16:00:00"))
    conn.commit()
    monkeypatch.setattr(review.quotes_mod, "fetch_quotes", lambda rows: ({}, False))
    assert review.archive_all_pnl(conn, date(2026, 12, 18)) == {}
    row = conn.execute("SELECT today_pnl, market_value FROM review_pnl_daily "
                       "WHERE user_id=? AND date=?", (uid, "2026-12-18")).fetchone()
    assert row["today_pnl"] == pytest.approx(5000.0)
    assert row["market_value"] == pytest.approx(110000.0)


def test_archive_pnl_skips_stale_quotes_on_holiday(conn, monkeypatch):
    """法定节假日拿到的是上一交易日行情（行情日期≠留档日）：不写当日留档。"""
    uid = _make_user()
    _seed_holding(conn, uid)
    monkeypatch.setattr(review.quotes_mod, "fetch_quotes", lambda rows: ({
        "sh600519": {"price": 110.0, "prev_close": 105.0, "day_change_pct": 4.76,
                     "date": "2026-12-17"},
    }, False))
    assert review.archive_all_pnl(conn, date(2026, 12, 18)) == {}
    assert conn.execute("SELECT COUNT(*) c FROM review_pnl_daily WHERE date=?",
                        ("2026-12-18",)).fetchone()["c"] == 0


def test_evaluate_holdings_prev_close_fallback_from_change_pct(conn, monkeypatch):
    """行情缺昨收时用当日涨跌幅反推昨收，今日盈亏仍可算。"""
    uid = _make_user()
    _seed_holding(conn, uid)
    monkeypatch.setattr(review.quotes_mod, "fetch_quotes", lambda rows: ({
        "sh600519": {"price": 110.0, "day_change_pct": 10.0},
    }, False))
    h = review.evaluate_holdings(conn, uid)[0]
    assert h["prev_close"] == pytest.approx(100.0)
    assert h["today_pnl"] == pytest.approx(10000.0)   # (110-100)*1000


def test_trading_calendar_and_display_date():
    """交易日历（周末 + 法定休市日）与页面默认显示日。"""
    assert review.is_trading_day(date(2026, 12, 18)) is True
    assert review.is_trading_day(date(2026, 12, 19)) is False          # 周六
    assert review.is_trading_day(date(2026, 10, 1)) is False           # 国庆休市
    assert review.prev_trading_day(date(2026, 10, 5)) == date(2026, 9, 30)  # 跨国庆
    assert review.prev_trading_day(date(2026, 2, 24)) == date(2026, 2, 13)  # 跨春节
    # 休市日 review_date 也回退到上一交易日
    assert review.review_date(datetime(2026, 10, 5, 16, 0, tzinfo=CN)) == date(2026, 9, 30)
    # display_date：交易日 09:30 起显示当天，开盘前/周末/休市日显示上一交易日
    assert review.display_date(datetime(2026, 12, 18, 9, 29, tzinfo=CN)) == date(2026, 12, 17)
    assert review.display_date(datetime(2026, 12, 18, 9, 30, tzinfo=CN)) == date(2026, 12, 18)
    assert review.display_date(datetime(2026, 12, 19, 10, 0, tzinfo=CN)) == date(2026, 12, 18)
    assert review.display_date(datetime(2026, 10, 5, 10, 0, tzinfo=CN)) == date(2026, 9, 30)


def test_build_review_weekend_defaults_to_previous_trading_day(conn, monkeypatch):
    """休市日进入页面：默认显示上一交易日盘后信息，并照常留档该日盈亏。"""
    uid = _make_user()
    _seed_holding(conn, uid)
    monkeypatch.setattr(review, "collect_auto", lambda c, d: _auto_fixture())
    monkeypatch.setattr(review.quotes_mod, "fetch_quotes", lambda rows: ({
        "sh600519": {"price": 110.0, "prev_close": 105.0, "day_change_pct": 4.76,
                     "date": "2026-12-18"},
    }, False))
    monkeypatch.setattr(review, "cn_now", lambda: datetime(2026, 12, 19, 10, 0, tzinfo=CN))
    body = review.build_review(conn, uid)
    assert body["date"] == "2026-12-18" and body["today"] == "2026-12-18"
    row = conn.execute("SELECT today_pnl FROM review_pnl_daily WHERE user_id=? AND date=?",
                       (uid, "2026-12-18")).fetchone()
    assert row and row["today_pnl"] == pytest.approx(5000.0)
    # 默认显示日之后（周六）不能当复盘日
    with pytest.raises(ValueError):
        review.get_auto(conn, date(2026, 12, 19))


def test_build_review_history_replays_archived_pnl(conn, monkeypatch):
    """历史日期回看：持仓按当日留档逐只回放；无留档才退回实时行情并标记。"""
    uid = _make_user()
    _seed_holding(conn, uid)
    hid = conn.execute("SELECT id FROM review_holdings WHERE user_id=?",
                       (uid,)).fetchone()["id"]
    # 当天之后才添加的持仓（留档里没有）
    conn.execute(
        "INSERT INTO review_holdings (user_id, market, code, name, sina_code, "
        "secid, cost, shares, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (uid, "cn_stock", "600000", "浦发银行", "sh600000", "1.600000",
         10.0, 100.0, "2026-12-18T09:00:00"))
    conn.commit()
    monkeypatch.setattr(review, "collect_auto", lambda c, d: _auto_fixture())
    monkeypatch.setattr(review.quotes_mod, "fetch_quotes", lambda rows: ({
        "sh600519": {"price": 110.0, "prev_close": 105.0, "day_change_pct": 4.76,
                     "date": "2026-12-18"},
        "sh600000": {"price": 12.0, "prev_close": 11.8, "day_change_pct": 1.69,
                     "date": "2026-12-18"},
    }, False))
    for ds in ("2026-12-16", "2026-12-17"):
        conn.execute("INSERT INTO review_snapshots (date, payload_json, created_at) "
                     "VALUES (?,?,?)", (ds, json.dumps(_auto_fixture()),
                                        f"{ds}T16:00:00"))
    detail = [{"id": hid, "code": "600519", "name": "贵州茅台", "shares": 1000,
               "price": 105.0, "prev_close": 104.0, "change_pct": 0.96,
               "market_value": 105000.0, "today_pnl": 1000.0,
               "total_pnl": 5000.0, "pnl_pct": 5.0}]
    conn.execute(
        "INSERT INTO review_pnl_daily (user_id, date, market_value, cost_value, "
        "today_pnl, total_pnl, detail_json, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (uid, "2026-12-17", 105000.0, 100000.0, 1000.0, 5000.0,
         json.dumps(detail, ensure_ascii=False), "2026-12-17T16:00:00"))
    conn.commit()
    monkeypatch.setattr(review, "cn_now", lambda: datetime(2026, 12, 18, 16, 0, tzinfo=CN))

    # 有留档的历史日：用留档价回放，不用最新行情
    body = review.build_review(conn, uid, d=date(2026, 12, 17))
    s4 = body["step4"]
    assert s4["archived"] is True
    by_code = {h["code"]: h for h in s4["holdings"]}
    assert by_code["600519"]["price"] == 105.0
    assert by_code["600519"]["market_value"] == pytest.approx(105000.0)
    assert by_code["600519"]["today_pnl"] == pytest.approx(1000.0)
    assert by_code["600519"]["archived"] is True
    assert by_code["600000"]["price"] is None
    assert by_code["600000"]["state"] == "当日无留档"
    assert s4["summary"]["market_value"] == pytest.approx(105000.0)

    # 无留档的历史日：退回实时行情并标记 archived=False
    body = review.build_review(conn, uid, d=date(2026, 12, 16))
    s4 = body["step4"]
    assert s4["archived"] is False
    assert s4["holdings"][0]["price"] == 110.0


def test_archive_pnl_throttles_repeated_writes(conn, monkeypatch):
    """页面反复刷新时 archive_pnl(min_interval=60) 节流，超过间隔才覆盖写。"""
    uid = _make_user()
    _seed_holding(conn, uid)
    monkeypatch.setattr(review.quotes_mod, "fetch_quotes", lambda rows: ({
        "sh600519": {"price": 110.0, "prev_close": 105.0, "day_change_pct": 4.76},
    }, False))
    assert review.archive_pnl(conn, uid, date(2026, 12, 18), min_interval=60)
    monkeypatch.setattr(review.quotes_mod, "fetch_quotes", lambda rows: ({
        "sh600519": {"price": 112.0, "prev_close": 110.0, "day_change_pct": 1.82},
    }, False))
    assert review.archive_pnl(conn, uid, date(2026, 12, 18), min_interval=60) is None
    row = conn.execute("SELECT today_pnl FROM review_pnl_daily WHERE user_id=? AND date=?",
                       (uid, "2026-12-18")).fetchone()
    assert row["today_pnl"] == pytest.approx(5000.0)
    # 把上次留档时间改到 5 分钟前 → 允许覆盖
    conn.execute("UPDATE review_pnl_daily SET updated_at = datetime('now', '-5 minutes') "
                 "WHERE user_id=? AND date=?", (uid, "2026-12-18"))
    conn.commit()
    assert review.archive_pnl(conn, uid, date(2026, 12, 18), min_interval=60)
    row = conn.execute("SELECT today_pnl FROM review_pnl_daily WHERE user_id=? AND date=?",
                       (uid, "2026-12-18")).fetchone()
    assert row["today_pnl"] == pytest.approx(2000.0)


def test_archive_all_pnl_fetches_quotes_once_for_many_users(conn, monkeypatch):
    """多用户持仓合并成一次批量行情请求，且同一标的只取一次。"""
    u1 = _make_user("admin01")
    u2 = _make_user("admin02")
    conn.execute(
        "INSERT INTO review_holdings (user_id, market, code, name, sina_code, "
        "secid, cost, shares, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (u1, "cn_stock", "600519", "贵州茅台", "sh600519", "1.600519",
         100, 1000, "2026-12-18T00:00:00"))
    conn.execute(
        "INSERT INTO review_holdings (user_id, market, code, name, sina_code, "
        "secid, cost, shares, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (u2, "cn_stock", "600519", "贵州茅台", "sh600519", "1.600519",
         100, 200, "2026-12-18T00:00:00"))
    conn.commit()
    seen = []

    def fake_quotes(rows):
        seen.append([r["code"] for r in rows])
        return ({"sh600519": {"price": 110.0, "prev_close": 105.0,
                              "day_change_pct": 4.76}}, False)

    monkeypatch.setattr(review.quotes_mod, "fetch_quotes", fake_quotes)
    out = review.archive_all_pnl(conn, date(2026, 12, 18))
    assert len(seen) == 1 and seen[0] == ["600519"]
    assert out[u1]["today_pnl"] == pytest.approx(5000.0)
    assert out[u2]["today_pnl"] == pytest.approx(1000.0)


def test_holdings_summary_us_subtotal():
    """混合币种：汇总为原币种直接相加，同时单列美股小计供前端提示。"""
    hs = [
        {"id": 1, "market": "cn_stock", "shares": 100, "price": 10.0,
         "prev_close": 9.0, "cost": 8.0, "market_value": 1000.0,
         "cost_value": 800.0, "today_pnl": 100.0, "total_pnl": 200.0,
         "stop_hit": False, "target_hit": False},
        {"id": 2, "market": "us_stock", "shares": 10, "price": 100.0,
         "prev_close": 98.0, "cost": 90.0, "market_value": 1000.0,
         "cost_value": 900.0, "today_pnl": 20.0, "total_pnl": 100.0,
         "stop_hit": False, "target_hit": False},
    ]
    s = review.holdings_summary(hs)
    assert s["market_value"] == pytest.approx(2000.0)
    assert s["today_pnl"] == pytest.approx(120.0)
    assert s["total_pnl"] == pytest.approx(300.0)
    assert s["us"] == {"count": 1, "market_value": 1000.0, "cost_value": 900.0,
                       "today_pnl": 20.0, "total_pnl": 100.0}
    # 纯 A 股持仓无 us 小计
    assert review.holdings_summary(hs[:1])["us"] is None


def test_review_rejects_future_plan_date(client):
    _make_user()
    _login(client)
    r = client.put("/api/review/plan", json={"date": "2099-01-01", "summary": "x"})
    assert r.status_code == 400


# ---------------------------------------------------------------- etf + watchlist sync

def test_resolve_cn_etf_supports_sh_and_sz(monkeypatch):
    """ETF：沪市 5xxxxx / 深市 15xxxx、16xxxx，名称需含 ETF；其它代码拒绝。"""
    monkeypatch.setattr(baseline_gen, "_cn_quote_meta",
                        lambda secid: {"name": "沪深300ETF华泰柏瑞" if secid == "1.510300"
                                       else "创业板ETF易方达" if secid == "0.159915"
                                       else "白酒LOF" if secid == "0.161725"
                                       else "贵州茅台", "price": 4.0})
    r = baseline_gen.resolve("cn_etf", "510300")
    assert r["sina_code"] == "sh510300" and r["secid"] == "1.510300"
    assert r["name"] == "沪深300ETF华泰柏瑞" and r["volume_waived"] == 0
    r = baseline_gen.resolve("cn_etf", "159915")
    assert r["sina_code"] == "sz159915" and r["secid"] == "0.159915"
    r = baseline_gen.resolve("cn_etf", "161725")
    assert r["secid"] == "0.161725"
    with pytest.raises(baseline_gen.BaselineError):
        baseline_gen.resolve("cn_etf", "600519")        # 股票代码不是 ETF
    with pytest.raises(baseline_gen.BaselineError):
        baseline_gen.resolve("cn_etf", "51030")         # 位数不对
    with pytest.raises(baseline_gen.BaselineError):
        baseline_gen.resolve("cn_etf", "300001")        # 非 ETF 号段


def test_baseline_files_include_etf_and_skip_missing_ma250(conn, tmp_path):
    """ETF 进 A 股个股基线通道；没有年线的标的不导出（检测器按 price/ma250 判定）。"""
    uid = _make_user()
    conn.execute(
        "INSERT INTO instruments (user_id, market, code, name, sina_code, secid, "
        "ma250, ma250_asof, last_price, weekly_macd, volume_waived, enabled, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
        (uid, "cn_etf", "510300", "沪深300ETF", "sh510300", "1.510300",
         4.0, "2026-12-18", 4.1, "dead_cross", 0, 1))
    conn.execute(
        "INSERT INTO instruments (user_id, market, code, name, sina_code, secid, "
        "ma250, ma250_asof, last_price, weekly_macd, volume_waived, enabled, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
        (uid, "cn_stock", "600000", "浦发银行", "sh600000", "1.600000",
         None, None, None, "alive", 0, 1))
    conn.commit()
    counts = baseline_gen.generate_baseline_files(conn, baseline_dir=tmp_path)
    assert counts["cn_stock"] == 1
    data = json.loads((tmp_path / "hook_baseline.json").read_text(encoding="utf-8"))
    assert [s["code"] for s in data["stocks"]] == ["510300"]
    s = data["stocks"][0]
    assert s["sina"] == "sh510300" and s["ma250"] == 4.0 and s["weekly_macd"] == "dead_cross"


def test_holding_add_etf_creates_watchlist_and_edits_sync(client, monkeypatch):
    """持仓可加 ETF；添加持仓自动同步进自选（已有则跳过）；自选页内联维护同一份持仓；
    删除自选连带移除持仓；没有年线基线时不进自选。"""
    _make_user()
    _login(client)
    _patch_holdings_env(monkeypatch, {"sh510300": {"price": 4.2, "prev_close": 4.1,
                                                   "day_change_pct": 2.44}})

    def fake_resolve(market, code):
        if market == "cn_etf" and code == "510300":
            return {"code": "510300", "name": "沪深300ETF", "sina_code": "sh510300",
                    "secid": "1.510300", "volume_waived": 0}
        raise baseline_gen.BaselineError("未找到该代码")

    monkeypatch.setattr(baseline_gen, "resolve", fake_resolve)
    monkeypatch.setattr(baseline_gen, "build_instrument", lambda m, c: {
        **fake_resolve(m, c), "ma250": 4.0, "ma250_asof": "2026-12-18",
        "last_price": 4.1, "weekly_macd": "dead_cross", "bars": 321})

    r = client.post("/api/review/holdings", json={
        "market": "cn_etf", "code": "510300", "cost": 4.0, "shares": 10000})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["watchlist_added"] is True and body["watchlist_error"] is None
    hid = body["holding"]["id"]
    assert body["holding"]["name"] == "沪深300ETF"
    assert body["holding"]["stop_loss"] == pytest.approx(3.68)
    assert body["holding"]["take_profit"] == pytest.approx(4.6)

    items = client.get("/api/instruments").json()["items"]
    it = next(i for i in items if i["market"] == "cn_etf" and i["code"] == "510300")
    assert it["holding_id"] == hid and it["h_cost"] == 4.0 and it["h_shares"] == 10000
    assert it["ma250"] == 4.0 and it["weekly_macd"] == "dead_cross"

    # 自选页内联改持仓（同一份数据，复盘页立即可见）
    r = client.patch(f"/api/review/holdings/{hid}", json={"cost": 4.1, "shares": 5000})
    assert r.status_code == 200
    it = next(i for i in client.get("/api/instruments").json()["items"]
              if i["code"] == "510300")
    assert it["h_cost"] == 4.1 and it["h_shares"] == 5000
    body = client.get("/api/review").json()
    h = body["step4"]["holdings"][0]
    assert h["market"] == "cn_etf" and h["market_value"] == pytest.approx(21000.0)
    assert h["today_pnl"] == pytest.approx(500.0)     # (4.2-4.1)*5000

    # 再次手动加回同一标的到自选 → 不再重复（已有自选），持仓仍唯一
    assert client.post("/api/review/holdings", json={
        "market": "cn_etf", "code": "510300"}).status_code == 409

    # 删除自选 → 连带移除对应持仓
    r = client.delete(f"/api/instruments/{it['id']}")
    assert r.json()["removed_holding"] is True
    assert client.get("/api/review").json()["step4"]["holdings"] == []


def test_holding_add_watchlist_failure_does_not_block_holding(client, monkeypatch):
    """自选同步失败（基线数据源不可用）不阻塞持仓保存，并如实回报原因。"""
    _make_user()
    _login(client)
    _patch_holdings_env(monkeypatch, {})
    monkeypatch.setattr(baseline_gen, "resolve", lambda m, c: {
        "code": c, "name": "测试股", "sina_code": "sh" + c,
        "secid": "1." + c, "volume_waived": 0})

    def boom(m, c):
        raise RuntimeError("upstream timeout")

    monkeypatch.setattr(baseline_gen, "build_instrument", boom)
    r = client.post("/api/review/holdings", json={"code": "600519", "cost": 100})
    assert r.status_code == 200, r.text
    assert r.json()["watchlist_added"] is False
    assert "行情数据源请求失败" in r.json()["watchlist_error"]
    assert client.get("/api/instruments").json()["items"] == []
    assert len(client.get("/api/review").json()["step4"]["holdings"]) == 1

    # 基线没有年线 → 不进自选（避免把无年线标的喂给检测器）
    monkeypatch.setattr(baseline_gen, "build_instrument", lambda m, c: {
        "code": c, "name": "测试股", "sina_code": "sh" + c, "secid": "1." + c,
        "ma250": None, "ma250_asof": None, "last_price": None,
        "weekly_macd": "alive", "volume_waived": 0, "bars": 0})
    r = client.post("/api/review/holdings", json={"code": "600000"})
    assert r.status_code == 200
    assert r.json()["watchlist_added"] is False
    assert "年线" in r.json()["watchlist_error"]


def test_backfill_watchlist_from_holdings(conn, monkeypatch):
    """启动补齐：历史持仓自动进自选（零网络优先用持仓行信息），已有自选的跳过。"""
    uid = _make_user()
    _seed_holding(conn, uid)
    monkeypatch.setattr(baseline_gen, "build_instrument",
                        lambda m, c: {"code": c, "name": "贵州茅台", "sina_code": "sh" + c,
                                      "secid": "1." + c, "ma250": 1500.0,
                                      "ma250_asof": "2026-12-18", "last_price": 1510.0,
                                      "weekly_macd": "alive", "volume_waived": 0,
                                      "bars": 321})
    app_mod._backfill_watchlist_from_holdings()
    rows = conn.execute("SELECT market, code, ma250 FROM instruments WHERE user_id=?",
                        (uid,)).fetchall()
    assert [(r["market"], r["code"], r["ma250"]) for r in rows] == [
        ("cn_stock", "600519", 1500.0)]
    # 再跑一次不重复
    app_mod._backfill_watchlist_from_holdings()
    n = conn.execute("SELECT COUNT(*) FROM instruments WHERE user_id=?",
                     (uid,)).fetchone()[0]
    assert n == 1


# ---------------------------------------------------------------- sina fallbacks

def test_limit_cap_by_board_and_st():
    assert review._limit_cap("600000", "浦发银行") == 10.0
    assert review._limit_cap("300750", "宁德时代") == 20.0
    assert review._limit_cap("688981", "中芯国际") == 20.0
    assert review._limit_cap("920023", "*ST田野") == 30.0
    assert review._limit_cap("000001", "ST某股") == 5.0


def test_parse_sina_boards_fields():
    raw = ('var S_Finance_bankuai_sinaindustry = {"new_blhy":"new_blhy,玻璃行业,'
           '19,12.84,0.0094,0.0738,265146222,4120454982,sz300395,1.832,65.600,'
           '1.180,菲利华"};')
    out = review._parse_sina_boards(raw)
    assert len(out) == 1
    b = out[0]
    assert b["name"] == "玻璃行业" and b["chg"] == 0.07
    assert b["count"] == 19 and b["leader"] == "菲利华"
    assert b["leader_chg"] == 1.832 and b["fund"] is None


def test_pick_mainlines_sina_fallback_uses_strength_only():
    sectors = {"source": "sina", "industries": [
        {"code": "hy1", "name": "摩托车", "chg": 3.1, "fund": None, "up": None,
         "down": None, "up_ratio": None, "count": 6, "leader": "甲", "leader_chg": 10.0},
        {"code": "hy2", "name": "家电", "chg": 1.2, "fund": None, "up": None,
         "down": None, "up_ratio": None, "count": 40, "leader": "乙", "leader_chg": 3.0},
    ], "concepts": []}
    cands = review.pick_mainlines(sectors)
    assert [c["name"] for c in cands] == ["摩托车"]
    assert "缺资金/广度数据" in cands[0]["tags"]


def test_collect_auto_degrades_when_eastmoney_unavailable(conn, monkeypatch):
    monkeypatch.setattr(review, "fetch_indices", lambda: ([
        {"code": "000001", "name": "上证指数", "price": 3600.0,
         "change_pct": 0.5, "amount": 5e11}], "sina"))
    monkeypatch.setattr(review, "fetch_us_indices", lambda: [])
    monkeypatch.setattr(review, "fetch_breadth", lambda: {
        "up": 3000, "down": 2400, "flat": 100, "total": 5500,
        "up_ratio": 0.5455, "limit_up_est": 45, "limit_down_est": 8,
        "source": "sina-hs_a"})
    monkeypatch.setattr(review, "fetch_pools", lambda d: None)
    monkeypatch.setattr(review, "fetch_sectors", lambda: {
        "industries": [{"code": "hy1", "name": "半导体", "chg": 2.8, "fund": None,
                        "up": None, "down": None, "up_ratio": None, "count": 80,
                        "leader": "甲", "leader_chg": 10.0}],
        "concepts": [], "losers": [], "errors": [], "source": "sina"})
    auto = review.collect_auto(conn, date(2026, 12, 16))
    notes = " ".join(auto["notes"])
    assert "新浪全市场兜底" in notes
    assert "估算" in notes
    assert "新浪兜底口径" in notes
    assert auto["step1"]["pools"]["estimated"] is True
    assert auto["step1"]["pools"]["zt"] == 45
    assert auto["step3"]["zt"] == 45 and auto["step3"]["zb_rate"] is None
    assert auto["step2"]["candidates"][0]["name"] == "半导体"
    assert auto["step3"]["temperature"]["score"] is not None


# ---------------------------------------------------------------- mainline history

def _cand(code, name, kind="行业", chg=3.0, fund=1e9, tags=None):
    return {"code": code, "name": name, "kind": kind, "chg": chg,
            "fund": fund, "tags": tags or []}


def _snap(cands, boards=True):
    return {"step2": {
        "candidates": cands,
        "industries": [{"code": "x", "name": "x", "chg": 1.0}] if boards else [],
        "concepts": []}}


def _put_snapshot(conn, d, payload):
    conn.execute("INSERT INTO review_snapshots (date, payload_json, created_at) "
                 "VALUES (?,?,?)",
                 (d, json.dumps(payload, ensure_ascii=False), d + "T16:00:00"))
    conn.commit()


def test_mainline_history_days_streaks_and_range(conn):
    rows = [
        ("2026-12-01", _snap([
            _cand("bk1", "半导体", chg=3.2, fund=1e9, tags=["主力净流入", "连续 2 日"]),
            _cand("gn1", "算力", kind="概念", chg=2.5, fund=5e8, tags=["主力净流入"])])),
        ("2026-12-02", _snap([_cand("bk1", "半导体", chg=2.8, fund=2e9, tags=["连续 3 日"])])),
        ("2026-12-03", _snap([_cand("bk1", "半导体", chg=2.1, fund=1e9, tags=["连续 4 日"])])),
        ("2026-12-04", _snap([
            _cand("gn1", "算力", kind="概念", chg=3.0, fund=1e9, tags=["主力净流入", "连续 2 日"])])),
        ("2026-12-07", _snap([_cand("bk1", "半导体", chg=2.5, fund=1.5e9, tags=["连续 2 日"])])),
        ("2026-12-08", _snap([_cand("bk1", "半导体", chg=3.5, fund=3e9, tags=["连续 3 日"])])),
        ("2026-12-09", _snap([], boards=False)),   # 全空降级快照：不参与统计
        ("2026-12-10", _snap([_cand("bk1", "半导体", chg=2.6, fund=1e9)])),
    ]
    for d, p in rows:
        _put_snapshot(conn, d, p)

    out = review.mainline_history(conn, days=30, end=date(2026, 12, 10))
    assert out["start"] == "2026-11-11" and out["end"] == "2026-12-10"
    assert out["snapshot_days"] == 7
    assert out["dates"] == ["2026-12-10", "2026-12-08", "2026-12-07",
                            "2026-12-04", "2026-12-03", "2026-12-02", "2026-12-01"]
    assert [it["name"] for it in out["items"]] == ["半导体", "算力"]

    semi = out["items"][0]
    assert semi["days"] == 6 and semi["max_streak"] == 3 and semi["cur_streak"] == 3
    assert semi["dates"] == ["2026-12-10", "2026-12-08", "2026-12-07",
                             "2026-12-03", "2026-12-02", "2026-12-01"]
    assert semi["last_date"] == "2026-12-10" and semi["first_date"] == "2026-12-01"
    assert semi["avg_chg"] == 2.78 and semi["max_chg"] == 3.5
    assert semi["total_fund"] == 9.5e9 and semi["has_fund"] is True
    assert semi["top_tags"] == ["主力净流入"]      # "连续 N 日" 标签不计入

    algo = out["items"][1]
    assert algo["days"] == 2 and algo["max_streak"] == 1 and algo["cur_streak"] == 0
    assert algo["kind"] == "概念" and algo["avg_chg"] == 2.75
    assert algo["total_fund"] == 1.5e9

    # by_date 倒序、跳过全空降级快照
    assert [r["date"] for r in out["by_date"]][:2] == ["2026-12-10", "2026-12-08"]
    assert "2026-12-09" not in [r["date"] for r in out["by_date"]]
    assert out["by_date"][0]["candidates"][0]["name"] == "半导体"
    assert out["by_date"][0]["candidates"][0]["chg"] == 2.6

    # 区间过滤：近 5 天 = 12-06 ~ 12-10，只剩 12-07/12-08/12-10
    out5 = review.mainline_history(conn, days=5, end=date(2026, 12, 10))
    assert out5["start"] == "2026-12-06" and out5["snapshot_days"] == 3
    assert [it["name"] for it in out5["items"]] == ["半导体"]
    assert out5["items"][0]["days"] == 3 and out5["items"][0]["max_streak"] == 3
    assert out5["items"][0]["cur_streak"] == 3

    # 区间内无快照：空结果而非报错
    empty = review.mainline_history(conn, days=7, end=date(2026, 11, 1))
    assert empty["snapshot_days"] == 0 and empty["items"] == [] and empty["by_date"] == []


def test_mainline_history_counts_quiet_days_without_items(conn):
    """有板块数据但当日无主线候选：算有效快照日，但不出现在题材列表里。"""
    _put_snapshot(conn, "2026-12-10", _snap([]))
    out = review.mainline_history(conn, days=7, end=date(2026, 12, 10))
    assert out["snapshot_days"] == 1 and out["items"] == []
    assert out["by_date"] == [{"date": "2026-12-10", "candidates": []}]


def test_mainline_history_long_holiday_gap_breaks_streak(conn):
    """相邻快照但自然日间隔 > 4 天（长假）：不算连续上榜。"""
    c = [_cand("bk1", "半导体", chg=3.0)]
    _put_snapshot(conn, "2026-11-27", _snap(c))
    _put_snapshot(conn, "2026-12-07", _snap(c))
    out = review.mainline_history(conn, days=30, end=date(2026, 12, 10))
    it = out["items"][0]
    assert it["days"] == 2 and it["max_streak"] == 1 and it["cur_streak"] == 1


def test_mainline_history_requires_login_and_contract(client, conn):
    from webapp.app import app
    assert TestClient(app).get("/api/review/mainlines").status_code == 401
    _make_user()
    _login(client)
    _put_snapshot(conn, "2026-12-10", _snap([
        _cand("bk1", "半导体", chg=3.1, fund=1e9, tags=["主力净流入"])]))
    r = client.get("/api/review/mainlines?days=7&end=2026-12-10")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["end"] == "2026-12-10" and body["days"] == 7
    assert body["items"][0]["name"] == "半导体" and body["items"][0]["days"] == 1
    assert body["by_date"][0]["date"] == "2026-12-10"
    # days 钳制到 1..365，非法 end → 400
    assert client.get("/api/review/mainlines?days=999").json()["days"] == 365
    assert client.get("/api/review/mainlines?days=0").json()["days"] == 1
    assert client.get("/api/review/mainlines?end=bad-date").status_code == 400
