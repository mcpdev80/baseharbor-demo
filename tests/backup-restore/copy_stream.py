#!/usr/bin/env python3
"""Copy stdin bytes to stdout and an artifact file, like tee without text decoding."""
import os
import sys


def main():
    if len(sys.argv) != 2:
        print("usage: copy_stream.py ARTIFACT", file=sys.stderr)
        return 2
    output_open = True
    with open(sys.argv[1], "wb") as artifact:
        while True:
            chunk = sys.stdin.buffer.read1(65536)
            if not chunk:
                break
            artifact.write(chunk)
            if output_open:
                # Downstream assertions may finish reading before the artifact
                # is complete. Preserve all remaining bytes in that case.
                pending = memoryview(chunk)
                try:
                    while pending:
                        pending = pending[os.write(sys.stdout.fileno(), pending):]
                except BrokenPipeError:
                    output_open = False
        artifact.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
