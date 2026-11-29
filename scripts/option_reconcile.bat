@echo off
REM Reconcile the option tape against the broker's own daily volume.
REM Pass a code, or get US.QQQ.
REM
REM   scripts\option_reconcile.bat
REM   scripts\option_reconcile.bat US.SPY
REM
REM Run at about 16:45 ET, NOT at the close: 5.6%% of prints and 7.8%% of
REM contracts arrive after 16:00 as late reports, trailing to roughly 16:15,
REM and the broker's daily `volume` is not settled until after that. Run too
REM early and the ratio reads low for an honest reason and says nothing.
REM
REM This is the only check that can tell you a session was under-collected,
REM and the failure it looks for -- a subscription that quietly stops
REM delivering -- leaves the process looking perfectly healthy.
REM
REM MIND THE DIRECTION OF THIS NUMBER. Its denominator is the contracts WE
REM subscribed to, so selection grades its own homework: subscribe fewer and
REM the survivors are the active ones, so coverage walks toward 100% while
REM real coverage falls. 2026-11-24 reported 100.0% while holding 62.4% of
REM the candidate band's volume. After any change to the contract caps,
REM a RISE here is the expected artefact, not evidence the change helped.
REM The honest measure is band capture from option_candidates joined to
REM option_band_volume.
setlocal
set "CODE=%~1"
if "%CODE%"=="" set "CODE=US.QQQ"
cd /d "E:\project\moomoo"
echo ================================================================
echo  Option tape reconciliation  -  %CODE%
echo.
echo  Reading:  coverage N%%  -- stored volume vs the broker's own
echo            "caught NOTHING" -- the shape of a dropped subscription
echo            "NOT COMPARABLE" -- wrong day; pass --session YYYY-MM-DD
echo.
echo  A coverage number that went UP right after the caps changed is the
echo  artefact described at the top of this file, not an improvement.
echo ================================================================
echo.
"C:\Users\wanyi\.local\bin\uv.exe" run analysis/option_tick_collector.py --code %CODE% --reconcile-only
echo.
pause
