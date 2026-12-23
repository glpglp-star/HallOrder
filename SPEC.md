# HallOrder SPEC — 홀주문 SaaS 단일 기준 문서

> 최종 갱신: 2026-12-24 · 대상: 로컬 v21.04 (보안 패치 Phase 1 · **미푸시**) · 라이브: https://hallorder.onrender.com (v21.03)
> 이 문서는 **"무엇을 만들고, 무엇을 절대 건드리지 않는가"**의 기준이다. 기능 추가·수정 전에 이 파일 → `CLAUDE.md` → `README.md`(해당 §) 순으로 읽는다.
> 버전별 변경 기록은 `README.md` §1~§34, 기능 지도는 `memory/topics/hall-order-saas/docs/feature-map.md`, 변경 이력은 `docs/build-history.md`에 있다.

## 1. 서비스 목적

음식점 홀 주문·주방·카운터·정산·관리를 하나의 웹 앱으로 묶은 **매장용 SaaS**다.

- **손님(QR)**: 테이블 QR을 찍으면 그 테이블 전용 주문 화면만 보인다. 2시간 손님 세션으로 자기 테이블 주문만 올린다.
- **홀(서빙)·주방·카운터·최종관리자**: 관리자 앱 하나에서 네 화면을 오간다(역할별 탭·권한).
- **본사(가맹 승인·구독)**: 가맹점 승인·구독/만료·가맹점 관리자 계정을 관리한다. 상용화 때 별도 **`HallOrder HQ`** 앱/서버로 분리할 예정이다(아직 프로토타입은 앱 안에 있음 — §5 보안 계획 참고).
- 다른 가게에도 팔기(SaaS): 매장(테넌트)마다 데이터가 완전히 갈리고, 테이블 수로 요금을 매긴다.

## 2. 아키텍처 · 파일 지도

| 파일 | 줄 수 | 역할 |
| --- | --- | --- |
| `index.html` | 22,967줄 (약 1.66MB) | 전 화면·로직 단일 파일. 역할: `orderer`(홀) · `kitchen` · `counter` · `admin` · `guest`. `appVer = 'v21.04'` (22828행) |
| `app.py` | 4,302줄 | Flask API + DB(SQLite/PostgreSQL 어댑터 `PgConn`) + 백업/복원 + PC DB 서버 + `ProxyFix`(Render/`HO_TRUST_PROXY=1`) |
| `auth.py` | 1,119줄 | 서버 로그인·역할별 API 권한(`POLICY`/`_guard`), 기기 연결 코드, 서명 QR, 손님 세션, scrypt 해시·잠금 · v21.04: SETUP_KEY Fail-Closed · `ProxyFix` 실제 IP 슬라이딩 윈도우 레이트리밋 · CSRF(`Sec-Fetch-Site`+정확 `Origin`) · 본사 인증(`k:"hq"`·`HQ_SECRET`) |
| `ho-auth-client.js` | 314줄 | `<head>` 맨 앞에서 로드. fetch에 `Authorization` 자동 첨부, 로그인 오버레이, 🔐 보안 관리 패널, `#hoSecBtn` |
| `seed_data.py` | — | 기본 시드(기본 테이블 20개 등) |
| `render.yaml` | — | Render 배포 정의 — **`autoDeploy: true`** (main 푸시 → 자동 배포) |
| `Procfile` · `requirements.txt` | — | gunicorn 실행 (`--workers 2 --threads 4 --timeout 60`) |

- **실행 환경**: Render 무료 웹 서비스 `hall-order-saas`(Python 3.12.6). `DATABASE_URL`(Neon PostgreSQL)이 있으면 PostgreSQL(`dbType: "postgresql"`), 없으면 로컬 SQLite(`hall_order.db`).
- **테스트**: `/workspace/restaurant-order-saas/`(런타임 사본, 6개 파일이 `work/HallOrder/`와 바이트 동일) + `/workspace/restaurant-order-saas-tests/_t21xx.py`. 브라우저 점검은 Playwright 390×844.
- **매장 PC 서버 모드**(v20.78): 같은 와이파이 PC가 매장 DB 서버가 될 수 있고, 클라우드와 자료를 주고받는다. 같은 코드(`app.py`)가 로컬에서도 돈다.

## 3. 테넌트(매장) 구조

