#!/usr/bin/env python3
"""Read the source server's llama.cpp models.ini on stdin, write a copy without the GPU-pooling presets on stdout.

Dropped: every section whose name ends in "-pooled" and every section with an `rpc` key (e.g. qwen-image-pe-heretic-5080),
plus comment lines that only make sense with the RPC worker (DESKTOP1's RTX 5080). Everything else is copied as is.
The list of dropped sections goes to stderr."""
import re
import sys

POOL_TEXT = re.compile(r"pooled|DESKTOP1|\bRPC\b|RTX 5080|rpc tunnel", re.I)
# phrases inside otherwise useful comment lines
PHRASES = [
    (re.compile(r"\s*Use -pooled when DESKTOP1 is on\.?"), ""),
    (re.compile(r",? see the -pooled preset\.?"), "."),
]

HEADER_NOTE = """; Replicated from ubusrv by ai-stack-replicate: GPU-pooling (-pooled / RPC) presets removed.
; Speed and VRAM notes below were measured on ubusrv (RTX 4080 SUPER 16 GB, 30 GB RAM); --fit adapts to other GPUs.
; After editing, reload without a restart:  curl "localhost:8081/models?reload=1"
"""


def main():
    sys.stdout.reconfigure(newline="\n")  # LF even when run by Windows Python (the file is for Linux)
    lines = sys.stdin.read().splitlines()
    # split into blocks: preamble, then one block per [section]
    blocks, cur = [], {"name": None, "lines": []}
    for ln in lines:
        m = re.match(r"\s*\[([^\]]+)\]", ln)
        if m:
            blocks.append(cur)
            cur = {"name": m.group(1).strip(), "lines": [ln]}
        else:
            cur["lines"].append(ln)
    blocks.append(cur)
    # trailing comments/blank lines of a block are the heading of the NEXT section: move them forward
    for i in range(1, len(blocks) - 1):  # blocks[0] is the preamble
        b, tail = blocks[i]["lines"], []
        while len(b) > 1 and (not b[-1].strip() or b[-1].lstrip().startswith(";")):
            tail.insert(0, b.pop())
        blocks[i + 1]["pre"] = tail
    out, dropped = [], []
    for b in blocks:
        name, body, pre = b["name"], b["lines"], b.get("pre", [])
        keys = {re.split(r"\s*=", ln, maxsplit=1)[0].strip() for ln in body[1:] if "=" in ln and not ln.lstrip().startswith(";")}
        is_pool = name is not None and (name.endswith("-pooled") or "rpc" in keys)
        kept_pre = [ln for ln in pre if not (ln.lstrip().startswith(";") and POOL_TEXT.search(ln))]
        out.extend(kept_pre)
        if is_pool:
            dropped.append(name)
            continue
        for ln in body:
            if ln.lstrip().startswith(";"):
                for rx, rep in PHRASES:
                    ln = rx.sub(rep, ln)
                if POOL_TEXT.search(ln):
                    continue
            if name is None and ln.startswith("; After editing:"):
                continue
            out.append(ln)
            if name is None and ln.startswith("; Keys are llama-server CLI flags"):
                out.extend(HEADER_NOTE.rstrip("\n").split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).rstrip("\n") + "\n"
    sys.stdout.write(text)
    kept = [b["name"] for b in blocks if b["name"] and b["name"] not in dropped and b["name"] != "*"]
    print(f"kept {len(kept)} presets, dropped {len(dropped)}: {', '.join(dropped)}", file=sys.stderr)


if __name__ == "__main__":
    main()
