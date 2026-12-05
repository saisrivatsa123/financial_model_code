#!/usr/bin/env bash
set -Eeuo pipefail

DEPLOY_ID=${1:?Deployment ID required}
[[ "$DEPLOY_ID" =~ ^[0-9]+-[0-9]+$ ]] || exit 2
NAME=finance-ai
BACKUP=finance-ai-rollback
IMAGE="private-finance-ai:deploy-$DEPLOY_ID"
ARCHIVE="$HOME/finance-$DEPLOY_ID.tar.gz"
SCRIPT="$HOME/deploy-$DEPLOY_ID.sh"
ENV_FILE="$HOME/financial_model_code/.env"
STATE="$HOME/.local/state/finance-deploy"
mkdir -p "$STATE"
exec 9>"$STATE/iap-deploy.lock"
flock -n 9 || { echo 'Another deployment is active'; exit 1; }

# Never print environment values or application logs to the public Actions log.
SWAPPED=0
STOPPED=0
COMMITTED=0
cleanup() {
    rc=$?
    trap - EXIT
    set +e
    if (( rc != 0 && COMMITTED == 0 )); then
        if (( SWAPPED )); then
            echo 'Deployment failed; restoring previous container.'
            docker rm -f "$NAME" >/dev/null 2>&1 || true
            if docker rename "$BACKUP" "$NAME" && docker start "$NAME" >/dev/null; then
                echo 'Previous container restarted.'
            else
                echo 'Rollback failed; inspect containers on VM immediately.' >&2
            fi
        elif (( STOPPED )); then
            docker start "$NAME" >/dev/null || echo 'Previous container could not restart.' >&2
        fi
        docker image rm "$IMAGE" >/dev/null 2>&1 || true
    fi
    rm -f -- "$ARCHIVE" "$SCRIPT"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

# Check required local resources before stopping anything.
test -s "$ARCHIVE"
test -r "$ENV_FILE"
test -d "$HOME/finance-data"
test -d "$HOME/streamlit-config"
docker volume inspect finance-model-cache >/dev/null
docker inspect "$NAME" >/dev/null
[[ $(docker inspect -f '{{.State.Running}}' "$NAME") == true ]]
[[ $(docker inspect -f '{{.HostConfig.NetworkMode}}' "$NAME") == host ]]
[[ $(docker info -f '{{.Architecture}}') =~ ^(x86_64|amd64)$ ]]

# Load image while the old app is running. No VM internet access required.
echo 'Loading new image...'
docker load -i "$ARCHIVE"
docker image inspect "$IMAGE" >/dev/null
rm -f -- "$ARCHIVE"

# Keep one previous container for rollback, not an unlimited number.
if docker container inspect "$BACKUP" >/dev/null 2>&1; then
    [[ $(docker inspect -f '{{.State.Running}}' "$BACKUP") == false ]]
    old_tag=$(docker inspect -f '{{.Config.Image}}' "$BACKUP")
    docker rm "$BACKUP" >/dev/null
    if [[ "$old_tag" =~ ^private-finance-ai:deploy-[0-9]+-[0-9]+$ && "$old_tag" != "$IMAGE" ]]; then
        docker image rm "$old_tag" >/dev/null 2>&1 || true
    fi
fi

echo 'Replacing container...'
STOPPED=1
docker stop "$NAME" >/dev/null
docker rename "$NAME" "$BACKUP"
SWAPPED=1

docker run -d --pull never \
    --name "$NAME" \
    --restart unless-stopped \
    --network host \
    --env-file "$ENV_FILE" \
    -e PORT=8501 \
    -v "$HOME/finance-data:/app/data" \
    -v "$HOME/streamlit-config:/root/.streamlit" \
    -v finance-model-cache:/tmp \
    "$IMAGE" >/dev/null

# Require consecutive successful checks to reduce false positives.
healthy=0
for ((i=0; i<90; i++)); do
    if [[ $(docker inspect -f '{{.State.Running}}' "$NAME") == true ]] && \
        [[ $(docker inspect -f '{{.RestartCount}}' "$NAME") == 0 ]] && \
        curl -fsS --max-time 3 http://127.0.0.1:8501/_stcore/health >/dev/null; then
        healthy=$((healthy + 1))
        if (( healthy >= 3 )); then break; fi
    else
        healthy=0
    fi
    sleep 2
done
if (( healthy < 3 )); then
    echo 'New Streamlit container failed health checks.' >&2
    exit 1
fi
COMMITTED=1
printf '%s\n' "$IMAGE" > "$STATE/deployed_image" || true
echo 'Deployment successful. Previous container retained as finance-ai-rollback.'
docker ps --filter "name=^/${NAME}$" --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'
