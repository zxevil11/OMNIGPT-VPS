"""Fire 3 simultaneous requests against OmniGPT's multi-tab worker pool."""

import asyncio
import os
import time
from omnigpt_sdk import AsyncOmniGPT


async def main() -> None:
    ai = AsyncOmniGPT(
        base_url=os.getenv("OMNIGPT_BASE_URL", "http://127.0.0.1:8000"),
        api_key=os.getenv("OMNIGPT_API_KEY", "sk-omni_your_key_here"),
    )

    prompts = [
        "Reply with one fun fact about Mars.",
        "Reply with one fun fact about Python.",
        "Reply with one fun fact about oceans.",
    ]

    t0 = time.monotonic()
    results = await asyncio.gather(*(ai.chat(p) for p in prompts))
    total = time.monotonic() - t0

    for idx, res in enumerate(results, 1):
        print(f"[{idx}] worker={res.worker} ({res.latency_ms}ms): {res.text}")
    print(f"\nAll 3 requests finished in parallel in {total:.2f}s!")


if __name__ == "__main__":
    asyncio.run(main())
