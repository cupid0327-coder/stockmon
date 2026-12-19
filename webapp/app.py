"""FastAPI entry: auth + instruments CRUD + dashboard/events/runs API,
static SPA hosting, and the scheduler thread lifecycle.
Run:  uvicorn webapp.app:app --host 127.0.0.1 --port 8100   (single worker!)
"""
import concurrent.futures
import logging
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import re

from . import auth, baseline_gen, config, db, mailer, quotes as quotes_mod
from . import review as review_mod
from . import etf_flow as etf_flow_mod
from .scheduler import get_scheduler, detector_module

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("stockmon.app")

STATIC_DIR = Path(__file__).resolve().parent / "static"
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    sched = get_scheduler()
    sched.start()
    # 历史持仓补进自选（同步维护）：放后台线程，网络慢不阻塞服务启动
    threading.Thread(target=_backfill_watchlist_from_holdings,
                     name="stockmon-holdings-sync", daemon=True).start()
    log.info("stockmon started (poll=%ss)", config.POLL_INTERVAL_SECS)
    yield
    sched.stop()


app = FastAPI(title="stockmon", lifespan=lifespan)


@app.middleware("http")
async def no_cache_static(request, call_next):
    """Static assets and the SPA shell must always revalidate — stale JS
    after an update otherwise breaks the page until a hard refresh."""
    resp = await call_next(request)
    p = request.url.path
    if p == "/" or p.endswith((".js", ".css", ".html")):
        resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------- helpers ----------

def get_conn():
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


def client_ip(request: Request) -> str:
    # nginx 用 $proxy_add_x_forwarded_for 把真实客户端追加在末尾，取最后一跳；
    # 取第一个等于信任客户端自己填的值，限流可被随意绕过
    fwd = request.headers.get("x-forwarded-for")
    hops = [h.strip() for h in fwd.split(",") if h.strip()] if fwd else []
    return (hops[-1] if hops else None) or \
        (request.client.host if request.client else "?")


def current_user(request: Request, conn=Depends(get_conn)):
    token = request.cookies.get(config.SESSION_COOKIE)
    user = auth.user_for_token(conn, token)
    if not user:
        raise HTTPException(401, "未登录或会话已过期")
    return user


def admin_user(user=Depends(current_user)):
    if user["role"] != "admin":
        raise HTTPException(403, "需要管理员权限")
    return user


def auth_error(e: auth.AuthError):
    return HTTPException(400, str(e))


def _ensure_watchlist_for_holding(conn, user_id, market, code):
    """持仓与自选同步：确保该持仓在自选（instruments）里有一行。

    返回 (added, error)：已在自选 → (False, None)；新建成功 → (True, None)；
    基线计算失败 → (False, 原因)——持仓照常保存，自选留给下次启动补齐或手动添加。
    """
    row = conn.execute(
        "SELECT id FROM instruments WHERE user_id = ? AND market = ? AND code = ?",
        (user_id, market, code)).fetchone()
    if row:
        return False, None
    try:
        b = baseline_gen.build_instrument(market, code)
    except baseline_gen.BaselineError as e:
        return False, str(e)
    except Exception as e:
        return False, f"行情数据源请求失败：{e}"
    if not b.get("ma250"):
        # 兜底：没有年线的标的先不进自选。build_instrument 在日K不足 250 根时
        # 直接抛 BaselineError，正常到不了这里；真到了就留给周六基线重算 /
        # 下次启动补齐（检测器 generate_baseline_files 会跳过空年线，不影响其它标的）
        return False, "年线基线暂不可用（日K数据源均失败），稍后再试"
    return _insert_watchlist_row(conn, user_id, market, b)


def _insert_watchlist_row(conn, user_id, market, b):
    """把已解析/已算好基线的标的写进自选 → (added, error)。"""
    try:
        conn.execute(
            "INSERT INTO instruments (user_id, market, code, name, sina_code, "
            "secid, ma250, ma250_asof, last_price, weekly_macd, volume_waived, "
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
            (user_id, market, b["code"], b["name"], b["sina_code"], b["secid"],
             b["ma250"], b["ma250_asof"], b["last_price"], b["weekly_macd"],
             b["volume_waived"]))
        conn.commit()
        return True, None
    except Exception:
        return False, "该标的已在自选中"


def _backfill_watchlist_from_holdings():
    """启动后台任务：把此前未同步进自选的历史持仓补齐（失败只记日志）。

    先用持仓行里已存好的名称 / 代码映射直接入自选（零网络，保证页面立即可见），
    再在后台尽量算一次年线基线补上；算不出来（数据源不可用）时基线留空——
    检测器生成基线文件时会跳过没有年线的标的，不影响其它标的。
    """
    conn = None
    try:
        conn = db.connect()
        rows = conn.execute(
            "SELECT h.user_id, h.market, h.code, h.name, h.sina_code, h.secid "
            "FROM review_holdings h "
            "LEFT JOIN instruments i ON i.user_id = h.user_id "
            "AND i.market = h.market AND i.code = h.code "
            "WHERE i.id IS NULL").fetchall()
        for r in rows:
            b = {"code": r["code"], "name": r["name"], "sina_code": r["sina_code"],
                 "secid": r["secid"], "ma250": None, "ma250_asof": None,
                 "last_price": None, "weekly_macd": "alive",
                 "volume_waived": 1 if r["market"] == "us_index" else 0}
            try:
                got = baseline_gen.build_instrument(r["market"], r["code"])
                b.update({k: got[k] for k in ("name", "sina_code", "secid", "ma250",
                                              "ma250_asof", "last_price",
                                              "weekly_macd", "volume_waived")})
            except Exception as e:
                log.info("watchlist backfill baseline skipped %s %s: %s",
                         r["market"], r["code"], e)
            added, err = _insert_watchlist_row(conn, r["user_id"], r["market"], b)
            if added:
                log.info("watchlist backfilled from holding: %s %s",
                         r["market"], r["code"])
            elif err:
                log.info("watchlist backfill skipped %s %s: %s",
                         r["market"], r["code"], err)
    except Exception as e:
        log.warning("watchlist backfill failed: %s", e)
    finally:
        if conn is not None:
            conn.close()


