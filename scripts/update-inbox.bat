@echo off
rem Update the inbox plugin and restart the inbox server with the new version.
rem Copy it anywhere (e.g. the desktop) and double-click to run.
rem Keep this file ASCII-only: cmd shows non-ASCII text in .bat files as garbage
rem on many code pages. Output from claude and inbox.py still shows Chinese fine.
setlocal EnableExtensions
chcp 65001 >nul

where claude >nul 2>&1
if errorlevel 1 (
  echo [ERROR] "claude" not found. Make sure the Claude Code CLI is installed and on PATH.
  goto :end
)

rem Python: prefer "py -3", fall back to "python"
where py >nul 2>&1
if errorlevel 1 (
  set "PY=python"
) else (
  set "PY=py -3"
)

echo.
echo === 1/4 Update marketplace ===
call claude plugin marketplace update claude-pm
if errorlevel 1 goto :failed

echo.
echo === 2/4 Update plugin ===
call claude plugin update inbox@claude-pm
if errorlevel 1 goto :failed

echo.
echo === 3/4 Find newest version ===
set "CACHE=%USERPROFILE%\.claude\plugins\cache\claude-pm\inbox"
set "INBOX="
for /f "usebackq delims=" %%d in (`powershell -NoProfile -Command "Get-ChildItem -LiteralPath $env:CACHE -Directory | Where-Object { $_.Name -as [version] } | Sort-Object { [version]$_.Name } | Select-Object -Last 1 -ExpandProperty FullName"`) do set "INBOX=%%d\inbox\inbox.py"
if not defined INBOX (
  echo [ERROR] No version found in %CACHE%
  goto :end
)
if not exist "%INBOX%" (
  echo [ERROR] Missing %INBOX%
  goto :end
)
echo Using %INBOX%

echo.
echo === 4/4 Restart inbox server ===
%PY% "%INBOX%" stop
%PY% "%INBOX%" start
if errorlevel 1 goto :failed

echo.
echo Done. Reload the inbox page; the version next to the title should be the new one.
echo In each running Claude session, run /reload-plugins once.
goto :end

:failed
echo.
echo [ERROR] The step above failed. Paste the messages above to Claude.

:end
echo.
pause
