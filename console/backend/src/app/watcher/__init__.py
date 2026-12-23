"""GitHub Actions outage watcher for the Woodpecker/Dagger failsafe lane.

One tick per minute (app-platform scheduled task `python -m app.watcher tick`):

1. sample signals, githubstatus.com (Actions component + open incidents) and
   our own probes (main HEAD with no deploy run after N min; any run queued > M min);
2. step the hysteresis state machine (trip after K consecutive bad samples,
   clear after a sustained healthy window) and apply the manual override;
3. actuate, Woodpecker repo secret ``ci_failsafe_deploy`` on/off, and while on,
   hand undeployed main HEADs to Woodpecker (the ci-dagger interlock still
   refuses to deploy anything GitHub Actions has deployed or may still deploy).

Pure decision logic lives in :mod:`app.watcher.rules` so the backtest
(:mod:`app.watcher.backtest`) replays the exact rules the live watcher runs.
"""
