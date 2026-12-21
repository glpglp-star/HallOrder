## ✨ v5 (2026-12-16) — PC 화면에서 폰 서버로 바로 붙기 · 줄임말 음성 · 메뉴 보존 · 직원 번호

- **`GET /api/lan-scan` 신설** — PC 에서 이 서버를 켠 채 화면 왼쪽 아래 **🔗 → 🔍 같은 와이파이 폰/PC 서버 자동 찾기**
  를 누르면, 이 PC 가 같은 공유기의 `/24`(254개 주소)를 48스레드로 훑어 `/api/health` 가 살아 있는
  서버(폰 서버·PC 서버)를 찾아 **1클릭 연결 버튼**으로 보여 줍니다(20초 캐시).
- **PC 크롬에서도 서버 주소 입력칸**이 그대로 나오고(`…/?tenant=HS-1001` 로 이동), 매장 아이디를 바꾸면
  주소에 `?tenant=` 를 붙여 다시 엽니다 — 예전에는 PC 가 계속 자기 저장소만 봐서 폰과 안 맞았습니다.
- **`/api/health` 에 `server:"python"` · `hostTenant` · `tenantExists` · `knownTenants` · `allowCreate`** 를 더해
  폰 앱 서버(`server:"android"`)와 같은 모양으로 답합니다.
- **모든 응답에 CORS 머리말**(`Access-Control-Allow-Origin: *`, OPTIONS·404 포함) — 브라우저가 직접 `fetch()` 해도 됩니다.
- 화면 쪽: **“3번에 물하나 비빔하나” → 물냉면·비빔냉면** 처럼 줄임말 음성 주문, **직원 오더 담당 핸드폰번호**
  (주방·카운터·계산완료에 `👤 직원` 표시), **업데이트/주소 변경에도 메뉴·설정 보존**(앱 판은 폰 안 백업,
  PC 판은 `tenants/` 의 DB 파일이 그대로 남습니다).

> **기존 자료를 그대로 쓰려면** 이 폴더의 `tenants/` 폴더(매장별 `hall_order_<매장>.db`)와
> `hall_order.db` 를 새 압축을 푼 폴더에 **그대로 복사**하세요. 메뉴·주문·정산이 그대로 살아납니다.

## 0. 가장 쉬운 실행법 — `서버켜기.bat` 더블클릭

1. 압축을 푼 폴더에서 **`서버켜기.bat`** 을 더블클릭하면 서버가 켜지고 브라우저가 저절로 열립니다. (맥은 **`맥_서버켜기.command`** 더블클릭)
2. 검은 창에 크게 뜨는 **`폰 APK ⚙ 입력 주소: http://192.168.x.x:8000`** 주소를 폰 앱 ⚙ 설정에 넣으면, 같은 와이파이의 폰에서 바로 주문 테스트가 됩니다.
   - **폰 앱이 v3(`HallOrder-v3-debug.apk`)면 주소를 넣지 않아도 됩니다** — 앱 위 ⚙ → **🔍 같은 와이파이 서버 자동 찾기** 를 누르면
     같은 와이파이에서 이 서버를 스스로 찾아 바로 붙습니다(2~3초, `/api/health` 로 확인).
3. 처음 한 번만 파이썬 환경(`.venv`)과 패키지를 자동으로 깔아서 1~2분 걸리고, 그다음부터는 몇 초 만에 켜집니다. 창을 닫으면 서버가 꺼집니다.

> `서버켜기.bat` 이 안 열리면: 파이썬이 없어서일 수 있습니다 → https://www.python.org/downloads/windows/ 에서 설치할 때 **"Add python.exe to PATH"** 를 체크하세요.
> 맥에서 `맥_서버켜기.command` 더블클릭이 막히면 **오른쪽 클릭 → 열기** 로 한 번 허용해 주세요.

# 홀주문 SaaS · 공개 웹서버 배포팩

매장 테이블 QR로 손님이 주문하면 **주방·카운터 화면에 실시간으로 들어오는** 홀주문 앱의
독립 실행 웹서버 묶음입니다. 피클 앱 없이, 그냥 웹서버 하나로 돌아갑니다.
데이터는 서버의 SQLite 파일(`hall_order.db`)에 저장되고, 여러 기기(손님 폰·주방 태블릿·카운터 PC)가
2.5초마다 같은 서버와 맞춰 보며 주문·주방 완료·정산을 공유합니다.

## 폴더 구성

