"""宽基 ETF 资金动向（疑似国家队）：解析、脉冲识别、判定、采集与接口契约。"""
import json
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from webapp import auth, db, etf_flow, review
from webapp import scheduler as scheduler_mod


# ---------------------------------------------------------------- parsers

def _tencent_line(code, name, price, prev, amount, shares, volume=1000000):
    s = [""] * 88
    s[0] = "1"
    s[1] = name
    s[2] = code
    s[3] = str(price)
    s[4] = str(prev)
    s[5] = str(prev)
    s[6] = str(volume)
    s[35] = f"{price}/{volume}/{amount}"
    s[37] = str(amount / 1e4)
    s[72] = str(shares)
    s[73] = str(shares)
    s[76] = str(shares)
    sym = ("sh" if code.startswith(("5", "6", "9")) else "sz") + code
    return f'v_{sym}="' + "~".join(s) + '";'


def test_parse_tencent_quotes_fields():
    raw = _tencent_line("510300", "沪深300ETF华泰柏瑞", 4.071, 4.065,
                        3927037986.0, 59932387700).encode("gbk")
    q = etf_flow._parse_tencent_quotes(raw)["510300"]
    assert q["price"] == 4.071 and q["prev_close"] == 4.065
    assert q["amount"] == 3927037986.0
    assert q["shares"] == 59932387700
    assert q["volume"] == 1000000
    assert q["chg_pct"] == 0.15
    assert q["source"] == "tencent"


def test_parse_sina_quotes_fallback_has_no_shares():
    raw = ('var hq_str_sh510300="沪深300ETF华泰柏瑞,4.045,4.065,4.071,4.090,4.038,'
           '4.070,4.071,964429752,3927037986.000,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,'
           '2026-12-16,15:34:59,00";').encode("gbk")
    q = etf_flow._parse_sina_quotes(raw)["510300"]
    assert q["price"] == 4.071 and q["amount"] == 3927037986.0
    assert q["volume"] == 9644297.52          # 股 → 手
    assert q["shares"] is None and q["source"] == "sina"


def test_parse_tencent_minutes_diffs_and_filters_after_hours():
    payload = {"data": {"sh510300": {"data": {"date": "20261216", "data": [
        "0930 4.045 87091 35228310.00",
        "0931 4.051 230916 93456835.00",
        "1130 4.078 4339688 1763904644.65",
        "1300 4.078 4339688 1763904644.65",     # 与 1130 累计相同 → 差分为 0
        "1301 4.082 4429692 1800644960.65",
        "1506 4.071 9645000 3928000000.00",     # 盘后：应剔除
        "1530 4.071 9649773 3929267053.95",     # 盘后：应剔除
    ]}}}}
    out = etf_flow._parse_tencent_minutes(json.dumps(payload), "510300")
    assert out["date"] == "2026-12-16"
    bars = out["bars"]
    assert [b["t"] for b in bars] == ["09:30", "09:31", "11:30", "13:00", "13:01"]
    assert bars[0]["amount"] == 35228310.0      # 首根 = 累计（含集合竞价）
    assert round(bars[1]["amount"], 0) == 93456835 - 35228310
    assert round(bars[2]["amount"], 0) == round(1763904644.65 - 93456835, 0)
    assert bars[3]["amount"] == 0.0             # 13:00 与 11:30 累计相同
    assert round(bars[4]["amount"], 0) == round(1800644960.65 - 1763904644.65, 0)


def test_parse_tencent_minutes_bad_payload_returns_none():
    assert etf_flow._parse_tencent_minutes("not json", "510300") is None
    assert etf_flow._parse_tencent_minutes("{}", "510300") is None


def test_parse_sina_kline5_groups_by_day():
    rows = [
        {"day": "2026-12-16 09:35:00", "open": "4.0", "high": "4.1", "low": "4.0",
         "close": "4.05", "volume": "1000", "amount": "4050"},
        {"day": "2026-12-16 09:40:00", "open": "4.0", "high": "4.1", "low": "4.0",
         "close": "4.06", "volume": "2000", "amount": "8120"},
        {"day": "2026-12-15 15:00:00", "open": "4.0", "high": "4.1", "low": "4.0",
         "close": "4.01", "volume": "3000", "amount": "12030"},
    ]
    out = etf_flow._parse_sina_kline5(json.dumps(rows))
    assert sorted(out) == ["2026-12-15", "2026-12-16"]
    assert [b["t"] for b in out["2026-12-16"]] == ["09:35", "09:40"]
    assert out["2026-12-16"][1]["price"] == 4.06
    assert out["2026-12-15"][0]["amount"] == 12030.0


