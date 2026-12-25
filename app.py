#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""홀주문 SaaS · Flask + SQLite 서버

같은 파일 하나를 두 곳에서 쓴다.
  1) 피클 미니앱 백엔드        restaurant-order-saas/app.py  (페이지가 fetch("api/...") 로 호출)
  2) 공개 웹서버 배포팩         work/hall-order-saas-web/app.py (같은 폴더의 index.html 을 "/" 에서 서빙)

설계 원칙
  · 모든 상태(지점·메뉴·주문·카운터 항목·정산·주문번호·시드 플래그)는 DATA_DIR 의
    SQLite 파일(hall_order.db)에 영구 저장한다. 프로세스가 매 요청 새로 떠도 남는다.
  · 변경은 전부 트랜잭션(BEGIN IMMEDIATE)으로 원자적으로 저장하고, 저장할 때마다
    전역 rev(정수)를 하나 올린다. 프론트엔드는 GET /api/sync?since=<rev> 로
    바뀐 것만 받아 간다(2.5초 폴링 + visibilitychange).
  · GET /api/load 는 호출할 때마다 똑같은 답을 준다(현재 시각·난수 없음).
    그래야 미니앱이 "새 답이 지난 답과 다르면 새로 고침" 판단을 할 수 있다.
  · 사용자 개인 파일이나 외부 계정 명령(gog·device 등)은 절대 부르지 않는다.
    누구와 공유해도 권한 오류 없이 그대로 동작한다.
  · DB 전체 백업(v11): GET /api/backup 이 {version, created_at_iso, rev, data, blobs} 스냅샷을
    한 파일로 주고, POST /api/restore 가 그 파일로 DB 를 통째로 되돌린다(트랜잭션 · rev +1).
    매일 자동 백업은 요청이 올 때 하루 한 번 backups/ 에 최근 7일치로 쌓인다.

환경변수
  DATA_DIR     데이터 폴더(기본값: 이 파일이 있는 폴더)
  BACKUP_DIR   백업 스냅샷 폴더(기본값: DATA_DIR/backups)
  PORT         웹서버 포트(기본 8000)
  DATABASE_URL 외부 PostgreSQL 주소(v20.77). 예: postgresql://user:pass@host/db?sslmode=require
               있으면 SQLite 대신 그 PostgreSQL(Neon·Supabase 등)에 저장한다 — Render
               무료 서버가 슬립·재배포돼도 데이터가 남는다. 없으면 예전처럼 SQLite.
  PC_DB_PULL_FROM / PC_DB_TENANT  (v20.78) run_pc_db_server 가 넣는다. 있으면 서버가 뜨자마자
               그 주소(클라우드)에서 그 매장 자료를 가져와 이 PC DB 에 고정하고 PC DB 서버로 켠다.
"""

import json
import os
import random
import re
import socket
import sqlite3
import threading
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from flask import Flask, Response, g, jsonify, request, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix

import auth as ho_auth   # 로그인·권한(auth.py)

try:  # 시드 상수(같은 폴더)
    from seed_data import MENUS as SEED_MENUS, STORES as SEED_STORES
except Exception:  # pragma: no cover - 시드 파일이 없어도 빈 상태로 뜬다
    SEED_MENUS, SEED_STORES = [], []

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR") or BASE_DIR
DB_PATH = os.path.join(DATA_DIR, "hall_order.db")


def normalize_database_url(url):
    """v20.77 · 'postgres://…' → 'postgresql://…' (옛 형식을 psycopg2 가 읽는 형식으로)."""
    u = str(url or "").strip()
    if u.startswith("postgres://"):
        u = "postgresql://" + u[len("postgres://"):]
    return u


# v20.77 · 외부 무료 PostgreSQL 지원 — DATABASE_URL 이 있으면 SQLite 대신 PostgreSQL 에 저장한다.
#   없으면 DB_KIND='sqlite' 이고 아래 PgConn 코드는 하나도 쓰이지 않는다(기존과 100% 동일).
DATABASE_URL = normalize_database_url(os.environ.get("DATABASE_URL") or "")
DB_KIND = "postgresql" if DATABASE_URL else "sqlite"

# v13 · 매장 아이디(tenant)별 저장소 분리
#   같은 PC 서버에 여러 매장이 붙어도 서로의 주문·메뉴가 섞이지 않도록,
#   요청에 ?tenant=<매장 아이디>(또는 본문 tenant)가 있으면 그 매장 전용 DB 파일을 쓴다.
#   파라미터가 없으면 예전과 똑같이 hall_order.db 하나를 쓴다(기존 앱·테스트·백업 그대로).
TENANT_ARG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
TENANT_DIR = os.path.join(DATA_DIR, "tenants")


def tenant_id():
    """요청에 실린 매장 아이디. 없거나 형식이 틀리면 ''(기존 단일 DB)."""
    v = ""
    try:
        v = request.args.get("tenant") or ""
    except Exception:
        v = ""
    if not v:
        try:
            b = request.get_json(silent=True)
            if isinstance(b, dict):
                v = b.get("tenant") or ""
        except Exception:
            v = ""
    v = str(v or "").strip().upper()
    return v if TENANT_ARG_RE.match(v) else ""


def db_path_for(tenant):
    if not tenant:
        return DB_PATH
    return os.path.join(TENANT_DIR, "hall_order_%s.db" % tenant)

app = Flask(__name__)

# v21.04 · 보안 Phase 1 — Render 같은 리버스 프록시 뒤에서 실제 클라이언트 IP · https 스킴 · 호스트를 받는다.
#   x_for=1: X-Forwarded-For 의 '마지막'(프록시가 붙인) 한 단계만 믿는다 — 클라이언트가 넣은 앞 값은 무시.
#   매장 LAN 직통(프록시 없음)에서는 적용하지 않아 X-Forwarded-* 위조를 막는다(HO_TRUST_PROXY=1 이면 적용).
if os.environ.get("RENDER") or os.environ.get("RENDER_EXTERNAL_HOSTNAME") or os.environ.get("HO_TRUST_PROXY") == "1":
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


# v5 · 어느 응답이든 CORS 허용 — PC 크롬이 같은 와이파이의 폰 서버(/api/health 등)를
#      직접 fetch 해도 막히지 않게 한다(앱의 폰 서버 LocalHallServer 도 같은 머리말을 준다).
def _hall_cors(resp):
    try:
        _o = ho_auth.cors_origin(request.headers.get("Origin"))
        if _o:
            resp.headers["Access-Control-Allow-Origin"] = _o
            resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Methods"] = "GET,POST,OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
        # v20.78 · 클라우드(https) 화면에서 이 PC 서버(http://127.0.0.1:8787)로 바로 붙을 때
        #   크롬의 사설망(PNA) 사전 요청을 통과시키는 머리말
        resp.headers["Access-Control-Allow-Private-Network"] = "true"
    except Exception:  # pragma: no cover
        pass
    return resp


app.after_request(_hall_cors)
# v11 · 백업 파일(사진 blobs 포함)을 통째로 되돌려 올릴 수 있게 여유를 둔다(사진 1장은 /api/blob 으로 따로)
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024
try:  # 한글이 \uXXXX 로 새지 않게
    app.json.ensure_ascii = False
except Exception:  # pragma: no cover
    pass

KINDS = ("stores", "menus", "orders", "extras", "settles", "meta")
KIND_ALIAS = {
    "store": "stores", "stores": "stores",
    "menu": "menus", "menus": "menus", "mitem": "menus",
    "order": "orders", "orders": "orders",
    "extra": "extras", "extras": "extras",
    "settle": "settles", "settles": "settles", "settlements": "settles",
    "meta": "meta",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS entities(
  kind TEXT NOT NULL,
  id   TEXT NOT NULL,
  json TEXT NOT NULL,
  rev  INTEGER NOT NULL,
  PRIMARY KEY(kind, id)
);
CREATE INDEX IF NOT EXISTS idx_entities_rev ON entities(rev);
CREATE TABLE IF NOT EXISTS tombstones(
  kind TEXT NOT NULL,
  id   TEXT NOT NULL,
  rev  INTEGER NOT NULL,
  PRIMARY KEY(kind, id)
);
CREATE TABLE IF NOT EXISTS state(
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS blobs(
  key  TEXT PRIMARY KEY,
  mime TEXT,
  data TEXT NOT NULL,
  rev  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS billing_events(
  id           TEXT PRIMARY KEY,
  at           TEXT NOT NULL,
  type         TEXT NOT NULL,
  store_id     TEXT,
  store_code   TEXT,
  store_name   TEXT,
  deposit_name TEXT,
  amount       INTEGER,
  method       TEXT,
  status       TEXT,
  expires_at   TEXT,
  note         TEXT,
  source       TEXT,
  dedupe       TEXT
);
CREATE INDEX IF NOT EXISTS idx_billing_at ON billing_events(at);
CREATE INDEX IF NOT EXISTS idx_billing_dedupe ON billing_events(dedupe);
"""


# ────────────────────────────────────────────────────────────
# DB helpers
# ────────────────────────────────────────────────────────────
# v20.77 · PostgreSQL 어댑터 (DATABASE_URL 이 있을 때만 쓰인다)
#   · 앱의 모든 DDL·쿼리는 SQLite 문법 그대로 두고, PgConn 이 실행 직전에 PostgreSQL 문법으로 바꾼다.
#   · 매장 아이디(?tenant=)는 SQLite 파일 대신 PostgreSQL 스키마(ho_t_<매장>)로 나눈다.
#   · Neon 이 유휴 연결을 끊으면(OperationalError/InterfaceError) 아직 쓰기 전일 때 스스로
#     다시 연결해 한 번 더 시도하고, 연결은 스레드별로 돌려 쓴다.
PG_LOCK_KEY = 783621711   # 쓰기 트랜잭션을 한 줄로 세우는 advisory lock 키 (BEGIN IMMEDIATE 대신)
PG_PK = {
    "state": ("key",),
    "billing_events": ("id",),
    "blobs": ("key",),
    "entities": ("kind", "id"),
    "tombstones": ("kind", "id"),
}
_PG_TLS = threading.local()
_PG_SCHEMA_READY = set()      # 이미 테이블을 만든 (DATABASE_URL, tenant) — 매 요청 DDL 반복 생략
_PG_POOL_MAX = 8


def _pg_mod():
    """psycopg2 를 늦게 불러온다 — SQLite 모드에서는 설치돼 있지 않아도 된다."""
    import psycopg2
    import psycopg2.extras
    return psycopg2, psycopg2.extras


def _pg_is_transient(exc):
    """연결이 끊겨서 난 오류(Neon 유휴 종료·네트워크) — 다시 연결해 볼 만한 것."""
    try:
        psycopg2, _ = _pg_mod()
        return isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError))
    except Exception:
        return False


def _pg_dup(exc):
    """두 워커가 동시에 처음 스키마를 만들 때 나는 중복 오류(무시해도 되는 것)."""
    return getattr(exc, "pgcode", None) in ("23505", "42P07", "42P06", "42710")


def _pg_pool():
    pool = getattr(_PG_TLS, "pool", None)
    if pool is None:
        pool = {}
        _PG_TLS.pool = pool
    return pool


def pg_schema_for(tenant):
    """매장 아이디 → PostgreSQL 스키마 이름(소문자·영숫자만). 매장마다 저장 공간을 나눈다."""
    t = re.sub(r"[^a-z0-9_]", "_", str(tenant or "").lower())
    return ("ho_t_" + t)[:60]


