#!/usr/bin/env bash
# v4：Docker 跑 Ollama（走腾讯云内网镜像源，绕开 GitHub）+ ModelScope GGUF
set -euo pipefail
MODEL_DIR=/opt/ollama-models
GGUF_DIR=/opt/gguf
GGUF_NAME=qwen2.5-1.5b-instruct-q4_k_m.gguf
log(){ printf '\n==> %s\n' "$*"; }

log "step1 install docker"
apt-get install -y docker.io >/dev/null 2>&1
systemctl enable --now docker >/dev/null 2>&1 || true
mkdir -p /etc/docker
cat > /etc/docker/daemon.json <<'EOF'
{ "registry-mirrors": ["https://mirror.ccs.tencentyun.com"] }
EOF
systemctl restart docker
docker --version

log "step2 pull ollama/ollama image"
docker pull ollama/ollama:latest
docker images | grep ollama

log "step3 run ollama container"
mkdir -p "$MODEL_DIR" "$GGUF_DIR"
docker rm -f ollama 2>/dev/null || true
docker run -d --name ollama --restart unless-stopped \
  -p 127.0.0.1:11434:11434 \
  -v "$MODEL_DIR:/root/.ollama" \
  -v "$GGUF_DIR:/opt/gguf" \
  -e OLLAMA_KEEP_ALIVE=30m \
  -e OLLAMA_MAX_LOADED_MODELS=1 \
  -e OLLAMA_NUM_PARALLEL=1 \
  ollama/ollama:latest
sleep 4
curl -sf http://127.0.0.1:11434/api/version && echo "  API OK"

log "step4 download gguf (modelscope)"
if [ ! -f "$GGUF_DIR/$GGUF_NAME" ]; then
  curl -fL --retry 3 --connect-timeout 20 --max-time 1800 \
    -o "$GGUF_DIR/$GGUF_NAME" \
    "https://modelscope.cn/models/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/master/$GGUF_NAME"
fi
du -h "$GGUF_DIR/$GGUF_NAME"

log "step5 register qwen2.5:1.5b"
printf 'FROM /opt/gguf/%s\n' "$GGUF_NAME" > /tmp/Modelfile
docker cp /tmp/Modelfile ollama:/tmp/Modelfile
docker exec ollama ollama create qwen2.5:1.5b -f /tmp/Modelfile
docker exec ollama ollama list

log "step6 smoke test"
curl -sf --max-time 180 -X POST http://127.0.0.1:11434/api/generate \
  -d '{"model":"qwen2.5:1.5b","prompt":"只回答两个字：正常","stream":false,"options":{"num_predict":8}}' \
  | head -c 300
echo
echo "DONE_ALL"
