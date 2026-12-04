# Homelab deployment (Coolify / Docker)

Runs the full simulator — browser viewer, MuJoCo physics, Pico emulator and the real dog core
(YOLO + state machine) — in one Docker container with **sleep-to-zero** idle behaviour.

## How sleep-to-zero works

The container runs a lightweight gateway (`dog_sim_host.gateway`) that serves the built viewer
over HTTP and accepts WebSocket connections on `/ws`.

- **When nobody has the page open:** only the gateway process runs (~30 MB RAM, ~0% CPU).
  MuJoCo, PyTorch, YOLO and the dog core are not loaded at all.
- **When a browser opens the viewer:** the gateway starts `dog-sim --core --webcam -1 --no-mic`
  as a child process (~3–6 s cold start) and proxies the WebSocket to it.
- **When the last browser closes:** after `SIM_IDLE_TIMEOUT` seconds (default `60`, so page
  reloads stay instant), the child process is terminated and all its CPU and RAM are freed.
- **Health checks** hit `/healthz` and never wake up the simulator.

Because a server has no microphone or webcam, `--no-mic` disables PortAudio/Vosk and
`--webcam -1` disables the laptop camera. Use the voice command buttons in the viewer to
trigger `SUCH`, `HIER`, `SITZ`, `PLATZ`, `AUF` and `BRAV`.

## Deploying on Coolify (`main` and `develop`)

To keep both `main` and `develop` running at their latest commits, create **two separate
resources** in Coolify (one per branch) with auto-deploy enabled:

1. **New resource** → *Public repository* → `https://github.com/EriN-B/pren-software`,
   select branch `main` (and repeat with branch `develop`).
2. **Build pack**: *Dockerfile*. Base directory `/`, Dockerfile location
   `/apps/sim-host/sim.Dockerfile`.
3. **Ports**: `8000`. Either assign domains (e.g. `sim.<domain>` and `sim-dev.<domain>`)
   or map host ports under *Ports Mappings* (e.g. `8780:8000` for `main` and `8781:8000`
   for `develop`). WebSockets work over both HTTP (`ws://`) and HTTPS (`wss://`).
4. **Auto-deploy**: enable the GitHub webhook in Coolify so every push to `main` or
   `develop` rebuilds and restarts that container automatically.
5. **Environment variables** (all optional):

    | Variable | Default | Meaning |
    | --- | --- | --- |
    | `PORT` | `8000` | HTTP + WebSocket port inside the container |
    | `SIM_IDLE_TIMEOUT` | `60` | Seconds after the last viewer disconnects before stopping the simulator |
    | `SIM_CORE_DETECTOR` | `false` | Set to `true` to use the core's own detector instead of the bundled `bone-detector.pt` |

## Running with Docker locally

```bash
docker build -f apps/sim-host/sim.Dockerfile -t dog-sim .
docker run --rm -p 8000:8000 dog-sim
# Open http://localhost:8000
```