| 파일 | 하는 일 |
| --- | --- |
| `app.py` | Flask + SQLite 서버. 화면(`/`)과 모든 `/api/...` 를 함께 서빙합니다. |
| `index.html` | 매장 화면 한 장(주문자·주방·카운터·관리자). 이 파일 하나에 모든 화면이 들어 있습니다. |
| `seed_data.py` | 처음 실행할 때 넣는 데모 데이터(지점 3곳 · 메뉴 16개). `app.py` 가 불러 씁니다. |
| `backups/` | 자동 백업이 만드는 DB 스냅샷(`hall-order-backup-YYYY-MM-DD-HHMMSS.json`)이 쌓이는 폴더입니다. 처음 실행하면 자동으로 생기고, 최근 7일치만 남습니다. |
| `서버켜기.bat` | **윈도우 원클릭 실행** — 더블클릭하면 .venv 생성 · 패키지 설치 · LAN IP 표시 · 브라우저 열기 · 서버 실행을 한 번에 합니다. |
| `맥_서버켜기.command` | **맥 원클릭 실행** — 위와 같은 일을 맥에서 합니다(더블클릭). |
| `requirements.txt` | 필요한 파이썬 패키지 (flask, gunicorn / 윈도우는 waitress) |
| `Procfile` | Railway·Render 가 그대로 읽는 실행 명령 (`gunicorn app:app`) |
| `render.yaml` | Render 1클릭(Blueprint) 배포 설정 — 서비스 이름 `hall-order-saas`, 무료 플랜, Python 런타임 |

## 1. 내 PC에서 바로 실행

> 가장 쉬운 방법은 위 **0번** — `서버켜기.bat`(윈도우) / `맥_서버켜기.command`(맥) 더블클릭입니다.
> 아래는 손으로 직접 켜는 방법입니다.

파이썬 3.10 이상이 필요합니다.

```bash
cd hall-order-saas-web
python -m pip install -r requirements.txt
python app.py
```

- 윈도우: `py -3 -m pip install -r requirements.txt` → `py -3 app.py`
- 실행되면 브라우저에서 **http://localhost:8000** 을 엽니다.
- 처음 열면 데모 데이터(이천본점·강남점·송도점, 대기 주문 3건, 정산 기록)가 자동으로 들어갑니다.
- 서버를 끄면 데이터는 `hall_order.db` 에 그대로 남습니다. 다시 켜면 이어서 씁니다.

포트를 바꾸려면:

```bash
PORT=9000 python app.py        # 윈도우(PowerShell): $env:PORT=9000; py -3 app.py
```

## 2. 같은 와이파이에서 폰으로 테스트 (매장 시뮬레이션)

> 폰 앱(v3 이상)으로 하는 경우: 서버켜기.bat 을 켜 두고, 앱 위 **⚙ → 🔍 같은 와이파이 서버 자동 찾기** 만 누르면 됩니다.
> 아래 1~2번(주소 확인·방화벽)은 브라우저로 접속하거나 자동으로 못 찾을 때 필요합니다.

1. 서버를 켠 PC 의 IP 주소를 확인합니다.
   - 윈도우: `ipconfig` → IPv4 주소 (예: `192.168.0.12`)
   - 맥/리눅스: `ip a` 또는 `ifconfig` → `192.168.x.x`
2. **방화벽에서 8000 포트를 허용**합니다.
   - 윈도우: "Windows Defender 방화벽" → 고급 설정 → 인바운드 규칙 → 새 규칙 → 포트 → TCP 8000 → 허용
   - 맥: 시스템 설정 → 네트워크 → 방화벽 → 옵션에서 python 허용
3. 폰 브라우저에서 아래 주소를 엽니다.
   - 매장 화면(4개 역할 탭): `http://192.168.0.12:8000/`
   - **손님 주문 화면**(테이블 3번): `http://192.168.0.12:8000/?branch=s1&table=3&guest=1`
4. 폰과 PC 를 나란히 두고 확인해 보세요.
   - 손님 폰에서 주문 → PC 주방 화면에 **새 주문 티켓 + 알림음**
   - 주방에서 "조리 완료" → 손님 폰 "내 주문"과 카운터 테이블 금액이 함께 바뀜
   - 카운터에서 정산 → 다른 기기의 계산완료 목록에 바로 표시

> `?branch=s1` 은 지점 ID 입니다(데모: `s1` 이천본점, `s2` 강남점, `s3` 송도점).
> `table=3` 은 테이블 번호, `guest=1` 은 역할 탭을 숨긴 손님 화면입니다.

### 테이블 QR 인쇄

