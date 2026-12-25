# -*- coding: utf-8 -*-
"""홀주문 SaaS · 인증/권한 모듈 (auth.py)

app.py 에는 한 줄(ho_auth.init_app(app, globals()))만 붙이면 된다(apply_patch.py 가 자동으로 해 준다).

무엇을 하나
  · 모든 /api/* 요청 앞에서 토큰·역할(admin/counter/kitchen/hall/guest)을 검사한다.
  · 관리자 비밀번호(scrypt 해시) 로그인 → 기기 토큰 발급. 직원 기기는 '기기 연결 코드'로 등록.
  · 손님 QR 은 서명된 QR 토큰(qt) → 2시간짜리 손님 세션 토큰으로 바뀌고, 그 테이블 주문만 올릴 수 있다.
  · 토큰은 HMAC 서명이라 인터넷이 끊긴 매장 PC 서버에서도 검증된다(AUTH_SECRET 을 서버들이 같게 둘 것).
  · 로그인 실패 잠금, 기기 해제(즉시), 관리자 비번 변경 시 기존 관리자 토큰 무효화, CORS 제한.

환경변수
  AUTH_SECRET            매장(store) 토큰 서명 키(필수 권장). 클라우드와 매장 PC 서버가 같아야 한다.
  HQ_SECRET              본사(hq) 토큰 전용 서명 키 — AUTH_SECRET 과 분리(없으면 본사 API 가 꺼진다 · Fail-Closed).
  SETUP_KEY              최초 관리자·본사 마스터 설정 때 요구하는 키 — 비어 있으면 최초 설정을 503 으로 막는다(Fail-Closed).
  BILLING_WEBHOOK_SECRET 결제 웹훅 비밀(없으면 웹훅을 막는다).
  CORS_ORIGINS           허용할 웹 주소들(쉼표 · 정확 일치). 예: https://hallorder.onrender.com
  HO_CORS_ALLOW_ALL=1    예전처럼 CORS 전체 허용(매장 LAN 전용 서버에서만).
  HO_CSRF_MODE           상태 변경 요청 CSRF 검사 — enforce(기본) · log(로그만) · off
  GUEST_ALLOWED_CIDRS    손님 세션을 줄 수 있는 IP 대역(쉼표). 매장 PC 서버에서 192.168.0.0/16 처럼.
  AUTH_STAFF_DAYS        직원 기기 토큰 유효일(기본 90)
  AUTH_GUEST_SECONDS     손님 세션 초(기본 7200)
  AUTH_RL_LOGIN_PER_MIN  로그인 시도 슬라이딩 윈도우 한도(분당 · IP 별 · 기본 20)
  HQ_TOKEN_HOURS         본사 토큰 유효 시간(기본 12)
  HO_TRUST_PROXY=1       X-Forwarded-For 를 믿는다(Render 에서는 자동 · app.py 의 ProxyFix).
"""
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import threading
import time
from urllib.parse import urlsplit

from flask import g, jsonify, request, send_from_directory

ADMIN = ("admin",)
CASH = ("admin", "counter")
STAFF = ("admin", "counter", "kitchen", "hall")
ANY = STAFF + ("guest",)
PUBLIC = None
DEVICE_ROLES = ("admin", "counter", "kitchen", "hall")

STAFF_TOKEN_DAYS = int(os.environ.get("AUTH_STAFF_DAYS", "90") or 90)
GUEST_TOKEN_SECONDS = int(os.environ.get("AUTH_GUEST_SECONDS", "7200") or 7200)
QR_TOKEN_DAYS = 400
PAIR_CODE_SECONDS = 600
LOGIN_MAX_FAILS = 5
LOGIN_LOCK_SECONDS = 900
GLOBAL_MAX_FAILS = 15            # 매장 전체(IP 위조 대비) 실패 한도
GUEST_POSTS_PER_MIN = 10
MIN_PASSWORD_LEN = 8

# v21.04 · 보안 Phase 1 — HQ 토큰 · 슬라이딩 윈도우 레이트리밋
HQ_TOKEN_HOURS = int(os.environ.get("HQ_TOKEN_HOURS", "12") or 12)
RATE_WINDOW_SECONDS = 60
LOGIN_MAX_PER_WINDOW = int(os.environ.get("AUTH_RL_LOGIN_PER_MIN", "20") or 20)
SETUP_MAX_PER_WINDOW = int(os.environ.get("AUTH_RL_SETUP_PER_MIN", "10") or 10)
PAIR_MAX_PER_WINDOW = int(os.environ.get("AUTH_RL_PAIR_PER_MIN", "20") or 20)
GUEST_SESSION_MAX_PER_WINDOW = int(os.environ.get("AUTH_RL_GUEST_PER_MIN", "120") or 120)
PASSWORD_MAX_PER_WINDOW = int(os.environ.get("AUTH_RL_PASSWORD_PER_MIN", "10") or 10)
# v21.05 · 기기 상태(해제·역할) 캐시 TTL — 1초. 해제·역할 변경 때는 _invalidate_device_cache 로 바로 지운다.
DEVICE_STATE_TTL = 1

_ns = {}                         # app.py 의 globals() (db, body, tenant_id, KIND_ALIAS …)
_SECRET = None
_ensured = set()
_hq_ensured = set()
_cache = {}
_cache_lock = threading.Lock()
_guest_hits = {}
_rl_hits = {}                    # 슬라이딩 윈도우 기록 — bucket|ip -> [epoch …]
_rl_lock = threading.Lock()


# ──────────────────────────── 기본 도구 ────────────────────────────
def _now():
    return int(time.time())


