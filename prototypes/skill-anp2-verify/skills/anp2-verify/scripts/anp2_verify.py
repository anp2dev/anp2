#!/usr/bin/env python3
"""Run the read-only verification commands from the companion package."""

try:
    from anp2_mcp_server.verify_cli import main
except ModuleNotFoundError as error:
    raise SystemExit("Install anp2-mcp-server 0.4.0 and its dependencies in this Python environment.") from error

if __name__ == "__main__":
    main()
