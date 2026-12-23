# HallOrder 보안 패치 계획 — SETUP_KEY · 본사 인증 서버 이전 · 운영 보안

> 작성: 2026-12-23 · 대상: `work/HallOrder` (`abbf3b9` v21.02, 라이브 https://hallorder.onrender.com)
> **이번 단계에서는 `index.html`·`app.py`·`auth.py`·`ho-auth-client.js` 런타임 코드를 수정하거나 커밋·푸시하지 않았다.** 문서만 추가한 계획서다. (`render.yaml`의 `autoDeploy: true` 때문에 푸시만 해도 라이브가 재배포된다.)

---

## 0. 2026-12-23 라이브 확인 결과 (GET 읽기만, 변경 없음)

| 주소 | 응답 (확인값) |
| --- | --- |
| `GET https://hallorder.onrender.com/api/health` | `ok:true` · `dbType:"postgresql"` · `db:"postgresql"` · `allowCreate:true` · `knownTenants:["HS-1001"]` · `tenant:""` · `tenantExists:true` · `entities:22` · `rev:1` · `host:"hallorder.onrender.com"` · `local:false` |
| `GET https://hallorder.onrender.com/api/auth/status` | `ok:true` · `setup:false` · `setupKeyRequired:false` · `tenant:""` |
| `GET https://hallorder.onrender.com/api/auth/status?tenant=HS-1001` | `ok:true` · `setup:true` · `setupKeyRequired:false` · `tenant:"HS-1001"` |

- 확인 시각: 2026-12-23 17:0x KST. **세 응답 모두 그대로 성공** = 서버 정상, PostgreSQL 연결 정상.
- `setupKeyRequired:false` → **Render `Environment`에 `SETUP_KEY`가 아직 없다.**
- 기본 매장(`tenant=""`)은 `setup:false` = **관리자 비밀번호 미설정 상태**이고, `SETUP_KEY`가 없어 지금 열면 **먼저 접속한 사람이 관리자가 될 수 있다**(아래 1순위).
- `HS-1001`은 `setup:true` = 이미 관리자 비밀번호 설정 완료.
- 참고: 현재 `/api/health` 응답에는 `version` 필드가 없다(버전은 `index.html`의 `appVer='v21.02'`와 커밋 `abbf3b9`로 확인).
- `allowCreate:true`는 `/api/health`가 늘 내보내는 값이라 밖에서 바꿀 수 없다. 새 매장 생성(`/api/push` 등)은 `auth.py`가 관리자 토큰만 허용하는지 별도 확인이 필요하다(아래 Phase 1).

## 1. 위험도 요약 (지금 남아 있는 것)

| # | 위험 | 등급 | 지금 상태 | 처리 단계 |
| --- | --- | --- | --- | --- |
| 1 | `SETUP_KEY` 미설정 — 기본 매장(`tenant=""`) 최초 접속자가 관리자 | 🔴 치명 | 확인됨 (`setupKeyRequired:false`, 기본 매장 `setup:false`) | Phase 1 (사용자가 Render에서 직접 설정) |
| 2 | 본사 마스터 계정 평문 `hqadmin` / `9999`가 `index.html`에 노출 + 클라이언트 검증 | 🔴 치명 | 코드 16845·16865·16887·16959·17519행 | Phase 2~4 |
| 3 | 가맹점 관리자 계정·PIN(`S.meta.hqAccounts`)이 클라이언트 `localStorage`/`meta`에 평문 저장 | 🟠 높음 | `hqLoginTry()` 가 화면에서 PIN 비교 | Phase 2~4 |
| 4 | Neon DB 비밀번호가 채팅을 두 번 거쳤음 | 🟠 높음 | 아직 교체 확인 없음 | Phase 0 (사용자) |
| 5 | 예전 `?guest=1&table=N` QR이 무효 — 새 서명 QR(`qt=`) 재인쇄 필요 | 🟡 중간 | 미확인 | Phase 0 (사용자) |
| 6 | APK 내장 `LocalHallServer`(폰 서버)에 v20.98 보안 패치 미적용 | 🟡 중간 | 소스가 이 저장소에 없음 | Phase 5 |
| 7 | 본사 기능이 매장 앱 안에 함께 있음(가맹 승인·구독·계정 관리) | 🟠 높음 | 프로토타입 | Phase 4 (`HallOrder HQ` 분리) |

---

## 2. 평문 `hqadmin` / `9999` 실제 위치 (grep 확인, `work/HallOrder`)

`index.html` 밖(`app.py`·`auth.py`·`ho-auth-client.js`·`seed_data.py`)에는 `hqadmin` · `HQ_PIN` · `'9999'` 문자열이 **없다**. 전부 `index.html` 안에 있다.

| 줄 | 코드 (발췌) | 역할 |
| --- | --- | --- |
| 16845 | `var HQ_PIN='9999';` | 본사 기본 PIN 상수 |
| 16865 | `var master={ adminId:String(m.adminId\|\|'hqadmin'), pin:String(m.pin\|\|HQ_PIN), name:... };` | `hqAccountsOf()` — 저장된 마스터 계정이 없으면 기본 `hqadmin`/`HQ_PIN` |
| 16887 | `function hqMasterPinLen(){ var p=String(hqMasterAccount().pin\|\|HQ_PIN); ... }` | PIN 입력 자리수 계산 |
| 16959 | `... 기본 ID <b>hqadmin</b> · PIN <b>9999</b>. 본사 PIN 잠금도 이 PIN을 씁니다.` | 화면 안내 문구에 평문 노출 |
| 17519 | `var mpin=String(hqMasterAccount().pin\|\|HQ_PIN); ... if(TQ.hq.entry===mpin)` | `tqHqKey()` — **클라이언트에서 입력 PIN과 비교**해 본사 잠금 해제 |

연관 클라이언트 로직(모두 브라우저 안에서 판단):
- `hqAccountsOf()` / `hqAccountsSave()` / `hqMasterAccount()` (16859~16886) — 마스터·가맹점 계정을 `S.meta['hqAccounts']`와 `localStorage`에 **평문 PIN**으로 저장.
- `hqLoginTry()` (18974~19011) — 매장 코드 또는 가맹점 관리자 ID로 로그인할 때 `acc.pin`·`getPin('admin')`을 **클라이언트에서 비교**.
- `tqRegister()` · `tqSetStatus()` · `tqApprove/TqHold` (17230~17410) — 본사 승인·정지·구독일 변경이 서버(`/api/push` → `meta|stores`)로 나간다. 본사 전용 서버 API가 아니다.
- `tqHqKey()` (17511~17530) — 본사 대시보드 잠금을 클라이언트에서 해제.

**왜 위험한가**: `index.html`은 누구나 내려받는 공개 파일이다. `hqadmin/9999`를 알면 본사 화면·가맹점 승인·계정 관리에 접근할 수 있고, 클라이언트 비교라 콘솔에서 `TQ.hq.locked=false`로 우회할 수 있다. 서버(`auth.py`)의 `DEFAULT_ROLES = ADMIN`은 **매장 관리자(admin) 토큰**만 막을 뿐, "본사"라는 별도 권한이 없다.

---

## 3. 단계별 마이그레이션 계획

원칙: **한 번에 하나, 되돌릴 수 있게.** 각 단계 끝에 검증 → 실패 시 되돌리기 지점(커밋 해시). 사용자 확인 없이는 push하지 않는다.

### Phase 0 — 사용자 손으로 하는 운영 보안 (코드 변경 없음) · **먼저 할 것**

**0-1. Render `Environment`에 `SETUP_KEY` 넣기** (약 2분)
1. Render 대시보드(로그인 `glpglp@naver.com` Google 계정) → 서비스 **`hall-order-saas`** → 왼쪽 **Environment**.
2. `SETUP_KEY` 행이 있는지 확인(없으면 `Add Environment Variable` → Key `SETUP_KEY`).
3. 값은 **아무도 모르는 긴 무작위 문자열**로 사용자가 직접 만든다 — 예: 브라우저 주소창에 쓰지 말고, 메모장에서 무작위 32자 이상(영문 대소문자+숫자)을 만들어 붙여넣는다. **이 채팅/AI에게 값을 알려주지 않아도 되고, 문서·코드에 적지 않는다.**
4. **Save Changes** → Render가 자동으로 재시작(몇 십 초).
5. 확인(읽기만): `curl -s "https://hallorder.onrender.com/api/auth/status?tenant=HS-1001"` → `"setupKeyRequired":true`가 되어야 한다.
6. ⚠️ `SETUP_KEY`를 넣은 뒤 **기본 매장(`?tenant=` 없이 연 주소)은 아직 `setup:false`** 다. 아무도 기본 매장을 설정하지 않도록, 되도록 빨리 사용자가 `https://hallorder.onrender.com/`에서 최초 설정(또는 기본 매장을 쓰지 않을 계획이면 방치하지 말고 관리자 비밀번호를 설정)을 해 둔다. `HS-1001`은 이미 설정 완료(`setup:true`)라 영향 없다.

**0-2. Neon DB 비밀번호 교체 (리마인더)**
- 2026-12-18에 받은 Neon 연결 문자열이 채팅을 두 번 거쳐 전달됐다(12-22 14:25에 Render `DATABASE_URL`로 입력). 여유 있을 때 **Neon 콘솔(`atmglpglp@gmail.com` Google 로그인) → 프로젝트 `hallorder` → Roles(또는 Connect) → `Reset password`**로 교체한다.
- 교체하면 Neon이 새 연결 문자열을 보여 준다 → Render `hall-order-saas` → Environment → `DATABASE_URL` 값을 새 문자열로 바꿔 저장.
- 확인: `GET /api/health` → `dbType:"postgresql"` · `ok:true`, 그리고 `https://hallorder.onrender.com/?tenant=HS-1001` 화면에서 기존 주문·메뉴가 그대로 보이는지. (비밀번호만 바뀌므로 데이터는 유지된다.)
- 새 비밀번호는 채팅에 붙여넣지 말고 Render에만 직접 입력한다.

**0-3. 테이블 QR 재인쇄**
- v20.98부터 예전 `?guest=1&table=N` QR은 손님 세션이 생기지 않아 주문이 안 된다.
- 최종관리자 계정(admin) + 관리자 화면에서만 보이는 **🔐 버튼 → 「테이블 QR 주소 만들기」**로 `…?tenant=HS-1001&guest=1&table=N&qt=<서명토큰>` 주소를 만들어 QR로 인쇄·교체한다. 손님은 매장 와이파이(`GUEST_ALLOWED_CIDRS`) 안에서 스캔해야 한다.
- `qr-rotate`를 누르면 이전에 인쇄한 모든 QR이 무효가 되니, 인쇄 직전에만 누른다.

### Phase 1 — 서버 측 최소 보강 (다음 배포 때, 사용자 확인 후)
목표: `SETUP_KEY` 없이는 새 매장/최초 설정이 절대 열리지 않게 한다. **`auth.py` 변경은 최소화.**
- [ ] `auth.py` `/api/auth/setup`: `SETUP_KEY`가 비어 있으면 `403 "설정 키가 설정되지 않았습니다"`로 막는다(현재는 빈 키면 통과). → 새 매장 최초 설정도 SETUP_KEY 필요.
- [ ] `auth.py` `/api/push`·`/api/store`·`/api/tenant` 쪽 새 매장 생성 경로가 `admin` 토큰인지 확인하고, 매장 목록(`stores`) 추가는 서버 API `/api/hq/*`로 옮길 때까지 임시로 막거나 로그를 남긴다.
- [ ] `render.yaml`의 `SETUP_KEY` 주석을 "비워 두면 최초 설정 불가"로 갱신(값은 적지 않음).
- 검증: `test_auth.py` 70/70 + 신규 `_t21xx.py`(SETUP_KEY 미설정 시 setup 403 · 설정 시 200 · 오른 키 403 · 틀린 키 403). 되돌리기: 기능 커밋 revert.

### Phase 2 — 본사 인증 서버 API (`/api/hq/*`) 추가
목표: 본사 마스터 계정을 **서버**가 검증한다. 매장 `auth.py`와 분리된 테이블(`hq_admin`, `hq_kv`, `hq_sessions`)을 **public 스키마**(매장 `ho_t_*` 바깥)에 둔다.
- [ ] `auth.py`(또는 새 `hq_auth.py`)에 본사 전용 정책을 추가한다. `POLICY`에 넣지 말고 **별도 라우트 + 별도 토큰 종류(`k:"hq"`)**로 검증한다(매장 admin 토큰이 본사 API에 못 들어오게).
  - `POST /api/hq/status` (PUBLIC) → `{setup:boolean}` (본사 마스터 존재 여부만)
  - `POST /api/hq/setup` (PUBLIC + `SETUP_KEY`) → 마스터 ID·비밀번호(scrypt) 최초 설정. **기본값 `hqadmin`/`9999` 없음.**
  - `POST /api/hq/login` → scrypt 비교, 5회 실패 15분 잠금(매장 로그인과 같은 `_fail_keys` 패턴), `k:"hq"` 토큰 발급(짧은 만료 12시간).
  - `GET /api/hq/stores` · `POST /api/hq/store/approve` · `POST /api/hq/store/status` · `GET /api/hq/accounts` · `POST /api/hq/account/save` · `POST /api/hq/account/status` · `POST /api/hq/account/pin` — 본사 토큰 필수.
  - `POST /api/hq/lock` — 본사 대시보드 잠금은 로그아웃(토큰 폐기)으로 대신한다.
- [ ] 가맹점 관리자 PIN은 서버에서 **해시로만** 저장(평문 금지). 가맹점 관리자 로그인은 서버 `/api/hq/account/login` 또는 매장 `auth.py`의 기기 연결 코드로 통일한다.
- [ ] `render.yaml`에 `HQ_SECRET`(generateValue) 추가 제안(AUTH_SECRET과 분리).
- 검증: 본사 토큰 없이 `/api/hq/*` 401/403 · 매장 admin 토큰으로도 403 · 잠금 5회 → 429. 되돌리기: 라우트 비활성 플래그.
- **주의**: 이 단계는 Neon `public` 스키마에 새 테이블만 만든다. 기존 `ho_t_HS-1001`·`auth_*`는 건드리지 않는다.

### Phase 3 — 클라이언트 전환 (본사 화면을 서버 검증으로)
- [ ] `index.html` 본사 탭: `tqHqKey()` 클라이언트 PIN 비교 → `/api/hq/login` 호출로 교체. `hqLoginTry()`의 `acc.pin`/`getPin('admin')` 클라이언트 비교 → 서버 로그인으로 교체.
- [ ] ✅ `hqAccountsOf`의 `master` 기본값 `hqadmin`/`HQ_PIN` 제거, 16959행 안내 문구의 `hqadmin`/`9999` 삭제, 16845·16887·17519의 `HQ_PIN` 참조 제거.
- [ ] `tqRegister`/`tqSetStatus` 등 승인·정지·구독 변경을 `/api/hq/store/*`로 교체(기존 `/api/push` 경로는 제거).
- [ ] 기존 `meta.hqAccounts`에 저장된 평문 PIN은 첫 본사 로그인 때 서버 해시로 옮기고 **클라이언트 사본에서 PIN 필드를 지운다**(자동 마이그레이션 1회, 실패 시 원본 유지).
- 검증: `_t21xx.py` + Playwright — 일반 매장 admin 토큰으로 본사 API 403, 본사 로그인 전 본사 대시보드 못 엶, 기본 `hqadmin`/`9999`로 로그인 불가.

### Phase 4 — `HallOrder HQ` 분리 (본사 총괄 전용 앱/서버)
- [ ] 본사 기능을 별도 주소(예: `hq.hallorder…` 또는 별도 Render 서비스)와 별도 화면으로 이동한다. 매장 앱(`index.html`)에서는 본사 탭을 제거한다(매장별 코드에는 본사 승인 로직·본사 계정이 남지 않게).
- [ ] 매장 앱은 서버가 확인한 `이용중/정지` 상태만 받아 잠근다. 결제 웹훅(`/api/billing/webhook` + `BILLING_WEBHOOK_SECRET`)은 그대로.
- [ ] 본사 앱은 본사 토큰만 쓰고, 매장 앱에서 본사 API를 호출하지 않는다.

### Phase 5 — APK `LocalHallServer` · 남은 운영 항목
- [ ] `LocalHallServer`(안드로이드 앱 내장 폰 서버)는 **v20.98 패치 미적용**이다. 소스가 `glpglp-star/HallOrder` 저장소에 없다(앱 프로젝트 쪽). 폰 서버 모드로 매장을 운영하지 말고 PC/클라우드 서버를 메인으로 둔다. LAN 밖으로 폰 서버 포트를 열지 않는다.
- [ ] 폰 앱 소스에 `auth.py`와 같은 검사(토큰·역할·서명 QR)를 넣고 APK 새 버전을 낸 뒤 실기기 덮어쓰기 설치 확인.
- [ ] `HallOrder-v7-debug.apk` 실기기 확인(이번 계획과 별개로 남아 있음).

---

## 4. 이번 단계에서 한 것 / 안 한 것

- **한 것**: 이 문서(`SECURITY_PATCH_PLAN.md`)와 `SPEC.md` · `CLAUDE.md` 추가. 라이브 GET 3개 읽기 확인. `index.html` grep으로 위치 기록.
- **안 한 것**: `index.html` · `app.py` · `auth.py` · `ho-auth-client.js` · `render.yaml` 수정 **0줄**. git commit/push **안 함**(`autoDeploy: true` 때문에 푸시 = 라이브 배포). `SETUP_KEY` 등 비밀값 생성·기록 **안 함**. `HS-1001` 데이터 접근·쓰기 **안 함**.

## 5. 다음 차례(사용자 확인 필요)

1. Phase 0-1: Render `Environment`에 사용자가 `SETUP_KEY` 직접 넣기 → `setupKeyRequired:true` 확인.
2. Phase 0-2: Neon 비밀번호 교체(여유 있을 때).
3. Phase 0-3: 🔐 → 테이블 QR 새로 인쇄.
4. "Phase 1 진행" 하면 `auth.py` 최소 보강 + 테스트 + 사용자 확인 후 푸시.
5. 본사 인증 서버 이전(Phase 2~4)은 별도 작업으로 일정을 잡는다.