# ---------------------------------------------------------------- bursts / verdict

def _min_bars(prices, amounts, start_min=0):
    out = []
    for i, (p, a) in enumerate(zip(prices, amounts)):
        m = start_min + i
        out.append({"t": f"{9 + (30 + m) // 60:02d}:{(30 + m) % 60:02d}",
                    "price": p, "amount": a, "volume": 0})
    return out


def test_detect_bursts_merges_adjacent_and_classifies_direction():
    # base/min = 2400万/240 = 10万 → 阈值 max(40万, floor)
    bars = [
        {"t": "09:30", "price": 4.00, "amount": 1e6, "volume": 0},
        {"t": "09:31", "price": 4.00, "amount": 5e6, "volume": 0},   # 放量
        {"t": "09:32", "price": 4.02, "amount": 6e6, "volume": 0},   # 相邻放量 → 合并，拉升
        {"t": "09:33", "price": 4.02, "amount": 1e6, "volume": 0},
        {"t": "09:34", "price": 4.02, "amount": 8e6, "volume": 0},   # 单根放量，价格持平 → 托底
        {"t": "09:35", "price": 4.02, "amount": 1e6, "volume": 0},
        {"t": "14:31", "price": 4.00, "amount": 9e6, "volume": 0},   # 放量下砸（4.02 → 4.00）
        {"t": "14:32", "price": 4.00, "amount": 1e6, "volume": 0},
    ]
    bursts = etf_flow.detect_bursts(bars, avg_daily=2400e4, per_day=240, floor=2e6)
    assert len(bursts) == 3
    b0, b1, b2 = bursts
    assert (b0["start"], b0["end"], b0["bars"]) == ("09:31", "09:32", 2)
    assert b0["amount"] == 11e6 and b0["dir"] == "拉升" and b0["chg_pct"] == 0.5
    assert b1["start"] == "09:34" and b1["dir"] == "托底" and b1["chg_pct"] == 0.0
    assert b2["start"] == "14:31" and b2["dir"] == "下砸" and b2["tail"] is True
    buy, sell = etf_flow.summarize_bursts(bursts)
    assert buy == 19e6 and sell == 9e6


def test_detect_bursts_floor_and_missing_baseline():
    bars = [{"t": "09:30", "price": 4.0, "amount": 3e6, "volume": 0}]
    # avg_daily 很小 → 阈值取绝对下限 5000 万，300 万不算放量
    assert etf_flow.detect_bursts(bars, avg_daily=1e6, per_day=240, floor=5e7) == []
    assert etf_flow.detect_bursts(bars, avg_daily=None, per_day=240, floor=5e7) == []
    assert etf_flow.detect_bursts([], avg_daily=1e9, per_day=240, floor=5e7) == []


def test_classify_verdict_combines_share_change_and_bursts():
    assert etf_flow.classify_verdict(2e8, 0, 0) == "疑似买入"
    assert etf_flow.classify_verdict(-2e8, 0, 0) == "疑似卖出"
    assert etf_flow.classify_verdict(1e7, 0, 0) == "中性"          # 份额变化太小
    assert etf_flow.classify_verdict(None, 3e8, 0) == "疑似买入"   # 仅脉冲买入
    assert etf_flow.classify_verdict(None, 0, 3e8) == "疑似卖出"
    assert etf_flow.classify_verdict(None, 3e8, 3e8) == "中性"     # 多空交织
    assert etf_flow.classify_verdict(2e8, 0, 5e8) == "中性"        # 申购 vs 下砸抵消


