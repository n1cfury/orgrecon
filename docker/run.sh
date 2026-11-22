#!/usr/bin/env bash
# Run orgrecon in Docker. Native use (python orgrecon.py ...) is unchanged;
# this is an alternative. Reports and the request history are written to
# the repo folder by default, the same place native runs put them, so both
# share one history (container runs are flagged in it).
#
#   docker/run.sh scan target.com            # run a lookup
#   docker/run.sh serve                      # view reports in a browser (asks for a port)
#   docker/run.sh serve --port 9090          # ...or give one; also $ORGRECON_PORT
#   docker/run.sh history 10                 # last 10 runs
#   docker/run.sh build                      # rebuild the image after code changes
set -euo pipefail

IMAGE="${ORGRECON_IMAGE:-orgrecon}"
DEFAULT_PORT=8765          # not 8080: that's often taken by other dev servers
CONTAINER_PORT=8765        # fixed inside the container; only the host side varies
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DATA_DIR="${ORGRECON_DATA:-$REPO_DIR}"
PORT="${ORGRECON_PORT:-}"
BIND=127.0.0.1             # viewer reachable from this machine only
REBUILD=0
DRY_RUN="${ORGRECON_DRY_RUN:-0}"   # 1 = print the docker command instead of running it

usage() {
  cat <<EOF
Usage: docker/run.sh [options] <command> [args]

Commands:
  scan <domain> [opts]   Run a lookup. opts are orgrecon.py options, e.g. --light, --skip sec
  serve                  Serve the reports read-only at http://localhost:<port>/
  history [N]            Print the last N runs from the request history (default 20)
  build                  Build (or rebuild) the Docker image

Options:
  --port N        Host port for 'serve' (default: \$ORGRECON_PORT, else asks; suggested $DEFAULT_PORT)
  --data DIR      Folder for reports and history (default: the repo folder, shared with native runs)
  --public        Let other machines on your network reach 'serve' (default: this machine only)
  --rebuild       Rebuild the image before running
  -h, --help      This message

Environment: RECON_CONTACT and RECON_DOH_URL are passed into the container.
EOF
}

die() { echo "error: $*" >&2; exit 2; }

valid_port() { [[ "$1" =~ ^[0-9]{1,5}$ ]] && (( 10#$1 >= 1 && 10#$1 <= 65535 )); }

# Something is listening if a TCP connect succeeds (bash's /dev/tcp; no extra tools).
port_in_use() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

port_owner() {
  command -v lsof >/dev/null 2>&1 || return 0
  lsof +c 0 -nP -iTCP:"$1" -sTCP:LISTEN 2>/dev/null | awk 'NR==2 {print $1 " (pid " $2 ")"}'
}

port_problem() {   # prints why a port can't be used; prints nothing if it's fine
  if ! valid_port "$1"; then
    echo "'$1' isn't a port number (use 1-65535)"
  elif port_in_use "$((10#$1))"; then
    local who; who="$(port_owner "$((10#$1))")"
    echo "port $((10#$1)) is already in use${who:+ by $who}"
  fi
}

choose_port() {
  local problem
  if [[ -z "$PORT" && -t 0 ]]; then
    while :; do
      read -r -p "Port to serve reports on [$DEFAULT_PORT]: " PORT
      PORT="${PORT:-$DEFAULT_PORT}"
      problem="$(port_problem "$PORT")"
      [[ -z "$problem" ]] && break
      echo "$problem; pick another." >&2
    done
  fi
  PORT="${PORT:-$DEFAULT_PORT}"
  problem="$(port_problem "$PORT")"
  [[ -z "$problem" ]] || die "$problem. Choose another with --port <N> (or ORGRECON_PORT=<N>)."
  PORT=$((10#$PORT))
}

run() {
  if [[ "$DRY_RUN" == 1 ]]; then
    printf '%q ' "$@"; echo
  else
    "$@"
  fi
}

ensure_docker() {
  [[ "$DRY_RUN" == 1 ]] && return 0
  command -v docker >/dev/null 2>&1 || die "docker not found. Install Docker Desktop, or run natively: python orgrecon.py <domain>"
  docker info >/dev/null 2>&1 || die "Docker isn't running. Start Docker Desktop and try again."
}

build_image() {
  run docker build -f "$REPO_DIR/docker/Dockerfile" -t "$IMAGE" "$REPO_DIR"
}

ensure_image() {
  if [[ "$REBUILD" == 1 ]] || { [[ "$DRY_RUN" != 1 ]] && ! docker image inspect "$IMAGE" >/dev/null 2>&1; }; then
    build_image
  fi
}

# ---- options (before the command; 'serve' also takes them after) ----------
parse_opt() {   # returns the number of args consumed, 0 if $1 isn't an option
  case "$1" in
    --port)    [[ $# -ge 2 ]] || die "--port needs a value"; PORT="$2"; return 2 ;;
    --port=*)  PORT="${1#--port=}"; return 1 ;;
    --data)    [[ $# -ge 2 ]] || die "--data needs a folder"; DATA_DIR="$2"; return 2 ;;
    --data=*)  DATA_DIR="${1#--data=}"; return 1 ;;
    --public)  BIND=0.0.0.0; return 1 ;;
    --rebuild) REBUILD=1; return 1 ;;
    -h|--help) usage; exit 0 ;;
  esac
  return 0
}

while [[ $# -gt 0 ]]; do
  set +e; parse_opt "$@"; n=$?; set -e
  [[ $n -eq 0 ]] && break
  shift "$n"
done
[[ $# -gt 0 ]] || { usage >&2; exit 2; }
cmd="$1"; shift

[[ -d "$DATA_DIR" ]] || die "data folder not found: $DATA_DIR"
DATA_DIR="$(cd "$DATA_DIR" && pwd)"

# Your UID/GID, so reports in the mounted folder are owned by you.
run_args=(--rm --init --user "$(id -u):$(id -g)" -v "$DATA_DIR:/data")
for v in RECON_CONTACT RECON_DOH_URL; do
  [[ -n "${!v:-}" ]] && run_args+=(-e "$v")
done

case "$cmd" in
  build)
    ensure_docker; build_image ;;
  scan)
    [[ $# -gt 0 ]] || die "scan needs a domain, e.g. docker/run.sh scan example.com"
    ensure_docker; ensure_image
    # The container prints /data/<domain>.html; show the path on this machine.
    run docker run "${run_args[@]}" "$IMAGE" scan "$@" | sed "s#^/data/#$DATA_DIR/#" ;;
  history)
    ensure_docker; ensure_image
    run docker run "${run_args[@]}" "$IMAGE" history "$@" ;;
  serve)
    while [[ $# -gt 0 ]]; do
      set +e; parse_opt "$@"; n=$?; set -e
      [[ $n -eq 0 ]] && die "unknown serve option: $1"
      shift "$n"
    done
    ensure_docker; choose_port; ensure_image
    [[ "$BIND" == 0.0.0.0 ]] && echo "warning: --public: anyone on your network can read these reports." >&2
    [[ -t 0 && -t 1 ]] && run_args+=(-it)
    echo "Open http://localhost:$PORT/  (Ctrl+C to stop)" >&2
    run docker run "${run_args[@]}" --name "orgrecon-serve-$PORT" \
      -p "$BIND:$PORT:$CONTAINER_PORT" -e "ORGRECON_HOST_PORT=$PORT" "$IMAGE" serve ;;
  help)
    usage ;;
  *)
    die "unknown command: $cmd (try --help)" ;;
esac
