"""Root entry point for direct invocation; canonical CLI lives in gateway.cli."""

from gateway.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