관리자 → **테이블 QR** 에서 QR 카드를 SVG/인쇄로 뽑을 수 있습니다.
공개 웹서버(주소가 `http://` 또는 `https://`)로 열었을 때는 QR 안에
`http://<서버주소>/?branch=s1&table=3&tk=...&guest=1` 같은 **실제 접속 주소**가 들어가서,
손님이 폰 카메라로 찍으면 곧바로 그 테이블의 주문 화면이 열립니다.
(피클 앱 안에서 열었을 때는 예전처럼 `pickle://hall?...` 주소가 들어갑니다.)

## 3. 무료로 인터넷에 올리기 (Railway · Render)

집 PC 를 켜 두지 않아도 되게, 무료 플랜으로 배포하는 방법입니다. 두 곳 모두 이 폴더를 그대로 올리면 됩니다.

### 공통 — GitHub 에 올리기

```bash
cd hall-order-saas-web
git init
git add .
git commit -m "홀주문 SaaS 웹서버"
git branch -M main
git remote add origin https://github.com/<내계정>/hall-order-saas.git
git push -u origin main
```

`hall_order.db` 는 올리지 마세요(서버에서 새로 만들어집니다). `.gitignore` 에 넣으면 됩니다.

### Railway (가장 간단)

1. https://railway.app → GitHub 로그인 → **New Project → Deploy from GitHub repo** → 방금 올린 저장소 선택
2. Railway 가 `requirements.txt` 와 `Procfile` 을 자동으로 읽어 배포합니다(따로 설정할 것 없음).
3. **Settings → Networking → Generate Domain** 을 누르면 `https://xxxx.up.railway.app` 주소가 나옵니다.
4. 그 주소를 폰/PC 에서 열면 매장 화면이 뜹니다. 손님용은
   `https://xxxx.up.railway.app/?branch=s1&table=3&guest=1`
5. 데이터를 계속 보관하려면 **Volumes → New Volume**(마운트 경로 `/data`)을 만들고,
   환경변수 `DATA_DIR=/data` 를 추가하세요. (무료 체험 크레딧이 소진되면 서비스가 잠시 멈춥니다.)

### Render (무료 웹 서비스)

> 이 폴더에는 **`render.yaml`** 이 들어 있습니다. Render 에서 **New + → Blueprint** 로 이 저장소를 고르면
> 서비스 이름(`hall-order-saas`)·런타임(Python)·빌드/실행 명령·무료 플랜이 자동으로 채워지므로,
> 아래 수동 설정 대신 **Create** 만 누르면 됩니다. (수동으로 만들 때는 아래 1~3 을 그대로 따르세요.)

1. https://render.com → GitHub 로그인 → **New + → Web Service** → 저장소 선택
2. 설정
   - Environment: `Python`
   - Build Command: `pip install -r requirements.txt`
   - Start Command: `gunicorn app:app --bind 0.0.0.0:$PORT --workers 2 --threads 4`
   - Instance Type: `Free`
3. **Create Web Service** → 몇 분 뒤 `https://내이름.onrender.com` 주소가 나옵니다.
4. 무료 인스턴스는 15분간 접속이 없으면 잠들고, 다시 열 때 30초쯤 걸립니다.
5. **데이터 보존**: Render 무료 플랜은 파일 시스템이 임시라서 재배포하면 `hall_order.db` 가 사라집니다.
   오래 쓰려면 **Disks → Add Disk** (마운트 경로 `/data`, 유료) 후 환경변수 `DATA_DIR=/data` 를 넣으세요.
6. **v20.77 · 무료 외부 DB(Neon PostgreSQL)로 데이터를 영구 보존** — Render 대시보드 → Environment 에
   `DATABASE_URL` 하나만 넣으면 DB가 Render 밖(Neon)에 저장되어 슬립·재배포에도 남습니다.
   1. https://neon.com → GitHub 로그인 → **New Project** → 만든 뒤 **Connect** 에서 **Connection string**(`postgresql://…?sslmode=require`)을 복사
   2. Render 대시보드 → 서비스 → **Environment** → **Add Environment Variable** → Key `DATABASE_URL` · Value 에 복사한 주소 → **Save**
   3. Render 가 자동으로 다시 배포된 뒤 `https://<주소>/api/health` 의 `dbType` 이 `postgresql` 이면 연결 완료
   (넣지 않으면 지금처럼 `hall_order.db` SQLite 를 씁니다. `postgres://…` 형식으로 줘도 자동으로 `postgresql://…` 로 바꿔 씁니다.)

### 배포 후 확인

