"""网页通道端到端冒烟：SSE 订阅 + POST /say + 收帧。"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8801"
SESSION = "smoke1"
frames: list[tuple[float, dict]] = []
stop = threading.Event()


def listen() -> None:
    url = f"{BASE}/events?session={SESSION}"
    with urllib.request.urlopen(url, timeout=30) as resp:
        print(f"[sse] {resp.status} {resp.headers.get('Content-Type')}")
        event, data = None, []
        for raw in resp:
            line = raw.decode().rstrip("\n")
            if line.startswith("data: "):
                data.append(line[6:])
            elif line == "":
                if data:
                    frames.append((time.time(), json.loads("\n".join(data))))
                    data = []
                if stop.is_set():
                    return


t = threading.Thread(target=listen, daemon=True)
t.start()
time.sleep(0.6)

t0 = time.time()
body = json.dumps({"text": "你好，测一下网页通道", "session": SESSION}).encode()
req = urllib.request.Request(
    f"{BASE}/say", data=body, headers={"Content-Type": "application/json"}
)
with urllib.request.urlopen(req, timeout=10) as resp:
    print(f"[post] {resp.status} @ {time.time() - t0:.3f}s {resp.read().decode()}")

deadline = time.time() + 15
while time.time() < deadline:
    if any(f.get("type") == "done" for _, f in frames):
        break
    time.sleep(0.1)

stop.set()
print(f"[frames] {len(frames)}")
for ts, f in frames:
    print(f"  +{ts - t0:6.3f}s {json.dumps(f, ensure_ascii=False)[:160]}")

types = [f.get("type") for _, f in frames]
assert "message" in types, f"没有收到 message 帧: {types}"
assert "done" in types, f"没有收到 done 帧: {types}"
print("[ok] 链路通：POST 202 → 网关 → 适配器 → SSE")
