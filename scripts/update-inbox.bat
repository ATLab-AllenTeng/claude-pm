@echo off
rem Update the inbox plugin and restart the inbox server with the new version.
setlocal EnableExtensions
chcp 65001 >nul
rem 更新收件匣 plugin 並用新版重啟收件匣服務。可以複製到桌面或任何地方，雙擊執行即可。

where claude >nul 2>&1
if errorlevel 1 (
  echo [錯誤] 找不到 claude 指令。請確認 Claude Code CLI 已安裝並在 PATH 裡。
  goto :end
)

rem Python：優先用 py -3，沒有再用 python
where py >nul 2>&1
if errorlevel 1 (
  set "PY=python"
) else (
  set "PY=py -3"
)

echo.
echo === 1/4 更新 marketplace ===
call claude plugin marketplace update claude-pm
if errorlevel 1 goto :failed

echo.
echo === 2/4 更新 plugin ===
call claude plugin update inbox@claude-pm
if errorlevel 1 goto :failed

echo.
echo === 3/4 找出最新版本 ===
set "CACHE=%USERPROFILE%\.claude\plugins\cache\claude-pm\inbox"
set "INBOX="
for /f "usebackq delims=" %%d in (`powershell -NoProfile -Command "Get-ChildItem -LiteralPath $env:CACHE -Directory | Where-Object { $_.Name -as [version] } | Sort-Object { [version]$_.Name } | Select-Object -Last 1 -ExpandProperty FullName"`) do set "INBOX=%%d\inbox\inbox.py"
if not defined INBOX (
  echo [錯誤] 在 %CACHE% 找不到任何版本。
  goto :end
)
if not exist "%INBOX%" (
  echo [錯誤] 找不到 %INBOX%
  goto :end
)
echo 使用 %INBOX%

echo.
echo === 4/4 重啟收件匣服務 ===
%PY% "%INBOX%" stop
%PY% "%INBOX%" start
if errorlevel 1 goto :failed

echo.
echo 完成。網頁重新整理後，標題旁的版本號應該是新版。
echo 正在跑的 Claude 對話請各執行一次 /reload-plugins。
goto :end

:failed
echo.
echo [錯誤] 上一步失敗，請把上面的訊息貼給 Claude。

:end
echo.
pause
