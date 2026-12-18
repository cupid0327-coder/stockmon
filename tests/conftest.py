"""pytest 基座：把运行时数据目录指到临时目录，绝不碰 webapp/data。

必须在导入任何 webapp.* 之前设置 STOCKMON_DATA_DIR —— config 是在
模块导入时读取环境变量的。
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP_DATA = tempfile.mkdtemp(prefix="stockmon-test-")
os.environ["STOCKMON_DATA_DIR"] = _TMP_DATA
os.environ.setdefault("STOCKMON_SMTP_HOST", "")

import pytest  # noqa: E402

from webapp import config, db  # noqa: E402

_TABLES = ("events", "instrument_status", "instruments", "sessions",
           "users", "runs", "settings", "cache_blob",
           "review_holdings", "review_plans", "review_snapshots",
           "review_pnl_daily", "etf_flow_daily")


@pytest.fixture(scope="session", autouse=True)
def _schema():
    assert str(config.DATA_DIR).startswith(tempfile.gettempdir())
    db.init_db()
    yield
    # 关闭常驻连接，临时库文件可被回收（进程内其他测试若再连会按需重建）
    try:
        db.close_anchor()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def clean_db():
    """每个用例一张干净的库（表可能还没建，忽略缺表错误）。"""
    def wipe():
        conn = db.connect()
        try:
            for t in _TABLES:
                try:
                    conn.execute(f"DELETE FROM {t}")
                except Exception:
                    pass
            conn.commit()
        finally:
            conn.close()
        # 登录限流计数是进程内全局的，不随库清空：用例之间互相影响会偶发 429
        try:
            from webapp import auth
            auth._login_hits.clear()
        except Exception:
            pass
    wipe()
    yield
    wipe()


@pytest.fixture
def conn():
    c = db.connect()
    try:
        yield c
    finally:
        c.close()