- 매장 아이디는 URL `?tenant=HS-1001`(또는 `?store=`)로 정한다. **모든 기기의 주소는 `https://hallorder.onrender.com/?tenant=HS-1001`로 통일한다.**
- 매장 아이디 규칙: `^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$` (대문자 정규화, `app.py` `TENANT_ARG_RE`).
- **`tenantIdOf()` / `pageTenant()` 결정 순서 (v20.98 — 절대 깨지 말 것)**
  1. 주소의 `?tenant=` / `?store=` 가 있으면 **항상 그 값**이 이긴다(대문자).
  2. 주소에 없고 화면이 **공개 클라우드**(`http/https` + 사설 IP 아님, 예: `hallorder.onrender.com`)이면 `''`(서버 기본 매장)을 쓴다 — 이 기기의 옛 `localStorage`(`hos.fb.cfg.tenantId` · `hos.fb.storeCode`)는 **무시**한다.
  3. 같은 와이파이 PC 서버(`192.168.x.x` · `localhost` · `.local`)와 로컬(`file:` · `pickle://`)은 예전처럼 `hos.fb.cfg.tenantId` → `hos.fb.storeCode` 순으로 이어 쓴다.
  4. `?tenantReset=1` 은 저장값을 지운다.
- **DB 분리**: PostgreSQL에서는 매장별 스키마 `ho_t_<매장>` (예: `ho_t_HS-1001`), SQLite에서는 `hall_order_<매장>.db` 파일. 등록된 매장 목록은 `public.ho_tenants`(PG) / 파일 목록(SQLite). `GET /api/health`의 `knownTenants: ["HS-1001"]`.
- **기본 매장(`tenant=""`)**: `?tenant=` 없이 연 주소. 현재 관리자 미설정(`/api/auth/status` → `setup:false`). `HS-1001`은 `setup:true`.
- **`svrAdoptBlank(d)` 안전장치 (v20.98 — 절대 깨지 말 것)**: 서버가 **완전히 빈** 상태(`full===true` · `rev===0` · `seeded!==true` · `ok!==false` · 지점/메뉴/주문/추가/정산/meta 모두 0건)일 때만 이 기기 자료로 채운다. 서버에 자료가 조금이라도 있으면(`rev>0` 등) 절대 덮어쓰지 않고 서버 스냅샷을 따른다. 서버 로그인이 켜져 있으면 **관리자 역할만** 빈 서버를 채운다(직원 역할은 403).
- **`allowCreate: true`**: `GET /api/health`에 항상 `true`로 나가는 필드(현재 동작 유지).

## 4. 핵심 도메인 규칙

### 4.1 요금제 (v21.01 — 사용자 확정: "기본 유료 3천원 20개")
- 상수 (`index.html` 6105~6106행): `BASE_TABLES=20` · `BASE_FEE=3000` · `FREE_TABLES=20` · `TABLE_UNIT=10` · `TABLE_FEE=3000` · `MAX_TABLES=60`.
- 계산식: `tableFeeOf(n) = n<=0 ? 0 : 3000 + ceil(max(0, n-20)/10)*3000`
  - 1~20개 **3,000원** · 21~30개 6,000원 · 31~40개 9,000원 · 41~50개 12,000원 · 51~60개 15,000원.
- 기본 매장(`paid` 아님)도 **20개까지 그대로 보인다**. 20개 초과 테이블은 `유료 좌석 추가`(`paid`)를 먼저 켜야 한다.
- 화면 문구: `기본 3,000원 (20테이블) · 추가 10개당 +3,000원`. 프리셋 20/30/40/50.
- **기존 저장값 보존**: 이미 저장된 매장의 `tables` 값은 그대로 둔다(값이 없거나 신규만 20).
- 앱 안의 테이블 UI는 **절대 건드리지 않는다**는 오해 없이: 요금·한도 로직은 위 상수 한 곳에서만 바꾼다(중복 상수 금지).

### 4.2 영업시간 · 마감 후 주문 차단 · +2시간 결제 허용 (v20.81)
- 지점 `store`의 `openTime` · `closeTime`(HH:MM)으로 영업 상태를 계산한다.
- **영업 중**: 정상 주문.
- **마감 후 ~ 다음 오픈 전**: **새 주문은 차단**한다 — 손님 QR · 직원 서빙 · 카운터 항목 추가 · 주방 추가 모두 차단(`orderAfterCloseBlock`). 단 **결제·정산은 계속 가능**하다(`🌙 영업 마감 (오더 차단 · 결제 가능)`).
- **마감 +2시간 경과**: 미결제 테이블이 남아 있으면 배너·토스트·알림음·Notification으로 경고(`⚠️ 마감 후 2시간 경과! 미결제 N곳 …`). 2시간까지는 결제 허용.
- 마감 후 생성된 주문·정산에는 `🌙 마감 후 주문` / `🌙 마감 후 결제` 배지가 붙는다.
- 영업시간 미설정이면 상태 배지 `미설정`이고 차단하지 않는다.

