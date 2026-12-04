@echo off
call "%~dp0lexradar-ssh.bat" status
exit /b %errorlevel%
