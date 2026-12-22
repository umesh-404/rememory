@echo off
rem Windows half of the MCP launcher: "scripts/rememory" in .mcp.json resolves to this
rem file through PATHEXT. See the sh version beside it for the reasoning.
setlocal
set "RHOME=%REMEMORY_HOME%"
if not defined RHOME set "RHOME=%~dp0..\.."
for %%I in ("%RHOME%") do set "RHOME=%%~fI"

if not exist "%RHOME%\memory_mcp\server.py" goto nohome
if not exist "%RHOME%\.venv\Scripts\python.exe" goto novenv

if not defined UV_PYTHON_INSTALL_DIR set "UV_PYTHON_INSTALL_DIR=%RHOME%\.uv-python"
if not defined UV_CACHE_DIR set "UV_CACHE_DIR=%RHOME%\.uv-cache"
cd /d "%RHOME%"
".venv\Scripts\python.exe" -m memory_mcp.server
exit /b %ERRORLEVEL%

:nohome
>&2 echo rememory plugin: rememory folder not found; set it with /plugin configure rememory@rememory, then restart Claude Code. (looked in: "%RHOME%")
exit /b 1

:novenv
>&2 echo rememory plugin: the rememory folder has no Python environment yet; run its setup script, then restart Claude Code. (looked in: "%RHOME%")
exit /b 1
