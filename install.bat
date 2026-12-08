@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo [Antigravity Gemini Chat] 检查 Node.js 环境...
where node >nul 2>nul
if errorlevel 1 (
  echo [错误] 未检测到 Node.js，请先安装 Node.js 20+ 后重试。
  pause
  exit /b 1
)

if exist "dist\server.cjs" if exist "dist\app.html" if not exist "node_modules" (
  echo [Antigravity Gemini Chat] 检测到预构建发布包，跳过编译直接安装...
  goto :do_install
)

if not exist "node_modules" (
  echo [Antigravity Gemini Chat] 首次从源码构建，正在安装依赖...
  call npm install
  if errorlevel 1 (
    echo [错误] npm install 失败。
    pause
    exit /b 1
  )
)

echo [Antigravity Gemini Chat] 正在构建服务端、MCP App 界面与 Chrome MV3 扩展...
call npm run build
if errorlevel 1 (
  echo [错误] 构建失败。
  pause
  exit /b 1
)

:do_install
echo [Antigravity Gemini Chat] 正在部署插件至 %%USERPROFILE%%\.gemini\config\plugins\antigravity-gemini-chat ...
call node scripts/install-plugin.mjs
if errorlevel 1 (
  echo [错误] 插件安装失败。
  pause
  exit /b 1
)

echo.
echo ============================================================
echo 安装完成！
echo 1. 在 Antigravity 左侧栏点击「Gemini Chat」即可打开中枢。
echo 2. 在 Chrome 打开 chrome://extensions 开启开发者模式，
echo    选择「加载已解压的扩展程序」并指向本目录下的:
echo    %cd%\extension\dist
echo 3. 从 Antigravity 左侧栏「配对与设置」复制配对码粘贴到扩展弹窗。
echo ============================================================
endlocal
