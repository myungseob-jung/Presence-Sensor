Option Explicit

Dim shell, base, powershell, script, arguments
Set shell = CreateObject("WScript.Shell")
base = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)
powershell = shell.ExpandEnvironmentStrings("%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe")
script = base & "\dashboard_launcher.ps1"
arguments = "-Mode Browser"

If WScript.Arguments.Count > 0 Then
    Select Case WScript.Arguments(0)
        Case "startup"
            arguments = "-Mode Startup"
        Case "installer-watch"
            script = base & "\installer\build-installer.ps1"
            arguments = "-Watch"
        Case Else
            WScript.Quit 1
    End Select
End If

WScript.Quit shell.Run("""" & powershell & """ -NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File """ & script & """ " & arguments, 0, True)
