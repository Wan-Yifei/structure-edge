' One-shot hidden launcher for scripts/bench/ob_stall_dump.py (Task Scheduler target).
Set objShell = CreateObject("WScript.Shell")
objShell.Run "cmd /c cd /d E:\project\moomoo && C:\Users\wanyi\.local\bin\uv.exe run scripts\bench\ob_stall_dump.py > logs\ob_stall\task_last_run.log 2>&1", 0, True