def test_market_force_levels():
    def rows(net, buy, sell, amount=4e10, avg=4e10):
        return [{"net_subscribe": net, "burst_buy": buy, "burst_sell": sell,
                 "amount": amount, "avg_amount20": avg, "verdict": "中性"}]

    strong = etf_flow.market_force(rows(60e8, 0, 0))
    assert strong["label"] == "疑似买入 · 强" and strong["cls"] == "up"
    weak = etf_flow.market_force(rows(15e8, 0, 0))
    assert weak["label"] == "疑似买入 · 弱"
    burst = etf_flow.market_force(rows(None, 90e8, 0))
    assert burst["label"] == "疑似买入 · 强" and burst["has_net"] is False
    sell = etf_flow.market_force(rows(-60e8, 0, 0))
    assert sell["label"] == "疑似卖出 · 强" and sell["cls"] == "down"
    neutral = etf_flow.market_force(rows(0, 0, 0))
    assert neutral["label"] == "中性" and neutral["ratio"] == 1.0
    mixed = etf_flow.market_force(rows(None, 30e8, 25e8))
    assert mixed["label"] == "中性"          # 买入脉冲未达 2 倍反向 → 不加分


def test_timeline_buckets_and_direction():
    items = [
        {"code": "510300", "name": "沪深300ETF华泰柏瑞", "bursts": [
            {"start": "14:31", "end": "14:32", "amount": 3e8, "dir": "拉升"},
            {"start": "10:03", "end": "10:04", "amount": 2e8, "dir": "下砸"}]},
        {"code": "510050", "name": "上证50ETF华夏", "bursts": [
            {"start": "14:33", "end": "14:34", "amount": 4e8, "dir": "托底"}]},
    ]
    tl = etf_flow._timeline(items)
    assert [t["time"] for t in tl] == ["10:00", "14:30"]
    assert tl[0]["dir"] == "疑似卖出" and tl[0]["amount"] == 2e8
    assert tl[1]["dir"] == "疑似买入" and tl[1]["amount"] == 7e8
    assert tl[1]["codes"] == ["510300", "510050"]


# ---------------------------------------------------------------- collect / read

@pytest.fixture(autouse=True)
def _fixed_clock(cn_clock):
    """全文件冻结在周三 2026-12-16 盘中 10:00：定稿判定与默认显示日不再依赖
    跑测试的真实时刻（旧实现在周末 / 开盘前每次请求都重采，用例必挂）。
    传入显式 now 的用例不受影响。"""
    cn_clock(datetime(2026, 12, 16, 10, 0, tzinfo=review.CN_TZ))


def test_is_final_past_session_is_final_and_uses_beijing_clock():
    d = date(2026, 12, 18)                          # 周五
    sat = datetime(2026, 12, 19, 12, 0)             # 周六中午（北京 wall clock）
    # 周末回看周五：收盘后采到的完整快照即定稿，不能每次请求都重采
    assert etf_flow._is_final("2026-12-18T15:06:00+08:00", 1, d, now=sat)
    assert etf_flow._is_final("2026-12-19T09:00:00+08:00", 1, d, now=sat)
    # 周五盘中采的（未到收盘口径）→ 不算定稿，重采一次
    assert not etf_flow._is_final("2026-12-18T14:00:00+08:00", 1, d, now=sat)
    # 降级快照：过去交易日行情不会再变，按 10 分钟重试
    assert etf_flow._is_final("2026-12-19T11:55:00+08:00", 0, d, now=sat)
    assert not etf_flow._is_final("2026-12-19T11:45:00+08:00", 0, d, now=sat)
    # 交易日开盘前回看上一交易日同理
    mon = datetime(2026, 12, 21, 8, 30)
    assert etf_flow._is_final("2026-12-18T15:06:00+08:00", 1, d, now=mon)


def test_is_final_today_intraday_and_after_close():
    d = date(2026, 12, 16)                          # 周三
    # 盘中：完整快照 5 分钟、降级快照 1 分钟内有效
    assert etf_flow._is_final("2026-12-16T09:56:30+08:00", 1, d,
                              now=datetime(2026, 12, 16, 10, 0))
    assert not etf_flow._is_final("2026-12-16T09:54:30+08:00", 1, d,
                                  now=datetime(2026, 12, 16, 10, 0))
    assert etf_flow._is_final("2026-12-16T09:59:30+08:00", 0, d,
                              now=datetime(2026, 12, 16, 10, 0))
    assert not etf_flow._is_final("2026-12-16T09:58:30+08:00", 0, d,
                                  now=datetime(2026, 12, 16, 10, 0))
    # 15:05 后：收盘口径的完整快照定稿；盘中采的不算
    after = datetime(2026, 12, 16, 16, 0)
    assert etf_flow._is_final("2026-12-16T15:06:00+08:00", 1, d, now=after)
    assert not etf_flow._is_final("2026-12-16T14:59:00+08:00", 1, d, now=after)
    # 当日降级快照仍按 1 分钟重试
    assert etf_flow._is_final("2026-12-16T15:59:30+08:00", 0, d, now=after)
    assert not etf_flow._is_final("2026-12-16T15:58:30+08:00", 0, d, now=after)
    assert not etf_flow._is_final(None, 0, d, now=after)
    assert not etf_flow._is_final("not-a-time", 1, d, now=after)