- `https://<주소>/api/health` → `{"ok": true, "rev": ..., "entities": ..., "dbType": "sqlite"|"postgresql"}` 가 나오면 정상 (주소·비밀번호는 표시하지 않음)
- `https://<주소>/api/load` → 지점·메뉴·주문 JSON
- 매장 화면에서 주문을 하나 넣고, 폰에서 같은 주소를 열어 새로고침 없이 들어오는지 확인

## 4. DB 백업 · 1클릭 복구 · 매일 자동 백업

관리자 화면 위쪽의 **☁️ 구글 드라이브 백업** 탭에서 전부 처리합니다.

1. **매일 자동 백업** — 스위치를 켜고 시각(03:00 / 04:00 / 05:00 또는 직접 입력)을 고릅니다. 정해진 시각이 지난 뒤 첫 요청이 오면 하루 한 번 DB 스냅샷을 `backups/` 에 만듭니다(최근 7일치 보관).
2. **지금 DB 백업 다운로드** — 지점·메뉴·주문·정산·사진까지 `hall-order-backup-YYYY-MM-DD.json` 한 파일로 내려받습니다.
3. **새 기기에서 1클릭 복구** — 새 핸드폰에서 관리자로 들어와 그 파일을 고르고 **복구 실행**을 누르면 지금 DB가 통째로 그 상태로 돌아갑니다.
4. **최근 백업 이력** — 언제 · 몇 건 · 몇 KB 로 만들어졌는지 7건까지 보여 줍니다.
5. **피클과 연결** — 탭 안의 버튼을 누르면 피클이 Google Drive 자동 업로드까지 대신 설정합니다(계정 확인은 사용자 몫). 연결 전에도 서버 `backups/` 에 매일 쌓입니다.

손으로도 됩니다:

```bash
curl -OJ https://<주소>/api/backup          # 백업 파일 받기
curl -X POST https://<주소>/api/restore -H 'Content-Type: application/json' \
  -d @hall-order-backup-2026-12-15.json   # 그 파일로 복구
```

## 5. 본사(슈퍼 어드민) 승인 · 구독 관리 · 입금 자동 승인

관리자 화면 위쪽의 **🏢 본사 승인·구독** 탭에서 가맹점(지점)을 승인하고 이용 기간을 관리합니다.

- **KPI** — 전체 매장 · 이용 중 · 승인 대기 · 정지/만료 · 예상 월 구독매출(이용 중 매장 이용료 합).
- **가입 신청** — 가게명 · 점주 · 입금자명 · 테이블 수를 넣고 **승인 대기 매장 생성**을 누르면 `pending` 상태로 매장코드(`HS-0000`)가 발급됩니다.
  그 매장으로 주문자·주방·카운터 화면을 열면 **🔒 잠금 오버레이**가 떠 주문이 막히고, 매장코드·입금 안내·새로고침 버튼만 보입니다.
- **가맹점 리스트** — 매장별 매장코드 · 상태 배지(이용중/승인대기/정지) · 만료일 · 테이블 한도와 `✅ 승인(+30일)` / `⏸️ 정지` / `🔑 코드복사` / `👀 주문 화면` 버튼.
- **⚡ 입금·결제 자동 승인 웹훅** — 입금자명(또는 매장코드) + 입금액을 넣고 **입금 웹훅 전송**을 누르면 실제 `POST /api/billing/webhook` 이 호출되어 대기/만료 매장이 즉시 승인됩니다(만료일 +30일, 최근 입금 시각 기록).
- **최근 결제/승인 로그** — 가입·승인·정지·입금 승인·금액 부족·미매칭이 시간순으로 쌓입니다.
- **본사 PIN** — 기본은 매장 관리자 PIN `0000`으로 열려 있어 바로 체험할 수 있고, `🔐 본사 PIN(9999)으로 잠그기`로 본사 전용 잠금을 걸 수 있습니다(해제 PIN `9999`).

### 상용 PG · 무통장 입금 자동화 연동

PG 콘솔(토스페이먼츠·포트원)의 **웹훅 URL** 에 `https://<주소>/api/billing/webhook` 을 넣습니다.
서버 환경변수 `BILLING_WEBHOOK_SECRET` 을 정해 두면 헤더 `X-Webhook-Secret` 이 그 값과 같아야만 처리합니다(값이 없으면 테스트용으로 열림).

