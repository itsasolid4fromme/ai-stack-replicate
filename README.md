# ai-stack-replicate

Rebuilds ubusrv's local AI stack on another Ubuntu machine with an NVIDIA GPU: the llama.cpp router with every model, plus the add-ons around it. GPU pooling is left out (the `-pooled` presets and the RPC worker on DESKTOP1).

```
sudo ./install.sh --check     # preflight + download plan, changes nothing
tmux new -s ai                # downloads take hours; tmux keeps them going if ssh drops
sudo ./install.sh
```

## What you get

| Component | What | Port | Weights |
|---|---|---|---|
| `llama` | llama.cpp **b12361** router (the same CUDA 12.8 release build), `models.ini` with **33 presets** (same IDs, sampling and context sizes as ubusrv), 45 GGUF files | 8081 | 337 GB |
| `comfyui` | ComfyUI **v0.45.3** (same commit, Python 3.12.8, the same package versions incl. PyTorch 2.11 cu128), ComfyUI-GGUF, the two custom nodes (GGUF Qwen3-VL loader, llama VRAM guard), every image model the Open WebUI 🎨 / 🧊 models use | 8188 | 141 GB |
| `h3` | stable-diffusion.cpp **b521db4** compiled on the new machine for its GPU (CUDA + SageAttention), the h3-video job server, MiniMax-H3 Sakura weights | 8190 (local only) | 33 GB |
| `owui` | Open WebUI (the same image digest), connected to the router and ComfyUI, with the same image-generation settings. Pipes: 🎨 ComfyUI Image Models (7 models), 🎬 MiniMax-H3 Video, 🧊 3D Angle. Tool: Network & DNS Tools. Custom model "Aria". Sign-up is turned off after you create the admin | 8080 | – |
| `cad` | cad-mcp (OpenSCAD + BOSL2) container with a new token, registered in Open WebUI as tool server "cad" | 8770 | – |

Every weight file is pinned to a Hugging Face commit and checked against its sha256 (`manifests/models.tsv`). All 81 files were checked against ubusrv's copies (same sizes) on 2026-12-03.

## Left out

- **Pooling:** 13 presets: the 12 `-pooled` ones and `qwen-image-pe-heretic-5080`. Also the RPC tunnel/guard, plus the Qwen3.8-27B weights (22 GB), which only `qwen3.8-27b-pooled` used.
- **Duplicate and unused image files:** `flux-uncensored-merged` (renders the same as `flux-lustly`) and the Z-Image Turbo files (no Open WebUI model uses them).
- **Open WebUI data:** users, chats, files, memories and knowledge. Also the `ssh` MCP tool server (a root-shell risk) and every stored secret.
- **Services specific to ubusrv:** ai-feed (the hawk board), the interview-copilot service (its two model presets *are* included), clear-ai-history, and everything that isn't AI (Frigate, meshes, AWX…).
- **Client configs:** Continue and Cline on DESKTOP1 still point at ubusrv. Change their base URL to use the new box.

## Requirements

- Ubuntu 24.04 or 26.04, x86_64.
- An NVIDIA GPU with driver ≥ 570. If no driver is working, the script offers to install one with `ubuntu-drivers`; reboot and run it again afterwards.
- About **530 GB free under /opt** for everything (511 GB of weights + ~21 GB of software), plus ~30 GB under /var/lib/docker for images. `--skip` / `--only` cut this down.
- 16 GB VRAM and 30 GB RAM match ubusrv. Less still works, but the big models spill to the CPU and run slowly, and some won't load. `--check` warns about this.
- Internet access to Hugging Face, GitHub, PyPI, download.pytorch.org, ghcr.io and Docker Hub. At ubusrv's ~85 MB/s, the weights take about 2 hours.

## Options

| Option | |
|---|---|
| `--only llama,owui` / `--skip h3,cad` | choose components (`llama comfyui h3 owui cad`) |
| `--seed-from ubusrv` | copy weight files from a machine that has them first (rsync over ssh, run as the user who ran sudo, so that user needs ssh access to it). Hugging Face fills any gaps, and every copied file is still sha256-checked. Useful if a repo has been taken down. |
| `--jobs N` | parallel downloads (default 3) |
| `--no-models` | software only; run again without it to fetch the weights |
| `--yes` | don't stop to ask (driver install, warnings) |
| `--owui-reimport` | push the Open WebUI settings, pipes and tool again (normally done once) |

