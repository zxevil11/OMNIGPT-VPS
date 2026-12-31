"""
OmniGPT VPS — All-in-One Claude Code-Style Interactive CLI & Headless Gateway.

Single compiled binary that bundles:
  - Embedded OpenAI-compatible FastAPI gateway (silent background server)
  - Invisible headless Chromium stealth engine (zero desktop windows / zero taskbar icons)
  - Interactive terminal chat & gateway management with slash commands
  - Scriptable VPS subcommands (serve, login, keys, status, setup, doctor)
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Optional

import typer
from rich import box
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

# Suppress noisy backend console logs before importing backend modules
from src.log import suppress_console_logs

suppress_console_logs()

from src.api.db import (
    delete_api_key,
    generate_api_key,
    get_stats,
    init_db,
    list_api_keys,
    toggle_key_status,
)
from src.api.embedded import EmbeddedGateway
from src.browser.session_auth import (
    build_token_cookies,
    clear_session_profile,
    import_cookies_headless,
    import_profile_directory,
    parse_cookies_json,
)
from src.browser.web_login import (
    can_open_local_browser,
    run_local_browser_login,
    run_web_browser_login,
)
from src.browser.xvfb import VirtualDisplay
from src.config import Config

VERSION = "1.0.0-vps"
APP_TITLE = "OmniGPT VPS"

console = Console()
app = typer.Typer(
    name="omnigpt",
    help="OmniGPT VPS — All-in-One Headless AI Gateway & Claude Code-Style CLI",
    no_args_is_help=False,
    add_completion=False,
)
keys_app = typer.Typer(help="Manage OpenAI-compatible API keys (sk-omni_...).")
app.add_typer(keys_app, name="keys")


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _copy_to_clipboard(text: str) -> bool:
    if not text:
        return False
    try:
        if os.name == "nt":
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value ([Console]::In.ReadToEnd())"],
                input=text,
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=5,
            )
            return proc.returncode == 0
        if sys.platform == "darwin":
            return subprocess.run(["pbcopy"], input=text.encode("utf-8"), timeout=5).returncode == 0
        # On WSL, clip.exe copies directly into the Windows clipboard instantaneously
        for cmd in (
            ["clip.exe"],
            ["wl-copy"],
            ["xclip", "-selection", "clipboard"],
            ["xsel", "--clipboard", "--input"],
        ):
            if shutil.which(cmd[0]):
                proc = subprocess.run(cmd, input=text.encode("utf-8"), capture_output=True, timeout=5)
                if proc.returncode == 0:
                    return True
    except Exception:
        pass
    return False


_FENCED_CODE_RE = re.compile(r"```([a-zA-Z0-9_+-]*)[ \t]*\r?\n(.*?)```", re.DOTALL)
_RAW_HTML_DOC_RE = re.compile(r"(<!DOCTYPE\s+html\b[\s\S]*?</html>|<html\b[\s\S]*?</html>)", re.IGNORECASE)


def _normalize_reply_markdown(text: str) -> str:
    """Ensure any unfenced HTML document is wrapped in a ```html code fence so Rich never drops it."""
    if not text or "```" in text:
        return text
    if _RAW_HTML_DOC_RE.search(text):
        return _RAW_HTML_DOC_RE.sub(lambda m: f"\n```html\n{m.group(1).strip()}\n```\n", text)
    return text


def _extract_code_blocks(text: str) -> list[tuple[str, str]]:
    """Return list of (lang, code) pairs from fenced code blocks (or raw HTML docs)."""
    norm = _normalize_reply_markdown(text)
    blocks: list[tuple[str, str]] = []
    for m in _FENCED_CODE_RE.finditer(norm):
        lang = (m.group(1) or "").strip().lower()
        code = m.group(2).strip("\r\n")
        if code.strip():
            blocks.append((lang, code))
    return blocks


def _render_reply(reply_text: str) -> list[tuple[str, str]]:
    """
    Render Markdown prose cleanly while printing code blocks verbatim (no Rich box borders
    or trailing whitespace padding, and never silently dropping HTML blocks).
    Returns extracted (lang, code) blocks for /copy code hints.
    """
    norm = _normalize_reply_markdown(reply_text)
    blocks: list[tuple[str, str]] = []

    class _SafeMarkdown(Markdown):
        # Prevent markdown-it html_block tokens from being silently dropped to blank lines
        elements = dict(Markdown.elements)

    # Render prose segments with Markdown and code blocks cleanly without trailing-space padding
    pos = 0
    for m in _FENCED_CODE_RE.finditer(norm):
        prose = norm[pos:m.start()].strip()
        if prose:
            # If prose still contains raw HTML tags on their own lines, fence them so nothing is dropped
            if re.search(r"^\s*<(?:!DOCTYPE|html|head|body|script|style|div|canvas|svg)\b", prose, re.IGNORECASE | re.MULTILINE):
                console.print(prose, markup=False, highlight=False)
            else:
                console.print(_SafeMarkdown(prose))

        lang = (m.group(1) or "code").strip()
        code = m.group(2).strip("\r\n")
        blocks.append((lang.lower(), code))
        line_count = code.count("\n") + 1 if code else 0
        console.print(f"\n[dim]── {lang} ({line_count} lines, {len(code)} chars) ──[/dim]")
        # Print clean plain code with markup=False so drag-selecting in terminal copies exact code
        console.print(code, markup=False, highlight=False, soft_wrap=True)
        console.print("[dim]────────────────────────[/dim]\n")
        pos = m.end()

    tail = norm[pos:].strip()
    if tail:
        if re.search(r"^\s*<(?:!DOCTYPE|html|head|body|script|style|div|canvas|svg)\b", tail, re.IGNORECASE | re.MULTILINE):
            console.print(tail, markup=False, highlight=False)
        else:
            console.print(_SafeMarkdown(tail))

    return blocks


