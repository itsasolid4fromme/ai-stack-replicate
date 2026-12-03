#!/usr/bin/env bash
# ai-stack-replicate: build a copy of ubusrv's local-AI stack on another Ubuntu machine with an NVIDIA GPU.
# GPU pooling (the "-pooled" presets and the RPC worker on DESKTOP1) is left out.
#
#   llama    llama.cpp router on :8081 (same build, 33 presets, 45 GGUF files, 337 GB)
#   comfyui  ComfyUI 0.45.3 on :8188 + the Open WebUI image models (141 GB)
#   h3       MiniMax-H3 text-to-video job server on 127.0.0.1:8190 (sd.cpp built here for this GPU, 33 GB)
#   owui     Open WebUI on :8080: same image, settings, image/video/3D pipes, Network & DNS tool, "Aria" model
#   cad      CAD MCP server (OpenSCAD) on :8770, registered in Open WebUI
#
#   sudo ./install.sh [options]
#     --only LIST       install just these components (comma-separated)
#     --skip LIST       leave these components out
#     --seed-from HOST  copy weight files from an existing server first (rsync over ssh as the user who ran sudo,
#                       same paths), e.g. --seed-from ubusrv; whatever it can't supply comes from Hugging Face
#     --jobs N          parallel downloads (default 3)
#     --no-models       software only; run again without it to fetch the weights
#     --check           preflight checks and download plan only; changes nothing
#     --yes             don't stop to ask (NVIDIA driver install, warnings)
#     --owui-reimport   apply the Open WebUI settings/pipes/tools again (normally done once)
#   Environment:
#     OWUI_ADMIN_EMAIL, OWUI_ADMIN_PASSWORD [, OWUI_ADMIN_NAME]  create the Open WebUI admin without the browser
#     CAD_PUBLIC_URL   address clients use for CAD previews/downloads (default http://<this machine's IP>:8770)
#     HF_TOKEN         Hugging Face token (only for gated repos; none of the current ones are)
#
# Safe to re-run: finished steps and verified downloads are skipped, and interrupted downloads resume.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
ALL="llama comfyui h3 owui cad"
ONLY="" SKIP="" SEED="" JOBS=3 NO_MODELS=0 CHECK=0 YES=0 OWUI_REIMPORT=0
while [ $# -gt 0 ]; do
  case "$1" in
    --only) ONLY=${2//,/ }; shift 2;;
    --skip) SKIP=${2//,/ }; shift 2;;
    --seed-from) SEED=$2; shift 2;;
    --jobs) JOBS=$2; shift 2;;
    --no-models) NO_MODELS=1; shift;;
    --check) CHECK=1; shift;;
    --yes|-y) YES=1; shift;;
    --owui-reimport) OWUI_REIMPORT=1; shift;;
    -h|--help) awk 'NR > 1 && /^#/ {sub(/^# ?/, ""); print; next} NR > 1 {exit}' "$0"; exit 0;;
    *) echo "unknown option: $1 (see --help)"; exit 2;;
  esac
done

# pinned tool versions (same as ubusrv where it has them)
UV_VERSION=0.13.12
UV_SHA256=0bc2e0afabc7791518b20545e54bc5dec8c401b4063ce4b5060133a73210f8ee
COMPOSE_VERSION=v5.5.1
COMPOSE_SHA256=db1889184726840f75c4f9c001048430d4f25b3be3cb084d3ddd762bc0aed576
CUDA_BUILD_IMAGE=nvidia/cuda:12.9.1-devel-ubuntu24.04@sha256:020bc241a628776338f4d4053fed4c38f6f7f3d7eb5919fecb8de313bb8ba47c
# commits, image digest, llama.cpp release assets: written by export-payload.sh
# shellcheck source=payload/versions.env
. "$HERE/payload/versions.env"
MANIFEST=$HERE/manifests/models.tsv
STATE=/var/lib/ai-stack-replicate
OWUI_DATA=/app/backend/data