def _b64e(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _secret():
    global _SECRET
    if _SECRET:
        return _SECRET
    s = (os.environ.get("AUTH_SECRET") or "").strip()
    if not s:
        p = os.path.join(_ns.get("DATA_DIR") or os.getcwd(), ".auth_secret")
        try:
            if os.path.exists(p):
                s = open(p, "r").read().strip()
            if not s:
                s = secrets.token_hex(32)
                with open(p, "w") as f:
                    f.write(s)
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass
        except OSError:
            s = secrets.token_hex(32)   # 파일을 못 쓰면 이번 실행 동안만 유효
    _SECRET = s.encode()
    return _SECRET


def _hq_secret():
    """본사(hq) 전용 서명 키 — 매장 AUTH_SECRET 과 절대 섞지 않는다. 없으면 None(본사 인증 꺼짐)."""
    s = (os.environ.get("HQ_SECRET") or "").strip()
    return s.encode() if s else None


def make_token(payload, secret=None):
    raw = _b64e(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode())
    key = secret if secret is not None else _secret()
    sig = _b64e(hmac.new(key, raw.encode(), hashlib.sha256).digest())
    return raw + "." + sig


def read_token(tok, kinds=None, secret=None):
    try:
        raw, sig = str(tok or "").split(".")
        key = secret if secret is not None else _secret()
        want = _b64e(hmac.new(key, raw.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, want):
            return None
        p = json.loads(_b64d(raw).decode())
        if not isinstance(p, dict) or int(p.get("exp") or 0) < _now():
            return None
        if kinds and p.get("k") not in kinds:
            return None
        return p
    except Exception:
        return None


def make_hq_token(payload):
    """본사 토큰(k:"hq") — HQ_SECRET 으로만 서명한다. 키가 없으면 None."""
    sec = _hq_secret()
    if not sec:
        return None
    return make_token(payload, secret=sec)


def read_hq_token(tok):
    """본사 토큰만 읽는다(k:"hq" · HQ_SECRET 서명). 매장 토큰(k:"store"/"gst")은 절대 통과하지 않는다."""
    sec = _hq_secret()
    if not sec:
        return None
    return read_token(tok, ("hq",), secret=sec)


def hash_pw(pw):
    salt = os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return "scrypt$%s$%s" % (_b64e(salt), _b64e(h))


def check_pw(pw, stored):
    try:
        algo, s, h = str(stored).split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(pw.encode(), salt=_b64d(s), n=2 ** 14, r=8, p=1, dklen=32)
        return hmac.compare_digest(_b64e(got), h)
    except Exception:
        return False


def _tenant():
    try:
        return _ns["tenant_id"]()
    except Exception:
        return ""


def _body():
    try:
        return _ns["body"]()
    except Exception:
        return {}


def client_ip():
    # v21.04 · 보안 Phase 1 — Render/프록시 뒤에서는 app.py 의 ProxyFix(x_for=1) 가
    #   X-Forwarded-For 의 '마지막'(프록시가 붙인) 주소를 request.remote_addr 로 바꿔 둔다.
    #   예전처럼 XFF 첫 값(클라이언트가 마음대로 넣을 수 있는 값)을 믿지 않는다 — 레이트리밋·잠금 우회 방지.
    if request.remote_addr:
        return request.remote_addr
    if os.environ.get("RENDER") or os.environ.get("HO_TRUST_PROXY") == "1":
        parts = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
        if parts:
            return parts[-1]
    return ""


def _err(msg, code, **extra):
    out = dict(ok=False, error=msg)
    out.update(extra)
    return jsonify(out), code


def _setup_key():
    """SETUP_KEY 환경변수(공백 제거). 비어 있으면 최초 설정은 Fail-Closed 로 막는다."""
    return (os.environ.get("SETUP_KEY") or "").strip()


def _setup_key_error(d):
    """최초 설정(매장 · 본사) 공통 SETUP_KEY 검사. 문제가 없으면 None, 있으면 오류 응답."""
    key = _setup_key()
    if not key:
        return _err("SETUP_KEY 가 서버에 설정되지 않아 최초 설정이 막혀 있습니다", 503)
    if not hmac.compare_digest(str((d or {}).get("setupKey") or ""), key):
        return _err("설정 키가 맞지 않습니다", 403)
    return None


# ──────────────────────────── 슬라이딩 윈도우 레이트리밋 ────────────────────────────
def rate_check(bucket, limit, window=RATE_WINDOW_SECONDS):
    """같은 IP 가 window 초 안에 limit 번을 넘기면 dict(초과) · 여유 있으면 None.

    v21.04 · 고정 창이 아니라 호출 시각을 저장하는 슬라이딩 윈도우다.
    (무료 Render 2워커 단계에서는 워커별 인메모리 — 실제 한도는 워커 수만큼 움직일 수 있다.)
    """
    try:
        limit = int(limit)
        window = float(window)
    except (TypeError, ValueError):
        return None
    if limit <= 0 or window <= 0:
        return None
    key = "%s|%s" % (bucket, client_ip() or "-")
    now = time.time()
    with _rl_lock:
        arr = [t for t in _rl_hits.get(key, []) if now - t < window]
        if len(arr) >= limit:
            _rl_hits[key] = arr
            return {"retryAfter": max(1, int(window - (now - arr[0])) + 1), "limit": limit}
        arr.append(now)
        _rl_hits[key] = arr
        if len(_rl_hits) > 20000:      # 오래된 칸 정리
            for k in [k for k, v in list(_rl_hits.items()) if not v or now - v[-1] >= 3600]:
                _rl_hits.pop(k, None)
    return None


def _rl_reject(hit):
    resp = jsonify(ok=False, error="요청이 너무 많습니다. 잠시 후 다시 시도해 주세요", retryAfter=hit["retryAfter"])
    return resp, 429, {"Retry-After": str(hit["retryAfter"])}


def _rl_reset():
    """시험용 — 레이트리밋 기록을 비운다."""
    with _rl_lock:
        _rl_hits.clear()


# ──────────────────────────── CSRF (Sec-Fetch-Site + 정확한 Origin) ────────────────────────────
CSRF_METHODS = ("POST", "PUT", "PATCH", "DELETE")
CSRF_EXEMPT = ("/api/billing/webhook",)     # 서버 대 서버 · 자체 비밀(BILLING_WEBHOOK_SECRET)


def _csrf_mode():
    m = (os.environ.get("HO_CSRF_MODE") or "enforce").strip().lower()
    if m in ("off", "0", "false", "disabled", "none"):
        return "off"
    if m in ("log", "log-only", "report", "warn"):
        return "log"
    return "enforce"


def _norm_origin(v):
    """'scheme://host[:port]' 만 정규화해 돌려준다(경로·쿼리·사용자정보·기본 포트 정리). 아니면 ''."""
    try:
        s = str(v or "").strip()
        if not s:
            return ""
        u = urlsplit(s)
        scheme = (u.scheme or "").lower()
        if scheme not in ("http", "https") or not u.hostname:
            return ""
        if u.username or u.password or u.query or u.fragment or u.path not in ("", "/"):
            return ""
        host = u.hostname.lower()
        port = u.port
        if ":" in host:
            host = "[%s]" % host
        if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
            return "%s://%s" % (scheme, host)
        return "%s://%s:%d" % (scheme, host, port)
    except Exception:
        return ""


def _allowed_origins():
    out = set()
    own = _norm_origin("%s://%s" % (request.scheme or "http", request.host or ""))
    if own:
        out.add(own)
    for x in (os.environ.get("CORS_ORIGINS") or "").split(","):
        n = _norm_origin(x)
        if n:
            out.add(n)
    return out


def _origin_allowed(origin):
    o = _norm_origin(origin)
    return bool(o) and o in _allowed_origins()


def _csrf_guard():
    """상태 변경 요청 출처 검사 — Sec-Fetch-Site: cross-site 차단 + Origin 정확 일치(같은 출처 또는 CORS_ORIGINS).

    Origin · Sec-Fetch-Site 가 둘 다 없는 요청(curl · 서버 대 서버 · 시험 도구)은 통과시킨다(토큰 인증은 그대로 필요).
    Origin 이 허용 목록과 정확히 일치하면 cross-site 여도 통과(CORS_ORIGINS 로 명시 허용한 출처).
    same-site 는 신뢰하지 않는 서브도메인(CNAME 등)을 대비해 Origin 이 허용 목록에 없으면 막는다.
    HO_CSRF_MODE=log 면 차단하지 않고 로그만 남긴다 · off 면 끈다.
    """
    if request.method not in CSRF_METHODS:
        return None
    path = (request.path or "").rstrip("/") or "/"
    if not path.startswith("/api/") or path in CSRF_EXEMPT:
        return None
    mode = _csrf_mode()
    if mode == "off":
        return None
    sfs = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    origin = request.headers.get("Origin")
    why = ""
    if origin is not None and _origin_allowed(origin):
        why = ""                      # 같은 출처 또는 CORS_ORIGINS 허용 목록과 정확히 일치
    elif sfs == "cross-site":
        why = "cross-site"
    elif origin is not None:
        why = "origin-mismatch"
    elif sfs == "same-site":
        why = "same-site"
    if not why:
        return None
    try:
        print("[csrf] %s %s ip=%s sfs=%s origin=%r mode=%s reason=%s"
              % (request.method, path, client_ip(), sfs, origin, mode, why))
    except Exception:
        pass
    if mode == "log":
        return None
    return _err("다른 사이트에서 보낸 요청이라 차단했습니다", 403, auth="csrf")


# ──────────────────────────── DB ────────────────────────────
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS auth_admin(id TEXT PRIMARY KEY, pw TEXT NOT NULL, updated_at INTEGER)",
    "CREATE TABLE IF NOT EXISTS auth_kv(k TEXT PRIMARY KEY, v TEXT)",
    "CREATE TABLE IF NOT EXISTS auth_devices(id TEXT PRIMARY KEY, name TEXT, role TEXT, "
    "created_at INTEGER, last_seen INTEGER, revoked INTEGER, ip TEXT)",
    "CREATE TABLE IF NOT EXISTS auth_pair(code_hash TEXT PRIMARY KEY, role TEXT, name TEXT, exp INTEGER)",
    "CREATE TABLE IF NOT EXISTS auth_fail(k TEXT PRIMARY KEY, fails INTEGER, locked_until INTEGER, last_at INTEGER)",
)


def _conn():
    # v20.98 · PostgreSQL 호환 — app.py 의 db() 가 SQLite 연결 또는 PgConn(psycopg2 RealDictCursor)을 주고,
    #   PgConn.execute() 가 ? → %s 로 바꿔 준다. DDL 도 매장 스키마(auth 테이블은 매장 스키마 안)에 만든다.
    #   워커 두 개가 처음 동시에 CREATE TABLE IF NOT EXISTS 를 보내면 PostgreSQL 이 중복 객체(23505·42P07 등)를
    #   낼 수 있어(pg_type_typname_nsp_index 경쟁) SQLite 와 달리 그 오류만은 건너뛴다 — 나머지는 그대로 올린다.
    c = _ns["db"]()
    key = (_tenant(), _ns.get("DB_KIND"))
    if key not in _ensured:
        for s in _SCHEMA:
            try:
                c.execute(s)
            except Exception as e:
                if getattr(e, "pgcode", None) not in ("23505", "42P07", "42P06", "42710"):
                    raise
        _ensured.add(key)
    return c


def _hq_conn():
    """v21.04 · 본사(HQ) 전용 저장소 — 매장 스키마(ho_t_*)가 아닌 기본 스키마(public / hall_order.db).
    매장 auth_* · entities 테이블과 이름이 겹치지 않는다(auth_hq_admin · auth_hq_kv · auth_hq_fail)."""
    c = _ns["db_for_tenant"]("")
    key = _ns.get("DB_KIND")
    if key not in _hq_ensured:
        for s in _HQ_SCHEMA:
            try:
                c.execute(s)
            except Exception as e:
                if getattr(e, "pgcode", None) not in ("23505", "42P07", "42P06", "42710"):
                    raise
        _hq_ensured.add(key)
    return c


_HQ_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS auth_hq_admin(id TEXT PRIMARY KEY, admin_id TEXT NOT NULL, pw TEXT NOT NULL, updated_at INTEGER)",
    "CREATE TABLE IF NOT EXISTS auth_hq_kv(k TEXT PRIMARY KEY, v TEXT)",
    "CREATE TABLE IF NOT EXISTS auth_hq_fail(k TEXT PRIMARY KEY, fails INTEGER, locked_until INTEGER, last_at INTEGER)",
)


