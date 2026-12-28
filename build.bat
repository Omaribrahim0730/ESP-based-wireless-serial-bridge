@echo off
setlocal EnableDelayedExpansion

set "NO_PAUSE=0"
set "BUMP_FLAG="
for %%A in (%*) do (
    if /I "%%~A"=="--no-pause" (
        set "NO_PAUSE=1"
    ) else if /I "%%~A"=="--bump" (
        set "BUMP_FLAG=--patch"
    ) else if /I "%%~A"=="--bump-patch" (
        set "BUMP_FLAG=--patch"
    ) else if /I "%%~A"=="--bump-minor" (
        set "BUMP_FLAG=--minor"
    ) else if /I "%%~A"=="--bump-major" (
        set "BUMP_FLAG=--major"
    )
)

set "EXIT_CODE=0"

if defined BUMP_FLAG (
    python tools\bump_version.py !BUMP_FLAG!
    if errorlevel 1 (
        set "EXIT_CODE=1"
        goto :finish
    )
)

set "APP_VER=7.0.0"
if exist "VERSION" (
    set /p APP_VER=<VERSION
)

echo ====================================================================
echo  Building Wireless Serial Bridge v!APP_VER! [ULL-RUDP]
echo ====================================================================

set "PIO_CMD="
where pio >nul 2>nul
if %errorlevel% equ 0 (
    set "PIO_CMD=pio"
) else if exist "%USERPROFILE%\.platformio\penv\Scripts\platformio.exe" (
    set "PIO_CMD=%USERPROFILE%\.platformio\penv\Scripts\platformio.exe"
)

if defined PIO_CMD (
    echo [1/4] Compiling ESP8266 Firmware v!APP_VER! via PlatformIO [%PIO_CMD%]...
    call "%PIO_CMD%" run -d esp_firmware
    if errorlevel 1 (
        echo [ERROR] PlatformIO firmware build failed!
        set "EXIT_CODE=1"
        goto :finish
    )
    if exist "esp_firmware\.pio\build\esp01_1m\firmware.bin" (
        echo [2/4] Syncing fresh firmware.bin to esp_firmware\firmware.bin...
        copy /y "esp_firmware\.pio\build\esp01_1m\firmware.bin" "esp_firmware\firmware.bin" >nul
    ) else (
        echo [WARN] esp_firmware build did not produce firmware.bin; keeping existing esp_firmware\firmware.bin
    )
) else (
    echo [WARN] PlatformIO [pio] not found in PATH or default location; using existing esp_firmware\firmware.bin
)

echo [2.5/4] Compiling shared Win32 C# helper DLL [scripts\bridge_win_net.dll]...
set "CSC_CMD=%SystemRoot%\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if not exist "!CSC_CMD!" set "CSC_CMD=%SystemRoot%\Microsoft.NET\Framework\v4.0.30319\csc.exe"
set "WIN_NET_DLL_ARG="
if exist "!CSC_CMD!" (
    "!CSC_CMD!" /nologo /target:library /optimize+ /out:"scripts\bridge_win_net.dll" "scripts\bridge_win_net.cs"
    if errorlevel 1 (
        echo [WARN] csc.exe failed to precompile scripts\bridge_win_net.dll; scripts will fall back to runtime compilation.
        if exist "scripts\bridge_win_net.dll" del /f /q "scripts\bridge_win_net.dll"
    ) else (
        set WIN_NET_DLL_ARG=--add-data "scripts\bridge_win_net.dll;scripts"
    )
) else (
    echo [WARN] .NET csc.exe not found; scripts will fall back to runtime compilation.
    if exist "scripts\bridge_win_net.dll" del /f /q "scripts\bridge_win_net.dll"
)

echo [3/4] Packaging Standalone Windows Executable v!APP_VER! via PyInstaller...
pyinstaller --clean --noupx --onefile --noconsole --uac-admin --paths bridge --icon=bridge\assets\logo.ico --add-data "VERSION;." --add-data "bridge\assets\logo.ico;assets" --add-data "drivers\com0com_v2.2.2.0;drivers\com0com_v2.2.2.0" --add-data "drivers\com0com_v3.0.0.0;drivers\com0com_v3.0.0.0" --add-data "esp_firmware\firmware.bin;." --add-data "scripts\wifi_tuning_mode.ps1;scripts" --add-data "scripts\pc_hotspot_mode.ps1;scripts" --add-data "scripts\bridge_win_net.cs;scripts" !WIN_NET_DLL_ARG! --name "Wireless serial bridge v7" bridge\main_gui.py
if errorlevel 1 (
    echo [ERROR] PyInstaller packaging failed!
    set "EXIT_CODE=1"
    goto :finish
)

echo [4/4] Cleaning temporary PyInstaller build cache...
if exist "build" rmdir /s /q "build"
if exist "Wireless serial bridge v7.spec" del /f /q "Wireless serial bridge v7.spec"

echo.
echo Build complete [v!APP_VER!]: dist\Wireless serial bridge v7.exe

:finish
if "%NO_PAUSE%"=="0" (
    echo.
    pause
)
endlocal & exit /b %EXIT_CODE%