def _send_chat_completion(
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict],
    timeout: int = 600,
) -> tuple[str, dict]:
    url = f"{base_url.rstrip('/')}/v1/chat/completions"
    payload = json.dumps({"model": model, "messages": messages}).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw)
            detail = parsed.get("detail") or (parsed.get("error") or {}).get("message") or raw
        except Exception:
            detail = raw or str(e)
        raise RuntimeError(f"HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Gateway unreachable at {base_url}: {e}") from e

    choices = data.get("choices") or []
    if not choices:
        return "", data.get("usage") or {}
    content = (choices[0].get("message") or {}).get("content") or ""
    return content, data.get("usage") or {}


def _format_state_badge(state: dict, online: bool) -> tuple[str, str]:
    if not online:
        return "[bold red]● OFFLINE[/bold red]", "[dim]not running[/dim]"
    st = state.get("state", "starting")
    mode = state.get("browser_mode", "headless")
    if st == "ready":
        return "[bold green]● READY[/bold green]", f"[green]logged in[/green] [dim]({mode})[/dim]"
    if st == "needs_login":
        return "[bold yellow]● LOGIN REQUIRED[/bold yellow]", f"[yellow]not signed in[/yellow] [dim]({mode})[/dim]"
    if st in ("starting", "running"):
        return "[bold cyan]◐ STARTING[/bold cyan]", f"[cyan]warming headless browser...[/cyan]"
    if st == "stopped":
        return "[bold red]● OFFLINE[/bold red]", "[dim]stopped[/dim]"
    return "[bold red]✗ ERROR[/bold red]", f"[red]{state.get('error') or 'browser error'}[/red]"


def _render_banner(gw: EmbeddedGateway, model: str, state: dict, online: bool) -> None:
    gw_badge, br_badge = _format_state_badge(state, online)
    api_ep = f"http://{Config.API_HOST}:{Config.API_PORT}/v1"
    body = (
        f"[bold cyan]╭─ {APP_TITLE}[/bold cyan] [dim]v{VERSION}[/dim]\n"
        f"[dim]│[/dim]  Gateway    {gw_badge}   [dim]Endpoint:[/dim] [white]{api_ep}[/white]\n"
        f"[dim]│[/dim]  Browser    {br_badge}   [dim]Provider:[/dim] [cyan]{Config.PROVIDER}[/cyan]\n"
        f"[dim]│[/dim]  Model      [bold white]{model}[/bold white]   [dim]Data:[/dim] [dim]{Config.DATA_ROOT}[/dim]\n"
        f"[dim]╰─[/dim] [dim]Type a prompt to chat, or [bold white]/help[/bold white] for slash commands ([bold white]/login[/bold white], [bold white]/keys[/bold white], [bold white]/status[/bold white], [bold white]/exit[/bold white])[/dim]"
    )
    console.print()
    console.print(Panel(body, border_style="bright_black", box=box.ROUNDED, padding=(0, 1)))
    if state.get("state") == "needs_login":
        console.print(
            "  [yellow]![/yellow] Headless browser is running invisibly, but no session is logged in yet.\n"
            "    Run [bold cyan]/login[/bold cyan] to open a live Chrome login link in your browser (no copying cookies!).\n"
        )
    elif state.get("state") == "error" and state.get("error"):
        console.print(
            f"  [red]![/red] Browser init issue: [dim]{state.get('error')}[/dim]\n"
            "    Tip: Run [bold cyan]omnigpt setup[/bold cyan] or [bold cyan]omnigpt doctor[/bold cyan] on a fresh VPS.\n"
        )


def _render_help() -> None:
    tbl = Table(title="OmniGPT VPS Slash Commands", box=box.SIMPLE_HEAVY, border_style="cyan", show_header=True)
    tbl.add_column("Command", style="bold cyan", no_wrap=True)
    tbl.add_column("Description", style="white")
    rows = [
        ("/status", "Show live gateway, invisible Chrome, login & API stats"),
        ("/login [web|browser|file]", "Sign in via live VPS Chrome URL, local Chrome, token, or cookies.json"),
        ("/logout", "Clear saved session cookies for the active provider"),
        ("/provider [chatgpt|claude]", "Switch active AI provider & restart invisible browser"),
        ("/model [name]", "Show or switch model ID (e.g. omnigpt-browser, claude-browser)"),
        ("/keys [list|create|delete|toggle]", "Manage OpenAI-compatible API keys (sk-omni_...)"),
        ("/config [show|set KEY VAL]", "View or persist settings to .env (API_PORT, API_TOKEN, etc.)"),
        ("/server [start|stop|restart]", "Control the silent background API server"),
        ("/logs [n]", "View last N lines of hidden gateway/browser logs (default 25)"),
        ("/test", "Run live self-test against /healthz and /v1/models"),
        ("/new", "Start a fresh chat conversation"),
        ("/system [text|clear]", "Set or clear the session system prompt"),
        ("/multi", "Enter multi-line paste mode (finish with END)"),
        ("/copy [code]", "Copy last reply (or /copy code for just the code) to clipboard"),
        ("/save [code] <file>", "Save last reply (or /save code index.html) to a file"),
        ("/export [file]", "Export full chat transcript as Markdown"),
        ("/clear", "Clear terminal screen"),
        ("/exit, /quit", "Gracefully stop invisible browser + gateway and exit"),
    ]
    for cmd, desc in rows:
        tbl.add_row(cmd, desc)
    console.print(tbl)


