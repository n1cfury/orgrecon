#!/bin/sh
# Container entrypoint. Reports and the request history go to /data
# (a volume; docker/run.sh mounts the repo folder there, so Docker and
# native runs share one set of reports and one history).
set -eu

usage() {
  cat <<'EOF'
orgrecon container commands:
  scan <domain> [options]   run a lookup (options as for orgrecon.py, e.g. --light)
  history [N]               print the last N runs from the request history
  serve                     serve the reports read-only on $ORGRECON_PORT
  help                      this message
EOF
}

cmd="${1:-serve}"
[ $# -gt 0 ] && shift
case "$cmd" in
  scan)    exec python /app/orgrecon.py --out-dir /data "$@" ;;
  history) exec python /app/orgrecon.py --out-dir /data --history "$@" ;;
  serve)   exec python /app/docker/serve.py --dir /data --bind 0.0.0.0 --port "$ORGRECON_PORT" "$@" ;;
  help|-h|--help) usage ;;
  *) echo "unknown command: $cmd" >&2; usage >&2; exit 2 ;;
esac
