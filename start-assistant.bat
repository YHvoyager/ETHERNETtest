@echo off
rem ===========================================================================
rem  start-assistant.bat -- launch the OLED assistant (http://127.0.0.1:8765)
rem
rem  Requires the ninfer engine on :8091 (start-8g.bat). If it is not running,
rem  "draw a cake" / knowledge questions will fail; sprite and SVG-template
rem  paths still work.
rem
rem  ASCII-only on purpose: cmd.exe parses .bat as GBK, UTF-8 Chinese comments
rem  break the parser ("'xx' is not recognized as a command").
rem ===========================================================================
cd /d "%~dp0"

set OLED_AGENT_API_KEY=local
set OLED_AGENT_BASE_URL=http://127.0.0.1:8091/v1
set OLED_AGENT_MODEL=ninfer-local
set OLED_AGENT_LLM_TIMEOUT=300

echo.
echo   OLED assistant -> http://127.0.0.1:8765/
echo   (open it in your browser; Ctrl+C here to stop)
echo.

python pc_agent\api.py
