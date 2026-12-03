# CAD MCP server: OpenSCAD nightly (Manifold backend, headless EGL rendering) + MCP streamable HTTP.
# openscad/openscad:dev = OpenSCAD 2026.11.23 (git f70e4915a), Debian 13 trixie.
FROM openscad/openscad:dev@sha256:a1e72647c652a76804a7baea44d5dfc444c1047fd77832336119cb1d70b6edc4

ARG BOSL2_REF=1351a9f7e5f30a95228e580d167fd4f2e184ad2c
ARG MCAD_REF=bd0a7ba3f042bfbced5ca1894b236cea08904e26
ARG THREE_VERSION=0.187.0
ARG THREE_SHA512=Qiu7R+Cmh8CstZsY1uJOSWnVlfo7ZtNLV7mF8Jltk3LB3AtDu9cRZlcnRKkAk8Y4z6KKw35z7Y7Urd7jWY8etA==

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv ca-certificates curl git \
        fonts-liberation2 fonts-dejavu-core fontconfig \
 && rm -rf /var/lib/apt/lists/* \
 && fc-cache -f >/dev/null

COPY requirements.txt /app/requirements.txt
RUN python3 -m venv /venv \
 && /venv/bin/pip install --no-cache-dir -q -r /app/requirements.txt \
 && /venv/bin/pip freeze > /app/requirements.lock

# OpenSCAD libraries, pinned to commits
RUN set -e; L=/usr/local/share/openscad/libraries; mkdir -p "$L"; \
    git clone -q https://github.com/BelfrySCAD/BOSL2.git "$L/BOSL2"; git -C "$L/BOSL2" checkout -q "$BOSL2_REF"; \
    git clone -q https://github.com/openscad/MCAD.git "$L/MCAD"; git -C "$L/MCAD" checkout -q "$MCAD_REF"; \
    rm -rf "$L/BOSL2/.git" "$L/MCAD/.git" "$L/BOSL2/tests" "$L/BOSL2/examples" "$L/BOSL2/images"; \
    printf 'BOSL2 %s\nMCAD %s\nthree %s\n' "$BOSL2_REF" "$MCAD_REF" "$THREE_VERSION" > /app/versions.txt

# three.js for the browser viewer (npm tarball, sha512 checked against the registry's integrity value)
RUN set -e; cd /tmp; curl -fsSLo three.tgz "https://registry.npmjs.org/three/-/three-${THREE_VERSION}.tgz"; \
    python3 -c "import hashlib,base64,sys; d=open('three.tgz','rb').read(); ok=base64.b64encode(hashlib.sha512(d).digest()).decode()=='${THREE_SHA512}'; sys.exit(0 if ok else 'three.js checksum mismatch')"; \
    tar xzf three.tgz; D=/app/static/three; \
    mkdir -p $D/build $D/examples/jsm/controls $D/examples/jsm/loaders $D/examples/jsm/libs $D/examples/jsm/utils; \
    cp package/build/three.module.js package/build/three.core.js $D/build/; \
    cp package/examples/jsm/controls/OrbitControls.js $D/examples/jsm/controls/; \
    cp package/examples/jsm/loaders/3MFLoader.js package/examples/jsm/loaders/STLLoader.js $D/examples/jsm/loaders/; \
    cp package/examples/jsm/libs/fflate.module.js $D/examples/jsm/libs/; \
    cp package/examples/jsm/utils/BufferGeometryUtils.js $D/examples/jsm/utils/; \
    cp package/LICENSE $D/LICENSE; rm -rf /tmp/package /tmp/three.tgz; \
    python3 -c "import re,pathlib,sys; bad=[(str(f),m) for f in pathlib.Path('$D').rglob('*.js') for m in re.findall(r\"from ['\\\"](\.{1,2}/[^'\\\"]+)['\\\"]\", f.read_text()) if not (f.parent/m).exists()]; sys.exit('missing three.js imports: %s' % bad if bad else 0)"

COPY app /app
RUN useradd --system --uid 10770 --user-group --home-dir /tmp --shell /usr/sbin/nologin cad \
 && mkdir -p /data && chown cad:cad /data \
 && /venv/bin/python -m py_compile /app/server.py

USER cad
ENV OPENSCADPATH=/usr/local/share/openscad/libraries \
    HOME=/tmp \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CAD_DATA_DIR=/data
EXPOSE 8770
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD ["/venv/bin/python", "-c", "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('CAD_PORT','8770'), timeout=4)"]
ENTRYPOINT []
CMD ["/venv/bin/python", "/app/server.py"]
