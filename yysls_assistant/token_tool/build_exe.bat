@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在打包单文件 exe...
.venv\Scripts\python.exe -m PyInstaller --noconfirm --onefile --windowed --name "YYSLSTokenHelper" app.py
echo.
if exist "dist\YYSLSTokenHelper.exe" (
    echo 打包完成！文件位于：%~dp0dist\YYSLSTokenHelper.exe
) else (
    echo 打包失败，请检查上方日志。
)
pause
