"""Scheduler thread: generate baselines from DB, run the detector
subprocess in every active trading window, ingest wake payloads into
SQLite. No LLM anywhere — the detector's own discipline (dedup, dual-source
checks, freshness) is preserved; this module only persists and attributes.
"""
import importlib.util
import json
import logging
import os
import subprocess
import sys
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

from . import baseline_gen, config, mailer

log = logging.getLogger("stockmon.scheduler")

TZ = ZoneInfo(config.TZ_NAME)

MODULE_CACHE = {}


def _load_detector():
    """Import the detector module from its file path (for window_of)."""
    if "mod" not in MODULE_CACHE:
        path = str(config.DETECTOR_SCRIPT)
        spec = importlib.util.spec_from_file_location(
            "a_share_breakdown", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        MODULE_CACHE["mod"] = mod
    return MODULE_CACHE["mod"]


def _parse_hhmm(raw, default_mins):
    """解析 "HH:MM" → 当日分钟数；非法值回退默认。"""
    try:
        hh, mm = str(raw).strip().split(":")
        h, m = int(hh), int(mm)
        if 0 <= h < 24 and 0 <= m < 60:
            return h * 60 + m
    except Exception:
        pass
    return default_mins


def _refresh_window(kind="postclose"):
    """复盘自动刷新的时间窗 → (起始分钟数, 持续分钟数)。

    kind="postclose" 用 REVIEW_REFRESH_AT（默认 16:00 起 30 分钟），
    kind="midday" 用 REVIEW_MIDDAY_AT（默认 12:00 起同样时长）。
    环境变量写错不应让服务起不来：非法值一律回退默认。
    """
    if kind == "midday":
        start = _parse_hhmm(config.REVIEW_MIDDAY_AT, 12 * 60)
    else:
        start = _parse_hhmm(config.REVIEW_REFRESH_AT, 16 * 60)
    try:
        span = int(config.REVIEW_REFRESH_SPAN_MINS)
    except Exception:
        span = 30
    return start, max(1, span)


def status_label(side, day1, below_days):
    """Human-usable status token from the detector's state-machine fields."""
    if side == "above":
        return "above"
    if not day1:
        return "pending"
    return "effective" if (below_days or 0) >= 3 else f"day{below_days or 1}"


# 检测器输出行 / 事件里的市场标签 → 归属的 instruments.market 取值。
# ETF 走 A 股个股通道，检测器统一以 cn_stock 输出。
_DETECTOR_MARKETS = {"cn_stock": ("cn_stock", "cn_etf")}


class Scheduler:
    def __init__(self):
        self.stop_event = threading.Event()
        self._run_lock = threading.Lock()
        self._thread = None
        self._last_weekly = None  # date str of last Saturday baseline refresh
        self._last_review_archive = None  # date str of last full review snapshot
        self._last_etf_archive = None     # date str of last complete ETF flow archive
        self._last_review_refresh = None  # date str of last clean post-close refresh
        self._last_midday_refresh = None  # date str of last clean midday refresh
        self._last_pnl_archive = None     # date str of last holdings pnl archive

    # ---- midday review refresh (trading days ~12:00, Beijing) ----
    def _midday_refresh_due(self, now):
        """午间自动刷新窗口：仅 A 股交易日（周末与法定休市日不触发）。"""
        from . import review as review_mod
        if now.weekday() >= 5 or not review_mod.is_trading_day(now.date()):
            return False
        start, span = _refresh_window("midday")
        mins = now.hour * 60 + now.minute
        return start <= mins < start + span

    # ---- post-close review refresh (weekdays ~16:00, Beijing) ----
    def _postclose_refresh_due(self, now):
        """盘后复盘刷新窗口：A 股交易日 16:00 起（周末与休市日不触发）。"""
        from . import review as review_mod
        if now.weekday() >= 5 or not review_mod.is_trading_day(now.date()):
            return False
        start, span = _refresh_window("postclose")
        mins = now.hour * 60 + now.minute
        return start <= mins < start + span

    # ---- baseline refresh (Saturday morning, Beijing) ----
    def _weekly_refresh_due(self, now):
        return now.weekday() == 5 and 6 <= now.hour < 12

    def _weekly_refresh(self, conn, now):
        today = now.strftime("%Y-%m-%d")
        if self._last_weekly == today:
            return
        rows = conn.execute(
            "SELECT id, market, code, name FROM instruments WHERE enabled = 1").fetchall()
        ok = fail = 0
        for r in rows:
            try:
                b = baseline_gen.build_instrument(r["market"], r["code"])
                conn.execute(
                    "UPDATE instruments SET ma250=?, ma250_asof=?, last_price=?, "
                    "weekly_macd=? WHERE id=?",
                    (b["ma250"], b["ma250_asof"], b["last_price"],
                     b["weekly_macd"], r["id"]))
                # 名称只在添加那一刻从行情源抄来，之后不再更新。除权除息日前后各家给的
                # 都是交易所的当日标签（"XD贵州茅"），持仓同步时又抄了一份。趁这次解析
                # 把自选与同名持仓一起换成干净的证券简称（resolve 会过 clean_cn_name）
                if (r["market"] in ("cn_stock", "cn_etf") and b.get("name")
                        and baseline_gen.cn_exdiv_label(r["name"])
                        and not baseline_gen.cn_exdiv_label(b["name"])):
                    conn.execute("UPDATE instruments SET name=? WHERE id=?",
                                 (b["name"], r["id"]))
                    conn.execute(
                        "UPDATE review_holdings SET name=? WHERE market=? AND code=? "
                        "AND name=?", (b["name"], r["market"], r["code"], r["name"]))
                # 逐标的提交：每个都含网络请求，整批跑完再提交的话中途
                # 出错/重启会让已完成的部分全部回滚
                conn.commit()
                ok += 1
            except Exception as e:  # keep going; next week retries
                log.warning("weekly refresh %s failed: %s", r["code"], e)
                fail += 1
        self._last_weekly = today
        conn.execute(
            "INSERT INTO runs (ts, window, decision, reason) VALUES (?,?,?,?)",
            (now.isoformat(timespec="seconds"), "weekly",
             "info", f"每周基线重算：成功 {ok}，失败 {fail}"))
        conn.commit()

    # ---- one detection cycle ----
    def tick(self, force=False, now=None):
        """Run one cycle. force bypasses the window gate (for /api/run-once).
        Returns a small dict describing what happened."""
        now = now or datetime.now(TZ)
        today = now.strftime("%Y-%m-%d")
        # 每周基线重算必须先于窗口门判断：周六 06:00-12:00 北京落在所有
        # 交易窗口之外（window_of 返回 None），原先放在 _tick_locked 里的
        # 判断永远到不了。命中时只跑基线重算，不跑检测器。
        if not force and self._weekly_refresh_due(now) and self._last_weekly != today:
            with self._run_lock:
                return self._tick_weekly(now)
        # 午间刷新同理：12:00 落在午休（不在交易窗口内），必须先于窗口门判断
        if (not force and self._midday_refresh_due(now)
                and self._last_midday_refresh != today):
            with self._run_lock:
                return self._tick_midday(now)
        # 盘后复盘刷新同理：16:00 已不在任何交易窗口内，必须先于窗口门判断
        if (not force and self._postclose_refresh_due(now)
                and self._last_review_refresh != today):
            with self._run_lock:
                return self._tick_postclose(now)
        win = _load_detector().window_of(now)
        if win is None and not force:
            return {"status": "skipped", "reason": "outside trading windows",
                    "at": now.isoformat(timespec="seconds")}
        # A 股法定休市日多在周一至周五，window_of 只认周末，照样给出 intraday / close。
        # 当日没有行情（检测器自己也只会整轮静默），每 5 分钟拉一遍全量行情再起一个
        # 子进程是纯空转：按交易日历直接跳过。手动「立即检测」（force）与美股窗口不受影响
        from . import review as review_mod
        if (win in ("intraday", "close") and not force
                and not review_mod.is_trading_day(now.date())):
            return {"status": "skipped", "reason": "cn market closed (holiday)",
                    "at": now.isoformat(timespec="seconds")}

        with self._run_lock:
            result = self._tick_locked(now, win, force)
        # 邮件摘要放到锁外发送：SMTP 握手可能耗时数十秒，不能占着检测锁
        # 与库连接（emitted 含所有用户的明细，也不再回传给调用方）
        emitted = result.pop("emitted", None)
        if emitted:
            self._send_mail_digests(emitted)
        return result

    def _tick_weekly(self, now):
        """Saturday-morning baseline refresh only (no detector run)."""
        from . import db as dbm
        conn = dbm.connect()
        try:
            self._weekly_refresh(conn, now)
        except Exception as e:
            log.warning("weekly refresh crashed: %s", e)
            return {"status": "error", "reason": f"weekly refresh failed: {e}"}
        finally:
            conn.close()
        return {"status": "ok", "reason": "weekly baseline refresh",
                "at": now.isoformat(timespec="seconds")}

    def _tick_postclose(self, now):
        """A 股盘后（默认 16:00 起 30 分钟内）强制重采当日复盘与 ETF 资金快照。"""
        return self._tick_refresh(now, "postclose")

    def _tick_midday(self, now):
        """A 股午间（默认 12:00 起 30 分钟内）重采一次当日盘中数据。"""
        return self._tick_refresh(now, "midday")

    def _tick_refresh(self, now, kind="postclose"):
        """强制重采当日复盘快照与 ETF 资金数据（盘后 16:00 / 午间 12:00 共用）。

        盘后档：收盘窗口（15:00–15:35）采到的快照里，ETF 份额、板块资金等数据
        尚未结算完成；16 点再刷一遍并覆盖当日快照，让历史主线统计 / ETF 历史
        统计用上最终数据。午间档：午休时重采上午盘中口径的数据，方便午后查看。
        当日无 ETF 行情（法定节假日）时不写复盘快照，避免把上一交易日的数据记到
        今天；有降级提示不算完成，下一轮窗口继续重试。
        """
        from . import db as dbm, etf_flow, review as review_mod
        label = "午间自动刷新" if kind == "midday" else "盘后复盘自动刷新"
        attr = "_last_midday_refresh" if kind == "midday" else "_last_review_refresh"
        d = now.date()
        ds = d.isoformat()
        ts = now.isoformat(timespec="seconds")
        conn = dbm.connect()
        try:
            notes = []
            try:
                flow = etf_flow.get_flow(conn, d, force=True)
            except Exception as e:
                log.warning("%s etf refresh failed: %s", kind, e)
                flow = {}
                notes.append(f"ETF 资金刷新失败：{e}")
            has_rows = conn.execute(
                "SELECT 1 FROM etf_flow_daily WHERE date = ? LIMIT 1",
                (ds,)).fetchone()
            if not has_rows:
                # 非交易日或数据源完全不可用：不写复盘快照，留给下一轮窗口重试
                return {"status": "skipped", "reason": "no session today", "at": ts}
            notes += list(flow.get("notes") or [])
            try:
                auto, _ = review_mod.get_auto(conn, d, force=True)
                notes += list(auto.get("notes") or [])
            except Exception as e:
                log.warning("%s review refresh failed: %s", kind, e)
                notes.append(f"复盘数据刷新失败：{e}")
            # 持仓每日盈亏：按最新价再留档一次（午间为盘中口径，盘后为最终价）
            try:
                review_mod.archive_all_pnl(conn, d)
            except Exception as e:
                log.warning("%s pnl archive failed: %s", kind, e)
                notes.append(f"持仓盈亏留档失败：{e}")
            if notes:
                log.info("%s refresh degraded for %s: %s", kind, ds, notes[:3])
            else:
                setattr(self, attr, ds)
                conn.execute(
                    "INSERT INTO runs (ts, window, decision, reason) VALUES (?,?,?,?)",
                    (ts, kind, "info",
                     f"{label}：已重采当日复盘与 ETF 资金快照"))
                conn.commit()
            return {"status": "ok", "reason": f"{kind} review refresh",
                    "degraded": bool(notes), "notes": notes[:3], "at": ts}
        finally:
            conn.close()

    def _tick_locked(self, now, win, force):
        from . import db as dbm
        conn = dbm.connect()
        try:
            if self._weekly_refresh_due(now):
                try:
                    self._weekly_refresh(conn, now)
                except Exception as e:
                    log.warning("weekly refresh crashed: %s", e)

            counts = baseline_gen.generate_baseline_files(
                conn, asof=now.strftime("%Y-%m-%d"))
            conn.commit()

            env = dict(os.environ)
            env["BREAKDOWN_BASELINE_DIR"] = str(config.BASELINE_DIR)
            env["BREAKDOWN_STATE_PATH"] = str(config.DETECTOR_STATE_PATH)
            env.setdefault("PYTHONIOENCODING", "utf-8")
            try:
                proc = subprocess.run(
                    [sys.executable, "-X", "utf8", str(config.DETECTOR_SCRIPT),
                     "--state", str(config.DETECTOR_STATE_PATH)],
                    env=env, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=240,
                    cwd=str(config.BASE_DIR))
            except subprocess.TimeoutExpired:
                conn.execute(
                    "INSERT INTO runs (ts, window, decision, reason) VALUES (?,?,?,?)",
                    (now.isoformat(timespec="seconds"), win or "manual",
                     "error", "detector timed out after 240s"))
                conn.commit()
                return {"status": "error", "reason": "detector timeout"}

            data = self._parse_stdout(proc.stdout)
            ts = now.isoformat(timespec="seconds")
            if data is None:
                tail = (proc.stderr or "").strip().splitlines()[-3:]
                reason = " / ".join(tail) or f"no parseable stdout (rc={proc.returncode})"
                conn.execute(
                    "INSERT INTO runs (ts, window, decision, reason) VALUES (?,?,?,?)",
                    (ts, win or "manual", "error", reason[:500]))
                conn.commit()
                return {"status": "error", "reason": reason[:200]}

            conn.execute(
                "INSERT INTO runs (ts, window, decision, reason, source, payload_json) "
                "VALUES (?,?,?,?,?,?)",
                (ts, win or "manual", data.get("decision", "unknown"),
                 data.get("reason", ""), data.get("payload", {}).get("source", ""),
                 json.dumps(data.get("payload", {}), ensure_ascii=False)))
            run_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.commit()

            ingested = {"events": 0}
            if data.get("decision") == "wake":
                ingested = self._ingest(conn, run_id, ts, data.get("payload", {}))
            conn.commit()
            return {"status": "ok", "decision": data.get("decision"),
                    "reason": data.get("reason"), "window": win,
                    "counts": counts, **ingested}
        finally:
            # A 股收盘窗口自动留档当日复盘快照（历史主线统计的数据来源）；
            # 失败不能影响检测结果，故吞掉异常只记日志
            if win == "close":
                try:
                    self._archive_review(conn, now)
                except Exception as e:
                    log.warning("review archive failed: %s", e)
                try:
                    self._archive_etf_flow(conn, now)
                except Exception as e:
                    log.warning("etf flow archive failed: %s", e)
            conn.close()

    def _archive_etf_flow(self, conn, now):
        """A 股收盘窗口留档当日宽基 ETF 资金数据（份额 / 成交额 / 脉冲）。"""
        from . import etf_flow
        d = now.date()
        # 15:05 之前 review_date 仍是上一交易日：只留收盘后的完整快照
        if d > etf_flow.review_mod.review_date(now):
            return
        key = d.isoformat()
        if self._last_etf_archive == key:
            return
        payload = etf_flow.get_flow(conn, d)
        if not (payload.get("notes") or []):
            self._last_etf_archive = key

    def _archive_review(self, conn, now):
        """在 A 股收盘窗口留档当日复盘快照（review_snapshots）与持仓每日盈亏。

        15:05 之前 review_date(now) 还指向上一交易日，此时不写；无降级提示
        的快照当日只采一次，有降级（notes 非空）则留给下一轮窗口重试。
        持仓盈亏（review_pnl_daily）同日只留档一次，盘后 16:00 刷新时再覆盖。
        """
        from . import review as review_mod
        d = now.date()
        if d > review_mod.review_date(now):
            return
        key = d.isoformat()
        if self._last_pnl_archive != key:
            try:
                review_mod.archive_all_pnl(conn, d)
                self._last_pnl_archive = key
            except Exception as e:
                log.warning("holdings pnl archive failed: %s", e)
        if self._last_review_archive == key:
            return
        auto, cached = review_mod.get_auto(conn, d)
        if not (auto.get("notes") or []):
            self._last_review_archive = key
        if not cached:
            log.info("review snapshot archived for %s", key)

    @staticmethod
    def _parse_stdout(stdout):
        for line in reversed((stdout or "").strip().splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
        return None

    # ---- payload ingestion ----
    def _ingest(self, conn, run_id, ts, payload):
        kind = payload.get("kind", "")
        emitted = []
        close = kind in ("close", "us_close")
        if kind in ("intraday", "close"):
            # 盘中 payload 的 events = 个股事件 + 指数事件（检测器口径），指数行
            # 带 kind="index"，只能走下面的 cn_index 通道：这里按裸代码匹配
            # cn_stock/cn_etf，同代码个股（000001 平安银行 vs 上证指数 000001）
            # 会被串挂事件，随后唯一索引又把正确的那条去重掉
            stock_events = [ev for ev in payload.get("events") or []
                            if ev.get("kind") != "index"]
            emitted += self._ingest_events(
                conn, run_id, ts, stock_events, "cn_stock")
            emitted += self._ingest_events(
                conn, run_id, ts, payload.get("index_events") or [], "cn_index")
            if close:
                self._apply_rows(conn, ts, payload.get("rows") or [], "cn_stock")
                self._apply_rows(conn, ts, payload.get("index_rows") or [], "cn_index")
                self._sync_status_from_state(conn, ts)
        elif kind in ("us_intraday", "us_close"):
            for ev in payload.get("events") or []:
                mkt = "us_stock" if ev.get("kind") == "stock" else "us_index"
                emitted += self._ingest_events(conn, run_id, ts, [ev], mkt)
            if close:
                self._apply_rows(conn, ts, payload.get("rows") or [], None)
                self._sync_status_from_state(conn, ts)
        return {"events": len(emitted), "emitted": emitted}

    def _ingest_events(self, conn, run_id, ts, events, market):
        emitted = []
        for ev in events:
            # ETF（cn_etf）与 A 股个股共用检测器的 stocks 通道：事件/状态按
            # 同一组代码归属到所有同代码标的（股票 + ETF）
            mkts = _DETECTOR_MARKETS.get(market, (market,))
            owners = conn.execute(
                "SELECT id, user_id, market FROM instruments WHERE market IN "
                "(" + ",".join("?" * len(mkts)) + ") AND code=?",
                (*mkts, str(ev.get("code", "")))).fetchall()
            for inst in owners:
                try:
                    # idx_events_dedup (run_id, event_type, code, user_id) 唯一：
                    # 同一 run 重复摄入（或同代码已有事件）时跳过，不重复发信
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO events (run_id, ts, event_type, "
                        "user_id, instrument_id, market, code, name, price, ma250, "
                        "dist_pct, day_change_pct, volume_ratio, weekly_macd, note) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (run_id, ts, ev.get("type", "unknown"), inst["user_id"],
                         inst["id"], inst["market"], str(ev.get("code", "")),
                         ev.get("name", ""), ev.get("price"), ev.get("ma250"),
                         ev.get("dist_pct"), ev.get("day_change_pct"),
                         ev.get("volume_ratio"), ev.get("weekly_macd"),
                         (ev.get("take_profit_note") or ev.get("add_note")
                          or ev.get("short_note") or ev.get("sell_note"))))
                    if cur.rowcount == 0:
                        continue
                    emitted.append({
                        "user_id": inst["user_id"], "ts": ts,
                        "event_type": ev.get("type", "unknown"),
                        "name": ev.get("name", ""), "code": str(ev.get("code", "")),
                        "price": ev.get("price"), "dist_pct": ev.get("dist_pct"),
                        "day_change_pct": ev.get("day_change_pct"),
                        "note": (ev.get("take_profit_note") or ev.get("add_note")
                                 or ev.get("short_note") or ev.get("sell_note")),
                    })
                except Exception as e:
                    log.warning("event insert failed: %s", e)
        return emitted

    def _apply_rows(self, conn, ts, rows, market):
        """Upsert instrument_status from close-window rows (sell fields ride
        on cn_stock rows; us rows carry a kind field and pass market=None)."""
        state = self._read_detector_state()
        for r in rows:
            mkt = market
            if mkt is None:
                mkt = "us_stock" if r.get("kind") == "stock" else "us_index"
            mkts = _DETECTOR_MARKETS.get(mkt, (mkt,))
            insts = conn.execute(
                "SELECT id, user_id, market FROM instruments WHERE market IN "
                "(" + ",".join("?" * len(mkts)) + ") AND code=?",
                (*mkts, str(r.get("code", "")))).fetchall()
            for inst in insts:
                # 状态按标的自身市场查（cn_etf 与 cn_stock 同走 stocks 分组）
                side, day1, below_days = self._state_lookup(
                    state, inst["market"], r.get("code"), r.get("side"))
                status = status_label(side, day1, below_days)
                conn.execute(
                    "INSERT INTO instrument_status (instrument_id, side, status, "
                    "below_days, price, day_change_pct, volume_ratio, sell_signal, "
                    "sell_note, buy_signal, buy_note, st_macd, st_rsi, st_note, "
                    "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(instrument_id) DO UPDATE SET side=excluded.side, "
                    "status=excluded.status, below_days=excluded.below_days, "
                    "price=excluded.price, day_change_pct=excluded.day_change_pct, "
                    "volume_ratio=COALESCE(excluded.volume_ratio, "
                    "instrument_status.volume_ratio), "
                    "sell_signal=COALESCE(excluded.sell_signal, instrument_status.sell_signal), "
                    "sell_note=COALESCE(excluded.sell_note, instrument_status.sell_note), "
                    "buy_signal=COALESCE(excluded.buy_signal, instrument_status.buy_signal), "
                    "buy_note=COALESCE(excluded.buy_note, instrument_status.buy_note), "
                    "st_macd=excluded.st_macd, st_rsi=excluded.st_rsi, "
                    "st_note=excluded.st_note, updated_at=excluded.updated_at",
                    (inst["id"], side, status, below_days, r.get("price"),
                     r.get("day_change_pct"), r.get("volume_ratio"),
                     r.get("sell_signal"), r.get("sell_note"),
                     r.get("buy_signal"), r.get("buy_note"),
                     r.get("st_macd"), r.get("st_rsi"), r.get("st_note"), ts))
                if r.get("price") is not None:
                    conn.execute("UPDATE instruments SET last_price=? WHERE id=?",
                                 (r["price"], inst["id"]))

    def _send_mail_digests(self, emitted):
        """按用户邮箱合并发送本轮事件摘要；失败仅记日志。

        调用点在 _run_lock 之外，自建短连接读邮箱后立即关闭，再发信
        （避免 SMTP 期间占着库连接）。"""
        if not emitted:
            return
        from . import db as dbm
        try:
            by_user = {}
            for e in emitted:
                by_user.setdefault(e["user_id"], []).append(e)
            emails = {}
            conn = dbm.connect()
            try:
                for uid in by_user:
                    row = conn.execute("SELECT email FROM users WHERE id = ?",
                                       (uid,)).fetchone()
                    emails[uid] = ((row["email"] or "").strip()
                                   if row and row["email"] else None)
            finally:
                conn.close()
            for uid, evs in by_user.items():
                if emails.get(uid):
                    mailer.send_event_digest(emails[uid], evs)
        except Exception as e:
            log.warning("mail digest failed: %s", e)

    def _read_detector_state(self):
        try:
            return json.loads(config.DETECTOR_STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}

    @staticmethod
    def _state_entry(state, market, code):
        """Detector state entry for one instrument, or None when the state
        file has no record for it (disabled / not covered by the last run)."""
        group = ("us_items" if market.startswith("us_")
                 else "indices" if market == "cn_index" else "stocks")
        return (state.get(group) or {}).get(str(code))

    @classmethod
    def _state_lookup(cls, state, market, code, row_side):
        """Pull (side, day1, below_days) from the detector's state file."""
        entry = cls._state_entry(state, market, code) or {}
        side = entry.get("side") or row_side or "above"
        return side, bool(entry.get("day1")), int(entry.get("below_days") or 0)

    def _sync_status_from_state(self, conn, ts):
        """Keep instrument_status aligned with the detector state even when a
        close wake carried no row for an instrument (defensive; cheap)."""
        state = self._read_detector_state()
        rows = conn.execute(
            "SELECT s.instrument_id, i.market, i.code FROM instrument_status s "
            "JOIN instruments i ON i.id = s.instrument_id").fetchall()
        for r in rows:
            entry = self._state_entry(state, r["market"], r["code"])
            if not entry:
                # 状态文件里没有该标的（本轮未覆盖/已停用/被裁剪）：
                # 不能默认成 above，否则每次收盘都会把最后已知的破位状态抹掉
                continue
            side = entry.get("side") or "above"
            day1 = bool(entry.get("day1"))
            below_days = int(entry.get("below_days") or 0)
            status = status_label(side, day1, below_days)
            conn.execute(
                "UPDATE instrument_status SET side=?, status=?, below_days=?, "
                "updated_at=? WHERE instrument_id=?",
                (side, status, below_days, ts, r["instrument_id"]))

    # ---- thread plumbing ----
    def loop(self):
        interval = max(30, config.POLL_INTERVAL_SECS)
        # wake up every 15s to check stop_event; full tick on the interval
        next_tick = 0.0
        while not self.stop_event.is_set():
            if self.stop_event.wait(timeout=15):
                break
            now = datetime.now(TZ).timestamp()
            if now >= next_tick:
                next_tick = now + interval
                try:
                    result = self.tick()
                    if result.get("status") != "skipped":
                        log.info("tick: %s", result)
                except Exception:
                    log.exception("scheduler tick failed")
        log.info("scheduler stopped")

    def start(self):
        self._thread = threading.Thread(target=self.loop, name="stockmon-scheduler",
                                        daemon=True)
        self._thread.start()

    def stop(self):
        self.stop_event.set()


_SCHED = None


def get_scheduler():
    global _SCHED
    if _SCHED is None:
        _SCHED = Scheduler()
    return _SCHED


def detector_module():
    """Public access to the loaded detector module (indicator functions)."""
    return _load_detector()
