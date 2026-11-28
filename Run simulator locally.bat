@echo off
rem Serves this folder at http://localhost:8000 and opens it in your browser.
rem Needs Python (py). Close this window to stop.
cd /d "%~dp0"
start "" http://localhost:8000/
py -m http.server 8000
