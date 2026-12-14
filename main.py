"""CLI entrypoint for CloudGameManager."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="CloudGameManager - Unified Cloud Game Backend Manager & Gateway")
    parser.add_argument("--host", default=None, help="Bind host (default from CGM_HOST or 0.0.0.0)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default from CGM_PORT or 5070)")
    parser.add_argument("--data-dir", default=None, help="Persistent data directory (default from CGM_DATA_DIR)")
    parser.add_argument("--token", default=None, help="Access token override (default from CGM_ACCESS_TOKEN)")
    parser.add_argument("--log-level", default=None, help="Log level (DEBUG, INFO, WARNING, ERROR)")
    parser.add_argument("--browser-path", default=None, help="Chromium/Chrome binary path")
    parser.add_argument("--headed", action="store_true", help="Run shared browser with visible window")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    import uvicorn

    from cloudgame_manager.config import ManagerConfig
    from cloudgame_manager.self_updater import EXIT_RESTART
    from cloudgame_manager.server import ManagerRuntime, create_app

    overrides = {
        "host": args.host,
        "port": args.port,
        "data_dir": args.data_dir,
        "access_token": args.token,
        "log_level": args.log_level.upper() if args.log_level else None,
        "browser_path": args.browser_path,
        "browser_headless": False if args.headed else None,
    }
    config = ManagerConfig.from_env(**overrides)
    runtime = ManagerRuntime(config)
    app = create_app(runtime)
    uv_config = uvicorn.Config(app, host=config.host, port=config.port, log_level=config.log_level.lower())
    server = uvicorn.Server(uv_config)
    runtime.attach_uvicorn_server(server)
    server.run()

    if runtime.restart_requested:
        if os.environ.get("CGM_SUPERVISED") == "1" or config.running_in_docker:
            return EXIT_RESTART
        os.execv(sys.executable, [sys.executable, *sys.argv])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