def pg_sql(sql):
    """SQLite 문법 → PostgreSQL 문법.

    · ? → %s (따옴표 '…' 안의 ? 는 그대로)
    · INSERT OR REPLACE INTO t(cols) VALUES(…) → INSERT … ON CONFLICT(<pk>) DO UPDATE SET …
    · INSERT OR IGNORE  INTO t(cols) VALUES(…) → INSERT … ON CONFLICT DO NOTHING
    · rowid → seq (billing_events 의 BIGSERIAL 순번 열)
    · INTEGER PRIMARY KEY AUTOINCREMENT → SERIAL PRIMARY KEY
    """
    s = str(sql or "")
    out = []
    quote = ""          # '…' 문자열 또는 "…" 식별자 안이면 그 따옴표
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch in ("'", '"'):
            if quote == ch and i + 1 < n and s[i + 1] == ch:
                out.append(ch + ch)
                i += 2
                continue
            if quote in ("", ch):
                quote = "" if quote == ch else ch
            out.append(ch)
            i += 1
            continue
        if ch == "?" and not quote:
            out.append("%s")
            i += 1
            continue
        out.append(ch)
        i += 1
    s = "".join(out)
    if re.search(r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT", s, re.I):
        s = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", "SERIAL PRIMARY KEY", s, flags=re.I)

    def _replace_sql(m):
        table, cols_raw, values = m.group(1), m.group(2), m.group(3)
        cols = [c.strip().strip('"') for c in cols_raw.split(",") if c.strip()]
        pk = PG_PK.get(table.lower()) or (cols[0],)
        sets = [c for c in cols if c not in pk]
        if not sets:
            return "INSERT INTO %s(%s) VALUES%s ON CONFLICT(%s) DO NOTHING" % (
                table, cols_raw, values, ",".join(pk))
        upd = ", ".join("%s=EXCLUDED.%s" % (c, c) for c in sets)
        return "INSERT INTO %s(%s) VALUES%s ON CONFLICT(%s) DO UPDATE SET %s" % (
            table, cols_raw, values, ",".join(pk), upd)

    s = re.sub(r"INSERT\s+OR\s+REPLACE\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)\s*VALUES\s*(\([^)]*\))",
               _replace_sql, s, flags=re.I)
    s = re.sub(r"INSERT\s+OR\s+IGNORE\s+INTO\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)\s*VALUES\s*(\([^)]*\))",
               lambda m: "INSERT INTO %s(%s) VALUES%s ON CONFLICT DO NOTHING" % (
                   m.group(1), m.group(2), m.group(3)), s, flags=re.I)
    s = re.sub(r"\browid\b", "seq", s, flags=re.I)
    return s


def pg_ddl(script):
    """SCHEMA(DDL) → PostgreSQL 용. billing_events 에는 rowid 대신 BIGSERIAL seq 열을 둔다."""
    s = str(script or "")
    s = re.sub(r"(CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+billing_events\s*\(\s*)",
               r"\1seq BIGSERIAL, ", s, count=1, flags=re.I)
    return pg_sql(s)


def pg_split(script):
    return [x.strip() for x in re.split(r";", str(script or "")) if x.strip()]


class PgConn:
    """sqlite3.Connection 처럼 쓰는 PostgreSQL 연결 어댑터 (psycopg2 · RealDictCursor)."""

    db_kind = "postgresql"

    def __init__(self, dsn, tenant=""):
        self.dsn = dsn
        self.tenant = tenant or ""
        self.raw = None
        self.cur = None
        self._in_tx = False
        self._tx_stmts = 0
        self._connect()

    # ── 연결 ──
    def _connect(self):
        psycopg2, extras = _pg_mod()
        raw = psycopg2.connect(self.dsn, connect_timeout=10, cursor_factory=extras.RealDictCursor)
        raw.autocommit = True          # sqlite isolation_level=None 처럼: 문장마다 바로 반영, BEGIN…COMMIT 은 직접
        cur = raw.cursor()
        if self.tenant:
            sch = pg_schema_for(self.tenant)
            try:
                cur.execute('CREATE SCHEMA IF NOT EXISTS "%s"' % sch)
            except Exception as e:
                if not _pg_dup(e):
                    raise
            cur.execute('SET search_path TO "%s"' % sch)
            try:  # 매장 명단(스키마 이름으로는 원래 아이디의 대소문자·하이픈을 알 수 없어 따로 기록)
                cur.execute("CREATE TABLE IF NOT EXISTS public.ho_tenants(tenant TEXT PRIMARY KEY)")
                cur.execute("INSERT INTO public.ho_tenants(tenant) VALUES(%s) ON CONFLICT DO NOTHING",
                            (self.tenant,))
            except Exception:
                pass
        else:
            cur.execute("SET search_path TO public")
        self.raw, self.cur = raw, cur
        self._in_tx = False
        self._tx_stmts = 0

    def _reconnect(self):
        try:
            if self.raw is not None:
                self.raw.close()
        except Exception:
            pass
        self.raw, self.cur = None, None
        self._connect()

    def _cur(self):
        if self.raw is None or self.cur is None or getattr(self.raw, "closed", 0) or getattr(self.cur, "closed", False):
            self._reconnect()
        return self.cur

    # ── sqlite3.Connection 흉내 ──
    def execute(self, sql, params=None):
        text = str(sql or "")
        if re.match(r"^\s*BEGIN\s+IMMEDIATE\s*;?\s*$", text, re.I):
            self._begin_tx()
            return self._cur()
        stmt = pg_sql(text)
        args = tuple(params) if params is not None else None
        for attempt in (0, 1):
            try:
                cur = self._cur()
                cur.execute(stmt, args)
                if self._in_tx:
                    self._tx_stmts += 1
                return cur
            except Exception as e:
                if attempt == 0 and _pg_is_transient(e) and (not self._in_tx or self._tx_stmts == 0):
                    # 아직 아무것도 쓰지 않았다 — Neon 이 끊은 연결이면 다시 연결해 한 번 더
                    retry_tx = self._in_tx
                    self._in_tx = False
                    self._tx_stmts = 0
                    try:
                        self._reconnect()
                        if retry_tx:
                            self._begin_tx()
                    except Exception:
                        pass
                    else:
                        continue
                if _pg_is_transient(e):
                    self._in_tx = False
                    self._tx_stmts = 0
                raise

    def _begin_tx(self):
        """BEGIN IMMEDIATE → BEGIN + advisory lock (동시에 쓰는 다른 워커·기기를 줄 세운다)."""
        for attempt in (0, 1):
            try:
                cur = self._cur()
                cur.execute("BEGIN")
                try:
                    cur.execute("SELECT pg_advisory_xact_lock(%d)" % PG_LOCK_KEY)
                except Exception:
                    try:
                        cur.execute("ROLLBACK")
                    except Exception:
                        pass
                    raise
                self._in_tx = True
                self._tx_stmts = 0
                return
            except Exception as e:
                if attempt == 0 and _pg_is_transient(e):
                    self._reconnect()
                    continue
                raise

    def executescript(self, script):
        stmts = pg_split(pg_ddl(script))
        if not stmts:
            return self._cur()
        try:  # 여러 문장을 한 번에 보내 왕복을 줄인다
            self._cur().execute(";\n".join(stmts))
            return self._cur()
        except Exception as e:
            if not _pg_dup(e):
                raise
        cur = self._cur()
        for stmt in stmts:  # 동시 생성 경쟁이면 하나씩 — 이미 있는 것은 건너뛴다
            try:
                cur.execute(stmt)
            except Exception as e:
                if not _pg_dup(e):
                    raise
        return cur

    def commit(self):
        if not self._in_tx:
            return
        try:
            self._cur().execute("COMMIT")
        finally:
            self._in_tx = False
            self._tx_stmts = 0

    def rollback(self):
        if not self._in_tx:
            return
        try:
            self._cur().execute("ROLLBACK")
        except Exception:
            pass
        finally:
            self._in_tx = False
            self._tx_stmts = 0

    def close(self):
        """연결을 끊지 않고 그 스레드의 풀에 돌려 둔다 — 다음 요청이 이어 쓴다."""
        if self._in_tx:
            self.rollback()
        if self.raw is None or getattr(self.raw, "closed", 0):
            self.raw, self.cur = None, None
            return
        pool = _pg_pool()
        key = (self.dsn, self.tenant)
        if pool.get(key) is not self:
            while len(pool) >= _PG_POOL_MAX:
                _, old = pool.popitem()
                try:
                    old._close_now()
                except Exception:
                    pass
            pool[key] = self

    def _close_now(self):
        try:
            if self.raw is not None:
                self.raw.close()
        except Exception:
            pass
        self.raw, self.cur = None, None
        self._in_tx = False
        self._tx_stmts = 0


def _open_db(tid):
    """매장 아이디 하나에 대한 DB 연결(스레드 안전). db() 와 db_for_tenant() 가 함께 쓴다.

    v20.78 · PC DB 서버가 요청 밖(시작할 때 자동 가져오기)에서도 특정 매장 DB 를 열 수 있게 분리했다.
    """
    tid = str(tid or "")
    if DB_KIND == "postgresql":
        pool = _pg_pool()
        key = (DATABASE_URL, tid)
        conn = pool.get(key)
        if conn is not None and conn.raw is not None and not getattr(conn.raw, "closed", 0) and conn.cur is not None:
            if conn._in_tx:  # 앞선 요청이 정리하지 못한 트랜잭션이 있으면 되돌리고 쓴다
                conn.rollback()
            return conn
        conn = PgConn(DATABASE_URL, tid)
        pool[key] = conn
        return conn
    path = db_path_for(tid)
    os.makedirs(os.path.dirname(path) or DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=8000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def db():
    """요청마다 짧게 쓰는 연결(스레드 안전). 짧은 트랜잭션 + busy_timeout.

    v13 · ?tenant=<매장 아이디> 가 있으면 그 매장 전용 DB 로 붙는다(없으면 기존 단일 DB).
    v20.77 · DATABASE_URL 이 있으면 SQLite 대신 PostgreSQL 에 붙는다(스레드별 연결 재사용).
    """
    return _open_db(tenant_id())


def db_for_tenant(tid):
    """요청 문맥 없이 특정 매장 DB 를 연다(v20.78 · PC DB 서버 시작 시 자동 가져오기)."""
    t = str(tid or "").strip().upper()
    return _open_db(t if TENANT_ARG_RE.match(t) else "")


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def get_state(c, key, default=None):
    row = c.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_state(c, key, value):
    c.execute("INSERT OR REPLACE INTO state(key,value) VALUES(?,?)", (key, str(value)))


def get_rev(c):
    return int(get_state(c, "rev", "0") or 0)


def bump(c):
    """전역 rev +1 (BEGIN IMMEDIATE 안에서만 부른다)."""
    r = get_rev(c) + 1
    set_state(c, "rev", r)
    return r


def put(c, kind, eid, obj, rev):
    c.execute(
        "INSERT INTO entities(kind,id,json,rev) VALUES(?,?,?,?) "
        "ON CONFLICT(kind,id) DO UPDATE SET json=excluded.json, rev=excluded.rev",
        (kind, str(eid), dumps(obj), rev),
    )
    c.execute("DELETE FROM tombstones WHERE kind=? AND id=?", (kind, str(eid)))


def drop(c, kind, eid, rev):
    c.execute("DELETE FROM entities WHERE kind=? AND id=?", (kind, str(eid)))
    c.execute(
        "INSERT INTO tombstones(kind,id,rev) VALUES(?,?,?) "
        "ON CONFLICT(kind,id) DO UPDATE SET rev=excluded.rev",
        (kind, str(eid), rev),
    )


def find(c, kind, eid):
    row = c.execute("SELECT json FROM entities WHERE kind=? AND id=?", (kind, str(eid))).fetchone()
    return json.loads(row["json"]) if row else None


def all_of(c, kind):
    return [json.loads(r["json"]) for r in c.execute(
        "SELECT json FROM entities WHERE kind=? ORDER BY id", (kind,))]


def seeded(c):
    return (get_state(c, "seeded", "0") == "1")


def out_rows(kind, rows):
    """응답에 내보내는 레코드 — 지점은 항상 license 가 채워진 모습으로 나간다."""
    if kind != "stores":
        return rows
    return [ensure_license(r) for r in rows]


def _is_guest_req():
    """v20.87 · 손님 QR 화면(?guest=1 → api 호출에 guest=1)은 PIN 동기화 레코드를 받지 않는다."""
    try:
        return str(request.args.get("guest") or "").strip().lower() in ("1", "true", "yes")
    except Exception:
        return False


# v21.12 · M-1 — 손님 응답 화이트리스트(허용 목록)
GUEST_META_PUBLIC_IDS = ("hqPromo", "promoLanding")      # 회사 홍보 — 공개 문구
GUEST_META_SEQ_KEYS = ("id", "day", "seq")               # 매장 주문번호 진행값 레코드의 키 전부
GUEST_LICENSE_PRIVATE_KEYS = ("ownerName", "ownerPhone", "depositName")


def _guest_meta_hide(rows, store_ids=None):
    """손님 응답 meta — v21.12 · M-1 부터 블랙리스트(pins·prepaid 제외) 대신 **화이트리스트**만 통과한다.

    손님 화면에 꼭 필요한 공개 레코드만 내려보낸다:
      · 매장 주문번호 진행값(meta id = 매장 id · {id,day,seq} 뿐인 레코드) — 손님 주문번호 표시에 필요
      · 회사 홍보(hqPromo · promoLanding) — 공개 문구
    hqAccounts(평문 PIN)·pinhint·devices·lockcfg·pins·prepaid·cadj·merge_* 등 민감 키는 전부 차단한다."""
    ids = set(store_ids or ())
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        mid = str(r.get("id") or "")
        if mid in GUEST_META_PUBLIC_IDS:
            out.append(r)
        elif mid in ids and set(r.keys()) <= set(GUEST_META_SEQ_KEYS):
            out.append(r)
    return out


def _guest_store_hide(rows):
    """v21.12 · M-1 — 손님 응답 매장의 license 에서 대표 이름·전화·입금자명 같은 개인·정산 정보를 지운다."""
    out = []
    for r in rows:
        if isinstance(r, dict) and isinstance(r.get("license"), dict):
            r = dict(r)
            lic = dict(r["license"])
            for k in GUEST_LICENSE_PRIVATE_KEYS:
                if k in lic:
                    lic[k] = ""
            r["license"] = lic
        out.append(r)
    return out


def snapshot(c, since=None, guest=False):
    """전체 상태(또는 since 이후 바뀐 것만). 현재 시각·난수를 넣지 않는다.

    v20.87 · guest=True(손님 QR 요청)면 meta id='pins' 를 빼고 내려보낸다."""
    cur_rev = get_rev(c)
    out = {"rev": cur_rev}
    guest_stores = set()
    if guest:
        try:
            guest_stores = set(str(s.get("id") or "") for s in all_of(c, "stores"))
        except Exception:   # pragma: no cover
            guest_stores = set()
    if since is not None:
        try:
            if int(since) > cur_rev:
                since = None
        except (TypeError, ValueError):
            since = None
    if since is None:
        out["full"] = True
        out["seeded"] = seeded(c)
        for kind in KINDS:
            rows = out_rows(kind, all_of(c, kind))
            if guest and kind == "stores":
                rows = _guest_store_hide(rows)             # v21.12 · M-1
            if guest and kind == "meta":
                rows = _guest_meta_hide(rows, guest_stores)  # v21.12 · M-1 화이트리스트
            out[kind] = rows
        out["deleted"] = []
    else:
        out["full"] = False
        since = int(since)
        for kind in KINDS:
            rows = out_rows(kind, [json.loads(r["json"]) for r in c.execute(
                "SELECT json FROM entities WHERE kind=? AND rev>? ORDER BY id", (kind, since))])
            if guest and kind == "stores":
                rows = _guest_store_hide(rows)             # v21.12 · M-1
            if guest and kind == "meta":
                rows = _guest_meta_hide(rows, guest_stores)  # v21.12 · M-1 화이트리스트
            out[kind] = rows
        out["deleted"] = [{"kind": r["kind"], "id": r["id"]} for r in c.execute(
            "SELECT kind,id FROM tombstones WHERE rev>? ORDER BY kind,id", (since,))]
    return out


def reply_dict(c, rev, saved=None):
    """변경 라우트 공통 응답 본문 — 최신 rev + (since 를 줬으면) 바뀐 것만."""
    since = request.args.get("since")
    out = {"ok": True, "rev": rev, "saved": saved or []}
    try:
        out["data"] = snapshot(c, None if since in (None, "") else int(since), guest=_is_guest_req())
    except (TypeError, ValueError):
        out["data"] = snapshot(c, guest=_is_guest_req())
    return out


def reply(c, rev, saved=None, **extra):
    out = reply_dict(c, rev, saved)
    out.update(extra)
    return jsonify(out)


def body():
    d = request.get_json(silent=True)
    if isinstance(d, dict):
        return d
    try:  # 폼/텍스트로 온 경우도 받아 준다
        raw = request.get_data(as_text=True) or ""
        d = json.loads(raw) if raw.strip() else {}
    except Exception:
        d = {}
    return d if isinstance(d, dict) else {}


def uid(prefix):
    return "%s_%s" % (prefix, uuid.uuid4().hex[:12])


class ApiError(Exception):
    """라우트 안에서 검증 실패를 알릴 때(트랜잭션은 롤백된다)."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


# ────────────────────────────────────────────────────────
# v12 · 가맹점 라이선스(본사 승인)
#   각 지점(store)은 license = {status, planName, maxTables, monthlyFee, expiresAt,
#                              ownerName, ownerPhone, storeCode, lastPaidAt, depositName}
#   를 갖는다. 저장된 값이 정본이고, 빠진 항목만 지점 정보에서 기본값을 채운다.
#   GET /api/load 는 여전히 결정론적이다 — 만료 판단("지금")은 화면과 쓰기 라우트에서만 한다.
# ────────────────────────────────────────────────────────
LICENSE_STATUSES = ("approved", "pending", "suspended")
SEED_STORE_CODES = {"s1": "HS-1001", "s2": "HS-1002", "s3": "HS-1003"}
DEFAULT_LICENSE_FEE = 33000
LICENSE_TERM_DAYS = 30
BILLING_KEEP = 500
BILLING_TYPES = {
    "register": "가입 신청",
    "approve": "본사 승인",
    "suspend": "이용 정지",
    "pending": "승인 대기",
    "webhook": "입금 자동 승인",
    "underpaid": "입금액 부족",
    "unmatched": "미매칭 입금",
}


def _today():
    return datetime.now().strftime("%Y-%m-%d")


def _date_plus(base, days):
    """'YYYY-MM-DD' + 일수 → 'YYYY-MM-DD' (형식이 틀리면 오늘부터)."""
    try:
        d = datetime.strptime(str(base or "")[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        d = datetime.now().date()
    try:
        n = int(days)
    except (TypeError, ValueError):
        n = LICENSE_TERM_DAYS
    return (d + timedelta(days=n)).strftime("%Y-%m-%d")


def _store_code_from_id(sid):
    """id 로 만드는 고정 매장코드(예전에 저장된 지점도 늘 같은 코드가 나온다)."""
    h = 0
    for ch in str(sid or "s"):
        h = (h * 131 + ord(ch)) % 10000
    return "HS-%04d" % (1000 + h % 9000)


def license_defaults(st):
    st = st or {}
    name = str(st.get("name") or st.get("short") or "가게")
    try:
        fee_year = int(st.get("fee") or 0)
    except (TypeError, ValueError):
        fee_year = 0
    try:
        tables = int(st.get("tables") or 20)   # v21.00 · 기본 테이블 수 20 (저장된 tables 값이 있으면 그대로)
    except (TypeError, ValueError):
        tables = 20
    sid = str(st.get("id") or "")
    return {
        "status": "approved",
        "planName": str(st.get("plan") or "연간 이용"),
        "maxTables": max(1, min(60, tables)),
        "monthlyFee": (fee_year // 12) if fee_year >= 12 else DEFAULT_LICENSE_FEE,
        "expiresAt": "2027-12-31" if sid in SEED_STORE_CODES else "",
        "ownerName": "",
        "ownerPhone": "",
        "storeCode": SEED_STORE_CODES.get(sid) or _store_code_from_id(sid),
        "lastPaidAt": "",
        "depositName": re.sub(r"\s+", "", name),
    }


def ensure_license(st):
    """지점 레코드 사본에 license 를 채워 돌려준다(저장된 값 우선 · 현재 시각 비교 없음)."""
    base = license_defaults(st)
    raw = st.get("license") if isinstance(st, dict) else None
    out = dict(base)
    if isinstance(raw, dict):
        for k in base:
            v = raw.get(k)
            if v is None:
                continue
            if isinstance(v, str) and not v.strip():
                continue
            out[k] = v
        status = str(raw.get("status") or "").strip().lower()
        out["status"] = status if status in LICENSE_STATUSES else base["status"]
        # 만료일·최근 입금일은 "비어 있음" 자체가 뜻이 있다(승인 전 매장) — 빈 값도 그대로 존중한다
        for k in ("expiresAt", "lastPaidAt"):
            if k in raw:
                out[k] = str(raw.get(k) or "")
    for k in ("maxTables", "monthlyFee"):
        try:
            out[k] = int(out[k])
        except (TypeError, ValueError):
            out[k] = base[k]
    out["maxTables"] = max(1, min(60, out["maxTables"]))
    out["monthlyFee"] = max(0, out["monthlyFee"])
    out["storeCode"] = str(out.get("storeCode") or base["storeCode"]).strip().upper()
    out["expiresAt"] = str(out.get("expiresAt") or "").strip()[:10]
    for k in ("planName", "ownerName", "ownerPhone", "depositName", "lastPaidAt"):
        out[k] = str(out.get(k) or "")
    rec = dict(st or {})
    rec["license"] = out
    return rec


def license_state(st, today=None):
    """approved · pending · suspended · expired 중 하나(만료 = 승인됐지만 날짜가 지난 상태)."""
    lic = ensure_license(st)["license"]
    if lic["status"] == "pending":
        return "pending"
    if lic["status"] == "suspended":
        return "suspended"
    exp = lic.get("expiresAt") or ""
    if exp and exp < (today or _today()):
        return "expired"
    return "approved"


def new_store_code(used):
    """HS-4821 같은 고유 매장코드."""
    used = {str(u).upper() for u in (used or set())}
    for _ in range(300):
        code = "HS-%04d" % random.randint(1000, 9999)
        if code not in used:
            return code
    n = 1000 + len(used)
    while ("HS-%04d" % n) in used:
        n += 1
    return "HS-%04d" % n


def find_store_by_code(c, code):
    want = str(code or "").strip().upper()
    if not want:
        return None
    for st in all_of(c, "stores"):
        if str(ensure_license(st)["license"]["storeCode"]).upper() == want:
            return st
    return None


def _norm_name(v):
    return re.sub(r"\s+", "", str(v or "")).lower()


def find_store_by_deposit(c, deposit):
    """입금자명으로 매장 찾기 — 대기 → 만료 → 정지 → 이용중 순으로 먼저 맞는 곳."""
    want = _norm_name(deposit)
    if not want:
        return None
    rank = {"pending": 0, "expired": 1, "suspended": 2, "approved": 3}
    best, best_rank = None, 9
    for st in all_of(c, "stores"):
        lic = ensure_license(st)["license"]
        if _norm_name(st.get("name")) == want or _norm_name(lic.get("depositName")) == want:
            r = rank.get(license_state(st), 3)
            if r < best_rank:
                best, best_rank = st, r
    return best


# ── 결제/승인 로그(billing_events) ──
def _insert_billing_row(c, ev):
    c.execute(
        "INSERT OR REPLACE INTO billing_events(id,at,type,store_id,store_code,store_name,"
        "deposit_name,amount,method,status,expires_at,note,source,dedupe) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (str(ev.get("id") or uid("be")), str(ev.get("at") or now_iso()),
         str(ev.get("type") or "event"), str(ev.get("storeId") or ""),
         str(ev.get("storeCode") or ""), str(ev.get("storeName") or ""),
         str(ev.get("depositName") or ""), int(ev.get("amount") or 0),
         str(ev.get("method") or ""), str(ev.get("status") or ""),
         str(ev.get("expiresAt") or ""), str(ev.get("note") or ""),
         str(ev.get("source") or ""), str(ev.get("dedupe") or "")))


def log_billing(c, **fields):
    """결제·승인 이력 한 건 기록(호출한 트랜잭션 안). 오래된 것은 500건만 남긴다."""
    ev = {
        "id": uid("be"),
        "at": now_iso(),
        "type": str(fields.get("type") or "event"),
        "storeId": str(fields.get("storeId") or ""),
        "storeCode": str(fields.get("storeCode") or ""),
        "storeName": str(fields.get("storeName") or ""),
        "depositName": str(fields.get("depositName") or ""),
        "amount": int(fields.get("amount") or 0),
        "method": str(fields.get("method") or ""),
        "status": str(fields.get("status") or ""),
        "expiresAt": str(fields.get("expiresAt") or ""),
        "note": str(fields.get("note") or ""),
        "source": str(fields.get("source") or ""),
        "dedupe": str(fields.get("dedupe") or ""),
    }
    _insert_billing_row(c, ev)
    c.execute("DELETE FROM billing_events WHERE id NOT IN "
              "(SELECT id FROM billing_events ORDER BY at DESC, rowid DESC LIMIT ?)",
              (BILLING_KEEP,))
    return ev


def billing_events_list(c, limit=50):
    try:
        limit = max(1, min(BILLING_KEEP, int(limit)))
    except (TypeError, ValueError):
        limit = 50
    rows = c.execute("SELECT * FROM billing_events ORDER BY at DESC, rowid DESC LIMIT ?",
                     (limit,)).fetchall()
    out = []
    for r in rows:
        out.append({
            "id": r["id"], "at": r["at"], "type": r["type"],
            "storeId": r["store_id"], "storeCode": r["store_code"],
            "storeName": r["store_name"], "depositName": r["deposit_name"],
            "amount": r["amount"], "method": r["method"], "status": r["status"],
            "expiresAt": r["expires_at"], "note": r["note"], "source": r["source"],
        })
    return out


def tenant_kpi(c):
    k = {"total": 0, "approved": 0, "pending": 0, "suspended": 0, "expired": 0,
         "blocked": 0, "mrr": 0, "tables": 0}
    for st in all_of(c, "stores"):
        lic = ensure_license(st)["license"]
        state = license_state(st)
        k["total"] += 1
        k["tables"] += int(lic.get("maxTables") or 0)
        if state == "approved":
            k["approved"] += 1
            k["mrr"] += int(lic.get("monthlyFee") or 0)
        elif state == "expired":
            k["expired"] += 1
        elif state == "pending":
            k["pending"] += 1
        else:
            k["suspended"] += 1
    k["blocked"] = k["pending"] + k["suspended"] + k["expired"]
    return k


# ────────────────────────────────────────────────────────────
# 시드 (데모 데이터) — index.html 의 seedData() 와 같은 구성
# ────────────────────────────────────────────────────────────
def _iso(dt):
    return dt.astimezone().isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _seed_lines(total):
    """정산 항목 내역(데모) — 금액과 맞는 구성만."""
    best, best_score = None, 1e9
    for a in range(6):
        for b in range(8):
            for cc in range(8):
                if 9000 * a + 5000 * b + 1000 * cc == total and (a + b + cc) >= 1:
                    n, sc = a + b + cc, abs(a + b + cc - 4)
                    if sc < best_score:
                        best_score, best = sc, (a, b, cc)
    if not best:
        return [{"name": "정산 금액", "qty": 1, "price": total}]
    out = []
    if best[0]:
        out.append({"name": "김치찌개", "qty": best[0], "price": 9000})
    if best[1]:
        out.append({"name": "소주", "qty": best[1], "price": 5000})
    if best[2]:
        out.append({"name": "공기밥", "qty": best[2], "price": 1000})
    return out


def seed_db(c, rev=0):
    """DB 가 비어 있을 때 한 번만 넣는 데모 데이터(지점 3 · 메뉴 16 · 주문 등).

    rev 는 이 시드를 넣은 변경 번호 — 리셋으로 다시 넣을 때는 현재 rev 를 주어
    다른 기기의 /api/sync 가 바뀐 것을 받아 갈 수 있게 한다.
    """
    now = datetime.now().astimezone()
    today = now.strftime("%Y-%m-%d")

    def at(min_ago):
        return _iso(now - timedelta(minutes=min_ago))

    def day_ago(d, h, mi):
        x = (now - timedelta(days=d)).replace(hour=h, minute=mi, second=0, microsecond=0)
        return _iso(x)

    price_of = {m["id"]: (m.get("name"), int(m.get("price") or 0)) for m in SEED_MENUS}

    def it(mid, q):
        nm, pr = price_of.get(mid, (mid, 0))
        return {"mid": mid, "name": nm, "price": pr, "qty": q}

    for st in SEED_STORES:
        put(c, "stores", st["id"], ensure_license(st), rev)
    for m in SEED_MENUS:
        put(c, "menus", m["id"], m, rev)

    if os.environ.get("NO_DEMO_ORDERS") == "1" or os.environ.get("RENDER"):
        for st in SEED_STORES:
            c.execute(
                "INSERT OR IGNORE INTO entities(kind,id,json,rev) VALUES(?,?,?,?)",
                ("meta", str(st["id"]), dumps({"id": st["id"], "day": today, "seq": 0}), rev),
            )
        set_state(c, "seeded", "1")
        mark_seed_ids(c)
        return

    orders = [
        ("ord_s1_12", "s1", 5, 12, [it("m1", 2), it("m5", 2), it("m9", 1)], "덜 맵게 부탁드려요", at(9), None, "qr"),
        ("ord_s1_13", "s1", 2, 13, [it("m4", 1), it("m5", 1), it("m9", 2)], "", at(6), None, "voice"),
        ("ord_s1_14", "s1", 7, 14, [it("m7", 1), it("m7", 2)], "막걸리 먼저 주세요", at(2), None, "qr"),
        ("ord_s1_9", "s1", 4, 9, [it("m9", 1), it("m7", 3)], "", at(31), at(25), "qr"),
        ("ord_s1_10", "s1", 1, 10, [it("m3", 1), it("m5", 1), it("m9", 1)], "", at(22), at(15), "qr"),
        ("ord_s1_11", "s1", 3, 11, [it("m2", 2), it("m6", 1), it("m9", 2)], "수저 3개 주세요", at(18), at(11), "qr"),
        ("ord_s1_8", "s1", 6, 8, [it("m1", 1), it("m5", 1)], "", at(41), at(34), "qr"),
        ("ord_s2_3", "s2", 2, 4, [it("m1", 1), it("m9", 1)], "", at(3), None, "qr"),
        ("ord_s2_2", "s2", 5, 3, [it("m4", 2), it("m7", 2)], "", at(26), at(19), "qr"),
        ("ord_s3_1", "s3", 1, 1, [it("m7", 1), it("m7", 1)], "처음 방문했어요", at(4), None, "qr"),
    ]
    for oid, store, table, no, items, memo, created, confirmed, src in orders:
        put(c, "orders", oid, {
            "id": oid, "storeId": store, "table": table, "no": no, "items": items,
            "memo": memo or "", "createdAt": created, "confirmedAt": confirmed, "source": src,
        }, rev)

    extras = [
        ("ext_s1_a", "s1", 3, "공기밥", 1000, 2, 9),
        ("ext_s1_b", "s1", 3, "사이다", 2000, 1, 7),
        ("ext_s1_c", "s1", 6, "소주", 5000, 1, 20),
        ("ext_s2_a", "s2", 5, "공기밥", 1000, 2, 14),
    ]
    for eid, store, table, name, price, qty, min_ago in extras:
        put(c, "extras", eid, {
            "id": eid, "storeId": store, "table": table, "name": name,
            "price": price, "qty": qty, "at": at(min_ago),
        }, rev)

    for sid, seq in (("s1", 14), ("s2", 4), ("s3", 1)):
        c.execute(
            "INSERT OR IGNORE INTO entities(kind,id,json,rev) VALUES(?,?,?,?)",
            ("meta", str(sid), dumps({"id": sid, "day": today, "seq": seq}), rev),
        )

    settles = [
        ("stl_1", "s1", 8, 34000, at(95), "카드"),
        ("stl_2", "s1", 6, 22000, at(150), "현금"),
        ("stl_3", "s2", 3, 28000, at(70), "카드"),
        ("stl_4", "s1", 2, 41000, day_ago(1, 19, 40), "카드"),
        ("stl_5", "s1", 5, 27000, day_ago(1, 20, 15), "현금"),
        ("stl_6", "s1", 7, 63000, day_ago(1, 21, 5), "카드"),
        ("stl_7", "s2", 1, 19000, day_ago(1, 13, 10), "카드"),
        ("stl_8", "s1", 3, 52000, day_ago(2, 19, 20), "카드"),
        ("stl_9", "s1", 4, 33000, day_ago(2, 20, 40), "현금"),
        ("stl_10", "s1", 1, 88000, day_ago(3, 19, 0), "카드"),
        ("stl_11", "s1", 6, 24000, day_ago(3, 12, 30), "카드"),
        ("stl_12", "s1", 8, 47000, day_ago(5, 19, 50), "카드"),
        ("stl_13", "s1", 2, 71000, day_ago(5, 20, 30), "카드"),
        ("stl_14", "s1", 5, 26000, day_ago(5, 21, 10), "현금"),
        ("stl_15", "s1", 7, 39000, day_ago(8, 19, 15), "카드"),
        ("stl_16", "s1", 3, 58000, day_ago(8, 20, 25), "카드"),
        ("stl_17", "s1", 1, 66000, day_ago(12, 19, 35), "카드"),
        ("stl_18", "s1", 4, 31000, day_ago(12, 20, 5), "현금"),
        ("stl_19", "s1", 6, 44000, day_ago(20, 19, 45), "카드"),
        ("stl_20", "s2", 2, 51000, day_ago(34, 13, 20), "카드"),
    ]
    for sid, store, table, total, when, method in settles:
        lines = _seed_lines(total)
        put(c, "settles", sid, {
            "id": sid, "storeId": store, "table": table, "total": total,
            "count": sum(l["qty"] for l in lines), "lines": lines,
            "at": when, "method": method,
        }, rev)

    set_state(c, "seeded", "1")
    mark_seed_ids(c)


def mark_seed_ids(c):
    """시드 직후의 항목 id 를 적어 둔다 — '아직 데모 그대로인 DB'인지 정확히 가리는 데 쓴다(v20.78)."""
    ids = {}
    for kind in ("stores", "menus", "orders", "extras", "settles", "meta"):
        ids[kind] = [str(r["id"]) for r in c.execute(
            "SELECT id FROM entities WHERE kind=?", (kind,)).fetchall()]
    set_state(c, "seed_ids", dumps(ids))


def init_db(conn=None, tid=None):
    own = conn is None
    c = conn or _open_db(tid if tid is not None else tenant_id())
    try:
        # v20.77 · PostgreSQL 은 첫 한 번만 테이블을 만들고, 다음 요청부터는 DDL 를 건너뛴다
        key = (DATABASE_URL, (tid if tid is not None else tenant_id()).upper()) if DB_KIND == "postgresql" else None
        if key is None or key not in _PG_SCHEMA_READY:
            c.executescript(SCHEMA)
            if key is not None:
                _PG_SCHEMA_READY.add(key)
        if get_state(c, "rev") is None:
            set_state(c, "rev", 0)
        if not seeded(c):
            c.execute("BEGIN IMMEDIATE")
            try:
                if not seeded(c) and not c.execute("SELECT 1 FROM entities LIMIT 1").fetchone():
                    seed_db(c, 1)
                    set_state(c, "rev", max(1, get_rev(c)))
                c.commit()
            except Exception:
                c.rollback()
                raise
    finally:
        if own:
            c.close()


# ────────────────────────────────────────────────────────────
# 주문번호(지점별 · 날짜별)
# ────────────────────────────────────────────────────────────
def next_no(c, store_id):
    today = datetime.now().strftime("%Y-%m-%d")
    m = find(c, "meta", store_id) or {"id": store_id, "day": today, "seq": 0}
    if m.get("day") != today:
        m = {"id": store_id, "day": today, "seq": 0}
    m["seq"] = int(m.get("seq") or 0) + 1
    return m


def unique_order_no(c, rec, rev=0):
    """여러 기기가 동시에 주문해도 주문번호가 겹치지 않게 같은 날·같은 지점에서 비켜 준다."""
    try:
        no = int(rec.get("no") or 0)
    except (TypeError, ValueError):
        return rec
    day = str(rec.get("createdAt") or "")[:10]
    used = set()
    for o in all_of(c, "orders"):
        if o.get("id") == rec.get("id"):
            continue
        if o.get("storeId") != rec.get("storeId"):
            continue
        if day and str(o.get("createdAt") or "")[:10] != day:
            continue
        try:
            used.add(int(o.get("no") or 0))
        except (TypeError, ValueError):
            pass
    if no <= 0 or no in used:
        no = (max(used) + 1) if used else 1
        rec["no"] = no
    store_id = str(rec.get("storeId") or "")
    m = find(c, "meta", store_id)
    if isinstance(m, dict) and int(m.get("seq") or 0) < no:
        m["seq"] = no
        put(c, "meta", str(m.get("id") or store_id), m, rev)
    return rec


def _dev_list_merge(cur_list, new_list):
    """기기 등록부(meta id='devices')를 devId 별로 합친다.

    v20.58 · 여러 기기가 각자 자기 기록만 담아 목록 전체를 올려도 서로 덮어쓰지 않게
      · 같은 devId 는 lastAt(없으면 at)이 더 최신인 기록을 바탕으로 삼고
      · 관리자의 강제 해제/해제 풀기는 revAt(또는 revokedAt)이 더 늦은 결정을,
        닉네임 수정은 nameAt 이 더 늦은 쪽을 남긴다.
      · pinHash/pinLen 처럼 최신 기록에 없으면 다른 쪽 값을 살린다.
    """
    def _last(x):
        return str(x.get("lastAt") or x.get("at") or "")

    def _revkey(x):
        return str(x.get("revAt") or x.get("revokedAt") or "")

    out = {}
    order = []
    for d in (cur_list or []):
        if isinstance(d, dict) and d.get("devId"):
            k = str(d["devId"])
            if k not in out:
                order.append(k)
            out[k] = dict(d)
    for n in (new_list or []):
        if not isinstance(n, dict) or not n.get("devId"):
            continue
        k = str(n["devId"])
        c = out.get(k)
        if c is None:
            out[k] = dict(n)
            order.append(k)
            continue
        base, other = (n, c) if _last(n) >= _last(c) else (c, n)
        m = dict(base)
        # 처음 등록된 시각(at)은 더 이른 값을 남긴다
        ats = [str(x.get("at")) for x in (c, n) if x.get("at")]
        if ats:
            m["at"] = min(ats)
        # 관리자의 강제 해제 / 해제 풀기 — 더 늦은 결정이 이긴다
        if _revkey(c) or _revkey(n):
            win = n if _revkey(n) >= _revkey(c) else c
            m["revoked"] = bool(win.get("revoked"))
            m["revokedAt"] = win.get("revokedAt") or ""
            m["revAt"] = win.get("revAt") or win.get("revokedAt") or ""
        elif c.get("revoked") or n.get("revoked"):
            # 옛 기록 호환 — 어느 한쪽이라도 해제 상태면 해제 유지
            m["revoked"] = True
            m["revokedAt"] = c.get("revokedAt") or n.get("revokedAt") or ""
        else:
            m["revoked"] = False
            m["revokedAt"] = m.get("revokedAt") or ""
        # 관리자의 닉네임 수정 — nameAt 이 더 늦은 쪽
        na_c, na_n = str(c.get("nameAt") or ""), str(n.get("nameAt") or "")
        if na_c or na_n:
            win = n if na_n >= na_c else c
            if win.get("name"):
                m["name"] = win.get("name")
            m["nameAt"] = win.get("nameAt") or ""
        for fld in ("pinHash", "pinLen"):
            if not m.get(fld) and other.get(fld):
                m[fld] = other.get(fld)
        out[k] = m
    lst = [out[k] for k in order if k in out]
    lst.sort(key=_last, reverse=True)
    return lst[:40]


def _hq_accounts_merge(cur, new):
    """v20.60 · 본사 어드민 계정부(meta id='hqAccounts') 합치기.

    · master(본사 어드민 마스터 계정)는 masterAt 이 더 늦은 쪽을 남긴다.
    · accounts(가맹점 관리자 계정)는 code 별로 합치고, 계정마다 updatedAt 이 더 늦은 쪽을 남긴다.
    """
    def _t(x):
        return str((x or {}).get("updatedAt") or (x or {}).get("at") or "")

    out = dict(new or {})
    out["id"] = "hqAccounts"
    cm = cur.get("master") if isinstance(cur.get("master"), dict) else None
    nm = out.get("master") if isinstance(out.get("master"), dict) else None
    if cm or nm:
        if not nm:
            out["master"] = dict(cm)
        elif not cm:
            out["master"] = dict(nm)
        else:
            out["master"] = dict(nm if str(nm.get("masterAt") or "") >= str(cm.get("masterAt") or "") else cm)
    accs = {}
    order = []
    for src in ((cur.get("accounts") or []), (out.get("accounts") or [])):
        for a in (src or []):
            if not isinstance(a, dict):
                continue
            code = str(a.get("code") or "").upper()
            if not code:
                continue
            if code not in accs:
                accs[code] = dict(a)
                order.append(code)
                continue
            base = accs[code]
            win = dict(a if _t(a) >= _t(base) else base)
            for fld in ("adminId", "pin", "storeId", "storeName", "status", "at", "lastLoginAt"):
                if not win.get(fld) and (base.get(fld) or a.get(fld)):
                    win[fld] = base.get(fld) or a.get(fld)
            accs[code] = win
    out["accounts"] = [accs[k] for k in order]
    return out


def _pins_merge(cur, new):
    """v20.87 · 관리자·카운터 PIN 동기화 레코드(meta id='pins') 합치기.

    { id:'pins', adminPin, counterPin, updatedAt } — updatedAt 이 더 늦은 쪽이 이기고,
    한쪽에만 있는 PIN 값(예전 레코드의 admin/counter 키 포함)은 비어 있지 않으면 보충한다."""
    cur = cur if isinstance(cur, dict) else {}
    new = new if isinstance(new, dict) else {}

    def _t(x):
        return str(x.get("updatedAt") or "")

    win, lose = (new, cur) if _t(new) >= _t(cur) else (cur, new)
    out = {"id": "pins"}
    for key, old in (("adminPin", "admin"), ("counterPin", "counter")):
        v = win.get(key) or win.get(old) or lose.get(key) or lose.get(old)
        if isinstance(v, str) and v:
            out[key] = v
    t = _t(win) or _t(lose)
    if t:
        out["updatedAt"] = t
    return out


def _prepaid_merge(cur, new):
    """v20.96 · 선결제 고객 레코드(meta kind='prepaid') 합치기.

    두 기기가 각자 다른 충전·차감을 올려도 이력이 덮어써져 사라지지 않도록 history 를 합집합으로 모으고
    잔액(balance)을 이력에서 다시 계산한다(충전 합 − 차감 합). 이력이 없으면 지금처럼 새 값을 그대로 쓴다.
    """
    cur = cur if isinstance(cur, dict) else {}
    new = new if isinstance(new, dict) else {}

    def _t(x):
        return str((x or {}).get("updatedAt") or (x or {}).get("createdAt") or "")

    base = new if _t(new) >= _t(cur) else cur
    other = cur if base is new else new
    out = dict(base)
    for fld in ("name", "phone", "memo", "storeId", "createdAt"):
        if not out.get(fld) and other.get(fld):
            out[fld] = other.get(fld)
    out["id"] = str(new.get("id") or cur.get("id") or out.get("id") or "")
    out["kind"] = "prepaid"

    def _hk(h):
        try:
            amt = int(h.get("amount") or 0)
        except (TypeError, ValueError):
            amt = 0
        return (str(h.get("at") or ""), str(h.get("type") or ""), amt,
                str(h.get("settleId") or ""), str(h.get("table") or ""))

    hist = {}
    for src in (cur.get("history") or [], new.get("history") or []):
        if not isinstance(src, list):
            continue
        for h in src:
            if isinstance(h, dict) and h.get("at"):
                k = _hk(h)
                if k not in hist:
                    hist[k] = dict(h)
    if hist:
        lst = sorted(hist.values(), key=lambda h: str(h.get("at") or ""))
        bal = 0
        for h in lst:
            try:
                amt = int(h.get("amount") or 0)
            except (TypeError, ValueError):
                amt = 0
            if str(h.get("type") or "") == "use":
                bal -= amt
            else:
                bal += amt
            h["balanceAfter"] = bal
        out["history"] = lst
        out["balance"] = bal
    return out


def merge_meta(c, rec):
    """주문번호 진행값은 뒤로 가지 않게(여러 기기가 동시에 올려도 안전하게) 합친다.

    v20.58 · id='devices'(등록 기기 명단)는 기기별로 합쳐서 어느 기기가 올려도
    다른 기기의 기록이 사라지지 않게 한다."""
    cur = find(c, "meta", rec.get("id")) or {}
    out = dict(rec)
    try:
        if cur.get("day") and cur.get("day") == out.get("day"):
            out["seq"] = max(int(cur.get("seq") or 0), int(out.get("seq") or 0))
    except (TypeError, ValueError):
        pass
    if str(rec.get("id") or "") == "devices":
        cur_list = cur.get("list") if isinstance(cur, dict) else None
        new_list = out.get("list") if isinstance(out.get("list"), list) else []
        if isinstance(cur_list, list) or isinstance(out.get("list"), list):
            out["list"] = _dev_list_merge(cur_list if isinstance(cur_list, list) else [], new_list)
    # v20.60 · 본사 어드민 계정(meta id='hqAccounts') — 가맹점 코드별로 합치고, 마스터 계정은 더 늦은 수정이 이긴다
    if str(rec.get("id") or "") == "hqAccounts":
        out = _hq_accounts_merge(cur if isinstance(cur, dict) else {}, out)
    # v20.87 · 관리자·카운터 PIN(meta id='pins') — updatedAt 이 더 늦은 쪽이 이기고, 예전 admin/counter 키도 살린다
    if str(rec.get("id") or "") == "pins":
        out = _pins_merge(cur if isinstance(cur, dict) else {}, out)
    # v20.96 · 선결제 고객(meta kind='prepaid') — history 합집합·잔액 재계산으로 충전/차감 이력이 사라지지 않게
    if str(out.get("kind") or rec.get("kind") or "") == "prepaid":
        out = _prepaid_merge(cur if isinstance(cur, dict) else {}, out)
    return out


# ────────────────────────────────────────────────────────────
# 읽기 라우트
# ────────────────────────────────────────────────────────────
@app.get("/api/load")
def api_load():
    """앱이 페이지를 열 때 한 번 부르는 초기 상태. 결정론적(같은 답)."""
    c = db()
    try:
        init_db(c)
        return jsonify(snapshot(c, guest=_is_guest_req()))
    finally:
        c.close()


@app.get("/api/sync")
def api_sync():
    """폴링용 — ?since=<rev> 이후 바뀐 것만. rev 만 비교해도 된다."""
    c = db()
    try:
        init_db(c)
        guest = _is_guest_req()
        since = request.args.get("since")
        if since in (None, ""):
            return jsonify(snapshot(c, guest=guest))
        try:
            since = int(since)
        except (TypeError, ValueError):
            return jsonify(snapshot(c, guest=guest))
        return jsonify(snapshot(c, since, guest=guest))
    finally:
        c.close()


@app.get("/api/health")
def api_health():
    """서버가 살아 있는지 + 어느 매장 서버인지.

    v5 · 폰 앱의 서버(LocalHallServer)와 같은 필드를 함께 준다 —
    PC 의 자동 찾기(/api/lan-scan)와 화면이 "폰 서버인지 PC 서버인지"를 구분할 수 있다.
    v20.77 · dbType 으로 지금 쓰는 DB 종류(sqlite | postgresql)를 보여 준다(주소·비밀번호는 내보내지 않는다).
    """
    c = db()
    try:
        init_db(c)
        tid = tenant_id()
        db_label = "postgresql" if DB_KIND == "postgresql" else os.path.basename(db_path_for(tid))
        pc = pc_db_state(c)
        return jsonify(ok=True, rev=get_rev(c), db=db_label, dbType=DB_KIND,
                       tenant=tid,
                       entities=c.execute("SELECT COUNT(*) AS n FROM entities").fetchone()["n"],
                       server="python",
                       name="홀주문 SaaS (PC 서버)",
                       hostTenant=tid,
                       tenantExists=True,
                       knownTenants=known_tenants(),
                       allowCreate=True,
                       # v20.78 · PC DB 서버 모드 — 화면이 "내 PC 서버 위인지, 내 PC 가 매장 DB 서버인지"를 안다
                       host=_request_host(),
                       port=_request_port(),
                       local=_host_is_local(_request_hostname()),
                       lanUrl=_lan_url(tid),
                       pcServer={"on": bool(pc.get("on")), "tenant": tid,
                                 "at": str(pc.get("at") or ""), "url": str(pc.get("url") or "")})
    finally:
        c.close()


def known_tenants():
    """이 서버가 이미 쓰고 있는 매장 아이디(tenants/hall_order_<매장>.db 또는 PG 스키마)."""
    out = []
    if DB_KIND == "postgresql":
        try:
            c = db()
            try:
                rows = c.execute("SELECT tenant FROM public.ho_tenants ORDER BY tenant").fetchall()
                out = [str(r["tenant"]) for r in rows if TENANT_ARG_RE.match(str(r["tenant"]))]
            finally:
                c.close()
        except Exception:
            out = []
        return out
    try:
        for f in sorted(os.listdir(TENANT_DIR)):
            if f.startswith("hall_order_") and f.endswith(".db"):
                t = f[len("hall_order_"):-len(".db")]
                if TENANT_ARG_RE.match(t):
                    out.append(t)
    except Exception:
        out = []
    return out


def db_label():
    """로그·헬스에 보여 줄 DB 이름 — PostgreSQL 은 종류만 보여 준다(주소·비밀번호는 내보내지 않는다)."""
    if DB_KIND == "postgresql":
        return "postgresql"
    return DB_PATH


def _lan_ipv4():
    """이 PC 가 공유기에서 받은 LAN 주소(예: 192.168.0.7). 없으면 ''."""
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))   # 실제로 보내지 않고 길만 빌린다
        return s.getsockname()[0]
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return ""
    finally:
        try:
            s.close()
        except Exception:
            pass


def _probe_health(host, port, timeout):
    """그 주소:포트가 홀주문 서버인지 — /api/health 가 {ok:true} 로 답하는지."""
    url = "http://%s:%d/api/health" % (host, port)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read(131072)
        d = json.loads(body.decode("utf-8", "replace"))
        if not isinstance(d, dict) or d.get("ok") is not True:
            return None
        return d
    except Exception:
        return None


def lan_scan(port=8000, timeout=0.35, workers=48, subnet=""):
    """같은 공유기(/24) 안에서 홀주문 서버를 찾는다.

    v5 · PC 크롬의 "🔍 같은 와이파이 폰/PC 서버 자동 찾기"가 부르는 일.
    254개 주소를 48스레드로 동시에 두드리고, /api/health 가 살아 있는 것만 돌려준다.
    subnet 을 주면 그 대역(예: 192.168.0)을 훑는다(다른 공유기 대역·시험용).
    """
    started = time.time()
    ip = _lan_ipv4()
    prefix = str(subnet or "").strip()
    if not prefix and ip:
        prefix = ".".join(ip.split(".")[:3])
    if not prefix:
        return {"ok": False, "error": "이 PC 의 와이파이 주소를 찾지 못했습니다", "servers": []}
    hosts = ["%s.%d" % (prefix, i) for i in range(1, 255)]
    found = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_probe_health, h, port, timeout): h for h in hosts}
        for fut in as_completed(futs):
            host = futs[fut]
            d = None
            try:
                d = fut.result()
            except Exception:
                d = None
            if not d:
                continue
            host_tenant = str(d.get("hostTenant") or d.get("tenant") or "").strip().upper()
            known = d.get("knownTenants")
            if not isinstance(known, list):
                known = []
            found.append({
                "url": "http://%s:%d" % (host, port),
                "host": host,
                "hostTenant": host_tenant,
                "knownTenants": [str(x) for x in known],
                "server": str(d.get("server") or "python"),
                "name": str(d.get("name") or ""),
                "rev": d.get("rev"),
            })
    found.sort(key=lambda x: [int(p) for p in x["host"].split(".")])
    return {
        "ok": True,
        "self": ip,
        "subnet": prefix + ".0/24",
        "port": port,
        "scanned": len(hosts),
        "servers": found,
        "tookMs": int((time.time() - started) * 1000),
    }


LAN_SCAN_CACHE = {"at": 0.0, "key": "", "result": None}


@app.get("/api/lan-scan")
def api_lan_scan():
    """같은 와이파이(공유기) 안의 홀주문 서버(폰 서버·PC 서버)를 찾아 준다. (v5)

    PC 크롬에서 http://localhost:8000/ 을 열고 🔗 → "자동 찾기" 를 누르면 부른다.
    20초 안에 같은 조건으로 다시 부르면 그때 찾은 목록을 그대로 준다(스캔 반복 방지).
    """
    try:
        port = int(request.args.get("port") or os.environ.get("PORT") or 8000)
    except Exception:
        port = 8000
    subnet = str(request.args.get("subnet") or "").strip()
    if subnet and not re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}$", subnet):
        subnet = ""
    key = "%s|%d" % (subnet, port)
    now = time.time()
    cached = LAN_SCAN_CACHE.get("result")
    if cached and LAN_SCAN_CACHE.get("key") == key and (now - float(LAN_SCAN_CACHE.get("at") or 0)) < 20:
        out = dict(cached)
        out["cached"] = True
        return jsonify(out)
    result = lan_scan(port=port, subnet=subnet)
    LAN_SCAN_CACHE.update({"at": now, "key": key, "result": result})
    return jsonify(result)


# ────────────────────────────────────────────────────────────
# 쓰기 라우트 공통 실행기
# ────────────────────────────────────────────────────────────
def write(fn):
    """BEGIN IMMEDIATE → rev +1 → fn(c, rev) → COMMIT. 실패하면 통째로 되돌린다.

    v21.12 · fn 이 ApiError 를 던지면 롤백 뒤 그 상태(400/403 등)로 답한다(write_extra 와 동일)."""
    c = db()
    try:
        init_db(c)
        c.execute("BEGIN IMMEDIATE")
        try:
            rev = bump(c)
            saved = fn(c, rev) or []
            body_out = reply_dict(c, rev, saved)
            c.commit()
        except ApiError:
            c.rollback()
            raise
        except Exception:
            c.rollback()
            raise
        return jsonify(body_out)
    except ApiError as e:
        return jsonify(ok=False, error=e.message), e.status
    finally:
        c.close()


def write_extra(fn):
    """write() 와 같지만 fn 이 (saved, extra) 를 돌려주면 응답에 함께 담는다.

    검증 실패는 ApiError 로 알리고 400/404 로 답한다(트랜잭션은 롤백).
    """
    c = db()
    try:
        init_db(c)
        c.execute("BEGIN IMMEDIATE")
        try:
            rev = bump(c)
            result = fn(c, rev)
            if isinstance(result, tuple):
                saved, extra = result
            else:
                saved, extra = (result or []), {}
            c.commit()
        except ApiError:
            c.rollback()
            raise
        except Exception:
            c.rollback()
            raise
        out = reply_dict(c, rev, saved)
        out.update(extra or {})
        return jsonify(out)
    except ApiError as e:
        return jsonify(ok=False, error=e.message), e.status
    finally:
        c.close()


# ────────────────────────────────────────────────────────────
# 주문
# ────────────────────────────────────────────────────────────
@app.post("/api/order")
def api_order():
    """주문 저장(생성·덮어쓰기). {order:{...}} 또는 주문 객체 그대로."""
    d = body()
    o = d.get("order") if isinstance(d.get("order"), dict) else d
    if not isinstance(o, dict) or not (o.get("storeId") or o.get("id")):
        return jsonify(ok=False, error="storeId 또는 order.id 가 필요합니다"), 400
    # v21.12 · H-1·H-2 — 손님(guest) 요청은 id·no 패턴(400) + 기존 주문 소유(테이블·매장) 대조(403)
    role = str(getattr(g, "ho_role", "") or "")
    is_guest = role == "guest"
    gp = getattr(g, "ho_payload", None) if is_guest else None

    def run(c, rev):
        oid = str(o.get("id") or "").strip()
        store_id = str(o.get("storeId") or "")
        cur_ord = find(c, "orders", oid) if oid else None
        if is_guest:
            bad = ho_auth._guest_order_err(gp or {}, o)
            if bad:
                raise ApiError(bad[1], bad[0])
            if isinstance(cur_ord, dict) and not ho_auth._guest_owns_order(gp or {}, cur_ord):
                raise ApiError("이 테이블의 주문이 아닙니다", 403)   # H-2 · 남의 테이블 주문 덮어쓰기 차단
        if not oid:
            meta = next_no(c, store_id)
            put(c, "meta", store_id, meta, rev)
            no = o.get("no") or meta["seq"]
            oid = "ord_%s_%s" % (store_id, no)
            if is_guest and not ho_auth.order_id_ok(oid):         # H-1 · 서버 발급 id 도 패턴 확인
                raise ApiError("주문 id 형식이 올바르지 않습니다", 400)
        else:
            no = o.get("no")
        if is_guest:
            no = ho_auth.order_no_int(no)                         # H-1 · no 는 정수만(이미 검사됨)
        items = o.get("items") or []
        if not isinstance(items, list):
            items = []
        rec = {
            "id": oid,
            "storeId": store_id,
            "table": int(o.get("table") or 1),
            "no": int(no or 0) if str(no or "").isdigit() else no,
            "items": items,
            "memo": o.get("memo") or "",
            "createdAt": o.get("createdAt") or now_iso(),
            "confirmedAt": o.get("confirmedAt"),
            "source": o.get("source") or o.get("src") or "qr",
        }
        if is_guest and isinstance(cur_ord, dict) and cur_ord.get("confirmedAt"):
            rec["confirmedAt"] = cur_ord["confirmedAt"]           # 손님이 '주방 확인'을 되돌리지 못하게 보존
        for k in ("phone", "mergedFrom", "mergedFromTable", "mergedAt", "editedAt",
                  "counterAdjLog", "counterAdjCount", "counterAdjAmount", "counterAdjAt", "editLog",
                  # v20.61 · #9427 직원 이름·손님 기기 고유 ID 도 서버에 그대로 남긴다
                  "staffName", "staffPhone", "devId", "guestDevTag"):
            if o.get(k) not in (None, ""):
                rec[k] = o[k]
        unique_order_no(c, rec, rev)
        put(c, "orders", oid, rec, rev)
        return [{"kind": "orders", "id": oid}]

    return write(run)


@app.post("/api/order/update")
def api_order_update():
    """주문 부분 수정({id, patch}) 또는 통째 덮어쓰기({order})."""
    d = body()
    oid = str(d.get("id") or (d.get("order") or {}).get("id") or "")
    if not oid:
        return jsonify(ok=False, error="id 가 필요합니다"), 400

    def run(c, rev):
        cur = find(c, "orders", oid)
        src = d.get("order") if isinstance(d.get("order"), dict) else None
        patch = d.get("patch") if isinstance(d.get("patch"), dict) else None
        if src is not None:
            rec = dict(src)
        elif patch is not None:
            rec = dict(cur or {"id": oid})
            rec.update(patch)
        else:
            rec = dict(cur or {"id": oid})
            for k, v in d.items():
                if k not in ("id", "patch", "order"):
                    rec[k] = v
        rec["id"] = oid
        if rec.get("items") == [] and not d.get("keep"):
            drop(c, "orders", oid, rev)
            return [{"kind": "orders", "id": oid, "op": "del"}]
        put(c, "orders", oid, rec, rev)
        return [{"kind": "orders", "id": oid}]

    return write(run)


@app.post("/api/order/confirm")
def api_order_confirm():
    """주방 확인(조리 완료). {id, confirmedAt?} — confirmedAt=null 이면 되돌린다."""
    d = body()
    ids = d.get("ids") if isinstance(d.get("ids"), list) else None
    oid = str(d.get("id") or "")
    if not ids and not oid:
        return jsonify(ok=False, error="id 또는 ids 가 필요합니다"), 400
    ids = [oid] if oid else [str(x) for x in ids]

    def run(c, rev):
        saved = []
        for one in ids:
            cur = find(c, "orders", one)
            if not cur:
                continue
            if "confirmedAt" in d:
                cur["confirmedAt"] = d.get("confirmedAt")
            else:
                cur["confirmedAt"] = now_iso()
            put(c, "orders", one, cur, rev)
            saved.append({"kind": "orders", "id": one})
        return saved

    return write(run)


@app.post("/api/order/delete")
def api_order_delete():
    d = body()
    oid = str(d.get("id") or "")
    if not oid:
        return jsonify(ok=False, error="id 가 필요합니다"), 400

    def run(c, rev):
        drop(c, "orders", oid, rev)
        return [{"kind": "orders", "id": oid, "op": "del"}]

    return write(run)


# ────────────────────────────────────────────────────────────
# 카운터 추가 항목
# ────────────────────────────────────────────────────────────
@app.post("/api/extra")
def api_extra():
    d = body()
    x = d.get("extra") if isinstance(d.get("extra"), dict) else d
    if not isinstance(x, dict):
        return jsonify(ok=False, error="extra 가 필요합니다"), 400
    # v20.88 · 0원 추가 항목은 허용하지만 음수(-) 금액은 거부한다
    try:
        if int(x.get("price") or 0) < 0:
            return jsonify(ok=False, error="음수(-) 금액은 저장할 수 없습니다"), 400
    except (TypeError, ValueError):
        return jsonify(ok=False, error="price 가 올바르지 않습니다"), 400

    def run(c, rev):
        xid = str(x.get("id") or "").strip()
        store_id = str(x.get("storeId") or "")
        if not xid:
            xid = uid("ext") if not store_id else "ext_%s_%s" % (store_id, uuid.uuid4().hex[:6])
        rec = {
            "id": xid,
            "storeId": store_id,
            "table": int(x.get("table") or 1),
            "name": x.get("name") or "",
            "price": int(x.get("price") or 0),
            "qty": int(x.get("qty") or 1),
            "at": x.get("at") or now_iso(),
        }
        for k in ("mergedFrom", "mergedFromTable", "mergedAt", "addedAt", "updatedAt", "log"):
            if x.get(k) not in (None, ""):
                rec[k] = x[k]
        if rec["qty"] <= 0:
            drop(c, "extras", xid, rev)
            return [{"kind": "extras", "id": xid, "op": "del"}]
        put(c, "extras", xid, rec, rev)
        return [{"kind": "extras", "id": xid}]

    return write(run)


@app.post("/api/extra/update")
def api_extra_update():
    d = body()
    xid = str(d.get("id") or (d.get("extra") or {}).get("id") or "")
    if not xid:
        return jsonify(ok=False, error="id 가 필요합니다"), 400

    def run(c, rev):
        cur = find(c, "extras", xid)
        src = d.get("extra") if isinstance(d.get("extra"), dict) else None
        if src is not None:
            rec = dict(src)
        else:
            rec = dict(cur or {"id": xid})
            rec.update(d.get("patch") if isinstance(d.get("patch"), dict) else
                       {k: v for k, v in d.items() if k not in ("id", "patch")})
        rec["id"] = xid
        if int(rec.get("qty") or 0) <= 0:
            drop(c, "extras", xid, rev)
            return [{"kind": "extras", "id": xid, "op": "del"}]
        put(c, "extras", xid, rec, rev)
        return [{"kind": "extras", "id": xid}]

    return write(run)


@app.post("/api/extra/delete")
def api_extra_delete():
    d = body()
    xid = str(d.get("id") or "")
    if not xid:
        return jsonify(ok=False, error="id 가 필요합니다"), 400

    def run(c, rev):
        drop(c, "extras", xid, rev)
        return [{"kind": "extras", "id": xid, "op": "del"}]

    return write(run)


# ────────────────────────────────────────────────────────────
# 정산
# ────────────────────────────────────────────────────────────
def settle_total(lines):
    try:
        return sum(int(l.get("price") or 0) * int(l.get("qty") or 0) for l in (lines or []))
    except Exception:
        return 0


@app.post("/api/settle")
def api_settle():
    """정산 기록 1건 저장.

    v20.72 · #10279 나눠 결제(partial:true)는 '테이블을 비우는 정산'이 아니다.
    받은 금액만 기록으로 남기고 테이블의 주문(orders)·추가 항목(extras)은 절대 건드리지 않는다
    — 남은 금액(due = 합계 - 나눠 결제 합)이 테이블에 그대로 남아야 한다.
    그래서 partial/partialPaid/consumedBy 같은 표시도 저장할 때 버리지 않고 그대로 보존한다.
    (예전에는 화이트리스트에 없어서 서버에 '전액 정산'으로 저장됐다.)
    """
    d = body()
    s = d.get("settle") if isinstance(d.get("settle"), dict) else d
    if not isinstance(s, dict):
        return jsonify(ok=False, error="settle 이 필요합니다"), 400

    def run(c, rev):
        sid = str(s.get("id") or "").strip() or uid("stl")
        lines = s.get("lines") if isinstance(s.get("lines"), list) else []
        total = int(s.get("total") or settle_total(lines))
        rec = {
            "id": sid,
            "storeId": str(s.get("storeId") or ""),
            "table": int(s.get("table") or 1),
            "total": total,
            "count": int(s.get("count") or sum(int(l.get("qty") or 0) for l in lines)),
            "lines": lines,
            "at": s.get("at") or now_iso(),
            "method": s.get("method") or "카드",
        }
        for k in ("phone", "split", "editedAt", "credit", "prepaid", "counterAdj",
                  "partial", "partialPaid", "consumedBy", "mergedFrom",
                  "staffPhone", "staffPhones", "staffName", "shortPay", "memo"):
            if s.get(k) not in (None, ""):
                rec[k] = s[k]
        if rec.get("partial"):
            # 나눠 결제 — 주문·항목은 그대로 두고 기록만 남긴다(테이블 유지)
            rec["partial"] = True
        put(c, "settles", sid, rec, rev)
        return [{"kind": "settles", "id": sid}]

    return write(run)


@app.post("/api/settle/update")
def api_settle_update():
    d = body()
    sid = str(d.get("id") or (d.get("settle") or {}).get("id") or "")
    if not sid:
        return jsonify(ok=False, error="id 가 필요합니다"), 400

    def run(c, rev):
        cur = find(c, "settles", sid)
        if not cur:
            return []
        src = d.get("settle") if isinstance(d.get("settle"), dict) else None
        if src is not None:
            rec = dict(src)
        else:
            rec = dict(cur)
            rec.update(d.get("patch") if isinstance(d.get("patch"), dict) else
                       {k: v for k, v in d.items() if k not in ("id", "patch")})
        rec["id"] = sid
        if isinstance(rec.get("lines"), list):
            rec["total"] = settle_total(rec["lines"])
            rec["count"] = sum(int(l.get("qty") or 0) for l in rec["lines"])
        rec["editedAt"] = now_iso()
        put(c, "settles", sid, rec, rev)
        return [{"kind": "settles", "id": sid}]

    return write(run)


@app.post("/api/settle/cancel")
def api_settle_cancel():
    d = body()
    sid = str(d.get("id") or "")
    if not sid:
        return jsonify(ok=False, error="id 가 필요합니다"), 400

    def run(c, rev):
        drop(c, "settles", sid, rev)
        return [{"kind": "settles", "id": sid, "op": "del"}]

    return write(run)


# ────────────────────────────────────────────────────────────
# 테이블 합석 · 되돌리기 · 나눠 계산
# ────────────────────────────────────────────────────────────
@app.post("/api/merge")
def api_merge():
    """{storeId, from, to} — from 테이블 주문·항목을 to 로 합친다."""
    d = body()
    store = str(d.get("storeId") or "")
    try:
        src, dst = int(d.get("from") or 0), int(d.get("to") or 0)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="from·to 는 테이블 번호"), 400
    if not src or not dst or src == dst:
        return jsonify(ok=False, error="합칠 테이블을 골라 주세요"), 400

    def run(c, rev):
        at = now_iso()
        moved = 0
        for kind in ("orders", "extras"):
            for rec in all_of(c, kind):
                if rec.get("storeId") != store or int(rec.get("table") or 0) != src:
                    continue
                rec.setdefault("mergedFromTable", src)
                rec["mergedFrom"] = rec["mergedFromTable"]
                rec["mergedAt"] = at
                rec["table"] = dst
                put(c, kind, rec["id"], rec, rev)
                moved += 1
        return [{"kind": "merge", "id": "%s:%s>%s" % (store, src, dst), "moved": moved}]

    return write(run)


@app.post("/api/unmerge")
def api_unmerge():
    """{storeId, table} — 합석으로 들어온 항목을 원래 테이블로 되돌린다."""
    d = body()
    store = str(d.get("storeId") or "")
    try:
        table = int(d.get("table") or 0)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="table 은 테이블 번호"), 400

    def run(c, rev):
        moved = 0
        for kind in ("orders", "extras"):
            for rec in all_of(c, kind):
                if rec.get("storeId") != store or int(rec.get("table") or 0) != table:
                    continue
                back = rec.get("mergedFromTable")
                if not back or int(back) == table:
                    continue
                rec["table"] = int(back)
                for k in ("mergedFrom", "mergedFromTable", "mergedAt"):
                    rec.pop(k, None)
                put(c, kind, rec["id"], rec, rev)
                moved += 1
        return [{"kind": "unmerge", "id": "%s:%s" % (store, table), "moved": moved}]

    return write(run)


@app.post("/api/split")
def api_split():
    """{storeId, table, picks:[{key,qty}], mode:'settle'|'move', to?, pay?}

    key 는 'o|<주문id>|<항목index>' 또는 'x|<카운터항목id>'.
    고른 수량만큼 원본에서 빼고, settle 이면 정산 기록을 만들고 move 면 다른 테이블 항목으로 옮긴다.
    """
    d = body()
    store = str(d.get("storeId") or "")
    try:
        table = int(d.get("table") or 0)
    except (TypeError, ValueError):
        return jsonify(ok=False, error="table 은 테이블 번호"), 400
    picks = d.get("picks") if isinstance(d.get("picks"), list) else []
    mode = d.get("mode") or "settle"
    pay = d.get("pay") or d.get("method") or "카드"
    try:
        move_to = int(d.get("to") or 0)
    except (TypeError, ValueError):
        move_to = 0

    def run(c, rev):
        per_order, per_extra, lines = {}, [], []
        for p in picks:
            try:
                key = str(p.get("key") or "")
                qty = int(p.get("qty") or 0)
            except Exception:
                continue
            if qty <= 0:
                continue
            parts = key.split("|")
            if parts[0] == "o" and len(parts) >= 3:
                per_order.setdefault(parts[1], []).append([int(parts[2]), qty])
                o = find(c, "orders", parts[1])
                if o:
                    try:
                        item = o["items"][int(parts[2])]
                        lines.append({"name": item.get("name"), "qty": min(qty, int(item.get("qty") or 0)),
                                      "price": int(item.get("price") or 0)})
                    except Exception:
                        pass
            elif parts[0] == "x" and len(parts) >= 2:
                per_extra.append([parts[1], qty])
                x = find(c, "extras", parts[1])
                if x:
                    lines.append({"name": x.get("name"), "qty": min(qty, int(x.get("qty") or 0)),
                                  "price": int(x.get("price") or 0)})

        for oid, items in per_order.items():
            o = find(c, "orders", oid)
            if not o:
                continue
            for idx, qty in sorted(items, key=lambda e: -e[0]):
                try:
                    item = o["items"][idx]
                except Exception:
                    continue
                item["qty"] = int(item.get("qty") or 0) - qty
                if item["qty"] <= 0:
                    o["items"].pop(idx)
            if not o.get("items"):
                drop(c, "orders", oid, rev)
            else:
                put(c, "orders", oid, o, rev)
        for xid, qty in per_extra:
            x = find(c, "extras", xid)
            if not x:
                continue
            x["qty"] = int(x.get("qty") or 0) - qty
            if x["qty"] <= 0:
                drop(c, "extras", xid, rev)
            else:
                put(c, "extras", xid, x, rev)

        total = settle_total(lines)
        count = sum(int(l.get("qty") or 0) for l in lines)
        saved = []
        if mode == "move" and move_to:
            for l in lines:
                xid = "ext_%s_%s" % (store, uuid.uuid4().hex[:6])
                put(c, "extras", xid, {
                    "id": xid, "storeId": store, "table": move_to, "name": l["name"],
                    "price": l["price"], "qty": l["qty"], "at": now_iso(),
                }, rev)
                saved.append({"kind": "extras", "id": xid})
        elif total > 0:
            sid = uid("stl")
            rec = {"id": sid, "storeId": store, "table": table, "total": total,
                   "count": count, "lines": lines, "at": now_iso(), "method": pay,
                   "split": True}
            put(c, "settles", sid, rec, rev)
            saved.append({"kind": "settles", "id": sid})
        return saved + [{"kind": "split", "id": "%s:%s" % (store, table),
                         "total": total, "count": count, "mode": mode}]

    return write(run)


# ────────────────────────────────────────────────────────────
# 메뉴 · 지점
# ────────────────────────────────────────────────────────────
@app.post("/api/menu")
def api_menu():
    d = body()
    m = d.get("menu") if isinstance(d.get("menu"), dict) else d
    if not isinstance(m, dict) or not m.get("id"):
        return jsonify(ok=False, error="menu.id 가 필요합니다"), 400
    # v20.88 · 0원 메뉴 저장 허용 · 음수(-) 금액은 거부한다
    if "price" in m:
        try:
            _pv = int(float(m.get("price") or 0))
        except (TypeError, ValueError):
            return jsonify(ok=False, error="가격이 올바르지 않습니다"), 400
        if _pv < 0:
            return jsonify(ok=False, error="음수(-) 금액은 저장할 수 없습니다"), 400

    def run(c, rev):
        mid = str(m["id"])
        cur = find(c, "menus", mid) or {}
        rec = dict(cur)
        rec.update(m)
        rec["id"] = mid
        rec["price"] = int(rec.get("price") or 0)
        rec["photos"] = [p for p in (rec.get("photos") or []) if isinstance(p, str)][:3]
        # v17 · 메뉴별 평소 말투/음성 별칭(aliases) 저장·동기화 시 보존
        _al = rec.get("aliases")
        if not isinstance(_al, list):
            _al = []
        _out = []
        for _a in _al:
            if not isinstance(_a, str):
                continue
            _a = " ".join(_a.split()).strip()
            if _a and _a not in _out:
                _out.append(_a)
        rec["aliases"] = _out[:20]
        put(c, "menus", mid, rec, rev)
        return [{"kind": "menus", "id": mid}]

    return write(run)


@app.post("/api/menu/delete")
def api_menu_delete():
    d = body()
    mid = str(d.get("id") or "")
    if not mid:
        return jsonify(ok=False, error="id 가 필요합니다"), 400

    def run(c, rev):
        drop(c, "menus", mid, rev)
        return [{"kind": "menus", "id": mid, "op": "del"}]

    return write(run)


@app.post("/api/store")
def api_store():
    d = body()
    st = d.get("store") if isinstance(d.get("store"), dict) else d
    if not isinstance(st, dict) or not st.get("id"):
        return jsonify(ok=False, error="store.id 가 필요합니다"), 400

    def run(c, rev):
        sid = str(st["id"])
        rec = dict(find(c, "stores", sid) or {})
        rec.update(st)
        rec["id"] = sid
        # v17 · 지점별 손님 QR 허용 반경(m) — 10~2000 사이 정수로만 보관(없으면 기본값 사용)
        if "geoRadius" in rec and rec.get("geoRadius") not in (None, ""):
            try:
                _r = int(float(rec.get("geoRadius")))
            except (TypeError, ValueError):
                _r = 0
            if _r > 0:
                rec["geoRadius"] = max(10, min(2000, _r))
            else:
                rec.pop("geoRadius", None)
        else:
            rec.pop("geoRadius", None)
        # v20.60 · 지점별 직원 주문 허용 반경(m) — 0 = 제한 끄기, 그 외에는 10~2000 정수
        if "staffGeoRadius" in rec and rec.get("staffGeoRadius") not in (None, ""):
            try:
                _sr = int(float(rec.get("staffGeoRadius")))
            except (TypeError, ValueError):
                _sr = -1
            if _sr == 0:
                rec["staffGeoRadius"] = 0
            elif _sr > 0:
                rec["staffGeoRadius"] = max(10, min(2000, _sr))
            else:
                rec.pop("staffGeoRadius", None)
        else:
            rec.pop("staffGeoRadius", None)
        put(c, "stores", sid, rec, rev)
        return [{"kind": "stores", "id": sid}]

    return write(run)


@app.post("/api/store/delete")
def api_store_delete():
    d = body()
    sid = str(d.get("id") or "")
    if not sid:
        return jsonify(ok=False, error="id 가 필요합니다"), 400

    def run(c, rev):
        drop(c, "stores", sid, rev)
        return [{"kind": "stores", "id": sid, "op": "del"}]

    return write(run)


# ────────────────────────────────────────────────────────────
# 사진(blob) — 큰 data URI 는 본문 192KB 제한을 넘기므로 1장씩 따로 올린다
# ────────────────────────────────────────────────────────────
@app.post("/api/blob")
def api_blob_put():
    d = body()
    key = str(d.get("key") or "").strip()
    data = d.get("data")
    if not key or not isinstance(data, str) or not data.startswith("data:"):
        return jsonify(ok=False, error="key 와 data(data:...) 가 필요합니다"), 400
    mime = "image/jpeg"
    try:
        mime = data[5:data.index(";")] or mime
    except Exception:
        pass
    c = db()
    try:
        init_db(c)
        c.execute("BEGIN IMMEDIATE")
        rev = bump(c)
        c.execute("INSERT OR REPLACE INTO blobs(key,mime,data,rev) VALUES(?,?,?,?)",
                  (key, mime, data, rev))
        c.commit()
        return jsonify(ok=True, rev=rev, key=key, url="api/blob/" + key)
    finally:
        c.close()


@app.get("/api/blob/<path:key>")
@app.get("/api/photo/<path:key>")
def api_blob_get(key):
    c = db()
    try:
        init_db(c)
        row = c.execute("SELECT mime,data FROM blobs WHERE key=?", (key,)).fetchone()
    finally:
        c.close()
    if not row:
        return Response("not found", status=404, mimetype="text/plain")
    data, mime = row["data"], row["mime"] or "image/jpeg"
    try:
        raw = data[data.index(",") + 1:]
        import base64
        blob = base64.b64decode(raw)
    except Exception:
        blob = data.encode("utf-8")
    resp = Response(blob, mimetype=mime)
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


# ────────────────────────────────────────────────────────────
# 일괄 저장(프론트엔드가 쓰는 주 경로) · 초기화
# ────────────────────────────────────────────────────────────
# v21.05 · 보안 — 한 번에 올릴 수 있는 변경·삭제 개수 제한(기본 100 · 10).
#   넘으면 아무 행도 건드리기 전에 413 push_limit_exceeded 로 거부한다(DB 쓰기 0건).
#   관리자(admin)가 confirmForce:true 를 보낼 때만 한도를 넘길 수 있다(감사 로그).
PUSH_MAX_CHANGES_DEFAULT = 100
PUSH_MAX_DELETES_DEFAULT = 10
PUSH_DELETE_OPS = ("del", "delete", "rm")


def _push_limit(name, default):
    """PUSH_MAX_CHANGES · PUSH_MAX_DELETES 환경변수(양의 정수). 비었거나 이상하면 기본값."""
    try:
        v = int(str(os.environ.get(name) or "").strip() or default)
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


def _push_audit(event, **fields):
    """v21.05 · push 대량 변경·한도 거부/우회 감사 로그. 토큰·PIN 같은 비밀값은 남기지 않는다."""
    try:
        rec = {"event": event, "at": now_iso()}
        rec.update(fields)
        print("[push-audit] " + json.dumps(rec, ensure_ascii=False, separators=(",", ":")), flush=True)
    except Exception:
        pass


@app.post("/api/push")
def api_push():
    """{changes:[{kind,id,op:'set'|'del',obj}]} — 한 트랜잭션으로 원자적 저장."""
    d = body()
    changes = d.get("changes")
    if not isinstance(changes, list):
        one = d.get("change")
        changes = [one] if isinstance(one, dict) else []
    if not changes:
        return jsonify(ok=False, error="changes 가 필요합니다"), 400

    # v21.05 · 쓰기 전에 개수 한도 검사 — 트랜잭션을 열지 않고 DB 행에 손대지 않는다(0건 저장)
    max_changes = _push_limit("PUSH_MAX_CHANGES", PUSH_MAX_CHANGES_DEFAULT)
    max_deletes = _push_limit("PUSH_MAX_DELETES", PUSH_MAX_DELETES_DEFAULT)
    count = len(changes)
    delete_count = sum(1 for ch in changes if isinstance(ch, dict)
                       and str(ch.get("op") or "set").strip().lower() in PUSH_DELETE_OPS)
    force = d.get("confirmForce") is True
    role = str(getattr(g, "ho_role", "") or "")
    payload = getattr(g, "ho_payload", None)
    device_id = str((payload or {}).get("d") or "") if isinstance(payload, dict) else ""
    audit = {"tenant": tenant_id(), "role": role, "deviceId": device_id, "count": count,
             "deleteCount": delete_count, "force": force, "maxChanges": max_changes,
             "maxDeletes": max_deletes}
    if count > max_changes or delete_count > max_deletes:
        if not (force and role == "admin"):
            _push_audit("limit_rejected", **audit)
            return jsonify(ok=False,
                           error="한 번에 바꿀 수 있는 개수를 넘었습니다 (변경 %d개 · 최대 %d개 / 삭제 %d개 · 최대 %d개)"
                                 % (count, max_changes, delete_count, max_deletes),
                           code="push_limit_exceeded", count=count, maxChanges=max_changes,
                           deleteCount=delete_count, maxDeletes=max_deletes), 413
        _push_audit("limit_override", **audit)      # 관리자 확인 강제 허용
    elif count >= 10 or delete_count > 0:
        _push_audit("bulk", **audit)

    guest = _is_guest_req()

    def run(c, rev):
        saved = []
        for ch in changes:
            if not isinstance(ch, dict):
                continue
            kind = KIND_ALIAS.get(str(ch.get("kind") or ""))
            obj = ch.get("obj") if isinstance(ch.get("obj"), dict) else None
            eid = str(ch.get("id") or (obj or {}).get("id") or "")
            if not kind or not eid:
                continue
            # v20.87 · 손님 QR 요청(guest=1)은 PIN 동기화 레코드를 올리거나 지우지 못한다
            if guest and kind == "meta" and eid == "pins":
                continue
            # v20.96 · 손님 QR 은 선결제 고객 레코드(kind:'prepaid')도 올리거나 덮어쓰지 못한다
            if guest and kind == "meta" and isinstance(obj, dict) and str(obj.get("kind") or "") == "prepaid":
                continue
            op = str(ch.get("op") or "set").lower()
            if op in ("del", "delete", "rm"):
                drop(c, kind, eid, rev)
                saved.append({"kind": kind, "id": eid, "op": "del"})
            elif obj is not None:
                obj = dict(obj)
                obj["id"] = eid
                if kind == "meta":
                    obj = merge_meta(c, obj)
                elif kind == "orders":
                    cur_ord = find(c, "orders", eid)
                    if role == "guest":
                        # v21.12 · H-1·H-2 — 손님 주문은 id·no 패턴 + 기존 주문 소유(테이블·매장) 대조
                        bad = ho_auth._guest_order_err(payload if isinstance(payload, dict) else {}, obj, eid)
                        if bad:
                            raise ApiError(bad[1], bad[0])
                        if isinstance(cur_ord, dict) and not ho_auth._guest_owns_order(payload or {}, cur_ord):
                            raise ApiError("이 테이블의 주문이 아닙니다", 403)
                        obj["no"] = ho_auth.order_no_int(obj.get("no"))       # H-1 · no 는 정수로
                        obj["table"] = ho_auth._as_int(obj.get("table"))      # 손님 테이블 번호 정수 고정
                    if isinstance(cur_ord, dict) and cur_ord.get("confirmedAt") and not obj.get("confirmedAt"):
                        obj["confirmedAt"] = cur_ord["confirmedAt"]
                    obj = unique_order_no(c, obj, rev)
                put(c, kind, eid, obj, rev)
                saved.append({"kind": kind, "id": eid})
        return saved

    return write(run)


@app.post("/api/reset")
def api_reset():
    """전체 초기화 후 데모 시드로 되돌린다. {"seed": false} 면 빈 상태."""
    d = body()
    want_seed = d.get("seed", True) is not False

    def run(c, rev):
        # 지우는 것도 변경이다 — 다른 기기가 삭제를 받아 가도록 tombstone 을 남긴다
        for row in c.execute("SELECT kind,id FROM entities").fetchall():
            drop(c, row["kind"], row["id"], rev)
        c.execute("DELETE FROM blobs")
        c.execute("DELETE FROM billing_events")
        set_state(c, "seeded", "0")
        if want_seed:
            seed_db(c, rev)
        return [{"kind": "reset", "id": "all", "seed": want_seed}]

    return write(run)


@app.post("/api/seed")
def api_seed():
    """시드가 없을 때만 데모 데이터를 넣는다(있으면 그대로)."""
    def run(c, rev):
        if c.execute("SELECT 1 FROM entities LIMIT 1").fetchone():
            return [{"kind": "seed", "id": "skip"}]
        seed_db(c, rev)
        return [{"kind": "seed", "id": "ok"}]

    return write(run)


# ────────────────────────────────────────────────────────────
# v11 · DB 전체 백업 · 1클릭 복구 · 매일 자동 백업 스케줄
#   GET  /api/backup          전체 스냅샷 JSON({version,created_at_iso,rev,data,blobs}) 다운로드
#                             + 서버 backups/ 폴더에 한 부 저장(최근 7일치 보관)
#   POST /api/restore         백업 JSON → 검증 후 트랜잭션 안에서 DB 통째로 복원 · rev +1
#   GET  /api/backup/schedule 자동 백업 설정 · 마지막 백업 · 최근 이력
#   POST /api/backup/schedule 자동 백업 ON/OFF · 시각(HH:MM) · 대상(Google Drive/서버 로컬)
#                             + run_now 로 즉시 한 부
#   요청이 올 때 하루 한 번, 날짜가 바뀌고 지정 시각이 지났으면 자동 스냅샷을 만든다.
# ────────────────────────────────────────────────────────────
BACKUP_VERSION = 1
BACKUP_DIR = os.environ.get("BACKUP_DIR") or os.path.join(DATA_DIR, "backups")
BACKUP_KEEP_DAYS = 7
BACKUP_KEEP_FILES = 30
BACKUP_TARGETS = (("drive", "Google Drive"), ("server", "서버 로컬 스냅샷"), ("device", "📱 해당 기기"))
SCHEDULE_KEY = "backup_schedule"
LAST_BACKUP_KEY = "backup_last"
HISTORY_KEY = "backup_history"
# v20.80 · 백업 보호 — 직전 정상 백업(lastGood) 별도 슬롯 + 빈 DB 덮어쓰기 방지
LAST_GOOD_KEY = "backup_last_good"
GUARD_KEY = "backup_guard"
LAST_GOOD_FILE = "last-good.json"   # backups/ 폴더 안 전용 슬롯 — prune_backups 대상이 아니다
DEFAULT_SCHEDULE = {"on": True, "time": "04:00", "target": "drive"}
# v21.08 · 한국 시간(KST, UTC+9) — Render 는 UTC 로 돌기 때문에 자동 백업 시각 비교는 전부 KST 기준으로 한다
KST = timezone(timedelta(hours=9))
# v20.88 · 📦 모든 설정 백업 — 메뉴 음성 말투(별칭) · 화면 크기 · 버튼 크기 · 주방 볼륨 · 직원 메뉴판(비밀값 제외)
APP_SETTINGS_KEY = "backup_app_settings"
# v20.87 · ☁️ 구글 드라이브 자동 백업 — Apps Script 웹 앱 URL 로 백업 JSON 을 POST 전송(서버 중계 · CORS 우회)
GDRIVE_LAST_KEY = "backup_gdrive_last"
GDRIVE_PREFIX = "https://script.google.com/macros/s/"
GDRIVE_TIMEOUT = 15
GDRIVE_URL_RE = re.compile(r"^/macros/s/[A-Za-z0-9_\-]{8,}/exec$")


def gdrive_url_ok(url):
    """v20.87 · SSRF 방지 — 공식 Google Apps Script 웹 앱 배포 주소만 허용한다.

    https://script.google.com/macros/s/<배포ID>/exec (뒤에 ?query 는 허용) 만 통과.
    http:// · localhost · 다른 도메인 · userinfo · 포트 · 다른 경로(.. 포함) 는 모두 거부."""
    if not isinstance(url, str):
        return False
    u = url.strip()
    if not u or len(u) > 600:
        return False
    if not u.startswith(GDRIVE_PREFIX):
        return False
    if any(ch.isspace() for ch in u) or ".." in u or "\\" in u:
        return False
    try:
        sp = urlsplit(u)
    except Exception:
        return False
    if sp.scheme != "https" or (sp.hostname or "").lower() != "script.google.com":
        return False
    if sp.username is not None or sp.password is not None or sp.port is not None:
        return False
    if not GDRIVE_URL_RE.match(sp.path or ""):
        return False
    return True


def gdrive_post_json(url, payload, token="", timeout=None):
    """v20.87 · Apps Script 웹 앱으로 백업 JSON(+선택 토큰)을 POST 한다.

    Content-Type: text/plain 으로 보내면 Apps Script 가 바로 읽고, 302 리다이렉트는
    urllib(_urlopen) 이 자동으로 따라간다(302 → GET).
    반환: {ok, status, json, text, file} — 실패는 예외로 올린다."""
    body = {"backup": payload}
    if token:
        body["token"] = str(token)
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={
        "Content-Type": "text/plain;charset=utf-8",
        "User-Agent": "hall-order-backup/1.0",
    })
    opener = _urlopen
    with opener(req, timeout=timeout or GDRIVE_TIMEOUT) as r:
        status = getattr(r, "status", None) or getattr(r, "code", None) or 200
        raw = r.read() or b""
    text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
    js = None
    try:
        js = json.loads(text or "{}")
    except Exception:
        js = None
    if int(status) >= 300:
        raise ValueError("구글 드라이브 스크립트가 HTTP %s 로 응답했습니다" % status)
    if isinstance(js, dict) and js.get("ok") is False:
        raise ValueError(str(js.get("error") or "구글 드라이브 스크립트가 거부했습니다"))
    file_out = ""
    if isinstance(js, dict):
        file_out = str(js.get("file") or js.get("name") or "")
    return {"ok": True, "status": int(status), "json": js if isinstance(js, dict) else None,
            "text": text[:300], "file": file_out}


def gdrive_set_last(c, rec):
    """마지막 구글 드라이브 전송 결과를 state 에 남긴다(rev 를 올리지 않는다)."""
    try:
        c.execute("BEGIN IMMEDIATE")
        try:
            set_state(c, GDRIVE_LAST_KEY, dumps(rec))
            c.commit()
        except Exception:
            c.rollback()
            raise
    except Exception:
        pass


def gdrive_send_payload(c, payload, schedule=None, reason="manual"):
    """스케줄의 gdriveUrl/gdriveToken 으로 백업 JSON 을 Apps Script 웹 앱으로 전송하고 결과를 돌려준다."""
    sched = schedule if isinstance(schedule, dict) else backup_schedule(c)
    url = str(sched.get("gdriveUrl") or "").strip()
    token = str(sched.get("gdriveToken") or "").strip()
    rec = {"ok": False, "at": now_iso(), "error": "", "file": "", "status": 0, "reason": reason}
    if not gdrive_url_ok(url):
        rec["error"] = "구글 드라이브 웹 앱 URL 이 없거나 올바르지 않습니다"
    else:
        try:
            res = gdrive_post_json(url, payload, token)
            rec["ok"] = True
            rec["status"] = int(res.get("status") or 200)
            js = res.get("json") if isinstance(res.get("json"), dict) else {}
            rec["file"] = str(res.get("file") or js.get("file") or js.get("name") or "")
        except Exception as e:
            rec["error"] = _err_text(e)
    gdrive_set_last(c, rec)
    return rec


def fmt_num(v):
    """v20.88 · 화면에 보이는 금액·건수 천단위 콤마(서버 메시지용)."""
    try:
        n = int(round(float(v or 0)))
    except (TypeError, ValueError):
        n = 0
    return format(n, ",d")


def hhmm(value):
    """'4:00' · '04:00' · '04:00:00' → '04:00'. 잘못된 값이면 None."""
    m = re.match(r"^\s*(\d{1,2})\s*:\s*(\d{1,2})", str(value or ""))
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h < 0 or h > 23 or mi < 0 or mi > 59:
        return None
    return "%02d:%02d" % (h, mi)


def state_json(c, key, default=None):
    raw = get_state(c, key, None)
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def backup_folder():
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
    except Exception:
        pass
    return BACKUP_DIR


def _norm_schedule(d):
    """v20.87 · 스케줄 dict 정규화. gdrive 필드는 값이 있을 때만 넣는다(기존 3필드 형식과 호환)."""
    out = dict(DEFAULT_SCHEDULE)
    d = d if isinstance(d, dict) else {}
    if "on" in d:
        out["on"] = bool(d.get("on"))
    t = hhmm(d.get("time"))
    if t:
        out["time"] = t
    if str(d.get("target") or "") in ("drive", "server", "device"):
        out["target"] = str(d["target"])
    gu = str(d.get("gdriveUrl") or "").strip()[:600]
    gk = str(d.get("gdriveToken") or "").strip()[:200]
    if gu:
        out["gdriveUrl"] = gu
    if d.get("gdriveOn"):
        out["gdriveOn"] = True
    if gk:
        out["gdriveToken"] = gk
    return out


def backup_schedule(c):
    d = state_json(c, SCHEDULE_KEY, None)
    return _norm_schedule(d if isinstance(d, dict) else {})


def norm_app_settings(d):
    """v20.88 · 앱 설정(appSettings) 정규화 — 허용된 비기밀 필드만 남긴다(토큰·비밀번호·PIN·키·전화번호는 애초에 통과하지 않는다).

    허용: screenSize(1~5) · uiBtnScale(1~10) · kitchenVol(0~300) · smenu(직원 메뉴판 프로필 hos.smenu.v1.*)
          · menuVoice({메뉴id: [평소 말투 별칭]})
    """
    out = {}
    if not isinstance(d, dict):
        return out
    for k, lo, hi in (("screenSize", 1, 5), ("uiBtnScale", 1, 10), ("kitchenVol", 0, 300)):
        if k in d:
            try:
                n = int(round(float(d.get(k))))
            except (TypeError, ValueError):
                continue
            if k == "kitchenVol":
                # 0~300% 범위 밖은 거부하고 버린다
                if n < lo or n > hi:
                    continue
            else:
                n = max(lo, min(hi, n))
            out[k] = n
    sm = d.get("smenu")
    if isinstance(sm, dict):
        o = {}
        for k, v in list(sm.items())[:100]:
            ks = str(k)
            if not ks.startswith("hos.smenu.v1.") or len(ks) > 160 or not isinstance(v, dict):
                continue
            try:
                if len(json.dumps(v, ensure_ascii=False)) > 40000:
                    continue
            except Exception:
                continue
            o[ks] = v
        if o:
            out["smenu"] = o
    mv = d.get("menuVoice")
    if isinstance(mv, dict):
        o = {}
        for mid, arr in list(mv.items())[:500]:
            if not isinstance(arr, list):
                continue
            al = [str(a).strip()[:40] for a in arr if str(a).strip()][:20]
            if al:
                o[str(mid)[:80]] = al
        if o:
            out["menuVoice"] = o
    # v20.94 · 🎤 음성주문 테이블 호출어(기본 '번에' · 최대 16자) — 비기밀 설정
    tvs = d.get("tableVoiceSuffix")
    if isinstance(tvs, str):
        s_tv = " ".join(str(tvs).split())[:16]
        if s_tv:
            out["tableVoiceSuffix"] = s_tv
    return out


def app_settings_public(c):
    """v20.88 · 저장된 앱 설정 + 현재 메뉴의 음성 말투 별칭(항상 최신 메뉴에서)을 합쳐 돌려준다."""
    d = norm_app_settings(state_json(c, APP_SETTINGS_KEY, None) or {})
    mv = {}
    try:
        for m in all_of(c, "menus"):
            if not isinstance(m, dict):
                continue
            mid = str(m.get("id") or "")
            al = m.get("aliases")
            if mid and isinstance(al, list):
                al2 = [str(a).strip()[:40] for a in al if str(a).strip()][:20]
                if al2:
                    mv[mid] = al2
    except Exception:
        pass
    if mv:
        d["menuVoice"] = mv
    return d


def backup_settings_public(schedule=None, app=None):
    """v20.88 · 백업 파일 backupSettings — on/time/target + gdriveUrl/gdriveOn(설정된 경우만) + app(모든 비기밀 설정).

    보안 키(gdriveToken)는 백업 파일에 담지 않는다."""
    s = _norm_schedule(schedule if isinstance(schedule, dict) else {})
    out = {"on": bool(s.get("on")), "time": s.get("time") or "04:00", "target": s.get("target") or "drive"}
    gu = str(s.get("gdriveUrl") or "").strip()
    if gu or s.get("gdriveOn"):
        out["gdriveOn"] = bool(s.get("gdriveOn"))
        out["gdriveUrl"] = gu
    if isinstance(app, dict) and app:
        out["app"] = dict(app)
    return out


def _sched_stored(s):
    """state 에 저장할 모양 — 값이 있는 필드만 남긴다(gdriveUrl/gdriveOn/gdriveToken)."""
    out = {"on": bool(s.get("on")), "time": s.get("time") or "04:00", "target": s.get("target") or "drive"}
    gu = str(s.get("gdriveUrl") or "").strip()[:600]
    gk = str(s.get("gdriveToken") or "").strip()[:200]
    if gu:
        out["gdriveUrl"] = gu
    if s.get("gdriveOn"):
        out["gdriveOn"] = True
    if gk:
        out["gdriveToken"] = gk
    return out


def build_backup(c, schedule=None):
    """DB 전체(stores·menus·orders·extras·settles·meta + 사진 blobs)를 한 덩어리 JSON 으로."""
    data, blobs = {}, {}
    for kind in KINDS:
        data[kind] = all_of(c, kind)
    for row in c.execute("SELECT key,mime,data FROM blobs ORDER BY key"):
        blobs[row["key"]] = {"mime": row["mime"] or "image/jpeg", "data": row["data"]}
    if not isinstance(schedule, dict):
        schedule = backup_schedule(c)
    app_pub = app_settings_public(c)   # v20.88 · 모든 비기밀 설정(메뉴 음성 말투 · 화면/버튼/볼륨 · 직원 메뉴판)
    schedule_public = backup_settings_public(schedule, app_pub)   # v20.87~88 · gdriveUrl/gdriveOn + app(보안 키 토큰은 제외)
    counts = dict((k, len(v)) for k, v in data.items())
    # v20.96 · 선결제 고객(meta kind:'prepaid') · 외상 정산(settles[].credit) 건수도 함께 센다 — 백업 화면·이력 표시용
    counts["prepaids"] = sum(1 for m in data.get("meta", []) if isinstance(m, dict) and m.get("kind") == "prepaid")
    counts["credits"] = sum(1 for s in data.get("settles", []) if isinstance(s, dict) and isinstance(s.get("credit"), dict))
    return {
        "version": BACKUP_VERSION,
        "app": "hall-order-saas",
        "created_at_iso": now_iso(),
        "rev": get_rev(c),
        "seeded": seeded(c),
        "counts": counts,
        "data": data,
        "blobs": blobs,
        "billing": billing_events_list(c, BILLING_KEEP),
        "backupSettings": dict(schedule_public),
        "settings": {"backup": dict(backup_settings_public(schedule)), "app": dict(app_pub)},
    }


def backup_guard_reason(new_counts, good_counts):
    """v20.80 · 빈 DB·급감 스냅샷인지 검사한다. 정상이면 '', 위험하면 이유 문장.

    직전 정상 백업(good_counts)과 비교해 주문·정산이 0건이거나 주문/정산/메뉴가
    급격히 줄었으면(서버 초기화 뒤 씨앗 데이터만 남은 상태 등) 자동 백업을 건너뛰게 한다.
    """
    def _n(d, k):
        try:
            return int((d or {}).get(k) or 0)
        except (TypeError, ValueError):
            return 0

    n_st, n_mn, n_or, n_se = _n(new_counts, "stores"), _n(new_counts, "menus"), _n(new_counts, "orders"), _n(new_counts, "settles")
    g_st, g_mn, g_or, g_se = _n(good_counts, "stores"), _n(good_counts, "menus"), _n(good_counts, "orders"), _n(good_counts, "settles")
    if (g_st + g_mn + g_or + g_se) == 0:
        if (n_st + n_mn + n_or + n_se) == 0:
            return "지점·메뉴·주문·정산이 모두 0건입니다"
        return ""
    if n_st == 0 or n_mn == 0:
        return "지점·메뉴가 비어 있습니다 (지점 %s · 메뉴 %s)" % (fmt_num(n_st), fmt_num(n_mn))
    if (g_or + g_se) > 0 and n_or == 0 and n_se == 0:
        return "주문·정산이 0건입니다 · 직전 정상 백업은 주문 %s · 정산 %s건" % (fmt_num(g_or), fmt_num(g_se))
    if g_or >= 4 and n_or * 2 < g_or:
        return "주문이 %s건 → %s건으로 급감했습니다" % (fmt_num(g_or), fmt_num(n_or))
    if g_se >= 4 and n_se * 2 < g_se:
        return "정산이 %s건 → %s건으로 급감했습니다" % (fmt_num(g_se), fmt_num(n_se))
    if g_mn >= 4 and n_mn * 2 < g_mn:
        return "메뉴가 %s개 → %s개로 급감했습니다" % (fmt_num(g_mn), fmt_num(n_mn))
    return ""


def save_last_good(payload):
    """v20.80 · 직전 정상 백업을 backups/last-good.json 별도 슬롯에 보존한다(롤백용)."""
    path = os.path.join(backup_folder(), LAST_GOOD_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, path)
    return path


def prune_backups():
    """서버 로컬 스냅샷은 최근 7일치만(많아도 30개) 남긴다."""
    bdir = backup_folder()
    try:
        files = [os.path.join(bdir, n) for n in os.listdir(bdir)
                 if n.startswith("hall-order-backup-") and n.endswith(".json")]
    except Exception:
        return 0
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    cutoff = time.time() - BACKUP_KEEP_DAYS * 86400
    removed = 0
    for i, p in enumerate(files):
        try:
            if i >= BACKUP_KEEP_FILES or os.path.getmtime(p) < cutoff:
                os.remove(p)
                removed += 1
        except Exception:
            pass
    return removed


def save_backup_file(payload):
    bdir = backup_folder()
    stamp = datetime.now()
    base = "hall-order-backup-" + stamp.strftime("%Y-%m-%d") + "-" + stamp.strftime("%H%M%S")
    path = os.path.join(bdir, base + ".json")
    n = 1
    while os.path.exists(path):
        path = os.path.join(bdir, "%s-%d.json" % (base, n))
        n += 1
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, path)
    try:
        size = os.path.getsize(path)
    except Exception:
        size = 0
    return {"name": os.path.basename(path), "bytes": size, "path": path}


