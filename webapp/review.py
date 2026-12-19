"""每日复盘五步法 —— 自动取数 + 规则判定（纯标准库，不依赖大模型）。

方法口径（每日复盘五步法）：
  1 看大盘：指数涨跌、两市成交额、涨跌家数、涨停/跌停/炸板 → 档位规则
  2 找主线：行业/概念板块涨跌、主力净流入、领涨股、上涨家数占比 → 主线候选
  3 辨情绪：涨停池/跌停池/炸板池、连板高度与梯队、昨日涨停今日表现 → 情绪温度
  4 查持仓：用户维护持仓（成本/止损/止盈/买入逻辑），自动拉行情并判定条件触发
  5 写计划：用户填写观察变量与条件预案；系统按自选/持仓/主线给出候选观察项

数据源（沿用项目多级回退思路）：
  - A股指数：新浪 hq.sinajs.cn → 腾讯 qt.gtimg.cn
  - 全市场广度：东财 clist（全量分页，仅取 f3/f12）
  - 涨停/跌停/炸板池：东财 push2ex getTopicZTPool / DTPool / ZBPool
  - 板块排行：东财 clist（行业 m:90+t:2 / 概念 m:90+t:3）
  - 昨日涨停今日表现：上一交易日涨停池代码 → 新浪批量报价
  - 美股指数：新浪 gb_$ 报价（与自选行情同源）
任一项不可用时该区块返回 None 并在 notes 里说明，页面照常渲染其余步骤。
"""
import json
import logging
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

from . import baseline_gen, quotes as quotes_mod

log = logging.getLogger("stockmon.review")

CN_TZ = timezone(timedelta(hours=8))
EM_UT = "7eea3edcaed734bea9cbfc24409ed989"
_EM_HEADERS = {"User-Agent": baseline_gen.UA,
               "Referer": "https://quote.eastmoney.com/"}
_SINA_HEADERS = {"User-Agent": baseline_gen.UA,
                 "Referer": "https://finance.sina.com.cn"}
_A_FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"      # 沪深主板+创业板+科创板
_BOARD_FIELDS = "f3,f12,f14,f62,f104,f105,f128,f136,f140"
_CLIST_URL = ("https://push2.eastmoney.com/api/qt/clist/get?pn={pn}&pz={pz}"
              "&po={po}&np=1&fltt=2&invt=2&fid={fid}&fs={fs}&fields={fields}")

CN_INDICES = [
    ("000001", "sh000001", "上证指数"),
    ("399001", "sz399001", "深证成指"),
    ("399006", "sz399006", "创业板指"),
    ("000688", "sh000688", "科创50"),
    ("000300", "sh000300", "沪深300"),
    ("000852", "sh000852", "中证1000"),
]
_CORE_INDEX = ("000001", "399001", "399006", "000300")   # 档位判定用主要指数
US_INDICES = [
    ("DJI", "gb_$dji", "$DJI", "道琼斯"),
    ("IXIC", "gb_$ixic", "$IXIC", "纳斯达克"),
    ("SPX", "gb_$inx", "$INX", "标普500"),
    ("SOX", "gb_$sox", "$SOX", "费城半导体"),
]

_SNAPSHOT_TTL = 600      # 当日快照 10 分钟内不重复拉取
_DEGRADED_TTL = 60       # 有缺项的降级快照只缓存 1 分钟，数据源恢复后尽快补齐
_SNAP_KEEP = 60          # 历史快照最多保留条数（清理用）


# ---------------------------------------------------------------- helpers

def _pct(a, b):
    """(a/b - 1) * 100，四舍五入两位并消掉 -0.0。"""
    if not a or not b:
        return None
    v = round((a / b - 1) * 100, 2)
    return 0.0 if v == 0 else v


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _i(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _json(url, timeout=8):
    raw = baseline_gen._fetch(url, _EM_HEADERS, timeout)
    return json.loads(raw.decode("utf-8", "replace"))


def _text(raw):
    if isinstance(raw, bytes):
        return raw.decode("gbk", "replace")
    return str(raw or "")


def cn_now():
    return datetime.now(CN_TZ)


def to_beijing(raw):
    """库内时间戳 → aware 北京时间；解析失败返回 None。

    旧数据不带时区（写入时的服务器本地时间，部署机为 UTC），按系统时区还原；
    新写入的时间戳一律自带 +08:00。
    """
    if not raw:
        return None
    try:
        ts = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    if ts.tzinfo is None:
        ts = ts.astimezone()
    return ts.astimezone(CN_TZ)


def iso_beijing(raw):
    """库内时间戳 → 带 +08:00 的 ISO 串（接口输出用，前端 new Date 可直接解析）；
    解析失败原样返回。"""
    ts = to_beijing(raw)
    return ts.isoformat(timespec="seconds") if ts else raw


def iso_utc(raw):
    """库内 UTC 裸时间 → 带 +08:00 的 ISO 串。

    与 to_beijing 的区别：这类字段（users.created_at / sessions.* / SQLite
    datetime('now') 写入的 instruments.created_at 等）从来都是 UTC，与部署机
    时区无关，不能按「服务器本地时间」还原。解析失败原样返回。
    """
    if not raw:
        return raw
    try:
        ts = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return raw
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(CN_TZ).isoformat(timespec="seconds")


# A 股休市日（工作日但不开市；周末本来就不开市，不在此列）。
# 来源：上交所休市安排通知（2025 / 2026 上证公告〔2025〕45 号 / 2027 证监会安排）。
# 日历未覆盖的年份按「周末休市」近似；新一年安排公布后在此追加即可。
CN_HOLIDAYS = {
    # 2025
    date(2025, 1, 1),
    date(2025, 1, 28), date(2025, 1, 29), date(2025, 1, 30), date(2025, 1, 31),
    date(2025, 2, 3), date(2025, 2, 4),
    date(2025, 4, 4),
    date(2025, 5, 1), date(2025, 5, 2), date(2025, 5, 5),
    date(2025, 6, 2),
    date(2025, 10, 1), date(2025, 10, 2), date(2025, 10, 3), date(2025, 10, 6),
    date(2025, 10, 7), date(2025, 10, 8),
    # 2026
    date(2026, 1, 1), date(2026, 1, 2),
    date(2026, 2, 16), date(2026, 2, 17), date(2026, 2, 18), date(2026, 2, 19),
    date(2026, 2, 20), date(2026, 2, 23),
    date(2026, 4, 6),
    date(2026, 5, 1), date(2026, 5, 4), date(2026, 5, 5),
    date(2026, 6, 19),
    date(2026, 9, 25),
    date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 5), date(2026, 10, 6),
    date(2026, 10, 7),
    # 2027
    date(2027, 1, 1),
    date(2027, 2, 5), date(2027, 2, 8), date(2027, 2, 9), date(2027, 2, 10),
    date(2027, 2, 11), date(2027, 2, 12),
    date(2027, 4, 5),
    date(2027, 5, 3), date(2027, 5, 4), date(2027, 5, 5),
    date(2027, 6, 9),
    date(2027, 9, 15),
    date(2027, 10, 1), date(2027, 10, 4), date(2027, 10, 5), date(2027, 10, 6),
    date(2027, 10, 7),
}


def is_trading_day(d):
    """是否 A 股交易日：工作日且不在休市日历里。"""
    return d.weekday() < 5 and d not in CN_HOLIDAYS


def prev_trading_day(d):
    """上一交易日（跳过周末与法定休市日）。"""
    d = d - timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def review_date(now=None):
    """已收盘定稿的复盘日：交易日 15:05 前取上一交易日；周末/休市日回退到上一交易日。"""
    cur = now or cn_now()
    d = cur.date()
    if not is_trading_day(d) or (cur.hour, cur.minute) < (15, 5):
        d = prev_trading_day(d)
    return d


def display_date(now=None):
    """复盘页默认显示日：交易日开盘后（09:30 起）显示当天；开盘前 / 周末 / 休市日
    显示上一交易日（即上一个工作日的盘后信息）。"""
    cur = now or cn_now()
    d = cur.date()
    if is_trading_day(d) and (cur.hour, cur.minute) >= (9, 30):
        return d
    return prev_trading_day(d)


def _iso(d):
    return d.isoformat()


def _ymd(d):
    return d.strftime("%Y%m%d")


def _sina_code6(code6):
    if code6.startswith("6"):
        return "sh" + code6
    if code6.startswith(("8", "4", "9")):
        return "bj" + code6
    return "sz" + code6


# ---------------------------------------------------------------- indices

_SINA_INDEX_RE = re.compile(r'hq_str_([a-z]{2}\d{6})="([^"]*)"')


def _parse_sina_index(raw):
    out = {}
    for m in _SINA_INDEX_RE.finditer(_text(raw)):
        f = m.group(2).split(",")
        if len(f) < 32:
            continue
        price, prev = _f(f[3]), _f(f[2])
        if not price or not prev:
            continue
        out[m.group(1)] = {
            "name": f[0], "price": round(price, 2),
            "change_pct": _pct(price, prev),
            "amount": _f(f[9]) or 0.0, "date": f[30],
        }
    return out


_QT_INDEX_RE = re.compile(r'v_([a-z]{2}\d{6})="([^"]*)"')