```bash
# 토스페이먼츠/포트원 웹훅(또는 은행 입금 문자 자동화)이 보내는 형태
curl -X POST https://<주소>/api/billing/webhook \
  -H 'Content-Type: application/json' -H 'X-Webhook-Secret: <시크릿>' \
  -d '{"storeCode":"HS-4821","amount":33000,"depositName":"홍길동","eventId":"tx_20261215_0001"}'
# → {"ok":true,"matched":true,"approved":true,"expiresAt":"2027-01-14",...}
```

- `storeCode` 가 있으면 그 코드로, 없으면 `depositName`(입금자명, 띄어쓰기 무시)으로 **대기 → 만료 → 정지 → 이용중** 순서로 매장을 찾습니다.
- 입금액이 그 매장의 월 이용료보다 적으면 승인하지 않고 `underpaid` 로그만 남깁니다.
- 같은 `eventId` 가 다시 오면 만료일을 또 늘리지 않고 `duplicate` 로 답합니다(결제 중복 방지).

## 6. 환경변수

| 이름 | 기본값 | 설명 |
| --- | --- | --- |
| `PORT` | `8000` | 웹서버 포트 (Railway·Render 는 자동으로 넣어 줍니다) |
| `HOST` | `0.0.0.0` | 바인딩 주소 |
| `DATA_DIR` | 이 폴더 | `hall_order.db` 를 둘 폴더 (영구 볼륨을 쓸 때 지정) |
| `BACKUP_DIR` | `DATA_DIR/backups` | 자동·수동 백업 스냅샷을 둘 폴더 |
| `BILLING_WEBHOOK_SECRET` | (없음) | 정하면 `POST /api/billing/webhook` 이 `X-Webhook-Secret` 헤더를 검사합니다 |
| `DATABASE_URL` | (없음) | v20.77 · 외부 PostgreSQL 주소(Neon·Supabase). 넣으면 SQLite 대신 그 DB 에 저장합니다 (`postgres://` → `postgresql://` 자동) |
| `PC_DB_PULL_FROM` · `PC_DB_TENANT` | (없음) | v20.78 · `run_pc_db_server` 가 자동으로 넣습니다. 있으면 서버가 뜨자마자 그 주소(클라우드)에서 그 매장 자료를 가져와 이 PC DB 에 고정하고 PC DB 서버로 켭니다 |

> Railway·Render 의 무료 플랜은 재배포하면 파일이 사라질 수 있습니다. `DATA_DIR=/data`(볼륨)를 잡아 두면 DB와 `backups/` 가 함께 보관되고, 그와 별개로 관리자 탭에서 백업 파일을 내려받아 두면 클라우드 없이도 새 기기에서 되살릴 수 있습니다.

## 7. API (다른 프로그램에서도 쓸 수 있는 주소)

