#!/usr/bin/env bash
# Wait until an NVIDIA GPU stays continuously free, then run any command in its place (via `exec`).
# Ignores Graphic desktop processes (e.g. gdm/gnome-shell/Xorg using ~20 MiB); checks total VRAM < 256 MiB,
# GPU utilization <= 10%, and 0 Compute apps continuously for 15 minutes (900s, polling every 5s).
#
# Usage:
#   ./wait_for_gpu.sh [options] [--] <command> [args...]
#
# Options:
#   --gpu <id>          GPU index to watch (default: $GPU_ID or 0)
#   --max-mem <MiB>     Occupied VRAM must stay strictly below this (default: 256)
#   --max-util <pct>    Max GPU utilization % allowed (default: 10)
#   --interval <sec>    Seconds between checks (default: 5)
#   --hold <sec>        Continuous free duration required before launching (default: 900 = 15 min)
#   --allow-procs       Ignore Compute PIDs (judge only by memory & utilization)
#   --timeout <sec>     Optional max seconds to wait before exiting 124 (default: 0 = unlimited)
#   --check-only        Check once and exit 0 if free, 1 if busy (no command needed)
#   -h, --help          Show this help
#
# Examples:
#   ./wait_for_gpu.sh bash run_textworld_suite.sh --suite polish,simple
#   nohup ./wait_for_gpu.sh bash run_textworld_suite.sh > textworld_suite.log 2>&1 &
#   ./wait_for_gpu.sh --max-mem 256 --interval 5 --hold 900 -- python run_remote.py grids/textworld_simple.yaml

set -euo pipefail

GPU_ID="${GPU_ID:-0}"
MAX_MEM_MIB="${GPU_MAX_MEM_MIB:-256}"
MAX_UTIL="${GPU_MAX_UTIL:-10}"
INTERVAL="${GPU_POLL_SEC:-5}"
HOLD_SEC="${GPU_HOLD_SEC:-900}"
ALLOW_PROCS=0
TIMEOUT=0
CHECK_ONLY=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --gpu)         GPU_ID="$2"; shift 2 ;;
    --max-mem)     MAX_MEM_MIB="$2"; shift 2 ;;
    --max-util)    MAX_UTIL="$2"; shift 2 ;;
    --interval)    INTERVAL="$2"; shift 2 ;;
    --hold)        HOLD_SEC="$2"; shift 2 ;;
    --allow-procs) ALLOW_PROCS=1; shift ;;
    --timeout)     TIMEOUT="$2"; shift 2 ;;
    --check-only)  CHECK_ONLY=1; shift ;;
    --)            shift; break ;;
    -h|--help)
      sed -n '2,24p' "$0"
      exit 0
      ;;
    -*)
      echo "Unknown option: $1 (use -- before a command that starts with -, or --help)" >&2
      exit 2
      ;;
    *)
      break
      ;;
  esac
done

if [[ "$CHECK_ONLY" -eq 0 && $# -eq 0 ]]; then
  echo "ERROR: No command specified. Usage: $0 [options] [--] <command> [args...]" >&2
  exit 2
fi

if ! command -v nvidia-smi >/dev/null 2>&1; then
  echo "ERROR: nvidia-smi not found in PATH." >&2
  exit 1
fi

ts() { date "+%Y-%m-%d %H:%M:%S"; }

is_gpu_free() {
  local line mem util procs
  line="$(nvidia-smi --id="$GPU_ID" --query-gpu=memory.used,utilization.gpu --format=csv,noheader,nounits | head -n 1)"
  mem="$(echo "$line" | cut -d',' -f1 | tr -d '[:space:]')"
  util="$(echo "$line" | cut -d',' -f2 | tr -d '[:space:]')"
  # --query-compute-apps only lists Compute workloads (ignores Graphic apps like gdm/gnome-shell/Xorg)
  procs="$(nvidia-smi --id="$GPU_ID" --query-compute-apps=pid --format=csv,noheader 2>/dev/null | tr '\n' ',' | sed 's/,$//' | tr -d '[:space:]')"

  LAST_STATUS="mem=${mem:-?}MiB, util=${util:-?}%, compute_pids=${procs:-none}"
  [[ -n "$mem" && "$mem" =~ ^[0-9]+$ && "$mem" -lt "$MAX_MEM_MIB" ]] || return 1
  if [[ -n "$util" && "$util" =~ ^[0-9]+$ && "$util" -gt "$MAX_UTIL" ]]; then
    return 1
  fi
  if [[ "$ALLOW_PROCS" -eq 0 && -n "$procs" ]]; then
    return 1
  fi
  return 0
}

LAST_STATUS=""
if [[ "$CHECK_ONLY" -eq 1 ]]; then
  if is_gpu_free; then
    echo "[$(ts)] GPU $GPU_ID FREE ($LAST_STATUS)"
    exit 0
  else
    echo "[$(ts)] GPU $GPU_ID BUSY ($LAST_STATUS)"
    exit 1
  fi
fi

echo "[$(ts)] Watching GPU $GPU_ID (free if mem < ${MAX_MEM_MIB} MiB, util <= ${MAX_UTIL}%, compute_pids=$([[ $ALLOW_PROCS -eq 1 ]] && echo ignored || echo none); hold=${HOLD_SEC}s checking every ${INTERVAL}s)"
echo "[$(ts)] Queued command: $*"

START_EPOCH="$(date +%s)"
FREE_SINCE=""
LAST_BUSY_LOG=0
LAST_FREE_LOG=0

while true; do
  NOW="$(date +%s)"
  if is_gpu_free; then
    if [[ -z "$FREE_SINCE" ]]; then
      FREE_SINCE="$NOW"
      LAST_FREE_LOG="$NOW"
      echo "[$(ts)] GPU $GPU_ID FREE ($LAST_STATUS) — starting ${HOLD_SEC}s hold timer"
    fi
    FREE_FOR=$((NOW - FREE_SINCE))
    if [[ "$FREE_FOR" -ge "$HOLD_SEC" ]]; then
      echo "[$(ts)] GPU $GPU_ID stayed free for ${FREE_FOR}s/${HOLD_SEC}s. Launching: $*"
      exec "$@"
    elif [[ $((NOW - LAST_FREE_LOG)) -ge 60 ]]; then
      echo "[$(ts)] GPU $GPU_ID FREE ($LAST_STATUS) — held ${FREE_FOR}s/${HOLD_SEC}s"
      LAST_FREE_LOG="$NOW"
    fi
  else
    if [[ -n "$FREE_SINCE" ]]; then
      echo "[$(ts)] GPU $GPU_ID became BUSY again ($LAST_STATUS) — resetting hold timer"
      FREE_SINCE=""
      LAST_BUSY_LOG="$NOW"
    elif [[ $((NOW - LAST_BUSY_LOG)) -ge 60 ]]; then
      echo "[$(ts)] GPU $GPU_ID BUSY ($LAST_STATUS) — checking every ${INTERVAL}s"
      LAST_BUSY_LOG="$NOW"
    fi
  fi

  if [[ "$TIMEOUT" -gt 0 ]]; then
    ELAPSED=$((NOW - START_EPOCH))
    if [[ "$ELAPSED" -ge "$TIMEOUT" ]]; then
      echo "[$(ts)] ERROR: Timed out after ${ELAPSED}s waiting for GPU $GPU_ID." >&2
      exit 124
    fi
  fi

  sleep "$INTERVAL"
done