def _render_status(gw: EmbeddedGateway, model: str, turns: int) -> None:
    online = gw.check_health()
    state = gw.get_state() if online else {"state": "stopped", "logged_in": False}
    gw_badge, br_badge = _format_state_badge(state, online)
    try:
        init_db()
        stats = get_stats()
    except Exception:
        stats = {"active_keys": 0, "total_requests": 0, "success_rate": 100.0, "avg_latency_ms": 0}

    tbl = Table(box=box.ROUNDED, border_style="bright_black", show_header=False, title="Gateway Status")
    tbl.add_column("Key", style="dim", no_wrap=True)
    tbl.add_column("Value", style="white")
    tbl.add_row("Gateway", f"{gw_badge}  (uptime {gw.uptime_seconds}s)")
    tbl.add_row("OpenAI API Base", f"http://{Config.API_HOST}:{Config.API_PORT}/v1")
    tbl.add_row("Dashboard URL", f"http://{Config.API_HOST}:{Config.API_PORT}/dashboard")
    tbl.add_row("Browser Backend", br_badge)
    pool_stats = state.get("worker_pool") or {}
    if pool_stats:
        tbl.add_row(
            "Worker Pool",
            f"{pool_stats.get('workers_active', 0)}/{pool_stats.get('workers_max', Config.OMNIGPT_WORKERS)} active "
            f"({pool_stats.get('workers_busy', 0)} busy, queue {pool_stats.get('queue_depth', 0)}/{pool_stats.get('max_queue', Config.OMNIGPT_MAX_QUEUE)})",
        )
    tbl.add_row("Provider / Model", f"{Config.PROVIDER} / {model}")
    tbl.add_row("Data Directory", str(Config.DATA_ROOT))
    tbl.add_row("Active API Keys", str(stats["active_keys"]))
    tbl.add_row("Total Requests", f"{stats['total_requests']} ({stats['success_rate']}% ok, avg {stats['avg_latency_ms']}ms)")
    tbl.add_row("CLI Chat Turns", str(turns))
    console.print(tbl)


def _render_keys_table() -> None:
    init_db()
    keys = list_api_keys()
    if not keys:
        console.print("[dim]No API keys created yet. Run [bold]/keys create my-app[/bold] to generate one.[/dim]")
        return
    tbl = Table(title="API Keys", box=box.SIMPLE_HEAVY, border_style="cyan")
    tbl.add_column("ID", style="dim", justify="right")
    tbl.add_column("Name", style="bold white")
    tbl.add_column("Prefix", style="cyan")
    tbl.add_column("Status")
    tbl.add_column("Reqs", justify="right")
    tbl.add_column("RPM", justify="right")
    for k in keys:
        st = "[green]active[/green]" if k["active"] else "[red]disabled[/red]"
        tbl.add_row(
            str(k["id"]),
            str(k["name"]),
            str(k["key_prefix"]) + "...",
            st,
            str(k["requests_total"]),
            str(k["rpm_limit"]),
        )
    console.print(tbl)


def _handle_keys_command(arg: str) -> None:
    init_db()
    parts = shlex.split(arg) if arg.strip() else ["list"]
    sub = parts[0].lower()

    if sub in ("list", "ls"):
        _render_keys_table()
    elif sub in ("create", "new", "add"):
        name = parts[1] if len(parts) > 1 else f"vps-key-{datetime.now().strftime('%H%M%S')}"
        res = generate_api_key(name=name)
        console.print(
            Panel(
                f"[bold green]✓ Created API key[/bold green]\n"
                f"Name: [white]{res['name']}[/white]  (ID: {res['id']})\n"
                f"Key:  [bold cyan]{res['key']}[/bold cyan]\n"
                f"[dim]Save this key now — only its hash is stored in gateway.db.[/dim]",
                border_style="green",
                box=box.ROUNDED,
            )
        )
    elif sub in ("delete", "rm", "del") and len(parts) > 1:
        key_id = int(parts[1])
        ok = delete_api_key(key_id)
        console.print(f"[green]✓ Deleted key #{key_id}[/green]" if ok else f"[red]Key #{key_id} not found.[/red]")
    elif sub == "toggle" and len(parts) > 1:
        key_id = int(parts[1])
        keys = list_api_keys()
        match = next((k for k in keys if k["id"] == key_id), None)
        if not match:
            console.print(f"[red]Key #{key_id} not found.[/red]")
            return
        new_active = not bool(match["active"])
        toggle_key_status(key_id, new_active)
        console.print(f"[green]✓ Key #{key_id} is now {'active' if new_active else 'disabled'}[/green]")
    else:
        console.print("[dim]Usage: /keys [list | create <name> | delete <id> | toggle <id>][/dim]")