| 메서드 · 경로 | 하는 일 |
| --- | --- |
| `GET /` | 매장 화면(index.html) |
| `GET /api/load` | 전체 상태(지점·메뉴·주문·카운터항목·정산·주문번호) + `rev`. **호출할 때마다 같은 답** |
| `GET /api/sync?since=<rev>` | `rev` 이후 바뀐 것만 + 삭제 목록(`deleted`) — 화면이 2.5초마다 부름 |
| `GET /api/health` | 상태 점검 |
| `POST /api/order` | 주문 생성/저장 (주문번호 자동, 중복 번호 자동 회피) |
| `POST /api/order/update` · `/api/order/confirm` · `/api/order/delete` | 주문 수정 · 주방 확인 · 삭제 |
| `POST /api/extra` · `/api/extra/update` · `/api/extra/delete` | 카운터 추가 항목 |
| `POST /api/settle` · `/api/settle/update` · `/api/settle/cancel` | 정산(매출) 기록 |
| `POST /api/merge` · `/api/unmerge` | 테이블 합석 · 되돌리기 |
| `POST /api/split` | 나눠 계산(부분 정산 / 다른 테이블로 분리) |
| `POST /api/menu` · `/api/menu/delete` | 메뉴 |
| `POST /api/store` · `/api/store/delete` | 지점 설정 |
| `POST /api/push` | 여러 변경을 **한 트랜잭션**으로 저장(화면이 쓰는 주 경로) |
| `POST /api/blob` · `GET /api/blob/<key>` | 메뉴 사진·대표 사진(큰 이미지는 1장씩 업로드) |
| `POST /api/reset` | 전체 초기화 후 데모 데이터로 복구 (`{"seed": false}` 면 빈 상태) |
| `GET /api/backup` | DB 전체 스냅샷을 `hall-order-backup-YYYY-MM-DD.json` 으로 내려줌(+ `backups/` 에도 저장) |
| `POST /api/restore` | 백업 JSON(또는 `{"backup": {...}}`, `file` 업로드)으로 DB 통째로 복구 · `rev` +1 |
| `GET /api/backup/schedule` | 자동 백업 설정 · 마지막 백업 · 최근 이력 · 대상 클라우드 안내 |
| `POST /api/backup/schedule` | `{"on":true,"time":"04:00","target":"drive"}` 저장, `run_now:true` 면 즉시 한 부 |
| `POST /api/tenant/register` | 가맹점 가입 신청 → 승인 대기(`pending`) 매장 + 고유 매장코드 발급 |
| `POST /api/tenant/status` | 본사가 매장 상태를 `approved`(만료일 +30일/지정일) · `suspended` · `pending` 으로 변경 |
| `POST /api/billing/webhook` | PG·무통장 입금 알림 → 매장코드/입금자명으로 찾아 **자동 승인 · 만료일 +30일 · 입금 기록** |
| `GET /api/billing/events` | 최근 결제/승인 로그 + 본사 KPI(전체·이용중·대기·정지·월 구독매출) |
| `GET /api/pc-server/status` | v20.78 · 이 서버·이 매장이 **PC DB 서버**인지 · 접속 주소(LAN) · 연결 기기 · 가져오기/올리기 기록 |
| `POST /api/pc-server/activate` | `{"on":true}` 이 매장을 PC DB 서버로 켜기/끄기 |
| `POST /api/pc-server/pull` | `{"source":"https://…","confirm":true}` 클라우드의 이 매장 자료를 이 PC DB 로 (덮어쓰면 **409 + `needConfirm`**) |
| `POST /api/pc-server/push` | `{"target":"https://…","confirm":true}` 이 PC DB 자료를 클라우드에 올려 백업 (같은 2단계 확인) |
| `GET /api/pc-server/script?os=win\|mac` | PC 서버 실행 파일 `run_pc_db_server.bat` · `.command` (매장 아이디·클라우드 주소가 들어 있음) |
| `GET /api/pc-server/files/<app.py\|index.html\|seed_data.py\|requirements.txt>` | 빈 폴더에서 서버를 켤 때 필요한 파일만 |

예시:

```bash
curl -X POST https://<주소>/api/order -H 'Content-Type: application/json' \
  -d '{"storeId":"s1","table":3,"items":[{"mid":"m1","name":"김치찌개","price":9000,"qty":2}]}'
```

## 8. 운영 메모

- **가맹점 라이선스**: 지점(store) 하나에 `license`(상태·요금제·테이블 한도·월 이용료·만료일·점주·입금자명·매장코드)가 붙습니다. 상태가 `approved` 가 아니거나 만료일이 지나면 그 매장 화면이 잠깁니다.
- **잠금은 화면 게이트입니다**: 승인 전·정지·만료 매장의 주문자·주방·카운터 화면에 🔒 오버레이를 띄워 주문을 막지만, 이 서버의 API 자체에는 인증이 없습니다(데모 수준). 인터넷에 공개해 실제로 운영할 때는 앞단에 인증(프록시 토큰·IP 제한)을 두고, `BILLING_WEBHOOK_SECRET` 과 관리자 PIN 을 꼭 바꿔 두세요.
- **백업**: 관리자 → **☁️ 구글 드라이브 백업** 에서 파일로 내려받거나, 서버의 `backups/` 폴더와 `hall_order.db` 를 통째로 복사해 두면 됩니다. 백업 파일에는 가맹점 결제/승인 이력도 함께 들어갑니다.
- **초기화**: `POST /api/reset` (데모 데이터로 복구). 빈 매장으로 시작하려면 `{"seed": false}`.
- **사진 크기**: 메뉴 사진은 기기에서 600px·품질 0.6으로 줄여 올립니다(서버 요청 192KB 제한 회피).
- **개인정보**: 이 서버는 외부 계정이나 사용자 파일을 읽지 않습니다. DB 안의 주문 정보만 다룹니다.
  매장 밖에 공개할 때는 주소를 아는 사람이 매장 화면(관리자 탭)까지 열 수 있으니,
  운영할 때는 관리자 탭의 PIN(기본 `0000`)을 꼭 바꿔 두세요.

## 9. 🖥️ 내 PC 를 매장 DB 서버로 (v20.78)

클라우드(Render·Neon) 없이 **내 PC 가 그 매장(매장 아이디)의 메인 DB 서버**가 되는 모드입니다.
화면 오른쪽 위 **🖥️ 배지** 또는 **최종관리자 → 🔗 연결·서버 설정 → 🖥️ 서버용 (내 PC를 DB 서버로)** 로 엽니다.

