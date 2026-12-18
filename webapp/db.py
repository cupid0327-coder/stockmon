"""SQLite access: schema + thin connection helper (stdlib sqlite3, WAL)."""
import atexit
import os
import sqlite3
import threading

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'user',
    approved      INTEGER NOT NULL DEFAULT 1,
    email         TEXT,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS instruments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    market        TEXT NOT NULL CHECK (market IN
                  ('cn_stock','cn_etf','cn_index','us_stock','us_index')),
    code          TEXT NOT NULL,
    name          TEXT NOT NULL,
    sina_code     TEXT NOT NULL,
    secid         TEXT NOT NULL,
    ma250         REAL,
    ma250_asof    TEXT,
    last_price    REAL,
    weekly_macd   TEXT NOT NULL DEFAULT 'alive',
    volume_waived INTEGER NOT NULL DEFAULT 0,
    enabled       INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    UNIQUE (user_id, market, code)
);
CREATE TABLE IF NOT EXISTS runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT NOT NULL,
    window       TEXT NOT NULL,
    decision     TEXT NOT NULL,
    reason       TEXT NOT NULL DEFAULT '',
    source       TEXT NOT NULL DEFAULT '',
    payload_json TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER REFERENCES runs(id) ON DELETE SET NULL,
    ts            TEXT NOT NULL,
    event_type    TEXT NOT NULL,
    user_id       INTEGER NOT NULL,
    instrument_id INTEGER,
    market        TEXT NOT NULL,
    code          TEXT NOT NULL,
    name          TEXT NOT NULL,
    price         REAL,
    ma250         REAL,
    dist_pct      REAL,
    day_change_pct REAL,
    volume_ratio  REAL,
    weekly_macd   TEXT,
    note          TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_user_ts ON events(user_id, ts);
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_dedup
    ON events(run_id, event_type, code, user_id);
CREATE TABLE IF NOT EXISTS settings (
    key    TEXT PRIMARY KEY,
    value  TEXT
);
CREATE TABLE IF NOT EXISTS instrument_status (
    instrument_id  INTEGER PRIMARY KEY REFERENCES instruments(id) ON DELETE CASCADE,
    side           TEXT,
    status         TEXT,
    below_days     INTEGER,
    price          REAL,
    day_change_pct REAL,
    volume_ratio   REAL,
    sell_signal    TEXT,
    sell_note      TEXT,
    buy_signal     TEXT,
    buy_note       TEXT,
    st_macd        TEXT,
    st_rsi         TEXT,
    st_note        TEXT,
    updated_at     TEXT
);
CREATE TABLE IF NOT EXISTS review_holdings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    market      TEXT NOT NULL DEFAULT 'cn_stock',
    code        TEXT NOT NULL,
    name        TEXT NOT NULL DEFAULT '',
    sina_code   TEXT,
    secid       TEXT,
    cost        REAL,
    shares      REAL,
    stop_loss   REAL,
    take_profit REAL,
    thesis      TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT,
    UNIQUE (user_id, market, code)
);
CREATE TABLE IF NOT EXISTS review_plans (
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    date        TEXT NOT NULL,
    summary     TEXT NOT NULL DEFAULT '',
    watch_items TEXT NOT NULL DEFAULT '',
    if_then     TEXT NOT NULL DEFAULT '',
    notes_json  TEXT NOT NULL DEFAULT '{}',
    updated_at  TEXT,
    PRIMARY KEY (user_id, date)
);
CREATE TABLE IF NOT EXISTS review_snapshots (
    date         TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS etf_flow_daily (
    date          TEXT NOT NULL,
    code          TEXT NOT NULL,
    name          TEXT,
    grp           TEXT,
    close         REAL,
    prev_close    REAL,
    chg_pct       REAL,
    amount        REAL,
    volume        REAL,
    shares        REAL,
    shares_delta  REAL,
    net_subscribe REAL,
    avg_amount20  REAL,
    ratio         REAL,
    bursts_json   TEXT,
    burst_buy     REAL,
    burst_sell    REAL,
    verdict       TEXT,
    source        TEXT,
    ok            INTEGER NOT NULL DEFAULT 0,
    updated_at    TEXT,
    PRIMARY KEY (date, code)
);
CREATE TABLE IF NOT EXISTS review_pnl_daily (
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    date         TEXT NOT NULL,
    market_value REAL,
    cost_value   REAL,
    today_pnl    REAL,
    total_pnl    REAL,
    detail_json  TEXT NOT NULL DEFAULT '[]',
    updated_at   TEXT,
    PRIMARY KEY (user_id, date)
);
"""


_INSTRUMENTS_TABLE_SQL = """
CREATE TABLE instruments_new (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    market        TEXT NOT NULL CHECK (market IN
                  ('cn_stock','cn_etf','cn_index','us_stock','us_index')),
    code          TEXT NOT NULL,
    name          TEXT NOT NULL,
    sina_code     TEXT NOT NULL,
    secid         TEXT NOT NULL,
    ma250         REAL,
    ma250_asof    TEXT,
    last_price    REAL,
    weekly_macd   TEXT NOT NULL DEFAULT 'alive',
    volume_waived INTEGER NOT NULL DEFAULT 0,
    enabled       INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    UNIQUE (user_id, market, code)
);
"""


def _migrate_instruments_market(conn):
    """旧库 instruments.market 的 CHECK 约束不含 cn_etf：重建表放开。

    重建期间必须关闭外键：instrument_status 有 REFERENCES instruments(id)
    ON DELETE CASCADE，开着外键 DROP TABLE instruments 会把状态行一起清掉。
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='instruments'"
    ).fetchone()
    if not row or "cn_etf" in (row["sql"] or ""):
        return
    conn.commit()
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.executescript(
            "BEGIN;\n" + _INSTRUMENTS_TABLE_SQL +
            "INSERT INTO instruments_new (id, user_id, market, code, name, "
            "sina_code, secid, ma250, ma250_asof, last_price, weekly_macd, "
            "volume_waived, enabled, created_at) "
            "SELECT id, user_id, market, code, name, sina_code, secid, ma250, "
            "ma250_asof, last_price, weekly_macd, volume_waived, enabled, "
            "created_at FROM instruments;\n"
            "DROP TABLE instruments;\n"
            "ALTER TABLE instruments_new RENAME TO instruments;\n"
            "COMMIT;")
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


