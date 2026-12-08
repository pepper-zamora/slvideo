#!/bin/bash
# Run slvideo by hand with the service's settings, e.g. `./slvideo login`.
# Use as the jellyfin user: sudo -u jellyfin /var/lib/jellyfin/slvideo/slvideo login
set -euo pipefail
cd /var/lib/jellyfin/slvideo
set -a
. ./slvideo.env
set +a
cd app
exec /var/lib/jellyfin/slvideo/venv/bin/python -m slvideo "$@"