**① 이미 내 PC 서버에서 열었을 때** (`http://localhost:8000` · `http://192.168.x.x:8000`)
- **☁️ → 💻 클라우드에서 가져와 이 PC 를 DB 서버로 켜기** 한 번이면, 클라우드에 있는 그 매장의
  메뉴·테이블·주문·정산·선결제·외상·설정이 이 PC DB(`tenants/hall_order_<매장>.db`)로 **고정 저장**되고
  이 PC 가 매장 DB 서버로 켜집니다.
- 바로 아래에 **같은 와이파이 기기가 찍을 접속 주소 QR**(`http://192.168.x.x:8000/?tenant=HS-1001`)이 나오고,
  **연결된 기기** 목록(이름·마지막 접속)이 함께 보입니다.
- 켜 두면 상단에 **`🖥️ PC DB 서버 가동 중 (ID: HS-1001)`** 배지가 계속 떠 있습니다(눌러서 관리).

**② 아직 클라우드에서 열었을 때**
- **⬇️ 이 매장 자료 백업 파일(.json) 내려받기** — 지금 화면의 자료 전부를 한 파일로.
- **🖥️ Windows · run_pc_db_server.bat** (Mac 은 `.command`) — 받은 파일을 **빈 폴더**에 넣고 더블클릭하면
  파이썬 환경과 서버 파일(`app.py`·`index.html`·`seed_data.py`·`requirements.txt`)을 스스로 준비한 뒤,
  이 매장 자료를 **자동으로 가져와** `http://localhost:8787` 에서 DB 서버를 켭니다.
- **💻 127.0.0.1:8787 로 지금 전환** — 이미 켜 둔 내 PC 서버가 있으면 그 서버로 자료를 보내고 화면을 그쪽으로 옮깁니다.

**안전장치 — 양방향 백업**
- PC DB 서버로 쓰는 동안에도 **⬆️ 클라우드에 지금 백업 올리기** / **⬇️ 클라우드에서 가져오기** 를 1탭으로 할 수 있습니다.
- 상대 편에 **진짜 자료가 있으면** 덮어쓰기 전에 `409 + needConfirm` 으로 되돌려 주고, 화면이
  *이 PC 자료 주문 13건 ↔ 클라우드 자료 주문 12건* 처럼 **무엇이 몇 건 바뀌는지 보여 준 뒤 한 번 더** 누르게 합니다.
  (손대지 않은 데모 시드뿐인 새 DB 는 첫 가져오기에 묻지 않습니다.)
- 가져오기·올리기는 `GET /api/pc-server/status` 의 `log` 에 시각·건수·상대 주소로 남습니다.

> ⚠️ PC DB 서버 모드에서는 **그 PC 가 꺼지면 기기도 붙지 않습니다.** PC 는 잠자기 해제·방화벽(python 허용)을 확인해 두고,
> 클라우드 사본은 **⬆️ 클라우드에 지금 백업 올리기** 로 주기적으로 남겨 두세요.

## 10. 🎨 손님(고객) 메뉴 화면 — 메가오더 스타일 + 흑돼지 돼지사랑 테마 (v20.79)
손님 QR 화면(`?guest=1`)만 새 디자인으로 바뀝니다. 직원 서빙·주방·카운터·관리자 화면은 그대로입니다.

- **상단 머리글** — 기본 테마는 흰 헤더(테이블 알약 · 가게 이름 · 🔍 검색). 가게 이름에 **돼지사랑**이 있으면
  **흑돼지 돼지사랑 테마가 자동**으로 켜지고, 하늘·분홍 구름 + 빨간 간판 + 돼지 마스코트 배너(가게 메뉴판 그림에서
  작은 webp 로 잘라 `index.html` 안에 내장 — 외부 주소·인터넷 없이 동작)가 머리글이 됩니다.
- **밑줄 카테고리 탭** — `추천`(가로 캐러셀) · `전체` · 가게 카테고리. 활성 탭은 굵은 밑줄(기본 검정 / 흑돼지 벽돌빨강 `#b83a2d`).
- **알약 서브필터** — `전체` · `인기` · `신메뉴` · `품절 제외`. 메뉴 데이터에서 **자동으로** BEST(대표·많이 주문)/NEW(새 메뉴)를 고릅니다.
- **목록 카드** — 흰 카드 + 옅은 테두리, 왼쪽 이름·`국내산` 태그·가격(흑돼지 테마는 벽돌빨강)·`육수 추가 1,000원` 같은 안내,
  오른쪽 사진(NEW/BEST 노란 배지 · 품절 어두운 덮개)과 동그란 `+` 빠른 담기.