def _run_headless_login_flow(
    gw: Optional[EmbeddedGateway],
    cookies_file: Optional[str] = None,
    token: Optional[str] = None,
    import_dir: Optional[str] = None,
    web: bool = False,
    browser_window: bool = False,
    login_port: Optional[int] = None,
    interactive: bool = True,
) -> bool:
    """Authenticate cleanly on a VPS — live web Chrome login, local Chrome, or cookie import."""
    was_running = gw.is_running if gw else False
    has_direct_mode = bool(cookies_file or token or import_dir or web or browser_window)

    if interactive and not has_direct_mode:
        provider_name = "Claude" if Config.PROVIDER == "claude" else "ChatGPT"
        token_name = "sessionKey" if Config.PROVIDER == "claude" else "__Secure-next-auth.session-token"
        local_hint = "[green]available[/green]" if can_open_local_browser() else "[dim]needs desktop / WSLg / ssh -X[/dim]"
        console.print(
            Panel(
                f"[bold cyan]{provider_name} VPS Login[/bold cyan]\n\n"
                f"  [bold green]1.[/bold green] [bold white]Live Web Browser Login[/bold white] [green](Recommended — works on any VPS, no copying!)[/green]\n"
                f"     Opens Chrome on the VPS and gives you a secure URL to click & sign in.\n"
                f"  [bold white]2.[/bold white] Open Chrome window directly on this machine ({local_hint})\n"
                f"  [bold white]3.[/bold white] Paste session cookie token ([dim]{token_name}[/dim])\n"
                f"  [bold white]4.[/bold white] Import Cookie-Editor JSON file path\n"
                f"  [bold white]5.[/bold white] Import existing [dim]browser_data[/dim] folder\n"
                f"  [bold white]6.[/bold white] Cancel\n",
                border_style="cyan",
                box=box.ROUNDED,
            )
        )
        try:
            choice = input("Choose [1-6] (default 1): ").strip() or "1"
        except (KeyboardInterrupt, EOFError):
            return False

        if choice == "1":
            web = True
        elif choice == "2":
            browser_window = True
        elif choice == "3":
            try:
                token = input(f"Paste {token_name}: ").strip()
            except (KeyboardInterrupt, EOFError):
                return False
        elif choice == "4":
            try:
                cookies_file = input("Path to cookies.json: ").strip().strip('"').strip("'")
            except (KeyboardInterrupt, EOFError):
                return False
        elif choice == "5":
            try:
                import_dir = input("Path to browser_data directory: ").strip().strip('"').strip("'")
            except (KeyboardInterrupt, EOFError):
                return False
        else:
            console.print("[dim]Login cancelled.[/dim]")
            return False

    # Stop background gateway briefly so persistent Chromium profile lock is released
    if gw and was_running:
        with console.status("[cyan]Pausing background browser to update session...[/cyan]"):
            gw.stop()

    ok = False
    msg = ""
    try:
        if web:
            console.print("[cyan]Launching Chrome on VPS for live web login...[/cyan]")

            def _print_web_login_info(info: dict) -> None:
                lines = [
                    f"[bold cyan]Live {info['provider']} Chrome is ready![/bold cyan]  [dim](mode: {info['browser_mode']})[/dim]",
                    "",
                ]
                if info.get("public_url"):
                    lines.append(f"  [bold green]VPS Link:[/bold green]   [bold white]{info['public_url']}[/bold white]")
                if info.get("lan_url") and info.get("lan_url") != info.get("public_url"):
                    lines.append(f"  [bold cyan]LAN Link:[/bold cyan]   [white]{info['lan_url']}[/white]")
                lines.append(f"  [bold white]Local Link:[/bold white] [white]{info['local_url']}[/white]")
                lines.extend(
                    [
                        "",
                        f"[dim]If port {info['port']} is blocked by your VPS firewall, run this on your PC first:[/dim]",
                        f"  [yellow]{info['ssh_cmd']}[/yellow]",
                        f"[dim]Then open the Local Link above in your laptop or phone browser.[/dim]",
                        "",
                        "[dim]Sign in normally — login is detected automatically (Ctrl+C to cancel).[/dim]",
                    ]
                )
                console.print()
                console.print(Panel("\n".join(lines), border_style="green", box=box.ROUNDED))

            ok, msg = run_web_browser_login(
                host=Config.API_HOST,
                port=login_port or Config.API_PORT,
                on_ready=_print_web_login_info,
            )
        elif browser_window:
            provider_name = "Claude" if Config.PROVIDER == "claude" else "ChatGPT"
            console.print(
                f"[cyan]Opening Chrome window to {provider_name}... "
                f"Sign in normally — login will be detected automatically (Ctrl+C to cancel).[/cyan]"
            )
            ok, msg = run_local_browser_login()
        elif import_dir:
            ok, msg = import_profile_directory(import_dir)
        elif cookies_file:
            p = Path(cookies_file).expanduser().resolve()
            if not p.exists():
                ok, msg = False, f"File not found: {p}"
            else:
                cookies = parse_cookies_json(p.read_text(encoding="utf-8"), provider=Config.PROVIDER)
                with console.status("[cyan]Injecting cookies into invisible headless Chrome & verifying...[/cyan]"):
                    ok, msg = asyncio.run(import_cookies_headless(cookies))
        elif token:
            cookies = build_token_cookies(token, provider=Config.PROVIDER)
            with console.status("[cyan]Injecting session token into invisible headless Chrome & verifying...[/cyan]"):
                ok, msg = asyncio.run(import_cookies_headless(cookies))
        else:
            ok, msg = False, "No credentials provided."
    except Exception as e:
        ok, msg = False, str(e)

    if ok:
        console.print(f"[bold green]✓[/bold green] {msg}")
    else:
        console.print(f"[bold yellow]![/bold yellow] {msg}")

    if gw and was_running:
        with console.status("[cyan]Restarting invisible background gateway...[/cyan]"):
            gw.start()

    return ok


