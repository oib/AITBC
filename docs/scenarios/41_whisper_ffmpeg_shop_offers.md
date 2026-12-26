# Scenario 41: Whisper and FFmpeg default shop offers

> **Fleet note (#1549):** `aitbc-whisper` and `aitbc-ffmpeg` units are **not
> deployed** on the public island. This play is **not** the default live customer
> path — use scenario **34** (Ollama / `aitbc ai submit`) for product validation.
> Run the steps below only on a shop node where whisper/ffmpeg units exist, or
> treat them as a design reference. See also scenario **50** — the same default
> offers exercised through the shop path end-to-end, versus this scenario's
> canonical `aitbc ai submit` legs.

**Legs**: 5

## Goal

Run non-inference jobs on a GPU shop **when** Whisper and FFmpeg services are
installed: audio transcription and media re-encoding. The shop advertises these
capabilities and market offers exist for them.

## Preconditions

- GPU shop has `aitbc-whisper` and `aitbc-ffmpeg` services running.
- Customer wallet has balance on the hub.
- `SHOP_WALLET_ADDRESS` is set to the provider address.

## Phase 0 — deploy checkpoint (sandbox play, Game 3 / #5299)

Media legs measure *whatever is running on the mesh* — before playing them
for "main at tip" evidence, checkpoint the deploy state:

1. **Version coherence:** run `mesh-coherence.sh` (aitbc-sandbox) and then
   `git fetch && git merge --ff-only origin/main` per container on all six
   `aitbc-test-*` nodes — a uniform `origin/main` checkout is the baseline.
   A worktree **tar-overlay is not sufficient** for main-at-tip evidence:
   the 25 Dec #5299 replay passed on overlaid touchpoints while hub and shop
   git HEADs stayed on pre-fix commits, so overlay PASS measured "fix content
   deployed", never "fix landed on main". Full-tree rollouts use the dated
   `mesh-code-sync-*.sh` pattern or `aitbc-tree-sync.py` via
   `mesh-tree-sync-stage.sh` when a manifest-driven sync is needed.
2. **Targeted restarts after any code sync:** hub `aitbc-coordinator-api`;
   shop `aitbc-miner` and `aitbc-ffmpeg` — running services keep executing
   the pre-sync bytecode until restarted (the Game 3 close-out wave: 30×
   `AitbcServiceCodeStale` until restarts caught up).
3. **Sandbox-scoped conditional env** (only for URL/fleet media legs — *not*
   pub-fleet, keep test-scoped per #5299):
   - hub `MEDIA_DOWNLOAD_PUBLIC_BASE_URL=http://hub.test.aitbc.local/c`
   - shop `MINER_MEDIA_ALLOW_FLEET_URLS=1`
   - shop `FFMPEG_ALLOW_SOFTWARE_FALLBACK=1`
4. **Fleet deploy ≠ sandbox deploy:** a fleet ff-wave (hub/node0–2) does not
   refresh the sandbox mesh — sandbox currency is its own checkpoint
   (26 Dec note on the Dec-28 fleet wave).
5. **Evidence rule:** record the deploy method (`overlay` | `tree-sync` |
   `running-main`) and the leg verdict as separate rows in the run log —
   a verdict is only as strong as the deploy row above it. **overlay PASS ≠
   main landed** until the mesh sha matches the tip.

Run log references: `runs/2026-12-26-s41-deploy-note.md`,
`runs/2026-12-26-sandbox-deploy-test.md`, `runs/2026-12-25-s41-replay-5299.md`.

## Steps

Media inputs are **local file paths**, not remote URLs: `aitbc ai submit`
uploads the file to the coordinator (`/v1/media/upload`) and the worker
downloads it mesh-internally, so the play works on no-egress sandboxes.
Remote `http(s)://` inputs additionally require internet egress from the
worker — on the sandbox mesh they fail with connection refused (#4922).

0. Generate a short input file on the client host:
   ```bash
   ffmpeg -f lavfi -i "sine=frequency=1000:duration=30" -ac 1 /tmp/s41_input.wav -y
   ```

1. Submit a transcription job:
   ```bash
   export CUSTOMER_WALLET_ADDRESS=<customer>
   export SHOP_WALLET_ADDRESS=<shop>
   aitbc ai submit --payment 3 --type transcribe \
     --input /tmp/s41_input.wav \
     --model base
   ```

2. Wait for status. Expected result:
   - `state`: `COMPLETED`
   - `payment_status`: `released`
   - `result.output`: the transcribed text (a synthetic tone transcribes to
     little or nothing — completion + release is the pass signal)

3. Submit a re-encode job:
   ```bash
   aitbc ai submit --payment 3 --type reencode \
     --input /tmp/s41_input.wav \
     --output-format mp3
   ```

4. Wait for status. Expected result:
   - `state`: `COMPLETED`
   - `payment_status`: `released`
   - `result.output_format`: `mp3`
   - `result.output_size_bytes`: > 0

5. Verify market service offers with the CLI (`aitbc market list` reads
   the same market service the curl call hit):
   ```bash
   aitbc market list --service-type whisper
   aitbc market list --service-type ffmpeg
   ```
   Look for active offers on the shop's provider address.

## Notes

- The miner advertises `transcribe` and `reencode` in its `supported_tasks`.
- The `aitbc-whisper` service runs on port `8110`; `aitbc-ffmpeg` runs on port
  `8230`.
- The canonical CLI `aitbc ai submit` accepts `--type`, `--input`, and
  `--output-format`. `--input` takes a local file path (uploaded via
  `/v1/media/upload`) or a `data:`/`http(s)://` URI; use a local file on
  no-egress meshes.
- `aitbc market offer` on-chain listing currently requires a provider bond and
  correct `0x` address spelling; the service-level market offers in
  step 5 are a working default-shop alternative.