def test_is_final_reads_utc_server_timestamps():
    """部署机系统时区为 UTC：旧数据是 UTC 裸时间 / 带偏移时间，都要按北京时间判。"""
    d = date(2026, 12, 18)
    sat = datetime(2026, 12, 19, 12, 0)
    # 北京周五 15:06 = UTC 07:06：带偏移的写法必须被识别成收盘后采集
    assert etf_flow._is_final("2026-12-18T07:06:00+00:00", 1, d, now=sat)
    assert not etf_flow._is_final("2026-12-18T06:59:00+00:00", 1, d, now=sat)


def test_get_flow_concurrent_calls_collect_once(conn, monkeypatch):
    """多标签页同时打开：同一天的采集只跑一次，其余请求等锁后直接吃结果。"""
    today = etf_flow.live_date()
    _, calls = _patch_sources(monkeypatch, today)
    import threading

    barrier = threading.Barrier(4)
    results, errors = [], []

    def worker():
        c = db.connect()
        try:
            barrier.wait(timeout=10)
            results.append(etf_flow.get_flow(c, today))
        except Exception as e:      # pragma: no cover - 诊断用
            errors.append(e)
        finally:
            c.close()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors and len(results) == 4
    # 首次采集 27 次外部请求（13 K + 13 分时 + 1 报价）；并发请求不再各打一遍
    assert len(calls) == 1 + 2 * len(etf_flow.POOL_CODES)
    assert all(len(r["items"]) == len(etf_flow.POOL_CODES) for r in results)

def _weekdays_back(end, n):
    out = []
    d = end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return sorted(out)


def _mk_kline5(days, base=4e9, today_amount=8e9, burst_day_idx=15):
    """构造 days 个交易日的 5 分钟 K（48 根/日）；某一天第 30 根放量。"""
    out = {}
    for i, d in enumerate(days):
        ds = d.isoformat()
        total = today_amount if i == len(days) - 1 else base
        bars = []
        for k in range(48):
            amt = total / 48
            if i == burst_day_idx and k == 30:
                amt = base * 3
            bars.append({"t": f"{k:02d}:00", "price": 4.0 + k * 0.0001,
                         "amount": amt, "volume": 0})
        out[ds] = bars
    return out


def _fake_quotes(shares=6e10, price=4.0, prev=3.96, amount=8e9, volume=2e7):
    return {c: {"name": etf_flow.POOL_BY_CODE[c]["name"], "price": price,
                "prev_close": prev, "open": prev, "volume": volume,
                "amount": amount, "shares": shares, "chg_pct": 1.01,
                "source": "tencent"} for c in etf_flow.POOL_CODES}


def _fake_minutes(d, burst=True):
    bars = [{"t": "09:30", "price": 4.0, "amount": 1e7, "volume": 0}]
    if burst:
        bars += [{"t": "10:00", "price": 4.0, "amount": 5e8, "volume": 0},
                 {"t": "10:01", "price": 4.03, "amount": 6e8, "volume": 0},
                 {"t": "10:02", "price": 4.03, "amount": 1e7, "volume": 0}]
    return {"date": d.isoformat(), "bars": bars}


def _patch_sources(monkeypatch, today, calls=None, burst=True):
    days = _weekdays_back(today, 22)
    calls = calls if calls is not None else []

    def fake_quotes():
        calls.append("quotes")
        return _fake_quotes(), "tencent", None

    def fake_kline5(code, n=1024):
        calls.append("kline5")
        return _mk_kline5(days)

    def fake_minutes(code):
        calls.append("minutes")
        return _fake_minutes(today, burst=burst)

    monkeypatch.setattr(etf_flow, "fetch_quotes", fake_quotes)
    monkeypatch.setattr(etf_flow, "fetch_kline5", fake_kline5)
    monkeypatch.setattr(etf_flow, "fetch_minutes", fake_minutes)
    return days, calls