def _parse_tencent_index(raw):
    out = {}
    for m in _QT_INDEX_RE.finditer(_text(raw)):
        s = m.group(2).split("~")
        if len(s) < 6:
            continue
        price, prev = _f(s[3]), _f(s[4])
        if not price or not prev:
            continue
        # 成交额：取「现价/成交量/成交额(元)」复合字段（对字段位移不敏感）
        amount = 0.0
        for fld in s:
            parts = fld.split("/")
            if len(parts) == 3 and _f(parts[2]):
                amount = _f(parts[2]) or 0.0
                break
        out[m.group(1)] = {
            "name": s[1], "price": round(price, 2),
            "change_pct": _pct(price, prev), "amount": amount,
        }
    return out


def fetch_indices():
    """A股主要指数 → ([{code,name,price,change_pct,amount}], source)。"""
    codes = [s for _, s, _ in CN_INDICES]
    data, src = {}, None
    try:
        raw = baseline_gen._fetch("https://hq.sinajs.cn/list=" + ",".join(codes),
                                  _SINA_HEADERS, 8)
        data = _parse_sina_index(raw)
        src = "sina" if data else None
    except Exception as e:
        log.info("review indices sina failed: %s", e)
    if not data:
        try:
            raw = baseline_gen._fetch("https://qt.gtimg.cn/q=" + ",".join(codes),
                                      {"User-Agent": baseline_gen.UA}, 8)
            data = _parse_tencent_index(raw)
            src = "tencent" if data else None
        except Exception as e:
            log.info("review indices tencent failed: %s", e)
    out = []
    for code, sina, name in CN_INDICES:
        q = data.get(sina)
        if q:
            out.append({"code": code, "name": q["name"] or name,
                        "price": q["price"], "change_pct": q["change_pct"],
                        "amount": round(q["amount"], 0)})
    return out, src


def fetch_us_indices():
    """美股主要指数（隔夜收盘）→ [{code,name,price,change_pct,date}]。"""
    codes = [s for _, s, _, _ in US_INDICES]
    try:
        raw = baseline_gen._fetch("https://hq.sinajs.cn/list=" + ",".join(codes),
                                  _SINA_HEADERS, 8)
        parsed = quotes_mod._parse_us(_text(raw))
    except Exception as e:
        log.info("review us indices failed: %s", e)
        return []
    out = []
    for code, _, key, name in US_INDICES:
        q = parsed.get(key)
        if q:
            out.append({"code": code, "name": name, "price": q["price"],
                        "change_pct": q["day_change_pct"], "date": q.get("date")})
    return out


# ---------------------------------------------------------------- breadth

def _clist_page(fs, fields, page=1, pz=100, fid="f3", po=1, timeout=8):
    url = _CLIST_URL.format(pn=page, pz=pz, po=po, fid=fid,
                            fs=urllib.parse.quote(fs, safe=":+,!"),
                            fields=fields)
    d = _json(url, timeout)
    data = d.get("data") or {}
    diff = data.get("diff") or []
    if isinstance(diff, dict):
        diff = list(diff.values())
    return diff, _i(data.get("total"))


def fetch_breadth():
    """全市场涨跌家数：东财 clist 全量分页 → 新浪全市场二分兜底。
    首屏失败即放弃东财，避免 56 次超时。"""
    try:
        first, total = _clist_page(_A_FS, "f3,f12,f14", page=1, pz=100)
    except Exception as e:
        log.info("review breadth eastmoney failed: %s", e)
        first, total = [], 0
    if not first or total <= 0:
        return fetch_breadth_sina()
    pages = (total + 99) // 100
    rows = list(first)
    if pages > 1:
        def one(p):
            try:
                return p, _clist_page(_A_FS, "f3,f12,f14", page=p, pz=100)[0]
            except Exception:
                return p, []
        missing = []
        with ThreadPoolExecutor(max_workers=6) as ex:
            for p, chunk in ex.map(one, range(2, pages + 1)):
                if chunk:
                    rows.extend(chunk)
                else:
                    missing.append(p)
        for p in missing[:10]:          # 并发被限流的页顺序重试一次
            try:
                chunk = _clist_page(_A_FS, "f3,f12,f14", page=p, pz=100)[0]
                rows.extend(chunk)
            except Exception:
                pass
    up = down = flat = limit_up = limit_down = 0
    for it in rows:
        chg = _f(it.get("f3"))
        if chg is None:
            continue
        if chg > 0:
            up += 1
        elif chg < 0:
            down += 1
        else:
            flat += 1
        cap = _limit_cap(it.get("f12"), it.get("f14"))
        if chg >= cap - 0.2:
            limit_up += 1
        elif chg <= -(cap - 0.2):
            limit_down += 1
    n = up + down + flat
    if n < total * 0.8:      # 分页缺太多 → 视为失败，走新浪兜底
        return fetch_breadth_sina()
    return {"up": up, "down": down, "flat": flat, "total": n,
            "up_ratio": round(up / n, 4) if n else None,
            "limit_up_est": limit_up, "limit_down_est": limit_down,
            "source": "eastmoney-clist"}


_SINA_LIST_URL = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/"
                  "json_v2.php/Market_Center.getHQNodeData?page={page}&num=100"
                  "&sort=changepercent&asc={asc}&node=hs_a&symbol=&_s_r_a=page")
_SINA_COUNT_URL = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/"
                   "json_v2.php/Market_Center.getHQNodeStockCount?node=hs_a")


def _limit_cap(code, name):
    """涨跌停幅度上限（%）：北交所 30、ST 5、创业/科创 20、主板 10。"""
    code = str(code or "")
    n = str(name or "").upper()
    if code.startswith(("8", "4", "9")):
        return 30.0
    if "ST" in n:
        return 5.0
    if code.startswith(("300", "301", "688", "689")):
        return 20.0
    return 10.0


def _sina_list_page(page, asc=0):
    raw = baseline_gen._fetch(_SINA_LIST_URL.format(page=page, asc=asc),
                              _SINA_HEADERS, 8)
    arr = json.loads(raw.decode("utf-8", "replace"))
    return arr if isinstance(arr, list) else []