### 4.3 서버 기준 PIN · 권한 (`auth.py` — v20.98)
- **서버 API 권한의 단일 기준은 `auth.py`**다: 관리자 비밀번호(scrypt 해시) + 기기 역할 토큰(JWT 서명, `AUTH_SECRET`).
  - 역할: `admin`(전부) · `counter`(주문·추가·정산·합석/분할/삭제) · `kitchen`(주문 보기·확인) · `hall`(주문 입력·수정) · `guest`(자기 테이블 주문만).
  - 기본 정책: `DEFAULT_ROLES = ADMIN` — `POLICY`에 없는 `/api/*`는 **관리자 전용**(reset·restore·backup·store·menu·tenant·pc-server·auth 관리 API 6개).
  - 공개(PUBLIC)만 허용: `GET /api/health` · `/api/auth/status` · POST `/api/auth/setup`·`login`·`pair`·`guest-session` · `/api/billing/webhook`(자체 비밀) · `GET /api/blob/…` · `GET /api/photo/…`. **`GET /api/health`는 늘 공개 유지**(10분 깨우기 스케줄용).
  - `login 5회 실패 → 15분 잠금`(매장 전체 15회), 손님 주문 분당 10건 제한, 기기 해제 즉시 반영, 관리자 비밀번호 변경 시 다른 관리자 기기 재로그인.
  - 기기 연결 코드: 10분 · 1회용(`/api/auth/pair-code` → `/api/auth/pair`).
  - 테이블 QR: 서명 토큰 `qt` (기본 `QR_TOKEN_DAYS`) → `/api/auth/guest-session` → 2시간 손님 세션. **예전 `?guest=1&table=N` QR은 무효**다.
  - `SETUP_KEY` 환경변수가 **비어 있으면 `/api/auth/setup`·`/api/hq/setup` 이 503 으로 막힌다(Fail-Closed, v21.04)**. 설정된 경우에만 그 키가 맞아야 최초 설정이 된다(틀리면 403). 이미 관리자 비밀번호가 있는 매장(`HS-1001`, `setup:true`)은 영향 없다. `status` 의 `setupKeyRequired` 는 `SETUP_KEY` 존재 여부.
  - **토큰 종류·키 분리 (v21.04)**: 매장 기기 토큰 `k:"store"`(`AUTH_SECRET` 서명 · v20.98~21.03 의 `k:"dev"` 토큰도 `_guard` 가 계속 수용해 로그아웃 없음) · 손님 `k:"gst"` · 본사 `k:"hq"`(**`HQ_SECRET`** 전용 서명). `HQ_SECRET` 이 없으면 `/api/hq/*` 는 503, 본사 토큰은 매장 `/api/*` 401, 매장 토큰은 `/api/hq/*` 401. 최소 본사 API: `GET /api/hq/status` · `POST /api/hq/setup` · `POST /api/hq/login` · `GET /api/hq/me`(저장소는 기본 스키마 `auth_hq_admin`·`auth_hq_kv`·`auth_hq_fail` 뿐).
  - **레이트리밋 (v21.04)**: `ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)` 는 `RENDER`/`RENDER_EXTERNAL_HOSTNAME`/`HO_TRUST_PROXY=1` 일 때만 적용. `client_ip()` 는 `request.remote_addr`(프록시가 붙인 마지막 XFF)만 쓴다. `rate_check()` 슬라이딩 윈도우(60초·IP 별): login 20 · setup 10 · pair 20 · guest-session 120 · password 10 회/분(`AUTH_RL_*_PER_MIN`) → 초과 시 429 + `Retry-After`.
  - **CSRF (v21.04)**: 상태 변경 `/api/*` 요청에 `Sec-Fetch-Site: cross-site` 차단, `Origin` 이 있으면 같은 출처 또는 `CORS_ORIGINS` 와 **스킴·호스트·포트 정확 일치**만 허용(`Origin: null`·목록 밖 `same-site` 도 차단). 헤더 없는 curl·서버 대 서버는 통과, `/api/billing/webhook` 제외. `HO_CSRF_MODE=enforce`(기본) · `log`(차단 없이 `[csrf]` 로그만) · `off`.
  - `/api/push` 세부 제한(`_check_push`): 직원 역할은 `stores`/`menus` 변경 403, `meta|pins` 변경 403, 선결제·정산·삭제는 카운터만, 손님은 `orders`만(확인 표시 불가·자기 테이블만).
  - `POST /api/restore`는 인증 테이블(`auth_*`)을 건드리지 않는다.
