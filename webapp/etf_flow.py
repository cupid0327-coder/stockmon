"""宽基 ETF 资金动向 —— 疑似「国家队」买入/卖出推断（纯标准库，无大模型）。

公开行情没有买方身份字段，本模块只用两类公开可测信号做「疑似」推断：
  1) 份额变化（净申赎）：宽基 ETF 份额增加 = 一级市场净申购（资金流入 ETF），
     份额减少 = 净赎回。护盘资金主要通过申购宽基 ETF 入场，因此份额变化是
     最直接的公开代理；份额来自腾讯行情（T+1 披露口径，可能滞后一天）。
  2) 盘中放量脉冲：单位时间成交额 ≥ 近 20 日日均单位时间成交额 × 4
     （当日用腾讯 1 分钟分时，历史日用新浪 5 分钟 K 线），相邻放量合并成段；
     段内价格拉升 → 疑似买入，价格下砸 → 疑似卖出，价格平稳 → 疑似托底（承接）。

数据源（多级回退）：
  - 报价与份额：腾讯 qt.gtimg.cn（批量，含总份额）→ 新浪 hq.sinajs.cn（无份额）
  - 当日分时（1 分钟）：腾讯 web.ifzq.gtimg.cn minute/query → 新浪 5 分钟 K 线
  - 近 20 日成交额基线与历史回填：新浪 5 分钟 K 线（scale=5, datalen=1024 ≈ 22 交易日）
任一项不可用时降级并在 notes 说明，不编造数据；所有结论一律标注「疑似」。
"""
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from . import baseline_gen
from . import review as review_mod

log = logging.getLogger("stockmon.etf_flow")

# 核心宽基 ETF 池（国家队护盘主要标的）：(代码, 展示名, 跟踪指数)
ETF_POOL = (
    ("510300", "沪深300ETF华泰柏瑞", "沪深300"),
    ("510310", "沪深300ETF易方达", "沪深300"),
    ("510330", "沪深300ETF华夏", "沪深300"),
    ("159919", "沪深300ETF嘉实", "沪深300"),
    ("510050", "上证50ETF华夏", "上证50"),
    ("510500", "中证500ETF南方", "中证500"),
    ("159922", "中证500ETF嘉实", "中证500"),
    ("512100", "中证1000ETF南方", "中证1000"),
    ("159845", "中证1000ETF华夏", "中证1000"),
    ("159915", "创业板ETF易方达", "创业板"),
    ("588000", "科创50ETF华夏", "科创50"),
    ("512050", "A500ETF华夏", "中证A500"),
    ("563360", "A500ETF华泰柏瑞", "中证A500"),
)
POOL_CODES = [x[0] for x in ETF_POOL]
POOL_BY_CODE = {x[0]: {"code": x[0], "name": x[1], "group": x[2]} for x in ETF_POOL}

# 放量脉冲阈值：相对近 20 日日均单位时间成交额的倍数 + 绝对下限（元）
BURST_MULT = 4.0
BURST_FLOOR_1M = 2e7      # 1 分钟脉冲绝对下限 2000 万
BURST_FLOOR_5M = 5e7      # 5 分钟脉冲绝对下限 5000 万
DIR_UP = 0.15             # 脉冲段涨跌幅 ≥ +0.15% → 拉升
DIR_DOWN = -0.15          # 脉冲段涨跌幅 ≤ -0.15% → 下砸
TAIL_TIME = "14:30"       # 尾盘脉冲起点阈值

# 缓存有效期（秒）：盘中完整快照 / 降级快照重试 / 过去交易日降级快照重试
FRESH_SECS = 300
RETRY_SECS = 60
PAST_RETRY_SECS = 600

# 判定阈值
NET_SIG = 1e8             # 份额净申赎 ±1 亿才算方向信号
BURST_SIG = 2e8           # 脉冲方向金额 ≥2 亿且为反向 2 倍才算信号
FORCE_STRONG = 50e8       # 市场级净申购 ≥50 亿 → 强
FORCE_WEAK = 10e8         # 市场级净申购 ≥10 亿 → 弱
BURST_STRONG = 80e8       # 市场级买入/卖出脉冲 ≥80 亿 → 强
BURST_WEAK = 20e8         # 市场级买入/卖出脉冲 ≥20 亿 → 弱

_TENCENT_HEADERS = {"User-Agent": baseline_gen.UA, "Referer": "https://gu.qq.com/"}
_SINA_HEADERS = {"User-Agent": baseline_gen.UA,
                 "Referer": "https://finance.sina.com.cn"}