class Credentials(BaseModel):
    username: str
    password: str


class InstrumentBody(BaseModel):
    market: str
    code: str


def set_session_cookie(response: Response, token: str):
    response.set_cookie(
        config.SESSION_COOKIE, token,
        max_age=config.SESSION_TTL_DAYS * 86400,
        httponly=True, samesite="lax",
        # HTTPS 部署用 STOCKMON_COOKIE_SECURE=1 打开；默认关是为了本地 http 调试
        secure=config.COOKIE_SECURE)


# 测试邮件限频：登录用户也不能无限触发发信（每个用户 60 秒一封）
_TEST_MAIL_COOLDOWN = 60.0
_TEST_MAIL_LOCK = threading.Lock()
_TEST_MAIL_SENT = {}          # user_id -> time.monotonic()


def _allow_test_mail(user_id) -> bool:
    with _TEST_MAIL_LOCK:
        now = time.monotonic()
        last = _TEST_MAIL_SENT.get(user_id)
        if last is not None and now - last < _TEST_MAIL_COOLDOWN:
            return False
        if len(_TEST_MAIL_SENT) > 4096:
            for k, v in list(_TEST_MAIL_SENT.items()):
                if now - v >= _TEST_MAIL_COOLDOWN:
                    del _TEST_MAIL_SENT[k]
        _TEST_MAIL_SENT[user_id] = now
        return True


# ---------- auth ----------

@app.post("/api/register")
def register(body: Credentials, request: Request, conn=Depends(get_conn)):
    if not config.REGISTRATION_OPEN:
        raise HTTPException(403, "注册已关闭")
    auth.check_login_rate(client_ip(request))
    try:
        _uid, auto_approved = auth.create_user(conn, body.username, body.password)
        if not auto_approved:
            return JSONResponse({
                "ok": True, "pending": True, "username": body.username,
                "message": "注册成功，等待管理员审核通过后登录"})
        token = auth.login(conn, body.username, body.password)
    except auth.AuthError as e:
        raise auth_error(e)
    resp = JSONResponse({"ok": True, "username": body.username})
    set_session_cookie(resp, token)
    return resp


@app.post("/api/login")
def login(body: Credentials, request: Request, conn=Depends(get_conn)):
    auth.check_login_rate(client_ip(request))
    try:
        token = auth.login(conn, body.username, body.password)
    except auth.AuthError as e:
        raise auth_error(e)
    resp = JSONResponse({"ok": True, "username": body.username})
    set_session_cookie(resp, token)
    return resp


class PasswordChange(BaseModel):
    old_password: str
    new_password: str


@app.post("/api/change-password")
def change_password(body: PasswordChange, user=Depends(current_user),
                    conn=Depends(get_conn)):
    try:
        auth.change_password(conn, user["id"], body.old_password,
                             body.new_password)
    except auth.AuthError as e:
        raise auth_error(e)
    # all sessions of the user were revoked server-side
    resp = JSONResponse({"ok": True,
                         "message": "密码已修改，请用新密码重新登录"})
    resp.delete_cookie(config.SESSION_COOKIE)
    return resp


class EmailBody(BaseModel):
    email: str


@app.post("/api/me/email")
def set_email(body: EmailBody, user=Depends(current_user), conn=Depends(get_conn)):
    email = (body.email or "").strip()
    if email and not _EMAIL_RE.match(email):
        raise HTTPException(400, "邮箱格式不正确")
    conn.execute("UPDATE users SET email = ? WHERE id = ?",
                 (email or None, user["id"]))
    conn.commit()
    return {"ok": True, "email": email or None}


@app.post("/api/test-email")
def test_email(user=Depends(current_user), conn=Depends(get_conn)):
    row = conn.execute("SELECT email FROM users WHERE id = ?",
                       (user["id"],)).fetchone()
    email = (row["email"] or "").strip() if row else None
    if not email:
        raise HTTPException(400, "请先设置通知邮箱")
    if not _allow_test_mail(user["id"]):
        raise HTTPException(429, "测试邮件发送过于频繁，请 1 分钟后再试")
    try:
        mailer.send_mail(
            email, "STOCKMON 测试邮件",
            "这是一封测试邮件——SMTP 配置成功后，信号触发时你会在这里收到买卖提醒。\n"
            "所有信号仅供参考，不构成投资建议。")
        return {"ok": True}
    except mailer.MailerError as e:
        raise HTTPException(502, str(e))


# ---------- admin: SMTP 设置（存 DB，环境变量兜底） ----------

_MAIL_KEYS = ("smtp_host", "smtp_port", "smtp_user", "smtp_pass",
              "mail_from", "smtp_tls")


@app.get("/api/admin/mail")
def admin_mail_get(_=Depends(admin_user), conn=Depends(get_conn)):
    rows = {r["key"]: r["value"] for r in
            conn.execute("SELECT key, value FROM settings")}
    try:
        cfg = mailer.effective_settings()
        configured = cfg["configured"]
    except mailer.MailerError as e:
        # 例如库里存着历史遗留的非法端口：管理页要能打开并让人改回来
        cfg, configured = {}, False
        log.warning("mail settings invalid: %s", e)
    return {
        "host": rows.get("smtp_host") or "", "port": rows.get("smtp_port") or "465",
        "user": rows.get("smtp_user") or "", "mail_from": rows.get("mail_from") or "",
        "tls": rows.get("smtp_tls") or "ssl",
        "has_pass": bool(rows.get("smtp_pass")),
        "configured": configured,
        "env_fallback": bool(config.SMTP_HOST),
    }


