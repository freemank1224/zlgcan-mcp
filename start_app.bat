@echo off
rem CAN 多设备收发测试台 —— 双击启动（独立桌面窗口，关闭窗口即退出并释放设备）
set "PY=C:\Users\dyson\AppData\Local\Programs\Python\Python312\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" -I "%~dp0web_test.py" --port 8765 %*
