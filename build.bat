@echo off
setlocal EnableDelayedExpansion

REM Optional explicit version bump flags: --bump (patch), --bump-minor, --bump-major
if /I "%~1"=="--bump" (
    python tools\bump_version.py --patch
    if errorlevel 1 exit /b 1
) else if /I "%~1"=="--bump-patch" (
    python tools\bump_version.py --patch
    if errorlevel 1 exit /b 1
) else if /I "%~1"=="--bump-minor" (
    python tools\bump_version.py --minor
    if errorlevel 1 exit /b 1
) else if /I "%~1"=="--bump-major" (
    python tools\bump_version.py --major
    if errorlevel 1 exit /b 1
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
        exit /b 1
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

echo [3/4] Packaging Standalone Windows Executable v!APP_VER! via PyInstaller...
pyinstaller --clean --noupx --onefile --noconsole --uac-admin --paths bridge --icon=bridge\assets\logo.ico --add-data "VERSION;." --add-data "bridge\assets\logo.ico;assets" --add-data "drivers\com0com_v2.2.2.0;drivers\com0com_v2.2.2.0" --add-data "drivers\com0com_v3.0.0.0;drivers\com0com_v3.0.0.0" --add-data "esp_firmware\firmware.bin;." --add-data "scripts\wifi_tuning_mode.ps1;scripts" --add-data "scripts\pc_hotspot_mode.ps1;scripts" --name "Wireless serial bridge v7" bridge\main_gui.py
if errorlevel 1 (
    echo [ERROR] PyInstaller packaging failed!
    exit /b 1
)

echo [4/4] Cleaning temporary PyInstaller build cache...
if exist "build" rmdir /s /q "build"
if exist "Wireless serial bridge v7.spec" del /f /q "Wireless serial bridge v7.spec"

echo.
echo Build complete [v!APP_VER!]: dist\Wireless serial bridge v7.exe
endlocal
