@echo off
call "%~dp0lexradar-ssh.bat" restart
exit /b %errorlevel%