def fetch_breadth_sina():
    """新浪全市场兜底：按涨跌幅排序 + 二分定位，约 10 次请求得到涨跌家数与涨跌停估算。"""
    try:
        raw = baseline_gen._fetch(_SINA_COUNT_URL, _SINA_HEADERS, 8)
        total = int(raw.decode("utf-8", "replace").strip().strip('"'))
    except Exception as e:
        log.info("review sina count failed: %s", e)
        return None
    if total <= 0:
        return None
    pages = (total + 99) // 100
    cache = {}

    def page(p, asc=0):
        k = (p, asc)
        if k not in cache:
            try:
                cache[k] = _sina_list_page(p, asc)
            except Exception as e:
                log.info("review sina list p%s failed: %s", p, e)
                cache[k] = []
        return cache[k]

    def chg(it):
        return _f(it.get("changepercent"))

    try:
        arr1 = page(1)
        if not arr1 or chg(arr1[-1]) is None:
            return None
        if chg(arr1[-1]) <= 0:
            up = sum(1 for it in arr1 if (chg(it) or 0) > 0)
        else:
            lo, hi = 1, pages
            while lo < hi:
                mid = (lo + hi + 1) // 2
                arr = page(mid)
                if not arr or chg(arr[-1]) is None:
                    return None
                if chg(arr[-1]) > 0:
                    lo = mid
                else:
                    hi = mid - 1
            up = (lo - 1) * 100 + len(page(lo))
            if lo < pages:
                up += sum(1 for it in page(lo + 1) if (chg(it) or 0) > 0)
        # 平盘（含停牌 0.00）：从上涨边界页起扫最多 3 页
        flat = 0
        b = min(pages, up // 100 + 1)
        for p in range(b, min(pages, b + 3) + 1):
            arr = page(p)
            if not arr:
                break
            flat += sum(1 for it in arr if (chg(it) or 0) == 0)
            if (chg(arr[0]) or 0) != 0:
                break
        down = max(0, total - up - flat)
        lu = ld = 0
        for asc in (0, 1):
            for p in range(1, min(pages, 4) + 1):
                arr = page(p, asc)
                if not arr:
                    break
                stop = False
                for it in arr:
                    c = chg(it)
                    if c is None:
                        continue
                    if (asc == 0 and c < 4.5) or (asc == 1 and c > -4.5):
                        stop = True
                        continue
                    cap = _limit_cap(it.get("code"), it.get("name"))
                    if c >= cap - 0.2:
                        lu += 1
                    elif c <= -(cap - 0.2):
                        ld += 1
                if stop:
                    break
        return {"up": up, "down": down, "flat": flat, "total": total,
                "up_ratio": round(up / total, 4) if total else None,
                "limit_up_est": lu, "limit_down_est": ld,
                "source": "sina-hs_a"}
    except Exception as e:
        log.info("review sina breadth failed: %s", e)
        return None


# ---------------------------------------------------------------- pools

def _em_pool(kind, d):
    path = {"zt": "getTopicZTPool", "dt": "getTopicDTPool",
            "zb": "getTopicZBPool"}[kind]
    sort = "fund:asc" if kind == "dt" else "fbt:asc"
    url = ("https://push2ex.eastmoney.com/%s?ut=%s&dpt=wz.ztzt&Pageindex=0"
           "&pagesize=200&sort=%s&date=%s"
           % (path, EM_UT, urllib.parse.quote(sort, safe=":"), _ymd(d)))
    j = _json(url, 8)
    data = j.get("data")
    if not isinstance(data, dict):
        return None
    return data


def _hhmmss(v):
    s = str(_i(v)).zfill(6)
    return f"{s[0:2]}:{s[2:4]}:{s[4:6]}"


def _parse_zt(data):
    items = []
    for it in data.get("pool") or []:
        items.append({
            "code": str(it.get("c") or ""), "name": str(it.get("n") or ""),
            "price": round((_f(it.get("p")) or 0) / 1000.0, 2),
            "chg": round(_f(it.get("zdp")) or 0, 2),
            "lbc": max(1, _i(it.get("lbc"))),
            "first_seal": _hhmmss(it.get("fbt")),
            "fund": _f(it.get("fund")) or 0.0,
            "industry": str(it.get("hybk") or ""),
        })
    return items, _i(data.get("tc")) or len(items)


def _parse_dt(data):
    items = []
    for it in data.get("pool") or []:
        items.append({
            "code": str(it.get("c") or ""), "name": str(it.get("n") or ""),
            "price": round((_f(it.get("p")) or 0) / 1000.0, 2),
            "chg": round(_f(it.get("zdp")) or 0, 2),
            "days": max(1, _i(it.get("days"))),
            "industry": str(it.get("hybk") or ""),
        })
    return items, _i(data.get("tc")) or len(items)


def _parse_zb(data):
    items = []
    for it in data.get("pool") or []:
        items.append({
            "code": str(it.get("c") or ""), "name": str(it.get("n") or ""),
            "price": round((_f(it.get("p")) or 0) / 1000.0, 2),
            "chg": round(_f(it.get("zdp")) or 0, 2),
            "times": max(1, _i(it.get("zbc"))),
            "industry": str(it.get("hybk") or ""),
        })
    return items, _i(data.get("tc")) or len(items)


def summarize_pools(raw):
    """raw: {zt/dt/zb: data|None} → 情绪池汇总；全不可用返回 None。"""
    zt_data, dt_data, zb_data = raw.get("zt"), raw.get("dt"), raw.get("zb")
    if zt_data is None and dt_data is None and zb_data is None:
        return None
    zt_items, zt_tc = _parse_zt(zt_data) if zt_data is not None else ([], None)
    dt_items, dt_tc = _parse_dt(dt_data) if dt_data is not None else ([], None)
    zb_items, zb_tc = _parse_zb(zb_data) if zb_data is not None else ([], None)
    ladder = {}
    for it in zt_items:
        ladder[it["lbc"]] = ladder.get(it["lbc"], 0) + 1
    height = max(ladder) if ladder else 0
    zb_rate = None
    if zt_tc is not None and zb_tc is not None and (zt_tc + zb_tc) > 0:
        zb_rate = round(zb_tc / (zt_tc + zb_tc) * 100, 1)
    high = sorted([it for it in zt_items if it["lbc"] >= 3],
                  key=lambda x: (-x["lbc"], -x["fund"]))[:12]
    return {
        "zt": zt_tc, "dt": dt_tc, "zb": zb_tc, "zb_rate": zb_rate,
        "height": height,
        "ladder": [{"lbc": k, "count": ladder[k]} for k in sorted(ladder, reverse=True)],
        "high": high,
        "zt_top": sorted(zt_items, key=lambda x: (-x["lbc"], x["first_seal"]))[:12],
        "dt_top": sorted(dt_items, key=lambda x: (-x["days"], x["name"]))[:8],
        "zt_codes": [it["code"] for it in zt_items],
    }


def fetch_pools(d):
    raw = {}
    for kind in ("zt", "dt", "zb"):
        try:
            raw[kind] = _em_pool(kind, d)
        except Exception as e:
            log.info("review pool %s failed: %s", kind, e)
            raw[kind] = None
    return summarize_pools(raw)


# ---------------------------------------------------------------- prev limit-up

_SINA_BATCH_RE = re.compile(r'hq_str_([a-z]{2}\d{6})="([^"]*)"')


def _sina_batch(codes):
    """批量新浪报价 → {code6: 涨跌幅%|None(停牌)}。"""
    out = {}
    for i in range(0, len(codes), 80):
        chunk = codes[i:i + 80]
        try:
            raw = baseline_gen._fetch("https://hq.sinajs.cn/list=" + ",".join(chunk),
                                      _SINA_HEADERS, 8)
        except Exception as e:
            log.info("review sina batch failed: %s", e)
            continue
        for m in _SINA_BATCH_RE.finditer(_text(raw)):
            f = m.group(2).split(",")
            if len(f) < 4:
                continue
            price, prev = _f(f[3]), _f(f[2])
            code6 = m.group(1)[2:]
            if not price or not prev or price <= 0:
                out[code6] = None
                continue
            out[code6] = _pct(price, prev)
    return out


def fetch_prev_zt_perf(prev_d, today_codes):
    """昨日涨停今日表现：平均涨幅、上涨占比、晋级率。"""
    try:
        data = _em_pool("zt", prev_d)
    except Exception as e:
        log.info("review prev zt pool failed: %s", e)
        return None
    if data is None:
        return None
    items, _ = _parse_zt(data)
    if not items:
        return None
    quotes = _sina_batch([_sina_code6(it["code"]) for it in items
                          if len(it["code"]) == 6])
    samples = []
    chgs = []
    up = 0
    for it in items:
        chg = quotes.get(it["code"])
        if chg is not None:
            chgs.append(chg)
            if chg > 0:
                up += 1
        samples.append({"code": it["code"], "name": it["name"],
                        "lbc": it["lbc"], "chg": chg})
    if not chgs:
        return None
    today = set(today_codes or [])
    promote = sum(1 for it in items if it["code"] in today)
    samples.sort(key=lambda x: -(x["chg"] if x["chg"] is not None else -99))
    return {
        "date": _iso(prev_d), "count": len(items),
        "avg_chg": round(sum(chgs) / len(chgs), 2),
        "up_ratio": round(up / len(chgs), 4),
        "promote": promote,
        "promote_rate": round(promote / len(items) * 100, 1),
        "samples": samples[:10],
    }


# ---------------------------------------------------------------- sectors

def _parse_board_rows(rows):
    out = []
    for it in rows:
        up, down = _i(it.get("f104")), _i(it.get("f105"))
        out.append({
            "code": str(it.get("f12") or ""), "name": str(it.get("f14") or ""),
            "chg": _f(it.get("f3")),
            "fund": _f(it.get("f62")) or 0.0,
            "up": up, "down": down,
            "up_ratio": round(up / (up + down), 4) if (up + down) else None,
            "leader": str(it.get("f128") or ""),
            "leader_chg": _f(it.get("f136")),
            "leader_code": str(it.get("f140") or ""),
        })
    return out


def fetch_sectors():
    """板块排行：东财 clist（含主力净流入/涨跌家数）→ 新浪板块兜底（仅涨幅/领涨股）。"""
    res = {"industries": [], "concepts": [], "losers": [], "errors": [],
           "source": "eastmoney"}
    for kind, label, fs in (("industry", "行业板块", "m:90+t:2+f:!50"),
                            ("concept", "概念板块", "m:90+t:3+f:!50")):
        try:
            rows, _ = _clist_page(fs, _BOARD_FIELDS, page=1, pz=100, fid="f3", po=1)
            items = _parse_board_rows(rows)
        except Exception as e:
            log.info("review sectors %s failed: %s", kind, e)
            res["errors"].append(label)
            items = []
        if kind == "industry":
            res["industries"] = items[:12]
            if items:
                try:
                    rows, _ = _clist_page(fs, _BOARD_FIELDS, page=1, pz=8,
                                          fid="f3", po=0)
                    res["losers"] = _parse_board_rows(rows)[:6]
                except Exception:
                    pass
        else:
            res["concepts"] = items[:12]
    if res["industries"] or res["concepts"]:
        return res
    return fetch_sectors_sina()


_SINA_HY_URL = "https://vip.stock.finance.sina.com.cn/q/view/newSinaHy.php"
_SINA_GN_URL = ("https://vip.stock.finance.sina.com.cn/q/view/"
                "newFLJK.php?param=class")


def _parse_sina_boards(raw):
    """新浪板块 JS 变量 → [{name, chg, leader, leader_chg, count}]。
    字段：0 代码 1 名称 2 家数 3 均价 4 均涨跌额 5 涨跌幅% 6 量 7 额
          8 领涨股代码 9 领涨股涨跌幅 10 领涨股价 11 涨跌额 12 领涨股名。"""
    out = []
    for m in re.finditer(r'"([a-z0-9_]+)":"([^"]*)"', _text(raw)):
        f = m.group(2).split(",")
        if len(f) < 13:
            continue
        chg = _f(f[5])
        if chg is None:
            continue
        out.append({
            "code": f[0], "name": f[1], "chg": round(chg, 2),
            "fund": None, "up": None, "down": None, "up_ratio": None,
            "count": _i(f[2]),
            "leader": f[12], "leader_chg": _f(f[9]),
            "leader_code": re.sub(r"^[a-z]{2}", "", f[8]),
            "source": "sina",
        })
    return out


def fetch_sectors_sina():
    res = {"industries": [], "concepts": [], "losers": [], "errors": [],
           "source": "sina"}
    try:
        hy = _parse_sina_boards(baseline_gen._fetch(_SINA_HY_URL, _SINA_HEADERS, 8))
        hy.sort(key=lambda x: -(x["chg"] or 0))
        res["industries"] = hy[:12]
        res["losers"] = sorted(hy, key=lambda x: x["chg"])[:6]
    except Exception as e:
        log.info("review sina industry failed: %s", e)
        res["errors"].append("行业板块")
    try:
        gn = _parse_sina_boards(baseline_gen._fetch(_SINA_GN_URL, _SINA_HEADERS, 8))
        gn.sort(key=lambda x: -(x["chg"] or 0))
        res["concepts"] = gn[:12]
    except Exception as e:
        log.info("review sina concept failed: %s", e)
        res["errors"].append("概念板块")
    return res


def pick_mainlines(sectors, prev_sets=None):
    """主线候选：涨幅≥2% + 主力净流入>0 + 上涨家数占比≥60%；带连续上榜天数。
    新浪兜底板块没有资金/广度字段，改按涨幅≥2.5% 筛选并在标签里注明缺项。"""
    prev_sets = prev_sets or []
    cands, seen = [], set()
    for kind, items in (("行业", sectors.get("industries") or []),
                        ("概念", sectors.get("concepts") or [])):
        for b in items:
            chg = b.get("chg")
            if chg is None:
                continue
            fund = b.get("fund")
            ur = b.get("up_ratio")
            if fund is None:
                if chg < 2.5:
                    continue
                tags = ["涨幅领先", "缺资金/广度数据"]
            else:
                if chg < 2.0 or fund <= 0:
                    continue
                if ur is not None and ur < 0.6:
                    continue
                tags = ["主力大幅净流入" if fund >= 5e8 else "主力净流入"]
                if ur is not None and ur >= 0.8:
                    tags.append("普涨")
                if chg >= 4:
                    tags.append("涨幅居前")
            if b["code"] in seen:
                continue
            seen.add(b["code"])
            cands.append({**b, "kind": kind, "tags": list(tags)})
    cands.sort(key=lambda x: (-(x.get("chg") or 0), -(x.get("fund") or 0)))
    out = cands[:6]
    for c in out:
        streak = 1
        for prev in prev_sets:
            if c["code"] in prev:
                streak += 1
            else:
                break
        c["streak"] = streak
        if streak >= 2:
            c["tags"].append(f"连续{streak}日")
    return out


def _prev_mainline_sets(conn, before_iso, limit=5):
    sets = []
    try:
        rows = conn.execute(
            "SELECT payload_json FROM review_snapshots WHERE date < ? "
            "ORDER BY date DESC LIMIT ?", (before_iso, limit)).fetchall()
    except Exception:
        return sets
    for r in rows:
        try:
            p = json.loads(r["payload_json"])
            cands = ((p.get("step2") or {}).get("candidates")) or []
            sets.append({c.get("code") for c in cands if c.get("code")})
        except Exception:
            continue
    return sets


# ---------------------------------------------------------------- rules

def grade_market(indices, breadth, pools):
    """大盘档位：主要指数均涨幅 + 上涨家数占比 + 涨停/跌停差 → 强势/偏强/震荡/偏弱/弱势。"""
    score = 0
    reasons = []
    core = [i["change_pct"] for i in (indices or [])
            if i.get("code") in _CORE_INDEX and i.get("change_pct") is not None]
    avg = round(sum(core) / len(core), 2) if core else None
    if avg is not None:
        if avg >= 1.5:
            score += 2
            reasons.append(f"主要指数均涨 {avg:+.2f}%，普涨")
        elif avg >= 0.5:
            score += 1
            reasons.append(f"主要指数均涨 {avg:+.2f}%，偏强")
        elif avg > -0.5:
            reasons.append(f"主要指数均涨 {avg:+.2f}%，窄幅震荡")
        elif avg > -1.5:
            score -= 1
            reasons.append(f"主要指数均跌 {avg:+.2f}%，偏弱")
        else:
            score -= 2
            reasons.append(f"主要指数均跌 {avg:+.2f}%，普跌")
    if breadth and breadth.get("up_ratio") is not None:
        ur = breadth["up_ratio"]
        pct = ur * 100
        if ur >= 0.7:
            score += 2
            reasons.append(f"上涨家数占比 {pct:.0f}%，赚钱效应好")
        elif ur >= 0.55:
            score += 1
            reasons.append(f"上涨家数占比 {pct:.0f}%，略偏多")
        elif ur >= 0.45:
            reasons.append(f"上涨家数占比 {pct:.0f}%，涨跌均衡")
        elif ur >= 0.3:
            score -= 1
            reasons.append(f"上涨家数占比 {pct:.0f}%，跌多涨少")
        else:
            score -= 2
            reasons.append(f"上涨家数占比 {pct:.0f}%，普跌")
    else:
        reasons.append("涨跌家数不可用，档位仅按指数涨跌判定")
    if pools and pools.get("zt") is not None and pools.get("dt") is not None:
        diff = pools["zt"] - pools["dt"]
        if diff >= 40:
            score += 1
            reasons.append(f"涨停 {pools['zt']} 家 vs 跌停 {pools['dt']} 家，短线赚钱效应强")
        elif diff <= -10:
            score -= 1
            reasons.append(f"涨停 {pools['zt']} 家 vs 跌停 {pools['dt']} 家，亏钱效应明显")
        else:
            reasons.append(f"涨停 {pools['zt']} 家 / 跌停 {pools['dt']} 家")
    if score >= 4:
        label, cls = "强势", "up"
    elif score >= 2:
        label, cls = "偏强", "up"
    elif score >= -1:
        label, cls = "震荡", "flat"
    elif score >= -3:
        label, cls = "偏弱", "down"
    else:
        label, cls = "弱势", "down"
    return {"label": label, "cls": cls, "score": score, "avg_chg": avg,
            "reasons": reasons}


def grade_sentiment(pools, prev_perf, breadth):
    """情绪温度 0-100：涨停/跌停/炸板率/连板高度/昨日涨停表现/涨跌家数。"""
    if not pools or pools.get("zt") is None:
        return {"score": None, "label": "数据不足", "cls": "flat",
                "reasons": ["涨停/跌停池数据源暂不可用"]}
    score = 50
    reasons = []
    zt, dt, zb_rate = pools["zt"], pools.get("dt"), pools.get("zb_rate")
    if zt >= 80:
        score += 15
        reasons.append(f"涨停 {zt} 家，涨停潮")
    elif zt >= 60:
        score += 10
        reasons.append(f"涨停 {zt} 家，赚钱效应强")
    elif zt >= 40:
        score += 5
        reasons.append(f"涨停 {zt} 家，活跃")
    elif zt < 20:
        score -= 10
        reasons.append(f"涨停仅 {zt} 家，人气低迷")
    else:
        reasons.append(f"涨停 {zt} 家")
    if dt is not None:
        if dt == 0:
            score += 5
            reasons.append("无跌停，恐慌消退")
        elif dt <= 5:
            reasons.append(f"跌停 {dt} 家")
        elif dt <= 15:
            score -= 8
            reasons.append(f"跌停 {dt} 家，局部亏钱效应")
        else:
            score -= 15
            reasons.append(f"跌停 {dt} 家，恐慌蔓延")
    if zb_rate is not None:
        if zb_rate <= 20:
            score += 8
            reasons.append(f"炸板率 {zb_rate:.0f}%，封板意愿强")
        elif zb_rate <= 30:
            score += 4
            reasons.append(f"炸板率 {zb_rate:.0f}%，尚可")
        elif zb_rate <= 40:
            score -= 2
            reasons.append(f"炸板率 {zb_rate:.0f}%，分歧加大")
        else:
            score -= 10
            reasons.append(f"炸板率 {zb_rate:.0f}%，封板乏力")
    h = pools.get("height") or 0
    if h >= 6:
        score += 10
        reasons.append(f"连板高度 {h} 板，空间打开")
    elif h >= 4:
        score += 5
        reasons.append(f"连板高度 {h} 板")
    elif h == 3:
        score += 2
        reasons.append("连板高度 3 板")
    elif h > 0:
        score -= 5
        reasons.append(f"连板高度仅 {h} 板，空间压制")
    if prev_perf:
        avg = prev_perf["avg_chg"]
        if avg >= 3:
            score += 10
            reasons.append(f"昨日涨停今日均涨 {avg:+.2f}%，接力顺畅")
        elif avg >= 1:
            score += 5
            reasons.append(f"昨日涨停今日均涨 {avg:+.2f}%")
        elif avg >= 0:
            reasons.append(f"昨日涨停今日均涨 {avg:+.2f}%")
        else:
            score -= 8
            reasons.append(f"昨日涨停今日均跌 {avg:+.2f}%，打板亏钱")
        reasons.append(f"晋级率 {prev_perf['promote_rate']:.0f}%"
                       f"（{prev_perf['promote']}/{prev_perf['count']}）")
    if breadth and breadth.get("up_ratio") is not None:
        ur = breadth["up_ratio"]
        if ur >= 0.7:
            score += 8
        elif ur >= 0.55:
            score += 4
        elif ur >= 0.45:
            pass
        elif ur >= 0.3:
            score -= 4
        else:
            score -= 8
    score = max(0, min(100, int(round(score))))
    if score >= 80:
        label, cls = "亢奋", "up"
    elif score >= 65:
        label, cls = "活跃", "up"
    elif score >= 45:
        label, cls = "中性", "flat"
    elif score >= 30:
        label, cls = "低迷", "down"
    else:
        label, cls = "冰点", "down"
    return {"score": score, "label": label, "cls": cls, "reasons": reasons}


def mainline_conclusion(cands, sectors):
    src = sectors.get("source") or "eastmoney"
    if not cands:
        if not (sectors.get("industries") or sectors.get("concepts")):
            return "板块数据暂不可用，无法筛选主线。"
        if src == "sina":
            return "今日板块最大涨幅不足 2.5%（新浪兜底口径：无主力资金/涨跌家数，仅按涨幅强度筛选），主线不清晰，宜控制仓位。"
        return "今日无板块同时满足「涨幅≥2% + 主力净流入>0 + 上涨家数占比≥60%」，主线不清晰，宜控制仓位。"
    parts = []
    for c in cands[:3]:
        tags = "、".join(c["tags"])
        parts.append(f"{c['name']}（{c['kind']} {c['chg']:+.2f}%，{tags}）")
    return "今日主线候选：" + "；".join(parts) + "。真主线需次日看持续性（是否继续放量上涨、梯队是否晋级）。"


# ---------------------------------------------------------------- auto collect

def collect_auto(conn, d):
    """采集某一交易日的自动数据（步骤 1–3）。任一数据源失败则对应区块为空并记 notes。"""
    notes = []
    with ThreadPoolExecutor(max_workers=5) as ex:
        f_idx = ex.submit(fetch_indices)
        f_us = ex.submit(fetch_us_indices)
        f_br = ex.submit(fetch_breadth)
        f_pools = ex.submit(fetch_pools, d)
        f_sec = ex.submit(fetch_sectors)
        indices, idx_src = f_idx.result()
        us_indices = f_us.result()
        breadth = f_br.result()
        pools = f_pools.result()
        sectors = f_sec.result()
    if not indices:
        notes.append("A股指数行情暂不可用（新浪/腾讯均失败）")
    if not us_indices:
        notes.append("美股指数暂不可用")
    if breadth is None:
        notes.append("涨跌家数暂不可用（东财/新浪全市场接口均不可达）")
    elif breadth.get("source") == "sina-hs_a":
        notes.append("涨跌家数为新浪全市场兜底口径（东财接口不可达）")
    if pools is None and breadth and breadth.get("limit_up_est") is not None:
        pools = {"zt": breadth["limit_up_est"], "dt": breadth["limit_down_est"],
                 "zb": None, "zb_rate": None, "height": None, "ladder": [],
                 "high": [], "zt_top": [], "dt_top": [], "zt_codes": [],
                 "estimated": True}
        notes.append("涨停/跌停池不可用，涨停/跌停家数按全市场涨跌幅估算（无连板/炸板/昨日涨停数据）")
    elif pools is None:
        notes.append("涨停/跌停/炸板池暂不可用（东财接口不可达）")
    prev_perf = None
    if pools and pools.get("zt_codes"):
        prev_perf = fetch_prev_zt_perf(prev_trading_day(d), pools["zt_codes"])
        if prev_perf is None:
            notes.append("昨日涨停今日表现暂不可用")
    if sectors.get("errors"):
        notes.append("板块排行部分不可用：" + "、".join(sectors["errors"]))
    if sectors.get("source") == "sina":
        notes.append("板块排行为新浪兜底口径（无主力净流入/涨跌家数，主线候选按涨幅筛选）")
    cands = pick_mainlines(sectors, _prev_mainline_sets(conn, _iso(d)))
    mkt_grade = grade_market(indices, breadth, pools)
    senti = grade_sentiment(pools, prev_perf, breadth)

    sh = next((i for i in indices if i["code"] == "000001"), None)
    sz = next((i for i in indices if i["code"] == "399001"), None)
    turnover = None
    if sh or sz:
        sh_amt = (sh or {}).get("amount") or 0.0
        sz_amt = (sz or {}).get("amount") or 0.0
        turnover = {"sh": round(sh_amt, 0), "sz": round(sz_amt, 0),
                    "total": round(sh_amt + sz_amt, 0)}

    step3 = {
        "title": "辨情绪",
        "temperature": senti,
        "zt": (pools or {}).get("zt"), "dt": (pools or {}).get("dt"),
        "zb": (pools or {}).get("zb"), "zb_rate": (pools or {}).get("zb_rate"),
        "height": (pools or {}).get("height"),
        "ladder": (pools or {}).get("ladder") or [],
        "high": (pools or {}).get("high") or [],
        "zt_top": (pools or {}).get("zt_top") or [],
        "dt_top": (pools or {}).get("dt_top") or [],
        "prev_zt": prev_perf,
    }
    return {
        "date": _iso(d),
        "asof": cn_now().strftime("%Y-%m-%d %H:%M"),
        "notes": notes,
        "step1": {
            "title": "看大盘",
            "indices": indices,
            "us_indices": us_indices,
            "turnover": turnover,
            "breadth": breadth,
            "pools": None if pools is None else {
                "zt": pools["zt"], "dt": pools["dt"], "zb": pools["zb"],
                "zb_rate": pools["zb_rate"], "height": pools["height"],
                "estimated": bool(pools.get("estimated"))},
            "grade": mkt_grade,
            "source": idx_src,
        },
        "step2": {
            "title": "找主线",
            "industries": sectors.get("industries") or [],
            "concepts": sectors.get("concepts") or [],
            "losers": sectors.get("losers") or [],
            "candidates": cands,
            "conclusion": mainline_conclusion(cands, sectors),
            "source": sectors.get("source") or "eastmoney",
        },
        "step3": step3,
    }


def _snapshot_row(conn, ds):
    return conn.execute(
        "SELECT payload_json, created_at FROM review_snapshots WHERE date = ?",
        (ds,)).fetchone()


def _snapshot_payload(row):
    if not row:
        return None
    try:
        return json.loads(row["payload_json"])
    except Exception:
        return None


def _snapshot_fresh(row, cached):
    """快照是否仍在有效期内：完整快照 10 分钟，有缺项的降级快照 1 分钟。"""
    ts = to_beijing(row["created_at"]) if row else None
    if ts is None or cached is None:
        return False
    ttl = _DEGRADED_TTL if cached.get("notes") else _SNAPSHOT_TTL
    return 0 <= (cn_now() - ts).total_seconds() < ttl


# date-iso -> time.monotonic()：最近一次采集完成的时刻（只在持有该日采集锁时读写）
_SNAP_DONE = {}


def get_auto(conn, d, force=False):
    """读取/刷新某交易日自动数据快照 → (auto, cached)。

    「今天」= display_date()：交易日开盘后就是当天（盘中也能看当日实时数据），
    开盘前/周末/休市日则是上一交易日（其盘后快照可读、必要时可重采）。
    当日快照同一时刻只由一个线程采集（多标签页/多用户同时打开、或页面请求
    撞上调度器留档），其余请求等锁后直接吃结果。
    """
    today = display_date()
    if d > today:
        raise ValueError("不能复盘未来日期")
    ds = _iso(d)
    if d < today:
        cached = _snapshot_payload(_snapshot_row(conn, ds))
        if not cached:
            raise LookupError("该日期暂无复盘快照")
        return cached, True
    asked = time.monotonic()
    with baseline_gen.keyed_lock("review:" + ds):
        row = _snapshot_row(conn, ds)
        cached = _snapshot_payload(row)
        # 等锁期间别的线程刚采完：那次采集发生在本次请求之后，对 force 也算满足
        reused = _SNAP_DONE.get(ds, -1.0) >= asked
        if not reused and (force or not _snapshot_fresh(row, cached)):
            auto = collect_auto(conn, d)
            if not (auto.get("step1") or {}).get("indices") and cached:
                # 本次刷新全部失败（断网等）：保留旧快照比覆盖成空更好
                return cached, True
            conn.execute(
                "INSERT OR REPLACE INTO review_snapshots (date, payload_json, created_at) "
                "VALUES (?,?,?)",
                (ds, json.dumps(auto, ensure_ascii=False),
                 cn_now().isoformat(timespec="seconds")))
            try:
                conn.execute(
                    "DELETE FROM review_snapshots WHERE date NOT IN ("
                    "SELECT date FROM review_snapshots ORDER BY date DESC LIMIT ?)",
                    (_SNAP_KEEP,))
            except Exception:
                pass
            conn.commit()
            _SNAP_DONE[ds] = time.monotonic()
            return auto, False
        return cached, True


# ---------------------------------------------------------------- holdings

_WATCH_STATUS = {"above": ("年线上方", "ok"), "pending": ("年线下方·待确认", "warn")}


def _watch_state(w):
    if not w or not w.get("status"):
        return None
    st = str(w["status"])
    if st == "effective":
        return ("有效破位", "danger")
    m = re.match(r"^day(\d+)$", st)
    if m:
        return (f"破位第 {m.group(1)} 天", "danger")
    return _WATCH_STATUS.get(st)


def evaluate_holdings(conn, user_id, rows=None, qmap=None):
    """持仓评估：实时行情 + 盈亏 + 止损/止盈触发 + 关联自选状态。

    qmap 可由调用方预先批量取好（`archive_all_pnl` 多用户共用一次行情请求）；
    为 None 时才自行调用 fetch_quotes。
    """
    if rows is None:
        rows = conn.execute(
            "SELECT * FROM review_holdings WHERE user_id = ? ORDER BY id",
            (user_id,)).fetchall()
    rows = list(rows)
    if not rows:
        return []
    if qmap is None:
        qrows = [{"market": r["market"], "code": r["code"],
                  "sina_code": r["sina_code"], "secid": r["secid"]}
                 for r in rows if r["sina_code"]]
        qmap = {}
        if qrows:
            try:
                qmap, _ = quotes_mod.fetch_quotes(qrows)
            except Exception as e:
                log.info("review holdings quotes failed: %s", e)
    watch = {}
    for r in conn.execute(
            "SELECT i.id, i.market, i.code, i.name, i.ma250, i.last_price, "
            "s.status, s.sell_signal, s.sell_note, s.buy_signal, s.buy_note, "
            "s.st_macd, s.st_rsi, s.volume_ratio, s.day_change_pct AS s_chg "
            "FROM instruments i LEFT JOIN instrument_status s "
            "ON s.instrument_id = i.id WHERE i.user_id = ?", (user_id,)):
        watch[(r["market"], r["code"])] = dict(r)
    out = []
    for r in rows:
        q = qmap.get(str(r["sina_code"])) or {}
        price = q.get("price")
        prev_close = q.get("prev_close")
        chg = q.get("day_change_pct")
        if prev_close is None and price and chg is not None and chg > -100:
            # 兜底行情缺昨收：用当日涨跌幅反推，保证今日盈亏仍可计算
            prev_close = round(price / (1 + chg / 100.0), 4)
        cost, stop, target = r["cost"], r["stop_loss"], r["take_profit"]
        shares = r["shares"]
        pnl = round((price / cost - 1) * 100, 2) if (price and cost) else None
        # 金额口径：数量 × 价格差；数量未填时金额类指标为 None（只保留百分比）
        market_value = round(price * shares, 2) if (price and shares) else None
        cost_value = round(cost * shares, 2) if (cost and shares) else None
        today_pnl = (round((price - prev_close) * shares, 2)
                     if (price and prev_close and shares) else None)
        total_pnl = (round((price - cost) * shares, 2)
                     if (price and cost and shares) else None)
        stop_hit = bool(price and stop and price <= stop)
        target_hit = bool(price and target and price >= target)
        stop_dist = round((price / stop - 1) * 100, 2) if (price and stop) else None
        w = watch.get((r["market"], r["code"]))
        ws = _watch_state(w)
        state, cls = "未触发条件", "flat"
        if stop_hit:
            state, cls = "触发止损", "danger"
        elif target_hit:
            state, cls = "触发止盈", "ok"
        elif ws and ws[1] == "danger":
            state, cls = f"自选提示：{ws[0]}", "danger"
        elif w and w.get("sell_signal"):
            state, cls = f"止盈信号：{w['sell_signal']}", "sell"
        elif w and w.get("buy_signal"):
            state, cls = f"加仓信号：{w['buy_signal']}", "ok"
        elif ws:
            state, cls = ws
        out.append({
            "id": r["id"], "market": r["market"], "code": r["code"],
            "name": r["name"] or (w or {}).get("name") or r["code"],
            "cost": cost, "shares": shares,
            "stop_loss": stop, "take_profit": target,
            "thesis": r["thesis"] or "", "note": r["note"] or "",
            "price": price, "prev_close": prev_close, "change_pct": chg,
            "quote_date": q.get("date"),
            "volume_ratio": q.get("volume_ratio"),
            "pnl_pct": pnl,
            "market_value": market_value, "cost_value": cost_value,
            "today_pnl": today_pnl, "total_pnl": total_pnl,
            "stop_hit": stop_hit, "target_hit": target_hit,
            "stop_dist_pct": stop_dist,
            "state": state, "state_cls": cls,
            "watch": None if not w else {
                "instrument_id": w["id"], "status": w.get("status"),
                "status_label": ws[0] if ws else None,
                "sell_signal": w.get("sell_signal"),
                "sell_note": w.get("sell_note"),
                "buy_signal": w.get("buy_signal"),
                "buy_note": w.get("buy_note"),
                "ma250": w.get("ma250"),
                "volume_ratio": w.get("volume_ratio"),
            },
        })
    return out


def _sum_known(holdings, key):
    vals = [h.get(key) for h in holdings if h.get(key) is not None]
    return round(sum(vals), 2) if vals else None


def holdings_summary(holdings):
    """持仓汇总：触发计数 + 金额口径（市值 / 当日盈亏 / 累计盈亏）。

    金额为各持仓按原币种直接相加（不做汇率换算）；`us` 单独给出美股部分小计，
    方便前端在混合币种时如实提示。
    """
    market_value = _sum_known(holdings, "market_value")
    cost_value = _sum_known(holdings, "cost_value")
    today_pnl = _sum_known(holdings, "today_pnl")
    total_pnl = _sum_known(holdings, "total_pnl")
    today_pct = total_pct = None
    if today_pnl is not None and market_value is not None:
        base = market_value - today_pnl      # 昨收市值
        today_pct = round(today_pnl / base * 100, 2) if base > 0 else None
    if total_pnl is not None and cost_value:
        total_pct = round(total_pnl / cost_value * 100, 2)
    us_rows = [h for h in holdings if str(h.get("market") or "").startswith("us_")]
    us = None
    if us_rows:
        us = {
            "count": len(us_rows),
            "market_value": _sum_known(us_rows, "market_value"),
            "cost_value": _sum_known(us_rows, "cost_value"),
            "today_pnl": _sum_known(us_rows, "today_pnl"),
            "total_pnl": _sum_known(us_rows, "total_pnl"),
        }
    return {
        "count": len(holdings),
        "stopped": sum(1 for h in holdings if h["stop_hit"]),
        "target": sum(1 for h in holdings if h["target_hit"]),
        "normal": sum(1 for h in holdings
                      if not h["stop_hit"] and not h["target_hit"]),
        "missing_price": sum(1 for h in holdings if h["price"] is None),
        "shares_missing": sum(1 for h in holdings if not h.get("shares")),
        "market_value": market_value, "cost_value": cost_value,
        "today_pnl": today_pnl, "today_pnl_pct": today_pct,
        "total_pnl": total_pnl, "total_pnl_pct": total_pct,
        "us": us,
    }


# ---------------------------------------------------------------- holding defaults

_DEFAULT_SL_PCT = 8.0     # 默认止损：成本价下方 8%
_DEFAULT_TP_PCT = 15.0    # 默认止盈：成本价上方 15%


def holding_defaults(conn, user_id):
    """用户的默认止损/止盈比例（相对成本价，百分比）。"""
    sl, tp = _DEFAULT_SL_PCT, _DEFAULT_TP_PCT
    row = conn.execute("SELECT value FROM settings WHERE key = ?",
                       (f"review_defaults:{user_id}",)).fetchone()
    if row:
        try:
            v = json.loads(row["value"] or "{}")
            if v.get("stop_loss_pct") is not None:
                sl = float(v["stop_loss_pct"])
            if v.get("take_profit_pct") is not None:
                tp = float(v["take_profit_pct"])
        except Exception:
            pass
    return {"stop_loss_pct": sl, "take_profit_pct": tp}


def save_holding_defaults(conn, user_id, stop_loss_pct=None, take_profit_pct=None):
    """保存默认止损/止盈比例：止损 (0, 50]，止盈 (0, 1000]。"""
    cur = holding_defaults(conn, user_id)
    sl = cur["stop_loss_pct"] if stop_loss_pct is None else float(stop_loss_pct)
    tp = cur["take_profit_pct"] if take_profit_pct is None else float(take_profit_pct)
    if not (0 < sl <= 50):
        raise ValueError("默认止损比例应在 0–50% 之间")
    if not (0 < tp <= 1000):
        raise ValueError("默认止盈比例应在 0–1000% 之间")
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (f"review_defaults:{user_id}",
         json.dumps({"stop_loss_pct": sl, "take_profit_pct": tp})))
    conn.commit()
    return {"stop_loss_pct": sl, "take_profit_pct": tp}


