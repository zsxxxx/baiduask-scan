@echo off
chcp 65001 >nul 2>&1
cd /d "%~dp0"
title 百家号咨询抢单 - 双账号一键运行

echo ============================================
echo   百家号 咨询抢单  自动刷新 + 自动抢题
echo   双账号版：Chrome(我爱雪小宝) / Firefox(我叫小宝嘟嘟)
echo ============================================
echo.

rem 优先使用独立虚拟环境 E:\python-env，不存在则回退到系统 Python
set "PY=E:\python-env\Scripts\python.exe"
if not exist "%PY%" goto SYSPY
echo 使用独立环境: %PY%
goto DEPS

:SYSPY
set "PY=python"
python --version >nul 2>&1
if errorlevel 1 goto TRYPY
goto DEPS

:TRYPY
py -3 --version >nul 2>&1
if errorlevel 1 goto NOPY
set "PY=py -3"
goto DEPS

:NOPY
echo [错误] 未找到 Python。请先安装 Python 3.8 以上版本，安装时勾选 "Add Python to PATH"。
echo.
pause
exit /b 1

:DEPS
%PY% -c "import playwright,cv2,PIL,numpy" >nul 2>&1
if errorlevel 1 goto INSTALL
goto CHECKFF

:INSTALL
echo 首次运行，正在安装依赖 playwright / opencv / pillow / numpy，请稍候...
%PY% -m pip install playwright opencv-python-headless pillow numpy
if errorlevel 1 goto DEPSFAIL
goto CHECKFF

:DEPSFAIL
echo [错误] 依赖安装失败。请手动执行：pip install playwright
echo.
pause
exit /b 1

:CHECKFF
%PY% -c "import glob,sys; sys.exit(0 if glob.glob(r'C:\Users\Administrator\AppData\Local\ms-playwright\firefox-*') else 1)"
if errorlevel 1 goto INSTALLFF
goto RUN

:INSTALLFF
echo 正在安装 Firefox 浏览器内核，请稍候...
%PY% -m playwright install firefox
if errorlevel 1 goto FFFAIL
goto RUN

:FFFAIL
echo [警告] Firefox 内核安装失败，Chrome 账号仍可正常使用。
echo.

:RUN
echo 正在启动...
echo 提示：程序会先检测账号是否已登录；未登录时请在浏览器窗口中手动登录。
echo 重要：请先完全关闭日常 Chrome / Firefox 窗口，否则真实用户数据目录被占用会闪退。
echo       若忘记关闭，可在命令行用 --close-browser 参数让程序自动结束占用进程。
echo 按 Ctrl+C 可停止全部账号。
echo.
%PY% baijiahao-grabber.py %*

echo.
echo 程序已退出。
pause
