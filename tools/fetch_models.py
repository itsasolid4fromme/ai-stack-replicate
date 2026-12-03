#!/usr/bin/env python3
"""Download the weight files listed in manifests/models.tsv, pinned to Hugging Face commits, sha256-verified, resumable.
Stdlib + curl. Run as root by install.sh; safe to re-run (verified files are skipped).

  fetch_models.py MANIFEST [--component llama,comfyui,h3] [--jobs 3] [--owner comfyui=comfyui:comfyui]
                  [--plan] [--missing-list FILE]
  --plan           print how many bytes still have to come, then exit
  --missing-list   write the paths still missing (for rsync --files-from), then exit
Files whose repo is "-" are built by install.sh (or copied with --seed-from); they are only checked here.
Set HF_TOKEN for gated repos (none of the current ones are)."""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

STATE = os.environ.get("AI_STACK_STATE", "/var/lib/ai-stack-replicate") + "/verified.json"
_lock = threading.Lock()


def log(msg):
    with _lock:
        print(time.strftime("%H:%M:%S"), msg, flush=True)


def load_manifest(path, comps):
    rows = []
    for line in open(path, encoding="utf-8"):
        if line.startswith("#") or not line.strip():
            continue
        comp, dest, repo, commit, rpath, sha, size = line.rstrip("\n").split("\t")
        if comps and comp not in comps:
            continue
        rows.append(dict(comp=comp, dest=dest, repo=repo, commit=commit, path=rpath, sha=sha, size=int(size)))
    return rows


def load_state():
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    with _lock:
        json.dump(state, open(tmp, "w"), indent=0)
        os.replace(tmp, STATE)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 24), b""):
            h.update(b)
    return h.hexdigest()


def is_good(row, state, hash_if_needed=True):
    """True if dest exists with the right size and sha256 (cached by size+mtime so re-runs don't re-hash)."""
    d = row["dest"]
    try:
        st = os.stat(d)
    except OSError:
        return False
    if st.st_size != row["size"]:
        return False
    key = [st.st_size, st.st_mtime_ns, row["sha"]]
    if state.get(d) == key:
        return True
    if not hash_if_needed:
        return None  # right size, not yet verified
    log(f"VERIFY {d}")
    if sha256(d) == row["sha"]:
        with _lock:
            state[d] = key
        save_state(state)
        return True
    log(f"BAD    {d}: sha256 mismatch, removing")
    os.remove(d)
    return False


def chown(path, owner):
    if owner:
        u, g = owner.split(":")
        shutil.chown(path, u, g)


def fetch(row, state, owner):
    d = row["dest"]
    os.makedirs(os.path.dirname(d), exist_ok=True)
    if owner:
        chown(os.path.dirname(d), owner)
    if is_good(row, state):
        log(f"SKIP   {d} (verified)")
        return True
    if row["repo"] == "-":
        log(f"LATER  {d} is built by install.sh")
        return True
    url = f"https://huggingface.co/{row['repo']}/resolve/{row['commit']}/{urllib.parse.quote(row['path'])}"
    tmp = os.path.join(os.path.dirname(d), "." + os.path.basename(d) + ".part")
    for attempt in (1, 2):
        t0 = time.time()
        have = os.path.getsize(tmp) if os.path.exists(tmp) else 0
        log(f"GET    {row['repo']}/{row['path']} ({row['size']/1e9:.2f} GB{', resuming at %.2f GB' % (have/1e9) if have else ''})")
        cmd = ["curl", "-fL", "-sS", "--retry", "10", "--retry-delay", "10", "--retry-all-errors",
               "-C", "-", "-o", tmp, "-A", "ai-stack-replicate", url]
        if os.environ.get("HF_TOKEN"):
            cmd[1:1] = ["-H", "Authorization: Bearer " + os.environ["HF_TOKEN"]]
        r = subprocess.run(cmd)
        if r.returncode == 33:  # range not satisfiable: .part is complete or junk; check it
            r = subprocess.CompletedProcess(cmd, 0)
        if r.returncode != 0:
            log(f"FAIL   {d}: curl exit {r.returncode}")
            if attempt == 1:
                time.sleep(30)
                continue
            return False
        if os.path.getsize(tmp) == row["size"] and sha256(tmp) == row["sha"]:
            os.chmod(tmp, 0o644)
            chown(tmp, owner)
            os.replace(tmp, d)
            st = os.stat(d)
            with _lock:
                state[d] = [st.st_size, st.st_mtime_ns, row["sha"]]
            save_state(state)
            mb = (row["size"] - have) / 1e6 / max(1, time.time() - t0)
            log(f"OK     {d} ({mb:.0f} MB/s, sha256 verified)")
            return True
        log(f"BAD    {d}: size/sha256 mismatch after download, starting over")
        os.remove(tmp)
    return False


