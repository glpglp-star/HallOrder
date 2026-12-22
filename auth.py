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
  AUTH_SECRET            토큰 서명 키(필수 권장). 클라우드와 매장 PC 서버가 같아야 한다.
  SETUP_KEY              최초 관리자 비밀번호 설정 때 요구할 일회용 키(선택, 권장).
  BILLING_WEBHOOK_SECRET 결제 웹훅 비밀(없으면 웹훅을 막는다).
  CORS_ORIGINS           허용할 웹 주소들(쉼표). 예: https://hallorder.onrender.com
  HO_CORS_ALLOW_ALL=1    예전처럼 CORS 전체 허용(매장 LAN 전용 서버에서만).
  GUEST_ALLOWED_CIDRS    손님 세션을 줄 수 있는 IP 대역(쉼표). 매장 PC 서버에서 192.168.0.0/16 처럼.
  AUTH_STAFF_DAYS        직원 기기 토큰 유효일(기본 90)
  AUTH_GUEST_SECONDS     손님 세션 초(기본 7200)
  HO_TRUST_PROXY=1       X-Forwarded-For 를 믿는다(Render 에서는 자동).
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

_ns = {}                         # app.py 의 globals() (db, body, tenant_id, KIND_ALIAS …)
_SECRET = None
_ensured = set()
_cache = {}
_cache_lock = threading.Lock()
_guest_hits = {}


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


def make_token(payload):
    raw = _b64e(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode())
    sig = _b64e(hmac.new(_secret(), raw.encode(), hashlib.sha256).digest())
    return raw + "." + sig


def read_token(tok, kinds=None):
    try:
        raw, sig = str(tok or "").split(".")
        want = _b64e(hmac.new(_secret(), raw.encode(), hashlib.sha256).digest())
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
    xff = request.headers.get("X-Forwarded-For", "")
    if xff and (os.environ.get("RENDER") or os.environ.get("HO_TRUST_PROXY") == "1"):
        return xff.split(",")[0].strip()
    return request.remote_addr or ""


def _err(msg, code, **extra):
    out = dict(ok=False, error=msg)
    out.update(extra)
    return jsonify(out), code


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
            r = c.execute("SELECT revoked, last_seen FROM auth_devices WHERE id=?", (devid,)).fetchone()
            if not r:
                return None            # 이 서버에 기록이 없으면(오프라인 매장 서버 등) 서명만 믿는다
            now = _now()
            if now - int(r["last_seen"] or 0) > 60:
                c.execute("UPDATE auth_devices SET last_seen=? WHERE id=?", (now, devid))
            return {"revoked": bool(r["revoked"])}
        finally:
            c.close()
    return _cached(("dev", t, devid), 5, load)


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
            return devid
    devid = "dev_" + secrets.token_hex(6)
    c.execute("INSERT INTO auth_devices(id,name,role,created_at,last_seen,revoked,ip) VALUES(?,?,?,?,?,0,?)",
              (devid, name, role, now, now, client_ip()))
    return devid


def _issue_device_token(devid, role, name, pw_epoch):
    now = _now()
    return make_token({"k": "dev", "t": _tenant(), "r": role, "d": devid, "n": name,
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


def _guest_order_ok(p, obj):
    if not isinstance(obj, dict):
        return False
    if obj.get("confirmedAt"):
        return False                      # 손님이 스스로 '확인됨'으로 만들 수 없다
    if p.get("s") and str(obj.get("storeId") or "") != str(p["s"]):
        return False
    if p.get("tb") is not None and _as_int(obj.get("table")) != _as_int(p["tb"]):
        return False
    return True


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
            if kind != "orders" or deleting or not _guest_order_ok(p, obj):
                return _err("손님 화면에서는 이 요청을 보낼 수 없습니다", 403, auth="forbidden")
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


def _guard():
    if request.method == "OPTIONS":
        return None
    path = request.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    if not path.startswith("/api/"):
        return None
    roles, known = _roles_for(request.method, path)
    g.ho_role, g.ho_payload = "", None

    if path == "/api/billing/webhook" and not os.environ.get("BILLING_WEBHOOK_SECRET"):
        return _err("결제 웹훅 비밀(BILLING_WEBHOOK_SECRET)이 설정되지 않아 막혀 있습니다", 503)
    if roles is PUBLIC:
        return None

    tok = _bearer()
    p = read_token(tok, ("dev", "gst")) if tok else None
    if not p:
        return _err("로그인이 필요합니다", 401, auth="required")
    if str(p.get("t") or "") != _tenant():
        return _err("이 매장의 로그인이 아닙니다", 401, auth="required")
    if p["k"] == "dev":
        if p.get("r") == "admin" and str(p.get("pe") or "") != _epochs()[0]:
            return _err("관리자 비밀번호가 바뀌어 다시 로그인해야 합니다", 401, auth="required")
        st = _device_state(str(p.get("d") or ""))
        if st and st.get("revoked"):
            return _err("이 기기는 관리자가 해제했습니다", 401, auth="revoked")
    if p.get("r") not in roles:
        return _err("권한이 없습니다", 403, auth="forbidden", role=p.get("r"))

    g.ho_role, g.ho_payload = p["r"], p
    if p["r"] == "guest" and request.method == "POST":
        if not _guest_rate_ok(str(p.get("d") or "")):
            return _err("주문 요청이 너무 많습니다. 잠시 후 다시 시도해 주세요", 429)
        if path == "/api/order":
            d = _body()
            o = d.get("order") if isinstance(d.get("order"), dict) else d
            if not _guest_order_ok(p, o):
                return _err("이 테이블의 주문이 아닙니다", 403, auth="forbidden")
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
                           setupKeyRequired=bool(os.environ.get("SETUP_KEY")))
        finally:
            c.close()

    @app.post("/api/auth/setup")
    def auth_setup():
        d = _body()
        pw = str(d.get("password") or "")
        msg = _valid_password(pw)
        if msg:
            return _err(msg, 400)
        key = os.environ.get("SETUP_KEY") or ""
        if key and not hmac.compare_digest(str(d.get("setupKey") or ""), key):
            return _err("설정 키가 맞지 않습니다", 403)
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
        _cache_clear()
        return jsonify(ok=True, id=did)

    @app.post("/api/auth/password")
    def auth_password():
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
    register_routes(app)
