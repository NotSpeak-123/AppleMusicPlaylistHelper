@echo off
cd /d "%~dp0"
python -c "import playwright" >nul 2>&1
if errorlevel 1 python -m pip install --user -r requirements.txt
if errorlevel 1 (
  echo 依赖安装失败，请检查 Python 和网络连接。
  pause
  exit /b 1
)
python app.py
if errorlevel 1 pause
