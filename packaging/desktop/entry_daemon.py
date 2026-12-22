"""Точка входа демона в собранном виде (без консольного окна): ydsync-daemon."""
import sys

from ydsync.cli import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:] + ["daemon"]) or 0)
