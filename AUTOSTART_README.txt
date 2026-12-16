Simple AutoStart
1. Keep the project files together in the project folder.
2. Run scripts\startup\install_autostart.bat once
3. After Windows login, the scheduled task starts the background server and Live Monitor.
   Closing the monitor leaves the server running. To reopen it, double-click
   run_dashboard_monitor.bat or use the Start menu shortcut.
   The monitor polls every five seconds and keeps recent status changes in memory.
4. Once the server is ready, the default browser opens http://127.0.0.1:8765.

Run scripts\startup\install_autostart.bat again after moving the project to register the new folder.
Run scripts\startup\uninstall_autostart.bat to remove the SmartThings startup entry.

The standard startup and recovery scripts use dashboard_launcher.ps1.
The launcher detects Python and reads the expected version from the dashboard app.
Set SMARTTHINGS_PYTHON to a full Python executable path if you need to select a specific installation.
