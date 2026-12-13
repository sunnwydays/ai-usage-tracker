Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
appDir = fso.GetParentFolderName(WScript.ScriptFullName)
WshShell.CurrentDirectory = appDir

pythonw = WshShell.ExpandEnvironmentStrings("%AI_TRACKER_PYTHONW%")
If pythonw = "%AI_TRACKER_PYTHONW%" Or Not fso.FileExists(pythonw) Then
    pythonw = ""
    localPyRoot = WshShell.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python")
    If fso.FolderExists(localPyRoot) Then
        For Each subFolder In fso.GetFolder(localPyRoot).SubFolders
            candidate = fso.BuildPath(subFolder.Path, "pythonw.exe")
            If fso.FileExists(candidate) Then
                pythonw = candidate
            End If
        Next
    End If
End If

If pythonw = "" Then
    pythonw = "pythonw.exe"
End If

WshShell.Run """" & pythonw & """ """ & appDir & "\main.py""", 0, False