def run_backup(reason="manual"):
    """스냅샷을 만들어 서버 backups/ 에 저장하고 (정보, 스냅샷) 을 돌려준다.

    v20.80 · reason=='auto' 일 때만 빈 DB·급감 보호가 동작한다 — 직전 정상 백업보다
    주문·정산이 0건이거나 급감하면 기존 정상 슬롯·이력을 건드리지 않고 건너뛴다(스냅샷 None).
    수동(download·manual)과 복구 전 안전 스냅샷(restore)은 그대로 저장하되 경고를 남기고,
    검사를 통과한 정상 스냅샷만 lastGood 별도 슬롯에 보존한다.
    """
    c = db()
    try:
        init_db(c)
        schedule = backup_schedule(c)
        good = state_json(c, LAST_GOOD_KEY, None)
        good = good if isinstance(good, dict) and isinstance(good.get("counts"), dict) else None
        good_counts = good.get("counts") if good else None
        payload = build_backup(c, schedule)
        counts = payload["counts"]
        warn = backup_guard_reason(counts, good_counts)
        if reason == "auto" and warn:
            guard = {"at": payload["created_at_iso"], "ts": time.time(), "reason": reason,
                     "skipped": True, "message": warn, "counts": counts, "good": good_counts or {}}
            c.execute("BEGIN IMMEDIATE")
            try:
                set_state(c, GUARD_KEY, dumps(guard))
                c.commit()
            except Exception:
                c.rollback()
                raise
            info = {"name": "", "bytes": 0, "created_at_iso": payload["created_at_iso"],
                    "rev": payload["rev"], "counts": counts, "reason": reason,
                    "target": schedule.get("target", "drive"), "skipped": True, "warning": warn}
            return info, None
        meta = save_backup_file(payload)
        info = {"name": meta["name"], "bytes": meta["bytes"],
                "created_at_iso": payload["created_at_iso"], "rev": payload["rev"],
                "counts": counts, "reason": reason,
                "target": schedule.get("target", "drive")}
        if warn:
            info["warning"] = warn
        total = sum(int(counts.get(k) or 0) for k in ("stores", "menus", "orders", "settles"))
        promote = (not warn) and total > 0
        hist = state_json(c, HISTORY_KEY, []) or []
        if not isinstance(hist, list):
            hist = []
        hist = [h for h in hist if isinstance(h, dict)]
        hist.insert(0, info)
        # 백업 이력은 state 에만 적는다 — 화면 데이터가 아니라 서버 설정이라 rev 를 올리지 않는다
        # (rev 를 올리면 모든 기기가 전체를 다시 내려받는다).
        c.execute("BEGIN IMMEDIATE")
        try:
            if reason != "restore":   # 복구 전 안전 스냅샷은 '마지막 백업' 시각을 바꾸지 않는다
                set_state(c, LAST_BACKUP_KEY, dumps(info))
            set_state(c, HISTORY_KEY, dumps(hist[:30]))
            if promote:
                set_state(c, LAST_GOOD_KEY, dumps(dict(info, slot="lastGood")))
                set_state(c, GUARD_KEY, "")
            c.commit()
        except Exception:
            c.rollback()
            raise
        if promote:
            try:
                save_last_good(payload)
            except Exception:
                pass
        # v20.87 · 자동·수동 백업 직후 구글 드라이브에도 전송(켜져 있고 URL 이 있을 때만 · 복구 전 스냅샷 제외)
        if reason in ("auto", "manual", "download") and schedule.get("gdriveOn") and str(schedule.get("gdriveUrl") or "").strip():
            try:
                grec = gdrive_send_payload(c, payload, schedule, reason)
                info["gdrive"] = {"ok": bool(grec.get("ok")), "at": grec.get("at") or "",
                                  "file": grec.get("file") or "", "error": grec.get("error") or ""}
            except Exception:
                pass
        prune_backups()
        return info, payload
    finally:
        c.close()


