# 0004: Python 3.12 or later, shipped on Debian 13 distroless

Status: accepted, 2026-12-21

## Context

Container images should hold as little as possible: no shell, no package manager, no root user. Google's distroless images meet that, but they carry whichever Python their Debian release ships, so the image decides the version we run. Compiled dependencies such as `uvloop` and `orjson` must be built for exactly that version.

`gcr.io/distroless/python3-debian13` reported Python 3.13.5 when checked on the date above.

## Decision

- Packages require Python 3.12 or later, and CI tests 3.12 and 3.13.
- Images are based on `python3-debian13`, pinned by digest.
- Development uses 3.13, to match what ships.
- The image build fails if the interpreter's minor version differs from the one the dependencies were built for.

## Consequences

- Python patch releases arrive when Debian ships them, not when Python does.
- Newer minor versions have to wait for the next Debian release, or for a different base image.
- With no shell in the image, debugging a running container needs an ephemeral debug container.