def default_stop_take(cost, defaults):
    """按默认比例由成本价推出 (止损价, 止盈价)，保留 3 位小数。"""
    if not cost or cost <= 0:
        return None, None
    sl = round(cost * (1 - defaults["stop_loss_pct"] / 100.0), 3)
    tp = round(cost * (1 + defaults["take_profit_pct"] / 100.0), 3)
    return (sl if sl > 0 else None), (tp if tp > 0 else None)


# ---------------------------------------------------------------- daily pnl archive

def _pnl_detail(holdings):
    return [{
        "id": h["id"], "code": h["code"], "name": h["name"],
        "market": h.get("market"),
        "shares": h.get("shares"), "price": h.get("price"),
        "prev_close": h.get("prev_close"), "change_pct": h.get("change_pct"),
        "market_value": h.get("market_value"),
        "today_pnl": h.get("today_pnl"), "total_pnl": h.get("total_pnl"),
        "pnl_pct": h.get("pnl_pct"),
    } for h in holdings]


def archive_pnl(conn, user_id, d, holdings=None, min_interval=0):
    """留档某用户某日的持仓盈亏汇总（每个用户每天一行，覆盖写）。

    以下情况不写、返回 None（保护已有留档不被坏数据覆盖）：
    - 行情全部缺失（断网/数据源故障），金额全是 None；
    - A 股持仓的行情日期与留档日不一致（法定节假日拿到的是上一交易日行情）；
    - min_interval > 0 且距上次留档不足该秒数（页面反复刷新时节流）。
    """
    if holdings is None:
        holdings = evaluate_holdings(conn, user_id)
    if not holdings:
        return None
    if all(h.get("price") is None for h in holdings):
        return None
    cn_dates = {h.get("quote_date") for h in holdings
                if h.get("quote_date")
                and not str(h.get("market") or "").startswith("us_")}
    if cn_dates and _iso(d) not in cn_dates:
        return None
    if min_interval:
        prev = conn.execute(
            "SELECT updated_at FROM review_pnl_daily WHERE user_id = ? AND date = ?",
            (user_id, _iso(d))).fetchone()
        ts = to_beijing(prev["updated_at"]) if prev else None
        if ts is not None:
            age = (cn_now() - ts).total_seconds()
            if 0 <= age < min_interval:
                return None
    s = holdings_summary(holdings)
    conn.execute(
        "INSERT INTO review_pnl_daily (user_id, date, market_value, cost_value, "
        "today_pnl, total_pnl, detail_json, updated_at) VALUES (?,?,?,?,?,?,?,?) "
        "ON CONFLICT(user_id, date) DO UPDATE SET "
        "market_value=excluded.market_value, cost_value=excluded.cost_value, "
        "today_pnl=excluded.today_pnl, total_pnl=excluded.total_pnl, "
        "detail_json=excluded.detail_json, updated_at=excluded.updated_at",
        (user_id, _iso(d), s["market_value"], s["cost_value"],
         s["today_pnl"], s["total_pnl"],
         json.dumps(_pnl_detail(holdings), ensure_ascii=False),
         cn_now().isoformat(timespec="seconds")))
    conn.commit()
    return s


