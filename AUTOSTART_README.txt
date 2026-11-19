Simple AutoStart
1. Copy all files to C:\SmartThings
2. Run install_autostart.bat once
3. Wait 5 seconds
4. Open http://127.0.0.1:8765
5. After Windows login, the server starts automatically without opening the browser

The standard startup and recovery scripts use dashboard_launcher.ps1.
The launcher detects Python and reads the expected version from the dashboard app.
Set SMARTTHINGS_PYTHON to a full Python executable path if you need to select a specific installation.