say()  { printf '\n\033[1m== %s\033[0m\n' "$*"; }
info() { printf '   %s\n' "$*"; }
warn() { printf '\033[33m!! %s\033[0m\n' "$*"; WARNINGS+=("$*"); }
die()  { printf '\033[31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }
WARNINGS=()
want() { # is component $1 selected?
  local c=$1
  if [ -n "$ONLY" ]; then [[ " $ONLY " == *" $c "* ]] || return 1; fi
  [[ " $SKIP " != *" $c "* ]]
}
confirm() { # question
  [ "$YES" = 1 ] && return 0
  [ -t 0 ] || die "$1 (no terminal to ask; re-run with --yes)"
  read -r -p "$1 [y/N] " a; [[ "$a" == [yY]* ]]
}
wait_http() { # url seconds
  local i
  for ((i = 0; i < $2; i += 2)); do curl -sf -o /dev/null "$1" && return 0; sleep 2; done
  return 1
}
fetch_file() { # url dest sha256
  if [ -f "$2" ] && echo "$3  $2" | sha256sum -c --status; then return 0; fi
  info "download $(basename "$2")"
  curl -fL --retry 5 --retry-delay 5 -sS -o "$2.part" "$1"
  echo "$3  $2.part" | sha256sum -c --status || { rm -f "$2.part"; die "sha256 mismatch for $1"; }
  mv "$2.part" "$2"
}
CHANGED=0
put_file() { # src dest mode [user:group] -- installs src, keeping a dated backup of a different existing file
  if [ -f "$2" ] && cmp -s "$1" "$2"; then return 0; fi
  [ -f "$2" ] && cp -a "$2" "$2.bak-$(date +%Y%m%d-%H%M)-pre-replicate"
  install -D -m "$3" "$1" "$2"
  [ -n "${4:-}" ] && chown "$4" "$2"
  CHANGED=1
}
start_service() { # name -- enable, and (re)start if its files changed or it isn't running
  systemctl daemon-reload
  systemctl enable -q "$1"
  if [ "$CHANGED" = 1 ] || ! systemctl is-active -q "$1"; then systemctl restart "$1"; fi
  CHANGED=0
}
ensure_user() { # name home [extra groups]
  id "$1" >/dev/null 2>&1 && return 0
  useradd --system --home-dir "$2" --no-create-home --shell /usr/sbin/nologin "$1"
  local g; for g in ${3:-}; do getent group "$g" >/dev/null && usermod -aG "$g" "$1"; done
  return 0
}
git_at() { # repo-url dir commit
  [ -d "$2/.git" ] || git clone -q "$1" "$2"
  if ! git -C "$2" -c safe.directory='*' cat-file -e "$3^{commit}" 2>/dev/null; then git -C "$2" -c safe.directory='*' fetch -q origin; fi
  git -C "$2" -c safe.directory='*' -c advice.detachedHead=false checkout -q "$3"
}
host_ip() { ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "src") print $(i + 1)}'; }
weights() { # component owner
  [ "$NO_MODELS" = 1 ] && { info "--no-models: skipping the $1 weights"; return 0; }
  python3 "$HERE/tools/fetch_models.py" "$MANIFEST" --component "$1" --jobs "$JOBS" --owner "$1=$2"
}

# ---------------------------------------------------------------------------------------------------- preflight
[ "$(id -u)" = 0 ] || die "run as root: sudo $0 $*"
SELECTED=""; for c in $ALL; do want "$c" && SELECTED="$SELECTED $c"; done
[ -n "$SELECTED" ] || die "nothing selected"
if [ "$CHECK" = 0 ]; then
  mkdir -p "$STATE"
  exec > >(tee -a /var/log/ai-stack-replicate.log) 2>&1
fi
say "ai-stack-replicate $(date -Is): components:$SELECTED"
[ -z "${TMUX:-}${STY:-}" ] && [ "$CHECK" = 0 ] && info "tip: the downloads take hours; run this inside tmux or screen so a dropped ssh session doesn't stop it"

