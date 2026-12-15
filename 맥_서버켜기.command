#!/bin/bash
# 홀주문 SaaS · 맥에서 PC 서버 켜기 (이 파일을 더블클릭)
#   처음 한 번만 파이썬 환경(.venv)과 패키지를 자동으로 설치합니다.
cd "$(dirname "$0")" || exit 1

echo "========================================"
echo "  홀주문 SaaS PC 서버를 켭니다"
echo "========================================"
echo

# ── 0) 파이썬 찾기 ───────────────────────────────
PY=""
for c in python3 /usr/local/bin/python3 /opt/homebrew/bin/python3 /usr/bin/python3; do
  if command -v "$c" >/dev/null 2>&1; then PY="$(command -v "$c")"; break; fi
done
if [ -z "$PY" ]; then
  echo "[오류] 파이썬3이 설치되어 있지 않습니다."
  echo
  echo "  1) https://www.python.org/downloads/macos/ 에서 파이썬을 내려받아 설치하세요."
  echo "  2) 설치가 끝나면 이 창을 닫고 맥_서버켜기.command 를 다시 더블클릭하세요."
  echo
  read -n 1 -s -r -p "아무 키나 누르면 창이 닫힙니다..."
  exit 1
fi

# ── 1) 파이썬 가상환경 .venv ─────────────────────
if [ ! -x ".venv/bin/python" ]; then
  echo "[1/3] 처음 실행이라 파이썬 환경을 만듭니다... 1~2분 걸립니다."
  "$PY" -m venv .venv
  if [ ! -x ".venv/bin/python" ]; then
    echo "[오류] 파이썬 환경(.venv)을 만들지 못했습니다. 위에 뜬 메시지를 확인하세요."
    read -n 1 -s -r -p "아무 키나 누르면 창이 닫힙니다..."
    exit 1
  fi
else
  echo "[1/3] 파이썬 환경 확인 완료"
fi

# ── 2) 필요한 패키지 (flask, gunicorn) ───────────
if ! ".venv/bin/python" -c "import flask" >/dev/null 2>&1 || [ ! -x ".venv/bin/pip" ]; then
  echo "[2/3] 필요한 패키지를 설치합니다... 1~2분 걸립니다."
  ".venv/bin/python" -m pip install --upgrade pip >/dev/null 2>&1
  if ! ".venv/bin/python" -m pip install -r requirements.txt; then
    echo "[오류] 패키지 설치에 실패했습니다. 인터넷 연결을 확인한 뒤 다시 실행하세요."
    read -n 1 -s -r -p "아무 키나 누르면 창이 닫힙니다..."
    exit 1
  fi
else
  echo "[2/3] 패키지 확인 완료"
fi

# ── 3) 이 맥의 와이파이(LAN) IP 자동 찾기 ────────
LANIP=$(".venv/bin/python" -c "import socket;s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.connect(('8.8.8.8',80));print(s.getsockname()[0])" 2>/dev/null)
if [ -z "$LANIP" ]; then
  LANIP=$("$PY" -c "import socket;print(socket.gethostbyname(socket.gethostname()))" 2>/dev/null)
fi
[ -z "$LANIP" ] && LANIP="127.0.0.1"

echo "[3/3] 준비 완료! 이제 브라우저가 저절로 열립니다."
echo
echo "========================================"
echo "  홀주문 SaaS PC 서버 실행 중!"
echo "  PC 화면: http://localhost:8000"
echo "  폰 APK ⚙ 입력 주소: http://$LANIP:8000"
echo "========================================"
echo
echo "  * 폰에서 안 열리면 시스템 설정 - 네트워크 - 방화벽에서 python 연결을 허용하세요."
echo "  * 이 창을 닫으면 서버가 꺼집니다. (데이터는 hall_order.db 에 남습니다)"
echo

# 브라우저는 서버가 뜰 때까지 3초 기다렸다가 연다
( sleep 3; open "http://localhost:8000" 2>/dev/null || true ) &

exec ".venv/bin/python" app.py
