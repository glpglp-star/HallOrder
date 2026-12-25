/* 홀주문 · 브라우저/앱(WebView) 로그인 스크립트 (ho-auth-client.js)
   index.html 의 <head> 맨 앞에서 불러온다. 하는 일:
   1) 같은 서버·매장 와이파이 서버로 가는 fetch 에 로그인 토큰(Authorization)을 자동으로 붙인다.
   2) 로그인 창은 '최초 로그인'(저장된 로그인 기록이 없을 때) · '강제 해지'(revoked) · '권한 변경'(role_changed)
      일 때만 자동으로 띄운다. 평소 토큰 만료(401 auth:"required")는 팝업하지 않고 🔄 모드변경 을 누를 때 연다(v21.06).
   3) 손님 QR(?qt=…)은 2시간짜리 손님 세션으로 바꿔 쓴다.
   4) 관리자(admin) 계정 + 관리자 화면에서만 🔐 버튼: 기기 목록·해제, 연결 코드, QR 만들기, 비밀번호 변경. */
(function () {
  'use strict';
  if (window.HOAuth) return;

  var Q = new URLSearchParams(location.search);
  var STORE_KEY = 'ho.auth.v1';
  var _fetch = window.fetch.bind(window);
  var pending = null, overlayOpen = false;
  /* v21.06 · 401 auth:"required"(토큰 만료 · 비밀번호 변경 등) 안내 문구를 매장별로 적어 둔다.
     평소에는 로그인 창을 띄우지 않고, 🔄 모드변경(HOAuth.openLogin) 때 이 문구로 연다. */
  var pendingAuth = {};
  var TRUSTED = (window.HO_TRUSTED_HOSTS || ['hallorder.onrender.com']);

  /* ── 저장소: { "<매장아이디>": {token, role, deviceId, name, exp} } ── */
  function loadAll() { try { return JSON.parse(localStorage.getItem(STORE_KEY) || '{}') || {}; } catch (e) { return {}; } }
  function saveAll(o) { try { localStorage.setItem(STORE_KEY, JSON.stringify(o)); } catch (e) {} }
  /* v20.98 · index.html 의 tenantIdOf() 와 같은 규칙 —
     공개 클라우드(http/https · 사설 주소 아님, 예: hallorder.onrender.com)에서는 주소의 ?tenant=/?store= 만 쓰고,
     이 기기의 옛 저장값(hos.fb.cfg.tenantId · hos.fb.storeCode)으로 다른 매장 DB 에 붙지 않는다.
     같은 와이파이 PC 서버·로컬(file:/pickle://)에서는 예전처럼 저장값을 이어서 쓴다. */
  function isPublicWeb() {
    try {
      var p = String(location.protocol || '').toLowerCase();
      if (p !== 'http:' && p !== 'https:') return false;
      var h = String(location.hostname || '').toLowerCase();
      if (isPrivateHost(h) || /\.local$/.test(h) || h === '0.0.0.0') return false;
      return true;
    } catch (e) { return false; }
  }
  function pageTenant() {
    var v = Q.get('tenant') || Q.get('store') || '';
    if (!v && !isPublicWeb()) { try { var c = JSON.parse(localStorage.getItem('hos.fb.cfg') || 'null'); if (c && c.tenantId) v = c.tenantId; } catch (e) {} }
    if (!v && !isPublicWeb()) { try { v = localStorage.getItem('hos.fb.storeCode') || ''; } catch (e) {} }
    return String(v || '').trim().toUpperCase();
  }
  function tenantOf(url) { return String(url.searchParams.get('tenant') || pageTenant() || '').trim().toUpperCase(); }
  /* v21.02 · 지금 앱 화면의 역할 — index.html render() 가 body.dataset.role 을 맞추고,
     paintDevice() 가 body.guest-mode / admin-mode / counter-mode … 클래스를 붙인다.
     값이 없거나 알 수 없으면 ''(관리자 아님) — 🔐 버튼·보안 관리 패널은 관리자 화면에서만 연다. */
  function screenRole() {
    try {
      var b = document.body; if (!b) return '';
      var cl = b.classList;
      if (cl) {
        if (cl.contains('guest-mode')) return 'guest';
        if (cl.contains('admin-mode')) return 'admin';
        if (cl.contains('counter-mode')) return 'counter';
        if (cl.contains('kitchen-mode')) return 'kitchen';
        if (cl.contains('orderer-mode')) return 'orderer';
      }
      return String((b.dataset && b.dataset.role) || '');
    } catch (e) { return ''; }
  }
  function roleNow() { var r = get(pageTenant()); return (r && r.role) || ''; }
  function secAllowed() {
    return roleNow() === 'admin' && screenRole() === 'admin' && !Q.get('guest') && !Q.get('qt');
  }
  /* v21.06 · 만료 여부를 보지 않은 저장 기록 그대로 — '최초 로그인'(기록 자체가 없음)과 토큰 만료를 가른다 */
  function rawRec(t) { return loadAll()[t || '_'] || null; }
  function get(t) {
    var r = rawRec(t); if (!r) return null;
    if (r.exp && r.exp * 1000 < Date.now()) return null;
    return r;
  }
  function put(t, rec) { var a = loadAll(); a[t || '_'] = rec; saveAll(a); pendingAuth[t || '_'] = ''; }
  function drop(t) { var a = loadAll(); delete a[t || '_']; saveAll(a); pendingAuth[t || '_'] = ''; }
  function jwtExp(tok) { try { var p = JSON.parse(atob(tok.split('.')[0].replace(/-/g, '+').replace(/_/g, '/'))); return p.exp || 0; } catch (e) { return 0; } }

  function isPrivateHost(h) { return /^(localhost|127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/.test(h) || h === '[::1]'; }
  function trusted(url) { return url.origin === location.origin || isPrivateHost(url.hostname) || TRUSTED.indexOf(url.hostname) >= 0; }
  function isApi(url) { return url.pathname.indexOf('/api/') >= 0; }

  /* ── fetch 가로채기 ── */
  window.fetch = function (input, init) {
    var url;
    try { url = new URL(typeof input === 'string' ? input : (input && input.url) || '', location.href); } catch (e) { return _fetch(input, init); }
    if (!isApi(url) || !trusted(url)) return _fetch(input, init);
    var bypass = init && init.__ho;
    var run = function () {
      var t = tenantOf(url), rec = get(t);
      var i2 = Object.assign({}, init || {}); delete i2.__ho;
      var h = new Headers(i2.headers || (typeof input !== 'string' && input.headers) || undefined);
      if (rec && rec.token && !h.has('Authorization')) h.set('Authorization', 'Bearer ' + rec.token);
      i2.headers = h;
      return _fetch(input, i2).then(function (res) {
        if (res.status === 401 && !bypass) handle401(t, res.clone());
        return res;
      });
    };
    return (!bypass && pending) ? pending.then(run, run) : run();
  };

  function api(path, method, body, tenant) {
    var u = path + (tenant ? (path.indexOf('?') >= 0 ? '&' : '?') + 'tenant=' + encodeURIComponent(tenant) : '');
    return fetch(u, { method: method || 'GET', headers: { 'Content-Type': 'application/json' },
      body: body ? JSON.stringify(body) : undefined, __ho: true })
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) { j._status = r.status; return j; }); });
  }
  function apiAuthed(path, method, body) { return api(path, method, body, pageTenant()); }

  /* ── 401 처리 ── v21.06 · 평소에는 로그인 창을 자동으로 띄우지 않는다.
     · 손님 세션 만료 → 기존대로 showGuestExpired()
     · revoked(강제 해지) · role_changed(권한 변경) → 저장 기록을 지우고 바로 showLogin()
     · required(토큰 만료 · 재인증 필요) → 팝업하지 않고 pendingAuth 에 문구만 적어 둔다 → 🔄 모드변경 때 연다 */
  function handle401(t, res) {
    res.json().then(function (j) {
      if (!j || !j.auth) return;
      if (Q.get('guest') || Q.get('qt')) { if (j.auth === 'revoked') drop(t); showGuestExpired(); return; }
      if (j.auth === 'revoked' || j.auth === 'role_changed') { drop(t); showLogin(j.error); return; }
      if (j.auth === 'required') pendingAuth[t || '_'] = j.error || '로그인이 필요합니다';
    }).catch(function () {});
  }

  /* ── 작은 UI 도구 ── */
  function el(tag, css, html) { var e = document.createElement(tag); if (css) e.style.cssText = css; if (html != null) e.innerHTML = html; return e; }
  function esc(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]; }); }
  var BOX = 'position:fixed;inset:0;z-index:2147483000;background:rgba(0,0,0,.72);display:flex;align-items:center;justify-content:center;padding:16px;font-family:system-ui,-apple-system,"Noto Sans KR",sans-serif';
  var CARD = 'background:#1b1a17;color:#f3efe6;border:1px solid #3a372f;border-radius:16px;padding:20px;width:100%;max-width:380px;max-height:90vh;overflow:auto;box-shadow:0 10px 40px rgba(0,0,0,.5)';
  var INP = 'width:100%;box-sizing:border-box;padding:12px;margin:6px 0;border-radius:10px;border:1px solid #4a463b;background:#0f0e0c;color:#f3efe6;font-size:16px';
  var BTN = 'width:100%;padding:13px;margin-top:8px;border:0;border-radius:10px;background:#e8a33d;color:#1b1a17;font-weight:700;font-size:16px;cursor:pointer';
  var BTN2 = 'padding:8px 12px;border:1px solid #4a463b;border-radius:8px;background:transparent;color:#f3efe6;font-size:14px;cursor:pointer';
  function deviceDefault() {
    var ua = navigator.userAgent || '';
    return /iPad|Tablet|SM-T|Android(?!.*Mobile)/i.test(ua) ? '태블릿' : /Mobi|Android|iPhone/i.test(ua) ? '핸드폰' : 'PC';
  }
  function myDeviceId(t) { var r = get(t); return (r && r.deviceId) || ''; }

  function showGuestExpired() {
    if (overlayOpen) return; overlayOpen = true;
    var b = el('div', BOX), c = el('div', CARD + ';text-align:center',
      '<div style="font-size:40px">⏱️</div><h3 style="margin:8px 0">이용 시간이 끝났어요</h3>' +
      '<p style="color:#bdb6a4">테이블에 있는 QR을 다시 스캔해 주세요.</p>');
    b.appendChild(c); document.body.appendChild(b);
  }

  /* ── 로그인 창 ── */
  function showLogin(msg) {
    if (overlayOpen) return; overlayOpen = true;
    var t = pageTenant();
    api('/api/auth/status', 'GET', null, t).then(function (st) {
      var b = el('div', BOX), c = el('div', CARD); b.appendChild(c);
      var needSetup = st && st.ok && !st.setup;
      var mode = needSetup ? 'setup' : 'login';
      function draw() {
        var tabs = needSetup ? '' :
          '<div style="display:flex;gap:6px;margin:10px 0"><button data-m="login" style="' + BTN2 + (mode === 'login' ? ';background:#2a2822' : '') + '">관리자 비밀번호</button>' +
          '<button data-m="pair" style="' + BTN2 + (mode === 'pair' ? ';background:#2a2822' : '') + '">기기 연결 코드</button></div>';
        var body = '';
        if (mode === 'setup') {
          body = '<p style="color:#bdb6a4;font-size:14px">처음 한 번만 관리자 비밀번호를 만듭니다. (8자 이상)</p>' +
            '<input id="hoA1" type="password" placeholder="새 관리자 비밀번호" style="' + INP + '">' +
            '<input id="hoA2" type="password" placeholder="비밀번호 확인" style="' + INP + '">' +
            (st.setupKeyRequired ? '<input id="hoSk" type="password" placeholder="설정 키(서버 SETUP_KEY)" style="' + INP + '">' : '');
        } else if (mode === 'login') {
          body = '<input id="hoA1" type="password" placeholder="관리자 비밀번호" style="' + INP + '">';
        } else {
          body = '<p style="color:#bdb6a4;font-size:14px">관리자 기기의 🔐 메뉴에서 만든 연결 코드를 입력하세요.</p>' +
            '<input id="hoA1" placeholder="XXXX-XXXX" autocapitalize="characters" style="' + INP + ';letter-spacing:3px;text-transform:uppercase">';
        }
        c.innerHTML = '<h3 style="margin:0 0 4px">🔐 홀주문 로그인</h3><div style="color:#8f8873;font-size:13px">매장 ' + esc(t || '(기본)') + '</div>' + tabs +
          '<div id="hoMsg" style="color:#ff8d7a;font-size:14px;min-height:18px;margin-top:4px">' + esc(msg || '') + '</div>' + body +
          '<input id="hoNm" value="' + esc(deviceDefault()) + '" placeholder="기기 이름" style="' + INP + '">' +
          '<button id="hoGo" style="' + BTN + '">' + (mode === 'setup' ? '비밀번호 만들고 시작' : mode === 'login' ? '로그인' : '이 기기 연결') + '</button>';
        Array.prototype.forEach.call(c.querySelectorAll('[data-m]'), function (x) { x.onclick = function () { mode = x.getAttribute('data-m'); msg = ''; draw(); }; });
        c.querySelector('#hoGo').onclick = go;
        c.querySelector('#hoA1').onkeydown = function (e) { if (e.key === 'Enter') go(); };
      }
      function say(m) { c.querySelector('#hoMsg').textContent = m; }
      function go() {
        var v = c.querySelector('#hoA1').value, name = c.querySelector('#hoNm').value || deviceDefault(), req;
        if (mode === 'setup') {
          if (v !== c.querySelector('#hoA2').value) return say('비밀번호 확인이 다릅니다');
          req = api('/api/auth/setup', 'POST', { password: v, deviceName: name, setupKey: (c.querySelector('#hoSk') || {}).value || '' }, t);
        } else if (mode === 'login') {
          req = api('/api/auth/login', 'POST', { password: v, deviceName: name, deviceId: myDeviceId(t) }, t);
        } else {
          req = api('/api/auth/pair', 'POST', { code: v, deviceName: name }, t);
        }
        say('확인 중…');
        req.then(function (j) {
          if (!j.ok || !j.token) return say(j.error || '실패했습니다');
          put(t, { token: j.token, role: j.role, deviceId: j.deviceId, name: j.name, exp: jwtExp(j.token) });
          location.reload();
        }).catch(function () { say('서버에 연결하지 못했습니다'); });
      }
      draw(); document.body.appendChild(b);
    });
  }

  /* ── 손님 QR → 손님 세션 ── */
  function guestBoot() {
    var qt = Q.get('qt'); if (!qt) return;
    var t = pageTenant();
    pending = api('/api/auth/guest-session', 'POST', { qt: qt }, t).then(function (j) {
      if (j && j.ok && j.token) {
        put(t, { token: j.token, role: 'guest', deviceId: '', name: '', exp: jwtExp(j.token) });
        var u = new URL(location.href); u.searchParams.delete('qt');
        history.replaceState(null, '', u.pathname + u.search + u.hash);   // 새로고침으로 시간을 늘리지 못하게
      } else {
        var m = el('div', BOX, ''), c = el('div', CARD + ';text-align:center',
          '<div style="font-size:40px">⚠️</div><p>' + esc((j && j.error) || 'QR 을 다시 스캔해 주세요') + '</p>');
        m.appendChild(c); document.addEventListener('DOMContentLoaded', function () { document.body.appendChild(m); });
      }
    }).catch(function () {}).then(function () { pending = null; });
  }

  /* ── 관리자 메뉴(🔐) — v21.02 · 관리자(admin) 계정 + 관리자 화면에서만 연다 ── */
  function adminPanel() {
    if (roleNow() !== 'admin') return;          /* 일반 서빙·주방·카운터·손님 계정은 우회 호출도 차단 */
    if (screenRole() !== 'admin') return;       /* 관리자 계정이어도 서빙/주방/카운터 화면에서는 안 열림 */
    if (Q.get('guest') || Q.get('qt')) return;  /* 손님 QR 화면 차단 */
    var t = pageTenant(), b = el('div', BOX), c = el('div', CARD + ';max-width:460px'); b.appendChild(c);
    function close() { document.body.removeChild(b); }
    function render(devs, code, qrs) {
      var rows = (devs || []).map(function (d) {
        var seen = d.last_seen ? new Date(d.last_seen * 1000).toLocaleString() : '-';
        var me = d.id === myDeviceId(t) ? ' (이 기기)' : '';
        return '<div style="display:flex;align-items:center;gap:8px;padding:8px 0;border-bottom:1px solid #2e2b24"><div style="flex:1;font-size:14px">' +
          esc(d.name) + me + ' <span style="color:#8f8873">· ' + esc(d.role) + '</span><br><span style="color:#8f8873;font-size:12px">' + esc(seen) + '</span></div>' +
          (d.revoked ? '<span style="color:#ff8d7a;font-size:13px">해제됨</span>' : '<button data-rv="' + esc(d.id) + '" style="' + BTN2 + '">해제</button>') + '</div>';
      }).join('') || '<div style="color:#8f8873">등록된 기기가 없습니다</div>';
      c.innerHTML = '<div style="display:flex;justify-content:space-between;align-items:center"><h3 style="margin:0">🔐 보안 관리</h3><button id="hoX" style="' + BTN2 + '">닫기</button></div>' +
        '<h4 style="margin:16px 0 4px">기기 목록</h4>' + rows +
        '<h4 style="margin:16px 0 4px">새 기기 연결 코드 (10분 · 1회)</h4>' +
        '<div style="display:flex;gap:6px"><select id="hoRole" style="' + INP + ';margin:0"><option value="counter">카운터</option><option value="kitchen">주방</option><option value="hall">홀</option><option value="admin">관리자</option></select>' +
        '<input id="hoPn" placeholder="기기 이름" style="' + INP + ';margin:0"></div><button id="hoPc" style="' + BTN + '">연결 코드 만들기</button>' +
        (code ? '<div style="font-size:30px;letter-spacing:4px;text-align:center;margin:12px 0;color:#e8a33d">' + esc(code) + '</div>' : '') +
        '<h4 style="margin:16px 0 4px">테이블 QR 주소 만들기</h4>' +
        '<div style="display:flex;gap:6px"><input id="hoSt" placeholder="매장(storeId, 예: s1)" value="s1" style="' + INP + ';margin:0"><input id="hoT1" type="number" min="1" value="1" style="' + INP + ';margin:0;width:70px"><input id="hoT2" type="number" min="1" value="10" style="' + INP + ';margin:0;width:70px"></div>' +
        '<button id="hoQr" style="' + BTN + '">1번 ~ N번 QR 주소 만들기</button>' +
        (qrs ? '<textarea readonly style="' + INP + ';height:120px;font-size:12px">' + esc(qrs) + '</textarea><div style="color:#8f8873;font-size:12px">각 줄을 QR 코드로 만들어 테이블에 붙이세요(줄 앞 숫자 = 테이블 번호).</div>' : '') +
        '<h4 style="margin:16px 0 4px">비밀번호 변경</h4><input id="hoCp" type="password" placeholder="현재 비밀번호" style="' + INP + '"><input id="hoNp" type="password" placeholder="새 비밀번호(8자 이상)" style="' + INP + '">' +
        '<button id="hoPw" style="' + BTN + '">변경(다른 관리자 기기는 다시 로그인)</button>' +
        '<div style="display:flex;gap:6px;margin-top:14px"><button id="hoLo" style="' + BTN2 + '">이 기기 로그아웃</button><button id="hoRot" style="' + BTN2 + '">인쇄한 QR 전부 무효화</button></div>' +
        '<div id="hoM2" style="color:#ff8d7a;font-size:14px;margin-top:8px"></div>';
      var say = function (m) { c.querySelector('#hoM2').textContent = m; };
      c.querySelector('#hoX').onclick = close;
      Array.prototype.forEach.call(c.querySelectorAll('[data-rv]'), function (x) {
        x.onclick = function () { if (!confirm('이 기기를 해제할까요? 즉시 접근이 막힙니다.')) return;
          apiAuthed('/api/auth/devices/revoke', 'POST', { id: x.getAttribute('data-rv') }).then(load); };
      });
      c.querySelector('#hoPc').onclick = function () {
        apiAuthed('/api/auth/pair-code', 'POST', { role: c.querySelector('#hoRole').value, name: c.querySelector('#hoPn').value })
          .then(function (j) { if (!j.ok) return say(j.error); apiAuthed('/api/auth/devices').then(function (d) { render(d.devices, j.code, qrs); }); });
      };
      c.querySelector('#hoQr').onclick = function () {
        var s = c.querySelector('#hoSt').value.trim(), a = +c.querySelector('#hoT1').value, z = +c.querySelector('#hoT2').value;
        if (!(a >= 1 && z >= a && z - a < 200)) return say('범위를 확인하세요(최대 200개)');
        var out = [], i = a, base = location.origin + '/';
        (function next() {
          if (i > z) return apiAuthed('/api/auth/devices').then(function (d) { render(d.devices, code, out.join('\n')); });
          var n = i++;
          apiAuthed('/api/auth/qr-token', 'POST', { table: n, storeId: s }).then(function (j) {
            if (!j.ok) return say(j.error);
            out.push(n + '번  ' + base + '?' + (t ? 'tenant=' + encodeURIComponent(t) + '&' : '') + 'guest=1&table=' + n + '&qt=' + j.qt);
            next();
          });
        })();
      };
      c.querySelector('#hoPw').onclick = function () {
        apiAuthed('/api/auth/password', 'POST', { current: c.querySelector('#hoCp').value, 'new': c.querySelector('#hoNp').value }).then(function (j) {
          if (!j.ok) return say(j.error);
          put(t, { token: j.token, role: 'admin', deviceId: j.deviceId, name: j.name, exp: jwtExp(j.token) }); say('변경했습니다'); });
      };
      c.querySelector('#hoLo').onclick = function () { drop(t); location.reload(); };
      c.querySelector('#hoRot').onclick = function () { if (confirm('지금까지 인쇄한 모든 테이블 QR이 무효가 됩니다. 계속할까요?')) apiAuthed('/api/auth/qr-rotate', 'POST', {}).then(function (j) { say(j.note || j.error); }); };
    }
    function load() { apiAuthed('/api/auth/devices').then(function (j) { render(j.devices, '', ''); }); }
    document.body.appendChild(b); load();
  }

  /* v21.02 · 🔐 버튼(#hoSecBtn)은 관리자(admin) 계정 + 관리자 화면일 때만 만들고, 그 밖에는 아예 없앤다.
     index.html render() 가 화면 역할이 바뀔 때마다 HOAuth.syncSecBtn() 을 부른다. */
  var secBtn = null;
  function syncSecBtn() {
    try {
      if (!secAllowed()) {
        if (secBtn && secBtn.parentNode) secBtn.parentNode.removeChild(secBtn);
        var old = document.getElementById('hoSecBtn'); if (old && old.parentNode) old.parentNode.removeChild(old);
        secBtn = null;
        return;
      }
      if (secBtn && secBtn.parentNode && document.body.contains(secBtn)) return;
      /* v21.00 · 시트(테이블 상세 · ⚙️ 설정)나 광고가 열려 있으면 🔐 버튼을 숨긴다 —
         테이블 상세 하단 [금액 나누기] 버튼 위에 살짝 겹쳐 보이던 것(닫으면 제자리에 다시 나온다) */
      try {
        if (!document.getElementById('hoSecBtnCss')) {
          var st = document.createElement('style'); st.id = 'hoSecBtnCss';
          st.textContent = '#sheetWrap.open ~ #hoSecBtn,#ad.open ~ #hoSecBtn{opacity:0!important;visibility:hidden!important;pointer-events:none!important}';
          (document.head || document.documentElement).appendChild(st);
        }
      } catch (e) {}
      /* v21.02 · 하단 탭 바(60px) 위로 올려 '주문자' 탭을 가리지 않게 한다 */
      var b = el('button', 'position:fixed;left:8px;bottom:calc(72px + env(safe-area-inset-bottom,0px));z-index:2147482000;width:38px;height:38px;border-radius:50%;border:1px solid #4a463b;background:#1b1a17;color:#fff;font-size:18px;opacity:.55;cursor:pointer', '🔐');
      b.id = 'hoSecBtn'; b.title = '보안 관리'; b.setAttribute('aria-label', '보안 관리'); b.onclick = adminPanel;
      document.body.appendChild(b); secBtn = b;
    } catch (e) {}
  }

  /* v21.06 · 로그인이 필요한 상태인가 — 🔄 모드변경(index.html)이 이 값을 보고 로그인 창을 연다.
     · pendingAuth 에 401 required 문구가 있으면 true
     · 저장 기록이 없거나(최초 로그인) 토큰이 만료됐으면 true · 살아 있는 토큰이면 false
     · 손님 화면(?guest=1 · ?qt=)은 대상 아님(false) */
  function needsLogin() {
    if (Q.get('guest') || Q.get('qt')) return false;
    var t = pageTenant();
    return !!pendingAuth[t || '_'] || !get(t);
  }
  /* v21.06 · 명시적으로 로그인 창 열기(모드변경 · 콘솔). msg 를 안 주면 마지막 401 required 문구를 띄운다 */
  function openLogin(msg) {
    if (Q.get('guest') || Q.get('qt')) return;
    var t = pageTenant();
    if (msg == null || msg === '') msg = pendingAuth[t || '_'] || '';
    showLogin(msg);
  }

  window.HOAuth = {
    token: function () { var r = get(pageTenant()); return r && r.token; },
    role: function () { var r = get(pageTenant()); return r && r.role; },
    /* v21.00 · 서버 기기 연결 코드로 정한 이 기기의 이름(예: 동호) — 읽기 전용 */
    name: function () { var r = get(pageTenant()); return (r && r.name) || ''; },
    logout: function () { drop(pageTenant()); location.reload(); },
    panel: adminPanel,
    /* v21.02 · 화면 역할이 바뀔 때마다 index.html render() 가 불러 🔐 버튼을 맞춘다 */
    syncSecBtn: syncSecBtn,
    screenRole: screenRole,
    /* v21.06 · 🔄 모드변경 용 — 세션이 끊겼으면 로그인 창을 연다 */
    needsLogin: needsLogin,
    openLogin: openLogin,
    pendingMsg: function () { return pendingAuth[pageTenant() || '_'] || ''; }
  };
  guestBoot();
  document.addEventListener('DOMContentLoaded', function () {
    syncSecBtn();
    /* v21.06 · 로그인 창 자동 팝업은 '최초 로그인'(저장된 로그인 기록이 아예 없을 때)만.
       기록이 있으면 토큰이 만료됐어도 띄우지 않고 🔄 모드변경 을 누를 때 연다. */
    if (!Q.get('guest') && !Q.get('qt') && !rawRec(pageTenant())) showLogin();
  });
})();