_K5_URL = ("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService"
           ".getKLineData?symbol={sym}&scale=5&ma=no&datalen={n}")
_MIN_URL = "https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={sym}"
_Q_URL = "https://qt.gtimg.cn/q=" + ",".join(
    ("sh" if c.startswith(("5", "6", "9")) else "sz") + c for c in POOL_CODES)
_SINA_Q_URL = "https://hq.sinajs.cn/list=" + ",".join(
    ("sh" if c.startswith(("5", "6", "9")) else "sz") + c for c in POOL_CODES)


# ---------------------------------------------------------------- helpers

def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _text(raw):
    if isinstance(raw, bytes):
        return raw.decode("gbk", "replace")
    return str(raw or "")


def _sym(code):
    return ("sh" if code.startswith(("5", "6", "9")) else "sz") + code


def _iso(d):
    return d.isoformat()


def live_date(now=None):
    """ETF 资金对应的「当天」：交易日开盘后（09:30 起，含盘中）取当日，
    开盘前 / 周末 / 法定休市日回退上一交易日。

    与复盘 review_date（15:05 前回退上一交易日）不同：盘中也要能看到当天的
    实时 ETF 资金动向，所以这里不做 15:05 回退；休市日/开盘前回退到上一
    交易日，避免页面默认落到一个没有行情的日期上。口径与复盘页默认显示日
    review.display_date 完全一致。
    """
    cur = now or review_mod.cn_now()
    return review_mod.display_date(cur)


def _bj_now():
    """北京 wall clock（naive）。落库时间戳与定稿判定共用这一口钟——不能用
    datetime.now()：部署机系统时区多为 UTC，15:05 收盘边界会整体错位。"""
    return review_mod.cn_now().replace(tzinfo=None)


def _now_iso():
    # 自带 +08:00 偏移：库里旧数据是不带时区的服务器本地时间，读取时据此区分
    return review_mod.cn_now().isoformat(timespec="seconds")


def _to_bj(raw):
    """库内时间戳 → 北京 wall clock（naive）；解析失败返回 None。

    旧数据不带时区（写入时的服务器本地时间），由 review.to_beijing 按系统时区还原。
    """
    ts = review_mod.to_beijing(raw)
    return ts.replace(tzinfo=None) if ts else None


# ---------------------------------------------------------------- quotes

def _parse_tencent_quotes(raw):
    """腾讯 qt 批量报价 → {code: {...}}。份额取 s[72]/s[76]/s[73]（总份额，份）。"""
    out = {}
    for m in re.finditer(r'v_([a-z]{2}\d{6})="([^"]*)"', _text(raw)):
        s = m.group(2).split("~")
        if len(s) < 40:
            continue
        code = m.group(1)[2:]
        price, prev = _f(s[3]), _f(s[4])
        amount = None
        parts = (s[35] if len(s) > 35 else "").split("/")
        if len(parts) == 3:
            amount = _f(parts[2])
        if amount is None and len(s) > 37:
            wan = _f(s[37])
            amount = wan * 1e4 if wan is not None else None
        shares = None
        for idx in (72, 76, 73):
            if len(s) > idx:
                v = _f(s[idx])
                if v and v > 0:
                    shares = v
                    break
        meta = POOL_BY_CODE.get(code) or {}
        out[code] = {
            "name": s[1] or meta.get("name") or code,
            "price": price, "prev_close": prev, "open": _f(s[5]),
            "volume": _f(s[6]),          # 手
            "amount": amount,            # 元
            "shares": shares,            # 份
            "chg_pct": review_mod._pct(price, prev),
            "source": "tencent",
        }
    return out


def _parse_sina_quotes(raw):
    """新浪批量报价 → {code: {...}}（无份额字段）。"""
    out = {}
    for m in re.finditer(r'hq_str_([a-z]{2}\d{6})="([^"]*)"', _text(raw)):
        f = m.group(2).split(",")
        if len(f) < 10:
            continue
        code = m.group(1)[2:]
        price, prev = _f(f[3]), _f(f[2])
        vol_shares = _f(f[8]) or 0.0
        meta = POOL_BY_CODE.get(code) or {}
        out[code] = {
            "name": f[0] or meta.get("name") or code,
            "price": price, "prev_close": prev, "open": _f(f[1]),
            "volume": vol_shares / 100.0,   # 股 → 手
            "amount": _f(f[9]),             # 元
            "shares": None,
            "chg_pct": review_mod._pct(price, prev),
            "source": "sina",
        }
    return out


