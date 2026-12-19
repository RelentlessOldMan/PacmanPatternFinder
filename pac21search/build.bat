@echo off
rem Builds dist\pac21search (PyInstaller, onedir) and release\pac21search.zip. No ROM goes in.
cd /d "%~dp0"
python -m PyInstaller --noconfirm --onedir --name pac21search --distpath dist --workpath build --specpath build ^
  --paths ..\harness --paths ..\emu --hidden-import search --hidden-import emu_server --hidden-import emu ^
  --hidden-import health --hidden-import maze --hidden-import pillprobe ^
  --add-data "..\..\emu\pacemu.dll;." --add-data "..\..\harness\maze.txt;." ^
  --add-data "..\..\harness\hist_HV21a.json;." --add-data "..\..\harness\hist_HV21b.json;." ^
  --exclude-module matplotlib --exclude-module PIL --exclude-module cv2 --exclude-module tkinter ^
  --exclude-module scipy --exclude-module pandas pac21search.py || exit /b 1
if exist release rmdir /s /q release
mkdir release
xcopy /e /i /q dist\pac21search release\pac21search >nul
copy README.txt release\pac21search\ >nul
powershell -NoProfile -Command "Compress-Archive -Path release\pac21search -DestinationPath release\pac21search.zip"
