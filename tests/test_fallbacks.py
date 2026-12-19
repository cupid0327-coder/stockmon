"""备用数据源解析正确性：雪球列序/分时 symbol、腾讯 qt 基本面、东财失败兜底。"""
import json

import pytest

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


def test_us_quote_meta_maps_exchange_suffix_to_secid_prefix(monkeypatch):
    """东财不可达时靠腾讯代码后缀定市场：.OQ=NASDAQ(105) / .N=NYSE(106) /
    .AM=NYSE American(107)。旧实现把 AMEX 全归到 NYSE。"""
    def fake_fetch(url, headers=None, timeout=12):
        table = {
            "usCVU": 'v_usCVU="200~CPI航空~CVU.AM~4.78~4.80~0~0";',
            "usNVDA": 'v_usNVDA="200~英伟达~NVDA.OQ~119.2~123.6~0~0";',
            "usBABA": 'v_usBABA="200~阿里巴巴~BABA.N~119.2~123.6~0";',
        }
        for sym, line in table.items():
            if sym in url:
                return line.encode("gbk")
        raise AssertionError(url)

    monkeypatch.setattr(bg, "_fetch", fake_fetch)
    assert bg._us_quote_meta("CVU") == ("CPI航空", "107")
    assert bg._us_quote_meta("NVDA") == ("英伟达", "105")
    assert bg._us_quote_meta("BABA") == ("阿里巴巴", "106")


def test_us_quote_meta_falls_back_to_xueqiu_exchange(monkeypatch):
    """腾讯也不可达时看雪球 quote 的 exchange 字段定市场。"""
    def dead(url, headers=None, timeout=12):
        raise RuntimeError("tencent down")

    monkeypatch.setattr(bg, "_fetch", dead)
    table = {"NVDA": {"name": "英伟达-N", "exchange": "NASDAQ"},
             "BABA": {"name": "阿里巴巴-N", "exchange": "NYSE"},
             "CVU": {"name": "CPI航空-N", "exchange": "NYSE MKT"}}
    monkeypatch.setattr(bg, "_xueqiu_quote", lambda sym: table.get(sym, {}))
    assert bg._us_quote_meta("NVDA") == ("英伟达-N", "105")
    assert bg._us_quote_meta("BABA") == ("阿里巴巴-N", "106")
    assert bg._us_quote_meta("CVU") == ("CPI航空-N", "107")
    assert bg._us_quote_meta("NOPE") is None


def test_cn_exdiv_label_detects_exchange_xd_prefix():
    assert bg.cn_exdiv_label("XD贵州茅")
    assert bg.cn_exdiv_label("XR平安银")
    assert bg.cn_exdiv_label("DR某某某")
    assert bg.cn_exdiv_label("贵州茅\ufffd")        # 截在多字节字符中间
    assert not bg.cn_exdiv_label("贵州茅台")
    assert not bg.cn_exdiv_label("京东方A")
    assert not bg.cn_exdiv_label("沪深300ETF华泰柏瑞")
    assert not bg.cn_exdiv_label("")
    assert not bg.cn_exdiv_label(None)


def test_cn_quote_meta_replaces_exdiv_label_with_xueqiu_short_name(monkeypatch):
    """行情接口里的「名称」是交易所的当日标签：除权除息日变成 "XD贵州茅"，新浪 /
    腾讯 / 雪球 / 东财给的都一样，且一直挂到下一个交易日开盘。落库前统一换成雪球
    F10 的证券简称；现价仍取给出行情的那一家。"""
    asked = []

    def xd_fetch(url, headers=None, timeout=12):
        if "qt.gtimg.cn" in url:
            return _qt_line("sh600519", "XD贵州茅", 1500.0, 0.8).encode("gbk")
        raise AssertionError(url)

    def em_fail(secid):
        raise RuntimeError("eastmoney blocked")

    def f10(sym):
        asked.append(sym)
        return "贵州茅台"

    monkeypatch.setattr(bg, "_em_quote", em_fail)
    monkeypatch.setattr(bg, "_fetch", xd_fetch)
    monkeypatch.setattr(bg, "_xueqiu_short_name", f10)
    assert bg._cn_quote_meta("1.600519") == {"name": "贵州茅台", "price": 1500.0}
    assert asked == ["SH600519"]

    # 东财可达时给的同样是标签（东财 f14 不例外），价用东财的
    monkeypatch.setattr(bg, "_em_quote", lambda secid: {"name": "XD贵州茅", "price": 1516.44})
    assert bg._cn_quote_meta("1.600519") == {"name": "贵州茅台", "price": 1516.44}

    # 雪球 F10 不可用：标签原样返回（仍可识别，每周基线重算会再修），不硬去掉前缀
    monkeypatch.setattr(bg, "_em_quote", em_fail)
    monkeypatch.setattr(bg, "_xueqiu_short_name", lambda sym: "")
    assert bg._cn_quote_meta("1.600519") == {"name": "XD贵州茅", "price": 1500.0}
    monkeypatch.setattr(bg, "_xueqiu_short_name", lambda sym: "XD贵州茅")
    assert bg._cn_quote_meta("1.600519")["name"] == "XD贵州茅"

    # 腾讯也不可达：名称取雪球 quote（同样是标签），照样换成简称
    def dead(url, headers=None, timeout=12):
        raise RuntimeError("tencent down")

    monkeypatch.setattr(bg, "_fetch", dead)
    monkeypatch.setattr(bg, "_xueqiu_quote",
                        lambda sym: {"name": "XD贵州茅", "current": 1498.0})
    monkeypatch.setattr(bg, "_xueqiu_short_name", f10)
    assert bg._cn_quote_meta("1.600519") == {"name": "贵州茅台", "price": 1498.0}
    monkeypatch.setattr(bg, "_xueqiu_quote", lambda sym: {})
    assert bg._cn_quote_meta("1.600519") is None

    # 名字本来就干净：不多问雪球 F10
    monkeypatch.setattr(bg, "_fetch", lambda url, headers=None, timeout=12:
                        _qt_line("sh600519", "贵州茅台", 1500.0, 0.8).encode("gbk"))
    asked.clear()
    monkeypatch.setattr(bg, "_xueqiu_short_name",
                        lambda sym: asked.append(sym) or "不该被调用")
    assert bg._cn_quote_meta("1.600519") == {"name": "贵州茅台", "price": 1500.0}
    assert asked == []


