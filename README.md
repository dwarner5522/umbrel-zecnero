# umbrel-zecnero

[zecnerod](https://gitlab.com/zecnero/zecnerod) (the Zecnero full node), an RPC gateway and a dashboard in one image, for umbrelOS 1.x and Umbrel 0.5.4. The app itself is `dwarner-zecnero` in [dwarner5522/umbrel-app-store](https://github.com/dwarner5522/umbrel-app-store).

`server/server.py` (Python standard library only) runs three listeners:

| Port | Use |
| --- | --- |
| 8732 | The RPC gateway. Takes a fixed user name and password (HTTP Basic), as zecnerod's own cookie changes at every start. Refuses `stop`, `invalidateblock`, `reconsiderblock`, `generate`, `generatetoaddress` and `addnode`. `GET /health` needs no password. |
| 3000 | The dashboard, behind Umbrel's login, and `/api/mining`, where [Zecnero Datum](https://github.com/dwarner5522/umbrel-zecnero-datum) sets the payout address (needs the RPC password). |
| 8733 | zecnerod's P2P port. |

zecnerod's own RPC is only reachable inside the container.

## Connecting the Zecnero desktop wallet

The wallet only accepts a node on the same computer (with a cookie file), or an `https://` address with a publicly trusted certificate. An address such as `https://umbrel.local:8732` can't work. Use an SSH tunnel; the dashboard shows these commands with your password filled in. Run them in a terminal. The cookie file must contain only the line `umbrel:<RPC password>`; with anything else in it, the wallet says "node rejected the cookie (401)".

```sh
(umask 077; echo 'umbrel:<RPC password>' > ~/zecnero-umbrel.cookie)
ssh -N -L 8732:127.0.0.1:8732 umbrel@umbrel.local
```

`umbrel` is the SSH login on umbrelOS. Where Umbrel was installed on another Linux system, as on an Orange Pi with Umbrel 0.5.4, use your account there, for example `orangepi`.

Then choose **My own node** in the wallet's node settings, with port 8732 and that cookie file.

## Build and test

```sh
ZECNEROD=/path/to/zecnerod python3 -m unittest discover -s tests   # runs a Regtest node
```

zecnerod is built with one patch, `patches/zcash-subtree-check.patch`. zecnerod 1.0.0 compares the first complete Sapling and Orchard subtrees with Zcash's at every start, so on Zecnero Mainnet it aborts (exit code -6) at any start after block 6,286. The patch removes that comparison; consensus rules and the full check of the stored subtrees are unchanged. Drop it once the Zecnero project fixes this.

Pushing a tag such as `v1.0.0-1` builds zecnerod from source for amd64 and arm64, runs the tests against it on both, and pushes `ghcr.io/dwarner5522/umbrel-zecnero`. The run's summary has the reference for `docker-compose.yml`.

For a new zecnerod release, change `ZECNEROD_COMMIT` in the `Dockerfile`. Each release stops working at a set block, about 105 days after it came out.
