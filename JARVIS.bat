@echo off
rem ===========================================================================
rem JARVIS.bat - manual launcher (the Desktop "JARVIS" shortcut points here).
rem Starts JARVIS in its own console window and opens the web UI once the
rem server is up. Close the "JARVIS" console window to stop it.
rem ===========================================================================
cd /d "%~dp0"
call .venv\Scripts\activate.bat
start "JARVIS" python main.py
timeout /t 8 /nobreak >nul
start "" http://localhost:8080