def test_cn_etf_keeps_labeled_name_so_validation_still_passes(monkeypatch):
    """ETF 在雪球 F10 没有简称：带标签的名字原样保留，仍含 ETF 字样、照常放行。"""
    monkeypatch.setattr(bg, "_em_quote", lambda secid: None)
    monkeypatch.setattr(bg, "_fetch", lambda url, headers=None, timeout=12:
                        _qt_line("sh510300", "XD沪深300ETF华泰柏瑞", 4.1, 0.8).encode("gbk"))
    monkeypatch.setattr(bg, "_xueqiu_short_name", lambda sym: "")
    out = bg.resolve("cn_etf", "510300")
    assert out["name"] == "XD沪深300ETF华泰柏瑞"
    monkeypatch.setattr(bg, "_fetch", lambda url, headers=None, timeout=12:
                        _qt_line("sh510300", "贵州茅台", 4.1, 0.8).encode("gbk"))
    with pytest.raises(bg.BaselineError):
        bg.resolve("cn_etf", "510300")


def test_stooq_symbol_for_covers_us_only():
    assert bg.stooq_symbol_for("us_index", "DJI") == "^dji"
    assert bg.stooq_symbol_for("us_index", "SOX") == "^sox"
    assert bg.stooq_symbol_for("us_index", "IXIC") is None      # 与原内联写法一致
    assert bg.stooq_symbol_for("us_stock", "NVDA") == "nvda.us"
    assert bg.stooq_symbol_for("cn_stock", "600519") is None
    assert bg.stooq_symbol_for("cn_index", "000001") is None


def test_build_instrument_cn_fallbacks_use_prefixed_symbols(monkeypatch):
    """A 股的雪球 / 雅虎回退要用 SH600000 / 600000.SS：裸代码两家都解析不了，
    这两级回退原先永远不通。"""
    seen = []

    def fake_resolve(market, code):
        return {"code": "600000", "name": "浦发银行", "sina_code": "sh600000",
                "secid": "1.600000", "volume_waived": 0}

    def fake_compute(**kw):
        seen.append(kw)
        if "yahoo_symbol" not in kw:            # 东财 / 腾讯 / 雪球都挂 → 走到雅虎
            raise RuntimeError("source down")
        return {"ma250": 10.0, "ma250_asof": "2026-12-16", "weekly_macd": "alive",
                "last_price": 10.0, "bars": 300}

    monkeypatch.setattr(bg, "resolve", fake_resolve)
    monkeypatch.setattr(bg, "compute_baseline", fake_compute)
    out = bg.build_instrument("cn_stock", "600000")
    assert out["ma250"] == 10.0
    assert [k.get("xueqiu_symbol") for k in seen if "xueqiu_symbol" in k] == ["SH600000"]
    assert [k.get("yahoo_symbol") for k in seen if "yahoo_symbol" in k] == ["600000.SS"]


def test_fetch_quotes_ignores_zero_price_quotes():
    """停牌股新浪返回价格 0：不是有效报价，跳过后看板回退到库内最近收盘价。"""
    raw = ('var hq_str_sh600000="浦发银行,0.00,10.32,0.00,0.00,0.00,0,0,0,0,'
           '0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-18,00:00:00,00";\n'
           'var hq_str_sh600519="贵州茅台,1500.00,1490.00,1495.00,1500.00,1480.00,'
           '0,0,100,149500.00,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,'
           '2026-12-18,15:00:00,00";\n')
    out = quotes._parse_cn(raw)
    assert "sh600000" not in out
    assert out["sh600519"]["price"] == 1495.0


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
