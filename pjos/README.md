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
The checkout, Params and trusted fork must agree before reporting a running tip.
The worker verifies the stock consistency marker, finalized Git origin, branch
and tip before reporting a staged update.

The manager runs updated only off-road. SIGUSR2 wakes a normal cycle without
overriding network policy. Only updated manages the overlay and stages any
required AGNOS version. An ordinary restart activates a ready update. There is
no remote reboot command.

An outstanding request survives an arbitrary offline interval, including time
spent waiting for a restart. Each delivery still needs a fresh, time-limited
HMAC. Only a later signed window for the same device, request ID, action, branch
and commit can renew the latest job. Renewal preserves progress and retry counts.
The device reports completion only after observing the requested running tip.
Switching to a checkout without this integration removes this collector on boot.

Run `python3 -m unittest discover -s pjos/tests`.
