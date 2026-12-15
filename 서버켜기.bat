@echo off
chcp 65001 >nul
setlocal
title 홀주문 SaaS · PC 서버
cd /d "%~dp0"

echo ========================================
echo   홀주문 SaaS PC 서버를 켭니다
echo ========================================
echo.

rem ── 0) 파이썬 찾기 ─────────────────────────────────
set "PYEXE="
python --version >nul 2>&1
if not errorlevel 1 set "PYEXE=python"
if not defined PYEXE (
  py -3 --version >nul 2>&1
  if not errorlevel 1 set "PYEXE=py -3"
)

set "ERR="
set "VENVNEW=0"
if not defined PYEXE set "ERR=PY"

rem ── 1) 파이썬 가상환경 .venv ───────────────────────
if not defined ERR if not exist ".venv\Scripts\python.exe" (
  echo [1/3] 처음 실행이라 파이썬 환경을 만듭니다... 1~2분 걸립니다.
  %PYEXE% -m venv .venv
  if errorlevel 1 set "ERR=VENV"
  set "VENVNEW=1"
)
if not defined ERR if "%VENVNEW%"=="0" echo [1/3] 파이썬 환경 확인 완료

rem ── 2) 필요한 패키지 (flask, waitress) ─────────────
if not defined ERR (
  ".venv\Scripts\python.exe" -c "import flask, waitress" >nul 2>&1
  if errorlevel 1 (
    echo [2/3] 필요한 패키지를 설치합니다... 1~2분 걸립니다.
    ".venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>&1
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 set "ERR=PIP"
  ) else (
    echo [2/3] 패키지 확인 완료
  )
)

rem ── 오류 안내 ──────────────────────────────────────
if "%ERR%"=="PY" (
  echo.
  echo [오류] 파이썬이 설치되어 있지 않습니다.
  echo.
  echo   1. https://www.python.org/downloads/windows/ 에서 파이썬을 내려받아 설치하세요.
  echo   2. 설치 첫 화면에서 "Add python.exe to PATH" 를 꼭 체크하세요.
  echo   3. 설치가 끝나면 이 창을 닫고 서버켜기.bat 을 다시 더블클릭하세요.
  echo.
  pause
  exit /b 1
)
if "%ERR%"=="VENV" (
  echo.
  echo [오류] 파이썬 환경 .venv 를 만들지 못했습니다. 위에 뜬 메시지를 확인하세요.
  echo        계속 안 되면 이 폴더의 .venv 폴더를 지우고 다시 더블클릭해 보세요.
  echo.
  pause
  exit /b 1
)
if "%ERR%"=="PIP" (
  echo.
  echo [오류] 패키지 설치에 실패했습니다. 인터넷 연결을 확인한 뒤 다시 실행하세요.
  echo.
  pause
  exit /b 1
)

rem ── 3) 이 PC 의 와이파이 IP 자동 찾기 ──────────────
rem   1) 바깥으로 한 번 연결해 보는 방식 - 실제 패킷은 나가지 않고 이 PC 의 IP 만 알아낸다
set "LANIP="
".venv\Scripts\python.exe" -c "import socket;s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.connect(('8.8.8.8',80));print(s.getsockname()[0])" > "%TEMP%\hall_lan_ip.txt" 2>nul
if exist "%TEMP%\hall_lan_ip.txt" set /p LANIP=<"%TEMP%\hall_lan_ip.txt"
rem   2) 컴퓨터 이름으로 찾기
if not defined LANIP ".venv\Scripts\python.exe" -c "import socket;print(socket.gethostbyname(socket.gethostname()))" > "%TEMP%\hall_lan_ip.txt" 2>nul
if not defined LANIP if exist "%TEMP%\hall_lan_ip.txt" set /p LANIP=<"%TEMP%\hall_lan_ip.txt"
rem   3) 이 PC 가 가진 주소 목록에서 127. 이 아닌 것 고르기
if not defined LANIP ".venv\Scripts\python.exe" -c "import socket;print(next((a[4][0] for a in socket.getaddrinfo(socket.gethostname(),None,socket.AF_INET) if not a[4][0].startswith('127.')),''))" > "%TEMP%\hall_lan_ip.txt" 2>nul
if not defined LANIP if exist "%TEMP%\hall_lan_ip.txt" set /p LANIP=<"%TEMP%\hall_lan_ip.txt"
del "%TEMP%\hall_lan_ip.txt" >nul 2>&1
if not defined LANIP set "LANIP=127.0.0.1"
set "IPHINT="
if "%LANIP%"=="127.0.0.1" set "IPHINT=  [IP 자동 확인 실패 - 명령 프롬프트에서 ipconfig 로 IPv4 주소를 보세요]"

echo [3/3] 준비 완료! 이제 브라우저가 저절로 열립니다.
echo.
echo ========================================
echo   홀주문 SaaS PC 서버 실행 중!
echo   PC 화면: http://localhost:8000
echo   폰 APK ⚙ 입력 주소: http://%LANIP%:8000
echo ========================================
if defined IPHINT echo %IPHINT%
echo   * 폰에서 안 열리면 Windows 방화벽에서 python 을 허용하세요.
echo     제어판 - Windows Defender 방화벽 - 앱 또는 기능 허용 - python.exe 체크
echo   * 이 창을 닫으면 서버가 꺼집니다. 데이터는 hall_order.db 에 남습니다.
echo.

rem 브라우저는 서버가 뜰 때까지 3초 기다렸다가 연다
start "" /b ".venv\Scripts\python.exe" -c "import time,webbrowser;time.sleep(3);webbrowser.open('http://localhost:8000')"
".venv\Scripts\python.exe" app.py

echo.
echo 서버가 멈췄습니다. 창을 닫으려면 아무 키나 누르세요.
pause >nul
exit /b 0