Environment: `OWUI_ADMIN_EMAIL` + `OWUI_ADMIN_PASSWORD` (+ `OWUI_ADMIN_NAME`) create the Open WebUI admin without the browser. Pass them through sudo: `sudo OWUI_ADMIN_EMAIL=… OWUI_ADMIN_PASSWORD=… ./install.sh`. `CAD_PUBLIC_URL` sets the address used in CAD preview/download links (default `http://<this machine's IP>:8770`). `HF_TOKEN` is only needed for gated repos, and none are gated today.

## What happens, in order

1. Preflight: GPU, driver, RAM, ports, disk.
2. Base packages; Docker and the Compose plugin if missing.
3. `--seed-from`: rsync of missing weight files.
4. Software for each component; each service starts right away.
5. Open WebUI: **the script pauses** until you create the admin account at `http://<ip>:8080` (the first account becomes the admin), then imports the settings, pipes, tool and models and restarts the container.
6. Weights: llama.cpp first, then ComfyUI, then H3. A model works as soon as its files have landed. The router lists all 33 presets from the start.
7. Status table of every service, plus how much data is still missing.

Re-running is safe at any point. Finished steps are skipped, verified files aren't hashed again, and interrupted downloads resume. Changed config files are backed up as `*.bak-<date>-pre-replicate`. Everything is logged to `/var/log/ai-stack-replicate.log`.

## Afterwards

- Open WebUI `http://<ip>:8080`, router `http://<ip>:8081/v1`, ComfyUI `http://<ip>:8188`, CAD `http://<ip>:8770`.
- Visibility matches ubusrv. Router presets and the pipe models are admin-only; only gemma3-12b, gemma4-12b and Aria are granted to all users.
- Logs: `journalctl -u llama-server` / `comfyui` / `h3-video`, `docker logs open-webui` / `cad-mcp`.
- Add a model the same way as on ubusrv: edit `/opt/llama.cpp/models.ini`, then run `curl "localhost:8081/models?reload=1"`.

## Keeping the copy current

The payload is a snapshot of ubusrv. After changing ubusrv (new model, pipe update…):

1. For new weight files, add a line to `manifests/sources.txt` (component, destination, repo, path, optional revision).
2. Run `./export-payload.sh` on any machine with ssh access to ubusrv (Git Bash on DESKTOP1 works). It pulls models.ini (filtering out pooled presets again), the pipes, tool, settings, custom nodes and cad-mcp source. It then rebuilds `models.tsv` from Hugging Face and checks it against ubusrv's files. It stops if models.ini uses a file that isn't in `sources.txt`.
3. Re-run `install.sh` on the new machine, with `--owui-reimport` if pipes, tools or settings changed.

## Layout

```
install.sh              the installer (run on the new machine as root)
export-payload.sh       refresh payload/ + manifests/ from ubusrv
manifests/sources.txt   where each weight file comes from (hand-maintained)
manifests/models.tsv    generated: pinned commit, sha256, size per file
payload/                generated snapshot of ubusrv: filtered models.ini, chat template, ComfyUI nodes/workflows/
                        package lock, h3 server + settings, Open WebUI export + pipes/tool, cad-mcp source, versions.env
files/                  service units, sd.cpp CUDA build script, vision-tower extractor (hand-maintained)
tools/                  downloader, Open WebUI importer/exporter, models.ini filter, manifest builder
```

## What was tested (2026-12-03, on ubusrv, without touching its services)

- The filtered models.ini, loaded by the same llama.cpp build on a spare port (no model loaded), gives 33 presets. A preset whose file is missing doesn't stop the router.
- All 81 manifest entries resolve on Hugging Face at their pinned commits, with sizes equal to ubusrv's files.
- The downloader: kill and resume, skipping verified files on re-run, and finding and re-fetching a corrupted file. Downloaded files are byte-identical to ubusrv's.
- The vision-tower extract is byte-identical to ubusrv's file.
- The Open WebUI import, run twice on a throwaway container of the same image: 3 pipes active, the tool with 10 functions, Aria, public grants and 90 settings.
- `install.sh --check` on ubusrv; shellcheck is clean.

**Not run yet:** a complete install on a fresh machine (the ComfyUI venv build, the sd.cpp compile, the Docker installs and the full downloads). The first real run is the end-to-end test.
