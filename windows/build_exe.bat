@echo off
cd /d "%~dp0"
python -m pip install -r requirements.txt pyinstaller
python -m PyInstaller -y -w -n LY5000D main.py
copy /y templates.json dist\LY5000D\
echo Done: dist\LY5000D\LY5000D.exe
pause
