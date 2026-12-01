#!/bin/bash
# Run a command with one private broker; never remove a container on a bad volume receipt.
set -euo pipefail
: "${INVOCATION_ID:?systemd invocation required}"
[[ "$INVOCATION_ID" =~ ^[a-f0-9]{32}$ ]]
name="cpi-f5c-r9b-redis-${INVOCATION_ID:0:12}";vol="$name-data";key=cpi.f5c.r9b.redis
image=sha256:858f009f9709ce576febc734aa78b8f6d624b82571f9ddb6bda4377c833b3499
volume(){ docker volume inspect -f "{{.Name}}|{{.Driver}}|{{.CreatedAt}}|{{.Mountpoint}}|{{index .Labels \"$key\"}}" "$vol"; }
consumers(){ docker ps -aq --no-trunc --filter "volume=$vol"; }
test "$(docker image inspect -f '{{.Id}}' redis:7-alpine)" = "$image"
existing="$(docker ps -aq --filter "name=^/$name$")";test -z "$existing"
existing="$(docker volume ls -q --filter "name=^$vol$")";test -z "$existing"
test "$(docker volume create --label "$key=$INVOCATION_ID" "$vol")" = "$vol"
receipt="$(volume)";[[ "$receipt" == "$vol|local|"*"|$INVOCATION_ID" ]]
cid=
clean(){
  rc=$?;trap - EXIT
  # An incomplete run or a substituted/missing volume is retained intact.
  [[ "$cid" =~ ^[a-f0-9]{64}$ ]] || exit 2
  current="$(volume)" || exit 2;test "$current" = "$receipt" || exit 2
  container="$(docker inspect -f "{{.Id}}|{{index .Config.Labels \"$key\"}}|{{range .Mounts}}{{.Type}}:{{.Name}}:{{.Destination}}{{end}}" "$cid")" || exit 2
  test "$container" = "$cid|$INVOCATION_ID|volume:$vol:/data" || exit 2
  attached="$(consumers)" || exit 2;test "$attached" = "$cid" || exit 2
  current="$(volume)" || exit 2;test "$current" = "$receipt" || exit 2
  docker rm -f "$cid" >/dev/null || exit 2
  current="$(volume)" || exit 2;test "$current" = "$receipt" || exit 2
  attached="$(consumers)" || exit 2;test -z "$attached" || exit 2
  docker volume rm "$vol" >/dev/null || exit 2
  exit "$rc"
}
trap clean EXIT
cid="$(docker run --pull never -d --name "$name" --label "$key=$INVOCATION_ID" --cpu-shares 128 -p 127.0.0.1::6379 --mount "type=volume,src=$vol,dst=/data" "$image" redis-server --save '' --appendonly no)"
[[ "$cid" =~ ^[a-f0-9]{64}$ ]];addr="$(docker port "$cid" 6379/tcp)"
[[ "$addr" =~ ^127\.0\.0\.1:[0-9]+$ && "${addr##*:}" != 6379 ]]
deadline=$((SECONDS+60))
until reply="$(timeout 5 docker exec "$cid" redis-cli --raw ping)" && test "$reply" = PONG;do
  test "$SECONDS" -lt "$deadline" && test "$(docker inspect -f '{{.State.Running}}' "$cid")" = true || exit 3;sleep 0.25
done
export CLINIC_BROKER_GATE=required CLINIC_WORKER_GATE_BROKER_URL="redis://$addr/0"
python -c 'import os,redis; assert redis.Redis.from_url(os.environ["CLINIC_WORKER_GATE_BROKER_URL"],socket_connect_timeout=3,socket_timeout=3).ping()'
"$@"