class MailSettings(BaseModel):
    host: str = ""
    port: str = "465"
    user: str = ""
    passwd: str = ""      # 留空 = 保持已保存的密码
    mail_from: str = ""
    tls: str = "ssl"


@app.post("/api/admin/mail")
def admin_mail_save(body: MailSettings, _=Depends(admin_user),
                    conn=Depends(get_conn)):
    port = body.port.strip() or "465"
    # 存进去的非数字端口会在 mailer.effective_settings 里 int() 抛错，
    # 让整个管理页 500——这里先拦住
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        raise HTTPException(400, "SMTP 端口应为 1-65535 的数字")
    tls = body.tls.strip() or "ssl"
    if tls not in ("ssl", "starttls"):
        raise HTTPException(400, "加密方式应为 ssl 或 starttls")
    vals = {
        "smtp_host": body.host.strip(),
        "smtp_port": port,
        "smtp_user": body.user.strip(),
        "mail_from": body.mail_from.strip(),
        "smtp_tls": tls,
    }
    if body.passwd.strip():
        vals["smtp_pass"] = body.passwd.strip()
    for k, v in vals.items():
        conn.execute("INSERT INTO settings (key, value) VALUES (?,?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (k, v))
    conn.commit()
    cfg = mailer.effective_settings()
    return {"ok": True, "configured": cfg["configured"]}


@app.post("/api/admin/mail/test")
def admin_mail_test(admin=Depends(admin_user), conn=Depends(get_conn)):
    row = conn.execute("SELECT email FROM users WHERE id = ?",
                       (admin["id"],)).fetchone()
    email = (row["email"] or "").strip() if row else None
    if not email:
        raise HTTPException(400, "请先在「账号设置」里设置你的通知邮箱")
    if not _allow_test_mail(admin["id"]):
        raise HTTPException(429, "测试邮件发送过于频繁，请 1 分钟后再试")
    try:
        mailer.send_mail(email, "STOCKMON SMTP 测试",
                         "SMTP 配置测试成功——信号触发时提醒将发送到此邮箱。")
        return {"ok": True}
    except mailer.MailerError as e:
        raise HTTPException(502, str(e))


@app.post("/api/logout")
def logout(request: Request, conn=Depends(get_conn)):
    token = request.cookies.get(config.SESSION_COOKIE)
    if token:
        auth.logout(conn, token)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(config.SESSION_COOKIE)
    return resp


@app.get("/api/me")
def me(user=Depends(current_user)):
    return {"id": user["id"], "username": user["username"],
            "role": user["role"], "email": user["email"],
            "created_at": review_mod.iso_utc(user["created_at"]),
            "intraday_refresh_secs": config.INTRADAY_REFRESH_SECS}


# ---------- admin ----------

@app.get("/api/admin/users")
def admin_users(_=Depends(admin_user), conn=Depends(get_conn)):
    rows = conn.execute(
        "SELECT id, username, role, approved, created_at FROM users "
        "ORDER BY approved ASC, id ASC").fetchall()
    # created_at 是 UTC 裸时间：补上时区，前端才不会当成浏览器本地时间显示
    return {"users": [{**dict(r), "created_at": review_mod.iso_utc(r["created_at"])}
                      for r in rows]}


@app.post("/api/admin/users/{user_id}/approve")
def admin_approve(user_id: int, _=Depends(admin_user), conn=Depends(get_conn)):
    cur = conn.execute(
        "UPDATE users SET approved = 1 WHERE id = ? AND role != 'admin'",
        (user_id,))
    conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(404, "用户不存在或已是管理员")
    return {"ok": True}


class RoleChange(BaseModel):
    role: str


@app.post("/api/admin/users/{user_id}/set-role")
def admin_set_role(user_id: int, body: RoleChange, admin=Depends(admin_user),
                   conn=Depends(get_conn)):
    """Promote a user to admin or demote an admin to user. Promoting also
    approves the account. Guards: no self-change; the system always keeps
    at least one admin."""
    role = body.role
    if role not in ("admin", "user"):
        raise HTTPException(400, "role 取值无效")
    if user_id == admin["id"]:
        raise HTTPException(400, "不能修改自己的角色")
    row = conn.execute("SELECT id, role, approved FROM users WHERE id = ?",
                       (user_id,)).fetchone()
    if not row:
        raise HTTPException(404, "用户不存在")
    if row["role"] == role:
        return {"ok": True}
    if role == "user" and row["role"] == "admin":
        n_admins = conn.execute(
            "SELECT COUNT(*) AS n FROM users WHERE role = 'admin'").fetchone()["n"]
        if n_admins <= 1:
            raise HTTPException(400, "系统至少保留一名管理员")
    conn.execute("UPDATE users SET role = ?, approved = 1 WHERE id = ?",
                 (role, user_id))
    conn.commit()
    return {"ok": True}


@app.delete("/api/admin/users/{user_id}")
def admin_delete_user(user_id: int, admin=Depends(admin_user),
                      conn=Depends(get_conn)):
    if user_id == admin["id"]:
        raise HTTPException(400, "不能删除自己的账号")
    row = conn.execute("SELECT role FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(404, "用户不存在")
    if row["role"] == "admin":
        raise HTTPException(400, "不能删除管理员账号")
    conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    # events 没有外键约束，删用户不会级联，必须显式清理（否则留下孤儿事件）
    conn.execute("DELETE FROM events WHERE user_id = ?", (user_id,))
    conn.commit()
    return {"ok": True}


# ---------- instruments ----------

@app.get("/api/instruments")
def list_instruments(user=Depends(current_user), conn=Depends(get_conn)):
    """自选列表，附带对应的持仓信息（持仓与自选按 user+market+code 同步维护）。"""
    rows = conn.execute(
        "SELECT i.id, i.market, i.code, i.name, i.ma250, i.ma250_asof, "
        "i.last_price, i.weekly_macd, i.volume_waived, i.enabled, i.created_at, "
        "s.status, s.side, s.below_days, s.price AS status_price, "
        "s.day_change_pct, s.volume_ratio, s.sell_signal, s.sell_note, "
        "s.buy_signal, s.buy_note, s.st_macd, s.st_rsi, s.st_note, s.updated_at, "
        "h.id AS holding_id, h.cost AS h_cost, h.shares AS h_shares, "
        "h.stop_loss AS h_stop_loss, h.take_profit AS h_take_profit, "
        "h.thesis AS h_thesis, h.note AS h_note "
        "FROM instruments i "
        "LEFT JOIN instrument_status s ON s.instrument_id = i.id "
        "LEFT JOIN review_holdings h ON h.user_id = i.user_id "
        "AND h.market = i.market AND h.code = i.code "
        "WHERE i.user_id = ? ORDER BY i.market, i.code",
        (user["id"],)).fetchall()
    return {"items": [_instrument_out(r) for r in rows]}


@app.post("/api/instruments")
def add_instrument(body: InstrumentBody, user=Depends(current_user),
                   conn=Depends(get_conn)):
    try:
        b = baseline_gen.build_instrument(body.market, body.code)
    except baseline_gen.BaselineError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"行情数据源请求失败：{e}")
    try:
        cur = conn.execute(
            "INSERT INTO instruments (user_id, market, code, name, sina_code, "
            "secid, ma250, ma250_asof, last_price, weekly_macd, volume_waived, "
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
            (user["id"], body.market, b["code"], b["name"], b["sina_code"],
             b["secid"], b["ma250"], b["ma250_asof"], b["last_price"],
             b["weekly_macd"], b["volume_waived"]))
        conn.commit()
    except Exception:
        raise HTTPException(409, "该标的已在你的自选中")
    row = conn.execute("SELECT * FROM instruments WHERE id = ?",
                       (cur.lastrowid,)).fetchone()
    return {"ok": True, "item": _instrument_out(row),
            "computed": {"ma250": b["ma250"], "weekly_macd": b["weekly_macd"],
                         "price": b["last_price"], "bars": b["bars"]}}


@app.patch("/api/instruments/{instrument_id}")
def toggle_instrument(instrument_id: int, body: dict,
                      user=Depends(current_user), conn=Depends(get_conn)):
    enabled = body.get("enabled")
    if enabled not in (0, 1, True, False):
        raise HTTPException(400, "enabled 取值无效")
    cur = conn.execute("UPDATE instruments SET enabled=? WHERE id=? AND user_id=?",
                       (1 if enabled in (1, True) else 0, instrument_id,
                        user["id"]))
    conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(404, "标的不存在")
    return {"ok": True}


@app.delete("/api/instruments/{instrument_id}")
def delete_instrument(instrument_id: int, user=Depends(current_user),
                      conn=Depends(get_conn)):
    row = conn.execute(
        "SELECT market, code FROM instruments WHERE id=? AND user_id=?",
        (instrument_id, user["id"])).fetchone()
    if not row:
        raise HTTPException(404, "标的不存在")
    cur = conn.execute("DELETE FROM instruments WHERE id=? AND user_id=?",
                       (instrument_id, user["id"]))
    # 持仓与自选同步维护：删自选连带移除对应持仓信息（避免留下无自选的孤儿持仓）
    hcur = conn.execute(
        "DELETE FROM review_holdings WHERE user_id=? AND market=? AND code=?",
        (user["id"], row["market"], row["code"]))
    conn.commit()
    return {"ok": True, "removed_holding": hcur.rowcount > 0}


# ---------- dashboard / events / runs ----------

def _live_short_term(item):
    """Live short-term state computed from daily closes (5-min cached) —
    same indicator functions as the detector's close-window evaluation, so
    the dashboard/detail badges carry real readings before the first close
    run and between close runs."""
    try:
        secid, sina, proxy = baseline_gen.chart_request_for(
            item["code"], item["secid"], item["sina_code"])
        data = baseline_gen.daily_closes(secid, sina_code=sina,
                                         proxy_secid=proxy)
        closes = [b["close"] for b in data["bars"]]
        det = detector_module()
        out = {"st_macd": "", "st_rsi": ""}
        macd = det.daily_macd_state(closes)
        if macd:
            out["st_macd"] = macd
        rsi, _ = det.rsi14_series(closes)
        if rsi is not None:
            out["st_rsi"] = ("oversold" if rsi < 30
                             else "overbought" if rsi > 70 else "normal")
        return out
    except Exception:
        return {}


@app.get("/api/backdrop")
def backdrop(user=Depends(current_user), conn=Depends(get_conn)):
    """Normalized 90-day close series per enabled instrument — powers the
    dashboard backdrop field and row sparklines (both read the same
    5-min-cached daily closes)."""
    rows = conn.execute(
        "SELECT market, code, name, sina_code, secid FROM instruments "
        "WHERE user_id = ? AND enabled = 1 ORDER BY id",
        (user["id"],)).fetchall()
    def _row_entry(r):
        try:
            secid, sina, proxy = baseline_gen.chart_request_for(
                r["code"], r["secid"], r["sina_code"])
            tsym = baseline_gen.tencent_symbol_for(r["market"], r["code"],
                                                   r["secid"], r["sina_code"])
            ssym = baseline_gen.stooq_symbol_for(r["market"], r["code"])
            data = baseline_gen.daily_closes(secid, sina_code=sina,
                                             proxy_secid=proxy, tencent_symbol=tsym,
                                             stooq_symbol=ssym)
            closes = [b["close"] for b in data["bars"]][-90:]
            if len(closes) < 20:
                return None
            lo, hi = min(closes), max(closes)
            span = (hi - lo) or 1.0
            entry = {"code": r["code"], "name": r["name"],
                     "market": r["market"], "sina_code": r["sina_code"],
                     "ret": round(closes[-1] / closes[0] - 1, 4),
                     "series": [round((c - lo) / span, 4) for c in closes],
                     "intraday": None}
            # 当日分时（供行内 sparkline；失败回退 90 日日线）
            try:
                intr = baseline_gen.intraday_series(secid, sina_code=sina,
                                                    proxy_secid=proxy)
                if intr["points"]:
                    entry["intraday"] = {"pts": intr["points"],
                                         "preClose": intr["preClose"]}
            except Exception:
                pass
            return entry
        except Exception:
            return None

    # 并行拉各标的的日K/分时（多级数据源超时不再串行叠加）
    with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(8, max(1, len(rows)))) as ex:
        entries = list(ex.map(_row_entry, rows))
    return {"series": [e for e in entries if e]}


