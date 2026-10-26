' Launch a command with NO console window at all.
'
' Why this file exists: Task Scheduler starts powershell.exe as a normal console
' program, so every run flashes a black console window (and it stays for as long
' as the script runs - the start script waits up to 30s per upstream). WScript's
' Shell.Run with window style 0 asks Windows not to create a visible window, which
' is the one thing "-WindowStyle Hidden" cannot guarantee from inside the task.
'
' Usage: wscript.exe //nologo run-hidden.vbs "C:\path\to\script.ps1" [args...]
'
' KEEP THIS FILE ASCII-ONLY: cscript/wscript read .vbs with the system ANSI
' codepage, and non-ASCII bytes get mangled into syntax errors.

Option Explicit

Dim shell, cmd, i, arg

If WScript.Arguments.Count = 0 Then
    WScript.Quit 2
End If

' First argument = PowerShell script path; the rest are passed through verbatim.
cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File " & Quote(WScript.Arguments(0))
For i = 1 To WScript.Arguments.Count - 1
    cmd = cmd & " " & Quote(WScript.Arguments(i))
Next

Set shell = CreateObject("WScript.Shell")
' 0 = hidden, False = do not wait for it to finish (the task ends immediately,
' the services keep running on their own).
shell.Run cmd, 0, False
Set shell = Nothing

Function Quote(s)
    Quote = """" & s & """"
End Function
