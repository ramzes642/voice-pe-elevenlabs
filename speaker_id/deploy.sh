#!/bin/sh
# Runs on the Pi as root from a copy of this folder (`make speaker-deploy`): fetches the speech model if it is not there, builds
# the image, tries it on another port and only then swaps the container. Voices and models stay in $HOME_DIR.
set -eu
cd "$(dirname "$0")"
HOME_DIR=/opt/speaker_id
RECS=/root/ha-config/rtbridge_rec
RELEASE=sherpa-onnx-nemo-ctc-giga-am-v3-russian-2025-12-16
MODEL=$HOME_DIR/models/gigaam-v3-ctc/model.int8.onnx
MODEL_SHA=f86ebfa0429ced91be6054fc344827e9c6c2572f3c318416cd974b06f66437ec

checks() { echo "$MODEL_SHA  $1" | sha256sum -c --status 2>/dev/null; }

answers() {  # port
  for _ in $(seq 60); do
    if curl -sf "http://127.0.0.1:$1/health" | grep -q '"hears": true'; then
      head -c 64000 /dev/urandom | curl -sf --data-binary @- "http://127.0.0.1:$1/hear" | grep -q '"words"'
      return
    fi
    sleep 1
  done
  return 1
}

start() {
  docker rm -f speaker-id >/dev/null 2>&1 || true
  docker run -d --name speaker-id --network host --restart unless-stopped \
    -v "$HOME_DIR/models:/models:ro" -v "$HOME_DIR/data:/data" -v "$RECS:/recs:ro" speaker-id:latest >/dev/null
}

if ! checks "$MODEL"; then
  echo "downloading the speech model (163 MB)"
  tmp=$(mktemp -d "$HOME_DIR/models/.download.XXXXXX")
  trap 'rm -rf "$tmp"' EXIT
  curl -fL --retry 3 -o "$tmp/model.tar.bz2" "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/$RELEASE.tar.bz2"
  tar -xjf "$tmp/model.tar.bz2" -C "$tmp" "$RELEASE/model.int8.onnx"
  checks "$tmp/$RELEASE/model.int8.onnx" || { echo "wrong checksum, the model is not installed" >&2; exit 1; }
  mkdir -p "$(dirname "$MODEL")"
  mv "$tmp/$RELEASE/model.int8.onnx" "$MODEL"
fi

docker build -t speaker-id:new .
docker rm -f speaker-id-new >/dev/null 2>&1 || true
docker run -d --name speaker-id-new --network host -e SPK_PORT=10411 -e SPK_DATA=/tmp/voices.json \
  -v "$HOME_DIR/models:/models:ro" speaker-id:new >/dev/null
if ! answers 10411; then
  docker logs --tail 20 speaker-id-new
  docker rm -f speaker-id-new >/dev/null
  echo "the new image does not answer, the old one keeps running" >&2
  exit 1
fi
docker rm -f speaker-id-new >/dev/null

docker tag speaker-id:latest speaker-id:previous 2>/dev/null || true
docker tag speaker-id:new speaker-id:latest
start
if ! answers 10410; then
  docker logs --tail 20 speaker-id
  docker tag speaker-id:previous speaker-id:latest
  start
  echo "the new container does not answer, went back to the previous image" >&2
  exit 1
fi
curl -s http://127.0.0.1:10410/health; echo
