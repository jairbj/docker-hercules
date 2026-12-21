#!/bin/bash
# Start the web console around Hercules, without changing helper commands.
set -euo pipefail

HERC_BIN_DIR="/home/hercules/herctest/herc4x/bin"

is_hercules_cmd() {
  case "$1" in
    hercules|herclin|"$HERC_BIN_DIR/hercules"|"$HERC_BIN_DIR/herclin")
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

if [ "$#" -gt 0 ] && ! is_hercules_cmd "$1"; then
  exec "$@"
fi

# Keep helper invocations such as `hercules --version` unchanged.
for arg in "$@"; do
  case "$arg" in
    -v|--version|--help|--help=*|-h)
      exec "$@"
      ;;
  esac
done

if [ "$#" -eq 0 ]; then
  cfg="${HERCULES_CNF:-}"
  if [ -z "$cfg" ]; then
    for candidate in ./hercules.cnf /home/hercules/hercules.cnf /etc/hercules/hercules.cnf; do
      if [ -f "$candidate" ]; then
        cfg="$candidate"
        break
      fi
    done
  fi
  if [ -n "$cfg" ]; then
    set -- herclin -f "$cfg"
  else
    set -- herclin
  fi
fi

exec python3 /opt/hercules-console/server.py -- "$@"
