@echo off
echo Building BridgeGUI.exe...
pip install pyinstaller psutil -q
python -m PyInstaller BridgeGUI3.spec --noconfirm
copy /Y dist\BridgeGUI.exe BridgeGUI.exe
echo Done. BridgeGUI.exe updated.
pause