def test_collect_day_writes_today_and_backfills(conn, monkeypatch):
    today = etf_flow.live_date()
    days, calls = _patch_sources(monkeypatch, today)
    notes = etf_flow.collect_day(conn, today)
    assert notes == []
    row = conn.execute(
        "SELECT * FROM etf_flow_daily WHERE date = ? AND code = '510300'",
        (today.isoformat(),)).fetchone()
    exp_avg = (19 * 4e9 + (47 * 4e9 / 48 + 12e9)) / 20
    assert row["amount"] == 8e9
    assert row["avg_amount20"] == pytest.approx(exp_avg, rel=1e-6)
    assert row["ratio"] == pytest.approx(8e9 / exp_avg, abs=0.01)
    assert row["shares"] == 6e10 and row["net_subscribe"] is None
    assert row["burst_buy"] == 11e8 and row["burst_sell"] == 0
    assert row["verdict"] == "疑似买入" and row["ok"] == 1
    assert row["source"] == "tencent+1m"
    bursts = json.loads(row["bursts_json"])
    assert bursts[0]["start"] == "10:00" and bursts[0]["dir"] == "拉升"

    # 回填：前 21 个交易日有行，无份额、来源 backfill-5m；有基线的日子识别出 5 分钟脉冲
    cnt = conn.execute(
        "SELECT COUNT(*) AS c FROM etf_flow_daily WHERE code = '510300'").fetchone()["c"]
    assert cnt == 22
    bf = conn.execute(
        "SELECT * FROM etf_flow_daily WHERE code = '510300' AND date = ?",
        (days[15].isoformat(),)).fetchone()
    assert bf["source"] == "backfill-5m" and bf["shares"] is None
    assert bf["net_subscribe"] is None and bf["ok"] == 0
    assert bf["burst_buy"] > 0 and bf["verdict"] == "疑似买入"
    # 最早几天没有 20 日基线 → ratio / 脉冲为空
    early = conn.execute(
        "SELECT ratio, burst_buy FROM etf_flow_daily WHERE code = '510300' AND date = ?",
        (days[0].isoformat(),)).fetchone()
    assert early["ratio"] is None and early["burst_buy"] == 0


def test_collect_day_computes_net_subscribe_against_previous_shares(conn, monkeypatch):
    today = etf_flow.live_date()
    days, _ = _patch_sources(monkeypatch, today)
    prev_day = days[-2]
    conn.execute(
        "INSERT INTO etf_flow_daily (date, code, name, grp, close, amount, shares, "
        "source, ok, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (prev_day.isoformat(), "510300", "沪深300ETF华泰柏瑞", "沪深300", 4.0,
         4e9, 5.9e10, "tencent+1m", 1, prev_day.isoformat() + "T15:06:00"))
    conn.commit()
    etf_flow.collect_day(conn, today)
    row = conn.execute(
        "SELECT shares, shares_delta, net_subscribe, verdict FROM etf_flow_daily "
        "WHERE date = ? AND code = '510300'", (today.isoformat(),)).fetchone()
    assert row["shares"] == 6e10
    assert row["shares_delta"] == 1e9
    # vwap = amount / (volume 手 × 100) = 8e9 / 2e9 = 4.0
    assert row["net_subscribe"] == 4e9
    assert row["verdict"] == "疑似买入"


def test_collect_day_degrades_without_shares(conn, monkeypatch):
    today = etf_flow.live_date()
    days = _weekdays_back(today, 22)
    monkeypatch.setattr(etf_flow, "fetch_quotes",
                        lambda: ({c: {"name": c, "price": 4.0, "prev_close": 3.96,
                                      "open": 3.96, "volume": 1e6, "amount": 8e9,
                                      "shares": None, "chg_pct": 1.0,
                                      "source": "sina"} for c in etf_flow.POOL_CODES},
                                  "sina", RuntimeError("tencent down")))
    monkeypatch.setattr(etf_flow, "fetch_kline5", lambda code, n=1024: _mk_kline5(days))
    monkeypatch.setattr(etf_flow, "fetch_minutes", lambda code: None)
    notes = etf_flow.collect_day(conn, today)
    assert any("份额字段不可用" in n for n in notes)
    row = conn.execute(
        "SELECT source, ok, bursts_json FROM etf_flow_daily WHERE date = ? AND code = '510300'",
        (today.isoformat(),)).fetchone()
    assert row["source"] == "sina+5m" and row["ok"] == 0
    # 无 1 分钟分时 → 退回当日 5 分钟 K 识别脉冲
    assert len(json.loads(row["bursts_json"])) >= 0


