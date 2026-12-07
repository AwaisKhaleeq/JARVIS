@echo off
rem ===========================================================================
rem setup\jarvis_startup.bat - starts JARVIS at Windows login (Phase 6B).
rem Registered in Task Scheduler by scripts\install_autostart.py; remove it with
rem scripts\remove_autostart.py. Uses its own location (%~dp0), so the project
rem folder can live anywhere. JARVIS runs in a minimised console window;
rem close that window (or say "run the shutdown routine") to stop it.
rem ===========================================================================
cd /d "%~dp0.."
call .venv\Scripts\activate.bat
start "JARVIS" /min python main.py