@app.get("/api/dashboard")
def dashboard(fast: int = 0, user=Depends(current_user), conn=Depends(get_conn)):
    rows = conn.execute(
        "SELECT i.id, i.market, i.code, i.name, i.ma250, i.enabled, "
        "i.secid, i.sina_code, i.weekly_macd, i.volume_waived, "
        "s.side, s.status, s.below_days, "
        "COALESCE(s.price, i.last_price) AS price, s.day_change_pct, "
        "s.volume_ratio, s.sell_signal, s.sell_note, "
        "s.buy_signal, s.buy_note, s.st_macd, s.st_rsi, s.st_note, s.updated_at "
        "FROM instruments i "
        "LEFT JOIN instrument_status s ON s.instrument_id = i.id "
        "WHERE i.user_id = ? ORDER BY i.market, i.code",
        (user["id"],)).fetchall()
    # 并行计算各标的的实时短线状态（缓存冷时不再串行排队等网络超时）
    # fast=1：纯库数据首屏（前端先用它秒出骨架，随后再拉完整版）
    # 已停用的标的跳过：状态不该随行情变，没必要为它打数据源
    items = [dict(r) for r in rows]
    lives = [{} for _ in items]
    if not fast:
        todo = [i for i, d in enumerate(items) if d["enabled"]]
        if todo:
            with concurrent.futures.ThreadPoolExecutor(
                    max_workers=min(8, max(1, len(todo)))) as ex:
                for i, v in zip(todo, ex.map(lambda n: _live_short_term(items[n]),
                                             todo)):
                    lives[i] = v
    groups = {}
    for d, live in zip(items, lives):
        d["st_macd"] = live.get("st_macd") or d["st_macd"] or ""
        d["st_rsi"] = live.get("st_rsi") or d["st_rsi"] or ""
        groups.setdefault(d["market"], []).append(d)

    # merge live quotes server-side so the FIRST paint carries real-time
    # price/change — no "--" flash waiting for the frontend poll.
    # 与 /api/quotes 共用同一份共享缓存：多用户看板刷新不再各打一遍数据源。
    # 闭市走库内快照回放（冻结价），fast=1 完全跳过（首屏必须是纯库读）
    q = {}
    if not fast:
        try:
            all_rows = [item for items in groups.values() for item in items]
            for open_, mkt, mrows in (
                    (baseline_gen.cn_market_open(), "cn",
                     [d for d in all_rows
                      if not str(d.get("market", "")).startswith("us_")]),
                    (baseline_gen.us_market_open(), "us",
                     [d for d in all_rows
                      if str(d.get("market", "")).startswith("us_")])):
                if not mrows:
                    continue
                got, _partial = _cached_quotes(mrows, mkt, open_)
                q.update(got)
        except Exception:
            q = {}
    for items in groups.values():
        for d in items:
            live = q.get(d["sina_code"])
            if live:
                if live.get("price") is not None:
                    d["price"] = live["price"]
                if live.get("day_change_pct") is not None:
                    d["day_change_pct"] = live["day_change_pct"]
    return {"groups": groups,
            # 带时区的时间戳：部署机系统时区可能是 UTC，裸时间会被前端当成浏览器本地时间
            "generated_at": review_mod.cn_now().isoformat(timespec="seconds")}


