@echo off
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo Requesting Administrator privileges...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

echo Installing Xiaomi Fastboot driver...
pnputil /add-driver "C:\Users\Artur\Downloads\miflash_unlock_en_7.6.727.43\driver\win10\android_winusb.inf" /install
echo.
echo Checking fastboot devices:
"%~dp0fastboot.exe" devices
echo.
pause
