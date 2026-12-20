@echo off
cd /d "%~dp0"
echo Serveur de domino : laisse cette fenetre ouverte pendant que tu joues (Ctrl+C pour arreter).
python server.py
pause
