"""Free HTTPS quick-tunnel helper; never reads or prints bot credentials.

Run on the host: python scripts/miniapp_tunnel.py --run
Keep that terminal open; put the printed HTTPS origin + /miniapp in .env.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from miniapp.launch import miniapp_url


def save_url(value: str) -> None:
    url = miniapp_url(value)
    if not url:
        raise SystemExit("MINI_APP_URL must be a public, valid HTTPS URL.")
    env_file = ROOT / ".env"
    if not env_file.is_file():
        raise SystemExit("Create .env from .env.example first.")
    # Preserve all other lines; never echo the contents of .env.
    with env_file.open(encoding="utf-8", newline="") as stream:
        text = stream.read()
    lines = text.splitlines(keepends=True)
    newline = "\r\n" if "\r\n" in text else "\n"
    found = False
    for index, line in enumerate(lines):
        if line.strip().startswith("MINI_APP_URL="):
            lines[index] = f"MINI_APP_URL={url}{newline}"
            found = True
    if not found:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += newline
        lines.append(f"MINI_APP_URL={url}{newline}")
    env_file.write_text("".join(lines), encoding="utf-8", newline="")
    print("MINI_APP_URL saved. Keep the tunnel running, then run:")
    print("docker compose up -d --no-deps --force-recreate chanteh")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="Start a free temporary HTTPS tunnel in this terminal.")
    parser.add_argument("--set-url", help="Save the tunnel HTTPS URL to MINI_APP_URL in .env (no other settings changed).")
    args = parser.parse_args()
    if args.set_url:
        save_url(args.set_url)
        return 0
    print("Local preview: http://127.0.0.1:7860/miniapp")
    print("No account, domain or payment is needed. The quick URL changes on each restart.")
    print("Keep this terminal open. Copy https://....trycloudflare.com from the tunnel output.")
    print("In another terminal, run:")
    print('python scripts/miniapp_tunnel.py --set-url "https://YOUR-TUNNEL.trycloudflare.com/miniapp"')
    binary = shutil.which("cloudflared")
    if binary:
        command = [binary, "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:7860"]
    else:
        try:
            networks = json.loads(subprocess.check_output([
                "docker", "inspect", "--format", "{{json .NetworkSettings.Networks}}", "chanteh-bot",
            ], text=True))
            network = next(iter(networks))
        except (FileNotFoundError, subprocess.CalledProcessError, ValueError, StopIteration):
            print("Start chanteh-bot with Docker Compose, or install cloudflared first.")
            return 1
        command = ["docker", "run", "--rm", "--name", "chanteh-miniapp-tunnel", "--network", network,
                   "cloudflare/cloudflared:latest", "tunnel", "--no-autoupdate", "--url", "http://chanteh-bot:7860"]
    print("Tunnel command: " + subprocess.list2cmdline(command), flush=True)
    if args.run:
        try:
            return subprocess.call(command, cwd=ROOT)
        except KeyboardInterrupt:
            return 130
        except FileNotFoundError:
            print("Install cloudflared (https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) or start Docker.")
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
