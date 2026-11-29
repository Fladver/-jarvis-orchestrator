"""Internal Linux launch gate; execute only a complete authorized pipe payload.

This trusted helper starts with Python isolation and an empty environment. It
does not inspect user configuration or consume the target's stdin. The sole
writer belongs to the coordinator, so death before release closes the pipe.
"""
from __future__ import annotations

import json
import os
import sys


def main() -> int:
    descriptor = int(sys.argv[1])
    expected = int(sys.argv[2])
    payload = bytearray()
    try:
        while len(payload) <= expected:
            chunk = os.read(descriptor, min(64 * 1024, expected + 1 - len(payload)))
            if not chunk:
                break
            payload.extend(chunk)
    finally:
        os.close(descriptor)
    if len(payload) != expected:
        return 125
    try:
        launch = json.loads(payload)
        argv, environment = launch["argv"], launch["env"]
        os.execvpe(argv[0], argv, environment)
    except FileNotFoundError:
        print("Worker executable was not found.", file=sys.stderr)
        return 127
    except (OSError, TypeError, ValueError, KeyError):
        print("Worker executable could not be started.", file=sys.stderr)
        return 126
    return 126  # exec only returns by raising; retained as a fail-closed default.


if __name__ == "__main__":
    sys.exit(main())