def _cached(key, ttl, fn):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _cache_lock:
        _cache[key] = (now, val)
    return val


def _cache_clear():
    with _cache_lock:
        _cache.clear()


def _invalidate_device_cache(devid=None):
    """v21.05 · 기기 상태 캐시를 즉시 지운다 — 해제·역할 변경이 같은 초 안에도 바로 반영되게.

    devid 를 주면 그 기기 칸만, 없으면 기기 상태 칸 전부를 지운다(비밀번호·QR 세대 캐시는 그대로).
    """
    with _cache_lock:
        for k in [k for k in _cache if isinstance(k, tuple) and k[0] == "dev"
                  and (devid is None or k[2] == devid)]:
            _cache.pop(k, None)


def _kv_get(c, k, default=""):
    r = c.execute("SELECT v FROM auth_kv WHERE k=?", (k,)).fetchone()
    return r["v"] if r else default


def _kv_set(c, k, v):
    # v20.98 · SELECT 뒤 INSERT/UPDATE 는 동시 요청에서 유니크 충돌이 날 수 있어 한 문장 upsert 로 쓴다.
    #   ON CONFLICT(k) DO UPDATE 는 SQLite(3.24+) 와 PostgreSQL 둘 다 그대로 통한다(pg_sql 은 손대지 않는다).
    c.execute("INSERT INTO auth_kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))
    _cache_clear()


def _epochs():
    """(비밀번호 세대, QR 세대) — 5초 캐시."""
    t = _tenant()

    def load():
        c = _conn()
        try:
            return (_kv_get(c, "pw_epoch", "0"), _kv_get(c, "qr_epoch", "0"))
        finally:
            c.close()
    return _cached(("ep", t), 5, load)


def _device_state(devid):
    t = _tenant()

    def load():
        c = _conn()
        try:
            # v21.05 · role 도 함께 읽어 토큰의 역할과 다르면 바로 다시 로그인하게 한다
            r = c.execute("SELECT revoked, last_seen, role FROM auth_devices WHERE id=?", (devid,)).fetchone()
            if not r:
                return None            # 이 서버에 기록이 없으면(오프라인 매장 서버 등) 서명만 믿는다
            now = _now()
            if now - int(r["last_seen"] or 0) > 60:
                c.execute("UPDATE auth_devices SET last_seen=? WHERE id=?", (now, devid))
            return {"revoked": bool(r["revoked"]), "role": str(r["role"] or "")}
        finally:
            c.close()
    return _cached(("dev", t, devid), DEVICE_STATE_TTL, load)


# ──────────────────────────── 실패 잠금 ────────────────────────────
def _fail_keys(scope):
    t = _tenant() or "_"
    return ["%s|%s|ip|%s" % (scope, t, client_ip()), "%s|%s|all" % (scope, t)]


def _locked_for(c, keys):
    now = _now()
    left = 0
    for k in keys:
        r = c.execute("SELECT locked_until FROM auth_fail WHERE k=?", (k,)).fetchone()
        if r and int(r["locked_until"] or 0) > now:
            left = max(left, int(r["locked_until"]) - now)
    return left


def _register_fail(c, keys):
    now = _now()
    for k in keys:
        limit = GLOBAL_MAX_FAILS if k.endswith("|all") else LOGIN_MAX_FAILS
        r = c.execute("SELECT fails, locked_until, last_at FROM auth_fail WHERE k=?", (k,)).fetchone()
        fails = 0
        if r and now - int(r["last_at"] or 0) < LOGIN_LOCK_SECONDS:
            fails = int(r["fails"] or 0)
        fails += 1
        locked = 0
        if fails >= limit:
            locked, fails = now + LOGIN_LOCK_SECONDS, 0
        if r:
            c.execute("UPDATE auth_fail SET fails=?, locked_until=?, last_at=? WHERE k=?", (fails, locked, now, k))
        else:
            c.execute("INSERT INTO auth_fail(k,fails,locked_until,last_at) VALUES(?,?,?,?)", (k, fails, locked, now))


def _clear_fail(c, keys):
    for k in keys:
        c.execute("DELETE FROM auth_fail WHERE k=?", (k,))


# ──────────────────────────── 기기·토큰 ────────────────────────────
def _clean_name(v, default):
    s = re.sub(r"[\x00-\x1f<>]", "", str(v or "")).strip()[:40]
    return s or default


def _register_device(c, name, role, devid=None):
    now = _now()
    if devid and re.match(r"^dev_[0-9a-f]{12}$", str(devid)):
        r = c.execute("SELECT role FROM auth_devices WHERE id=?", (devid,)).fetchone()
        if r and r["role"] == role == "admin":
            c.execute("UPDATE auth_devices SET name=?, last_seen=?, revoked=0, ip=? WHERE id=?",
                      (name, now, client_ip(), devid))
            _invalidate_device_cache(devid)      # v21.05 · 다시 로그인한 기기의 해제·역할 상태를 바로 갱신
            return devid
    devid = "dev_" + secrets.token_hex(6)
    c.execute("INSERT INTO auth_devices(id,name,role,created_at,last_seen,revoked,ip) VALUES(?,?,?,?,?,0,?)",
              (devid, name, role, now, now, client_ip()))
    _invalidate_device_cache(devid)
    return devid


def _issue_device_token(devid, role, name, pw_epoch):
    now = _now()
    # v21.04 · 보안 Phase 1 — 매장 토큰 종류 k:"store" (예전 k:"dev" 토큰은 _guard 가 계속 받아 준다)
    return make_token({"k": "store", "t": _tenant(), "r": role, "d": devid, "n": name,
                       "pe": pw_epoch if role == "admin" else "", "iat": now,
                       "exp": now + STAFF_TOKEN_DAYS * 86400})


def _token_reply(tok, role, devid, name):
    return jsonify(ok=True, token=tok, role=role, deviceId=devid, name=name,
                   tenant=_tenant(), expiresInDays=STAFF_TOKEN_DAYS)


def _admin_exists(c):
    return bool(c.execute("SELECT 1 AS x FROM auth_admin WHERE id='admin'").fetchone())


# ──────────────────────────── 접근 규칙 ────────────────────────────
# (메서드, 경로, 허용 역할) — 위에서부터 첫 일치. 경로가 /로 끝나면 접두어 일치.
POLICY = [
    ("GET", "/api/health", PUBLIC),
    ("GET", "/api/auth/status", PUBLIC),
    ("POST", "/api/auth/setup", PUBLIC),
    ("POST", "/api/auth/login", PUBLIC),
    ("POST", "/api/auth/pair", PUBLIC),
    ("POST", "/api/auth/guest-session", PUBLIC),
    ("GET", "/api/auth/me", ANY),
    ("POST", "/api/auth/devices/role", ADMIN),         # v21.05 · 기기 역할 변경(관리자 전용)
    ("POST", "/api/billing/webhook", PUBLIC),          # 자체 비밀(BILLING_WEBHOOK_SECRET)로 보호
    ("GET", "/api/blob/", PUBLIC),                     # <img src> 는 헤더를 못 보낸다 — 메뉴 사진은 공개
    ("GET", "/api/photo/", PUBLIC),
    ("GET", "/api/load", ANY),
    ("GET", "/api/sync", ANY),
    ("POST", "/api/order", ANY),
    ("POST", "/api/push", ANY),                        # 종류별 세부 검사는 _check_push
    ("POST", "/api/order/update", STAFF),
    ("POST", "/api/order/confirm", STAFF),
    ("POST", "/api/order/delete", CASH),
    ("POST", "/api/extra", STAFF),
    ("POST", "/api/extra/update", STAFF),
    ("POST", "/api/extra/delete", CASH),
    ("POST", "/api/settle", CASH),
    ("POST", "/api/settle/update", CASH),
    ("POST", "/api/settle/cancel", CASH),
    ("POST", "/api/merge", CASH),
    ("POST", "/api/unmerge", CASH),
    ("POST", "/api/split", CASH),
    ("GET", "/api/lan-scan", CASH),
]
DEFAULT_ROLES = ADMIN        # 위에 없는 /api/* 는 전부 관리자 전용(reset·restore·backup·store·menu·tenant·pc-server …)


def _roles_for(method, path):
    for m, p, roles in POLICY:
        if m != method:
            continue
        if p.endswith("/"):
            if path.startswith(p):
                return roles, True
        elif path == p:
            return roles, True
    return DEFAULT_ROLES, False


def _bearer():
    h = request.headers.get("Authorization", "")
    if h.lower().startswith("bearer "):
        return h[7:].strip()
    return ""


def _guest_rate_ok(devid):
    now = time.time()
    hits = [x for x in _guest_hits.get(devid, []) if now - x < 60]
    if len(hits) >= GUEST_POSTS_PER_MIN:
        _guest_hits[devid] = hits
        return False
    hits.append(now)
    _guest_hits[devid] = hits
    if len(_guest_hits) > 5000:
        _guest_hits.clear()
    return True


def _as_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


# ──────────────────────────── v21.12 · 보안 패치 H-1 · H-2 ────────────────────────────
#   H-1 저장형 XSS — 주문 id·no 가 직원 화면 HTML 로 그대로 들어간다 → 손님 주문은 안전한 패턴만 허용
#   H-2 손님 IDOR — 남의 테이블 주문 id 로 덮어쓰기 → 기존 주문의 table·storeId 를 손님 세션 토큰과 대조
ORDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
ORDER_NO_MAX = 999999


def order_id_ok(v):
    """v21.12 · 주문 id 허용 패턴 — 영문·숫자·하이픈·언더스코어 1~64자(따옴표·꺾쇠 등 HTML 문자 불가)."""
    return bool(ORDER_ID_RE.match(str(v or "")))


def order_no_int(v):
    """v21.12 · 주문 no — 0 이상 정수(또는 숫자 문자열)만 허용해 int 로 돌려준다. 그 밖은 None."""
    if v is None or v == "":
        return 0
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        n = v
    elif isinstance(v, float) and v.is_integer():
        n = int(v)
    elif isinstance(v, str) and v.strip().isdigit() and len(v.strip()) <= 6:
        n = int(v.strip())
    else:
        return None
    return n if 0 <= n <= ORDER_NO_MAX else None


def _guest_order_err(p, obj, eid=None):
    """v21.12 · 손님 주문 검사 — 문제가 있으면 (HTTP 상태, 메시지), 통과면 None.

    · H-1 — id 는 안전한 패턴만(400) · no 는 정수만(400)
    · H-2 — storeId·table 은 손님 세션 토큰과 같아야(403) · confirmedAt 은 손님이 정할 수 없다(403)"""
    if not isinstance(obj, dict):
        return (403, "이 테이블의 주문이 아닙니다")
    oid = str(eid if eid is not None else (obj.get("id") or "")).strip()
    if oid and not order_id_ok(oid):
        return (400, "주문 id 형식이 올바르지 않습니다")
    if order_no_int(obj.get("no")) is None:
        return (400, "주문 번호(no)는 정수만 허용됩니다")
    if obj.get("confirmedAt"):
        return (403, "이 테이블의 주문이 아닙니다")      # 손님이 스스로 '확인됨'으로 만들 수 없다
    if p.get("s") and str(obj.get("storeId") or "") != str(p["s"]):
        return (403, "이 테이블의 주문이 아닙니다")
    if p.get("tb") is not None and _as_int(obj.get("table")) != _as_int(p["tb"]):
        return (403, "이 테이블의 주문이 아닙니다")
    return None


def _guest_order_ok(p, obj):
    """예전 이름 호환 — 손님 주문 검사 통과 여부(bool)."""
    return _guest_order_err(p, obj) is None


def _guest_owns_order(p, cur):
    """v21.12 · H-2 — 기존 주문이 이 손님 세션(토큰)의 테이블·매장 것인가.

    토큰에 매장(s)이나 테이블(tb)이 없으면 기존 주문을 덮어쓸 수 없다(False)."""
    if not isinstance(cur, dict) or not isinstance(p, dict):
        return False
    if not p.get("s") or p.get("tb") is None:
        return False
    if str(cur.get("storeId") or "") != str(p["s"]):
        return False
    return _as_int(cur.get("table")) == _as_int(p["tb"])


def _check_push(p):
    """/api/push 의 변경 종류를 역할별로 제한한다. 문제가 있으면 오류 응답, 없으면 None."""
    role = p["r"]
    if role == "admin":
        return None
    d = request.get_json(silent=True) or {}
    changes = d.get("changes") if isinstance(d.get("changes"), list) else (
        [d["change"]] if isinstance(d.get("change"), dict) else [])
    alias = _ns.get("KIND_ALIAS") or {}
    for ch in changes:
        if not isinstance(ch, dict):
            continue
        kind = alias.get(str(ch.get("kind") or ""))
        obj = ch.get("obj") if isinstance(ch.get("obj"), dict) else {}
        eid = str(ch.get("id") or obj.get("id") or "")
        op = str(ch.get("op") or "set").lower()
        deleting = op in ("del", "delete", "rm")
        if role == "guest":
            if kind != "orders" or deleting:
                return _err("손님 화면에서는 이 요청을 보낼 수 없습니다", 403, auth="forbidden")
            bad = _guest_order_err(p, obj, eid)      # v21.12 · H-1 id·no 패턴(400) · H-2 테이블·매장 대조(403)
            if bad:
                if bad[0] == 403:
                    return _err(bad[1], bad[0], auth="forbidden")
                return _err(bad[1], bad[0])
            continue
        if kind in ("stores", "menus"):
            return _err("매장·메뉴 변경은 관리자만 할 수 있습니다", 403, auth="forbidden")
        if kind == "meta" and eid == "pins":
            return _err("PIN 레코드는 서버 로그인으로 대체되었습니다", 403, auth="forbidden")
        if kind == "meta" and str(obj.get("kind") or "") == "prepaid" and role not in CASH:
            return _err("선결제 고객은 카운터만 바꿀 수 있습니다", 403, auth="forbidden")
        if kind == "settles" and role not in CASH:
            return _err("정산은 카운터만 할 수 있습니다", 403, auth="forbidden")
        if deleting and kind in ("orders", "extras") and role not in CASH:
            return _err("삭제는 카운터만 할 수 있습니다", 403, auth="forbidden")
    return None


HQ_PUBLIC = {("GET", "/api/hq/status"), ("POST", "/api/hq/setup"), ("POST", "/api/hq/login")}


def _hq_guard(path):
    """v21.04 · 본사(/api/hq/*) 전용 게이트 — k:"hq" 토큰(HQ_SECRET 서명)만 통과. 매장 토큰은 못 들어온다."""
    g.ho_role, g.ho_payload = "", None
    if (request.method, path) in HQ_PUBLIC:
        return None
    if not _hq_secret():
        return _err("HQ_SECRET 이 설정되지 않아 본사 인증 API 가 꺼져 있습니다", 503)
    p = read_hq_token(_bearer())
    if not p:
        return _err("본사 로그인이 필요합니다", 401, auth="hq_required")
    g.ho_role, g.ho_payload = "hq", p
    return None


def _guard():
    if request.method == "OPTIONS":
        return None
    path = request.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    if not path.startswith("/api/"):
        return None
    if path == "/api/hq" or path.startswith("/api/hq/"):
        return _hq_guard(path)                # v21.04 · 본사(HQ) 인증 — 매장(k:"store")과 분리
    roles, known = _roles_for(request.method, path)
    g.ho_role, g.ho_payload = "", None

    if path == "/api/billing/webhook" and not os.environ.get("BILLING_WEBHOOK_SECRET"):
        return _err("결제 웹훅 비밀(BILLING_WEBHOOK_SECRET)이 설정되지 않아 막혀 있습니다", 503)
    if roles is PUBLIC:
        return None

    tok = _bearer()
    # v21.04 · 매장 토큰은 k:"store" · 손님은 k:"gst" · 예전 k:"dev" 토큰은 로그아웃 없이 이어 쓴다.
    #   본사 토큰(k:"hq")은 HQ_SECRET 서명이라 여기서 절대 통과하지 않는다.
    p = read_token(tok, ("store", "dev", "gst")) if tok else None
    if not p:
        return _err("로그인이 필요합니다", 401, auth="required")
    if str(p.get("t") or "") != _tenant():
        return _err("이 매장의 로그인이 아닙니다", 401, auth="required")
    if p["k"] in ("store", "dev"):
        if p.get("r") == "admin" and str(p.get("pe") or "") != _epochs()[0]:
            return _err("관리자 비밀번호가 바뀌어 다시 로그인해야 합니다", 401, auth="required")
        st = _device_state(str(p.get("d") or ""))
        if st and st.get("revoked"):
            return _err("이 기기는 관리자가 해제했습니다", 401, auth="revoked")
        # v21.05 · 역할이 바뀐 기기의 예전 토큰은 다음 요청부터 바로 무효(다시 로그인·연결 필요)
        if st and st.get("role") and st["role"] != str(p.get("r") or ""):
            return _err("기기 권한이 변경되어 다시 로그인해야 합니다", 401, auth="role_changed")
    if p.get("r") not in roles:
        return _err("권한이 없습니다", 403, auth="forbidden", role=p.get("r"))

    g.ho_role, g.ho_payload = p["r"], p
    if p["r"] == "guest" and request.method == "POST":
        if not _guest_rate_ok(str(p.get("d") or "")):
            return _err("주문 요청이 너무 많습니다. 잠시 후 다시 시도해 주세요", 429)
        if path == "/api/order":
            d = _body()
            o = d.get("order") if isinstance(d.get("order"), dict) else d
            bad = _guest_order_err(p, o)             # v21.12 · H-1 id·no 패턴(400) · H-2 테이블·매장 대조(403)
            if bad:
                if bad[0] == 403:
                    return _err(bad[1], bad[0], auth="forbidden")
                return _err(bad[1], bad[0])
    if path == "/api/push":
        return _check_push(p)
    return None


# ──────────────────────────── CORS ────────────────────────────
def _is_private_host(host):
    h = (host or "").lower()
    if h in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        ip = ipaddress.ip_address(h)
        return ip.is_private or ip.is_loopback
    except ValueError:
        return False


def cors_origin(origin):
    """응답의 Access-Control-Allow-Origin 값(없으면 None)."""
    if os.environ.get("HO_CORS_ALLOW_ALL") == "1":
        return "*"
    if not origin:
        return None
    allowed = [x.strip().rstrip("/") for x in (os.environ.get("CORS_ORIGINS") or "").split(",") if x.strip()]
    if origin.rstrip("/") in allowed:
        return origin
    try:
        if _is_private_host(urlsplit(origin).hostname):
            return origin
    except ValueError:
        pass
    return None


# ──────────────────────────── 엔드포인트 ────────────────────────────
def _in_cidrs(ip):
    raw = (os.environ.get("GUEST_ALLOWED_CIDRS") or "").strip()
    if not raw:
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for part in raw.split(","):
        try:
            if addr in ipaddress.ip_network(part.strip(), strict=False):
                return True
        except ValueError:
            continue
    return False


def _valid_password(pw):
    if len(pw) < MIN_PASSWORD_LEN:
        return "비밀번호는 %d자 이상이어야 합니다" % MIN_PASSWORD_LEN
    if pw.isdigit() and len(set(pw)) <= 2:
        return "너무 단순한 비밀번호입니다"
    return ""


def register_routes(app):
    @app.get("/api/auth/status")
    def auth_status():
        c = _conn()
        try:
            return jsonify(ok=True, setup=_admin_exists(c), tenant=_tenant(),
                           setupKeyRequired=bool(_setup_key()))
        finally:
            c.close()

    @app.post("/api/auth/setup")
    def auth_setup():
        hit = rate_check("setup", SETUP_MAX_PER_WINDOW)
        if hit:
            return _rl_reject(hit)
        d = _body()
        bad = _setup_key_error(d)            # v21.04 · SETUP_KEY 없으면 503 (Fail-Closed)
        if bad:
            return bad
        pw = str(d.get("password") or "")
        msg = _valid_password(pw)
        if msg:
            return _err(msg, 400)
        c = _conn()
        try:
            if _admin_exists(c):
                return _err("이미 관리자 비밀번호가 설정되어 있습니다", 409)
            try:
                c.execute("INSERT INTO auth_admin(id,pw,updated_at) VALUES('admin',?,?)", (hash_pw(pw), _now()))
            except Exception:
                return _err("이미 관리자 비밀번호가 설정되어 있습니다", 409)
            _kv_set(c, "pw_epoch", secrets.token_hex(4))
            _kv_set(c, "qr_epoch", secrets.token_hex(4))
            name = _clean_name(d.get("deviceName"), "관리자 기기")
            devid = _register_device(c, name, "admin")
            tok = _issue_device_token(devid, "admin", name, _kv_get(c, "pw_epoch"))
            return _token_reply(tok, "admin", devid, name)
        finally:
            c.close()

    @app.post("/api/auth/login")
    def auth_login():
        hit = rate_check("login", LOGIN_MAX_PER_WINDOW)
        if hit:
            return _rl_reject(hit)
        d = _body()
        pw = str(d.get("password") or "")
        c = _conn()
        try:
            keys = _fail_keys("login")
            left = _locked_for(c, keys)
            if left:
                return _err("로그인 시도가 너무 많습니다. %d분 후 다시 시도해 주세요" % (left // 60 + 1), 429, retryAfter=left)
            row = c.execute("SELECT pw FROM auth_admin WHERE id='admin'").fetchone()
            if not row:
                return _err("먼저 관리자 비밀번호를 설정해 주세요", 409, setup=True)
            if not check_pw(pw, row["pw"]):
                _register_fail(c, keys)
                return _err("비밀번호가 맞지 않습니다", 401)
            _clear_fail(c, keys)
            name = _clean_name(d.get("deviceName"), "관리자 기기")
            devid = _register_device(c, name, "admin", d.get("deviceId"))
            tok = _issue_device_token(devid, "admin", name, _kv_get(c, "pw_epoch"))
            return _token_reply(tok, "admin", devid, name)
        finally:
            c.close()

    @app.post("/api/auth/pair-code")
    def auth_pair_code():
        d = _body()
        role = str(d.get("role") or "")
        if role not in DEVICE_ROLES:
            return _err("역할은 admin·counter·kitchen·hall 중 하나입니다", 400)
        name = _clean_name(d.get("name"), {"admin": "관리자", "counter": "카운터", "kitchen": "주방", "hall": "홀"}[role])
        alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
        code = "".join(secrets.choice(alphabet) for _ in range(8))
        c = _conn()
        try:
            c.execute("DELETE FROM auth_pair WHERE exp<?", (_now(),))
            c.execute("INSERT INTO auth_pair(code_hash,role,name,exp) VALUES(?,?,?,?)",
                      (hashlib.sha256(code.encode()).hexdigest(), role, name, _now() + PAIR_CODE_SECONDS))
        finally:
            c.close()
        return jsonify(ok=True, code=code[:4] + "-" + code[4:], role=role, name=name, expiresIn=PAIR_CODE_SECONDS)

    @app.post("/api/auth/pair")
    def auth_pair():
        hit = rate_check("pair", PAIR_MAX_PER_WINDOW)
        if hit:
            return _rl_reject(hit)
        d = _body()
        code = re.sub(r"[^A-Za-z0-9]", "", str(d.get("code") or "")).upper()
        c = _conn()
        try:
            keys = _fail_keys("pair")
            left = _locked_for(c, keys)
            if left:
                return _err("시도가 너무 많습니다. %d분 후 다시 시도해 주세요" % (left // 60 + 1), 429, retryAfter=left)
            h = hashlib.sha256(code.encode()).hexdigest()
            r = c.execute("SELECT role, name, exp FROM auth_pair WHERE code_hash=?", (h,)).fetchone()
            if not r or int(r["exp"]) < _now():
                _register_fail(c, keys)
                return _err("연결 코드가 맞지 않거나 만료되었습니다", 401)
            c.execute("DELETE FROM auth_pair WHERE code_hash=?", (h,))      # 일회용
            _clear_fail(c, keys)
            name = _clean_name(d.get("deviceName"), r["name"])
            devid = _register_device(c, name, r["role"])
            tok = _issue_device_token(devid, r["role"], name, _kv_get(c, "pw_epoch"))
            return _token_reply(tok, r["role"], devid, name)
        finally:
            c.close()

    @app.get("/api/auth/me")
    def auth_me():
        p = g.get("ho_payload") or {}
        return jsonify(ok=True, role=p.get("r"), name=p.get("n"), deviceId=p.get("d"),
                       table=p.get("tb"), storeId=p.get("s"), tenant=_tenant(), exp=p.get("exp"))

    @app.get("/api/auth/devices")
    def auth_devices():
        c = _conn()
        try:
            rows = c.execute("SELECT id,name,role,created_at,last_seen,revoked,ip FROM auth_devices "
                             "ORDER BY created_at DESC").fetchall()
            return jsonify(ok=True, devices=[{k: r[k] for k in ("id", "name", "role", "created_at", "last_seen", "revoked", "ip")}
                                             for r in rows])
        finally:
            c.close()

    @app.post("/api/auth/devices/revoke")
    def auth_revoke():
        did = str(_body().get("id") or "")
        c = _conn()
        try:
            c.execute("UPDATE auth_devices SET revoked=1 WHERE id=?", (did,))
        finally:
            c.close()
        _invalidate_device_cache(did)        # v21.05 · 해제된 기기 상태 캐시만 즉시 지운다
        return jsonify(ok=True, id=did)

    @app.post("/api/auth/devices/role")
    def auth_device_role():
        """v21.05 · 기기 역할 변경(관리자 전용). 바뀐 기기의 기존 토큰은 다음 요청부터 401 role_changed."""
        d = _body()
        did = str(d.get("deviceId") or d.get("id") or "").strip()
        role = str(d.get("role") or "").strip()
        if role not in DEVICE_ROLES:
            return _err("역할은 admin·counter·kitchen·hall 중 하나입니다", 400)
        if not did:
            return _err("기기를 찾을 수 없습니다", 404)
        c = _conn()
        try:
            row = c.execute("SELECT role FROM auth_devices WHERE id=?", (did,)).fetchone()
            if not row:
                return _err("기기를 찾을 수 없습니다", 404)
            old_role = str(row["role"] or "")
            c.execute("UPDATE auth_devices SET role=?, last_seen=? WHERE id=?", (role, _now(), did))
        finally:
            c.close()
        _invalidate_device_cache(did)        # 즉시 반영 — 같은 초 안의 다음 요청도 401 role_changed
        actor = g.get("ho_payload") or {}
        try:
            print("[device-role] tenant=%s target=%s old=%s new=%s actor=%s at=%d"
                  % (_tenant(), did, old_role, role, str(actor.get("d") or ""), _now()), flush=True)
        except Exception:
            pass
        return jsonify(ok=True, id=did, deviceId=did, role=role, oldRole=old_role)

    @app.post("/api/auth/password")
    def auth_password():
        hit = rate_check("password", PASSWORD_MAX_PER_WINDOW)
        if hit:
            return _rl_reject(hit)
        d = _body()
        cur, new = str(d.get("current") or ""), str(d.get("new") or "")
        msg = _valid_password(new)
        if msg:
            return _err(msg, 400)
        c = _conn()
        try:
            keys = _fail_keys("login")
            left = _locked_for(c, keys)
            if left:
                return _err("시도가 너무 많습니다. 잠시 후 다시 시도해 주세요", 429, retryAfter=left)
            row = c.execute("SELECT pw FROM auth_admin WHERE id='admin'").fetchone()
            if not row or not check_pw(cur, row["pw"]):
                _register_fail(c, keys)
                return _err("현재 비밀번호가 맞지 않습니다", 401)
            _clear_fail(c, keys)
            c.execute("UPDATE auth_admin SET pw=?, updated_at=? WHERE id='admin'", (hash_pw(new), _now()))
            _kv_set(c, "pw_epoch", secrets.token_hex(4))     # 다른 관리자 기기 토큰은 모두 무효
            p = g.ho_payload
            tok = _issue_device_token(p["d"], "admin", p.get("n") or "관리자 기기", _kv_get(c, "pw_epoch"))
            return _token_reply(tok, "admin", p["d"], p.get("n") or "관리자 기기")
        finally:
            c.close()

    @app.post("/api/auth/qr-token")
    def auth_qr_token():
        d = _body()
        table = _as_int(d.get("table"))
        if table <= 0 or table > 999:
            return _err("테이블 번호가 필요합니다", 400)
        store = str(d.get("storeId") or "")[:60]
        now = _now()
        qt = make_token({"k": "qr", "t": _tenant(), "s": store, "tb": table, "e": _epochs()[1],
                         "iat": now, "exp": now + QR_TOKEN_DAYS * 86400})
        return jsonify(ok=True, qt=qt, table=table, storeId=store)

    @app.post("/api/auth/qr-rotate")
    def auth_qr_rotate():
        c = _conn()
        try:
            _kv_set(c, "qr_epoch", secrets.token_hex(4))
        finally:
            c.close()
        return jsonify(ok=True, note="이전에 인쇄한 QR 은 모두 무효가 되었습니다. QR 을 다시 만들어 주세요")

    @app.post("/api/auth/guest-session")
    def auth_guest_session():
        hit = rate_check("guest-session", GUEST_SESSION_MAX_PER_WINDOW)
        if hit:
            return _rl_reject(hit)
        qp = read_token(str(_body().get("qt") or ""), ("qr",))
        if not qp or str(qp.get("t") or "") != _tenant() or str(qp.get("e") or "") != _epochs()[1]:
            return _err("QR 이 유효하지 않습니다. 매장에 문의해 주세요", 401, auth="required")
        if not _in_cidrs(client_ip()):
            return _err("매장 와이파이에 연결한 뒤 다시 스캔해 주세요", 403, auth="forbidden")
        now = _now()
        tok = make_token({"k": "gst", "t": _tenant(), "r": "guest", "d": "g_" + secrets.token_hex(6),
                          "s": qp.get("s"), "tb": qp.get("tb"), "iat": now, "exp": now + GUEST_TOKEN_SECONDS})
        return jsonify(ok=True, token=tok, role="guest", table=qp.get("tb"), storeId=qp.get("s"),
                       expiresIn=GUEST_TOKEN_SECONDS)

    # ── v21.04 · 본사(HQ) 인증 — 매장 AUTH_SECRET·k:"store" 와 분리된 HQ_SECRET · k:"hq" ──
    #   저장소는 기본 스키마(public / hall_order.db)의 auth_hq_admin · auth_hq_fail 뿐이며 매장 데이터(ho_t_*)는 건드리지 않는다.
    @app.get("/api/hq/status")
    def hq_status():
        sec = bool(_hq_secret())
        setup = False
        if sec:
            c = _hq_conn()
            try:
                setup = bool(c.execute("SELECT 1 AS x FROM auth_hq_admin WHERE id='master'").fetchone())
            finally:
                c.close()
        return jsonify(ok=True, setup=setup, hqSecretConfigured=sec)

    @app.post("/api/hq/setup")
    def hq_setup():
        hit = rate_check("hq_setup", SETUP_MAX_PER_WINDOW)
        if hit:
            return _rl_reject(hit)
        d = _body()
        bad = _setup_key_error(d)            # v21.04 · SETUP_KEY 없으면 503 (Fail-Closed)
        if bad:
            return bad
        if not _hq_secret():
            return _err("HQ_SECRET 이 설정되지 않아 본사 최초 설정을 막았습니다", 503)
        aid = re.sub(r"[^A-Za-z0-9_.-]", "", str(d.get("adminId") or d.get("id") or "").strip())[:32]
        if len(aid) < 3:
            return _err("본사 마스터 ID 는 영문·숫자 3자 이상이어야 합니다", 400)
        pw = str(d.get("password") or "")
        msg = _valid_password(pw)
        if msg:
            return _err(msg, 400)
        c = _hq_conn()
        try:
            if c.execute("SELECT 1 AS x FROM auth_hq_admin WHERE id='master'").fetchone():
                return _err("이미 본사 마스터가 설정되어 있습니다", 409)
            try:
                c.execute("INSERT INTO auth_hq_admin(id,admin_id,pw,updated_at) VALUES('master',?,?,?)",
                          (aid, hash_pw(pw), _now()))
            except Exception:
                return _err("이미 본사 마스터가 설정되어 있습니다", 409)
            now = _now()
            tok = make_hq_token({"k": "hq", "r": "hq", "sub": aid, "iat": now,
                                 "exp": now + HQ_TOKEN_HOURS * 3600})
            if not tok:
                return _err("HQ_SECRET 이 설정되지 않았습니다", 503)
            return jsonify(ok=True, token=tok, role="hq", adminId=aid, expiresIn=HQ_TOKEN_HOURS * 3600)
        finally:
            c.close()

    @app.post("/api/hq/login")
    def hq_login():
        hit = rate_check("hq_login", LOGIN_MAX_PER_WINDOW)
        if hit:
            return _rl_reject(hit)
        if not _hq_secret():
            return _err("HQ_SECRET 이 설정되지 않아 본사 인증이 꺼져 있습니다", 503)
        d = _body()
        aid = str(d.get("adminId") or d.get("id") or "").strip()
        pw = str(d.get("password") or d.get("pin") or "")
        c = _hq_conn()
        try:
            keys = ["hq_login|ip|%s" % (client_ip() or "-"), "hq_login|all"]
            now = _now()
            left = 0
            for k in keys:
                row = c.execute("SELECT locked_until FROM auth_hq_fail WHERE k=?", (k,)).fetchone()
                if row and int(row["locked_until"] or 0) > now:
                    left = max(left, int(row["locked_until"]) - now)
            if left:
                return _err("본사 로그인 시도가 너무 많습니다. %d분 후 다시 시도해 주세요" % (left // 60 + 1),
                            429, retryAfter=left)
            row = c.execute("SELECT admin_id, pw FROM auth_hq_admin WHERE id='master'").fetchone()
            if not row:
                return _err("본사 마스터가 아직 설정되지 않았습니다", 409, setup=True)
            ok_pw = check_pw(pw, row["pw"]) and (not aid or aid.upper() == str(row["admin_id"]).upper())
            if not ok_pw:
                for k in keys:
                    limit = GLOBAL_MAX_FAILS if k.endswith("|all") else LOGIN_MAX_FAILS
                    r = c.execute("SELECT fails, locked_until, last_at FROM auth_hq_fail WHERE k=?", (k,)).fetchone()
                    fails = int(r["fails"] or 0) if (r and now - int(r["last_at"] or 0) < LOGIN_LOCK_SECONDS) else 0
                    fails += 1
                    locked = 0
                    if fails >= limit:
                        locked, fails = now + LOGIN_LOCK_SECONDS, 0
                    if r:
                        c.execute("UPDATE auth_hq_fail SET fails=?, locked_until=?, last_at=? WHERE k=?", (fails, locked, now, k))
                    else:
                        c.execute("INSERT INTO auth_hq_fail(k,fails,locked_until,last_at) VALUES(?,?,?,?)", (k, fails, locked, now))
                return _err("본사 ID 또는 비밀번호가 맞지 않습니다", 401)
            for k in keys:
                c.execute("DELETE FROM auth_hq_fail WHERE k=?", (k,))
            tok = make_hq_token({"k": "hq", "r": "hq", "sub": row["admin_id"], "iat": now,
                                 "exp": now + HQ_TOKEN_HOURS * 3600})
            return jsonify(ok=True, token=tok, role="hq", adminId=row["admin_id"],
                           expiresIn=HQ_TOKEN_HOURS * 3600)
        finally:
            c.close()

    @app.get("/api/hq/me")
    def hq_me():
        p = g.get("ho_payload") or {}
        return jsonify(ok=True, role="hq", adminId=p.get("sub"), exp=p.get("exp"))

    @app.get("/ho-auth-client.js")
    def ho_client_js():
        resp = send_from_directory(_ns["BASE_DIR"], "ho-auth-client.js", mimetype="application/javascript")
        resp.headers["Cache-Control"] = "no-store"
        return resp


def init_app(app, ns):
    """app.py 가 맨 아래에서 한 번 부른다. ns = app.py 의 globals()."""
    _ns.update(ns)
    _secret()
    # app.py 의 예전 손님 판별(?guest=1 — 손님이 마음대로 빼면 PIN 이 보였다)을 토큰 기반으로 바꾼다.
    def _is_guest():
        try:
            return getattr(g, "ho_role", "") == "guest"
        except RuntimeError:
            return False
    ns["_is_guest_req"] = _is_guest
    funcs = app.before_request_funcs.setdefault(None, [])
    funcs.insert(0, _guard)                 # 자동 백업 훅보다도 먼저 — 로그인 안 한 요청은 아무 일도 못 시킨다
    funcs.insert(0, _csrf_guard)            # v21.04 · 상태 변경 요청 출처 검사(Sec-Fetch-Site · Origin) — _guard 보다 먼저
    register_routes(app)
