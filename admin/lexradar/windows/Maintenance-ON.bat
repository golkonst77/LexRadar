@echo off
call "%~dp0lexradar-ssh.bat" maintenance-on
exit /b %errorlevel%
