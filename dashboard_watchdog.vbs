Option Explicit

Dim shell, fso, base, running, cmd
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

base = fso.GetParentFolderName(WScript.ScriptFullName)
cmd = "cmd /d /c call """ & base & "\start_dashboard_server.bat"""

Do
    running = False

    On Error Resume Next
    Dim http
    Set http = CreateObject("WinHttp.WinHttpRequest.5.1")
    http.SetTimeouts 800, 800, 800, 1200
    http.Open "GET", "http://127.0.0.1:8765/api/health", False
    http.Send
    If Err.Number = 0 Then
        If http.Status = 200 Then running = True
    End If
    Err.Clear
    On Error GoTo 0

    If Not running Then
        shell.Run cmd, 0, True
    End If
    WScript.Sleep 5000
Loop