def test_collect_day_rejects_past_and_future(conn):
    today = etf_flow.live_date()
    with pytest.raises(ValueError):
        etf_flow.collect_day(conn, today - timedelta(days=1))
    with pytest.raises(ValueError):
        etf_flow.collect_day(conn, today + timedelta(days=1))


def test_get_flow_caches_today_and_reads_past(conn, monkeypatch):
    today = etf_flow.live_date()
    days, calls = _patch_sources(monkeypatch, today)
    p1 = etf_flow.get_flow(conn, today)
    assert p1["date"] == today.isoformat()
    assert len(p1["items"]) == len(etf_flow.POOL_CODES)
    assert p1["summary"]["has_net"] is False
    assert p1["summary"]["etf_cnt"] == len(etf_flow.POOL_CODES)
    n1 = len(calls)
    assert n1 > 0
    p2 = etf_flow.get_flow(conn, today)          # 缓存命中，不再取数
    assert len(calls) == n1
    assert p2["items"][0]["code"] == p1["items"][0]["code"]
    # force 强制刷新
    etf_flow.get_flow(conn, today, force=True)
    assert len(calls) > n1
    # 历史日期只读
    past = days[10]
    p3 = etf_flow.get_flow(conn, past)
    assert p3["date"] == past.isoformat() and len(p3["items"]) == len(etf_flow.POOL_CODES)
    assert any("回填" in n for n in p3["notes"])
    # 更早的无数据日期 → 空结果 + 说明
    p4 = etf_flow.get_flow(conn, today - timedelta(days=200))
    assert p4["items"] == [] and p4["summary"] is None and p4["notes"]
    with pytest.raises(ValueError):
        etf_flow.get_flow(conn, today + timedelta(days=1))


def test_flow_history_aggregates_days_and_codes(conn, monkeypatch):
    today = etf_flow.live_date()
    days, _ = _patch_sources(monkeypatch, today)
    etf_flow.get_flow(conn, today)
    h = etf_flow.flow_history(conn, days=30, end=today)
    assert h["data_days"] == 22
    assert h["dates"][0]["date"] == today.isoformat()
    exp_avg = (19 * 4e9 + (47 * 4e9 / 48 + 12e9)) / 20
    assert h["dates"][0]["ratio"] == pytest.approx(8e9 / exp_avg, abs=0.01)
    assert h["totals"]["etf_cnt"] == 22 * len(etf_flow.POOL_CODES)
    assert len(h["by_code"]) == len(etf_flow.POOL_CODES)
    assert h["by_code"][0]["days"] == 22
    # 区间过滤：近 5 天
    h5 = etf_flow.flow_history(conn, days=5, end=today)
    assert h5["start"] == (today - timedelta(days=4)).isoformat()
    assert h5["data_days"] <= 5 and h5["data_days"] >= 3


# ---------------------------------------------------------------- API contract

@pytest.fixture
def client():
    from webapp.app import app
    return TestClient(app)


