<p align="center">
  <img src="modelscheduler/static/switchgear-logo.png" alt="Switchgear logo" width="140">
</p>

<h1 align="center">Switchgear</h1>

<p align="center">
  Vendor-agnostic N-GPU model scheduler, precision hardware telemetry HUD, and OpenAI-compatible load-balancing gateway.
</p>

---

<p align="center">
  <img src="docs/screenshot-hud.png" alt="Switchgear telemetry HUD" width="100%">
</p>

Switchgear manages local LLM, embedding, and image backends across one or more GPUs. Deploy and monitor models from the telemetry console, scale out replicas safely onto free GPUs when demand rises and both GPU VRAM and host system RAM allow, and point any OpenAI-compatible client at a single local endpoint.

## Highlights

- **Precision Telemetry HUD**: Matte obsidian avionics-style dashboard (`Overview`, `Models`, `Settings`) featuring System Control, Quick Deploy tiles, horizontal per-GPU hardware blades (utilization, temperature, power, unified VRAM + reservation meter, hold timers, and inline replica actions), live host system RAM meter, request queue, and SSE telemetry log.
- **Automatic VRAM & System RAM Footprint Recording**: Measures actual per-GPU VRAM (`measured_vram_gb`) and host system RAM (`measured_ram_gb`) on each model's first live load, persists them to `models.json`, and enforces both GPU VRAM and host RAM headroom (`min_free_ram_gb`) before scaling out replicas or loading models (emitting `model_footprint_recorded` and `scale_out_blocked` events).
- **Multi-Replica Load Balancing**: Spin up multiple replicas of the same model across free GPUs (`max_replicas` + `scale_out_threshold`), assign per-replica ports dynamically, and route requests to the least-loaded replica.
- **N-GPU & Mixed-Vendor Discovery**: Auto-discovers discrete GPUs via `amd-smi`, `rocm-smi`, sysfs, `nvidia-smi`, `xpu-smi`, `vulkaninfo`, `system_profiler`, or manual `custom_gpus`.
- **Smart Gateway Routing**: Supports a virtual `"active"` model alias, per-model `default_params` & `reasoning_effort_map`, optional `vision` capability routing/history-image stripping, request metrics logging, and API-only listener ports.
- **Full Browser Setup**: Add models with one-click engine templates (`llama.cpp`, `vLLM`, `Radiance`, `ComfyUI`, `Custom`) and configure listeners, GPUs, holds, routing, and config import/export from the **Models** and **Settings** pages—no build step or external CDN required.

## Quick Start

1. **Install dependencies**

   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```

2. **Run Switchgear**

   ```bash
   ./run-dev.sh
   # or specify listeners / config directory:
   .venv/bin/python -m modelscheduler --config-dir config --listen 127.0.0.1:8899
   # thin module alias:
   .venv/bin/python -m switchgear --config-dir config --listen 127.0.0.1:8899
   ```

3. **Open the HUD & configure**

   - **Overview**: `http://127.0.0.1:8899/`
   - **Models**: Add and configure backends, ports, VRAM/RAM budgets, and scaling rules.
   - **Settings**: Configure listeners, API-only ports, GPU filters, RAM headroom, holds, fallback models, and import/export JSON configs.

## Multi-Replica Load Balancing & Resource Guards

To let Switchgear load additional replicas onto free GPUs and balance traffic across them safely:

1. Use `${PORT}` (or read `$SWITCHGEAR_PORT`) in the model's `command` and `health_url` (e.g. `--port ${PORT}` and `http://127.0.0.1:${PORT}/health`).
2. Set `max_replicas` to `"auto"` (or a number `> 1`). With `"auto"`, Switchgear scales only up to what fits within both available GPUs/VRAM and host system RAM (`min_free_ram_gb` headroom), using configured or first-load recorded `vram_gb` / `ram_gb`.
3. Set `scale_out_threshold` (e.g. `2`) to launch another replica onto a free GPU when active + queued requests exceed `ready_replicas * scale_out_threshold`.
4. Optionally set `autoload_default: true` and `autoload_replicas: 2` to pre-load replicas at startup.

Each spawned backend process also receives:
- `SWITCHGEAR_PORT` — assigned port (`port + replica_n * replica_port_step`)
- `SWITCHGEAR_GPUS` — comma-separated vendor GPU indices assigned to that replica
- `SWITCHGEAR_REPLICA` — zero-based replica index (`0`, `1`, ...)
- Standard vendor visibility variables (`ROCR_VISIBLE_DEVICES`, `HIP_VISIBLE_DEVICES`, `CUDA_VISIBLE_DEVICES`, `ONEAPI_DEVICE_SELECTOR`, `GGML_VK_VISIBLE_DEVICES`) when `device_env_mode` is `"env"`.

## API Endpoints

| Endpoint | Purpose |
|---|---|
| `GET /` | Web HUD (Overview, Models, Settings) |
| `GET /v1/models` | Enabled models (`max_model_len`, `context_length`, `capabilities`) |
| `POST /v1/chat/completions` · `/v1/completions` · `/v1/embeddings` | OpenAI-compatible proxy with queuing, auto-load & load balancing |
| `GET /gateway/active` | Currently active model and loaded instances |
| `GET /api/status` · `GET /api/gpus` | Scheduler status, live host RAM telemetry & per-GPU hardware metrics |
| `GET/POST/PUT/DELETE /api/models` | Model CRUD, `/load`, `/unload`, `/reload`, `/pin`, `/extend-hold`, `/force-evict` |
| `GET/PUT /api/settings` | Live settings management (archives previous configs to `_trash/`) |
| `GET /api/config/export` · `POST /api/config/import` · `POST /api/config/backup` | Config bundle export, import, and timestamped backup |
| `POST /api/stepdown` · `POST /api/restore` | 1-GPU step-down and restore |
| `GET /api/events` · `GET /api/logs` | SSE live event stream & recent request metrics |

## Systemd User Service (Optional)

A template unit is provided in [deploy/switchgear.service](deploy/switchgear.service):

```bash
cp deploy/switchgear.service ~/.config/systemd/user/switchgear.service
systemctl --user daemon-reload
systemctl --user enable --now switchgear
```

## License

Released under the [MIT License](LICENSE). Bundled IBM Plex fonts are licensed under the SIL Open Font License 1.1 ([modelscheduler/static/fonts/LICENSE](modelscheduler/static/fonts/LICENSE)).
