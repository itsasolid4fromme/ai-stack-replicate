# Functional check of a llama.cpp router preset: reasoning + speed, tool-call round trip, vision.
# usage: python3 -I llm_check.py MODEL [base_url]
import base64, json, struct, subprocess, sys, time, urllib.request, zlib

M = sys.argv[1]
B = sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8081/v1"


def chat(messages, **kw):
    body = {"model": M, "messages": messages, "stream": False, **kw}
    req = urllib.request.Request(B + "/chat/completions", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=900) as r:
        d = json.load(r)
    return d, time.time() - t0


def vram():
    return subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader"], capture_output=True, text=True).stdout.strip()


def png_red_square():
    w = h = 256
    rows = b""
    for y in range(h):
        row = b"\x00"
        for x in range(w):
            row += b"\xdc\x14\x14" if 64 <= x < 192 and 64 <= y < 192 else b"\xff\xff\xff"
        rows += row
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


# 1) reasoning + speed (load included in the first call)
d, s = chat([{"role": "user", "content": "In about 150 words, explain why the sky is blue and why sunsets are red."}], max_tokens=4096)
m, t = d["choices"][0]["message"], d.get("timings", {})
print(f"[1] chat: {s:.1f}s incl. load | finish={d['choices'][0]['finish_reason']} | reasoning {len(m.get('reasoning_content') or '')} chars | "
      f"content {len(m.get('content') or '')} chars | gen {t.get('predicted_per_second', 0):.1f} tok/s ({t.get('predicted_n')} tok) | "
      f"draft accepted {t.get('draft_n_accepted', '-')}/{t.get('draft_n', '-')} | VRAM {vram()}")
print("    content:", (m.get("content") or "").strip()[:300].replace("\n", " "))
d, s = chat([{"role": "user", "content": "Write a 400-word short story about a lighthouse keeper who finds a message in a bottle."}], max_tokens=6000)
t = d.get("timings", {})
print(f"[1b] warm long gen: {t.get('predicted_per_second', 0):.1f} tok/s ({t.get('predicted_n')} tok), "
      f"draft accepted {t.get('draft_n_accepted', '-')}/{t.get('draft_n', '-')}")

# 2) tool call round trip (Cline-style: tools + tool_choice auto)
tools = [{"type": "function", "function": {"name": "read_file", "description": "Read a text file and return its contents.",
          "parameters": {"type": "object", "properties": {"path": {"type": "string", "description": "Absolute file path"}}, "required": ["path"]}}}]
msgs = [{"role": "system", "content": "You are Cline, a software engineering assistant. Use tools to inspect files; never guess file contents."},
        {"role": "user", "content": "What word is written in /tmp/hello.txt? Use the read_file tool."}]
d, s = chat(msgs, tools=tools, tool_choice="auto", max_tokens=4096)
c = d["choices"][0]
tc = c["message"].get("tool_calls") or []
print(f"[2] tool call: {s:.1f}s finish={c['finish_reason']} calls={[ (x['function']['name'], x['function']['arguments']) for x in tc]}")
if tc:
    msgs += [c["message"], {"role": "tool", "tool_call_id": tc[0].get("id", "call_0"), "content": "pineapple\n"}]
    d, s = chat(msgs, tools=tools, tool_choice="auto", max_tokens=4096)
    print(f"    after result: finish={d['choices'][0]['finish_reason']} answer={(d['choices'][0]['message'].get('content') or '').strip()[:200]!r}")
else:
    print("    content instead:", (c["message"].get("content") or "")[:300])

# 3) vision
img = "data:image/png;base64," + base64.b64encode(png_red_square()).decode()
d, s = chat([{"role": "user", "content": [{"type": "text", "text": "What shape and what color is in this image? One short sentence."},
                                          {"type": "image_url", "image_url": {"url": img}}]}], max_tokens=2048)
print(f"[3] vision: {s:.1f}s -> {(d['choices'][0]['message'].get('content') or '').strip()[:200]!r}")

# 4) identity (template line)
d, s = chat([{"role": "user", "content": "Who are you, in one sentence?"}], max_tokens=2048)
print(f"[4] identity: {(d['choices'][0]['message'].get('content') or '').strip()[:200]!r} | VRAM {vram()}")
