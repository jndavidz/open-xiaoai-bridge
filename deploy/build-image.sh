#!/usr/bin/env bash
# bridge 镜像构建（WSL 侧权威路径）。
#
# 纪律（用户定，全仓统一）：镜像构建必须在 WSL 侧完成；每次构建第一步强制 preflight；
# 以仓库为唯一权威（形态来自仓库，NAS .env 只承载值）；构建后校验镜像产物，杜绝
# 「构建完但容器没用上新镜像 / 版本漂移 / 更新未应用」。
#
# 取代 REBUILD.md 旧「路径 B：NAS 本地编译」与文档里手敲的 docker build——
# 那些路径会绕过 preflight、且可能在 NAS 侧构建（慢 + 漂移）。
#
# 用法（WSL，仓库根或任意目录）：bash deploy/build-image.sh
# 前置：deploy/.env.example 对应键已在 NAS .env 配好（preflight 会校验）。
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
cd "$REPO"
export DOCKER_CONFIG="${DOCKER_CONFIG:-/tmp/docker-config}"
IMAGE="open-xiaoai-bridge:home"

echo "=== [0] 强制 preflight（每次构建必检；镜像新鲜度由部署后复检）==="
PREFLIGHT_SKIP_IMAGE=1 bash "$HERE/preflight-deploy.sh" || { echo "preflight 未通过，禁止构建镜像"; exit 1; }

echo "=== [0b] WSL 侧确认（docker 必须可用；NAS 上跑此脚本会在 preflight 的 batch ssh 阶段暴露）==="
command -v docker >/dev/null || { echo "docker 不可用：请在 WSL 内运行本脚本"; exit 1; }

echo "=== [1] 备份当前 :home 镜像为回滚 tag ==="
CUR_ID="$(docker images --format '{{.ID}}' "$IMAGE" 2>/dev/null | head -1)"
if [ -n "$CUR_ID" ]; then
  docker tag "$CUR_ID" open-xiaoai-bridge:rollback-pre-build && echo "rollback tag -> $CUR_ID"
fi

echo "=== [2] WSL 侧 docker build（构建上下文 = bridge 仓库根）==="
echo "VERSION/lock 门禁已内建为 Dockerfile 早层（uv lock --check）"
docker build -t "$IMAGE" . 2>&1 | tail -8

echo "=== [3] 校验镜像产物（防「构建未应用」）==="
NEW_ID="$(docker images --format '{{.ID}}' "$IMAGE" 2>/dev/null | head -1)"
[ -n "$NEW_ID" ] || { echo "构建后镜像不存在，中止"; exit 1; }
echo "镜像 $IMAGE = $NEW_ID"
docker run --rm --entrypoint sh "$IMAGE" -c 'test -f /app/core/services/api_server.py && echo "镜像内含 core/ 代码 OK" || echo "WARN: 镜像内无 core/"' 2>&1 | tail -2

echo "=== DONE（WSL 侧镜像已构建；推 NAS 用 deploy/upgrade-image.sh，它内部会再跑 preflight）==="