. /etc/os-release
[ "${ID:-}" = ubuntu ] || warn "built for Ubuntu (24.04/26.04); this is ${PRETTY_NAME:-unknown}"
[ "$(uname -m)" = x86_64 ] || die "x86_64 only (the llama.cpp CUDA build and the PyTorch wheels are x86_64)"
command -v python3 >/dev/null || { apt-get update -q && apt-get install -y -q python3; }

if ! nvidia-smi >/dev/null 2>&1; then
  if grep -qiE '(vga|3d).*nvidia' <<<"$(lspci 2>/dev/null)"; then
    [ "$CHECK" = 1 ] && die "NVIDIA GPU found but no working driver (nvidia-smi fails)"
    confirm "No NVIDIA driver is working. Install the recommended one with ubuntu-drivers now?" || die "install an NVIDIA driver (>= 570), reboot, and run this again"
    apt-get update -q && apt-get install -y -q ubuntu-drivers-common && ubuntu-drivers install
    say "NVIDIA driver installed. Reboot, then run this script again."; exit 0
  fi
  die "no NVIDIA GPU found: llama.cpp, ComfyUI and h3 here are CUDA builds"
fi
IFS=, read -r GPU_NAME GPU_MIB GPU_CC DRIVER < <(nvidia-smi --query-gpu=name,memory.total,compute_cap,driver_version --format=csv,noheader,nounits | head -1 | sed 's/, /,/g')
RAM_GB=$(awk '/MemTotal/ {printf "%d", $2 / 1048576}' /proc/meminfo)
info "GPU: $GPU_NAME, $(((GPU_MIB + 512) / 1024)) GB VRAM, compute $GPU_CC, driver $DRIVER; RAM ${RAM_GB} GB; $(nproc) CPUs"
[ "${DRIVER%%.*}" -ge 570 ] || warn "driver $DRIVER is too old for the CUDA 12.8 builds used here (llama.cpp, PyTorch cu128): need >= 570"
[ "$GPU_MIB" -ge 15000 ] || warn "presets were tuned on a 16 GB GPU; with $((GPU_MIB / 1024)) GB the big models spill to CPU (slow) and some may not load"
[ "$RAM_GB" -ge 30 ] || warn "ubusrv has 30 GB RAM; with ${RAM_GB} GB the MoE models that spill experts to RAM (qwen3-coder-next, 30B coders) and h3 video may not fit"
if [ "$(nvidia-smi --query-gpu=name --format=csv,noheader | wc -l)" -gt 1 ]; then
  info "more than one GPU: llama.cpp splits big models across them on its own; ComfyUI and h3 use the first"
fi

for p in 8081:llama 8188:comfyui 8190:h3 8080:owui 8770:cad; do
  want "${p#*:}" || continue
  l=$(ss -Hltnp "sport = :${p%%:*}" 2>/dev/null)
  if [ -n "$l" ] && ! grep -qE 'llama-server|python|docker-proxy|uvicorn' <<<"$l"; then
    warn "port ${p%%:*} (${p#*:}) is already used by something else: $(awk '{print $NF}' <<<"$l" | head -1)"
  fi
done

# disk: weights still to download + software (venv, docker images, CUDA build image)
need=0
WCOMPS=$(for c in llama comfyui h3; do want "$c" && printf '%s,' "$c"; done)
[ -n "$WCOMPS" ] && [ "$NO_MODELS" = 0 ] && need=$(python3 "$HERE/tools/fetch_models.py" "$MANIFEST" --component "${WCOMPS%,}" --plan)
sw=0; want llama && sw=$((sw + 3)); want comfyui && sw=$((sw + 15)); want h3 && sw=$((sw + 3))
mkdir -p /opt
avail=$(df -B1 --output=avail /opt | tail -1)
info "disk /opt: $((avail / 1000000000)) GB free; needs ~$(( (need / 1000000000) + sw )) GB (weights $((need / 1000000000)) GB + software ${sw} GB)"
[ "$avail" -gt $((need + sw * 1000000000)) ] || die "not enough space on the filesystem holding /opt"
if want h3 || want owui || want cad; then
  droot=/var/lib/docker; [ -d "$droot" ] || droot=/var/lib
  davail=$(df -B1 --output=avail "$droot" | tail -1)
  [ "$davail" -gt 30000000000 ] || warn "docker images need ~30 GB under $droot (CUDA build image ~10 GB, Open WebUI ~5 GB); $((davail / 1000000000)) GB free"
