#!/bin/sh
# Runs inside the ESPHome container (`make build`): our patches on top of its ESPHome, then the build. The container is
# thrown away afterwards. A patch that no longer applies: that ESPHome has the fix already, or it needs porting.
set -e
for p in /config/patches/*.patch; do
  patch -d /esphome -p1 --no-backup-if-mismatch < "$p"
done
exec /entrypoint.sh compile "$@"