_last_auto_check = {"at": 0.0}
_auto_backup_lock = threading.Lock()
# v21.08 · 워커 여러 개(구니콘 2개)가 같은 자동 백업을 겹쳐 만들지 않게 DB 에 남기는 짧은 선점 표시
AUTO_BACKUP_CLAIM_KEY = "backup_auto_claim"
AUTO_BACKUP_CHECK_SEC = 60     # v21.08 · 요청이 없어도 서버가 스스로 확인하는 주기(초)
AUTO_BACKUP_BOOT = {"started": False, "thread": None}


def kst_now():
    """v21.08 · 서버가 UTC(렌더)에서 돌아도 항상 한국 시간(KST, UTC+9) 기준 현재 시각."""
    return datetime.now(KST)


def _iso_kst_date(iso):
    """v21.08 · ISO 시각 문자열을 KST 날짜 '%Y-%m-%d' 로 바꿉니다.

    예: '2026-12-24T19:05:00+00:00'(UTC) → '2026-12-25'(KST). 시간대 표기가 없는 옛 기록은 KST 로 본다."""
    s = str(iso or "").strip()
    if not s:
        return ""
    try:
        t = (s[:-1] + "+00:00") if s[-1:] in ("Z", "z") else s
        d = datetime.fromisoformat(t)
        if d.tzinfo is None:
            d = d.replace(tzinfo=KST)
        return d.astimezone(KST).strftime("%Y-%m-%d")
    except Exception:
        return s[:10]


