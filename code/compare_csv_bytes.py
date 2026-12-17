"""Compare two CSVs without normalizing their bytes."""

import difflib
import hashlib
import sys
from pathlib import Path


def main():
    left, right = (Path(x).read_bytes() for x in sys.argv[1:3])
    if left != right:
        lines = difflib.unified_diff(left.decode().splitlines(True), right.decode().splitlines(True),
                                     fromfile="first", tofile="second")
        print("".join(lines)[:6000])
        return 1
    print(f"Byte-identical: {len(left):,} bytes; SHA-256 {hashlib.sha256(left).hexdigest()}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