def progress(rows, stop, total_todo):
    """Every 60 s: bytes landed so far (finished files + .part files)."""
    t0, start = time.time(), None
    while not stop.wait(60):
        done = 0
        for r in rows:
            d = r["dest"]
            tmp = os.path.join(os.path.dirname(d), "." + os.path.basename(d) + ".part")
            for p in (d, tmp):
                if os.path.exists(p):
                    done += os.path.getsize(p)
        if start is None:
            start = done
        rate = (done - start) / max(1, time.time() - t0)
        left = max(0, total_todo - (done - start))
        eta = f", ~{left / rate / 60:.0f} min left" if rate > 0 else ""
        log(f"...... {done/1e9:.0f} of {sum(r['size'] for r in rows)/1e9:.0f} GB on disk, {rate/1e6:.0f} MB/s{eta}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("manifest")
    ap.add_argument("--component", default="")
    ap.add_argument("--jobs", type=int, default=3)
    ap.add_argument("--owner", action="append", default=[], help="component=user:group")
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--missing-list")
    a = ap.parse_args()
    comps = set(filter(None, a.component.split(",")))
    rows = load_manifest(a.manifest, comps)
    owners = dict(o.split("=", 1) for o in a.owner)
    state = load_state()

    if a.plan or a.missing_list:
        todo = []
        for r in rows:
            ok = is_good(r, state, hash_if_needed=False)
            if ok is None:
                part = 0  # right size but unverified: hashing only, no download
            elif ok:
                continue
            else:
                tmp = os.path.join(os.path.dirname(r["dest"]), "." + os.path.basename(r["dest"]) + ".part")
                part = os.path.getsize(tmp) if os.path.exists(tmp) else 0
                todo.append(r)
            r["need"] = r["size"] - part if ok is not None else 0
        if a.missing_list:
            with open(a.missing_list, "w") as f:
                for r in todo:
                    f.write(r["dest"].lstrip("/") + "\n")
            print(len(todo))
        else:
            print(sum(r.get("need", 0) for r in rows))
        return

    todo_bytes = sum(r["size"] for r in rows if not is_good(r, state, hash_if_needed=False))
    log(f"{len(rows)} files, {sum(r['size'] for r in rows)/1e9:.0f} GB in total, up to {todo_bytes/1e9:.0f} GB to download "
        f"({a.jobs} at a time)")
    stop = threading.Event()
    threading.Thread(target=progress, args=(rows, stop, todo_bytes), daemon=True).start()
    # big files first so the parallel streams finish together
    rows_sorted = sorted(rows, key=lambda r: -r["size"])
    with ThreadPoolExecutor(max_workers=a.jobs) as ex:
        results = list(ex.map(lambda r: (r, fetch(r, state, owners.get(r["comp"]))), rows_sorted))
    stop.set()
    failed = [r["dest"] for r, ok in results if not ok]
    if failed:
        log(f"{len(failed)} file(s) failed (re-run to resume):\n  " + "\n  ".join(failed))
        sys.exit(1)
    log("all files present and verified")


if __name__ == "__main__":
    main()