def fetch_quotes():
    """批量报价（含份额）：腾讯 → 新浪（无份额）。返回 (dict, source, error)。"""
    err = None
    try:
        raw = baseline_gen._fetch(_Q_URL, _TENCENT_HEADERS, 8)
        q = _parse_tencent_quotes(raw)
        if q:
            return q, "tencent", None
    except Exception as e:
        err = e
    try:
        raw = baseline_gen._fetch(_SINA_Q_URL, _SINA_HEADERS, 8)
        q = _parse_sina_quotes(raw)
        if q:
            return q, "sina", err
    except Exception as e:
        err = err or e
    return {}, None, err


# ---------------------------------------------------------------- intraday / kline

def _parse_tencent_minutes(raw, code):
    """腾讯 1 分钟分时（累计量额差分）→ {"date": "YYYY-MM-DD", "bars": [...]}。

    只保留 09:30–11:30 / 13:00–15:00；15:06–15:30 的盘后成交不计入。
    """
    try:
        node = json.loads(_text(raw))["data"][_sym(code)]["data"]
        date_s = str(node.get("date") or "")
        lines = node.get("data") or []
    except Exception:
        return None
    date_iso = (f"{date_s[:4]}-{date_s[4:6]}-{date_s[6:8]}"
                if len(date_s) == 8 else None)
    bars = []
    prev_a = 0.0
    prev_v = 0.0
    for ln in lines:
        parts = str(ln).split()
        if len(parts) < 4:
            continue
        t = parts[0]
        if not (("0930" <= t <= "1130") or ("1300" <= t <= "1500")):
            continue
        price, cv, ca = _f(parts[1]), _f(parts[2]), _f(parts[3])
        if price is None or ca is None:
            continue
        amt = ca - prev_a
        vol = (cv or 0.0) - prev_v
        prev_a, prev_v = ca, cv or 0.0
        bars.append({"t": f"{t[:2]}:{t[2:]}", "price": price,
                     "amount": round(max(amt, 0.0), 2),
                     "volume": max(vol, 0.0)})
    if not bars:
        return None
    return {"date": date_iso, "bars": bars}


def _parse_sina_kline5(raw):
    """新浪 5 分钟 K → {day: [{"t": "HH:MM", "price": close, "amount": 元, "volume": 股}]}。"""
    try:
        rows = json.loads(_text(raw))
    except Exception:
        return {}
    if not isinstance(rows, list):
        return {}
    by_day = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        day_full = str(r.get("day") or "")
        if len(day_full) < 16:
            continue
        amt = _f(r.get("amount"))
        price = _f(r.get("close"))
        if amt is None or price is None:
            continue
        by_day.setdefault(day_full[:10], []).append({
            "t": day_full[11:16], "price": price, "amount": amt,
            "volume": _f(r.get("volume")) or 0.0})
    for d in by_day:
        by_day[d].sort(key=lambda b: b["t"])
    return by_day


def fetch_kline5(code, n=1024):
    """近 n 根 5 分钟 K（约 22 个交易日）；失败重试一次，仍失败返回 {}。"""
    url = _K5_URL.format(sym=_sym(code), n=n)
    for attempt in (0, 1):
        try:
            out = _parse_sina_kline5(baseline_gen._fetch(url, _SINA_HEADERS, 10))
            if out:
                return out
        except Exception as e:
            if attempt:
                log.warning("kline5 %s failed: %s", code, e)
    return {}


def fetch_minutes(code):
    """腾讯当日 1 分钟分时；失败返回 None。"""
    try:
        raw = baseline_gen._fetch(_MIN_URL.format(sym=_sym(code)),
                                  _TENCENT_HEADERS, 8)
        return _parse_tencent_minutes(raw, code)
    except Exception as e:
        log.warning("minutes %s failed: %s", code, e)
        return None


# ---------------------------------------------------------------- burst / verdict