def _auto_backup_claim(c, hold_sec=300):
    """v21.08 · 자동 백업 선점 표시를 DB 에 원자적으로 남긴다(다른 워커가 방금 잡았으면 False)."""
    now = time.time()
    try:
        c.execute("BEGIN IMMEDIATE")
        try:
            raw = get_state(c, AUTO_BACKUP_CLAIM_KEY, "") or ""
            try:
                prev = float(raw or 0)
            except (TypeError, ValueError):
                prev = 0.0
            if prev and (now - prev) < hold_sec:
                c.rollback()
                return False
            set_state(c, AUTO_BACKUP_CLAIM_KEY, str(now))
            c.commit()
            return True
        except Exception:
            c.rollback()
            raise
    except Exception:
        return False


def _auto_backup_unclaim():
    try:
        c2 = db()
        try:
            init_db(c2)
            c2.execute("BEGIN IMMEDIATE")
            try:
                set_state(c2, AUTO_BACKUP_CLAIM_KEY, "")
                c2.commit()
            except Exception:
                c2.rollback()
        finally:
            c2.close()
    except Exception:
        pass


def maybe_auto_backup():
    """날짜가 바뀌고 지정 시각이 지났으면 1일 1회 자동 스냅샷.

    v21.08 · 시각 비교를 모두 한국 시간(KST, UTC+9) 으로 바꿨다 — 렌더가 UTC 로 돌아서
    예전에는 04:00 를 UTC 04:00(한국 13:00)으로 비교해 9시간 늦게 돌았다.
      · '오늘 이미 백업' 판정도 last.created_at_iso 를 KST 날짜로 바꿔서 비교한다(문자열 앞 10자 슬라이스 X).
      · 요청(@app.before_request)뿐 아니라 백그라운드 스레드(auto_backup_loop)가 60초마다 확인한다.
      · target=='device' 여도 구글 드라이브 자동 백업(gdriveOn + 올바른 gdriveUrl)이 켜져 있으면
        서버가 KST 시각에 맞춰 드라이브로 한 부 보낸다(태블릿이 꺼져 있어도).
    """
    now = time.time()
    if now - _last_auto_check["at"] < 60:
        return None
    if not _auto_backup_lock.acquire(blocking=False):
        return None
    try:
        _last_auto_check["at"] = now
        c = db()
        try:
            init_db(c)
            sched = backup_schedule(c)
            if not sched["on"]:
                return None
            gd_on_drive = bool(sched.get("gdriveOn")) and gdrive_url_ok(str(sched.get("gdriveUrl") or "").strip())
            if sched.get("target") == "device" and not gd_on_drive:
                return None  # 백업 대상이 '해당 기기'면 서버가 아니라 그 기기가 하루 한 번 자동 저장한다
            t = kst_now()
            today = t.strftime("%Y-%m-%d")
            last = state_json(c, LAST_BACKUP_KEY, None) or {}
            if _iso_kst_date(last.get("created_at_iso")) == today:
                return None  # 오늘(KST)은 이미 한 부 있다
            try:
                hh, mm = [int(x) for x in sched["time"].split(":")]
            except (TypeError, ValueError):
                hh, mm = 4, 0
            if (t.hour, t.minute) < (hh, mm):
                return None  # 아직 오늘 백업 시각(KST) 전
            guard = state_json(c, GUARD_KEY, None)
            if isinstance(guard, dict) and guard.get("skipped") and (time.time() - float(guard.get("ts") or 0)) < 600:
                return None  # v20.80 · 방금 빈 DB 보호로 건너뛰었다 — 10분에 한 번만 다시 확인
            if not _auto_backup_claim(c):
                return None  # 다른 워커(스레드)가 방금 시작했다
        finally:
            c.close()
        try:
            info, _ = run_backup("auto")
            return info
        finally:
            _auto_backup_unclaim()
    finally:
        _auto_backup_lock.release()


