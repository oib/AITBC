# Fleet rollout checklist — one commit across all hosts

Prevents the mid-rollout mixed-checkout class (#5303): when `main` moves while
hosts are ff'd one-by-one, each `update.sh` pull merges whatever
`FETCH_HEAD` is at that moment. Validator hosts can briefly run different
blockchain-node builds; `AitbcDeployedShaParity` / `AitbcDeployedShaNodeSkew`
fire until someone re-aligns.

## Before the wave

1. Read workspace `tasks/HOLDS.md` — a brief that contradicts it stops here.
2. **Pin one target commit** (do this once, before touching any host checkout):

   ```bash
   export AITBC_DEPLOY_SHA="$(
     ssh hub 'cd /opt/aitbc && git fetch origin main && git rev-parse FETCH_HEAD'
   )"
   echo "rollout pin: $AITBC_DEPLOY_SHA"
   ```

   Or from a host that already has the checkout:

   ```bash
   export AITBC_DEPLOY_SHA="$(/opt/aitbc/scripts/deployment/fleet-rollout-target.sh --gitea)"
   ```

   Record the sha in the row ledger. If `main` advances during the wave, hosts
   not yet updated still land on the pin; finish the wave, then schedule a
   follow-up rollout for newer commits — do not drop the pin mid-wave.

3. Optional: signed deploy manifest for the same commit (`deploy-manifest.md`).

## Per host (pull + restart)

Use the pin on every product pull:

```bash
ssh <host> "AITBC_DEPLOY_SHA=$AITBC_DEPLOY_SHA \
  /opt/aitbc/scripts/deployment/update.sh --gitea --no-restart"
# … serial restarts per fleet-wave / ops-hints post-deploy recipe …
```

`--at <sha>` is equivalent to `AITBC_DEPLOY_SHA`. Without a pin, behaviour is
unchanged: each host merges current `origin/main`.

## After the wave

1. **Checkout parity** (fails closed on any skew):

   ```bash
   FLEET_HOSTS="hub hub1 node0 node1 node2" \
     /opt/aitbc/scripts/monitoring/check-fleet-checkout-parity.sh
   ```

2. Post-deploy fleet check: stale-unit gauge zero, failed units zero, chain
   head/hash match across hosts (`AGENTS/ops-hints.md` §Post-deploy fleet check).

3. Confirm `AitbcDeployedShaParity` / `AitbcDeployedShaNodeSkew` cleared on hub.

`fleet-config-check.sh` (aitbc-ops) prints whether validator HEADs match inside
its tag section; the parity script above is the explicit gate for rollout sign-off.

## Fixing an accidental mix

1. Choose the commit every validator should run (usually latest verified `main`).
2. Re-run the pinned wave: set `AITBC_DEPLOY_SHA` to that sha, ff every host,
   then the serial restart wave.
3. Re-run checkout parity and the post-deploy probes before closing the incident.
