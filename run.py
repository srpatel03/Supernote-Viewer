"""Entrypoint for the Supernote Viewer local Web-UI application."""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import webbrowser
from pathlib import Path

from waitress.server import create_server

from app.config import ConfigManager
from app.server import create_app


def _is_port_free(host: str, port: int) -> bool:
    """Return True if TCP port can be bound on host."""
    bind_host = "0.0.0.0" if host in ("0.0.0.0", "::") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((bind_host, port))
            return True
        except OSError:
            return False


def _find_free_port(host: str, start_port: int, max_attempts: int = 25) -> int:
    """Find an available TCP port starting at start_port."""
    for offset in range(max_attempts):
        candidate = start_port + offset
        if _is_port_free(host, candidate):
            return candidate
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _get_lan_ips() -> list[str]:
    """Discover non-loopback local IPv4 addresses for LAN sharing."""
    ips: list[str] = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            primary_ip = s.getsockname()[0]
            if not primary_ip.startswith("127.") and primary_ip not in ips:
                ips.insert(0, primary_ip)
    except OSError:
        pass
    return ips


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Supernote Viewer — Local Web-UI for Supernote (.note) notebooks"
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host interface to bind (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="TCP port to listen on (default: 8765)",
    )
    parser.add_argument(
        "--strict-port",
        action="store_true",
        help="Fail instead of picking the next free port if --port is in use",
    )
    parser.add_argument(
        "--lan",
        action="store_true",
        help="Listen on 0.0.0.0 so your laptop/desktop on the same Wi-Fi/LAN can connect",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open the default web browser",
    )
    parser.add_argument(
        "--folder",
        type=str,
        default=None,
        help="Optional local folder path to register and open at startup",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    project_root = Path(__file__).resolve().parent
    host = "0.0.0.0" if args.lan else args.host
    lan_mode = args.lan or host == "0.0.0.0"

    if args.strict_port:
        port = args.port
        if not _is_port_free(host, port):
            print(f"Error: port {port} is already in use.", file=sys.stderr)
            return 1
    else:
        port = _find_free_port(host, args.port)

    config_mgr = ConfigManager(project_root)
    if args.folder:
        folder_path = Path(args.folder).expanduser().resolve()
        if folder_path.is_dir():
            entry = config_mgr.add_saved_folder(str(folder_path))
            config_mgr.set_active_source("local", entry["path"], entry["name"])
        else:
            print(f"Warning: --folder path does not exist: {folder_path}", file=sys.stderr)

    server_holder: dict[str, object] = {}

    def _shutdown() -> None:
        print("\nExit requested from Web UI — shutting down Supernote Viewer...")
        srv = server_holder.get("server")
        if srv is not None:
            try:
                srv.close()
            except Exception:
                pass
        threading.Timer(0.4, lambda: os._exit(0)).start()

    app = create_app(
        project_root=project_root,
        config_mgr=config_mgr,
        lan_mode=lan_mode,
        shutdown_callback=_shutdown,
    )

    local_url = f"http://127.0.0.1:{port}"
    print("=" * 60)
    print("  Supernote Viewer Web-UI")
    print("=" * 60)
    print(f"  Local URL : {local_url}")
    if lan_mode:
        lan_ips = _get_lan_ips()
        if lan_ips:
            for ip in lan_ips:
                print(f"  LAN URL   : http://{ip}:{port}")
        else:
            print(f"  LAN Mode  : Listening on 0.0.0.0:{port}")
    print("  Use the Exit button in the browser (or Ctrl+C) to close.")
    print("=" * 60)

    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(local_url)).start()

    server = create_server(app, host=host, port=port, threads=12)
    server_holder["server"] = server
    try:
        server.run()
    except KeyboardInterrupt:
        print("\nShutting down Supernote Viewer...")
    finally:
        try:
            server.close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