def archive_all_pnl(conn, d):
    """调度器用：给所有有持仓的用户留档当日盈亏。

    所有用户持仓合并成一次批量行情请求（每个标的只取一次），再按用户分别评估、
    留档；单个用户失败不影响其它人。
    """
    rows = conn.execute(
        "SELECT * FROM review_holdings ORDER BY user_id, id").fetchall()
    if not rows:
        return {}
    qrows, seen = [], set()
    for r in rows:
        key = (r["market"], r["code"])
        if r["sina_code"] and key not in seen:
            seen.add(key)
            qrows.append({"market": r["market"], "code": r["code"],
                          "sina_code": r["sina_code"], "secid": r["secid"]})
    qmap = {}
    if qrows:
        try:
            qmap, _ = quotes_mod.fetch_quotes(qrows)
        except Exception as e:
            log.info("pnl archive quotes failed: %s", e)
    by_user = {}
    for r in rows:
        by_user.setdefault(r["user_id"], []).append(r)
    out = {}
    for uid, urows in by_user.items():
        try:
            holdings = evaluate_holdings(conn, uid, rows=urows, qmap=qmap)
            s = archive_pnl(conn, uid, d, holdings)
            if s:
                out[uid] = s
        except Exception as e:
            log.info("pnl archive failed for user %s: %s", uid, e)
    return out