def auto_backup_loop(interval=None):
    """v21.08 · 요청이 없어도(매장 태블릿이 꺼져 있어도) 일정 간격으로 자동 백업 시각(KST)을 확인한다.
    예외가 나도 이 스레드는 절대 죽지 않는다."""
    try:
        iv = float(interval if interval is not None else AUTO_BACKUP_CHECK_SEC)
    except (TypeError, ValueError):
        iv = 60.0
    iv = max(0.05, iv)
    while True:
        time.sleep(iv)
        try:
            maybe_auto_backup()
        except Exception as e:  # 자동 백업이 실패해도 서버는 그대로
            try:
                print("[auto-backup] 오류:", e)
            except Exception:
                pass


def auto_backup_boot_thread():
    """v21.08 · 앱이 뜰 때 한 번만 백그라운드 자동 백업 스레드를 띄운다(중복 시작 방지).
    시험·개발에서는 HO_NO_BG_BACKUP=1 로 끌 수 있다."""
    if AUTO_BACKUP_BOOT["started"]:
        return None
    if str(os.environ.get("HO_NO_BG_BACKUP") or "").strip().lower() in ("1", "true", "yes", "on"):
        return None
    AUTO_BACKUP_BOOT["started"] = True
    th = threading.Thread(target=auto_backup_loop, name="auto-backup-bg", daemon=True)
    th.start()
    AUTO_BACKUP_BOOT["thread"] = th
    return th


@app.before_request
def _auto_backup_hook():
    path = request.path or ""
    if not path.startswith("/api/"):
        return None
    if path.startswith("/api/backup") or path.startswith("/api/restore"):
        return None  # 백업·복구 요청은 그 자체로 한 부를 만들기 때문에 겹쳐 만들지 않는다
    try:  # 자동 백업이 실패해도 주문·조회는 그대로 처리한다
        maybe_auto_backup()
    except Exception:
        pass
    return None


@app.get("/api/backup")
def api_backup():
    """DB 전체 스냅샷을 .json 파일로 내려준다(서버 backups/ 에도 한 부 남긴다)."""
    info, payload = run_backup("download")
    text = json.dumps(payload, ensure_ascii=False)
    fname = "hall-order-backup-%s.json" % datetime.now().strftime("%Y-%m-%d")
    resp = Response(text, mimetype="application/json")
    resp.headers["Content-Disposition"] = 'attachment; filename="%s"' % fname
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Backup-File"] = info["name"]
    resp.headers["X-Backup-Rev"] = str(info.get("rev") or 0)
    resp.headers["X-Backup-Counts"] = dumps(info.get("counts") or {})
    return resp


@app.post("/api/restore")
def api_restore():
    """백업 JSON 스냅샷으로 DB 를 통째로 복원한다(한 트랜잭션 · rev +1)."""
    payload = None
    f = request.files.get("file") if request.files else None
    if f is not None:
        try:
            payload = json.loads(f.read().decode("utf-8", "replace"))
        except Exception:
            payload = None
    if payload is None:
        d = body()
        payload = d.get("backup") if isinstance(d.get("backup"), dict) else d
    if not isinstance(payload, dict):
        return jsonify(ok=False, error="백업 JSON 을 읽지 못했습니다"), 400

    try:
        kinds, blobs, bills, want_seed, stg = parse_backup_payload(payload)
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400

    # v20.80 · 복구 직전 현재 DB 상태를 안전 스냅샷(reason:'restore')으로 자동 저장한다.
    # (실패해도 복구 자체는 진행한다.)
    pre = None
    try:
        pre, _ = run_backup("restore")
    except Exception:
        pre = None

    def run(c, rev):
        return restore_into(c, rev, kinds, blobs, bills, want_seed, stg)

    resp = write(run)
    if pre and pre.get("name"):
        try:
            resp.headers["X-Pre-Restore"] = str(pre.get("name"))
        except Exception:
            pass
    return resp


def parse_backup_payload(payload):
    """백업 JSON 한 덩어리 → (kinds, blobs, bills, want_seed, stg). 형식이 틀리면 ValueError(메시지).

    v20.78 · /api/restore 와 PC DB 서버 '클라우드에서 가져오기'(/api/pc-server/pull) 가 같은 검사를 쓴다.
    """
    if not isinstance(payload, dict):
        raise ValueError("백업 JSON 을 읽지 못했습니다")
    try:
        ver = int(payload.get("version") or BACKUP_VERSION)
    except (TypeError, ValueError):
        ver = BACKUP_VERSION
    if ver > BACKUP_VERSION:
        raise ValueError("더 새 버전의 백업 파일입니다(v%d) · 앱을 업데이트해 주세요" % ver)

    # v20.80 · 스키마 검증 — data 객체와 필수 컬렉션(6종)이 모두 목록으로 있어야 한다.
    # 검증에서 걸리면 복구(DB 변경) 전에 400 으로 돌려보내 기존 데이터를 건드리지 않는다.
    raw = payload.get("data")
    if not isinstance(raw, dict):
        raise ValueError("이 파일은 홀주문 백업 파일이 아닙니다(data 객체 없음)")
    have = set()
    for key in raw.keys():
        kind = KIND_ALIAS.get(str(key))
        if kind:
            have.add(kind)
    missing = [k for k in KINDS if k not in have]
    if missing:
        raise ValueError("백업 파일에 필요한 항목이 빠져 있습니다(%s) · 백업 파일을 다시 확인해 주세요" % ", ".join(missing))
    kinds = {}
    for key, rows in raw.items():
        kind = KIND_ALIAS.get(str(key))
        if not kind or kind in kinds or rows is None:
            continue
        if not isinstance(rows, list):
            raise ValueError("%s 데이터가 목록이 아닙니다" % key)
        items = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            rid = str(r.get("id") or "").strip()
            if not rid:
                continue
            rec = dict(r)
            rec["id"] = rid
            items.append(rec)
        kinds[kind] = items
    if not kinds:
        raise ValueError("복구할 데이터가 없습니다(빈 백업 파일)")
    total = sum(len(v) for v in kinds.values())
    if total <= 0 and payload.get("seeded") is not False:
        raise ValueError("복구할 기록이 없습니다 · 백업 파일을 다시 확인해 주세요")

    blobs = payload.get("blobs") if isinstance(payload.get("blobs"), dict) else {}
    bills = payload.get("billing") if isinstance(payload.get("billing"), list) else None
    want_seed = payload.get("seeded") is not False
    # v20.82 · 백업 설정 — backupSettings 를 먼저 읽고, 옛 파일은 settings.backup 을 읽는다(없으면 현재 설정 유지)
    settings_all = payload.get("settings") if isinstance(payload.get("settings"), dict) else {}
    stg = payload.get("backupSettings")
    if not isinstance(stg, dict):
        stg = settings_all.get("backup") if isinstance(settings_all.get("backup"), dict) else None
    if isinstance(stg, dict):
        stg = dict(stg)
        # v20.88 · 모든 설정(app) — backupSettings.app 이 없으면 settings.app 에서 읽는다
        if not isinstance(stg.get("app"), dict) and isinstance(settings_all.get("app"), dict):
            stg["app"] = settings_all["app"]
    elif isinstance(settings_all.get("app"), dict):
        stg = {"app": settings_all["app"]}
    if stg is None and isinstance(payload.get("appSettings"), dict):
        stg = {"app": payload["appSettings"]}
    return kinds, blobs, bills, want_seed, stg


def restore_into(c, rev, kinds, blobs, bills=None, want_seed=True, stg=None):
    """이미 열린 연결 안에서 백업 내용으로 DB 를 통째로 되돌린다(rev 는 부르는 쪽이 미리 올린 값).

    v20.78 · /api/restore 와 PC DB 서버 '클라우드에서 가져오기' 가 같은 복구를 쓴다.
    """
    # 지우는 것도 변경이다 — 백업에 없던 항목이 다른 기기에서도 사라지도록 tombstone 을 남긴다
    for row in c.execute("SELECT kind,id FROM entities").fetchall():
        drop(c, row["kind"], row["id"], rev)
    c.execute("DELETE FROM blobs")
    saved = []
    for kind, items in kinds.items():
        for rec in items:
            put(c, kind, rec["id"], rec, rev)
        saved.append({"kind": kind, "count": len(items)})
    # 가맹점 결제·승인 이력도 백업에 있었다면 되살린다(없는 예전 백업은 그대로 빈 목록)
    c.execute("DELETE FROM billing_events")
    nbill = 0
    for ev in (bills or [])[:BILLING_KEEP]:
        if isinstance(ev, dict) and ev.get("id"):
            _insert_billing_row(c, ev)
            nbill += 1
    saved.append({"kind": "billing", "count": nbill})
    nblob = 0
    for key, b in blobs.items():
        if isinstance(b, dict):
            data, mime = b.get("data"), b.get("mime")
        elif isinstance(b, str):
            data, mime = b, None
        else:
            continue
        if not isinstance(data, str) or not data.startswith("data:"):
            continue
        if not mime:
            try:
                mime = data[5:data.index(";")]
            except Exception:
                mime = "image/jpeg"
        c.execute("INSERT OR REPLACE INTO blobs(key,mime,data,rev) VALUES(?,?,?,?)",
                  (str(key), str(mime), data, rev))
        nblob += 1
    set_state(c, "seeded", "1" if want_seed else "0")
    if isinstance(stg, dict):  # 백업에 들어 있던 자동 백업 설정도 같이 되살린다
        cur = backup_schedule(c)
        if "on" in stg:
            cur["on"] = bool(stg.get("on"))
        t = hhmm(stg.get("time"))
        if t:
            cur["time"] = t
        if str(stg.get("target") or "") in ("drive", "server", "device"):
            cur["target"] = str(stg["target"])
        # v20.91 · 🛡️ 백업·복구로 구글 드라이브 웹 앱 URL 이 사라지지 않는다.
        #   · 백업에 유효한 URL 이 있으면 그 URL 로 복원(기존 규칙 유지)
        #   · 백업에 URL 이 없거나 빈 값·형식 오류면 지금 서버의 gdriveUrl·gdriveOn 을 절대 지우지 않고 유지
        #   · 삭제는 사용자가 화면에서 직접 지웠을 때(POST /api/backup/schedule 의 gdriveUrl:"")만 허용
        gu_bk = ""
        if "gdriveUrl" in stg:
            gu_try = str(stg.get("gdriveUrl") or "").strip()
            if gu_try and gdrive_url_ok(gu_try):
                gu_bk = gu_try
        if gu_bk:
            cur["gdriveUrl"] = gu_bk
            if "gdriveOn" in stg:
                cur["gdriveOn"] = bool(stg.get("gdriveOn"))
        # else — 백업에 유효한 URL 이 없으면 cur["gdriveUrl"]·cur["gdriveOn"] 을 그대로 둔다(절대 삭제하지 않음)
        set_state(c, SCHEDULE_KEY, dumps(_sched_stored(cur)))
        # v20.88 · 백업에 모든 설정(app)이 있으면 서버에도 되살린다(구버전 백업처럼 app 이 없으면 현재 설정 유지)
        app_in = stg.get("app") if isinstance(stg.get("app"), dict) else None
        if app_in is None and isinstance(stg.get("settings_app"), dict):
            app_in = stg.get("settings_app")
        if isinstance(app_in, dict):
            app_norm = norm_app_settings(app_in)
            if app_norm or app_in:
                set_state(c, APP_SETTINGS_KEY, dumps(app_norm))
    saved.append({"kind": "restore", "id": "all", "blobs": nblob,
                  "counts": dict((k, len(v)) for k, v in kinds.items())})
    # v20.80 · 복구가 끝났으니 빈 DB 보호 경고를 지운다 — 다음 자동 백업은 정상으로 다시 진행된다
    try:
        set_state(c, GUARD_KEY, "")
    except Exception:
        pass
    return saved


@app.get("/api/backup/schedule")
def api_backup_schedule_get():
    c = db()
    try:
        init_db(c)
        sched = backup_schedule(c)
        last = state_json(c, LAST_BACKUP_KEY, None) or {}
        hist = state_json(c, HISTORY_KEY, []) or []
        bdir = backup_folder()
        alive = []
        if isinstance(hist, list):
            for h in hist:
                if not isinstance(h, dict) or not h.get("name"):
                    continue
                if os.path.exists(os.path.join(bdir, str(h["name"]))):
                    alive.append(h)
        last_good = state_json(c, LAST_GOOD_KEY, None)
        last_good = last_good if isinstance(last_good, dict) else None
        guard = state_json(c, GUARD_KEY, None)
        guard = guard if isinstance(guard, dict) and guard.get("skipped") else None
        guest = _is_guest_req()
        if guest:
            # v20.91 · 손님 QR(?guest=1) 에는 구글 드라이브 URL·토큰·전송 상태를 절대 내려보내지 않는다
            sched = dict((k, v) for k, v in sched.items() if not str(k).startswith("gdrive"))
        return jsonify(ok=True, schedule=sched,
                       last_backup_at=str(last.get("created_at_iso") or ""),
                       last_backup=last, snapshots=alive[:12],
                       last_good=last_good, guard=guard, protect=True,
                       gdrive_last=(None if guest else state_json(c, GDRIVE_LAST_KEY, None)),
                       app_settings=app_settings_public(c),
                       targets=[{"id": k, "label": v} for k, v in BACKUP_TARGETS],
                       folder=os.path.basename(BACKUP_DIR), keep_days=BACKUP_KEEP_DAYS,
                       now_iso=now_iso())
    finally:
        c.close()


@app.post("/api/backup/schedule")
def api_backup_schedule_post():
    d = body()
    cur = dict(DEFAULT_SCHEDULE)
    c = db()
    try:
        init_db(c)
        cur = backup_schedule(c)
        if "on" in d:
            cur["on"] = bool(d.get("on"))
        if "time" in d:
            t = hhmm(d.get("time"))
            if not t:
                return jsonify(ok=False, error="백업 시각은 04:00 처럼 HH:MM 으로 보내 주세요"), 400
            cur["time"] = t
        if "target" in d:
            tg = str(d.get("target") or "")
            if tg not in ("drive", "server", "device"):
                return jsonify(ok=False, error="백업 대상은 drive · server · device 입니다"), 400
            cur["target"] = tg
        # v20.87 · 구글 드라이브 자동 백업 설정(Apps Script 웹 앱 URL · 토글 · 선택 보안 키)
        # v20.91 · gdriveUrl:"" 로 명시 저장한 경우만 '사용자가 직접 지움'으로 보고 삭제를 허용한다
        #          (복구 /api/restore 는 이 경로를 쓰지 않고 restore_into 에서 URL 을 보존한다)
        if "gdriveUrl" in d:
            gu = str(d.get("gdriveUrl") or "").strip()
            if gu and not gdrive_url_ok(gu):
                return jsonify(ok=False, error="구글 드라이브 웹 앱 URL 은 https://script.google.com/macros/s/.../exec 형식만 사용할 수 있습니다"), 400
            cur["gdriveUrl"] = gu
        if "gdriveOn" in d:
            cur["gdriveOn"] = bool(d.get("gdriveOn"))
        if not str(cur.get("gdriveUrl") or "").strip():
            cur.pop("gdriveOn", None)   # URL 이 없으면 토글도 함께 끈다(쓸모 없는 ON 방지)
        if "gdriveToken" in d:
            cur["gdriveToken"] = str(d.get("gdriveToken") or "").strip()[:200]
        cur = _norm_schedule(cur)
        # v20.88 · 모든 설정(appSettings) — 화면 크기 · 버튼 크기 · 주방 볼륨 · 메뉴 음성 말투 · 직원 메뉴판
        app_new = None
        if "appSettings" in d or "app_settings" in d:
            raw_app = d.get("appSettings") if "appSettings" in d else d.get("app_settings")
            app_new = norm_app_settings(raw_app)
        c.execute("BEGIN IMMEDIATE")
        try:
            set_state(c, SCHEDULE_KEY, dumps(_sched_stored(cur)))
            if app_new is not None:
                set_state(c, APP_SETTINGS_KEY, dumps(app_new))
            c.commit()
        except Exception:
            c.rollback()
            raise
        app_out = app_settings_public(c)
    finally:
        c.close()
    out = {"ok": True, "schedule": cur, "app_settings": app_out,
           "saved": [{"kind": "backup_schedule", "id": "daily"}]}
    if d.get("run_now"):
        info, _ = run_backup("manual")
        out["backup"] = info
        out["last_backup_at"] = info.get("created_at_iso")
    return jsonify(out)


@app.post("/api/sales/reset")
def api_sales_reset():
    """v20.88 · 🧹 매출 초기화 — 최종관리자 PIN 확인 후 현재 지점의 주문·추가·정산만 삭제.

    · 실행 직전 run_backup('restore') 안전 스냅샷을 자동 저장한다(복구 탭 이력·lastGood 에 남는다).
    · 지점·메뉴·카테고리·옵션·음성 말투·영업시간·모든 설정(meta/PIN/백업 URL)은 건드리지 않는다.
    · 손님(guest=1) 요청은 403, PIN 불일치도 403(데이터 무변경).
    """
    if _is_guest_req():
        return jsonify(ok=False, error="손님 화면에서는 사용할 수 없습니다"), 403
    d = body()
    store_id = str(d.get("storeId") or "").strip()
    pin = str(d.get("pin") or "")
    if not store_id:
        return jsonify(ok=False, error="storeId 가 필요합니다"), 400
    c = db()
    try:
        init_db(c)
        pins = find(c, "meta", "pins") or {}
        expected = str(pins.get("adminPin") or pins.get("admin") or "0000")
    finally:
        c.close()
    if pin != expected:
        return jsonify(ok=False, error="관리자 PIN 이 일치하지 않습니다"), 403
    try:
        info, _ = run_backup("restore")
    except Exception:
        return jsonify(ok=False, error="안전 백업 스냅샷을 만들지 못해 초기화를 멈췄습니다"), 500

    def run(c, rev):
        saved = []
        deleted = {}
        for kind in ("orders", "extras", "settles"):
            rows = c.execute("SELECT id,json FROM entities WHERE kind=?", (kind,)).fetchall()
            n = 0
            for row in rows:
                try:
                    obj = json.loads(row["json"])
                except Exception:
                    continue
                if str(obj.get("storeId") or "") != store_id:
                    continue
                eid = str(row["id"])
                drop(c, kind, eid, rev)
                saved.append({"kind": kind, "id": eid, "op": "del"})
                n += 1
            deleted[kind] = n
        # v21.10 · 카운터 조정 기록(meta kind='cadj' · storeId 일치)도 함께 삭제 — PIN(pins) 등 다른 meta 는 건드리지 않는다
        meta_rows = c.execute("SELECT id,json FROM entities WHERE kind='meta'").fetchall()
        n = 0
        for row in meta_rows:
            try:
                obj = json.loads(row["json"])
            except Exception:
                continue
            if not isinstance(obj, dict) or str(obj.get("kind") or "") != "cadj":
                continue
            if str(obj.get("storeId") or "") != store_id:
                continue
            eid = str(row["id"])
            drop(c, "meta", eid, rev)
            saved.append({"kind": "meta", "id": eid, "op": "del"})
            n += 1
        deleted["cadj"] = n
        return saved, {"deleted": deleted, "storeId": store_id,
                       "snapshot": {"name": info.get("name") or "", "created_at_iso": info.get("created_at_iso") or "",
                                    "reason": "restore", "counts": info.get("counts") or {}, "bytes": info.get("bytes") or 0}}

    return write_extra(run)


