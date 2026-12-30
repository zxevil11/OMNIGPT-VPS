#!/usr/bin/env python3
"""
Export decrypted session cookies from an existing Windows OmniGPT-Gateway
`browser_data` folder to a portable `cookies.json` file for WSL / Linux VPS.

- Leaves the original `browser_data` folder 100% untouched (copies to a temp dir first).
- Never prints raw secret cookie values to the terminal.
- Use the resulting file in WSL/VPS with:
      /login /mnt/c/Users/Aamir/Desktop/OMNIGPT-VPS/cookies.json
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path

from patchright.async_api import async_playwright

DEFAULT_OG_PROFILE = Path(
    r"C:\Users\Aamir\Desktop\projects\OmniGPT-Gateway-main\OmniGPT-Gateway-main\browser_data"
)
DEFAULT_OUT = Path(__file__).resolve().parent / "cookies.json"


async def export_cookies(profile_dir: Path, out_file: Path) -> int:
    if not profile_dir.exists():
        print(f"[ERROR] Profile directory not found: {profile_dir}")
        return 1

    tmp_dir = Path(tempfile.mkdtemp(prefix="omnigpt_export_"))
    tmp_profile = tmp_dir / "browser_data"
    try:
        print(f"[1/3] Cloning profile safely to temp (original untouched)...")
        shutil.copytree(
            profile_dir,
            tmp_profile,
            ignore=shutil.ignore_patterns("Singleton*", "*Lock*", "Cache", "Code Cache", "GPUCache"),
        )

        print(f"[2/3] Reading decrypted session cookies via headless Chrome...")
        async with async_playwright() as p:
            launch_kwargs = dict(
                user_data_dir=str(tmp_profile),
                headless=True,
                args=["--no-first-run", "--no-default-browser-check", "--disable-gpu"],
            )
            try:
                ctx = await p.chromium.launch_persistent_context(channel="chrome", **launch_kwargs)
            except Exception:
                ctx = await p.chromium.launch_persistent_context(**launch_kwargs)

            try:
                all_cookies = await ctx.cookies(["https://chatgpt.com", "https://openai.com", "https://claude.ai"])
            finally:
                await ctx.close()

        if not all_cookies:
            print("[WARN] No ChatGPT/Claude cookies found in that profile. Sign in first or export from Chrome DevTools.")
            return 1

        out_file.write_text(json.dumps(all_cookies, indent=2), encoding="utf-8")
        has_chatgpt_session = any(
            str(c.get("name", "")).startswith("__Secure-next-auth.session-token")
            for c in all_cookies
        )
        has_claude_session = any(c.get("name") == "sessionKey" for c in all_cookies)

        print(f"[3/3] Exported {len(all_cookies)} cookies -> {out_file}")
        print(f"      ChatGPT session token found: {'YES' if has_chatgpt_session else 'NO'}")
        print(f"      Claude sessionKey found:     {'YES' if has_claude_session else 'NO'}")
        print()
        print("Now inside your WSL `omnigpt` CLI, run:")
        print("  /login /mnt/c/Users/Aamir/Desktop/OMNIGPT-VPS/cookies.json")
        print()
        print("Tip: Delete cookies.json after importing it into WSL/VPS.")
        return 0
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main() -> int:
    src = Path(sys.argv[1]).expanduser().resolve() if len(sys.argv) > 1 else DEFAULT_OG_PROFILE
    out = Path(sys.argv[2]).expanduser().resolve() if len(sys.argv) > 2 else DEFAULT_OUT
    return asyncio.run(export_cookies(src, out))


if __name__ == "__main__":
    raise SystemExit(main())
