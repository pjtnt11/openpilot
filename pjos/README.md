# PJ-OS on the comma

On a provisioned device, the launcher starts one unprivileged collector after the
native overlay and AGNOS checks. The supervisor uses an exclusive lock. A missing
token leaves the checkout inert. Keep the private token and SQLite state under
`/data/pjos-car`, and the local `staging-enabled` switch and job history under
`/data/pjos-update`. Never commit these. The same provisioned credential authenticates both kinds of requests,
with distinct HMAC contexts for native updates and mobile staging.

The collector polls the regular authenticated job lease every 30 seconds. It
reports the openpilot version, AGNOS version, branch and full commit only when
manager's Git parameters agree with the checkout and its trusted origin.
Legacy exact-commit requests retain their original isolated staging semantics.
The iPhone and MCP use signed native requests to select a fork branch or refresh
the running branch.
A refresh leaves the selected branch untouched. Requests follow the branch tip.
An explicit branch request replaces any earlier native choice, including
one with a pending parked countdown. A download in progress finishes first.
The worker waits until updated is idle, sets the requested branch, and
wakes a normal check. Only updated invalidates and rebuilds an older stage.
Even a switch back to the already running tip waits for a conflicting boot
marker to be cleared. A current-branch refresh cannot displace another choice.
The checkout, Params and trusted fork must agree before reporting a running tip.
The worker verifies the stock consistency marker, finalized Git origin, branch
and tip before reporting a staged update.

The manager runs updated only off-road. SIGUSR2 wakes a normal cycle without
overriding network policy. Only updated manages the overlay and stages any
required AGNOS version.

An authenticated PJ-OS native request can trigger one automatic restart after
the requested update is staged. A Git push alone, a routine background download
or a legacy private stage cannot trigger it. There is no remote reboot command.
The worker requires 60 continuous seconds of fresh off-road and ignition-off
signals from a connected Panda with controls inactive. Ignition, missing data,
an updater change or a conflicting power action cancels the countdown. The
worker rechecks the installed checkout, fork tip, finalized overlay, launcher
guards and signed request before offering the restart to manager.
It also reserves the final handoff with the authenticated queue. If the
request has been replaced, the server is unavailable, or the response takes
five seconds or more, the worker makes no offer. The server holds off a
conflicting switch for at most eight seconds during that final handoff.
Deploy the queue's reservation support before rolling out this worker.

In the car, every Panda must report a connected harness. A Cuatro on a USB
bench is identified separately. It must have a configured USB data host,
USB power with no DC input, a disconnected harness, 5 V readings from the
Panda and charge controller, power saving active and outputs disabled. A
charger alone is insufficient. Switching between the bench and car cancels
the countdown. Both paths require the same signed request and ignition checks.

Manager checks fresh vehicle signals and the same stage again, records the
attempt in the device's persistent job history, and uses the normal reboot
path. A stalled manager cannot act on an old offer. A failed restart or
renewed lease cannot trigger a second attempt for the same request. Normal
startup still installs a valid overlay, including the first release that
introduces automatic restarts.

An outstanding request survives an arbitrary offline interval, including time
spent waiting for a restart. Each delivery still needs a fresh, time-limited
HMAC. Only a later signed window for the same device, request ID, action, branch
and commit can renew the latest job. Renewal preserves progress and retry counts.
The device reports completion only after observing the requested running tip.
Switching to a checkout without this integration removes this collector on boot.

Run `python3 -m unittest discover -s pjos/tests`.
