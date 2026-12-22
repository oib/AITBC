# Follower API key

**Last Updated**: 2026-12-22

Follower nodes authenticate **coin-request** registration and execution with
`FOLLOWER_API_KEY` in `/etc/aitbc/*.env`. That key is safe to distribute to
followers: it only opens the hub coin-request policy endpoints and cannot move
funds outside that policy.

Never publish `COORDINATOR_API_KEY` — it also gates the agent WebSocket and
other coordinator surfaces. Broader API-key rotation and storage:
[API key management](../security/api-key-management.md).
