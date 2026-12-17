Option Explicit
' 以国际版(external)环境启动 WorkBuddy 桌面端
Dim sh, authDir, srcInfo, dstInfo, fso
Set sh  = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

sh.Environment("PROCESS")("CODEBUDDY_COPILOT_INTERNET_ENVIRONMENT") = "external"

authDir = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\CodeBuddyExtension\Data\Public\auth"
srcInfo = authDir & "\Tencent-Cloud.coding-copilot.info"
dstInfo = authDir & "\workbuddy-desktop.info"

' 若存在国际版会话且桌面端会话缺失，则顶替，保证启动即判定 external
If fso.FileExists(srcInfo) Then
  If Not fso.FileExists(dstInfo) Then
    fso.CopyFile srcInfo, dstInfo, True
  End If
End If
Dim marker
marker = dstInfo & ".logged-out"
If fso.FileExists(marker) Then fso.DeleteFile marker, True

sh.Run """D:\workbuddy\WorkBuddy.exe""", 1, False