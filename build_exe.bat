@echo off
rem 一键打包独立 exe（文件夹版发行包）：dist\CANTestBench\CANTestBench.exe
rem 首次打包前：pip install pywebview pyinstaller
set "PY=C:\Users\dyson\AppData\Local\Programs\Python\Python312\python.exe"
if not exist "%PY%" set "PY=python"

cd /d "%~dp0"
"%PY%" -m PyInstaller --noconfirm --clean --onedir --windowed ^
  --name CANTestBench ^
  --add-data "%~dp0sdk;sdk" ^
  --collect-all webview ^
  --hidden-import webview.platforms.edgechromium ^
  --hidden-import webview.platforms.winforms ^
  --hidden-import clr_loader ^
  "%~dp0web_test.py"

echo.
echo 打包完成：dist\CANTestBench\CANTestBench.exe
echo （整个 CANTestBench 文件夹即独立发行包，可拷贝到其他 x64 Windows 机器运行；
rem   目标机器仍需安装 ZLG/兼容驱动，或使用 --sim 模式）
pause