def _archived_pnl_row(conn, user_id, d):
    row = conn.execute(
        "SELECT market_value, cost_value, today_pnl, total_pnl, detail_json, updated_at "
        "FROM review_pnl_daily WHERE user_id = ? AND date = ?",
        (user_id, _iso(d))).fetchone()
    if not row:
        return None, []
    try:
        detail = json.loads(row["detail_json"] or "[]")
    except Exception:
        detail = []
    return dict(row), (detail if isinstance(detail, list) else [])


def apply_archived_pnl(conn, user_id, d, holdings):
    """历史日期回看：用当日留档的逐只明细覆盖持仓的行情/盈亏字段。

    返回 (holdings, archived)。该日没有留档时原样返回、archived=False，
    前端据此提示「该日期无留档，持仓按最新行情显示」。留档里没有的持仓
    （当天之后才添加的）清空行情字段并标「当日无留档」，避免拿实时盈亏
    冒充历史某日。
    """
    row, detail = _archived_pnl_row(conn, user_id, d)
    if not row:
        return holdings, False
    by_id = {x.get("id"): x for x in detail
             if isinstance(x, dict) and x.get("id") is not None}
    by_code = {x.get("code"): x for x in detail
               if isinstance(x, dict) and x.get("code")}
    out = []
    for h in holdings:
        h = dict(h)
        a = by_id.get(h["id"]) or by_code.get(h["code"])
        if not a:
            h.update({
                "price": None, "prev_close": None, "change_pct": None,
                "market_value": None, "today_pnl": None, "total_pnl": None,
                "pnl_pct": None, "stop_hit": False, "target_hit": False,
                "stop_dist_pct": None, "state": "当日无留档", "state_cls": "flat",
                "watch": None, "archived": True,
            })
        else:
            price = a.get("price")
            stop, target = h.get("stop_loss"), h.get("take_profit")
            stop_hit = bool(price and stop and price <= stop)
            target_hit = bool(price and target and price >= target)
            stop_dist = round((price / stop - 1) * 100, 2) if (price and stop) else None
            state, cls = "未触发条件", "flat"
            if stop_hit:
                state, cls = "触发止损", "danger"
            elif target_hit:
                state, cls = "触发止盈", "ok"
            h.update({
                "price": price, "prev_close": a.get("prev_close"),
                "change_pct": a.get("change_pct"),
                "market_value": a.get("market_value"),
                "today_pnl": a.get("today_pnl"),
                "total_pnl": a.get("total_pnl"),
                "pnl_pct": a.get("pnl_pct"),
                "stop_hit": stop_hit, "target_hit": target_hit,
                "stop_dist_pct": stop_dist, "state": state, "state_cls": cls,
                "watch": None, "archived": True,
            })
        out.append(h)
    return out, True


