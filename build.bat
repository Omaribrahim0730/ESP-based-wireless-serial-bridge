@echo off
if exist "C:\Users\omari\Documents\PlatformIO\Projects\esp_serial_bridge_v4\.pio\build\esp01_1m\firmware.bin" (
    copy /y "C:\Users\omari\Documents\PlatformIO\Projects\esp_serial_bridge_v4\.pio\build\esp01_1m\firmware.bin" "firmware.bin" >nul
)
pyinstaller --onefile --noconsole --uac-admin --icon=logo.ico --add-data "com0com;com0com" --add-data "firmware.bin;." --name "Wireless serial bridge v2" main_gui.py