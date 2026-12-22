# Plugin Offers

> **Doc note:** This page is a **short operator summary**, not an auto-generated
> route index. For CLI usage see
> [plugin-list](../cli/commands/plugin-list.md) and
> [market-offer-list](../cli/commands/market-offer-list.md).

List software/miner offers contributed by installed market plugins.

- **Status**: ✅
- **Release**: —

## What it does

```bash
aitbc plugin list
aitbc market offer-list --service-type software
```

Coordinator catalog routes:

- `GET /v1/market/plugins` — registered plugins
- `GET /v1/market/miner-offers` — miner-published offers
- `GET /v1/market/offers` — filtered marketplace index

Load a plugin into the local CLI/catalog with
`aitbc plugin load --name <plugin>` after scaffolding via `aitbc plugin create`.

## Related

- [3-market](./3-market.md) — Plugin System section
- CLI: [plugin-load](../cli/commands/plugin-load.md),
  [install-plugin](./install-plugin.md)
