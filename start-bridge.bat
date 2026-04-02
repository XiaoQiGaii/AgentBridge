@echo off
chcp 65001 >nul

:: 支持环境变量覆盖端口和项目标识
if "%BRIDGE_PORT%"=="" set BRIDGE_PORT=3121
if "%PROJECT_ID%"=="" set PROJECT_ID=default

:: 用 Windows Terminal new-tab 启动，复用已有 WT 窗口（有则加标签页，无则新建窗口）
wt nt --title "Bridge :%BRIDGE_PORT%" -- "%~dp0BridgeGUI.exe"
