"""Командная строка в собранном виде: ydsync (login, status, autostart …)."""
import sys

from ydsync.cli import main

if __name__ == "__main__":
    sys.exit(main() or 0)
