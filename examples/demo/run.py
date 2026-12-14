"""Generate two revisions in a temporary repository and run the offline demo."""

import sys

from aftermess.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main(["demo", *sys.argv[1:]]))