# 常驻连接：保持至少一个连接持有本库，让 WAL 的 -shm/-wal 文件在并发短连接
# 之间持续有效。否则每个请求新建又立刻关闭连接，最后一个连接退出时会做
# WAL checkpoint 并删掉 -shm，此时另一个连接刚打开的共享内存已失效，下一次
# 写事务直接报 "attempt to write a readonly database"（并发注册即触发）。
_ANCHOR_CONN = None
_ANCHOR_PATH = None
_ANCHOR_LOCK = threading.Lock()


def _anchor():
    global _ANCHOR_CONN, _ANCHOR_PATH
    path = str(config.DB_PATH)
    with _ANCHOR_LOCK:
        if _ANCHOR_CONN is not None and _ANCHOR_PATH == path:
            return _ANCHOR_CONN
        if _ANCHOR_CONN is not None:
            try:
                _ANCHOR_CONN.close()
            except Exception:
                pass
        c = sqlite3.connect(config.DB_PATH, timeout=30,
                            check_same_thread=False, isolation_level=None)
        # 只要进程里一直有一个打开的连接，最后一个短连接关闭时 SQLite 就
        # 不会 checkpoint 并删掉 -shm/-wal，并发短连接就不会撞上失效共享内存
        # （否则报 attempt to write a readonly database）。
        # 注意这里**不能**持有一个长期读事务：活跃读事务会一直挡住 WAL
        # checkpoint，导致 -wal 随写入无限增长（实测 2000 次写后 34MB）。
        # 空闲连接（autocommit，无事务）同样能让 -shm 存活，又不阻塞回收。
        try:
            c.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
            c.execute("PRAGMA database_list").fetchall()
        except Exception:
            c.close()
            raise
        _ANCHOR_CONN, _ANCHOR_PATH = c, path
        # 退出时关闭常驻连接（测试环境由 conftest 会话结束统一关闭）
        if "PYTEST_CURRENT_TEST" not in os.environ:
            atexit.register(close_anchor)
        return c


def close_anchor():
    """关闭常驻连接（测试/退出时用，便于清理临时库文件）。"""
    global _ANCHOR_CONN, _ANCHOR_PATH
    with _ANCHOR_LOCK:
        if _ANCHOR_CONN is not None:
            try:
                _ANCHOR_CONN.close()
            except Exception:
                pass
            _ANCHOR_CONN = None
        _ANCHOR_PATH = None


def connect():
    # FastAPI may run a request's sync dependency and endpoint in different
    # threadpool threads; access is always sequential, so allow cross-thread
    # use of this per-request connection.
    conn = sqlite3.connect(config.DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # journal_mode 已持久化在库头（init_db 切过一次），这里只设连接级参数
    conn.execute("PRAGMA foreign_keys=ON")
    _anchor()
    return conn


def init_db():
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    # 先直连并切 WAL（此时常驻读事务还没建立，不会被自己阻塞）
    conn = sqlite3.connect(config.DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        # WAL 只在这里切换一次（持久化在库头），之后所有连接都继承
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        _migrate_instruments_market(conn)
        # lightweight migration: columns added after first deployment
        cols = {r[1] for r in conn.execute("PRAGMA table_info(instrument_status)")}
        for col in ("buy_signal", "buy_note", "st_macd", "st_rsi", "st_note"):
            if col not in cols:
                conn.execute(f"ALTER TABLE instrument_status ADD COLUMN {col} TEXT")
        ucols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
        if "role" not in ucols:
            conn.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'")
        if "approved" not in ucols:
            conn.execute("ALTER TABLE users ADD COLUMN approved INTEGER NOT NULL DEFAULT 1")
        if "email" not in ucols:
            conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
        # bootstrap admin: the earliest existing user becomes admin so a
        # deployed instance always has exactly one approver
        has_admin = conn.execute("SELECT 1 FROM users WHERE role = 'admin'").fetchone()
        if not has_admin:
            first = conn.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()
            if first:
                conn.execute("UPDATE users SET role = 'admin', approved = 1 WHERE id = ?",
                             (first["id"],))
        conn.commit()
    finally:
        conn.close()
    # 迁移完成后再挂常驻空闲连接
    try:
        _anchor()
    except Exception:
        pass
