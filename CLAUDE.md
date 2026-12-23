# CLAUDE.md — HallOrder 작업 규칙 (AI 에이전트용)

이 저장소에서 코드를 만지기 전에 **반드시 이 순서로 읽는다**:

1. **`SPEC.md`** — 서비스 목적·테넌트 규칙·요금/영업시간/권한/설정/스크롤 규칙·**절대 건드리지 말 것**·검증 체크리스트.
2. **`README.md` 해당 §** — 마지막 버전(§35, v21.04)부터 거꾸로 관련 버전을 읽는다. 각 §에 변경 이유·검증·건드리지 않은 파일이 적혀 있다.
3. **`auth.py`** — 서버 권한(`POLICY`·`_guard`·`_check_push`)을 바꾸거나 `/api/*`를 추가할 때만. 기본값은 `ADMIN` 전용이다.
4. **`ho-auth-client.js`** — 로그인·토큰·🔐 패널 쪽을 만질 때만 (`index.html` `<head>` 맨 앞에서 로드).
5. **`memory/topics/hall-order-saas/TOPIC.md` + `docs/feature-map.md`** — 기능 지도와 최근 상태.

## 프로젝트 한눈에

- **단일 파일 대형 앱**: `index.html` **22,967줄(약 1.66MB)** · `app.py` **4,302줄** · `auth.py` 1,119줄 · `ho-auth-client.js` 314줄.
- 화면 역할: `orderer`(홀/서빙) · `kitchen` · `counter` · `admin` · `guest`(QR).
- 실행: Flask + Gunicorn(`Procfile`) · DB는 `DATABASE_URL`이 있으면 Neon PostgreSQL(`dbType: postgresql`), 없으면 SQLite.
- 매장(테넌트): URL `?tenant=HS-1001`, PostgreSQL 스키마 `ho_t_HS-1001`.
- 라이브: https://hallorder.onrender.com/?tenant=HS-1001 · 저장소 `glpglp-star/HallOrder` (`main`).

## 수정 원칙 — 최소 diff

- **요청된 것만 바꾼다.** 22,967줄/4,302줄짜리 파일에서 "겸사겸사 정리"는 금지다. 리팩토링·파일 분리는 별도 계획과 사용자 확인 뒤에만.
- 한 기능은 **한 곳**에만 구현한다. 중복 버튼·중복 설정·중복 상수 금지. 이미 있는 함수/상수를 찾아 재사용한다(`grep -n` 먼저).
- **기존 기록·설정·메뉴·API 키를 지우지 않는다.** `localStorage.clear()` 금지, 기존 저장값(예: 매장 `tables`)은 보존하고 신규/미설정만 새 기본값을 쓴다.
- **사람마다 다른 설정**(화면 크기 `hos.screenSize` · 버튼 크기 `hos.uiBtnScale` · 주방 볼륨 `hos.kitchenVol` · 서빙 메뉴판 `hos.smenu.v1.*` · 직원 이름)은 **기기/직원별 `localStorage`**에 둔다. 공용 설정만 서버(`bkAppSettingsPush` → 공용 `menuVoice`·`tableVoiceSuffix`만 `bkApplyServerAppSettings`가 적용)로 올린다.
- **스크롤 고정**: 배경 다시 그리기 전후 `scrollSnapshot()` → `scrollRestore()`(또는 `scrollRestoreSoon`)를 지키고, `setHTML()` DOM 재사용을 깨지 않는다. 토글·접기에서 스크롤 위치가 튀면 버그다.
- **v20.98 보안 가드를 우회하지 않는다**: `tenantIdOf()` · `pageTenant()` · `svrAdoptBlank()` · `auth.py` · `ho-auth-client.js`의 토큰 첨부. `GET /api/health`는 **공개 유지**.
- **비밀값을 지어내지 않는다**: `SETUP_KEY`, `AUTH_SECRET`, `HQ_SECRET`, `BILLING_WEBHOOK_SECRET`, `DATABASE_URL` 등은 Render/Neon에서 사용자가 직접 넣거나 Render 가 `generateValue` 로 만든다. 코드·문서·커밋에 적지 않는다.
- 버전을 올리면: `index.html` 22828행 `appVer = 'v21.xx'` → `README.md` 끝에 `## 35. …` 절 추가 → 테스트 갱신.

## push 하기 전 — `autoDeploy: true` 주의

`render.yaml`에 **`autoDeploy: true`**가 들어 있다. 그래서:

- `git push origin main` 하는 순간 Render가 **자동으로 라이브 배포**한다(무료 플랜이라 빌드·재시작 중 몇 십 초 끊길 수 있음). **사용자 확인 없이 push하지 않는다.**
- **문서만 추가하는 커밋도 푸시하면 라이브가 재배포된다.** 문서 작성만 하는 작업은 커밋·푸시하지 말고 작업 트리에 둔다.
- 푸시 전 확인: `git -C work/HallOrder status` · `git diff --stat` · 사본(`/workspace/restaurant-order-saas/`) 동기화 · 테스트 통과.
- `render.yaml`의 `envVars`를 바꾸면 대시보드의 실제 값(`SETUP_KEY` etc.)과 어긋날 수 있다 → `sync: false` 항목은 파일에 값을 적지 않는다.
- 푸시 뒤 라이브 확인은 읽기(GET)만: `/api/health`(`ok` · `dbType`), `/api/auth/status?tenant=HS-1001`(`setup` · `setupKeyRequired`). 응답의 `version`은 없으므로 버전은 `index.html` `appVer`로 본다.
- 이미 푸시했는데 라이브가 구버전이면 Render 대시보드 → Manual Deploy.

## 테스트 · 검증

- 로컬 런타임 사본: `/workspace/restaurant-order-saas/` — 6개 파일(`index.html`·`app.py`·`auth.py`·`ho-auth-client.js`·`seed_data.py`·`render.yaml`)이 `work/HallOrder/`와 바이트 동일해야 한다(테스트가 먼저 검사).
- 테스트: `python3 restaurant-order-saas-tests/_t21xx.py` (최신 `_t2104.py` · v21.04 보안 Phase 1) — 정적 구조 + QuickJS + 실서버 403 + Playwright 390×844.
- 인증 회귀: `python3 /workspace/.cache/ho_sec_pack/pack/test_auth.py` (70/70).
- 스크린샷: `/workspace/hall-order-v21xx-preview/`.
- **라이브에는 쓰기 요청 금지** — 테스트는 로컬 서버에서만. 라이브는 GET 읽기 점검만.

## 하지 않을 것 (요약)

- `HS-1001` 데이터·라이브 서버에 시험용 쓰기/reset/restore.
- 무단 push(= 자동 배포) · `rm -rf`.
- `app.py`·`index.html` 대규모 리팩토링 · 중복 버튼/설정 추가.
- `GET /api/health` 인증 걸기 · `POLICY`에 `PUBLIC`/`ANY` 확대.
- `SETUP_KEY`·`HQ_SECRET`·DB 비밀번호 등 비밀값 생성·하드코딩 · `SETUP_KEY` 비어 있을 때 setup 열기(503 유지).
- `LocalHallServer`(APK 내장 폰 서버)가 보호된다고 가정하기 — 아직 v20.98 패치 미적용.
