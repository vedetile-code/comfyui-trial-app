# Google Colab (Runtime > T4 GPU): run this file in one cell with `!python colab_comfy_server.py` or paste it.
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request

ROOT = "/content/ComfyUI"
HF = "https://huggingface.co/Comfy-Org/z_image_turbo/resolve/main/split_files"
FILES = {
    "models/text_encoders/qwen_3_4b.safetensors": f"{HF}/text_encoders/qwen_3_4b.safetensors",
    "models/diffusion_models/z_image_turbo_bf16.safetensors": f"{HF}/diffusion_models/z_image_turbo_bf16.safetensors",
    "models/vae/ae.safetensors": f"{HF}/vae/ae.safetensors",
}


def sh(cmd: str, **kw) -> None:
    print(f"$ {cmd}", flush=True)
    subprocess.run(cmd, shell=True, check=True, **kw)


def setup() -> None:
    if not os.path.isdir(ROOT):
        sh(f"git clone --depth 1 https://github.com/comfyanonymous/ComfyUI {ROOT}")
    sh(f"{sys.executable} -m pip install -q -r {ROOT}/requirements.txt")
    for rel, url in FILES.items():
        dest = os.path.join(ROOT, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.exists(dest) and os.path.getsize(dest) > 1_000_000:
            continue
        sh(f'wget -q --show-progress -c -O "{dest}" "{url}"')


def start_comfy() -> subprocess.Popen:
    cmd = [sys.executable, "main.py", "--listen", "127.0.0.1", "--port", "8188", "--enable-cors-header", "*"]
    p = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    threading.Thread(target=lambda: [print("[comfy]", l, end="") for l in p.stdout], daemon=True).start()
    for _ in range(180):
        try:
            urllib.request.urlopen("http://127.0.0.1:8188/system_stats", timeout=2)
            return p
        except Exception:
            time.sleep(2)
    raise RuntimeError("ComfyUI did not start within 6 minutes")


def start_tunnel() -> str:
    exe = "/content/cloudflared"
    if not os.path.exists(exe):
        sh(f"wget -q -O {exe} https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 && chmod +x {exe}")
    p = subprocess.Popen([exe, "tunnel", "--url", "http://127.0.0.1:8188", "--no-autoupdate"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    found: list[str] = []

    def reader() -> None:
        for line in p.stdout:
            m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
            if m and not found:
                found.append(m.group(0))

    threading.Thread(target=reader, daemon=True).start()
    for _ in range(90):
        if found:
            return found[0]
        time.sleep(1)
    raise RuntimeError("Cloudflare tunnel URL not found")


def keep_alive() -> None:
    while True:
        try:
            urllib.request.urlopen("http://127.0.0.1:8188/system_stats", timeout=5).read()
        except Exception as e:
            print("[keepalive] warning:", e, flush=True)
        print(f"[keepalive] {time.strftime('%H:%M:%S')}", flush=True)
        time.sleep(60)


def main() -> None:
    setup()
    start_comfy()
    url = start_tunnel()
    ws = "wss://" + url[len("https://"):]
    print("\n" + "=" * 60)
    print("Put these in your backend .env:")
    print(f"COMFY_HTTP_URL={url}")
    print(f"COMFY_WS_URL={ws}")
    print("=" * 60 + "\n", flush=True)
    threading.Thread(target=keep_alive, daemon=True).start()
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