def detect_bursts(bars, avg_daily, per_day, floor):
    """放量脉冲段识别。

    bars 升序 [{t, price, amount}]；avg_daily 近 20 日日均成交额（元）；
    per_day 每日 bar 数（1 分钟 240 / 5 分钟 48）；floor 绝对金额下限（元）。
    阈值 = max(avg_daily / per_day * BURST_MULT, floor)；相邻放量 bar 合并成段。
    段方向：段末价相对段前价涨跌幅 ≥ +0.15% 拉升 / ≤ -0.15% 下砸 / 其余托底。
    """
    if not bars or not avg_daily or avg_daily <= 0:
        return []
    thr = max(avg_daily / per_day * BURST_MULT, floor)
    segs = []
    cur = None
    for i, b in enumerate(bars):
        if b["amount"] >= thr:
            if cur is not None and i == cur["_last"] + 1:
                cur["_last"] = i
                cur["end"] = b["t"]
                cur["amount"] += b["amount"]
                cur["bars"] += 1
                cur["_end_price"] = b["price"]
            else:
                if cur is not None:
                    segs.append(cur)
                cur = {"start": b["t"], "end": b["t"], "amount": b["amount"],
                       "bars": 1, "_last": i,
                       "_start_price": bars[i - 1]["price"] if i > 0 else b["price"],
                       "_end_price": b["price"]}
    if cur is not None:
        segs.append(cur)
    out = []
    for s in segs:
        p0, p1 = s["_start_price"], s["_end_price"]
        chg = round((p1 / p0 - 1) * 100, 2) if p0 else 0.0
        if chg >= DIR_UP:
            d = "拉升"
        elif chg <= DIR_DOWN:
            d = "下砸"
        else:
            d = "托底"
        out.append({"start": s["start"], "end": s["end"], "bars": s["bars"],
                    "amount": round(s["amount"], 0), "chg_pct": chg, "dir": d,
                    "tail": s["start"] >= TAIL_TIME})
    return out


def summarize_bursts(bursts):
    """脉冲段按方向汇总 → (疑似买入额, 疑似卖出额)，单位元。"""
    buy = sum(b["amount"] for b in bursts if b["dir"] in ("拉升", "托底"))
    sell = sum(b["amount"] for b in bursts if b["dir"] == "下砸")
    return round(buy, 0), round(sell, 0)


def classify_verdict(net_subscribe, burst_buy, burst_sell):
    """单只 ETF 当日判定：份额净申赎 + 放量脉冲方向 → 疑似买入/疑似卖出/中性。"""
    score = 0
    if net_subscribe is not None:
        if net_subscribe >= NET_SIG:
            score += 1
        elif net_subscribe <= -NET_SIG:
            score -= 1
    if burst_buy > 0 and burst_buy >= max(burst_sell * 2, BURST_SIG):
        score += 1
    if burst_sell > 0 and burst_sell >= max(burst_buy * 2, BURST_SIG):
        score -= 1
    if score >= 1:
        return "疑似买入"
    if score <= -1:
        return "疑似卖出"
    return "中性"


def market_force(rows):
    """一组当日行（同一天，或多天合计）→ 市场级买入/卖出力度汇总。"""
    net_vals = [r["net_subscribe"] for r in rows
                if r.get("net_subscribe") is not None]
    has_net = bool(net_vals)
    net = sum(net_vals) if has_net else None
    buy = sum((r.get("burst_buy") or 0.0) for r in rows)
    sell = sum((r.get("burst_sell") or 0.0) for r in rows)
    amount = sum((r.get("amount") or 0.0) for r in rows)
    avg_vals = [r["avg_amount20"] for r in rows if r.get("avg_amount20")]
    avg = sum(avg_vals) if avg_vals else None
    ratio = round(amount / avg, 2) if avg else None
    score = 0
    if has_net:
        if net >= FORCE_STRONG:
            score += 2
        elif net >= FORCE_WEAK:
            score += 1
        elif net <= -FORCE_STRONG:
            score -= 2
        elif net <= -FORCE_WEAK:
            score -= 1
    if buy >= BURST_STRONG and buy >= sell * 2:
        score += 2
    elif buy >= BURST_WEAK and buy >= sell * 2:
        score += 1
    if sell >= BURST_STRONG and sell >= buy * 2:
        score -= 2
    elif sell >= BURST_WEAK and sell >= buy * 2:
        score -= 1
    if score >= 2:
        label, cls = "疑似买入 · 强", "up"
    elif score == 1:
        label, cls = "疑似买入 · 弱", "up"
    elif score <= -2:
        label, cls = "疑似卖出 · 强", "down"
    elif score == -1:
        label, cls = "疑似卖出 · 弱", "down"
    else:
        label, cls = "中性", "flat"
    return {
        "score": score, "label": label, "cls": cls,
        "net_subscribe": round(net, 0) if has_net else None, "has_net": has_net,
        "burst_buy": round(buy, 0), "burst_sell": round(sell, 0),
        "amount": round(amount, 0), "avg_amount20": round(avg, 0) if avg else None,
        "ratio": ratio,
        "buy_cnt": sum(1 for r in rows if r.get("verdict") == "疑似买入"),
        "sell_cnt": sum(1 for r in rows if r.get("verdict") == "疑似卖出"),
        "etf_cnt": len(rows),
    }


