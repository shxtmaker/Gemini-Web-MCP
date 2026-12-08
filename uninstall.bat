@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo [Antigravity Gemini Chat] 正在卸载 Antigravity 插件（保留当前源码目录）...
call node scripts/uninstall-plugin.mjs
if errorlevel 1 (
  echo [错误] 卸载失败。
  pause
  exit /b 1
)
echo [完成] 已卸载插件。如需移除 Chrome 扩展，请在 chrome://extensions 中手动移除。
endlocal