- **옵션 선택(상세)** — 카드를 누르면 전체 화면으로 열립니다. 큰 사진, 배지·제목·설명, 접이식 `상품 상세 정보`,
  옵션 줄(선택하면 연한 노랑 강조), `함께 추천하는 메뉴` 가로 캐러셀, 하단 고정 `수량 −/+ · 합계 · 장바구니 담기 · 주문하기`.
  옵션 정보를 따로 넣지 않아도 매운 메뉴엔 **맵기 선택(기본 보통)**, 모든 음식엔 **요청 사항 체크박스**가 자동으로 붙습니다.
- **하단 플로팅 바** — 어두운 바(위에 `원산지: 돼지고기: 국내산 · 쌀: 국내산 · 배추김치: 국내산` 알약).
  왼쪽 `📍 테이블 N >`(내 주문 내역), 오른쪽 노란 가방 + `장바구니 N개`.
- **테마 바꾸기** — 최종관리자 → 🏪 가게 정보·간판 → **🎨 고객 메뉴 테마: 기본(화이트) / 흑돼지 돼지사랑**
  (비워 두면 가게 이름에 돼지사랑이 있을 때 자동 흑돼지). 그 아래 **🏷️ 원산지 표시** 입력칸도 있습니다.

## 11. 🛡️ 백업·복구 안전장치 — 빈 DB 덮어쓰기 방지 · lastGood · 복구 전 안전 스냅샷 (v20.80)

Render 무료 서버가 재시작·배포로 비어도, **항상 백업해 두는 기기(메인 기기)의 정상 저장본이 빈 DB·씨앗 데이터로 덮이지 않게** 보강했습니다.
관리자 → **☁️ 구글 드라이브 백업** 탭 맨 위에 보호 상태(`🛡️ 빈 DB 덮어쓰기 방지 ON · 직전 정상 백업(lastGood) 시각·건수`)가 한눈에 보입니다.

- **자동 백업 보호** — 자동 저장(`auto`·`boot` 사유)은 직전 정상 백업과 견줘 **주문·정산이 0건**이거나(서버 초기화 뒤 씨앗만 남은 상태)
  **주문/정산/메뉴가 절반 미만으로 급감**했거나 **지점·메뉴가 비었으면** 기존 정상 저장본·`lastGood`·서버 이력을 덮어쓰지 않고 **건너뜁니다**.
  건너뛴 이유는 백업 탭의 노란 경고(기기 자동 백업/서버 자동 백업 건너뜀)로 남고, 자료가 돌아오면 다음 자동 백업부터 다시 정상 진행됩니다.
- **수동 저장·다운로드** — 사용자가 누를 때는 그대로 동작합니다. 다만 덮어쓰기 전에 직전 정상 백업을 **`lastGood` 별도 슬롯**(기기 `hos.deviceBackupGood.<매장>` · 서버 `backups/last-good.json`)에 보존하고,
  화면에 "수동 저장을 누르면 지금 화면으로 덮어씁니다" 경고를 띄웁니다.
  기기 카드의 **↩️ 직전 정상(lastGood)으로 복구** 로 언제든 직전 정상으로 되돌릴 수 있습니다.
- **복구 확인 화면** — 현재 DB와 복구할 백업의 **지점·메뉴·주문·정산 건수를 나란히 비교**(`지금 10 → 백업 0` 꼴)해 보여 주고,
  지금보다 적은 백업이면 경고를 붙입니다.
- **복구 전 안전 스냅샷** — `복구 실행` 직전에 현재 DB 상태를 **`reason: 'restore'`** 스냅샷으로 자동 저장합니다
  (서버는 `backups/` 파일 + 이력, 기기는 `hos.backup.prerestore.<매장>`). 복구가 실패해도 현재 데이터는 그대로입니다.
- **스키마 검증** — 깨진 JSON · `data` 객체 없음 · 필수 컬렉션(6종) 누락 · 목록이 아닌 데이터 · 더 새 버전은 **DB를 건드리지 않고 400 오류 메시지**로 거부합니다.
- 서버 API: `GET /api/backup/schedule` 응답에 `last_good` · `guard` · `protect` 추가, `POST /api/restore` 응답에 `X-Pre-Restore` 헤더(복구 전 안전 스냅샷 파일명) 추가.
