@echo off
echo Killing all BridgeGUI instances...
taskkill /IM BridgeGUI.exe /F 2>nul
if %errorlevel% equ 0 (
    echo Done.
) else (
    echo No BridgeGUI instances found.
)
pause
