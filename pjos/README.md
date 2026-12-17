# PJ-OS on the comma

On a provisioned device, the launcher starts one unprivileged collector after the
native overlay and AGNOS checks. The supervisor uses an exclusive lock. A missing
token leaves the checkout inert. Keep the private token and SQLite state under
`/data/pjos-car`, and the local `staging-enabled` switch and job history under
`/data/pjos-update`. Never commit these. The Ed25519 public verifier in
`update_queue/signer.pub` corresponds to the Pi's update-only signing key.

The collector polls the regular authenticated job lease every 30 seconds.
Mobile HMAC requests retain their original isolated staging semantics. A signed
native request can instead select a fork branch or refresh the running branch.
A refresh leaves the selected branch untouched. Requests follow the branch tip.
The checkout, Params and trusted fork must agree before reporting a running tip.
The worker verifies the stock consistency marker, finalized Git origin, branch
and tip before reporting a staged update.

The manager runs updated only off-road. SIGUSR2 wakes a normal cycle without
overriding network policy. Only updated manages the overlay and stages any
required AGNOS version. An ordinary restart activates a ready update. There is
no remote reboot command. Native updates can continue after a request expires.
Switching to a checkout without this integration removes this collector on boot.

Run `python3 -m unittest discover -s pjos/tests` with OpenSSL 3 or later on PATH.