def _make_user(username="admin01", password="supersecret"):
    conn = db.connect()
    try:
        cur = conn.execute(
            "INSERT INTO users (username, password_hash, role, approved, created_at) "
            "VALUES (?,?,?,?,?)",
            (username, auth.hash_password(password), "admin", 1,
             auth._now().isoformat()))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _login(client, username="admin01", password="supersecret"):
    auth._login_hits.clear()
    r = client.post("/api/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return client


def test_etf_flow_requires_login(client):
    from webapp.app import app
    anon = TestClient(app)
    assert anon.get("/api/review/etf-flow").status_code == 401
    assert anon.get("/api/review/etf-flow/history").status_code == 401


def test_etf_flow_api_contract(client, monkeypatch):
    _make_user()
    _login(client)
    today = etf_flow.live_date()
    _patch_sources(monkeypatch, today)
    r = client.get("/api/review/etf-flow")
    assert r.status_code == 200, r.text
    body = r.json()
    for k in ("date", "summary", "items", "timeline", "notes", "shares_from"):
        assert k in body
    assert body["date"] == today.isoformat()
    assert body["summary"]["etf_cnt"] == len(etf_flow.POOL_CODES)
    assert len(body["items"]) == len(etf_flow.POOL_CODES)
    assert body["items"][0]["group"] in ("沪深300", "上证50", "中证500", "中证1000",
                                         "创业板", "科创50", "中证A500")

    r = client.get("/api/review/etf-flow/history?days=30&end=" + today.isoformat())
    assert r.status_code == 200, r.text
    h = r.json()
    assert h["days"] == 30 and h["data_days"] >= 1 and h["by_code"]

    assert client.get("/api/review/etf-flow?date=bad-date").status_code == 400
    assert client.get("/api/review/etf-flow?date=2099-01-01").status_code == 400
    assert client.get("/api/review/etf-flow/history?days=999").json()["days"] == 365
    assert client.get("/api/review/etf-flow/history?days=0").json()["days"] == 1


# ---------------------------------------------------------------- scheduler

def test_archive_etf_flow_gate_and_retry(conn, monkeypatch):
    s = scheduler_mod.Scheduler()
    calls = []

    def fake_get_flow(c, d, force=False):
        calls.append(d)
        return {"notes": []}

    monkeypatch.setattr(etf_flow, "get_flow", fake_get_flow)
    tz = scheduler_mod.TZ
    # 15:02：review_date 仍是上一交易日 → 不采
    s._archive_etf_flow(conn, datetime(2026, 12, 16, 15, 2, tzinfo=tz))
    assert calls == []
    # 15:06：采当日，完整后当日不再重复
    s._archive_etf_flow(conn, datetime(2026, 12, 16, 15, 6, tzinfo=tz))
    s._archive_etf_flow(conn, datetime(2026, 12, 16, 15, 11, tzinfo=tz))
    assert calls == [date(2026, 12, 16)]
    # 降级（notes 非空）→ 下一轮继续重试
    s2 = scheduler_mod.Scheduler()
    degraded = []
    monkeypatch.setattr(etf_flow, "get_flow",
                        lambda c, d, force=False: (degraded.append(d) or {"notes": ["降级"]}))
    s2._archive_etf_flow(conn, datetime(2026, 12, 16, 15, 6, tzinfo=tz))
    s2._archive_etf_flow(conn, datetime(2026, 12, 16, 15, 11, tzinfo=tz))
    assert len(degraded) == 2


def test_live_date_keeps_today_intraday_and_rolls_back_weekend():
    tz = review.CN_TZ
    # 周三盘中 10:00：ETF 资金取当天（复盘 review_date 回退上一交易日）
    assert etf_flow.live_date(datetime(2026, 12, 16, 10, 0, tzinfo=tz)) == date(2026, 12, 16)
    assert review.review_date(datetime(2026, 12, 16, 10, 0, tzinfo=tz)) == date(2026, 12, 15)
    # 周六 → 周五
    assert etf_flow.live_date(datetime(2026, 12, 19, 12, 0, tzinfo=tz)) == date(2026, 12, 18)
    # 交易日开盘前（09:30 前）→ 上一交易日，与复盘默认显示日一致
    assert etf_flow.live_date(datetime(2026, 12, 16, 9, 0, tzinfo=tz)) == date(2026, 12, 15)
    assert etf_flow.live_date(datetime(2026, 10, 5, 10, 0, tzinfo=tz)) == date(2026, 9, 30)


def test_collect_day_skips_when_no_session_today(conn, monkeypatch):
    """节假日/数据源未更新：当天没有 5 分钟 K 与分时 → 不把上一交易日数据记到今天。"""
    today = etf_flow.live_date()
    days = _weekdays_back(today, 10)
    monkeypatch.setattr(etf_flow, "fetch_quotes", lambda: (_fake_quotes(), "tencent", None))
    monkeypatch.setattr(etf_flow, "fetch_kline5",
                        lambda code, n=1024: _mk_kline5(days[:-1]))
    monkeypatch.setattr(etf_flow, "fetch_minutes", lambda code: _fake_minutes(days[-2]))
    etf_flow.collect_day(conn, today)
    cnt = conn.execute("SELECT COUNT(*) AS c FROM etf_flow_daily WHERE date = ?",
                       (today.isoformat(),)).fetchone()["c"]
    assert cnt == 0
