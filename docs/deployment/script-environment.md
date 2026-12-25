# Script environment variables

The operational scripts under `scripts/` and `dev/testing/` used to carry the
authors' own fleet in them: host names, ssh aliases from one workstation's
`~/.ssh/config`, a public domain, and market and shop URLs pointing at one
deployment. That made the scripts fail on anyone else's machine and published
the fleet in a public repository. Those identifiers are now environment
variables with no fleet-specific defaults.

This page is the reference for them. Nothing here is a node runtime setting —
for `/etc/aitbc/*.env` see [configuration.md](./configuration.md) and
[ENVIRONMENT_CONFIGURATION.md](environment-configuration.md).

## Fleet addressing

| variable | required? | used by |
|---|---|---|
| `AITBC_NODE0_HOST` | required where used | ssh/RPC target for node0 |
| `AITBC_NODE1_HOST` | required where used | ssh/RPC target for node1 |
| `AITBC_NODE2_HOST` | optional | node2, in `aitbc-ops:scripts/monitoring/fleet-config-check.sh` |
| `AITBC_NODE3_HOST` | required where used | node3, in the p2p and blockchain-communication tests |
| `AITBC_HUB_HOST` | optional | hub, in `fleet-config-check.sh` |
| `AITBC_HUB1_HOST` | optional | second hub, in `fleet-config-check.sh` |
| `AITBC_FLEET_HOSTS` | required unless hosts are passed as arguments | the roster `fleet-config-check.sh` checks, space-separated. There is no built-in list: a hardcoded one named one operator's hosts and was wrong for every other site. |
| `AITBC_HUB_ALIAS` | optional | the ssh/short name the hub also answers to, so `fleet-config-check.sh` can match a host it was given by alias rather than by FQDN. |
| `AITBC_HUB1_ALIAS` | optional | the same for the second hub. |

A value is whatever `ssh` and `curl` can reach — an ssh_config alias, a
hostname, or an address. Scripts that cannot do anything useful without one use
`${AITBC_NODEn_HOST:?...}` and fail immediately with the variable name; the
monitoring check uses `:-` for the individual hosts and reports `UNREACHABLE`,
because a half-configured fleet report is more useful than no report. It uses
`:?` only for `AITBC_FLEET_HOSTS`, where an empty roster would report nothing at
all.

There is deliberately no default for any of these. A default would be one
deployment's host, which is wrong everywhere else — that is the bug this whole
set of variables exists to fix.

## Service endpoints

| variable | required? | meaning |
|---|---|---|
| `AITBC_SHOP_URL` | required | base URL of the shop node. Read by 62 workflow scripts and the four scenario tests. The scenario tests first source `/etc/aitbc/.env.scenario` if it exists and only fall back to this variable, so on a configured node nothing needs to be exported. |
| `AITBC_MARKET_URL` | required | default for `aitbc market sync-ratings --remote-url` (the `ratings`/`rate` commands take `--market-url` instead). Without it the flag must be given; there is no default, because the old one silently pushed every deployment's ratings to one island's market. |
| `AITBC_FLEET_DOMAIN` | required | the domain the fleet publishes under, e.g. `example.net`. `fleet-config-check.sh` builds `hub.$AITBC_FLEET_DOMAIN` and friends from it. |

## Deployment targets

| variable | default | meaning |
|---|---|---|
| `AITBC_CONTAINER` | `aitbc` | Incus container name that `deploy-to-aitbc-container.sh` deploys into. |
| `AITBC_CONTAINER_IP` | required | address the edge-host nginx proxies to. `deploy-nginx-reverse-proxy.sh` substitutes it for `CONTAINER_IP` in the example vhost. |
| `AITBC_PROXY_EXAMPLE` | `nginx-customer-proxy.conf.example` | which `examples/nginx/*-proxy.conf.example` `deploy-nginx-reverse-proxy.sh` installs on the edge host. Hub nodes want `nginx-hub-proxy.conf.example`, GPU/shop nodes `nginx-shop-proxy.conf.example`. |
| `AITBC_DNAT_TARGET` | unset | address the Incus host DNATs published ports to. When unset, `deploy-blockchain-and-explorer.sh` publishes nothing from the host and says so — it does not guess. |
| `AITBC_NODE1_CONTAINER_SSH` | required | ssh target for the blockchain container on node1. Was a private `~/.ssh/config` alias, so the scripts using it only ran on one workstation. |
| `AITBC_GIT_REMOTE` | `origin` (update.sh), else required | Gitea remote name or clone URL for `setup.sh` / `update.sh`. Also settable with `--gitea` or `--remote`. |
| `AITBC_DEPLOY_SHA` | unset | When set, `update.sh` ff-merges this commit instead of the fetched `main` tip — the fleet rollout pin (#5303). Same as `--at <sha>`. Resolve once with `scripts/deployment/fleet-rollout-target.sh` before a multi-host wave; see `fleet-rollout-checklist.md`. |

`aitbc-ops:scripts/deployment/deploy/deploy-env.sh` is the shared file where the
deployment-target variables are set for `scripts/deployment/deploy/*.sh`.

## Capability checks

| variable | default | meaning |
|---|---|---|
| `AITBC_GENESIS_KEYSTORE` | `/var/lib/aitbc/keystore/genesis.json` | path the genesis-authority scripts test for. |

Three workflow scripts must run on the genesis authority node. They used to
decide that by comparing `hostname` against one deployment's node name, which
answers the question only on that deployment. They now test for the keystore,
which is what actually makes a host the genesis authority. Set this if the
keystore lives elsewhere.

## Firewall / nginx

| variable | default | meaning |
|---|---|---|
| `AITBC_FLEET_CIDR` | `127.0.0.1/32` | CIDR allowed in the nginx snippet generated by `aitbc-ops:scripts/workflow/23_scaling_preparation.sh`. The default allows only the loopback: a wrong-but-open default here would expose the endpoint on every deployment that did not notice the variable. |

## See also

- [Deployment configuration](./configuration.md)
- [Blockchain environment configuration](environment-configuration.md)