- **화면 PIN (`getPin`/`setPin` · `meta.pins` · `hqAccounts`)**: 서버 로그인이 켜져 있으면 **이 기기 화면 잠금용으로만** 남는다(서버 API 권한을 바꾸지 않음). 관리자 역할의 `meta|pins`만 서버로 동기화된다.
- **🔐 보안 관리 버튼/패널 (v21.02)**: `HOAuth.role()==='admin'` **그리고** 지금 화면이 관리자(`screenRole()==='admin'`)일 때만 표시·열림. 서빙(`orderer`)·주방·카운터·손님 화면에서는 버튼이 사라지고 `HOAuth.panel()`도 열리지 않는다.

### 4.4 기기·직원별 개별 설정 (사람마다 다른 것은 기기/직원별로)
- **기기별 `localStorage`**: 화면 크기 `hos.screenSize` · 버튼 크기 `hos.uiBtnScale` · 주방 볼륨 `hos.kitchenVol` · 카운터 0원 메뉴 표시 `hos.ctShowZero` · 구글 드라이브 URL `hos.gdriveUrl`/`hos.gdriveOn` · 기기 ID `hos.fb.device`.
- **직원별**: 직원 이름 `hos.staffName` · 전화 `hos.staffPhone` · **서빙 메뉴판 커스텀**(내 탭·순서·숨김·이름) `serveMenuKey(storeId)` = `hos.smenu.v1.*`.
- **공용(서버 우선)**: 메뉴 음성 말투(별칭) `menuVoice`, 테이블 호출어 `tableVoiceSuffix` 등. `bkAppSettingsPush()`가 서버 `/api/backup/schedule`로 올리고 `bkApplyServerAppSettings()`(v20.96)가 공용만 서버 값을 적용한다 — **개인 설정은 덮어쓰지 않는다**.
- 원칙: **자동으로 할 수 있는 건 기본 동작**, 직접 입력이 필요한 특수한 경우만 설정창에 둔다. **중복 버튼·중복 설정 금지** — 한 화면/한 곳에만 둔다. 설정·토글을 누를 때 스크롤이 튀지 않게 유지한다.

### 4.5 스크롤 위치 고정 (v20.95 · v20.99 — 기본 동작)
- 배경 다시 그리기·설정 토글·접기에서 화면이 튀지 않는다: `scrollSnapshot()` / `scrollRestore()` / `scrollRestoreSoon()`, `setHTML()`의 동일 DOM 재사용, 동일 레코드 `svrWrite` 스킵, `overflow-anchor: none`, `closeSheet`·`flushRenderPend` → `bgRender`.
- 사용자가 곧바로 손으로 스크롤하면 늦게 돌리지 않는다(터치·휠·키·포인터 시 취소).
- 새 UI를 추가해도 이 원칙을 깬다(전체 innerHTML 교체·스크롤 0으로 점프 등)이면 안 된다.

## 5. 절대 건드리지 말 것 · 하지 않을 것

