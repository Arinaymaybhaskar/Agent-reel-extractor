#!/bin/sh
set -eu

if [ "$(id -u)" -eq 0 ]; then
    install -d -m 0700 -o reelresearch -g reelresearch /data/reelresearch
    exec gosu reelresearch "$@"
fi

exec "$@"
