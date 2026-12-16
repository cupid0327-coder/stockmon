#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""STOCKMON 数据源连通性自检（纯标准库，无第三方依赖）。

在部署服务器上运行，逐项实测所有上游行情接口，并（若项目代码在旁）
走一遍项目自身的基线 / 报价 / 分时调用链，最后给出能力矩阵。

用法：
    cd ~/stockmon && python3 scripts/check_sources.py
    python3 scripts/check_sources.py --repeat 3          # 每项连测 3 轮看稳定性
    python3 scripts/check_sources.py --app-url http://127.0.0.1:8100
    python3 scripts/check_sources.py --json              # 机器可读 JSON

退出码：0 = 所有能力项通过；1 = 有数据源/能力缺失（详见末尾汇总）。
"""
import argparse
import http.cookiejar
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
TIMEOUT = 8.0
_USE_CURL = True   # 与项目 _fetch 一致：urllib 失败回退系统 curl
_XQ_OPENER = None


# ---------------------------------------------------------------- HTTP 基础
def _fetch(url, headers=None, timeout=None):
    timeout = timeout or TIMEOUT
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    last_err = None
    try:
        req = urllib.request.Request(url, headers=h)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except Exception as e:
        last_err = e
    if _USE_CURL:
        cmd = ["curl", "-s", "-m", str(int(max(5, timeout))), "--compressed", "-L"]
        for k, v in h.items():
            cmd += ["-H", f"{k}: {v}"]
        cmd.append(url)
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=timeout + 5)
            if r.returncode == 0 and r.stdout:
                return r.stdout
        except Exception:
            pass
    raise RuntimeError(f"{type(last_err).__name__}: {str(last_err)[:110]}")


def _xueqiu_opener():
    """雪球需要先访问首页拿 cookie，否则 kline/quote 返回 400。"""
    global _XQ_OPENER
    if _XQ_OPENER is None:
        jar = http.cookiejar.CookieJar()
        _XQ_OPENER = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(jar))
        _XQ_OPENER.open(urllib.request.Request(
            "https://xueqiu.com/about", headers={"User-Agent": UA}),
            timeout=TIMEOUT)
    return _XQ_OPENER


def _xq_get(url):
    return _xueqiu_opener().open(
        urllib.request.Request(url, headers={"User-Agent": UA}),
        timeout=TIMEOUT).read().decode("utf-8", "replace")


# ---------------------------------------------------------------- 原始接口探针
def p_sina_cn():
    raw = _fetch("https://hq.sinajs.cn/list=sh600000",
                 {"Referer": "https://finance.sina.com.cn/"})
    text = raw.decode("gbk", "replace")
    m = re.search(r'hq_str_sh600000="([^"]*)"', text)
    if not m:
        raise RuntimeError("响应无 sh600000")
    f = m.group(1).split(",")
    if len(f) < 32:
        raise RuntimeError(f"字段不足({len(f)})")
    price = float(f[3])
    if price <= 0:
        raise RuntimeError("价格为 0")
    return f"600000={price:.2f} 时间={f[31]}"


def p_sina_us():
    raw = _fetch("https://hq.sinajs.cn/list=gb_nvda,gb_$sox",
                 {"Referer": "https://finance.sina.com.cn/"})
    text = raw.decode("gbk", "replace")
    got = {}
    for m in re.finditer(r'hq_str_gb_([a-z0-9$]+)="([^"]*)"', text):
        f = m.group(2).split(",")
        if len(f) > 2:
            got[m.group(1).upper()] = f[1]
    missing = {"NVDA", "$SOX"} - set(got)
    if missing:
        raise RuntimeError(f"缺少 {sorted(missing)}")
    return f"NVDA={got['NVDA']} SOX={got['$SOX']}"


def _em_kline(secid, label):
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?secid="
           + urllib.parse.quote(secid)
           + "&klt=101&fqt=1&lmt=5&end=20500101"
             "&fields1=f1,f2,f3&fields2=f51,f52,f53,f54,f55,f56,f57")
    raw = _fetch(url, {"Referer": "https://quote.eastmoney.com/"})
    klines = (json.loads(raw).get("data") or {}).get("klines") or []
    if len(klines) < 3:
        raise RuntimeError(f"日K仅 {len(klines)} 根")
    return f"{label} 最近 {klines[-1].split(',')[0]} 收 {klines[-1].split(',')[2]}"


def p_em_kline_cn():
    return _em_kline("1.600000", "600000")


def p_em_kline_us():
    return _em_kline("105.NVDA", "NVDA")


def p_em_kline_smh():
    return _em_kline("105.SMH", "SMH")


def p_em_ulist():
    url = ("https://push2delay.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2"
           "&fields=f13,f12,f10,f8,f115,f9,f20,f21,f23&secids="
           + urllib.parse.quote("1.600000,105.NVDA"))
    raw = _fetch(url, {"Referer": "https://quote.eastmoney.com/"})
    diff = (json.loads(raw).get("data") or {}).get("diff") or []
    if isinstance(diff, dict):
        diff = list(diff.values())
    if not diff:
        raise RuntimeError("diff 为空")
    item = diff[0]
    return f"{item.get('f12')} 量比={item.get('f10')} PE={item.get('f115') or item.get('f9')} PB={item.get('f23')}"


def _em_trends(secid, label):
    url = ("https://push2his.eastmoney.com/api/qt/stock/trends2/get?secid="
           + urllib.parse.quote(secid)
           + "&iscr=0&ndays=1&fields1=f1,f2,f3,f4,f5,f7,f8&fields2=f51,f53")
    raw = _fetch(url, {"Referer": "https://quote.eastmoney.com/"})
    d = json.loads(raw).get("data") or {}
    pts = d.get("trends") or []
    if not pts:
        raise RuntimeError("分时点数为 0")
    return f"{label} {len(pts)} 点 昨收={d.get('preClose')}"


def p_em_trends_cn():
    return _em_trends("1.600000", "600000")


def p_em_trends_us():
    return _em_trends("105.NVDA", "NVDA")


def _tencent_kline(symbol, label):
    url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param="
           + urllib.parse.quote(symbol) + ",day,,,320,qfq")
    raw = _fetch(url)
    node = (json.loads(raw).get("data") or {}).get(symbol) or {}
    day = node.get("day") or node.get("qfqday") or []
    if len(day) < 30:
        raise RuntimeError(f"日K仅 {len(day)} 根")
    return f"{label} {len(day)} 根 最近 {day[-1][0]} 收 {day[-1][2]}"


def p_tencent_kline_cn():
    return _tencent_kline("sh600000", "600000")


def p_tencent_kline_us():
    return _tencent_kline("usNVDA.OQ", "NVDA")


def p_tencent_kline_smh():
    return _tencent_kline("usSMH.OQ", "SMH")


def p_tencent_minute_cn():
    url = ("https://web.ifzq.gtimg.cn/appstock/app/minute/query?code="
           + urllib.parse.quote("sh600000"))
    raw = _fetch(url)
    node = (json.loads(raw).get("data") or {}).get("sh600000") or {}
    pts = (node.get("data") or {}).get("data") or []
    if not pts:
        raise RuntimeError("分时点数为 0")
    return f"600000 {len(pts)} 点 首={pts[0][:20]}"


def p_tencent_qt():
    """腾讯 qt 行情：A 股含量比(f49)/PE(f39)/PB(f46)/市值(f45)。
    注意：美股字段布局不同，f49 不是量比，这里只断言 A 股。"""
    raw = _fetch("https://qt.gtimg.cn/q=sh600000")
    text = raw.decode("gbk", "replace")
    m = re.search(r'v_sh600000="([^"]*)"', text)
    if not m:
        raise RuntimeError("无 sh600000 响应")
    f = m.group(1).split("~")
    if len(f) < 50:
        raise RuntimeError(f"字段不足({len(f)})")
    try:
        vr = float(f[49])
    except ValueError:
        raise RuntimeError(f"量比字段非数值: {f[49]!r}")
    return f"sh600000 现价={f[3]} 量比={vr} PE={f[39]} PB={f[46]} 市值={f[45]}亿"


def _xq_kline(symbol, label):
    begin = int(time.time() * 1000)
    url = ("https://stock.xueqiu.com/v5/stock/chart/kline.json?symbol="
           + urllib.parse.quote(symbol) + "&begin=" + str(begin)
           + "&period=day&type=before&count=-320")
    d = json.loads(_xq_get(url))
    items = (d.get("data") or {}).get("item") or []
    if len(items) < 30:
        raise RuntimeError(f"日K仅 {len(items)} 根")
    return f"{label} {len(items)} 根 最近收 {items[-1][2]}"


def p_xueqiu_kline_us():
    return _xq_kline("NVDA", "NVDA")


def p_xueqiu_kline_index():
    return _xq_kline(".DJI", "DJI")


def p_xueqiu_kline_sox():
    return _xq_kline(".SOX", "SOX")


def p_xueqiu_quote():
    out = []
    for sym in ("SH600000", "NVDA"):
        d = json.loads(_xq_get(
            "https://stock.xueqiu.com/v5/stock/quote.json?symbol="
            + sym + "&extend=detail"))
        q = (d.get("data") or {}).get("quote") or {}
        if q.get("current") is None:
            raise RuntimeError(f"{sym} 无报价")
        out.append(f"{sym} 现价={q.get('current')} 量比={q.get('volume_ratio')}")
    return "; ".join(out)


def p_xueqiu_minute():
    out = []
    for sym in ("SH600000", "NVDA", ".SOX"):
        d = json.loads(_xq_get(
            "https://stock.xueqiu.com/v5/stock/chart/minute.json?symbol="
            + urllib.parse.quote(sym) + "&period=1d"))
        data = d.get("data") or {}
        items = data.get("items") or []
        if not items:
            raise RuntimeError(f"{sym} 分时点数为 0")
        out.append(f"{sym} {len(items)} 点 昨收={data.get('last_close')}")
    return "; ".join(out)


def p_yahoo_sox():
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/%5ESOX"
           "?range=18mo&interval=1d")
    raw = _fetch(url, timeout=10)
    res = (json.loads(raw).get("chart") or {}).get("result") or []
    if not res:
        raise RuntimeError("chart.result 为空")
    n = len(res[0].get("timestamp") or [])
    if n < 250:
        raise RuntimeError(f"仅 {n} 根")
    return f"^SOX {n} 根"


def p_stooq():
    url = "https://stooq.com/q/d/l/?s=" + urllib.parse.quote("^dji") + "&i=d"
    raw = _fetch(url).decode("utf-8", "replace")
    if raw.lstrip().startswith("<"):
        raise RuntimeError("返回 HTML（被 JS 挑战拦截）")
    lines = [ln for ln in raw.strip().splitlines() if ln]
    if len(lines) < 30 or not lines[0].lower().startswith("date"):
        raise RuntimeError(f"格式异常/仅 {len(lines)} 行")
    return f"^dji {len(lines) - 1} 行"


PROBES = [
    ("sina_cn",            "新浪 A股报价",        p_sina_cn),
    ("sina_us",            "新浪 美股/指数报价",  p_sina_us),
    ("em_kline_cn",        "东财 日K A股",        p_em_kline_cn),
    ("em_kline_us",        "东财 日K 美股",       p_em_kline_us),
    ("em_kline_smh",       "东财 日K SMH",        p_em_kline_smh),
    ("em_ulist",           "东财 量比/基本面",    p_em_ulist),
    ("em_trends_cn",       "东财 分时 A股",       p_em_trends_cn),
    ("em_trends_us",       "东财 分时 美股",      p_em_trends_us),
    ("tencent_kline_cn",   "腾讯 日K A股",        p_tencent_kline_cn),
    ("tencent_kline_us",   "腾讯 日K 美股",       p_tencent_kline_us),
    ("tencent_kline_smh",  "腾讯 日K SMH",        p_tencent_kline_smh),
    ("tencent_minute_cn",  "腾讯 分时 A股",       p_tencent_minute_cn),
    ("tencent_qt",         "腾讯 qt 量比/基本面", p_tencent_qt),
    ("xueqiu_kline_us",    "雪球 日K 美股",       p_xueqiu_kline_us),
    ("xueqiu_kline_index", "雪球 日K 美股指数",   p_xueqiu_kline_index),
    ("xueqiu_kline_sox",   "雪球 日K SOX",        p_xueqiu_kline_sox),
    ("xueqiu_quote",       "雪球 报价/量比",      p_xueqiu_quote),
    ("xueqiu_minute",      "雪球 分时 A股/美股/SOX", p_xueqiu_minute),
    ("yahoo_sox",          "雅虎 ^SOX 日K",       p_yahoo_sox),
    ("stooq",              "stooq 美股指数日K",   p_stooq),
]

# 能力矩阵：每一项由若干可互相替代的数据源支撑（任一 OK 即能力可用）
CAPS = [
    ("实时报价 · A股",          ["sina_cn"]),
    ("实时报价 · 美股/指数",    ["sina_us"]),
    ("日K · A股/指数",          ["em_kline_cn", "tencent_kline_cn"]),
    ("日K · 美股个股",          ["em_kline_us", "tencent_kline_us", "xueqiu_kline_us"]),
    ("日K · 美股指数",          ["em_kline_us", "xueqiu_kline_index"]),
    ("日K · SOX",               ["yahoo_sox", "em_kline_smh", "tencent_kline_smh", "xueqiu_kline_sox"]),
    ("分时 · A股",              ["em_trends_cn", "tencent_minute_cn", "xueqiu_minute"]),
    ("分时 · 美股/SOX",         ["em_trends_us", "xueqiu_minute"]),
    ("量比/基本面",             ["em_ulist", "tencent_qt", "xueqiu_quote"]),
]


# ---------------------------------------------------------------- 项目链路端到端
def _find_project_root(explicit=None):
    """定位包含 webapp/ 的项目根：显式参数 → 当前目录 → 脚本所在目录及其上级
    → 常见部署路径（~/stockmon、/home/ubuntu/stockmon 等）。"""
    cands = []
    if explicit:
        cands.append(explicit)
    cands.append(os.getcwd())
    here = os.path.dirname(os.path.abspath(__file__))
    cands += [here, os.path.dirname(here), os.path.join(os.path.expanduser("~"), "stockmon"),
              "/home/ubuntu/stockmon", "/opt/stockmon"]
    for c in cands:
        if c and os.path.isdir(os.path.join(c, "webapp")):
            return os.path.abspath(c)
    return None


def _e2e_checks(root):
    """用项目自身模块跑一遍基线 / 报价 / 分时 / 检测器，返回 [(名称, ok, 详情)]。"""
    if not root:
        return None
    tmp = tempfile.mkdtemp(prefix="stockmon_probe_")
    os.environ["STOCKMON_DATA_DIR"] = tmp
    if root not in sys.path:
        sys.path.insert(0, root)
    out = []
    try:
        from webapp import baseline_gen as bg, quotes as q
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        return [("导入 webapp 模块", False, f"{type(e).__name__}: {e}")]

    def run(name, fn):
        t0 = time.time()
        try:
            ok, detail = fn()
            out.append((name, ok, f"{detail} ({time.time() - t0:.1f}s)"))
        except Exception as e:
            out.append((name, False, f"{type(e).__name__}: {str(e)[:110]} ({time.time() - t0:.1f}s)"))

    def baseline(market, code):
        def fn():
            ident = bg.build_instrument(market, code)
            return True, (f"MA250={ident['ma250']} 收盘={ident['last_price']} "
                          f"周线={ident['weekly_macd']} bars={ident['bars']}")
        return fn

    run("基线 · 600000 (A股)", baseline("cn_stock", "600000"))
    run("基线 · NVDA (美股个股)", baseline("us_stock", "NVDA"))
    run("基线 · DJI (美股指数)", baseline("us_index", "DJI"))
    run("基线 · SOX (费半/代理)", baseline("us_index", "SOX"))

    def _intraday(secid, sina_code, proxy=None):
        def fn():
            d = bg.intraday_series(secid, sina_code, proxy)
            pts = d.get("points") or []
            if not pts:
                return False, f"0 点 source={d.get('source')}"
            return True, f"{len(pts)} 点 source={d.get('source')} 日期={d.get('date')}"
        return fn

    run("分时 · 600000", _intraday("1.600000", "sh600000"))
    run("分时 · NVDA", _intraday("105.NVDA", "gb_nvda"))
    run("分时 · SOX", _intraday("YAHOO:^SOX", "gb_$sox", "105.SMH"))

    def quotes_fn():
        rows = [
            {"market": "cn_stock", "code": "600000", "sina_code": "sh600000", "secid": "1.600000"},
            {"market": "us_stock", "code": "NVDA", "sina_code": "gb_nvda", "secid": "105.NVDA"},
            {"market": "us_index", "code": "SOX", "sina_code": "gb_$sox", "secid": "YAHOO:^SOX"},
        ]
        qs, partial = q.fetch_quotes(rows)
        got = {k: v for k, v in qs.items() if v.get("price") is not None}
        vr = {k: v.get("volume_ratio") for k, v in qs.items()}
        missing_vr = [k for k, v in vr.items() if v is None and k != "gb_$sox"]
        ok = len(got) == 3 and not partial and not missing_vr
        detail = (f"报价 {len(got)}/3 partial={partial} 量比={vr}"
                  + (" [量比缺失]" if missing_vr else ""))
        return ok, detail

    run("报价 · 新浪+东财量比", quotes_fn)

    # ---- 检测器（a_share_breakdown.py）关键取数路径 ----
    det = None
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "a_share_breakdown_probe", os.path.join(root, "a_share_breakdown.py"))
        det = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(det)
    except Exception as e:
        out.append(("导入检测器模块", False, f"{type(e).__name__}: {str(e)[:100]}"))
    if det is not None:
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        try:
            from zoneinfo import ZoneInfo as _ZI
            now_cn = _dt.now(_ZI("Asia/Shanghai"))
            now_et = _dt.now(_ZI("America/New_York"))
        except Exception:
            now_cn = _dt.now(_tz(_td(hours=8)))
            now_et = _dt.now(_tz(_td(hours=-5)))

        def det_cn_klines():
            kl = det.fetch_daily_klines("1.600000", now_cn)
            return len(kl) >= 60, f"{len(kl)} 根（止赢/加仓/短线日K）"

        def det_idx_vr():
            v = det.fetch_index_vr("1.000001", now_cn)
            return v is not None, (f"上证量比={round(v, 2)}" if v is not None else "返回 None")

        def det_us_klines():
            kl = det.fetch_us_klines("105.NVDA", now_et.date())
            return len(kl) >= 30, f"{len(kl)} 根（美股量比/短线日K）"

        run("检测器 · A股日K 600000", det_cn_klines)
        run("检测器 · 指数量比 上证", det_idx_vr)
        run("检测器 · 美股日K NVDA", det_us_klines)

    shutil.rmtree(tmp, ignore_errors=True)
    return out


def _check_app(app_url):
    try:
        req = urllib.request.Request(app_url.rstrip("/") + "/",
                                     headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status == 200, f"HTTP {r.status}"
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:90]}"


# ---------------------------------------------------------------- 输出
def _tag(status):
    return {"OK": "[ OK ]", "FLAKY": "[FLKY]", "FAIL": "[FAIL]"}.get(status, status)


def _dw(s):
    """终端显示宽度：CJK 字符按 2 列算。"""
    return sum(2 if ord(ch) > 0x2E7F else 1 for ch in s)


def _pad(s, width):
    return s + " " * max(0, width - _dw(s))


def main():
    ap = argparse.ArgumentParser(description="STOCKMON 数据源连通性自检")
    ap.add_argument("--timeout", type=float, default=8.0, help="单次请求超时秒数")
    ap.add_argument("--repeat", type=int, default=1, help="每项连测轮数（看稳定性）")
    ap.add_argument("--app-url", default="http://127.0.0.1:8100",
                    help="已部署服务地址；传空串跳过服务存活检查")
    ap.add_argument("--no-e2e", action="store_true", help="跳过项目链路端到端检查")
    ap.add_argument("--root", default=None, help="项目根目录（含 webapp/），默认自动探测")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()

    global TIMEOUT
    TIMEOUT = args.timeout
    repeat = max(1, args.repeat)

    results = {}
    for key, label, fn in PROBES:
        passes, err, ms_total = 0, "", 0.0
        for _ in range(repeat):
            t0 = time.time()
            try:
                detail = fn()
                passes += 1
            except Exception as e:
                detail = ""
                err = f"{type(e).__name__}: {str(e)[:120]}"
            ms_total += (time.time() - t0) * 1000
        status = "OK" if passes == repeat else ("FLAKY" if passes else "FAIL")
        results[key] = {
            "label": label, "status": status, "passes": passes, "runs": repeat,
            "ms": int(ms_total / repeat),
            "detail": detail if passes == repeat else (err or detail),
        }

    caps = []
    for name, keys in CAPS:
        usable = [k for k in keys if results[k]["passes"] > 0]
        flaky = [k for k in usable if results[k]["status"] == "FLAKY"]
        caps.append({
            "name": name, "ok": bool(usable), "via": usable,
            "detail": ("经 " + "/".join(usable) + (" (不稳定)" if flaky else "")) if usable
                      else "全部不可用：" + ", ".join(keys),
        })

    root = None if args.no_e2e else _find_project_root(args.root)
    e2e = None if args.no_e2e else _e2e_checks(root)
    app_ok, app_detail = (None, "跳过")
    if args.app_url:
        app_ok, app_detail = _check_app(args.app_url)

    all_ok = all(c["ok"] for c in caps) and (e2e is None or all(ok for _, ok, _ in e2e)) \
        and app_ok is not False

    if args.json:
        print(json.dumps({"sources": results, "capabilities": caps,
                          "e2e": e2e, "app": {"ok": app_ok, "detail": app_detail},
                          "all_ok": all_ok}, ensure_ascii=False, indent=2))
        return 0 if all_ok else 1

    print("=" * 78)
    print(f"STOCKMON 数据源自检  {time.strftime('%Y-%m-%d %H:%M:%S %z')}  "
          f"轮数={repeat} 超时={TIMEOUT:.0f}s")
    print("=" * 78)
    print("\n[1] 上游接口原始探测")
    print("-" * 78)
    for key, r in results.items():
        line = (f"{_tag(r['status'])} {_pad(r['label'], 24)} {r['ms']:>5d}ms  "
                f"{r['detail']}")
        print(line[:160])

    print("\n[2] 能力矩阵（由可互相替代的数据源聚合）")
    print("-" * 78)
    for c in caps:
        print(f"{'[ OK ]' if c['ok'] else '[FAIL]'} {_pad(c['name'], 26)} {c['detail']}")

    if e2e is not None:
        print("\n[3] 项目链路端到端（webapp 实际代码）")
        print("-" * 78)
        for name, ok, detail in e2e:
            print(f"{'[ OK ]' if ok else '[FAIL]'} {_pad(name, 26)} {detail}"[:160])
    elif not args.no_e2e:
        print("\n[3] 未找到含 webapp/ 的项目目录（可用 --root 指定），跳过端到端检查")

    if app_ok is not None:
        print("\n[4] 服务存活")
        print("-" * 78)
        print(f"{'[ OK ]' if app_ok else '[FAIL]'} {args.app_url}  {app_detail}")

    print("\n" + "=" * 78)
    bad_caps = [c["name"] for c in caps if not c["ok"]]
    if not bad_caps and (e2e is None or all(ok for _, ok, _ in e2e)) and app_ok is not False:
        print("结论：全部能力项通过。")
    else:
        print("结论：存在缺失能力项 -> " + ("、".join(bad_caps) if bad_caps else "见上表 FAIL 行"))
        if results["em_ulist"]["passes"] == 0:
            if results["tencent_qt"]["passes"] == 0 or results["xueqiu_quote"]["passes"] == 0:
                print("  · 东财量比不可用且备用源也不完整：量比可能缺失（破位停留在待确认、止赢不触发）。")
            else:
                print("  · 东财量比不可用：已由腾讯 qt / 雪球 quote 兜底（无需处理，仅提示）。")
        if results["em_trends_us"]["passes"] == 0 and results["xueqiu_minute"]["passes"] == 0:
            print("  · 美股/SOX 分时：东财 trends2 与雪球分时都不可用，详情页美股分时图会缺失。")
    print("=" * 78)
    return 0 if all_ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