fi
if [ "$CHECK" = 1 ]; then
  say "check done (nothing changed)"; [ ${#WARNINGS[@]} -eq 0 ] || printf '   warning: %s\n' "${WARNINGS[@]}"; exit 0
fi
if [ ${#WARNINGS[@]} -gt 0 ]; then confirm "Continue despite the warnings above?" || exit 1; fi

# ---------------------------------------------------------------------------------------------------- base packages
say "base packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q --no-install-recommends ca-certificates curl git python3 rsync openssl pciutils iproute2 >/dev/null
want h3 && apt-get install -y -q --no-install-recommends ffmpeg >/dev/null
if want h3 || want owui || want cad; then
  command -v docker >/dev/null || apt-get install -y -q docker.io >/dev/null
  systemctl enable -q --now docker
  if ! docker compose version >/dev/null 2>&1; then
    install -d /usr/local/lib/docker/cli-plugins
    fetch_file "https://github.com/docker/compose/releases/download/$COMPOSE_VERSION/docker-compose-linux-x86_64" \
      /usr/local/lib/docker/cli-plugins/docker-compose "$COMPOSE_SHA256"
    chmod 755 /usr/local/lib/docker/cli-plugins/docker-compose
  fi
  info "$(docker --version), $(docker compose version | head -1)"
fi

# ---------------------------------------------------------------------------------------------------- seed weights
if [ -n "$SEED" ] && [ "$NO_MODELS" = 0 ] && [ -n "$WCOMPS" ]; then
  say "copying weight files from $SEED (rsync); Hugging Face fills any gaps"
  list=$(mktemp); n=$(python3 "$HERE/tools/fetch_models.py" "$MANIFEST" --component "${WCOMPS%,}" --missing-list "$list")
  if [ "$n" -gt 0 ]; then
    RUSER=${SUDO_USER:-root}
    SEEDDIR=/opt/.ai-stack-seed
    install -d -o "$RUSER" "$SEEDDIR"; chmod 644 "$list"
    info "$n files; running rsync as $RUSER"
    sudo -u "$RUSER" rsync -a --partial --info=progress2 --no-owner --no-group --files-from="$list" "$SEED:/" "$SEEDDIR/" \
      || warn "rsync from $SEED did not finish (exit $?); the rest comes from Hugging Face"
    while read -r rel; do
      [ -f "$SEEDDIR/$rel" ] || continue
      install -d "$(dirname "/$rel")"; mv -f "$SEEDDIR/$rel" "/$rel"; chown root:root "/$rel"; chmod 644 "/$rel"
    done < "$list"
    rm -rf "$SEEDDIR"
  else
    info "nothing missing"
  fi
  rm -f "$list"
fi

# ---------------------------------------------------------------------------------------------------- llama.cpp
install_llama() {
  say "llama.cpp $LLAMA_BUILD router"
  ensure_user llama /opt/llama.cpp
  install -d -m 755 /opt/llama.cpp /opt/llama.cpp/dl /opt/llama.cpp/models /opt/llama.cpp/scripts
  install -d -o llama -g llama /opt/llama.cpp/cache
  local rel=https://github.com/ggml-org/llama.cpp/releases/download/$LLAMA_BUILD
  fetch_file "$rel/$LLAMA_ASSET" "/opt/llama.cpp/dl/$LLAMA_ASSET" "$LLAMA_SHA256"
  fetch_file "$rel/$LLAMA_CUDART_ASSET" "/opt/llama.cpp/dl/$LLAMA_CUDART_ASSET" "$LLAMA_CUDART_SHA256"
  if [ ! -x "/opt/llama.cpp/$LLAMA_BUILD/llama-server" ]; then
    local t; t=$(mktemp -d)
    tar xzf "/opt/llama.cpp/dl/$LLAMA_ASSET" -C "$t"; tar xzf "/opt/llama.cpp/dl/$LLAMA_CUDART_ASSET" -C "$t"
    install -d "/opt/llama.cpp/$LLAMA_BUILD"
    cp -a "$t"/llama-*/. "/opt/llama.cpp/$LLAMA_BUILD/"; cp -a "$t"/cudart-*/. "/opt/llama.cpp/$LLAMA_BUILD/"
    rm -rf "$t"; CHANGED=1
  fi
  [ "$(readlink /opt/llama.cpp/current)" = "/opt/llama.cpp/$LLAMA_BUILD" ] || { ln -sfn "/opt/llama.cpp/$LLAMA_BUILD" /opt/llama.cpp/current; CHANGED=1; }
  put_file "$HERE/payload/llama/models.ini" /opt/llama.cpp/models.ini 644
  put_file "$HERE/payload/llama/qwythos-v3-chat-template.jinja" /opt/llama.cpp/models/qwythos-9b-mythos-heretic/qwythos-v3-chat-template.jinja 644
  put_file "$HERE/payload/llama/llm_check.py" /opt/llama.cpp/scripts/llm_check.py 644
  put_file "$HERE/files/llama-server.service" /etc/systemd/system/llama-server.service 644
  start_service llama-server   # starts fine before the weights are here; a preset works once its files are
  wait_http http://127.0.0.1:8081/health 60 || die "llama-server did not come up: journalctl -u llama-server"
  info "router up: $(curl -s localhost:8081/models | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["data"]))') presets"
}

# ---------------------------------------------------------------------------------------------------- ComfyUI
install_comfyui() {
  say "ComfyUI ($COMFYUI_COMMIT)"
  ensure_user comfyui /opt/comfyui "video render"
  install -d -o comfyui -g comfyui /opt/comfyui
  if ! grep -q "^uv $UV_VERSION" <<<"$(/usr/local/bin/uv --version 2>/dev/null)"; then
    local t; t=$(mktemp -d)
    fetch_file "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-x86_64-unknown-linux-gnu.tar.gz" "$t/uv.tgz" "$UV_SHA256"
    tar xzf "$t/uv.tgz" -C "$t"; install -m 755 "$t"/uv-x86_64-unknown-linux-gnu/uv "$t"/uv-x86_64-unknown-linux-gnu/uvx /usr/local/bin/
    rm -rf "$t"
  fi
  git_at https://github.com/comfyanonymous/ComfyUI /opt/comfyui/ComfyUI "$COMFYUI_COMMIT"
  export UV_PYTHON_INSTALL_DIR=/opt/comfyui/python UV_CACHE_DIR=/var/cache/ai-stack-replicate/uv
  if [ ! -x /opt/comfyui/venv/bin/python ]; then
    uv python install -q "$COMFYUI_PYTHON"
    uv venv -q --python "$COMFYUI_PYTHON" --python-preference only-managed /opt/comfyui/venv
  fi
  info "Python packages (PyTorch $(grep -m1 '^torch==' "$HERE/payload/comfyui/requirements.lock" | cut -d= -f3), ~8 GB the first time)"
  uv pip install -q --python /opt/comfyui/venv/bin/python -r "$HERE/payload/comfyui/requirements.lock" \
    --extra-index-url https://download.pytorch.org/whl/cu128 --index-strategy unsafe-best-match
  git_at https://github.com/city96/ComfyUI-GGUF /opt/comfyui/ComfyUI/custom_nodes/ComfyUI-GGUF "$COMFYUI_GGUF_COMMIT"
  local f; for f in "$HERE"/payload/comfyui/custom_nodes/*.py; do
    put_file "$f" "/opt/comfyui/ComfyUI/custom_nodes/$(basename "$f")" 644
  done
  put_file "$HERE/files/extract_qwen3vl_vision.py" /opt/comfyui/extract_qwen3vl_vision.py 644
  chown -R comfyui:comfyui /opt/comfyui/ComfyUI /opt/comfyui/venv /opt/comfyui/python
  put_file "$HERE/files/comfyui.service" /etc/systemd/system/comfyui.service 644
  rm -f /etc/systemd/system/comfyui.service.d/ram.conf  # its flag is in the unit itself here
  start_service comfyui
  wait_http http://127.0.0.1:8188/system_stats 180 || die "ComfyUI did not come up: journalctl -u comfyui"
  info "ComfyUI up"
}
comfyui_derived() { # files built from downloaded ones
  local src=/opt/comfyui/ComfyUI/models/text_encoders/qwen3vl_8b_int8_convrot.safetensors
  local out=/opt/comfyui/ComfyUI/models/text_encoders/qwen3vl_8b_vision_bf16.safetensors
  local sha; sha=$(awk -F'\t' -v d="$out" '$2 == d {print $6}' "$MANIFEST")
  if [ -f "$out" ] && echo "$sha  $out" | sha256sum -c --status; then return 0; fi
  [ -f "$src" ] || { warn "can't build $(basename "$out") yet: $(basename "$src") is missing"; return 0; }
  info "extracting the Qwen3-VL vision tower for the qwen-image-turbo model"
  sudo -u comfyui /opt/comfyui/venv/bin/python -I /opt/comfyui/extract_qwen3vl_vision.py "$src" "$out.part"
  echo "$sha  $out.part" | sha256sum -c --status || { rm -f "$out.part"; die "$(basename "$out") came out different from ubusrv's"; }
  mv "$out.part" "$out"
}

# ---------------------------------------------------------------------------------------------------- MiniMax-H3 video
install_h3() {
  say "MiniMax-H3 video: stable-diffusion.cpp ($SDCPP_COMMIT) built for compute $GPU_CC"
  ensure_user sdcpp /opt/sdcpp "video render"
  install -d -m 755 /opt/sdcpp /opt/sdcpp/src /opt/sdcpp/models /opt/sdcpp/h3-video
  local src=/opt/sdcpp/src/stable-diffusion.cpp arch=${GPU_CC//./}
  local out=/opt/sdcpp/sd-${SDCPP_COMMIT:0:7}-cuda-sm$arch
  if [ ! -x "$out/sd-cli" ]; then
    git_at https://github.com/leejet/stable-diffusion.cpp "$src" "$SDCPP_COMMIT"
    git -C "$src" -c safe.directory='*' submodule update -q --init --recursive
    info "compiling in $CUDA_BUILD_IMAGE (about 10 min)"
    docker run --rm -e CUDA_ARCH="$arch" -e JOBS="$(nproc)" -e OWNER=0:0 \
      -v "$src:/src" -v "$out:/out" -v "$HERE/files/build-sdcpp-cuda.sh:/build.sh:ro" "$CUDA_BUILD_IMAGE" bash /build.sh
    [ -x "$out/sd-cli" ] || die "sd.cpp build failed"
    CHANGED=1
  fi
  [ "$(readlink /opt/sdcpp/current)" = "$out" ] || { ln -sfn "$out" /opt/sdcpp/current; CHANGED=1; }
  put_file "$HERE/payload/h3/h3_video_server.py" /opt/sdcpp/h3-video/h3_video_server.py 644
  put_file "$HERE/payload/h3/h3-video.default" /etc/default/h3-video 644
  put_file "$HERE/files/h3-video.service" /etc/systemd/system/h3-video.service 644
  start_service h3-video
  wait_http http://127.0.0.1:8190/health 30 || die "h3-video did not come up: journalctl -u h3-video"
  info "h3-video up"
}

# ---------------------------------------------------------------------------------------------------- Open WebUI
owui_sql() { docker exec open-webui python3 -c "import sqlite3,sys; print(sqlite3.connect('$OWUI_DATA/webui.db').execute(sys.argv[1]).fetchone()[0])" "$1" 2>/dev/null || echo 0; }
install_owui() {
  say "Open WebUI ($OWUI_IMAGE)"
  if ! docker container inspect open-webui >/dev/null 2>&1; then
    docker run -d --name open-webui --network host -v open-webui:$OWUI_DATA --restart unless-stopped "$OWUI_IMAGE" >/dev/null
  fi
  docker start open-webui >/dev/null
  info "waiting for Open WebUI to start (first start downloads its embedding models, a few minutes)"
  wait_http http://127.0.0.1:8080/health 900 || die "Open WebUI did not come up: docker logs open-webui"
  docker exec open-webui mkdir -p $OWUI_DATA/comfyui-workflows
  docker cp "$HERE/payload/comfyui/workflows/." open-webui:$OWUI_DATA/comfyui-workflows/
  local ip; ip=$(host_ip)
  if [ "$(owui_sql "select count(*) from user where role = 'admin'")" = 0 ]; then
    if [ -n "${OWUI_ADMIN_EMAIL:-}" ] && [ -n "${OWUI_ADMIN_PASSWORD:-}" ]; then
      python3 - <<'EOF' || die "creating the Open WebUI admin failed"
import json, os, urllib.request
body = {"name": os.environ.get("OWUI_ADMIN_NAME", "Admin"), "email": os.environ["OWUI_ADMIN_EMAIL"],
        "password": os.environ["OWUI_ADMIN_PASSWORD"]}
req = urllib.request.Request("http://127.0.0.1:8080/api/v1/auths/signup", data=json.dumps(body).encode(),
                             headers={"Content-Type": "application/json"})
print("   admin created:", json.load(urllib.request.urlopen(req, timeout=60)).get("role"))
EOF
    else
      say "ACTION NEEDED: open http://${ip:-this-machine}:8080 and create the Open WebUI admin account (the first account is the admin)"
      info "waiting for it (up to 2 hours); the install continues by itself afterwards"
      local i; for ((i = 0; i < 1440; i++)); do [ "$(owui_sql "select count(*) from user where role = 'admin'")" != 0 ] && break; sleep 5; done
      [ "$(owui_sql "select count(*) from user where role = 'admin'")" != 0 ] || die "no admin account yet; run again when there is one (--only owui,cad)"
    fi
  fi
  if [ -f "$STATE/owui-imported" ] && [ "$OWUI_REIMPORT" = 0 ]; then
    info "settings/pipes/tools were imported before ($(cat "$STATE/owui-imported")); --owui-reimport applies them again"
  else
    local t; t=$(mktemp -d)
    cp -R "$HERE/payload/owui/." "$t/"; cp "$HERE/tools/owui_import.py" "$t/"
    sed -i "s/\bubusrv\b/$(hostname -s)/g" "$t/tools/network_dns_tools.py" "$t/functions/minimax_h3_video.py"
    docker exec open-webui rm -rf /tmp/replicate
    docker cp "$t" open-webui:/tmp/replicate >/dev/null; rm -rf "$t"
    docker exec -w /app/backend -e PYTHONPATH=/app/backend -e WEBUI_SECRET_KEY=installer-process-unused \
      open-webui python3 /tmp/replicate/owui_import.py /tmp/replicate
    docker exec open-webui rm -rf /tmp/replicate
    date -Is > "$STATE/owui-imported"
    docker restart open-webui >/dev/null
    wait_http http://127.0.0.1:8080/health 300 || die "Open WebUI did not come back after the import"
  fi
  info "Open WebUI up"
}

# ---------------------------------------------------------------------------------------------------- CAD MCP
install_cad() {
  say "CAD MCP server (OpenSCAD)"
  install -d -m 755 /opt/cad-mcp
  cp -R "$HERE/payload/cad-mcp/." /opt/cad-mcp/
  if [ ! -f /opt/cad-mcp/.env ]; then
    { cat /opt/cad-mcp/env.template
      echo "CAD_MCP_TOKEN=$(openssl rand -hex 24)"
      echo "CAD_PUBLIC_URL=${CAD_PUBLIC_URL:-http://$(host_ip):8770}"; } > /opt/cad-mcp/.env
    chmod 600 /opt/cad-mcp/.env
  fi
  install -d -o 10770 -g 10770 /opt/cad-mcp/data   # the container runs as uid 10770
  (cd /opt/cad-mcp && docker compose up -d --build --quiet-pull 2>&1 | tail -3)
  wait_http http://127.0.0.1:8770/healthz 120 || die "cad-mcp did not come up: docker logs cad-mcp"
  local db; db="$(docker volume inspect open-webui -f '{{.Mountpoint}}' 2>/dev/null)/webui.db"
  if [ -f "$db" ]; then
    sed -i "s#^DB = .*#DB = \"$db\"#" /opt/cad-mcp/owui_register.py
    python3 /opt/cad-mcp/owui_register.py | sed 's/^/   /'
  else
    warn "Open WebUI isn't installed: cad-mcp runs but isn't registered (later: sudo python3 /opt/cad-mcp/owui_register.py)"
  fi
  info "cad-mcp up ($(grep ^CAD_PUBLIC_URL /opt/cad-mcp/.env | cut -d= -f2))"
}

# ---------------------------------------------------------------------------------------------------- run
# software first (quick, and the Open WebUI admin step needs you near the start), then the long downloads
# (plain "if", not "want x && install_x": bash ignores set -e inside a function called from an && list)
if want llama;   then install_llama;   fi
if want comfyui; then install_comfyui; fi
if want h3;      then install_h3;      fi
if want owui;    then install_owui;    fi
if want cad;     then install_cad;     fi

if want llama; then say "llama.cpp weights"; weights llama root:root || warn "some llama.cpp weights failed; run again to resume"; fi
if want comfyui; then
  say "ComfyUI weights"; weights comfyui comfyui:comfyui || warn "some ComfyUI weights failed; run again to resume"
  if [ "$NO_MODELS" = 0 ]; then comfyui_derived; fi
fi
if want h3; then say "MiniMax-H3 weights"; weights h3 root:root || warn "some MiniMax-H3 weights failed; run again to resume"; fi

# ---------------------------------------------------------------------------------------------------- summary
say "status"
ip=$(host_ip)
check() { if curl -sf -o /dev/null "$2"; then info "OK    $1"; else info "DOWN  $1"; fi; }
want llama   && check "llama.cpp router   http://$ip:8081/v1  ($(curl -s localhost:8081/models | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["data"]))' 2>/dev/null) presets)" http://127.0.0.1:8081/health
want comfyui && check "ComfyUI            http://$ip:8188" http://127.0.0.1:8188/system_stats
want h3      && check "h3-video           127.0.0.1:8190 (local only)" http://127.0.0.1:8190/health
want owui    && check "Open WebUI         http://$ip:8080" http://127.0.0.1:8080/health
want cad     && check "CAD MCP            http://$ip:8770" http://127.0.0.1:8770/healthz
if [ "$NO_MODELS" = 0 ] && [ -n "$WCOMPS" ]; then
  left=$(python3 "$HERE/tools/fetch_models.py" "$MANIFEST" --component "${WCOMPS%,}" --plan)
  [ "$left" = 0 ] && info "all weight files present and verified" || info "$((left / 1000000000)) GB of weights still missing: run this again to resume"
fi
[ ${#WARNINGS[@]} -eq 0 ] || { echo; printf '   warning: %s\n' "${WARNINGS[@]}"; }
info "log: /var/log/ai-stack-replicate.log"
