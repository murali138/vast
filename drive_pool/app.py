"""Application launcher for DrivePool Multi-Account Google Drive Aggregator."""
import argparse
import os
import sys
import webbrowser

if __package__ is None or __package__ == "":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from drive_pool.server import create_server


def _default_host() -> str:
    if os.environ.get("DRIVE_POOL_HOST"):
        return os.environ["DRIVE_POOL_HOST"]
    if os.environ.get("RENDER") or os.environ.get("PORT"):
        return "0.0.0.0"
    return "127.0.0.1"


def _default_port() -> int:
    return int(os.environ.get("DRIVE_POOL_PORT") or os.environ.get("PORT") or "8095")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run DrivePool Unified Multi-Google Drive Dashboard")
    parser.add_argument(
        "--host",
        default=_default_host(),
        help="Bind host (defaults to 0.0.0.0 on Render/cloud, 127.0.0.1 locally)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_default_port(),
        help="Port (reads DRIVE_POOL_PORT or PORT env var; default 8095)",
    )
    parser.add_argument("--no-browser", action="store_true", help="Do not open browser automatically")
    args = parser.parse_args()

    is_cloud = bool(os.environ.get("RENDER") or os.environ.get("PUBLIC_BASE_URL"))
    server = create_server(host=args.host, port=args.port)
    actual_port = server.server_address[1]
    public_url = (
        os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
        or os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
        or f"http://127.0.0.1:{actual_port}"
    )

    print("=" * 68)
    print("  DrivePool — Unified Multi-Account Google Drive Storage")
    print(f"  Listening On      : {args.host}:{actual_port}")
    print(f"  Dashboard URL     : {public_url}")
    print(f"  OAuth Callback URI: {public_url}/api/oauth/callback")
    if os.environ.get("DRIVE_POOL_PASSWORD"):
        print("  Access Auth       : HTTP Basic Auth ENABLED")
    elif is_cloud:
        print("  WARNING           : Set DRIVE_POOL_PASSWORD to protect this public URL!")
    print("  Pool free 15 GB + 15 GB = 30 GB (and beyond) in one dashboard.")
    print("  Press Ctrl+C to stop.")
    print("=" * 68, flush=True)

    if not args.no_browser and not is_cloud:
        webbrowser.open(public_url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down DrivePool server...")
        server.shutdown()


if __name__ == "__main__":
    main()