1. **기존 기록·설정·메뉴·API 키 소실 금지** — 업데이트·재배포해도 저장된 주문·정산·장부·메뉴·지점·영업시간·PIN·백업 URL·API 키가 사라지면 안 된다. 빈 서버/복원 안전장치(`svrAdoptBlank` · `lastGood` · 복원 전 안전 스냅샷)를 우회하지 않는다.
2. **`HS-1001` 라이브 데이터를 건드리지 않는다** — 테스트는 로컬 사본(`/workspace/restaurant-order-saas`)에서 돌린다. 라이브에 시험용 쓰기·reset·restore를 하지 않는다.
3. **무단 배포·푸시 금지** — `main`에 푸시하면 `render.yaml`의 `autoDeploy: true`로 **즉시 라이브 배포**된다. 사용자 확인 없이 push하지 않는다. 문서만 추가하는 경우도 커밋·푸시하지 않고 작업 트리에 둔다.
4. **중복 버튼·중복 설정 금지** — 같은 기능의 버튼/설정을 여러 화면이나 여러 곳에 두지 않는다. 사람마다 다른 항목은 기기·직원별 개별 설정으로 둔다.
5. **`app.py`·`index.html` 무단 리팩토링 금지** — 22,967줄/4,302줄 단일 파일이다. 요청된 변경만 **최소 diff**로 넣는다. 대규모 분리·정리는 별도 계획과 사용자 확인 뒤에만.
6. **`GET /api/health` 공개 유지** — 스케줄(`🟢-홀주문-서버-깨우기`)이 10분마다 호출한다. 인증을 걸면 안 된다. 응답 필드(`ok` · `dbType` · `allowCreate` · `knownTenants` …)를 깨지 않는다.
7. **`v20.98` 보안 가드 유지** — `tenantIdOf()` · `pageTenant()`(공개 클라우드에서 localStorage 매장값 무시) · `svrAdoptBlank`(빈 서버일 때만 채움) · `auth.py`(scrypt · 잠금 · 역할 권한 · 서명 QR · CORS) · `ho-auth-client.js` 자동 토큰 첨부. 이 가드를 우회하는 코드를 넣지 않는다.
8. **`auth.py` POLICY를 넓히지 않는다** — 새 API를 추가할 때 `PUBLIC`/`ANY`로 두면 안 된다. `meta|pins`·`stores`·`menus`·정산·삭제 권한을 풀지 않는다.
9. **비밀값을 지어내지 않는다** — `SETUP_KEY` · `AUTH_SECRET` · `HQ_SECRET` · `BILLING_WEBHOOK_SECRET` · Neon `DATABASE_URL` 비밀번호 · API 키를 임의로 만들거나 코드/문서에 적지 않는다. 사용자가 Render/Neon 화면에서 직접 넣는다.
10. **`LocalHallServer`(APK 내장 폰 서버)는 아직 v20.98 패치 미적용** — APK·폰 서버를 보호됐다고 가정하지 않는다. 소스가 이 저장소에 없으므로 서버 보안은 PC/클라우드 기준으로만 얘기한다.
11. **브라우저 저장소를 지우는 코드 금지** — `localStorage.clear()`·`?tenantReset=1` 자동 호출 등. 기존 저장값은 보존한다.
12. **영구 삭제 금지** — 작업 파일·구버전은 `mv`로 보관(`work/_archive_*`), `rm -rf` 하지 않는다.

## 6. 완료 검증 체크리스트 (변경할 때마다)

- [ ] 변경 전후 `git -C work/HallOrder diff --stat`로 **의도한 파일·줄만** 바뀌었는지 확인 (무단 리팩토링 0).
- [ ] 사본 동기화: `/workspace/restaurant-order-saas/`의 6개 파일(`index.html`·`app.py`·`auth.py`·`ho-auth-client.js`·`seed_data.py`·`render.yaml`)이 바이트 동일한지 확인(`_t21xx.py`가 검사).
- [ ] **정적/로직 테스트**: `python3 restaurant-order-saas-tests/_t21xx.py` (최신: `_t2104.py` · v21.04 보안 Phase 1) 통과 — QuickJS 요금·렌더, 정적 구조, 403 등. 오래된 버전 고정 시험(`_t21xx`)의 `appVer`·"파일 변경 0" 검사는 그 버전 기준이라 실패할 수 있다.
- [ ] **인증 회귀**: `python3 /workspace/.cache/ho_sec_pack/pack/test_auth.py` (70개) 통과 — 서버 권한·잠금·QR·세션.
- [ ] **브라우저(390×844)**: Playwright — 가로 넘침 0 · 스크롤 튀김 0 · 🔐 버튼 관리자 화면 전용 · 스크린샷 `/workspace/hall-order-v21xx-preview/`.
- [ ] **`appVer`**: `index.html` 22828행 `appVer`를 실제 버전으로 올리고 README §번호에 변경 기록을 남긴다.
- [ ] **라이브 읽기 점검** (쓰기 금지, GET만):
  - `curl -s https://hallorder.onrender.com/api/health` → `ok:true` · `dbType:"postgresql"` · `allowCreate:true` · `knownTenants:["HS-1001"]`.
    (참고: 2026-12-23 확인 기준 `/api/health` 응답에 `version` 필드는 없다. 버전은 `index.html`의 `appVer`와 `git log`로 확인한다.)
  - `curl -s https://hallorder.onrender.com/api/auth/status?tenant=HS-1001` → `ok:true` · `setup:true` · `setupKeyRequired:false` (현재 `SETUP_KEY` 미설정 상태).
  - `curl -s https://hallorder.onrender.com/api/auth/status` → 기본 매장 `setup:false`.
- [ ] **배포 확인**: 푸시했다면 Render 자동 배포가 끝난 뒤 `index.html`의 `appVer`와 `/api/health`를 다시 확인하고, 구버전이면 Render 대시보드에서 Manual Deploy.
- [ ] **문서**: 이 `SPEC.md`와 충돌하는 변경이면 `SPEC.md`·`README.md`·`CLAUDE.md`를 함께 갱신한다.