def pnl_history(conn, user_id, days=30, end=None):
    """每日盈亏统计：按日倒序返回留档的市值 / 当日盈亏 / 累计盈亏。

    附带当日收益率（today_pnl_pct）、累计收益率（total_pnl_pct）与逐只明细
    （detail，用于前端按日展开）。
    """
    end = end or display_date()
    days = max(1, min(365, int(days or 30)))
    start = end - timedelta(days=days - 1)
    rows = conn.execute(
        "SELECT date, market_value, cost_value, today_pnl, total_pnl, "
        "detail_json, updated_at FROM review_pnl_daily "
        "WHERE user_id = ? AND date BETWEEN ? AND ? "
        "ORDER BY date DESC", (user_id, _iso(start), _iso(end))).fetchall()
    items = []
    for r in rows:
        it = dict(r)
        detail_raw = it.pop("detail_json", None)
        mv, cv = it.get("market_value"), it.get("cost_value")
        tp, tot = it.get("today_pnl"), it.get("total_pnl")
        it["today_pnl_pct"] = (round(tp / (mv - tp) * 100, 2)
                               if (tp is not None and mv is not None and (mv - tp) > 0)
                               else None)
        it["total_pnl_pct"] = (round(tot / cv * 100, 2)
                               if (tot is not None and cv) else None)
        try:
            detail = json.loads(detail_raw or "[]")
        except Exception:
            detail = []
        it["detail"] = detail if isinstance(detail, list) else []
        it["updated_at"] = iso_beijing(it.get("updated_at"))
        items.append(it)
    return {"start": _iso(start), "end": _iso(end), "days": days,
            "count": len(items), "items": items}


# ---------------------------------------------------------------- plan

_PLAN_FIELDS = ("summary", "watch_items", "if_then")
_NOTE_STEPS = ("market", "mainline", "sentiment", "holding")


def default_plan():
    return {"summary": "", "watch_items": "", "if_then": "",
            "notes": {k: "" for k in _NOTE_STEPS}}


def load_plan(conn, user_id, d):
    row = conn.execute(
        "SELECT summary, watch_items, if_then, notes_json FROM review_plans "
        "WHERE user_id = ? AND date = ?", (user_id, _iso(d))).fetchone()
    plan = default_plan()
    if row:
        plan["summary"] = row["summary"] or ""
        plan["watch_items"] = row["watch_items"] or ""
        plan["if_then"] = row["if_then"] or ""
        try:
            notes = json.loads(row["notes_json"] or "{}")
            for k in _NOTE_STEPS:
                plan["notes"][k] = str(notes.get(k) or "")
        except Exception:
            pass
    return plan


def save_plan(conn, user_id, d, body):
    cur = load_plan(conn, user_id, d)
    for k in _PLAN_FIELDS:
        if k in body and body[k] is not None:
            cur[k] = str(body[k])[:20000]
    if isinstance(body.get("notes"), dict):
        for k in _NOTE_STEPS:
            if k in body["notes"] and body["notes"][k] is not None:
                cur["notes"][k] = str(body["notes"][k])[:5000]
    conn.execute(
        "INSERT INTO review_plans (user_id, date, summary, watch_items, if_then, "
        "notes_json, updated_at) VALUES (?,?,?,?,?,?,datetime('now')) "
        "ON CONFLICT(user_id, date) DO UPDATE SET summary=excluded.summary, "
        "watch_items=excluded.watch_items, if_then=excluded.if_then, "
        "notes_json=excluded.notes_json, updated_at=excluded.updated_at",
        (user_id, _iso(d), cur["summary"], cur["watch_items"], cur["if_then"],
         json.dumps(cur["notes"], ensure_ascii=False)))
    conn.commit()
    return cur


# ---------------------------------------------------------------- suggestions

