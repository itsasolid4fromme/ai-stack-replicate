#!/bin/bash
# Runs INSIDE nvidia/cuda:12.9.1-devel-ubuntu24.04 (install.sh starts it): /src = stable-diffusion.cpp checkout,
# /out = install dir. CUDA_ARCH = the GPU's compute capability without the dot (89 = RTX 40xx, 120 = RTX 50xx).
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq && apt-get install -y -qq --no-install-recommends cmake git build-essential ca-certificates >/dev/null
cd /src
cmake -B build-cuda -DCMAKE_BUILD_TYPE=Release -DSD_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES="${CUDA_ARCH}" -DGGML_NATIVE=ON \
      -DCMAKE_BUILD_RPATH="\$ORIGIN" -DCMAKE_BUILD_WITH_INSTALL_RPATH=ON -DCMAKE_INSTALL_RPATH="\$ORIGIN" \
      -DCMAKE_CUDA_FLAGS="-Xcudafe --diag_suppress=177 -Xcudafe --diag_suppress=550" 2>&1 | tail -15
cmake --build build-cuda -j "${JOBS:-8}" --target sd-cli 2>&1 | grep -vE "^\[ *[0-9]+%\] (Building|Linking)" | tail -30
mkdir -p /out
cp -L build-cuda/bin/sd-cli /out/
# bundle the CUDA runtime libs sd-cli links against (the host has only the driver), NCCL included
for l in $(ldd /out/sd-cli | awk '/(cudart|cublas|nccl)/ {print $3}'); do cp -L "$l" /out/; done
chown -R "${OWNER}" /out build-cuda
ldd /out/sd-cli | grep -E "cuda|cublas|nccl|not found" || true