@app.post("/api/backup/gdrive")
def api_backup_gdrive():
    """v20.87 · ☁️ 구글 드라이브(Apps Script 웹 앱)로 백업 JSON 을 서버 중계로 전송한다(CORS 우회).

    body: {url?, token?, test?} — url 은 https://script.google.com/macros/s/<배포ID>/exec 만 허용(SSRF 방지).
    돌려줌: {ok, gdrive:{ok, at, file, error, status}, counts}
    """
    if _is_guest_req():
        return jsonify(ok=False, error="손님 화면에서는 사용할 수 없습니다"), 403
    d = body()
    c = db()
    try:
        init_db(c)
        sched = backup_schedule(c)
        url = str(d.get("url") if d.get("url") is not None else sched.get("gdriveUrl") or "").strip()
        token = str(d.get("token") if d.get("token") is not None else sched.get("gdriveToken") or "").strip()
        if not gdrive_url_ok(url):
            return jsonify(ok=False, error="구글 드라이브 웹 앱 URL 은 https://script.google.com/macros/s/.../exec 형식만 사용할 수 있습니다"), 400
        payload = build_backup(c, sched)
        rec = gdrive_send_payload(c, payload, {"gdriveUrl": url, "gdriveToken": token, "gdriveOn": True},
                                  reason=("test" if d.get("test") else "relay"))
        if not rec.get("ok"):
            return jsonify(ok=False, error=rec.get("error") or "구글 드라이브로 전송하지 못했습니다",
                           gdrive=rec), 502
        return jsonify(ok=True, gdrive=rec, file=rec.get("file") or "", counts=payload.get("counts") or {})
    finally:
        c.close()


# ────────────────────────────────────────────────────────────
# v12 · 가맹점 가입 신청 · 본사 승인/정지 · 입금 자동 승인 웹훅
#   POST /api/tenant/register   가입 신청 → pending(잠금) + 고유 매장코드
#   POST /api/tenant/status     본사가 approved(+30일/지정일) · suspended · pending 으로 바꿈
#   POST /api/billing/webhook   PG·무통장 입금 알림 → 대기/만료 매장 자동 승인·연장
#   GET  /api/billing/events    본사 화면용 최근 결제/승인 로그 + KPI
# ────────────────────────────────────────────────────────────
@app.post("/api/tenant/register")
def api_tenant_register():
    d = body()
    name = str(d.get("storeName") or "").strip()
    if not name:
        return jsonify(ok=False, error="가게 이름(storeName)이 필요합니다"), 400
    owner = str(d.get("ownerName") or "").strip()
    phone = str(d.get("ownerPhone") or "").strip()
    deposit = str(d.get("depositName") or "").strip() or owner or name
    try:
        tables = int(d.get("requestedTables") or 20)   # v21.00 · 가입 신청 기본 테이블 수 20
    except (TypeError, ValueError):
        tables = 20
    tables = max(1, min(60, tables))
    try:
        fee = int(d.get("monthlyFee") or DEFAULT_LICENSE_FEE)
    except (TypeError, ValueError):
        fee = DEFAULT_LICENSE_FEE
    fee = max(0, min(1000000, fee))
    plan = str(d.get("planName") or "베이직 월 구독").strip() or "베이직 월 구독"

    def run(c, rev):
        used = set()
        for st in all_of(c, "stores"):
            used.add(str(ensure_license(st)["license"]["storeCode"]))
        code = new_store_code(used)
        sid = "s_" + uuid.uuid4().hex[:8]
        while find(c, "stores", sid):
            sid = "s_" + uuid.uuid4().hex[:8]
        today = _today()
        st = {
            "id": sid, "name": name, "short": name, "biz": "", "tel": phone,
            "addr": "", "lat": None, "lng": None, "phoneRequired": False,
            "drinkSelf": False, "plan": plan, "fee": 0, "start": today, "until": "",
            "state": "pending",
            "ad": {"on": False, "sec": 5, "title": "", "text": "", "adv": ""},
            "promo": {"on": False, "badge": "", "title": "", "text": "", "pos": "top"},
            "kdsSound": "chime", "tables": tables, "paid": False, "menuEdit": True,
            "kakao": {"on": False}, "notice": {"on": True, "text": ""},
            "cover": "", "tblMode": "phone",
            "license": {
                "status": "pending", "planName": plan, "maxTables": tables,
                "monthlyFee": fee, "expiresAt": "", "ownerName": owner,
                "ownerPhone": phone, "storeCode": code, "lastPaidAt": "",
                "depositName": deposit,
            },
        }
        put(c, "stores", sid, st, rev)
        ev = log_billing(c, type="register", storeId=sid, storeCode=code, storeName=name,
                         depositName=deposit, amount=0, status="pending",
                         note="가입 신청 · 본사 승인 대기", source="본사")
        return [{"kind": "stores", "id": sid}], {
            "store": ensure_license(st), "storeCode": code, "status": "pending",
            "event": ev, "kpi": tenant_kpi(c),
        }

    return write_extra(run)


@app.post("/api/tenant/status")
def api_tenant_status():
    d = body()
    sid = str(d.get("id") or d.get("storeId") or "").strip()
    code = str(d.get("storeCode") or "").strip()
    status = str(d.get("status") or "").strip().lower()
    if status not in LICENSE_STATUSES:
        return jsonify(ok=False, error="status 는 approved · pending · suspended 중 하나입니다"), 400
    if not sid and not code:
        return jsonify(ok=False, error="storeCode 또는 id 가 필요합니다"), 400
    exp_given = str(d.get("expiresAt") or "").strip()[:10]
    if exp_given and not re.match(r"^\d{4}-\d{2}-\d{2}$", exp_given):
        return jsonify(ok=False, error="expiresAt 은 YYYY-MM-DD 형식입니다"), 400
    try:
        days = int(d.get("days") or LICENSE_TERM_DAYS)
    except (TypeError, ValueError):
        days = LICENSE_TERM_DAYS
    days = max(1, min(3650, days))

    def run(c, rev):
        st = find(c, "stores", sid) if sid else find_store_by_code(c, code)
        if not st:
            raise ApiError("매장을 찾지 못했습니다", 404)
        lic = ensure_license(st)["license"]
        prev = lic["status"]
        today = _today()
        if status == "approved":
            if exp_given:
                lic["expiresAt"] = exp_given
            else:
                base = lic.get("expiresAt") or ""
                if not base or base < today:
                    base = today
                lic["expiresAt"] = _date_plus(base, days)
            lic["status"] = "approved"
            st["state"] = "active"
            st["until"] = lic["expiresAt"]
        elif status == "suspended":
            lic["status"] = "suspended"
            st["state"] = "suspended"
        else:
            lic["status"] = "pending"
            st["state"] = "pending"
        if d.get("lastPaidAt"):
            lic["lastPaidAt"] = str(d["lastPaidAt"])
        if d.get("depositName"):
            lic["depositName"] = str(d["depositName"]).strip()
        if d.get("planName"):
            lic["planName"] = str(d["planName"]).strip()
        st["license"] = lic
        put(c, "stores", str(st["id"]), st, rev)
        etype = "approve" if status == "approved" else ("suspend" if status == "suspended" else "pending")
        ev = log_billing(c, type=etype, storeId=st["id"], storeCode=lic.get("storeCode") or "",
                         storeName=st.get("name") or "", depositName=lic.get("depositName") or "",
                         amount=0, status=status, expiresAt=lic.get("expiresAt") or "",
                         note=str(d.get("note") or ("본사 승인 · %s → %s" % (prev, status))),
                         source=str(d.get("source") or "본사"))
        return [{"kind": "stores", "id": st["id"]}], {
            "store": ensure_license(st), "event": ev, "kpi": tenant_kpi(c),
        }

    return write_extra(run)


@app.post("/api/billing/webhook")
def api_billing_webhook():
    """PG(토스페이먼츠·포트원) 또는 무통장 입금 자동화가 호출하는 자동 승인 웹훅.

    {storeCode} 또는 {depositName(입금자명)} + {amount} 로 매장을 찾아
    status=approved · expiresAt +30일(또는 days) · lastPaidAt 기록 후 billing_events 에 남긴다.
    환경변수 BILLING_WEBHOOK_SECRET 이 있으면 X-Webhook-Secret 헤더가 같아야 한다.
    """
    secret = os.environ.get("BILLING_WEBHOOK_SECRET") or ""
    if secret:
        got = request.headers.get("X-Webhook-Secret") or request.headers.get("X-Billing-Secret") or ""
        if got != secret:
            return jsonify(ok=False, error="X-Webhook-Secret 검증에 실패했습니다"), 401
    d = body()
    code = str(d.get("storeCode") or "").strip()
    dep = str(d.get("depositName") or d.get("depositor") or d.get("sender") or "").strip()
    raw_amount = d.get("amount")
    try:
        amount = int(str("" if raw_amount is None else raw_amount)
                     .replace(",", "").replace("원", "").strip() or 0)
    except (TypeError, ValueError):
        amount = 0
    if not code and not dep:
        return jsonify(ok=False, error="storeCode 또는 depositName(입금자명)이 필요합니다"), 400
    if amount <= 0:
        return jsonify(ok=False, error="입금액(amount)이 필요합니다"), 400
    dedupe = str(d.get("eventId") or d.get("transactionId") or d.get("idempotencyKey") or "").strip()
    try:
        days = int(d.get("days") or LICENSE_TERM_DAYS)
    except (TypeError, ValueError):
        days = LICENSE_TERM_DAYS
    days = max(1, min(3650, days))
    method = str(d.get("method") or d.get("pg") or "무통장 입금").strip()

    def run(c, rev):
        if dedupe:
            dup = c.execute("SELECT id,at,status FROM billing_events WHERE dedupe=? LIMIT 1",
                            (dedupe,)).fetchone()
            if dup:
                return [], {"matched": True, "duplicate": True, "approved": False,
                            "event": {"id": dup["id"], "at": dup["at"], "status": dup["status"]},
                            "message": "이미 처리한 결제입니다(중복 웹훅)"}
        st = find_store_by_code(c, code) if code else find_store_by_deposit(c, dep)
        if not st:
            ev = log_billing(c, type="unmatched", storeCode=code, depositName=dep,
                             amount=amount, method=method, status="unmatched",
                             note="일치하는 매장을 찾지 못했습니다", source="웹훅", dedupe=dedupe)
            return [], {"matched": False, "approved": False, "event": ev,
                        "message": "일치하는 매장이 없습니다 · 매장코드나 입금자명을 확인해 주세요"}
        lic = ensure_license(st)["license"]
        need = int(lic.get("monthlyFee") or 0)
        if need > 0 and amount < need:
            ev = log_billing(c, type="underpaid", storeId=st["id"],
                             storeCode=lic.get("storeCode") or "",
                             storeName=st.get("name") or "",
                             depositName=dep or lic.get("depositName") or "",
                             amount=amount, method=method, status="underpaid",
                             note="입금액 부족 · 필요 %s원 / 입금 %s원" % (fmt_num(need), fmt_num(amount)),
                             source="웹훅", dedupe=dedupe)
            return [], {"matched": True, "approved": False, "store": ensure_license(st),
                        "needAmount": need, "event": ev,
                        "message": "입금액이 이용료(%s원)보다 적어 승인하지 않았습니다" % fmt_num(need)}
        today = _today()
        base = lic.get("expiresAt") or ""
        if not base or base < today:
            base = today
        lic["expiresAt"] = _date_plus(base, days)
        lic["status"] = "approved"
        lic["lastPaidAt"] = now_iso()
        st["license"] = lic
        st["state"] = "active"
        st["until"] = lic["expiresAt"]
        put(c, "stores", str(st["id"]), st, rev)
        ev = log_billing(c, type="webhook", storeId=st["id"], storeCode=lic.get("storeCode") or "",
                         storeName=st.get("name") or "",
                         depositName=dep or lic.get("depositName") or "",
                         amount=amount, method=method, status="approved",
                         expiresAt=lic["expiresAt"],
                         note="입금 자동 승인 · +%d일" % days, source="웹훅", dedupe=dedupe)
        return [{"kind": "stores", "id": st["id"]}], {
            "matched": True, "approved": True, "store": ensure_license(st),
            "storeCode": lic.get("storeCode") or "", "expiresAt": lic["expiresAt"],
            "lastPaidAt": lic["lastPaidAt"], "event": ev, "kpi": tenant_kpi(c),
            "message": "입금 확인 · %s 자동 승인 · 만료 %s" % (st.get("name") or "",
                                                       lic["expiresAt"]),
        }

    return write_extra(run)


@app.get("/api/billing/events")
def api_billing_events():
    c = db()
    try:
        init_db(c)
        try:
            limit = int(request.args.get("limit") or 50)
        except (TypeError, ValueError):
            limit = 50
        return jsonify(ok=True, events=billing_events_list(c, limit),
                       kpi=tenant_kpi(c), types=list(BILLING_TYPES.items()),
                       secret_required=bool(os.environ.get("BILLING_WEBHOOK_SECRET") or ""),
                       now_iso=now_iso())
    finally:
        c.close()



# ────────────────────────────────────────────────────────────
# v20.78 · 🖥️ PC DB 서버 모드 — 이 PC(app.py)를 매장 아이디 하나의 메인 DB 서버로
#   GET  /api/pc-server/status     지금 이 서버·이 매장이 PC DB 서버인지 · 접속 주소 · 연결 기기 · 가져오기/올리기 기록
#   POST /api/pc-server/activate   {on:true|false}  이 매장을 PC DB 서버로 켜기/끄기
#   POST /api/pc-server/pull       {source, confirm?, activate?}  클라우드(다른 서버)의 이 매장 자료를 이 PC DB 로
#   POST /api/pc-server/push       {target, confirm?}   이 PC DB 자료를 클라우드에 올려 백업(클라우드 자료 덮어쓰기)
#   GET  /api/pc-server/script     PC 서버 실행 파일(run_pc_db_server.bat · .command) — 매장 아이디·클라우드 주소 포함
#   GET  /api/pc-server/files/<name>  새 폴더에서 서버를 켜는 데 필요한 파일만 내려 준다
#   덮어쓰기는 2단계 — 상대 편에 진짜 자료(데모 시드가 아닌)가 있으면 confirm 없이는 409 로 되돌려 주고,
#   화면이 "무엇이 몇 건 바뀌는지"를 보여 준 뒤 한 번 더 누르게 한다.
# ────────────────────────────────────────────────────────────
PC_DB_KEY = "pc_server"              # state · 이 매장(DB)이 PC DB 서버로 켜져 있는지
PC_DB_LOG_KEY = "pc_server_log"      # state · 최근 가져오기/올리기 기록(최대 20건)
PC_DB_CLOUD_DEFAULT = "https://hallorder.onrender.com"
PC_DB_PORT_DEFAULT = 8787
PC_DB_GET_TIMEOUT = 75               # Render 무료 서버가 잠들었다 깨어나는 시간(20~50초)까지 기다린다
PC_DB_POST_TIMEOUT = 60
PC_DB_LOG_KEEP = 20
PC_DB_FILES = ("app.py", "index.html", "seed_data.py", "requirements.txt")
SEED_ORDER_RE = re.compile(r"^ord_s\d+_\d+$")
SEED_SETTLE_RE = re.compile(r"^stl_\d+$")
SEED_EXTRA_RE = re.compile(r"^ext_s\d+_[a-z]$")
_urlopen = urllib.request.urlopen    # 시험에서 바꿔 끼울 수 있게 한 곳에 둔다


def _err_text(e):
    return (str(e) or e.__class__.__name__)[:140]


def _request_host():
    try:
        return str(request.host or "")
    except Exception:
        return ""


def _request_hostname():
    h = _request_host()
    if h.startswith("["):                       # [::1]:8000
        return h[1:h.index("]")].lower() if "]" in h else h.lower()
    return (h.split(":")[0] or "").lower()


def _request_port():
    h = _request_host()
    try:
        if h.startswith("[") and "]:" in h:
            return int(h.split("]:", 1)[1])
        if h.count(":") == 1:
            return int(h.rsplit(":", 1)[1])
    except (TypeError, ValueError):
        pass
    for key in ("SERVER_PORT", "PORT"):
        try:
            v = int(request.environ.get(key) or os.environ.get(key) or 0)
        except (TypeError, ValueError):
            v = 0
        if v:
            return v
    return 80


def _host_is_local(host):
    """이 주소가 이 PC(또는 같은 와이파이) 안인가 — localhost · 127.x · 10.x · 192.168.x · 172.16~31.x."""
    h = str(host or "").strip().lower()
    if not h:
        return False
    if h in ("localhost", "::1", "0.0.0.0"):
        return True
    if re.match(r"^127\.", h) or re.match(r"^10\.", h) or re.match(r"^192\.168\.", h):
        return True
    if re.match(r"^172\.(1[6-9]|2\d|3[01])\.", h):
        return True
    return h.endswith(".local")


def _lan_url(tid=""):
    """같은 와이파이 기기가 스캔해 붙을 주소 — http://192.168.0.7:8787/?tenant=HS-1001 (로컬 서버가 아니면 '')."""
    if not _host_is_local(_request_hostname()):
        return ""
    ip = _lan_ipv4()
    if not ip:
        return ""
    port = _request_port()
    u = ("http://%s:%d/" % (ip, port)) if port and port not in (80, 443) else ("http://%s/" % ip)
    t = str(tid or "").strip().upper()
    return (u + "?tenant=" + t) if t else u


def normalize_source(url):
    """'hallorder.onrender.com' · 'https://…/' → 'https://hallorder.onrender.com' (끝 슬래시 제거)."""
    u = str(url or "").strip()
    if not u:
        return ""
    if not re.match(r"^https?://", u, re.I):
        u = "http://" + u
    return u.rstrip("/")


def _host_port_of(url):
    m = re.match(r"^([a-z]+)://([^/?#:]+)(?::(\d+))?", str(url or "").strip(), re.I)
    if not m:
        return "", 0
    scheme, host = m.group(1).lower(), m.group(2).lower()
    try:
        port = int(m.group(3) or (443 if scheme == "https" else 80))
    except (TypeError, ValueError):
        port = 80
    return host, port


def _same_server(url):
    """지금 이 서버 자신을 가리키는 주소인가 — 자기 자신에게 가져오기/올리기는 막는다."""
    h, p = _host_port_of(url)
    if not h:
        return False
    me = _request_hostname()
    if not me:
        return False
    if h == me or (h in ("localhost", "127.0.0.1") and me in ("localhost", "127.0.0.1", "::1")):
        return True
    try:
        if h == _lan_ipv4():
            return True
    except Exception:
        pass
    return False


def http_get_json(url, timeout=None):
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "User-Agent": "hall-order-pc-db/1.0"})
    with _urlopen(req, timeout=timeout or PC_DB_GET_TIMEOUT) as r:
        raw = r.read()
    return json.loads(raw.decode("utf-8", "replace") or "{}")


def http_post_json(url, obj, timeout=None):
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json",
                                                          "User-Agent": "hall-order-pc-db/1.0"})
    with _urlopen(req, timeout=timeout or PC_DB_POST_TIMEOUT) as r:
        raw = r.read()
    return json.loads(raw.decode("utf-8", "replace") or "{}")


def pc_db_state(c):
    d = state_json(c, PC_DB_KEY, None)
    if not isinstance(d, dict):
        d = {}
    return {"on": bool(d.get("on")), "at": str(d.get("at") or ""), "url": str(d.get("url") or ""),
            "host": str(d.get("host") or ""), "name": str(d.get("name") or ""),
            "source": str(d.get("source") or ""), "by": str(d.get("by") or "")}


def pc_db_set(c, **patch):
    """PC DB 서버 상태 저장 — 화면 자료가 아니라 서버 설정이므로 rev 는 올리지 않는다."""
    cur = pc_db_state(c)
    cur.update(patch or {})
    cur["on"] = bool(cur.get("on"))
    c.execute("BEGIN IMMEDIATE")
    try:
        set_state(c, PC_DB_KEY, dumps(cur))
        c.commit()
    except Exception:
        c.rollback()
        raise
    return cur


def pc_db_log(c, entry):
    """가져오기·올리기 기록 한 줄(최근 20건). rev 는 올리지 않는다."""
    hist = state_json(c, PC_DB_LOG_KEY, []) or []
    if not isinstance(hist, list):
        hist = []
    hist = [h for h in hist if isinstance(h, dict)]
    hist.insert(0, entry)
    hist = hist[:PC_DB_LOG_KEEP]
    c.execute("BEGIN IMMEDIATE")
    try:
        set_state(c, PC_DB_LOG_KEY, dumps(hist))
        c.commit()
    except Exception:
        c.rollback()
        raise
    return hist


def pc_db_counts(c):
    out = {}
    for kind in KINDS:
        out[kind] = int(c.execute("SELECT COUNT(*) AS n FROM entities WHERE kind=?", (kind,)).fetchone()["n"])
    try:
        out["blobs"] = int(c.execute("SELECT COUNT(*) AS n FROM blobs").fetchone()["n"])
    except Exception:
        out["blobs"] = 0
    return out


def pc_db_devices(c):
    """이 매장 DB 에 등록된 기기(meta id='devices') — 화면의 '연결된 기기'."""
    rec = find(c, "meta", "devices") or {}
    lst = rec.get("list") if isinstance(rec.get("list"), list) else []
    out = []
    for d in lst:
        if not isinstance(d, dict):
            continue
        out.append({"devId": str(d.get("devId") or ""), "name": str(d.get("name") or ""),
                    "at": str(d.get("at") or ""), "lastAt": str(d.get("lastAt") or ""),
                    "role": str(d.get("role") or ""), "revoked": bool(d.get("revoked"))})
    out.sort(key=lambda x: x.get("lastAt") or x.get("at") or "", reverse=True)
    return out


def pc_db_store_name(c, tid):
    want = str(tid or "").strip().upper()
    if not want:
        return ""
    try:
        for st in all_of(c, "stores"):
            if str(ensure_license(st)["license"].get("storeCode") or "").upper() == want:
                return str(st.get("name") or "")
    except Exception:
        pass
    return ""


def rows_demo_only(rows_by_kind, seeded_flag=True):
    """행 목록이 손대지 않은 데모 시드 그대로인가(id 규칙) — 시드 기록이 없는 예전 DB 를 위한 판단."""
    if not seeded_flag:
        return False
    for kind, rx in (("orders", SEED_ORDER_RE), ("settles", SEED_SETTLE_RE), ("extras", SEED_EXTRA_RE)):
        for r in (rows_by_kind.get(kind) or []):
            rid = str((r or {}).get("id") or "")
            if not rx.match(rid):
                return False
    return True