@app.get("/api/events")
def events(limit: int = 50, user=Depends(current_user), conn=Depends(get_conn)):
    limit = max(1, min(limit, 200))
    rows = conn.execute(
        "SELECT id, ts, event_type, market, code, name, price, ma250, dist_pct, "
        "day_change_pct, volume_ratio, weekly_macd, note "
        "FROM events WHERE user_id = ? ORDER BY ts DESC, id DESC LIMIT ?",
        (user["id"], limit)).fetchall()
    return {"events": [dict(r) for r in rows]}


@app.get("/api/runs")
def runs(limit: int = 50, conn=Depends(get_conn), _=Depends(current_user)):
    limit = max(1, min(limit, 200))
    rows = conn.execute(
        "SELECT id, ts, window, decision, reason, source FROM runs "
        "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return {"runs": [dict(r) for r in rows]}


@app.post("/api/run-once")
def run_once(_=Depends(admin_user)):
    """Force one detection cycle regardless of the window gate.

    管理员专用：强制跑一轮会把所有用户的标的都打一遍数据源。
    响应只回状态，不回事件明细（emitted 含全部用户的 code/价格，
    tick() 已在返回前把它摘掉）。"""
    result = get_scheduler().tick(force=True)
    return {k: result.get(k) for k in
            ("status", "decision", "reason", "window", "events")}


@app.get("/api/instruments/{instrument_id}/intraday")
def instrument_intraday(instrument_id: int, user=Depends(current_user),
                        conn=Depends(get_conn)):
    row = _own_instrument(conn, instrument_id, user["id"])
    secid, sina, proxy = baseline_gen.chart_request_for(
        row["code"], row["secid"], row["sina_code"])
    try:
        data = baseline_gen.intraday_series(secid, sina_code=sina,
                                            proxy_secid=proxy)
    except Exception as e:
        raise HTTPException(502, f"分时数据源请求失败：{e}")
    return {**data, "name": row["name"], "code": row["code"],
            "market": row["market"]}


# ---------- catalog / live quotes / detail ----------

@app.get("/api/index-catalog")
def index_catalog(_=Depends(current_user)):
    us_canonical = ["DJI", "IXIC", "SPX", "SOX"]
    return {
        "cn": [{"code": c, "name": n} for c, _, _, n in
               baseline_gen.CN_INDEX_CATALOG],
        "us": [{"code": c, "name": baseline_gen.US_INDEX_MAP[c][2]}
               for c in us_canonical],
        "etf": [{"code": c, "name": n} for c, n in
                baseline_gen.CN_ETF_CATALOG],
    }


# 开市行情的进程内共享缓存（30s）：前端 15s 轮询 × N 用户 → 至多每 30s 一次
# 实时拉取。按标的（sina_code）逐键计时：缓存内容来自多个用户的并集，
# 谁没持有的标的都不会因此缺价（旧实现按市场存整块，只含单个请求的子集）。
_QUOTES_MEM = {}          # "cn"|"us" -> {sina_code: (monotonic_ts, q)}
_QUOTES_MEM_TTL = 30.0
# 单飞：冷缓存时并发请求排队，只有第一个真去拉数据源，其余等锁后吃缓存
_QUOTES_LOCKS = {"cn": threading.Lock(), "us": threading.Lock()}


def _cached_quotes(rows, mkt, open_):
    """(rows, market, market_open) -> ({sina_code: quote}, partial_failed)。

    开市：逐键命中 _QUOTES_MEM，缺失/过期的键合并成一次 fetch_quotes。
    闭市：回放库内快照，但仅在**全部**键都命中时才不拉数据源（旧实现只要
    命中一条就跳过拉取，其余标的静默缺价）。
    """
    if not rows:
        return {}, False
    out = {}
    cache = _QUOTES_MEM.setdefault(mkt, {}) if open_ else None
    snap = None if open_ else quotes_mod.market_snapshot(mkt)

    def have(r):
        key = str(r["sina_code"])
        if open_:
            hit = cache.get(key)
            return (hit[1] if hit
                    and time.monotonic() - hit[0] < _QUOTES_MEM_TTL else None)
        v = snap.get(key)
        # 快照必须属于最近一个交易日：旧快照（例如上周/上月）整体过期，
        # 闭市回放会把价格/涨跌/量比全部显示成旧值，必须重新拉取。
        if v is not None and v.get("date") == baseline_gen._session_date_for(
                str(r["secid"])):
            return v
        return None

    for r in rows:
        v = have(r)
        if v is not None:
            out[str(r["sina_code"])] = v

    missing = [r for r in rows if str(r["sina_code"]) not in out]
    partial = False
    if missing:
        with _QUOTES_LOCKS[mkt]:
            if not open_:
                snap = quotes_mod.market_snapshot(mkt)   # 等锁期间可能已落库
            for r in missing:
                v = have(r)
                if v is not None:
                    out[str(r["sina_code"])] = v
            missing = [r for r in missing if str(r["sina_code"]) not in out]
            if missing:
                q, partial = quotes_mod.fetch_quotes(missing)
                out.update(q)
                if open_:
                    ts = time.monotonic()
                    for k, v in q.items():
                        cache[k] = (ts, v)
    return out, partial


@app.get("/api/quotes")
def get_quotes(user=Depends(current_user), conn=Depends(get_conn)):
    rows = conn.execute(
        "SELECT market, code, sina_code, secid FROM instruments "
        "WHERE user_id = ? AND enabled = 1", (user["id"],)).fetchall()
    if not rows:
        return {"quotes": {}, "partial": False}
    # 开市：30s 进程内共享缓存（多用户/多标签页轮询合并为至多每 30s 一次
    # 实时拉取）；闭市：回放库内快照（基本面/收盘价冻结，零数据源请求）。
    # 冷库（尚无快照）时闭市也拉一次兜底并顺势落库。
    cn_open = baseline_gen.cn_market_open()
    us_open = baseline_gen.us_market_open()
    out, partial = {}, False
    for open_, mkt, mrows in (
            (cn_open, "cn", [r for r in rows
                             if not str(r["market"]).startswith("us_")]),
            (us_open, "us", [r for r in rows
                             if str(r["market"]).startswith("us_")])):
        if not mrows:
            continue
        q, p = _cached_quotes(mrows, mkt, open_)
        out.update(q)
        partial = partial or p
    return {"quotes": out, "partial": partial}


def _own_instrument(conn, instrument_id, user_id):
    row = conn.execute(
        "SELECT * FROM instruments WHERE id = ? AND user_id = ?",
        (instrument_id, user_id)).fetchone()
    if not row:
        raise HTTPException(404, "标的不存在")
    return row


def _instrument_out(row):
    """自选行接口输出：created_at 是 SQLite datetime('now') 的 UTC 裸时间，
    补上时区再给前端（否则 new Date 会当成浏览器本地时间，差 8 小时）。"""
    d = dict(row)
    d["created_at"] = review_mod.iso_utc(d.get("created_at"))
    return d


@app.get("/api/instruments/{instrument_id}")
def instrument_detail(instrument_id: int, user=Depends(current_user),
                      conn=Depends(get_conn)):
    row = _own_instrument(conn, instrument_id, user["id"])
    status = conn.execute(
        "SELECT * FROM instrument_status WHERE instrument_id = ?",
        (instrument_id,)).fetchone()
    events = conn.execute(
        "SELECT id, ts, event_type, name, code, price, ma250, dist_pct, "
        "day_change_pct, volume_ratio, note FROM events WHERE instrument_id = ? "
        "ORDER BY ts DESC, id DESC LIMIT 100", (instrument_id,)).fetchall()
    return {"item": _instrument_out(row), "status": dict(status) if status else None,
            "events": [dict(e) for e in events],
            "live_st": _live_short_term(row)}


@app.get("/api/instruments/{instrument_id}/kline")
def instrument_kline(instrument_id: int, user=Depends(current_user),
                     conn=Depends(get_conn)):
    row = _own_instrument(conn, instrument_id, user["id"])
    secid, sina, proxy = baseline_gen.chart_request_for(
        row["code"], row["secid"], row["sina_code"])
    tsym = baseline_gen.tencent_symbol_for(row["market"], row["code"],
                                           row["secid"], row["sina_code"])
    ssym = baseline_gen.stooq_symbol_for(row["market"], row["code"])
    try:
        data = baseline_gen.daily_closes(secid, sina_code=sina,
                                         proxy_secid=proxy, tencent_symbol=tsym,
                                         stooq_symbol=ssym)
    except Exception as e:
        raise HTTPException(502, f"日K数据源请求失败：{e}")
    # short-term indicators off the same closes (detector's own functions —
    # same calibre as the close-window evaluation)
    closes = [b["close"] for b in data["bars"]]
    det = detector_module()
    dif, dea, macd_state = det.daily_macd_values(closes)
    rsi, _ = det.rsi14_series(closes)
    st = {
        "macd_state": macd_state,
        "dif": dif, "dea": dea,
        "rsi": rsi,
        "ma5": (sum(closes[-5:]) / 5) if len(closes) >= 5 else None,
        "ma10": (sum(closes[-10:]) / 10) if len(closes) >= 10 else None,
    }
    return {"bars": data["bars"], "source": data["source"],
            "ma250": row["ma250"], "st": st}


# ---------- daily review（每日复盘五步法）----------

class ReviewHoldingBody(BaseModel):
    market: str = "cn_stock"
    code: str
    cost: float | None = None
    shares: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    thesis: str = ""
    note: str = ""


class ReviewHoldingPatch(BaseModel):
    cost: float | None = None
    shares: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    thesis: str | None = None
    note: str | None = None


class ReviewHoldingDefaultsBody(BaseModel):
    stop_loss_pct: float | None = None
    take_profit_pct: float | None = None


class ReviewPlanBody(BaseModel):
    date: str | None = None
    summary: str | None = None
    watch_items: str | None = None
    if_then: str | None = None
    notes: dict | None = None


def _parse_review_date(date_str):
    if not date_str:
        return None
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(400, "date 格式应为 YYYY-MM-DD")


def _opt_positive(v, label):
    if v is None:
        return None
    if v <= 0:
        raise HTTPException(400, f"{label}必须大于 0")
    return float(v)


@app.get("/api/review")
def review_get(date: str = "", refresh: int = 0,
               user=Depends(current_user), conn=Depends(get_conn)):
    d = _parse_review_date(date)
    try:
        return review_mod.build_review(conn, user["id"], d, force=bool(refresh))
    except LookupError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/review/history")
def review_history(limit: int = 30, user=Depends(current_user),
                   conn=Depends(get_conn)):
    limit = max(1, min(120, limit))
    return {"items": review_mod.list_history(conn, user["id"], limit)}


@app.get("/api/review/mainlines")
def review_mainlines(days: int = 30, end: str = "",
                     user=Depends(current_user), conn=Depends(get_conn)):
    """历史主线统计：近 days 天内各题材作为主线候选上榜的日期与连续天数。"""
    days = max(1, min(365, days))
    d = _parse_review_date(end)
    return review_mod.mainline_history(conn, days, d)


@app.get("/api/review/etf-flow")
def review_etf_flow(date: str = "", refresh: int = 0,
                    user=Depends(current_user), conn=Depends(get_conn)):
    """宽基 ETF 资金动向（疑似国家队）：当日明细 + 脉冲时间线。"""
    d = _parse_review_date(date)
    try:
        return etf_flow_mod.get_flow(conn, d, force=bool(refresh))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/review/etf-flow/history")
def review_etf_flow_history(days: int = 30, end: str = "",
                            user=Depends(current_user), conn=Depends(get_conn)):
    """历史 ETF 资金力度：区间按日汇总 + 按 ETF 聚合。"""
    days = max(1, min(365, days))
    d = _parse_review_date(end)
    return etf_flow_mod.flow_history(conn, days, d)


@app.get("/api/review/holdings/defaults")
def review_holding_defaults_get(user=Depends(current_user),
                                conn=Depends(get_conn)):
    """默认止损/止盈比例（相对成本价，百分比）。"""
    return review_mod.holding_defaults(conn, user["id"])


@app.put("/api/review/holdings/defaults")
def review_holding_defaults_put(body: ReviewHoldingDefaultsBody,
                                user=Depends(current_user),
                                conn=Depends(get_conn)):
    try:
        return review_mod.save_holding_defaults(
            conn, user["id"], body.stop_loss_pct, body.take_profit_pct)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/review/holdings/pnl-history")
def review_holding_pnl_history(days: int = 30, end: str = "",
                               user=Depends(current_user),
                               conn=Depends(get_conn)):
    """每日盈亏统计：按日倒序的市值 / 当日盈亏 / 累计盈亏。"""
    days = max(1, min(365, days))
    d = _parse_review_date(end)
    return review_mod.pnl_history(conn, user["id"], days, d)


@app.post("/api/review/holdings")
def review_holding_add(body: ReviewHoldingBody, user=Depends(current_user),
                       conn=Depends(get_conn)):
    market = (body.market or "cn_stock").strip()
    if market not in ("cn_stock", "cn_etf", "cn_index", "us_stock", "us_index"):
        raise HTTPException(400, "market 取值无效")
    code = (body.code or "").strip()
    if market.startswith("us_"):
        code = code.upper()
    if not code:
        raise HTTPException(400, "请填写代码")
    cost = _opt_positive(body.cost, "成本价")
    shares = _opt_positive(body.shares, "持仓数量")
    stop = _opt_positive(body.stop_loss, "止损价")
    target = _opt_positive(body.take_profit, "止盈价")
    # 止损/止盈留空且有成本价 → 套用用户默认比例（默认 -8% / +15%）
    if cost and (stop is None or target is None):
        d_sl, d_tp = review_mod.default_stop_take(
            cost, review_mod.holding_defaults(conn, user["id"]))
        stop = stop if stop is not None else d_sl
        target = target if target is not None else d_tp
    try:
        ident = baseline_gen.resolve(market, code)
    except baseline_gen.BaselineError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"行情数据源请求失败：{e}")
    try:
        cur = conn.execute(
            "INSERT INTO review_holdings (user_id, market, code, name, sina_code, "
            "secid, cost, shares, stop_loss, take_profit, thesis, note, "
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
            (user["id"], market, ident["code"], ident["name"],
             ident["sina_code"], ident["secid"], cost, shares, stop, target,
             (body.thesis or "").strip()[:2000], (body.note or "").strip()[:2000]))
        conn.commit()
    except Exception:
        raise HTTPException(409, "该持仓已在列表中，可直接修改")
    # 持仓与自选同步维护：自动把该标的加进自选（监控年线 / 信号），已有则跳过；
    # 基线计算失败不阻塞持仓保存，自选留待下次启动补齐或手动添加
    watch_added, watch_err = _ensure_watchlist_for_holding(
        conn, user["id"], market, ident["code"])
    row = conn.execute("SELECT * FROM review_holdings WHERE id = ?",
                       (cur.lastrowid,)).fetchone()
    return {"ok": True, "holding": dict(row),
            "watchlist_added": watch_added, "watchlist_error": watch_err}