def build_suggestions(auto, holdings, conn, user_id):
    """第 5 步候选观察变量：持仓止损位、自选破位/信号、主线持续性、情绪档位。"""
    out = []
    for h in holdings:
        if h["stop_hit"]:
            out.append(f"{h['name']}（{h['code']}）已触发止损：收盘价 {h['price']} ≤ 止损 {h['stop_loss']}，复核买入逻辑是否失效")
        elif h["stop_dist_pct"] is not None and h["stop_dist_pct"] <= 3:
            out.append(f"{h['name']}（{h['code']}）距止损位仅 {h['stop_dist_pct']:+.2f}%（止损 {h['stop_loss']}，现价 {h['price']}）")
        elif h["target_hit"]:
            out.append(f"{h['name']}（{h['code']}）已到止盈位 {h['take_profit']}，现价 {h['price']}")
    for r in conn.execute(
            "SELECT i.code, i.name, i.ma250, i.last_price, s.status, s.sell_signal, "
            "s.buy_signal FROM instruments i LEFT JOIN instrument_status s "
            "ON s.instrument_id = i.id WHERE i.user_id = ? AND i.enabled = 1 "
            "AND s.status IS NOT NULL AND s.status != 'above' ORDER BY i.id",
            (user_id,)):
        label = {"pending": "年线下方·待确认", "effective": "有效破位"}.get(
            r["status"], f"破位第 {r['status'][3:]} 天" if str(r["status"]).startswith("day") else r["status"])
        out.append(f"自选 {r['name']}（{r['code']}）{label}：年线 {r['ma250']}，观察能否收盘站回")
    step1 = auto.get("step1") or {}
    g = step1.get("grade") or {}
    if g.get("label"):
        out.append(f"大盘档位「{g['label']}」：次日看指数能否站稳 / 上涨家数占比是否回升")
    step3 = auto.get("step3") or {}
    t = step3.get("temperature") or {}
    if t.get("score") is not None:
        out.append(f"情绪温度 {t['score']}（{t['label']}）：观察涨停家数、连板高度与炸板率变化")
    for c in ((auto.get("step2") or {}).get("candidates") or [])[:2]:
        out.append(f"主线候选「{c['name']}」（{c['kind']} {c['chg']:+.2f}%）：次日是否继续放量走强、梯队是否晋级")
    return out[:12]


# ---------------------------------------------------------------- assemble

def build_review(conn, user_id, d=None, force=False):
    now = cn_now()
    today = display_date(now)
    d = d or today
    auto, cached = get_auto(conn, d, force)
    holdings = evaluate_holdings(conn, user_id)
    plan = load_plan(conn, user_id, d)
    historical = d < today
    archived = None
    if historical:
        # 历史日期：持仓按当日留档回放（没有留档才退回实时行情并提示）
        holdings, archived = apply_archived_pnl(conn, user_id, d, holdings)
    # 当天（或休市日回看上一交易日盘后）打开/刷新复盘即留档当日盈亏；交易日
    # 15:05 前 review_date 仍指向上一交易日、而行情是当日的，不能把当日盘中
    # 盈亏写到上一交易日
    if (holdings and not historical and d == review_date(now)):
        try:
            archive_pnl(conn, user_id, d, holdings, min_interval=60)
        except Exception as e:
            log.info("pnl archive on review failed: %s", e)
    return {
        "date": _iso(d),
        "today": _iso(today),
        "asof": auto.get("asof"),
        "cached": cached,
        "notes": auto.get("notes") or [],
        "step1": auto.get("step1") or {"title": "看大盘", "indices": [],
                                       "us_indices": [], "turnover": None,
                                       "breadth": None, "pools": None,
                                       "grade": {"label": "数据不足", "cls": "flat",
                                                 "score": 0, "reasons": []}},
        "step2": auto.get("step2") or {"title": "找主线", "industries": [],
                                       "concepts": [], "losers": [],
                                       "candidates": [],
                                       "conclusion": "板块数据暂不可用"},
        "step3": auto.get("step3") or {"title": "辨情绪", "temperature":
                                       {"score": None, "label": "数据不足",
                                        "cls": "flat", "reasons": []},
                                       "zt": None, "dt": None, "zb": None,
                                       "zb_rate": None, "height": None,
                                       "ladder": [], "high": [], "zt_top": [],
                                       "dt_top": [], "prev_zt": None},
        "step4": {"title": "查持仓", "holdings": holdings,
                  "summary": holdings_summary(holdings),
                  "archived": archived,
                  "defaults": holding_defaults(conn, user_id),
                  "pnl_history": pnl_history(conn, user_id, 14, d)},
        "step5": {"title": "写计划", "plan": plan,
                  "suggestions": build_suggestions(auto, holdings, conn, user_id)},
    }


def list_history(conn, user_id, limit=30):
    rows = conn.execute(
        "SELECT s.date, s.payload_json, s.created_at, "
        "p.updated_at AS plan_updated FROM review_snapshots s "
        "LEFT JOIN review_plans p ON p.date = s.date AND p.user_id = ? "
        "ORDER BY s.date DESC LIMIT ?", (user_id, limit)).fetchall()
    out = []
    for r in rows:
        g = t = None
        try:
            p = json.loads(r["payload_json"])
            g = ((p.get("step1") or {}).get("grade") or {}).get("label")
            t = ((p.get("step3") or {}).get("temperature") or {})
        except Exception:
            pass
        out.append({
            "date": r["date"], "created_at": iso_beijing(r["created_at"]),
            "market_grade": g,
            "sentiment_score": (t or {}).get("score"),
            "sentiment_label": (t or {}).get("label"),
            "has_plan": bool(r["plan_updated"]),
        })
    return out


# ---------------------------------------------------------------- mainline history

def mainline_history(conn, days=30, end=None):
    """历史主线统计：统计近 days 天内每个题材（板块）作为主线候选上榜的日期。

    上榜 = 当日复盘快照 step2.candidates 命中（涨幅/资金/广度三条件，或新浪兜底涨幅口径）。
    连续天数按「相邻快照交易日 + 自然日间隔 ≤4 天」计算，避免漏档日期被误算成连续。
    """
    end = end or display_date()
    days = max(1, min(365, int(days or 30)))
    start = end - timedelta(days=days - 1)
    rows = conn.execute(
        "SELECT date, payload_json FROM review_snapshots "
        "WHERE date BETWEEN ? AND ? ORDER BY date DESC",
        (_iso(start), _iso(end))).fetchall()
    parsed = []
    for r in rows:
        try:
            p = json.loads(r["payload_json"])
        except Exception:
            continue
        s2 = p.get("step2") or {}
        cands = s2.get("candidates") or []
        # 有效快照日：有候选，或有板块数据（当日无主线）；全空视为降级快照不参与统计
        if cands or s2.get("industries") or s2.get("concepts"):
            parsed.append((r["date"], cands))
    all_dates = sorted(d for d, _ in parsed)          # 升序
    idx = {d: i for i, d in enumerate(all_dates)}
    by_code = {}
    by_date = []
    for d, cands in parsed:
        by_date.append({
            "date": d,
            "candidates": [{"code": c.get("code"), "name": c.get("name"),
                            "kind": c.get("kind"), "chg": _f(c.get("chg"))}
                           for c in cands],
        })
    for d, cands in parsed:
        for c in cands:
            code = str(c.get("code") or "").strip()
            if not code:
                continue
            e = by_code.setdefault(code, {
                "code": code, "name": c.get("name") or code,
                "kind": c.get("kind") or "", "dates": [], "chgs": [],
                "funds": [], "tags": {}})
            e["name"] = c.get("name") or e["name"]
            e["kind"] = c.get("kind") or e["kind"]
            e["dates"].append(d)
            chg = _f(c.get("chg"))
            if chg is not None:
                e["chgs"].append(chg)
            fund = _f(c.get("fund"))
            if fund is not None:
                e["funds"].append(fund)
            for t in c.get("tags") or []:
                if str(t).startswith("连续"):
                    continue
                e["tags"][t] = e["tags"].get(t, 0) + 1
    items = []
    for e in by_code.values():
        ds = sorted(set(e["dates"]))                 # 升序
        # 最长连续 & 当前连续（按快照序列相邻 + 间隔 ≤4 天）
        max_streak = cur = 1
        prev = ds[0]
        for d in ds[1:]:
            i_prev, i_cur = idx.get(prev), idx.get(d)
            gap = (date.fromisoformat(d) - date.fromisoformat(prev)).days
            if i_prev is not None and i_cur == i_prev + 1 and gap <= 4:
                cur += 1
            else:
                cur = 1
            max_streak = max(max_streak, cur)
            prev = d
        cur_streak = cur if ds and ds[-1] == all_dates[-1] else 0
        chgs = e["chgs"]
        top_tags = sorted(e["tags"].items(), key=lambda kv: (-kv[1], kv[0]))[:2]
        items.append({
            "code": e["code"], "name": e["name"], "kind": e["kind"],
            "days": len(ds), "dates": list(reversed(ds)),
            "last_date": ds[-1], "first_date": ds[0],
            "max_streak": max_streak, "cur_streak": cur_streak,
            "avg_chg": round(sum(chgs) / len(chgs), 2) if chgs else None,
            "max_chg": round(max(chgs), 2) if chgs else None,
            "total_fund": round(sum(e["funds"]), 0) if e["funds"] else None,
            "has_fund": bool(e["funds"]),
            "top_tags": [t for t, _ in top_tags],
        })
    items.sort(key=lambda x: (x["days"], x["last_date"],
                              x["avg_chg"] if x["avg_chg"] is not None else -999),
               reverse=True)
    return {
        "start": _iso(start), "end": _iso(end), "days": days,
        "snapshot_days": len(all_dates),
        "dates": list(reversed(all_dates)),
        "items": items,
        "by_date": by_date,
    }