def pc_db_demo_only(c):
    """이 PC DB 가 아직 데모 시드 그대로인가 — 그러면 첫 가져오기에 덮어쓰기 확인을 묻지 않는다."""
    if not seeded(c):
        return False
    hist = state_json(c, PC_DB_LOG_KEY, []) or []
    if isinstance(hist, list) and any(isinstance(h, dict) and h.get("kind") in ("pull", "push") for h in hist):
        return False
    ids = state_json(c, "seed_ids", None)
    if isinstance(ids, dict):
        for kind in ("orders", "settles", "extras"):
            allowed = set(str(x) for x in (ids.get(kind) or []))
            for row in c.execute("SELECT id FROM entities WHERE kind=?", (kind,)).fetchall():
                if str(row["id"]) not in allowed:
                    return False
        return True
    # 예전 버전에서 시드된 DB(seed_ids 없음) — id 규칙으로 판단한다
    rows = {}
    for kind in ("orders", "settles", "extras"):
        rows[kind] = [{"id": r["id"]} for r in c.execute(
            "SELECT id FROM entities WHERE kind=?", (kind,)).fetchall()]
    return rows_demo_only(rows, True)


def pc_db_status(c):
    tid = tenant_id()
    pc = pc_db_state(c)
    local = _host_is_local(_request_hostname())
    devs = pc_db_devices(c)
    log = state_json(c, PC_DB_LOG_KEY, []) or []
    if not isinstance(log, list):
        log = []
    host = _request_host()
    return {
        "ok": True,
        "tenant": tid,
        "storeName": pc_db_store_name(c, tid),
        "active": bool(pc.get("on")),
        "pc": pc,
        "server": {
            "kind": "python", "local": local, "cloud": (not local),
            "host": host, "port": _request_port(),
            "url": (("http://" + host) if (local and host) else ""),
            "lanUrl": _lan_url(tid),
            "db": ("postgresql" if DB_KIND == "postgresql" else os.path.basename(db_path_for(tid))),
            "dbType": DB_KIND, "rev": get_rev(c),
        },
        "counts": pc_db_counts(c),
        "devices": {"count": len(devs), "list": devs[:12]},
        "log": [h for h in log if isinstance(h, dict)][:8],
        "demoOnly": pc_db_demo_only(c),
        "defaults": {"port": PC_DB_PORT_DEFAULT, "cloud": PC_DB_CLOUD_DEFAULT},
        "now": now_iso(),
    }


def remote_counts(source, tid):
    """다른 서버의 이 매장 기록 수 + 데모 여부(덮어쓰기 전에 보여 준다). 못 읽으면 None.

    v20.78 · 상대도 우리 서버(PC DB 서버 기능이 있는 v20.78)면 /api/pc-server/status 로 가볍게 묻고,
    예전 서버면 /api/load 로 건수만 세고 데모 여부는 id 규칙으로 판단한다.
    """
    src = normalize_source(source)
    if not src:
        return None
    tail = ("?tenant=" + tid) if tid else ""
    try:
        d = http_get_json(src + "/api/pc-server/status" + tail)
        if isinstance(d, dict) and d.get("ok") and isinstance(d.get("counts"), dict):
            cnt = d.get("counts") or {}
            return {"stores": int(cnt.get("stores") or 0), "menus": int(cnt.get("menus") or 0),
                    "orders": int(cnt.get("orders") or 0), "extras": int(cnt.get("extras") or 0),
                    "settles": int(cnt.get("settles") or 0), "meta": int(cnt.get("meta") or 0),
                    "rev": (d.get("server") or {}).get("rev"),
                    "demo": bool(d.get("demoOnly")), "via": "status"}
    except Exception:
        pass
    try:
        d = http_get_json(src + "/api/load" + tail)
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    out = {}
    rows = {}
    for kind in KINDS:
        v = d.get(kind)
        rows[kind] = v if isinstance(v, list) else []
        out[kind] = len(rows[kind])
    out["rev"] = d.get("rev")
    out["demo"] = rows_demo_only(rows, bool(d.get("seeded")))
    out["via"] = "load"
    return out


def fetch_backup_from(source, tid):
    """다른 서버(클라우드)의 이 매장 백업 JSON → (payload, error)."""
    src = normalize_source(source)
    if not src:
        return None, "가져올 서버 주소가 없습니다"
    try:
        payload = http_get_json(src + "/api/backup" + (("?tenant=" + tid) if tid else ""))
    except Exception as e:
        return None, "클라우드에서 백업을 받지 못했습니다(%s)" % _err_text(e)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        return None, "받은 백업 파일을 읽지 못했습니다"
    return payload, ""


@app.get("/api/pc-server/status")
def api_pc_db_status():
    c = db()
    try:
        init_db(c)
        return jsonify(pc_db_status(c))
    finally:
        c.close()


@app.post("/api/pc-server/activate")
def api_pc_db_activate():
    """이 매장을 PC DB 서버로 켜기/끄기 — 접속 주소(같은 와이파이)와 연결 기기를 함께 돌려준다."""
    d = body()
    tid = tenant_id()
    on = d.get("on") is not False
    c = db()
    try:
        init_db(c)
        if on:
            st = pc_db_set(c, on=True, at=now_iso(), url=str(d.get("url") or _lan_url(tid)),
                           host=_request_host(), name=pc_db_store_name(c, tid),
                           source=str(d.get("source") or ""), by=str(d.get("by") or "manual"))
        else:
            st = pc_db_set(c, on=False, at=now_iso(), by=str(d.get("by") or "manual"))
        pc_db_log(c, {"kind": ("on" if on else "off"), "at": now_iso(), "tenant": tid,
                      "url": st.get("url") or "", "by": st.get("by") or ""})
        out = pc_db_status(c)
    finally:
        c.close()
    return jsonify(out)


@app.post("/api/pc-server/pull")
def api_pc_db_pull():
    """클라우드(다른 서버)의 이 매장 자료를 이 PC DB 로 가져와 고정 저장한다(그리고 PC DB 서버로 켠다)."""
    d = body()
    tid = tenant_id()
    source = normalize_source(d.get("source") or PC_DB_CLOUD_DEFAULT)
    confirm = bool(d.get("confirm"))
    activate = d.get("activate") is not False

    payload = d.get("backup") if isinstance(d.get("backup"), dict) else None
    if payload is None:
        if not source:
            return jsonify(ok=False, error="가져올 클라우드 주소가 없습니다"), 400
        if _same_server(source):
            return jsonify(ok=False, error="지금 이 서버 자신에서는 가져올 수 없습니다 · 클라우드 주소를 확인해 주세요"), 400
        payload, err = fetch_backup_from(source, tid)
        if payload is None:
            return jsonify(ok=False, error=err, source=source), 502
    try:
        kinds, blobs, bills, want_seed, stg = parse_backup_payload(payload)
    except ValueError as e:
        return jsonify(ok=False, error=str(e), source=source), 400
    remote = {k: len(v) for k, v in kinds.items()}

    c = db()
    try:
        init_db(c)
        local = pc_db_counts(c)
        demo = pc_db_demo_only(c)
        if not confirm and not demo and (local.get("orders", 0) or local.get("settles", 0)):
            return jsonify(ok=False, needConfirm=True,
                           error="이 PC DB 에 이미 주문 %s건 · 정산 %s건이 있습니다 · 그래도 클라우드 자료로 바꿀까요?" % (
                               fmt_num(local.get("orders", 0)), fmt_num(local.get("settles", 0))),
                           local=local, remote=remote, source=source), 409
        c.execute("BEGIN IMMEDIATE")
        try:
            rev = bump(c)
            restore_into(c, rev, kinds, blobs, bills, want_seed, stg)
            c.commit()
        except Exception:
            c.rollback()
            raise
        counts = pc_db_counts(c)
        entry = {"kind": "pull", "at": now_iso(), "source": source, "rev": rev,
                 "counts": counts, "from": remote}
        pc_db_log(c, entry)
        if activate:
            pc_db_set(c, on=True, at=now_iso(), url=_lan_url(tid), host=_request_host(),
                      name=pc_db_store_name(c, tid), source=source, by="pull")
        st = pc_db_status(c)
    finally:
        c.close()
    return jsonify(ok=True, rev=rev, tenant=tid, source=source, counts=counts, remote=remote,
                   status=st, message="%s 매장 자료를 이 PC 로 가져왔습니다 · 주문 %s건 · 정산 %s건" % (
                       tid or "이", fmt_num(counts.get("orders", 0)), fmt_num(counts.get("settles", 0))))


@app.post("/api/pc-server/push")
def api_pc_db_push():
    """이 PC DB 의 이 매장 자료를 클라우드에 올려 백업한다(클라우드 자료를 이 PC 자료로 바꾼다)."""
    d = body()
    tid = tenant_id()
    target = normalize_source(d.get("target") or PC_DB_CLOUD_DEFAULT)
    confirm = bool(d.get("confirm"))
    if not target:
        return jsonify(ok=False, error="올릴 클라우드 주소가 없습니다"), 400
    if _same_server(target):
        return jsonify(ok=False, error="지금 이 서버 자신에는 올릴 수 없습니다 · 클라우드 주소를 확인해 주세요"), 400

    c = db()
    try:
        init_db(c)
        local = pc_db_counts(c)
        if not (local.get("orders", 0) or local.get("settles", 0) or local.get("menus", 0)):
            return jsonify(ok=False, error="이 PC DB 에 올릴 자료가 없습니다"), 400
        payload = build_backup(c)
    finally:
        c.close()

    remote = remote_counts(target, tid)
    if not confirm and remote is not None and not remote.get("demo") and (
            remote.get("orders", 0) or remote.get("settles", 0)):
        return jsonify(ok=False, needConfirm=True,
                       error="클라우드에 이미 주문 %s건 · 정산 %s건이 있습니다 · 이 PC 자료로 바꿀까요?" % (
                           fmt_num(remote.get("orders", 0)), fmt_num(remote.get("settles", 0))),
                       local=local, remote=remote, target=target), 409
    url = target + "/api/restore" + (("?tenant=" + tid) if tid else "")
    try:
        res = http_post_json(url, {"backup": payload})
    except Exception as e:
        return jsonify(ok=False, error="클라우드에 올리지 못했습니다(%s)" % _err_text(e), target=target), 502
    if not isinstance(res, dict) or not res.get("ok"):
        return jsonify(ok=False, error=str((res or {}).get("error") or "클라우드가 백업을 받지 않았습니다"),
                       target=target), 502

    c = db()
    try:
        init_db(c)
        entry = {"kind": "push", "at": now_iso(), "target": target,
                 "rev": res.get("rev"), "counts": local, "to": remote}
        pc_db_log(c, entry)
        st = pc_db_status(c)
    finally:
        c.close()
    return jsonify(ok=True, tenant=tid, target=target, rev=res.get("rev"), counts=local,
                   remote=remote, status=st,
                   message="이 PC 자료를 클라우드에 올렸습니다 · 주문 %s건 · 정산 %s건" % (
                       fmt_num(local.get("orders", 0)), fmt_num(local.get("settles", 0))))


@app.get("/api/pc-server/files/<path:name>")
def api_pc_db_file(name):
    """새 폴더에서 PC 서버를 켤 때 필요한 파일만 내려 준다(app.py · index.html · seed_data.py · requirements.txt)."""
    base = str(name or "").replace("\\", "/").split("/")[-1]
    if base not in PC_DB_FILES:
        return jsonify(ok=False, error="내려 줄 수 없는 파일입니다"), 404
    if not os.path.exists(os.path.join(BASE_DIR, base)):
        return jsonify(ok=False, error="이 서버에 그 파일이 없습니다"), 404
    resp = send_from_directory(BASE_DIR, base, mimetype="text/plain; charset=utf-8")
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ── PC 서버 실행 파일(run_pc_db_server) ──────────────────────
PC_DB_BAT = r"""@echo off
chcp 65001 >nul
setlocal
title 홀주문 SaaS · PC DB 서버 (__TENANT__)
cd /d "%~dp0"
set "PORT=__PORT__"
set "PC_DB_TENANT=__TENANT__"
set "PC_DB_PULL_FROM=__SOURCE__"

echo ========================================
echo   홀주문 SaaS · 내 PC 를 매장 DB 서버로 켭니다
echo   매장 아이디: __TENANT__
echo ========================================
echo.

set "PYEXE="
python --version >nul 2>&1
if not errorlevel 1 set "PYEXE=python"
if not defined PYEXE (
  py -3 --version >nul 2>&1
  if not errorlevel 1 set "PYEXE=py -3"
)
if not defined PYEXE (
  echo [오류] 파이썬이 설치되어 있지 않습니다.
  echo   1. https://www.python.org/downloads/windows/ 에서 설치하세요.
  echo   2. 설치 첫 화면에서 "Add python.exe to PATH" 를 꼭 체크하세요.
  echo   3. 설치 뒤 이 파일을 다시 더블클릭하세요.
  echo.
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo [1/4] 처음 실행이라 파이썬 환경을 만듭니다... 1~2분 걸립니다.
  %PYEXE% -m venv .venv
)
set "VPY=.venv\Scripts\python.exe"
if not exist "%VPY%" (
  echo [오류] 파이썬 환경 .venv 를 만들지 못했습니다. 위에 뜬 메시지를 확인하세요.
  pause
  exit /b 1
)

echo [2/4] 서버 파일을 확인합니다...
if exist "app.py" goto havefiles
echo      서버 파일을 __SOURCE__ 에서 내려받습니다...
"%VPY%" -c "import urllib.request; [urllib.request.urlretrieve('__SOURCE__/api/pc-server/files/'+n, n) for n in ('app.py','index.html','seed_data.py','requirements.txt')]"
:havefiles
if not exist "app.py" (
  echo [오류] 서버 파일을 받지 못했습니다. 인터넷 연결을 확인한 뒤 다시 실행하세요.
  pause
  exit /b 1
)

echo [3/4] 필요한 패키지를 확인합니다...
"%VPY%" -c "import flask" >nul 2>&1
if errorlevel 1 (
  "%VPY%" -m pip install --upgrade pip >nul 2>&1
  "%VPY%" -m pip install flask waitress
)
if exist "requirements.txt" "%VPY%" -m pip install -r requirements.txt >nul 2>&1

echo [4/4] PC DB 서버를 켭니다 · 클라우드(__SOURCE__)의 이 매장 자료를 시작할 때 자동으로 가져옵니다.
echo.
echo   이 PC 화면        : http://localhost:__PORT__/?tenant=__TENANT__
echo   같은 와이파이 기기 : http://(이 PC 의 IPv4 주소):__PORT__/?tenant=__TENANT__   (ipconfig 로 확인)
echo   * 화면의 "접속 주소 QR" 을 기기로 찍으면 바로 붙습니다.
echo   * 이 창을 닫으면 서버가 꺼집니다. 자료는 이 폴더(tenants)에 남습니다.
echo.
start "" /b "%VPY%" -c "import time,webbrowser;time.sleep(6);webbrowser.open('http://localhost:__PORT__/?tenant=__TENANT__')"
"%VPY%" app.py

echo.
echo 서버가 멈췄습니다. 창을 닫으려면 아무 키나 누르세요.
pause >nul
exit /b 0
"""

PC_DB_SH = r"""#!/bin/bash
# 홀주문 SaaS · PC DB 서버 (매장 __TENANT__)
cd "$(dirname "$0")" || exit 1
export PORT=__PORT__
export PC_DB_TENANT=__TENANT__
export PC_DB_PULL_FROM=__SOURCE__

echo "========================================"
echo "  홀주문 SaaS · 내 Mac 을 매장 DB 서버로"
echo "  매장 아이디: __TENANT__"
echo "========================================"

if [ ! -x "./.venv/bin/python" ]; then
  echo "[1/4] 처음 실행이라 파이썬 환경을 만듭니다..."
  python3 -m venv .venv || { echo "[오류] python3 가 없습니다. https://www.python.org/downloads/macos/ 에서 설치하세요."; read -r _; exit 1; }
fi
VPY="./.venv/bin/python"
if [ ! -x "$VPY" ]; then echo "[오류] 파이썬 환경 .venv 를 만들지 못했습니다."; read -r _; exit 1; fi

echo "[2/4] 서버 파일을 확인합니다..."
if [ ! -f "app.py" ]; then
  echo "     서버 파일을 __SOURCE__ 에서 내려받습니다..."
  "$VPY" -c "import urllib.request
for n in ('app.py','index.html','seed_data.py','requirements.txt'):
    try:
        urllib.request.urlretrieve('__SOURCE__/api/pc-server/files/'+n, n)
    except Exception as e:
        print('skip', n, e)"
fi
if [ ! -f "app.py" ]; then echo "[오류] 서버 파일을 받지 못했습니다. 인터넷 연결을 확인하세요."; read -r _; exit 1; fi

echo "[3/4] 필요한 패키지를 확인합니다..."
"$VPY" -c "import flask" 2>/dev/null || "$VPY" -m pip install flask waitress
[ -f "requirements.txt" ] && "$VPY" -m pip install -r requirements.txt >/dev/null 2>&1

echo "[4/4] PC DB 서버를 켭니다 · 클라우드(__SOURCE__)의 이 매장 자료를 시작할 때 자동으로 가져옵니다."
echo "   이 Mac 화면 : http://localhost:__PORT__/?tenant=__TENANT__"
echo "   * 화면의 '접속 주소 QR' 을 기기로 찍으면 바로 붙습니다."
echo "   * 이 창을 닫으면 서버가 꺼집니다. 자료는 이 폴더(tenants/)에 남습니다."
( sleep 6; open "http://localhost:__PORT__/?tenant=__TENANT__" >/dev/null 2>&1 ) &
exec "$VPY" app.py
"""


def pc_db_script_win(tid, source, port):
    return (PC_DB_BAT.replace("__TENANT__", str(tid or ""))
            .replace("__SOURCE__", normalize_source(source) or PC_DB_CLOUD_DEFAULT)
            .replace("__PORT__", str(int(port)))).replace("\n", "\r\n")


def pc_db_script_mac(tid, source, port):
    return (PC_DB_SH.replace("__TENANT__", str(tid or ""))
            .replace("__SOURCE__", normalize_source(source) or PC_DB_CLOUD_DEFAULT)
            .replace("__PORT__", str(int(port)))).replace("\r\n", "\n")


@app.get("/api/pc-server/script")
def api_pc_db_script():
    """내 PC 에서 서버를 켜는 실행 파일 — 매장 아이디와 클라우드 주소가 미리 들어 있다."""
    tid = tenant_id()
    src = normalize_source(request.args.get("source") or PC_DB_CLOUD_DEFAULT)
    want = (request.args.get("os") or "win").strip().lower()
    try:
        port = int(request.args.get("port") or PC_DB_PORT_DEFAULT)
    except (TypeError, ValueError):
        port = PC_DB_PORT_DEFAULT
    if not 1 <= port <= 65535:
        port = PC_DB_PORT_DEFAULT
    if want in ("mac", "macos", "osx", "sh", "command"):
        text, fname = pc_db_script_mac(tid, src, port), "run_pc_db_server.command"
    else:
        text, fname = pc_db_script_win(tid, src, port), "run_pc_db_server.bat"
    resp = Response(text, mimetype="text/plain")
    resp.headers["Content-Type"] = "text/plain; charset=utf-8"
    resp.headers["Content-Disposition"] = 'attachment; filename="%s"' % fname
    resp.headers["Cache-Control"] = "no-store"
    return resp


def pc_db_boot_pull(tid=None, source=None):
    """run_pc_db_server 가 켠 PC 서버가 시작하자마자 클라우드의 이 매장 자료를 가져온다.

    환경변수 PC_DB_PULL_FROM(클라우드 주소) · PC_DB_TENANT(매장 아이디) 가 있을 때만.
    """
    src = normalize_source(source if source is not None else os.environ.get("PC_DB_PULL_FROM") or "")
    t = str(tid if tid is not None else os.environ.get("PC_DB_TENANT") or "").strip().upper()
    if not src or not TENANT_ARG_RE.match(t):
        return None
    payload, err = fetch_backup_from(src, t)
    if payload is None:
        print("PC DB · 클라우드 가져오기 실패:", err)
        return None
    try:
        kinds, blobs, bills, want_seed, stg = parse_backup_payload(payload)
    except ValueError as e:
        print("PC DB · 백업 형식 오류:", e)
        return None
    c = db_for_tenant(t)
    try:
        init_db(c, t)
        c.execute("BEGIN IMMEDIATE")
        try:
            rev = bump(c)
            restore_into(c, rev, kinds, blobs, bills, want_seed, stg)
            c.commit()
        except Exception:
            c.rollback()
            raise
        counts = pc_db_counts(c)
        pc_db_log(c, {"kind": "pull", "at": now_iso(), "source": src, "rev": rev,
                      "counts": counts, "auto": True})
        pc_db_set(c, on=True, at=now_iso(), url="", host="", name=pc_db_store_name(c, t),
                  source=src, by="boot")
    finally:
        c.close()
    print("PC DB · %s 매장 자료를 %s 에서 가져왔습니다 (rev %s · 주문 %s건 · 정산 %s건)" % (
        t, src, rev, counts.get("orders", 0), counts.get("settles", 0)))
    return counts


PC_DB_BOOT = {"started": False}


def pc_db_boot_thread():
    """시작할 때 한 번만 — PC_DB_PULL_FROM·PC_DB_TENANT 가 있으면 자동 가져오기 스레드를 띄운다."""
    if PC_DB_BOOT["started"]:
        return None
    if not (os.environ.get("PC_DB_PULL_FROM") and os.environ.get("PC_DB_TENANT")):
        return None
    PC_DB_BOOT["started"] = True

    def run():
        time.sleep(1.5)   # 서버가 먼저 뜨고, 화면이 붙을 틈을 준다
        try:
            pc_db_boot_pull()
        except Exception as e:  # 자동 가져오기가 실패해도 서버는 그대로 쓴다
            print("PC DB · 자동 가져오기 오류:", e)

    th = threading.Thread(target=run, name="pc-db-boot-pull", daemon=True)
    th.start()
    return th


# ────────────────────────────────────────────────────────────
# 페이지 서빙 (공개 웹서버 배포팩에서 사용 / 미니앱에서는 그냥 무해)
# ────────────────────────────────────────────────────────────
@app.get("/")
@app.get("/index.html")
def page():
    if os.path.exists(os.path.join(BASE_DIR, "index.html")):
        resp = send_from_directory(BASE_DIR, "index.html", mimetype="text/html")
        resp.headers["Cache-Control"] = "no-store"
        return resp
    return jsonify(ok=True, service="hall-order-saas", api="/api/load",
                   hint="index.html 을 이 폴더에 두면 / 에서 열립니다")


@app.errorhandler(413)
def too_large(e):
    return jsonify(ok=False, error="요청 본문이 너무 큽니다(사진은 1장씩 /api/blob 으로 올려 주세요)"), 413


# ────────────────────────────────────────────────────────────
# 실행
# ────────────────────────────────────────────────────────────
ho_auth.init_app(app, globals())   # 모든 /api/* 앞에 로그인·역할 검사
init_db()

try:  # v20.78 · run_pc_db_server 로 켠 PC DB 서버는 시작하자마자 클라우드의 이 매장 자료를 가져온다
    pc_db_boot_thread()
except Exception:  # pragma: no cover - 자동 가져오기가 실패해도 서버는 그대로 뜬다
    pass
try:  # v21.08 · 요청이 없어도 60초마다 자동 백업 시각(KST)을 확인하는 백그라운드 스레드 — 태블릿이 꺼져 있어도 서버가 돌린다
    auto_backup_boot_thread()
except Exception:  # pragma: no cover - 스레드 시작이 실패해도 서버는 그대로 뜬다
    pass

if __name__ == "__main__":
    port = int(os.environ.get("PORT") or 8000)
    host = os.environ.get("HOST") or "0.0.0.0"
    try:
        from waitress import serve  # 운영용(윈도우에서도 잘 돈다)
        print("홀주문 SaaS · waitress http://%s:%d  (DB: %s)" % (host, port, db_label()))
        serve(app, host=host, port=port, threads=8)
    except ImportError:
        print("홀주문 SaaS · flask dev server http://%s:%d  (DB: %s)" % (host, port, db_label()))
        app.run(host=host, port=port, threaded=True, debug=False)