# ---------------------------------------------------------------- storage

_UPSERT_SQL = (
    "INSERT OR REPLACE INTO etf_flow_daily (date, code, name, grp, close, "
    "prev_close, chg_pct, amount, volume, shares, shares_delta, net_subscribe, "
    "avg_amount20, ratio, bursts_json, burst_buy, burst_sell, verdict, source, "
    "ok, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")


def _upsert(conn, row):
    conn.execute(_UPSERT_SQL, (
        row["date"], row["code"], row["name"], row["group"],
        row["close"], row["prev_close"], row["chg_pct"], row["amount"],
        row["volume"], row["shares"], row["shares_delta"], row["net_subscribe"],
        row["avg_amount20"], row["ratio"],
        json.dumps(row["bursts"], ensure_ascii=False),
        row["burst_buy"], row["burst_sell"], row["verdict"], row["source"],
        int(row.get("ok") or 0), row["updated_at"]))


def _load_rows(conn, ds):
    rows = conn.execute(
        "SELECT * FROM etf_flow_daily WHERE date = ? ORDER BY amount DESC, code",
        (ds,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["bursts"] = json.loads(d.pop("bursts_json") or "[]")
        except Exception:
            d["bursts"] = []
        d["group"] = d.pop("grp", None)
        # 旧数据是不带时区的服务器本地时间，统一成带 +08:00 的 ISO 串再给前端
        d["updated_at"] = review_mod.iso_beijing(d.get("updated_at"))
        out.append(d)
    return out


def _shares_from(conn):
    row = conn.execute(
        "SELECT MIN(date) AS d FROM etf_flow_daily WHERE shares IS NOT NULL"
    ).fetchone()
    return row["d"] if row and row["d"] else None


def _is_final(updated_at, ok, d, now=None):
    """某日数据是否可直接用缓存。

    - 目标日仍在盘中（当日 15:05 前）：完整快照 5 分钟、降级快照 1 分钟内有效；
    - 目标日已收盘（当日 15:05 后，或周末 / 休市日 / 开盘前回看上一交易日）：
      收盘后采到的完整快照（ok=1）即定稿；降级快照仍按间隔重试——过去交易日的
      行情不会再变，只有数据源恢复才可能补齐，重试间隔放宽到 10 分钟。
    """
    ts = _to_bj(updated_at)
    if ts is None:
        return False
    now = now or _bj_now()
    if now.tzinfo is not None:
        now = now.astimezone(review_mod.CN_TZ).replace(tzinfo=None)
    age = (now - ts).total_seconds()
    same_day = now.date() == d
    closed = now.date() > d or (same_day and (now.hour, now.minute) >= (15, 5))
    if not closed:
        return 0 <= age < (FRESH_SECS if ok else RETRY_SECS)
    after_close = ts.date() > d or (ts.date() == d
                                    and (ts.hour, ts.minute) >= (15, 5))
    if ok and after_close:
        return True
    return 0 <= age < (RETRY_SECS if same_day else PAST_RETRY_SECS)


# ---------------------------------------------------------------- collect / read

def collect_day(conn, d):
    """采集当日（仅 review_date 当日）ETF 数据并回填近 20 个交易日。

    返回 notes（降级说明列表）；空列表表示完整。
    """
    today = live_date()
    if d > today:
        raise ValueError("不能采集未来日期的 ETF 资金数据")
    if d != today:
        raise ValueError("历史日期只读，不做采集")
    ds = _iso(d)
    now_iso = _now_iso()
    notes = []

    quotes, qsrc, qerr = fetch_quotes()
    if not quotes:
        notes.append(f"ETF 报价不可用（腾讯/新浪均失败：{qerr}）")
    shares_ok = any(v.get("shares") for v in quotes.values())
    if quotes and not shares_ok:
        notes.append("份额字段不可用（已降级为新浪报价），净申赎无法计算")

    kline5_map, minutes_map = {}, {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        fk = {ex.submit(fetch_kline5, c): c for c in POOL_CODES}
        fm = {ex.submit(fetch_minutes, c): c for c in POOL_CODES}
        for fut, c in fk.items():
            try:
                kline5_map[c] = fut.result()
            except Exception:
                kline5_map[c] = {}
        for fut, c in fm.items():
            try:
                minutes_map[c] = fut.result()
            except Exception:
                minutes_map[c] = None

    existing = {(r["date"], r["code"]) for r in conn.execute(
        "SELECT date, code FROM etf_flow_daily WHERE date >= ? AND date <= ?",
        (_iso(d - timedelta(days=45)), ds)).fetchall()}

    for code in POOL_CODES:
        meta = POOL_BY_CODE[code]
        q = quotes.get(code) or {}
        k5 = kline5_map.get(code) or {}
        day_stats = {}
        for day, bars in k5.items():
            if not bars:
                continue
            day_stats[day] = {
                "amount": sum(b["amount"] for b in bars),
                "close": bars[-1]["price"],
                "bars": bars,
            }
        days_sorted = sorted(day_stats)
        # --- 当日
        st = day_stats.get(ds)
        minutes = minutes_map.get(code)
        has_session = st is not None or (minutes and minutes.get("date") == ds)
        if not has_session:
            continue        # 当日无行情（非交易日或数据源未更新）：不把上一交易日的数据记到今天
        amount = st["amount"] if st else q.get("amount")
        if amount is None:
            amount = q.get("amount")
        close = st["close"] if st else q.get("price")
        prev_close = q.get("prev_close")
        if prev_close is None:
            idx = days_sorted.index(ds) if ds in days_sorted else len(days_sorted)
            if idx > 0:
                prev_close = day_stats[days_sorted[idx - 1]]["close"]
        chg_pct = review_mod._pct(close, prev_close)
        prior_days = [x for x in days_sorted if x < ds][-20:]
        avg20 = (sum(day_stats[x]["amount"] for x in prior_days) / len(prior_days)
                 if len(prior_days) >= 10 else None)
        ratio = round(amount / avg20, 2) if (amount and avg20) else None
        if minutes and minutes.get("date") == ds and minutes.get("bars"):
            bursts = detect_bursts(minutes["bars"], avg20, 240, BURST_FLOOR_1M) \
                if avg20 else []
            unit = "1m"
        elif st:
            bursts = detect_bursts(st["bars"], avg20, 48, BURST_FLOOR_5M) \
                if avg20 else []
            unit = "5m"
        else:
            bursts, unit = [], None
        burst_buy, burst_sell = summarize_bursts(bursts)
        shares = q.get("shares")
        shares_delta = net_subscribe = None
        if shares:
            prev = conn.execute(
                "SELECT date, shares FROM etf_flow_daily WHERE code = ? AND date < ? "
                "AND shares IS NOT NULL ORDER BY date DESC LIMIT 1",
                (code, ds)).fetchone()
            if prev and prev["shares"]:
                shares_delta = shares - prev["shares"]
                vol_shares = (q.get("volume") or 0.0) * 100.0
                vwap = (amount / vol_shares) if (amount and vol_shares) else close
                if vwap:
                    net_subscribe = round(shares_delta * vwap, 0)
        ok = 1 if (amount is not None and avg20 is not None and shares) else 0
        _upsert(conn, {
            "date": ds, "code": code, "name": meta["name"], "group": meta["group"],
            "close": close, "prev_close": prev_close, "chg_pct": chg_pct,
            "amount": round(amount, 0) if amount is not None else None,
            "volume": q.get("volume"),
            "shares": shares, "shares_delta": shares_delta,
            "net_subscribe": net_subscribe,
            "avg_amount20": round(avg20, 0) if avg20 else None, "ratio": ratio,
            "bursts": bursts, "burst_buy": burst_buy, "burst_sell": burst_sell,
            "verdict": classify_verdict(net_subscribe, burst_buy, burst_sell),
            "source": f"{qsrc or 'none'}+{unit or 'none'}" if quotes else "none",
            "ok": ok, "updated_at": now_iso,
        })

        # --- 回填近 20 个交易日（只补缺失行；份额无法回溯 → 仅成交额/5 分钟脉冲）
        for i, day in enumerate(days_sorted):
            if day >= ds or (day, code) in existing:
                continue
            stb = day_stats[day]
            prior = days_sorted[:i][-20:]
            b_avg = (sum(day_stats[x]["amount"] for x in prior) / len(prior)
                     if len(prior) >= 10 else None)
            b_bursts = detect_bursts(stb["bars"], b_avg, 48, BURST_FLOOR_5M) \
                if b_avg else []
            b_buy, b_sell = summarize_bursts(b_bursts)
            b_prev = day_stats[days_sorted[i - 1]]["close"] if i > 0 else None
            _upsert(conn, {
                "date": day, "code": code, "name": meta["name"],
                "group": meta["group"],
                "close": stb["close"], "prev_close": b_prev,
                "chg_pct": review_mod._pct(stb["close"], b_prev),
                "amount": round(stb["amount"], 0), "volume": None,
                "shares": None, "shares_delta": None, "net_subscribe": None,
                "avg_amount20": round(b_avg, 0) if b_avg else None,
                "ratio": round(stb["amount"] / b_avg, 2) if b_avg else None,
                "bursts": b_bursts, "burst_buy": b_buy, "burst_sell": b_sell,
                "verdict": classify_verdict(None, b_buy, b_sell),
                "source": "backfill-5m", "ok": 0, "updated_at": now_iso,
            })
            existing.add((day, code))

    conn.commit()
    return notes


def _timeline(items):
    """把各 ETF 的脉冲段按 5 分钟桶聚合 → 市场级时间线（按时间升序）。"""
    buckets = {}
    for it in items:
        for b in it.get("bursts") or []:
            hm = str(b.get("start") or "")
            if len(hm) != 5 or ":" not in hm:
                continue
            hh, mm = hm.split(":")
            try:
                key = f"{hh}:{(int(mm) // 5) * 5:02d}"
            except ValueError:
                continue
            e = buckets.setdefault(key, {"time": key, "amount": 0.0, "buy": 0.0,
                                         "sell": 0.0, "codes": [], "names": []})
            amt = b.get("amount") or 0.0
            e["amount"] += amt
            if b.get("dir") == "下砸":
                e["sell"] += amt
            else:
                e["buy"] += amt
            if it["code"] not in e["codes"]:
                e["codes"].append(it["code"])
                e["names"].append(it["name"])
    out = []
    for b in buckets.values():
        if b["buy"] > 0 and b["buy"] >= b["sell"] * 1.5:
            d = "疑似买入"
        elif b["sell"] > 0 and b["sell"] >= b["buy"] * 1.5:
            d = "疑似卖出"
        else:
            d = "多空交织"
        out.append({"time": b["time"], "amount": round(b["amount"], 0),
                    "buy": round(b["buy"], 0), "sell": round(b["sell"], 0),
                    "dir": d, "codes": b["codes"], "names": b["names"]})
    out.sort(key=lambda x: x["time"])
    return out


def _rows_state(conn, ds):
    """某日已落库行的 (最新 updated_at, 是否全部完整 ok=1)。"""
    row = conn.execute(
        "SELECT MAX(updated_at) AS u, MIN(ok) AS ok FROM etf_flow_daily "
        "WHERE date = ?", (ds,)).fetchone()
    updated = row["u"] if row else None
    ok = bool(row["ok"]) if row and row["ok"] is not None else False
    return updated, ok


# date-iso -> time.monotonic()：最近一次采集完成的时刻（只在持有该日采集锁时读写）
_COLLECT_DONE = {}


def get_flow(conn, d=None, force=False):
    """读取某日 ETF 资金动向；当日数据过期时自动采集（force 强制刷新）。"""
    today = live_date()
    d = d or today
    if d > today:
        raise ValueError("不能查看未来日期的 ETF 资金数据")
    ds = _iso(d)
    notes = []
    if d == today:
        asked = time.monotonic()
        with baseline_gen.keyed_lock("etf_flow:" + ds):
            # 同一时刻只让一个线程采集（多标签页/多用户同时打开、或页面请求
            # 撞上调度器留档）；等锁期间别的线程刚采完就直接用它的结果——
            # 那次采集发生在本次请求之后，对 force 也算满足
            reused = _COLLECT_DONE.get(ds, -1.0) >= asked
            if not reused:
                updated, ok = _rows_state(conn, ds)
                if force or not _is_final(updated, ok, d):
                    try:
                        notes = collect_day(conn, d) or []
                    except Exception as e:
                        log.warning("etf flow collect failed: %s", e)
                        notes = [f"ETF 资金数据采集失败：{e}"]
                    else:
                        _COLLECT_DONE[ds] = time.monotonic()
    rows = _load_rows(conn, ds)
    if not rows:
        if d == today and not notes:
            notes.append("当日暂无 ETF 行情（非交易日或数据源未更新）")
        return {
            "date": ds, "asof": None,
            "notes": notes + ["该日期暂无 ETF 资金快照（仅交易日采集：收盘窗口自动留档，或当日打开复盘页时采集）"],
            "summary": None, "items": [], "timeline": [],
            "shares_from": _shares_from(conn),
        }
    summary = market_force(rows)
    if not summary["has_net"]:
        notes.append("当日无份额记录：净申赎无法计算（份额自首次采集日起按日记录）")
    if all((it.get("source") or "").startswith("backfill") for it in rows):
        notes.append("该日期为 5 分钟 K 线回填数据：无份额（净申赎）与 1 分钟脉冲，仅成交额 / 5 分钟脉冲")
    if summary["avg_amount20"] is None:
        notes.append("近 20 日成交额基线不足，放量倍数与脉冲不可用")
    asof = review_mod.iso_beijing(
        max((it.get("updated_at") or "" for it in rows), default="")) or None
    return {
        "date": ds, "asof": asof, "notes": notes,
        "summary": summary, "items": rows, "timeline": _timeline(rows),
        "shares_from": _shares_from(conn),
    }


def flow_history(conn, days=30, end=None):
    """历史买入/卖出力度：按日汇总 + 区间按 ETF 聚合。"""
    end = end or live_date()
    days = max(1, min(365, int(days or 30)))
    start = end - timedelta(days=days - 1)
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM etf_flow_daily WHERE date BETWEEN ? AND ? ORDER BY date DESC",
        (_iso(start), _iso(end))).fetchall()]
    by_date = {}
    for r in rows:
        by_date.setdefault(r["date"], []).append(r)
    day_list = []
    for d in sorted(by_date, reverse=True):
        rs = by_date[d]
        f = market_force(rs)
        day_list.append({
            "date": d, "amount": f["amount"], "avg_amount20": f["avg_amount20"],
            "ratio": f["ratio"], "net_subscribe": f["net_subscribe"],
            "has_net": f["has_net"], "burst_buy": f["burst_buy"],
            "burst_sell": f["burst_sell"], "label": f["label"], "cls": f["cls"],
            "score": f["score"], "buy_cnt": f["buy_cnt"],
            "sell_cnt": f["sell_cnt"], "etf_cnt": f["etf_cnt"],
            "has_bursts": any((r["burst_buy"] or 0) + (r["burst_sell"] or 0) > 0
                              for r in rs),
            "backfill": all((r["source"] or "").startswith("backfill") for r in rs),
        })
    by_code = {}
    for r in rows:
        e = by_code.setdefault(r["code"], {
            "code": r["code"], "name": r["name"], "group": r["grp"],
            "days": 0, "net_subscribe": None, "has_net": False,
            "burst_buy": 0.0, "burst_sell": 0.0, "amount": 0.0,
            "ratio_sum": 0.0, "ratio_n": 0, "buy_days": 0, "sell_days": 0,
            "last_date": None, "last_verdict": None})
        e["days"] += 1
        if r["net_subscribe"] is not None:
            e["net_subscribe"] = (e["net_subscribe"] or 0.0) + r["net_subscribe"]
            e["has_net"] = True
        e["burst_buy"] += r["burst_buy"] or 0.0
        e["burst_sell"] += r["burst_sell"] or 0.0
        e["amount"] += r["amount"] or 0.0
        if r["ratio"] is not None:
            e["ratio_sum"] += r["ratio"]
            e["ratio_n"] += 1
        if r["verdict"] == "疑似买入":
            e["buy_days"] += 1
        elif r["verdict"] == "疑似卖出":
            e["sell_days"] += 1
        if e["last_date"] is None or r["date"] > e["last_date"]:
            e["last_date"] = r["date"]
            e["last_verdict"] = r["verdict"]
    items = []
    for e in by_code.values():
        items.append({
            "code": e["code"], "name": e["name"], "group": e["group"],
            "days": e["days"],
            "net_subscribe": round(e["net_subscribe"], 0) if e["has_net"] else None,
            "has_net": e["has_net"],
            "burst_buy": round(e["burst_buy"], 0),
            "burst_sell": round(e["burst_sell"], 0),
            "amount": round(e["amount"], 0),
            "avg_ratio": round(e["ratio_sum"] / e["ratio_n"], 2) if e["ratio_n"] else None,
            "buy_days": e["buy_days"], "sell_days": e["sell_days"],
            "last_date": e["last_date"], "last_verdict": e["last_verdict"],
        })
    items.sort(key=lambda x: (-x["days"], -(x["net_subscribe"] or 0), x["code"]))
    totals = market_force(rows) if rows else None
    if totals is not None:
        totals["buy_days"] = sum(1 for x in day_list if x["cls"] == "up")
        totals["sell_days"] = sum(1 for x in day_list if x["cls"] == "down")
    return {
        "start": _iso(start), "end": _iso(end), "days": days,
        "data_days": len(day_list), "dates": day_list, "by_code": items,
        "totals": totals, "shares_from": _shares_from(conn),
    }
