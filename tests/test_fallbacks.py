"""备用数据源解析正确性：雪球列序/分时 symbol、腾讯 qt 基本面、东财失败兜底。"""
import json

import a_share_breakdown as det
from webapp import baseline_gen as bg, quotes


def _qt_line(code, name, price, vr, pe="", pb="", turn="", cap="", fcap=""):
    f = ["0"] * 88
    f[1], f[3], f[38], f[39] = name, str(price), str(turn), str(pe)
    f[44], f[45], f[46], f[49] = str(fcap), str(cap), str(pb), str(vr)
    return f'v_{code}="' + "~".join(f) + '";\n'


def test_xueqiu_daily_reads_close_not_open():
    """雪球列序 timestamp, volume, open, high, low, close —— 收盘价在 it[5]。"""
    items = [[1797350400000 + i * 86400000, 100, 10.0 + i, 10.6 + i, 10.2 + i,
              10.3 + i, 0.08, 0.78] for i in range(30)]

    class FakeResp:
        def read(self):
            return json.dumps({"data": {"item": items}}).encode()

    class FakeOpener:
        def open(self, *a, **k):
            return FakeResp()

    old = bg._XQ_OPENER
    bg._XQ_OPENER = FakeOpener()
    try:
        out = bg.xueqiu_daily("SH600000")
    finally:
        bg._XQ_OPENER = old
    assert [b["close"] for b in out][-2:] == [38.3, 39.3]   # it[5] 而非 it[2](开盘)


def test_xueqiu_intraday_symbol_mapping():
    assert bg.xueqiu_intraday_symbol("YAHOO:^SOX") == ".SOX"
    assert bg.xueqiu_intraday_symbol("100.DJIA") == ".DJI"
    assert bg.xueqiu_intraday_symbol("100.SPX") == ".INX"
    assert bg.xueqiu_intraday_symbol("105.NVDA") == "NVDA"
    assert bg.xueqiu_intraday_symbol("1.600000") == "SH600000"
    assert bg.xueqiu_intraday_symbol("0.000001") == "SZ000001"
    assert bg.xueqiu_intraday_symbol("0.899050") == "BJ899050"


def test_detector_secid_tencent_mapping():
    assert det._secid_tencent("1.600000") == "sh600000"
    assert det._secid_tencent("0.000001") == "sz000001"
    assert det._secid_tencent("0.399001") == "sz399001"
    assert det._secid_tencent("0.899050") == "bj899050"
    assert det._secid_tencent("105.NVDA") is None


def test_parse_tencent_qt_fields_and_index_guard():
    raw = (_qt_line("sh600000", "浦发银行", 10.40, 0.73, pe=6.69, pb=0.46,
                    turn=0.13, cap=3463.81, fcap=3463.81)
           + _qt_line("sh000001", "上证指数", 3622.14, 0.85, pe=16.47))
    out = quotes._parse_tencent_qt(raw, ["sh600000", "sh000001"])
    assert out["sh600000"]["volume_ratio"] == 0.73
    assert out["sh600000"]["pe_ttm"] == 6.69
    assert out["sh600000"]["pb"] == 0.46
    assert out["sh600000"]["turnover_rate"] == 0.13
    assert out["sh600000"]["total_cap"] == 3463.81e8
    # 指数只取量比，PE/PB/市值字段对指数无意义，不能混入
    assert out["sh000001"] == {"volume_ratio": 0.85}


def test_parse_quotes_carry_session_date():
    cn = quotes._parse_cn(
        'var hq_str_sh600000="浦发银行,10.31,10.32,10.40,10.43,10.24,0,0,1,2,'
        '0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-16,15:00:00,00";\n')
    assert cn["sh600000"]["date"] == "2026-12-16"
    us = quotes._parse_us(
        'var hq_str_gb_nvda="英伟达,119.22,-3.56,2026-12-16 21:07:51,-4.4,123.14,'
        '123.56,119.11,125,110,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,'
        'Dec 15 04:00PM EST,123.62";\n')
    assert us["NVDA"]["date"] == "2026-12-15"


