@echo off
setlocal DisableDelayedExpansion
call "%~dp0ssh-config.bat"
ssh.exe -T -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10 -- "%LEXRADAR_SSH%" "sudo -n /usr/local/sbin/lexradar-admin %~1"
set "LEXRADAR_EXIT=%errorlevel%"
echo Exit code: %LEXRADAR_EXIT%
pause
exit /b %LEXRADAR_EXIT%