@app.patch("/api/review/holdings/{holding_id}")
def review_holding_update(holding_id: int, body: ReviewHoldingPatch,
                          user=Depends(current_user), conn=Depends(get_conn)):
    row = conn.execute(
        "SELECT * FROM review_holdings WHERE id = ? AND user_id = ?",
        (holding_id, user["id"])).fetchone()
    if not row:
        raise HTTPException(404, "持仓不存在")
    data = body.model_dump(exclude_unset=True)
    sets, vals = [], []
    for k, label in (("cost", "成本价"), ("shares", "持仓数量"),
                     ("stop_loss", "止损价"), ("take_profit", "止盈价")):
        if k in data:
            sets.append(f"{k} = ?")
            vals.append(_opt_positive(data[k], label))
    # 本次填了成本价：止损/止盈按「默认比例」处理
    # 1) 原先没有成本价（补填）且止损/止盈为空、本次未显式传入 → 按默认比例补齐；
    # 2) 原本正好等于旧成本的默认值（自动生成的）且本次未显式传入 → 跟随新成本重算，
    #    手工改过或显式清空的止损/止盈保持不动。
    if "cost" in data and data["cost"]:
        new_cost = float(data["cost"])
        defaults = review_mod.holding_defaults(conn, user["id"])
        d_sl, d_tp = review_mod.default_stop_take(new_cost, defaults)
        old_cost = row["cost"]
        if old_cost:
            o_sl, o_tp = review_mod.default_stop_take(old_cost, defaults)
            if ("stop_loss" not in data and row["stop_loss"] is not None
                    and o_sl is not None and abs(row["stop_loss"] - o_sl) < 0.005):
                sets.append("stop_loss = ?")
                vals.append(d_sl)
            if ("take_profit" not in data and row["take_profit"] is not None
                    and o_tp is not None and abs(row["take_profit"] - o_tp) < 0.005):
                sets.append("take_profit = ?")
                vals.append(d_tp)
        else:
            if (row["stop_loss"] is None and "stop_loss" not in data
                    and d_sl is not None):
                sets.append("stop_loss = ?")
                vals.append(d_sl)
            if (row["take_profit"] is None and "take_profit" not in data
                    and d_tp is not None):
                sets.append("take_profit = ?")
                vals.append(d_tp)
    for k in ("thesis", "note"):
        if k in data:
            sets.append(f"{k} = ?")
            vals.append((data[k] or "").strip()[:2000])
    if not sets:
        return {"ok": True, "holding": dict(row)}
    sets.append("updated_at = datetime('now')")
    vals.append(holding_id)
    conn.execute(f"UPDATE review_holdings SET {', '.join(sets)} "
                 f"WHERE id = ? AND user_id = ?", vals + [user["id"]])
    conn.commit()
    row = conn.execute("SELECT * FROM review_holdings WHERE id = ?",
                       (holding_id,)).fetchone()
    return {"ok": True, "holding": dict(row)}


@app.delete("/api/review/holdings/{holding_id}")
def review_holding_delete(holding_id: int, user=Depends(current_user),
                          conn=Depends(get_conn)):
    cur = conn.execute(
        "DELETE FROM review_holdings WHERE id = ? AND user_id = ?",
        (holding_id, user["id"]))
    conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(404, "持仓不存在")
    return {"ok": True}


@app.put("/api/review/plan")
def review_plan_save(body: ReviewPlanBody, user=Depends(current_user),
                     conn=Depends(get_conn)):
    d = _parse_review_date(body.date) or review_mod.display_date()
    if d > review_mod.display_date():
        raise HTTPException(400, "不能给未来日期写复盘计划")
    plan = review_mod.save_plan(conn, user["id"], d,
                                body.model_dump(exclude_unset=True))
    return {"ok": True, "date": d.isoformat(), "plan": plan}


# ---------- static SPA ----------

@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
