# OmniGPT Python SDK (`omnigpt-sdk`)

Zero-dependency official Python SDK for your **OmniGPT VPS API Gateway** (sync, async parallel workers, SSE streaming, typed rate-limit errors).

## Install directly from GitHub
```bash
pip install "git+https://github.com/zxevil11/OMNIGPT-VPS.git#subdirectory=sdks/python"
```

## Quick Start
```python
from omnigpt_sdk import OmniGPT

ai = OmniGPT(
    base_url="http://YOUR_VPS_IP:8000",
    api_key="sk-omni_your_generated_key",
)

res = ai.chat("Explain WebSockets in 2 sentences.")
print(res.text)
print(res.worker, res.request_id, res.rate_limit)
```

## Concurrent Requests (Multi-Worker Pool)
```python
import asyncio
from omnigpt_sdk import AsyncOmniGPT

async def main():
    ai = AsyncOmniGPT(base_url="http://YOUR_VPS_IP:8000", api_key="sk-omni_...")
    r1, r2, r3 = await asyncio.gather(
        ai.chat("Summarize AI"),
        ai.chat("Summarize Web3"),
        ai.chat("Summarize Rust"),
    )
    print(r1.worker, r2.worker, r3.worker)

asyncio.run(main())
```

## Check Key Quota & Live Workers
```python
print(ai.usage())
print(ai.health())
```
