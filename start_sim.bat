@echo off
rem CAN 测试台 —— 模拟模式（无硬件演示，独立桌面窗口）
set "PY=C:\Users\dyson\AppData\Local\Programs\Python\Python312\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" -I "%~dp0web_test.py" --port 8766 --sim
