@echo off
title DrivePool - Interlinked Multi-Gmail Drive Server
echo Starting DrivePool on http://127.0.0.1:8095 ...
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m drive_pool.app --host 127.0.0.1 --port 8095
) else (
    python -m drive_pool.app --host 127.0.0.1 --port 8095
)
pause
