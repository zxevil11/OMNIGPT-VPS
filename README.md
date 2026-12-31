# OmniGPT VPS — All-in-One Compiled CLI & Invisible Headless Gateway

Turn your ChatGPT or Claude web subscription into an **OpenAI-compatible API gateway + Claude Code–style terminal CLI**, packaged as a **single compiled Linux binary** built for headless VPS servers over SSH.

- **Everything in one CLI**: Run `omnigpt` — the FastAPI gateway and Chromium stealth engine launch **completely invisibly in the background** (no visible browser windows, no taskbar icons, no noisy backend logs).
- **100% Headless VPS Ready**: Pure headless Chromium (`headless=True`) with automatic Linux VPS sandbox/SHM flags, plus optional invisible `Xvfb` virtual framebuffer support.
- **Zero-GUI VPS Login**: Authenticate directly over SSH by pasting your session token, importing a Cookie-Editor JSON file, or copying your `browser_data` profile.
- **OpenAI-Compatible Multi-Worker API Service**: While running, `http://<your-vps>:8000/v1` serves `/v1/chat/completions` (streaming & non-streaming), `/v1/models`, `/v1/usage`, `/v1/images/generations`, `/v1/embeddings`, and `/dashboard` with a **real multi-tab worker pool** (`OMNIGPT_WORKERS=3` concurrent tabs), bounded FIFO queue (`429`/`503` backpressure), strict `sk-omni_...` API key auth, and standard `X-RateLimit-*` / `X-Request-Id` headers.
- **Official Zero-Dependency SDKs Included**: Ready-to-use **[Python SDK](./sdks/python)** and **[JavaScript/TypeScript SDK](./sdks/js)** (works in websites, React, Next.js, Node.js, and Python) + 100% drop-in compatibility with official OpenAI SDKs.

---

## Quick Start on a Linux VPS

### Option A: Download Prebuilt Linux Binary (via GitHub Releases)
Push this repo to GitHub and tag a release (e.g. `git tag v1.0.0 && git push --tags`). GitHub Actions automatically compiles `omnigpt-linux-x86_64` on Ubuntu and attaches it to Releases.

Then on your Linux VPS:
```bash
curl -fsSL https://raw.githubusercontent.com/zxevil11/OMNIGPT-VPS/main/install.sh | bash
```

### Option B: Compile the Linux Binary Directly on Your VPS or WSL
```bash
git clone https://github.com/zxevil11/OMNIGPT-VPS.git
cd OMNIGPT-VPS
chmod +x build_linux.sh
./build_linux.sh
sudo cp dist/omnigpt /usr/local/bin/omnigpt
omnigpt setup
```

---

## Using OmniGPT VPS

### 1. Launch the All-in-One Interactive CLI
```bash
omnigpt
```
This silently starts the hidden FastAPI gateway and invisible headless Chrome in the background, then opens the interactive prompt:
- Type any prompt directly to chat with Markdown rendering.
- Use Claude Code–style slash commands:
  - `/login` — Authenticate headlessly (paste session token, import `cookies.json`, or import `browser_data` folder)
  - `/status` — Live gateway, headless browser, login status, and API request metrics
  - `/keys list` / `/keys create my-app` / `/keys delete 1` — Manage `sk-omni_...` API keys
  - `/provider chatgpt` or `/provider claude` — Switch provider cleanly
  - `/model <name>` — Switch model ID
  - `/config` / `/config set API_PORT 8080` — View & persist `.env` settings (saved in `~/.omnigpt-vps/.env`)
  - `/server start|stop|restart` — Control the hidden background server
  - `/logs [n]` — Inspect hidden backend logs on demand
  - `/test` — Run a live self-test against `/healthz` and `/v1/models`
  - `/new`, `/system`, `/multi`, `/save`, `/export`, `/clear`, `/exit`