def test_closed_snapshot_rejects_stale_session(monkeypatch):
    """闭市回放只认最近交易日的快照；旧快照必须重新拉取。"""
    from webapp import app as app_mod, baseline_gen
    stale = {"sh600000": {"price": 1.0, "date": "2026-11-27"}}
    fresh = {"sh600000": {"price": 2.0, "date": "2026-12-16"}}
    calls = []

    monkeypatch.setattr(baseline_gen, "_session_date_for",
                        lambda secid: "2026-12-16")
    monkeypatch.setattr(app_mod.quotes_mod, "market_snapshot",
                        lambda mkt: stale)
    monkeypatch.setattr(app_mod.quotes_mod, "fetch_quotes",
                        lambda rows: (calls.append([r["sina_code"] for r in rows])
                                      or (fresh, False)))
    rows = [{"sina_code": "sh600000", "secid": "1.600000"}]
    out, _ = app_mod._cached_quotes(rows, "cn", False)
    assert calls == [["sh600000"]]
    assert out["sh600000"]["price"] == 2.0

    calls.clear()
    monkeypatch.setattr(app_mod.quotes_mod, "market_snapshot",
                        lambda mkt: fresh)
    out, _ = app_mod._cached_quotes(rows, "cn", False)
    assert calls == []
    assert out["sh600000"]["price"] == 2.0


def test_kline_compute_derives_fallback_symbols(monkeypatch):
    """_kline_compute 只拿到 secid 也要能走腾讯/雪球（_live_short_term 场景）。"""
    seen = {}

    def em_fail(secid):
        raise RuntimeError("eastmoney blocked")

    def tc(sym, bars=320):
        seen["tencent"] = sym
        return [{"date": "2026-12-16", "open": 1, "close": 2, "high": 2,
                 "low": 1, "volume": 1}]

    monkeypatch.setattr(bg, "em_klines", em_fail)
    monkeypatch.setattr(bg, "tencent_daily", tc)
    out = bg._kline_compute("1.600000", sina_code="sh600000")
    assert out["source"] == "tencent" and seen["tencent"] == "sh600000"

    def tc_fail(sym, bars=320):
        raise RuntimeError("tencent n/a")

    def xq(sym, bars=320):
        seen["xueqiu"] = sym
        return [{"date": "2026-12-15", "close": 3, "volume": 1}]

    monkeypatch.setattr(bg, "tencent_daily", tc_fail)
    monkeypatch.setattr(bg, "xueqiu_daily", xq)
    out = bg._kline_compute("106.BABA", sina_code="gb_baba")
    assert out["source"] == "xueqiu" and seen["xueqiu"] == "BABA"


def test_fetch_quotes_falls_back_to_tencent_qt_when_em_fails(monkeypatch):
    sina_raw = (
        'var hq_str_sh000001="上证指数,3200.10,3195.00,3210.55,3220.00,3180.00,'
        '0,0,123456789,987654321,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,'
        '2026-11-06,15:00:00,00";\n')
    qt_raw = _qt_line("sh000001", "上证指数", 3210.55, 0.85)

    def fake_fetch(url):
        if "hq.sinajs.cn" in url:
            return sina_raw
        if "push2delay" in url:
            raise RuntimeError("eastmoney blocked")
        if "qt.gtimg.cn" in url:
            return qt_raw
        return ""

    monkeypatch.setattr(quotes, "_fetch", fake_fetch)
    rows = [{"market": "cn_index", "code": "000001", "sina_code": "sh000001",
             "secid": "1.000001"}]
    out, partial = quotes.fetch_quotes(rows)
    assert out["sh000001"]["price"] == 3210.55
    assert out["sh000001"]["volume_ratio"] == 0.85
    assert partial is False