def _tail_logs(lines: int = 25) -> None:
    Config.ensure_dirs()
    log_files = sorted(Config.LOG_DIR.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not log_files:
        console.print(f"[dim]No log files found yet in {Config.LOG_DIR}[/dim]")
        return
    latest = log_files[0]
    content = latest.read_text(encoding="utf-8", errors="replace").splitlines()
    tail = content[-lines:] if content else ["(empty)"]
    console.print(
        Panel(
            "\n".join(tail),
            title=f"Log: {latest.name} (last {len(tail)} lines)",
            border_style="bright_black",
            box=box.ROUNDED,
        )
    )


def _read_multiline() -> str:
    console.print("[dim]Multi-line mode: type/paste text, then enter [bold]END[/bold] on its own line (or /cancel):[/dim]")
    lines: list[str] = []
    while True:
        try:
            line = input("... ")
        except EOFError:
            break
        if line.strip() == "/cancel":
            return ""
        if line.strip() == "END":
            break
        lines.append(line)
    return "\n".join(lines).strip()


def _run_interactive_cli(
    host: Optional[str] = None,
    port: Optional[int] = None,
    provider: Optional[str] = None,
    no_server: bool = False,
) -> None:
    _configure_stdio()
    Config.ensure_dirs()
    init_db()

    if provider:
        Config.PROVIDER = provider.lower()
    if host:
        Config.API_HOST = host
    if port:
        Config.API_PORT = int(port)

    gw = EmbeddedGateway(host=Config.API_HOST, port=Config.API_PORT)
    model = Config.default_model()
    api_key = Config.API_TOKEN or "dummy123"
    system_prompt = ""
    history: list[dict] = []
    last_reply = ""

    online = False
    state: dict = {"state": "stopped", "logged_in": False}

    if not no_server:
        with console.status(
            f"[bold cyan]Starting OmniGPT VPS (hidden gateway + invisible headless Chrome)...[/bold cyan]",
            spinner="dots",
        ):
            ok, start_msg = gw.start(wait_seconds=15.0)
            online = ok
            if ok:
                # Wait up to 40s for background browser to finish warming up so banner shows READY
                for _ in range(80):
                    state = gw.get_state()
                    if state.get("state") in ("ready", "needs_login", "error"):
                        break
                    time.sleep(0.5)
            else:
                state = {"state": "error", "error": start_msg}
    else:
        online = gw.check_health()
        state = gw.get_state() if online else {"state": "stopped"}

    _render_banner(gw, model, state, online)

    try:
        while True:
            try:
                console.print(f"[bold cyan]omnigpt[/bold cyan] [dim]({Config.PROVIDER})[/dim] [bold green]❯[/bold green] ", end="")
                user_input = input().strip()
            except KeyboardInterrupt:
                console.print("\n[dim]Type /exit to quit cleanly.[/dim]")
                continue
            except EOFError:
                break

            if not user_input:
                continue

            lower = user_input.lower()

            if lower in ("/exit", "/quit", "exit", "quit"):
                break

            if lower == "/help":
                _render_help()
                continue

            if lower == "/clear":
                console.clear()
                _render_banner(gw, model, gw.get_state(), gw.check_health())
                continue

            if lower == "/status":
                _render_status(gw, model, len(history) // 2)
                continue

            if lower == "/new":
                history.clear()
                last_reply = ""
                console.print("[green]✓[/green] Started a fresh conversation.")
                continue

            if lower.startswith("/login"):
                arg = user_input[6:].strip()
                arg_lower = arg.lower()
                if arg_lower in ("web", "--web", "-w"):
                    _run_headless_login_flow(gw, web=True, interactive=False)
                elif arg_lower in ("browser", "--browser", "-b", "chrome"):
                    _run_headless_login_flow(gw, browser_window=True, interactive=False)
                elif arg and Path(arg.strip('"').strip("'")).is_file():
                    _run_headless_login_flow(gw, cookies_file=arg.strip('"').strip("'"), interactive=False)
                elif arg and Path(arg.strip('"').strip("'")).is_dir():
                    _run_headless_login_flow(gw, import_dir=arg.strip('"').strip("'"), interactive=False)
                else:
                    _run_headless_login_flow(gw, interactive=True)
                continue

            if lower == "/logout":
                was_running = gw.is_running
                if was_running:
                    with console.status("[cyan]Stopping background browser...[/cyan]"):
                        gw.stop()
                ok, msg = clear_session_profile()
                console.print(f"[green]✓[/green] {msg}" if ok else f"[red]✗[/red] {msg}")
                if was_running:
                    with console.status("[cyan]Restarting background gateway...[/cyan]"):
                        gw.start()
                continue

            if lower.startswith("/provider"):
                arg = user_input[9:].strip().lower()
                if arg not in ("chatgpt", "claude"):
                    console.print(f"[dim]Current provider:[/dim] [cyan]{Config.PROVIDER}[/cyan]  (usage: /provider chatgpt|claude)")
                    continue
                Config.save_setting("PROVIDER", arg)
                model = Config.default_model()
                console.print(f"[green]✓[/green] Provider switched to [bold cyan]{arg}[/bold cyan] (model: {model})")
                if gw.is_running:
                    with console.status("[cyan]Restarting invisible browser for new provider...[/cyan]"):
                        gw.restart()
                continue

            if lower.startswith("/model"):
                arg = user_input[6:].strip()
                if arg:
                    model = arg
                    console.print(f"[green]✓[/green] Model set to [bold cyan]{model}[/bold cyan]")
                else:
                    console.print(f"[dim]Current model:[/dim] [cyan]{model}[/cyan]")
                continue

            if lower.startswith("/keys"):
                _handle_keys_command(user_input[5:].strip())
                continue

            if lower.startswith("/config"):
                arg = user_input[7:].strip()
                parts = arg.split(maxsplit=2) if arg else ["show"]
                if parts[0].lower() == "set" and len(parts) == 3:
                    Config.save_setting(parts[1], parts[2])
                    console.print(f"[green]✓[/green] Saved [cyan]{parts[1].upper()}={parts[2]}[/cyan] to {Config.ENV_FILE}")
                else:
                    tbl = Table(title="Configuration", box=box.SIMPLE_HEAVY, border_style="bright_black")
                    tbl.add_column("Key", style="cyan")
                    tbl.add_column("Value", style="white")
                    for k, v in Config.as_dict().items():
                        tbl.add_row(k, v)
                    console.print(tbl)
                    console.print("[dim]Tip: /config set API_PORT 8080  (persists to .env)[/dim]")
                continue

            if lower.startswith("/server"):
                sub = (user_input[7:].strip() or "status").lower()
                if sub == "start":
                    with console.status("[cyan]Starting hidden gateway...[/cyan]"):
                        ok, msg = gw.start()
                    console.print(f"[green]✓[/green] {msg}" if ok else f"[red]✗[/red] {msg}")
                elif sub == "stop":
                    with console.status("[cyan]Stopping hidden gateway & Chrome...[/cyan]"):
                        gw.stop()
                    console.print("[green]✓[/green] Gateway stopped.")
                elif sub == "restart":
                    with console.status("[cyan]Restarting hidden gateway & Chrome...[/cyan]"):
                        ok, msg = gw.restart()
                    console.print(f"[green]✓[/green] {msg}" if ok else f"[red]✗[/red] {msg}")
                else:
                    _render_status(gw, model, len(history) // 2)
                continue

            if lower.startswith("/logs"):
                arg = user_input[5:].strip()
                n = int(arg) if arg.isdigit() else 25
                _tail_logs(n)
                continue

            if lower == "/test":
                try:
                    with urllib.request.urlopen(f"{gw.base_url}/healthz", timeout=3) as r:
                        hz = json.loads(r.read().decode("utf-8"))
                    req = urllib.request.Request(
                        f"{gw.base_url}/v1/models",
                        headers={"Authorization": f"Bearer {api_key}"},
                    )
                    with urllib.request.urlopen(req, timeout=3) as r:
                        md = json.loads(r.read().decode("utf-8"))
                    model_ids = [m["id"] for m in md.get("data", [])]
                    console.print(f"[green]✓[/green] /healthz OK  |  gateway={hz.get('gateway', {}).get('state')}")
                    console.print(f"[green]✓[/green] /v1/models OK  |  {len(model_ids)} models ({', '.join(model_ids[:4])}...)")
                except Exception as e:
                    console.print(f"[red]✗ Self-test failed:[/red] {e}")
                continue

            if lower.startswith("/system"):
                arg = user_input[7:].strip()
                if not arg:
                    console.print(f"[dim]System prompt:[/dim] {system_prompt or '(none)'}")
                elif arg.lower() == "clear":
                    system_prompt = ""
                    console.print("[green]✓[/green] System prompt cleared.")
                else:
                    system_prompt = arg
                    console.print("[green]✓[/green] System prompt updated.")
                continue

            if lower == "/copy" or lower.startswith("/copy "):
                arg = user_input[5:].strip().lower()
                if not last_reply:
                    console.print("[yellow]No reply to copy yet.[/yellow]")
                elif arg.startswith("code"):
                    blocks = _extract_code_blocks(last_reply)
                    if not blocks:
                        console.print("[yellow]No code blocks found in the last reply. Use /copy for the full text.[/yellow]")
                    else:
                        parts = arg.split()
                        if len(parts) > 1 and parts[1].isdigit():
                            idx = int(parts[1]) - 1
                            if 0 <= idx < len(blocks):
                                to_copy = blocks[idx][1]
                            else:
                                console.print(f"[yellow]Block #{parts[1]} not found (only {len(blocks)} code block(s)).[/yellow]")
                                continue
                        else:
                            # Copy the largest code block if multiple, or the only one
                            to_copy = max(blocks, key=lambda b: len(b[1]))[1]
                        if _copy_to_clipboard(to_copy):
                            console.print(f"[green]✓[/green] Copied code block ({len(to_copy)} chars) to clipboard.")
                        else:
                            console.print("[yellow]Clipboard utility unavailable. Use /save code <filename>.[/yellow]")
                elif _copy_to_clipboard(last_reply):
                    console.print(f"[green]✓[/green] Copied {len(last_reply)} chars to clipboard.")
                else:
                    console.print("[yellow]Clipboard utility unavailable (normal on headless SSH VPS). Use /save <file>.[/yellow]")
                continue

            if lower.startswith("/save "):
                raw_target = user_input[6:].strip()
                if not last_reply:
                    console.print("[yellow]No reply to save yet.[/yellow]")
                elif raw_target.lower().startswith("code "):
                    target = raw_target[5:].strip().strip('"').strip("'")
                    blocks = _extract_code_blocks(last_reply)
                    if not blocks:
                        console.print("[yellow]No code blocks found in last reply.[/yellow]")
                    else:
                        code_txt = max(blocks, key=lambda b: len(b[1]))[1]
                        Path(target).write_text(code_txt, encoding="utf-8")
                        console.print(f"[green]✓[/green] Saved code block ({len(code_txt)} chars) to {target}")
                else:
                    target = raw_target.strip('"').strip("'")
                    Path(target).write_text(last_reply, encoding="utf-8")
                    console.print(f"[green]✓[/green] Saved last reply to {target}")
                continue

            if lower.startswith("/export"):
                target = user_input[7:].strip().strip('"').strip("'")
                if not history:
                    console.print("[yellow]Nothing to export yet.[/yellow]")
                    continue
                if not target:
                    target = f"omnigpt-chat-{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
                transcript = "\n\n".join(f"## {m['role'].title()}\n\n{m['content']}" for m in history)
                Path(target).write_text(transcript, encoding="utf-8")
                console.print(f"[green]✓[/green] Exported {len(history)} messages to {target}")
                continue

            if lower == "/multi":
                user_input = _read_multiline()
                if not user_input:
                    continue

            if user_input.startswith("/"):
                console.print(f"[red]Unknown command:[/red] {user_input.split()[0]}  [dim](type /help)[/dim]")
                continue

            # ── Direct chat prompt via hidden embedded gateway ──────────
            if not gw.check_health():
                console.print("[yellow]Gateway is offline. Starting it now...[/yellow]")
                ok, msg = gw.start()
                if not ok:
                    console.print(f"[red]✗ {msg}[/red]")
                    continue

            req_messages: list[dict] = []
            if system_prompt:
                req_messages.append({"role": "system", "content": system_prompt})
            req_messages.extend(history)
            req_messages.append({"role": "user", "content": user_input})

            t0 = time.monotonic()
            try:
                with console.status(f"[bold cyan]Thinking ({model})...[/bold cyan]", spinner="dots"):
                    reply, usage = _send_chat_completion(gw.base_url, api_key, model, req_messages)
            except KeyboardInterrupt:
                console.print("\n[yellow]Request cancelled.[/yellow]")
                continue
            except Exception as e:
                console.print(f"[bold red]Error:[/bold red] {e}")
                continue

            elapsed = time.monotonic() - t0
            reply_clean = reply.strip() if reply else "(empty response)"
            history.append({"role": "user", "content": user_input})
            history.append({"role": "assistant", "content": reply_clean})
            last_reply = reply_clean

            tokens = usage.get("total_tokens")
            meta = f"{elapsed:.2f}s" + (f" · ~{tokens} tokens" if tokens else "")
            console.print()
            console.print(Rule(Text(f"OmniGPT ({model}) · {meta}", style="bold cyan"), style="bright_black"))
            code_blocks = _render_reply(reply_clean)
            if code_blocks:
                ext = {"html": "index.html", "python": "app.py", "py": "app.py", "javascript": "app.js", "js": "app.js"}.get(code_blocks[0][0], "code.txt")
                console.print(f"[dim]Tip: /copy code (copy code) · /save code {ext} · /copy (full reply)[/dim]")
            console.print()
    finally:
        if gw.is_running and not no_server:
            with console.status("[dim]Shutting down invisible Chrome & background gateway...[/dim]"):
                gw.stop()
        console.print("[dim]Goodbye.[/dim]")


# =====================================================================
#  TYPER SUBCOMMANDS (CLI + VPS Automation / Systemd)
# =====================================================================


@app.callback(invoke_without_command=True)
def default_command(
    ctx: typer.Context,
    host: Optional[str] = typer.Option(None, "--host", help="API bind host (default: 0.0.0.0)"),
    port: Optional[int] = typer.Option(None, "--port", "-p", help="API bind port (default: 8000)"),
    provider: Optional[str] = typer.Option(None, "--provider", help="AI provider: chatgpt or claude"),
    no_server: bool = typer.Option(False, "--no-server", help="Attach to an already running gateway instead of starting one"),
) -> None:
    """Launch the all-in-one interactive Claude Code-style CLI (default)."""
    if ctx.invoked_subcommand is None:
        _run_interactive_cli(host=host, port=port, provider=provider, no_server=no_server)


@app.command("serve")
def cmd_serve(
    host: str = typer.Option(None, "--host", help="Bind host (default from config: 0.0.0.0)"),
    port: int = typer.Option(None, "--port", "-p", help="Bind port (default from config: 8000)"),
    provider: Optional[str] = typer.Option(None, "--provider", help="Provider: chatgpt or claude"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Suppress stdout logs completely"),
) -> None:
    """Run the headless VPS gateway server (ideal for systemd / tmux / background daemons)."""
    _configure_stdio()
    Config.ensure_dirs()
    if provider:
        Config.PROVIDER = provider.lower()
    bind_host = host or Config.API_HOST
    bind_port = int(port or Config.API_PORT)
    Config.API_HOST = bind_host
    Config.API_PORT = bind_port

    if not quiet:
        console.print(
            Panel(
                f"[bold cyan]{APP_TITLE} Daemon[/bold cyan] [dim]v{VERSION}[/dim]\n"
                f"API Base:  [white]http://{bind_host}:{bind_port}/v1[/white]\n"
                f"Dashboard: [white]http://{bind_host}:{bind_port}/dashboard[/white]\n"
                f"Healthz:   [white]http://{bind_host}:{bind_port}/healthz[/white]\n"
                f"Provider:  [cyan]{Config.PROVIDER}[/cyan]  |  Browser: [green]invisible headless[/green]\n"
                f"Logs:      [dim]{Config.LOG_DIR}[/dim]",
                border_style="cyan",
                box=box.ROUNDED,
            )
        )

    import uvicorn
    from src.api.server import app as fastapi_app

    uvicorn.run(
        fastapi_app,
        host=bind_host,
        port=bind_port,
        log_level="warning" if quiet else "info",
        timeout_keep_alive=600,
    )


@app.command("login")
def cmd_login(
    web: bool = typer.Option(False, "--web", "-w", help="Open interactive live VPS Chrome in your browser (easiest — no cookie copy!)"),
    browser: bool = typer.Option(False, "--browser", "-b", help="Open a visible Chrome window directly on this machine"),
    port: Optional[int] = typer.Option(None, "--port", "-p", help="Port for --web live login server (default: API_PORT)"),
    cookies: Optional[str] = typer.Option(None, "--cookies", "-c", help="Path to Cookie-Editor JSON file"),
    token: Optional[str] = typer.Option(None, "--token", "-t", help="Raw session token (__Secure-next-auth.session-token / sessionKey)"),
    import_dir: Optional[str] = typer.Option(None, "--import-dir", "-d", help="Path to an existing browser_data profile directory"),
    provider: Optional[str] = typer.Option(None, "--provider", help="Provider: chatgpt or claude"),
) -> None:
    """Sign in to ChatGPT or Claude via live VPS web Chrome, local Chrome, or cookie import."""
    _configure_stdio()
    if provider:
        Config.PROVIDER = provider.lower()
    ok = _run_headless_login_flow(
        gw=None,
        cookies_file=cookies,
        token=token,
        import_dir=import_dir,
        web=web,
        browser_window=browser,
        login_port=port,
        interactive=not (web or browser or cookies or token or import_dir),
    )
    raise typer.Exit(code=0 if ok else 1)


@app.command("logout")
def cmd_logout(
    provider: Optional[str] = typer.Option(None, "--provider", help="Provider: chatgpt or claude"),
) -> None:
    """Clear the saved browser session for the active provider."""
    _configure_stdio()
    if provider:
        Config.PROVIDER = provider.lower()
    ok, msg = clear_session_profile()
    console.print(f"[green]✓[/green] {msg}" if ok else f"[red]✗[/red] {msg}")
    raise typer.Exit(code=0 if ok else 1)


@app.command("status")
def cmd_status(
    host: str = typer.Option("127.0.0.1", "--host", help="Gateway host to probe"),
    port: int = typer.Option(None, "--port", "-p", help="Gateway port to probe"),
) -> None:
    """Check running gateway health, login state, and database stats."""
    _configure_stdio()
    gw = EmbeddedGateway(host=host, port=port or Config.API_PORT)
    _render_status(gw, Config.default_model(), 0)


@keys_app.command("list")
def cmd_keys_list() -> None:
    """List all API keys."""
    _configure_stdio()
    _render_keys_table()


@keys_app.command("create")
def cmd_keys_create(
    name: str = typer.Argument(..., help="Label for the new API key"),
    rpm: int = typer.Option(60, "--rpm", help="Requests per minute limit"),
    daily: int = typer.Option(1000, "--daily", help="Daily request limit"),
) -> None:
    """Create a new sk-omni_... API key with custom RPM and daily quotas."""
    _configure_stdio()
    init_db()
    res = generate_api_key(name=name, rpm_limit=rpm, daily_limit=daily)
    console.print(
        Panel(
            f"[bold green]✓ Created API key[/bold green]\n"
            f"Name:   [white]{res['name']}[/white]  (ID: {res['id']})\n"
            f"Key:    [bold cyan]{res['key']}[/bold cyan]\n"
            f"Limits: [white]{res['rpm_limit']} req/min · {res['daily_limit']} req/day[/white]\n"
            f"[dim]Save this key now — only its SHA-256 hash is stored in gateway.db.[/dim]",
            border_style="green",
            box=box.ROUNDED,
        )
    )


@keys_app.command("delete")
def cmd_keys_delete(key_id: int = typer.Argument(..., help="Numeric ID of the API key to delete")) -> None:
    """Delete an API key by ID."""
    _configure_stdio()
    _handle_keys_command(f"delete {key_id}")


@app.command("setup")
def cmd_setup(
    with_deps: bool = typer.Option(True, "--deps/--no-deps", help="Install Linux system libraries for Chromium (Linux only)"),
) -> None:
    """Bootstrap headless Chromium via Patchright on a fresh Linux VPS."""
    _configure_stdio()
    console.print("[bold cyan]Bootstrapping headless Chromium via Patchright...[/bold cyan]")

    from patchright._impl._driver import compute_driver_executable, get_driver_env

    driver_exec = compute_driver_executable()
    cmd_base = list(driver_exec) if isinstance(driver_exec, (list, tuple)) else [str(driver_exec)]
    env = get_driver_env()
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        env["PLAYWRIGHT_BROWSERS_PATH"] = os.environ["PLAYWRIGHT_BROWSERS_PATH"]

    r1 = subprocess.run(cmd_base + ["install", "chromium"], env=env)
    if r1.returncode != 0:
        console.print("[red]✗ Failed to install Patchright Chromium.[/red]")
        raise typer.Exit(code=r1.returncode)

    if with_deps and sys.platform.startswith("linux"):
        console.print("[cyan]Installing Linux shared library dependencies for headless Chromium...[/cyan]")
        subprocess.run(cmd_base + ["install-deps", "chromium"], env=env)

    console.print("[bold green]✓ Headless Chromium is ready! Run `omnigpt` to start.[/bold green]")


@app.command("doctor")
def cmd_doctor() -> None:
    """Run VPS environment diagnostics (OS, Chromium, Xvfb, DNS, port, session)."""
    _configure_stdio()
    Config.ensure_dirs()
    tbl = Table(title="OmniGPT VPS Doctor", box=box.ROUNDED, border_style="cyan")
    tbl.add_column("Check", style="bold white")
    tbl.add_column("Status")
    tbl.add_column("Details", style="dim")

    tbl.add_row("OS / Arch", "[green]OK[/green]", f"{sys.platform} ({os.name}) | Python {sys.version.split()[0]}")
    tbl.add_row("Binary Mode", "[green]OK[/green]", "Frozen single binary" if getattr(sys, "frozen", False) else "Source mode")
    tbl.add_row("Data Root", "[green]OK[/green]", str(Config.DATA_ROOT))

    # DNS checks
    for domain in ("chatgpt.com", "claude.ai"):
        try:
            ip = socket.gethostbyname(domain)
            tbl.add_row(f"DNS ({domain})", "[green]OK[/green]", ip)
        except Exception as e:
            tbl.add_row(f"DNS ({domain})", "[red]FAIL[/red]", str(e))

    # Xvfb (Linux optional)
    if sys.platform.startswith("linux"):
        xvfb_ok = VirtualDisplay.is_available()
        tbl.add_row(
            "Xvfb (optional)",
            "[green]FOUND[/green]" if xvfb_ok else "[yellow]NOT INSTALLED[/yellow]",
            "Available for VPS_USE_XVFB=true" if xvfb_ok else "Pure --headless=new still works without Xvfb",
        )

    # Profile check
    prof = Config.browser_profile_dir()
    has_cookies = (prof / "Default" / "Cookies").exists() or (prof / "Default" / "Network" / "Cookies").exists()
    tbl.add_row(
        "Saved Session",
        "[green]PRESENT[/green]" if has_cookies else "[yellow]EMPTY[/yellow]",
        str(prof),
    )

    # Gateway probe
    gw = EmbeddedGateway()
    online = gw.check_health(timeout=1.0)
    tbl.add_row(
        f"Port {Config.API_PORT}",
        "[cyan]RUNNING[/cyan]" if online else "[green]FREE[/green]",
        gw.base_url if online else "Ready to bind",
    )
    console.print(tbl)


@app.command("version")
def cmd_version() -> None:
    """Print version info."""
    console.print(f"{APP_TITLE} v{VERSION}")


def main() -> None:
    _configure_stdio()
    app()


if __name__ == "__main__":
    main()