### 2. Easy VPS Login (No Copying Cookies Needed!)
Sign in directly on your VPS with zero VNC setup and zero cookie copying:
```bash
# Easiest (works on any headless Linux VPS — opens VPS Chrome in your laptop/phone browser!)
omnigpt login --web

# Direct Chrome window (if running on Windows, macOS, WSLg, or ssh -X)
omnigpt login --browser

# Optional fallbacks (token / cookies.json / browser_data)
omnigpt login --token "eyJhbGci..."
omnigpt login --cookies ~/chatgpt_cookies.json
omnigpt login --import-dir ~/browser_data
```
When you run `omnigpt login --web` (or `/login` -> `1` inside the CLI), OmniGPT launches Chrome on the VPS and gives you a one-time secure URL (`http://<your-vps>:8000/login?token=...`). Open it in your browser, sign in normally, and the session is saved automatically!

### 3. Run 24/7 in Background (`systemd` / Daemon Mode)
```bash
omnigpt serve --host 0.0.0.0 --port 8000 --quiet
```

Example `/etc/systemd/system/omnigpt.service`:
```ini
[Unit]
Description=OmniGPT VPS Headless Gateway
After=network.target

[Service]
Type=simple
User=root
ExecStart=/usr/local/bin/omnigpt serve --host 0.0.0.0 --port 8000 --quiet
Restart=always
RestartSec=5
Environment=OMNIGPT_HOME=/root/.omnigpt-vps

[Install]
WantedBy=multi-user.target
```

---

## Using as a Real API Service & Official SDKs

### 1. Generate a Real API Key (with per-key RPM & daily quotas)
```bash
omnigpt keys create my-website --rpm 30 --daily 1000
# -> returns sk-omni_... (only its SHA-256 hash is stored; fake sk- keys are rejected with 401)
```
Or manage keys, view live worker traffic, and inspect request logs in the web portal at `http://<your-vps>:8000/dashboard`.

### 2. Configure Concurrent Multi-Tab Workers
OmniGPT lazily scales up parallel browser tabs inside your logged-in session so multiple users/apps can hit the API **at the exact same time**:
```bash
/config set OMNIGPT_WORKERS 3      # up to 3 simultaneous AI requests in parallel (max 8)
/config set OMNIGPT_MAX_QUEUE 50   # FIFO queue depth before returning HTTP 429 Retry-After
```

### 3. Python SDK (`sdks/python`)
```bash
pip install "git+https://github.com/zxevil11/OMNIGPT-VPS.git#subdirectory=sdks/python"
```
```python
from omnigpt_sdk import OmniGPT

ai = OmniGPT(base_url="http://YOUR_VPS_IP:8000", api_key="sk-omni_...")
res = ai.chat("Summarize this in 1 sentence.")
print(res.text, res.worker, res.rate_limit)
```

### 4. JavaScript / TypeScript SDK (`sdks/js` — Websites, React, Next.js, Node.js)
```js
import { OmniGPT } from "./sdks/js/index.mjs";

const ai = new OmniGPT({ baseURL: "http://YOUR_VPS_IP:8000", apiKey: "sk-omni_..." });
const res = await ai.chat("Hello from my website!");
console.log(res.text, res.worker, res.requestId);
```

### 5. Drop-in Official OpenAI SDK
```python
from openai import OpenAI
client = OpenAI(base_url="http://YOUR_VPS_IP:8000/v1", api_key="sk-omni_...")
```

---

## Diagnostics & Troubleshooting
```bash
omnigpt doctor     # Check OS, DNS, Chromium, Xvfb, port, and saved session
omnigpt status     # Probe live gateway status
omnigpt setup      # Reinstall headless Chromium + Linux shared libraries
```

> **Cloudflare tip on Linux VPS:** If a datacenter IP triggers Cloudflare in pure headless mode, install `xvfb` (`sudo apt install -y xvfb`) and run `/config set VPS_USE_XVFB true` — Chrome will run inside a completely invisible background virtual framebuffer with zero desktop UI.
