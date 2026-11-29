@echo off
REM Option tape collector, hand-run. Pass a code, or get US.QQQ.
REM
REM   scripts\launch_option_collector.bat
REM   scripts\launch_option_collector.bat US.SPY
REM
REM The scheduler normally runs these; this is for a watched session or a
REM day the scheduler is down.
REM
REM Deliberately a VISIBLE console, unlike launch_viewer.vbs. Ctrl-C in this
REM window is also the only shutdown that reaches the collector's cleanup --
REM on Windows a parent's terminate() calls TerminateProcess, which runs no
REM handler and no `finally`, so unsubscribe / reconcile / prune /
REM checkpoint would all be skipped.
setlocal
set "CODE=%~1"
if "%CODE%"=="" set "CODE=US.QQQ"
cd /d "E:\project\moomoo"
echo ================================================================
echo  Option tape collector  -  %CODE%
echo.
echo  The option tape CANNOT be re-fetched. If this session is missed
echo  or mis-collected, that day is gone.
echo.
echo  Watch for:  "telemetry: subscribed N of M"   every ~30 min,
echo              and N dropping below M at any point.
echo.
echo  DO NOT use "DATA RECEIVED" to decide the tape is flowing. Backfill
echo  arrives through the same handler: on 2026-11-27 at 07:30:04 a print
echo  timestamped 2026-11-25 16:10 came through it, four seconds after
echo  subscribing. The same backfill permanently satisfies the guard in
echo  check_not_blind, so "NO PRINTS" has never once fired and will not
echo  fire for a symbol that prints nothing all day.
echo.
echo  To check the tape really started, query the session's own first
echo  print instead:
echo    SELECT MIN(ts) FROM option_ticks t JOIN option_contracts c
echo      ON c.code=t.code WHERE c.underlying='%CODE%' AND ts LIKE '<today>%%';
echo  Measured starts: QQQ 07:30:01-07:30:02, SOXL exactly 09:30:00.
echo  SPY is UNMEASURED -- its first session needs this check by hand.
echo.
echo  Stop with Ctrl-C (NOT by closing the window) at about 16:25.
echo  Then run scripts\option_reconcile.bat %CODE% at about 16:45.
echo ================================================================
echo.
"C:\Users\wanyi\.local\bin\uv.exe" run analysis/option_tick_collector.py --code %CODE%
echo.
echo Collector exited with errorlevel %errorlevel%.
pause
