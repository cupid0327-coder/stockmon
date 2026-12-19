"""市场判定与时段：美股指数（100.*）不能落进 A 股时段。"""
from datetime import datetime, timezone

from webapp import baseline_gen


def test_market_of():
    assert baseline_gen._market_of("100.DJIA") == "us"
    assert baseline_gen._market_of("100.IXIC") == "us"
    assert baseline_gen._market_of("100.SPX") == "us"
    assert baseline_gen._market_of("105.NVDA") == "us"
    assert baseline_gen._market_of("107.BABA") == "us"
    assert baseline_gen._market_of("YAHOO:^SOX") == "us"
    assert baseline_gen._market_of("1.000300") == "cn"
    assert baseline_gen._market_of("0.000001") == "cn"
    assert baseline_gen._market_of("1.600519") == "cn"


def test_us_index_uses_us_session():
    """北京 00:30（= 纽约 11:30 前一天）美股指数必须判为开市。"""
    # 2026-11-06 是周五；北京 11-07 00:30 = 纽约 11-06 11:30
    bj = datetime(2026, 11, 7, 0, 30, tzinfo=baseline_gen._zone("Asia/Shanghai", 480))
    assert baseline_gen.us_market_open(bj) is True
    assert baseline_gen.cn_market_open(bj) is False


def test_market_open_for_routes_by_secid(monkeypatch):
    calls = []
    monkeypatch.setattr(baseline_gen, "us_market_open",
                        lambda: calls.append("us") or True)
    monkeypatch.setattr(baseline_gen, "cn_market_open",
                        lambda: calls.append("cn") or False)
    assert baseline_gen._market_open_for("100.DJIA") is True
    assert baseline_gen._market_open_for("1.000300") is False
    assert calls == ["us", "cn"]


def test_cn_market_open_windows():
    tz = baseline_gen._zone("Asia/Shanghai", 480)
    assert baseline_gen.cn_market_open(datetime(2026, 11, 6, 10, 0, tzinfo=tz)) is True
    assert baseline_gen.cn_market_open(datetime(2026, 11, 6, 12, 0, tzinfo=tz)) is False
    assert baseline_gen.cn_market_open(datetime(2026, 11, 6, 14, 0, tzinfo=tz)) is True
    assert baseline_gen.cn_market_open(datetime(2026, 11, 7, 10, 0, tzinfo=tz)) is False  # 周六


def _freeze(monkeypatch, moment):
    """把 baseline_gen 里的 datetime.now(tz) 冻结在某个北京时刻。"""
    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)
    monkeypatch.setattr(baseline_gen, "datetime", FakeDatetime)


def test_session_date_uses_market_clock(monkeypatch):
    """快照新鲜度按各自市场时钟取日期：北京周一 00:30 时，纽约还是周日 ——
    修复前美股指数被当 A 股，会拿上海日期去比，把有效快照判成过期。"""
    bj = baseline_gen._zone("Asia/Shanghai", 480)
    _freeze(monkeypatch, datetime(2026, 11, 9, 0, 30, tzinfo=bj))
    assert baseline_gen._session_date_for("100.DJIA") == "2026-11-06"
    assert baseline_gen._session_date_for("1.000300") == "2026-11-06"


def test_session_date_rolls_back_before_open_weekend_and_holiday():
    """基准日 = 行情「应当已经产生」的最近交易日：开盘前 / 周末 / 法定休市日
    都回退上一场。旧实现开盘前和休市日仍按「今天」比，闭市回放永远对不上，
    每次轮询都去打实时接口。"""
    bj = baseline_gen._zone("Asia/Shanghai", 480)
    ny = baseline_gen._zone("America/New_York", -300)

    def at(secid, y, mo, d, h, mi, tz=bj):
        return baseline_gen._session_date_for(secid, datetime(y, mo, d, h, mi, tzinfo=tz))

    # A 股：周三 09:14 仍是上一交易日，09:15（集合竞价）起算当天
    assert at("1.000300", 2026, 12, 16, 9, 14) == "2026-12-15"
    assert at("1.000300", 2026, 12, 16, 9, 15) == "2026-12-16"
    assert at("1.000300", 2026, 12, 16, 15, 30) == "2026-12-16"
    # 周一开盘前 → 周五；周六 → 周五
    assert at("1.000300", 2026, 12, 21, 8, 30) == "2026-12-18"
    assert at("1.000300", 2026, 12, 19, 12, 0) == "2026-12-18"
    # 国庆休市（2026-10-01 ~ 10-07）期间 → 09-30；10-08 开盘前也还是 09-30
    assert at("1.000300", 2026, 10, 5, 10, 0) == "2026-09-30"
    assert at("1.000300", 2026, 10, 8, 9, 14) == "2026-09-30"
    assert at("1.000300", 2026, 10, 8, 9, 30) == "2026-10-08"
    # 美股：美东周一 09:30 前仍是上一场（周五）；收盘后是当天
    assert at("105.NVDA", 2026, 12, 14, 8, 0, ny) == "2026-12-11"
    assert at("105.NVDA", 2026, 12, 14, 9, 30, ny) == "2026-12-14"
    assert at("105.NVDA", 2026, 12, 14, 17, 0, ny) == "2026-12-14"
    assert at("105.NVDA", 2026, 12, 14, 23, 30, ny) == "2026-12-14"
    # 北京周一 20:00 = 美东周一 07:00：美股上一场是上周五
    assert at("105.NVDA", 2026, 12, 21, 20, 0) == "2026-12-18"


def test_cn_market_closed_on_statutory_holiday():
    """法定休市日（工作日）不开市：走闭市回放，而不是当成开市每 30 秒拉实时行情。"""
    tz = baseline_gen._zone("Asia/Shanghai", 480)
    assert baseline_gen.cn_market_open(datetime(2026, 10, 5, 10, 0, tzinfo=tz)) is False
    assert baseline_gen.cn_market_open(datetime(2026, 9, 30, 10, 0, tzinfo=tz)) is True
    # 日历未覆盖的年份按周末近似
    assert baseline_gen.cn_market_open(datetime(2031, 10, 6, 10, 0, tzinfo=tz)) is True
