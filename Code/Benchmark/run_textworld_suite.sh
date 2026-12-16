#!/usr/bin/env bash
# Unattended multi-game TextWorld runner for the physical GPU machine (e.g. RTX 4090, 24 GB VRAM).
# Safely resumable if interrupted: every finished game is saved atomically to `results/` and skipped on re-run,
# and existing strictnothink records in `results_cooking100/baselines` and `results_ood_treasure_hunter/baselines`
# are reused automatically via `--read`.
#
# Suites (executed in priority / speed order by default):
#   polish   : grids/cooking_strict_polish.yaml       (8B & 14B clean strictnothink cooking gaps: 450 games left)
#   simple   : grids/textworld_simple.yaml            (Simple Game, 50 seeds x 6 modes, short episodes)
#   coin     : grids/textworld_coin_collector.yaml    (Coin Collector L5,7,9,11,13 x S1-10 x 8 modes)
#   treasure : grids/textworld_treasure_hunter.yaml   (Treasure Hunter L15,18,20,23,25 x S1-10 x 8 modes; reuses 8B)
#
# Usage:
#   # Preflight check (no GPU needed; shows exact played/left counts & estimated tokens):
#   bash run_textworld_suite.sh --dry-run
#
#   # Run only cooking polish + simple on 8B & 14B first:
#   bash run_textworld_suite.sh --suite polish,simple --models Qwen/Qwen3-8B-FP8,Qwen/Qwen3-14B-AWQ
#
#   # Launch full suite unattended overnight (survives SSH disconnect):
#   nohup bash run_textworld_suite.sh > textworld_suite.log 2>&1 &
#   tail -f textworld_suite.log
#
#   # Wait until the GPU stays idle (<256 MiB used & no compute PIDs for 15 min, checking every 5s), then launch:
#   nohup bash run_textworld_suite.sh --wait-gpu > textworld_suite.log 2>&1 &
#   tail -f textworld_suite.log
#
#   # Quick 4-game smoke test per model on GPU before overnight launch:
#   bash run_textworld_suite.sh --suite simple --models Qwen/Qwen3-8B-FP8 --limit 4

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

DRY_RUN=0
WAIT_GPU=0
SUITES="polish,simple,coin,treasure"
MODELS_CSV=""
LIMIT=""
PYTHON="${PYTHON:-python}"
RESULTS_DIR="${RESULTS_DIR:-results}"
N_PARALLEL="${N_PARALLEL:-auto}"
NO_FP8_KV_CACHE="${NO_FP8_KV_CACHE:-1}"
MAX_MODEL_LEN="${MAX_MODEL_LEN:-24576}"
VLLM_USE_FLASHINFER_SAMPLER="${VLLM_USE_FLASHINFER_SAMPLER:-0}"
GPU_MEM_UTIL="${GPU_MEM_UTIL:-0.9}"
GPU_ID="${GPU_ID:-0}"
GPU_MAX_MEM_MIB="${GPU_MAX_MEM_MIB:-256}"
GPU_POLL_SEC="${GPU_POLL_SEC:-5}"
GPU_HOLD_SEC="${GPU_HOLD_SEC:-900}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --wait-gpu) WAIT_GPU=1; shift ;;
    --suite) SUITES="$2"; shift 2 ;;
    --models) MODELS_CSV="$2"; shift 2 ;;
    --limit) LIMIT="$2"; shift 2 ;;
    --n-parallel) N_PARALLEL="$2"; shift 2 ;;
    --results) RESULTS_DIR="$2"; shift 2 ;;
    -h|--help)
      sed -n '2,29p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown argument: $1 (try --help)" >&2
      exit 2
      ;;
  esac
done

if [[ "$SUITES" == "all" ]]; then
  SUITES="polish,simple,coin,treasure"
fi

# Build --read list from existing results folders so already-played games are never repeated.
READ_DIRS=()
for d in results results_cooking100/baselines results_ood_treasure_hunter/baselines; do
  if [[ -d "$d" ]]; then
    READ_DIRS+=("$d")
  fi
done

MODEL_ARGS=()
if [[ -n "$MODELS_CSV" ]]; then
  IFS=',' read -r -a _marr <<< "$MODELS_CSV"
  MODEL_ARGS=(--model "${_marr[@]}")
fi

LIMIT_ARGS=()
if [[ -n "$LIMIT" ]]; then
  LIMIT_ARGS=(--limit "$LIMIT")
fi

ts() { date "+%Y-%m-%d %H:%M:%S"; }
banner() {
  echo ""
  echo "================================================================================"
  echo "[$(ts)] $1"
  echo "================================================================================"
}

grid_for_suite() {
  case "$1" in
    polish)   echo "grids/cooking_strict_polish.yaml" ;;
    simple)   echo "grids/textworld_simple.yaml" ;;
    coin)     echo "grids/textworld_coin_collector.yaml" ;;
    treasure) echo "grids/textworld_treasure_hunter.yaml" ;;
    *)
      echo "Unknown suite: '$1' (expected polish, simple, coin, treasure, or all)" >&2
      exit 2
      ;;
  esac
}

IFS=',' read -r -a SUITE_LIST <<< "$SUITES"
for s in "${SUITE_LIST[@]}"; do
  g="$(grid_for_suite "$s")"
  if [[ ! -f "$g" ]]; then
    echo "ERROR: Missing grid file: $SCRIPT_DIR/$g" >&2
    exit 1
  fi
done

banner "PREFLIGHT CHECK (suites: ${SUITE_LIST[*]} | models: ${MODELS_CSV:-ALL} | n_parallel=$N_PARALLEL | max_model_len=$MAX_MODEL_LEN)"
for s in "${SUITE_LIST[@]}"; do
  g="$(grid_for_suite "$s")"
  echo "--- [$s] $g ---"
  "$PYTHON" -u run.py "$g" \
    --results "$RESULTS_DIR" \
    --read "${READ_DIRS[@]}" \
    "${MODEL_ARGS[@]}" \
    --dry-run
done

if [[ "$DRY_RUN" -eq 1 ]]; then
  banner "DRY-RUN PASSED: all selected grids validated cleanly."
  exit 0
fi

if [[ "$WAIT_GPU" -eq 1 ]]; then
  banner "WAITING FOR GPU $GPU_ID VIA wait_for_gpu.sh"
  bash "$SCRIPT_DIR/wait_for_gpu.sh" \
    --gpu "$GPU_ID" \
    --max-mem "$GPU_MAX_MEM_MIB" \
    --interval "$GPU_POLL_SEC" \
    --hold "$GPU_HOLD_SEC" \
    -- true
fi

TOTAL="${#SUITE_LIST[@]}"
IDX=0
for s in "${SUITE_LIST[@]}"; do
  IDX=$((IDX + 1))
  g="$(grid_for_suite "$s")"
  banner "STAGE $IDX/$TOTAL [$s]: $g"
  NO_FP8_KV_CACHE="$NO_FP8_KV_CACHE" \
  MAX_MODEL_LEN="$MAX_MODEL_LEN" \
  VLLM_USE_FLASHINFER_SAMPLER="$VLLM_USE_FLASHINFER_SAMPLER" \
  "$PYTHON" -u run.py "$g" \
    --results "$RESULTS_DIR" \
    --read "${READ_DIRS[@]}" \
    "${MODEL_ARGS[@]}" \
    "${LIMIT_ARGS[@]}" \
    --n-parallel "$N_PARALLEL" \
    --gpu-memory-utilization "$GPU_MEM_UTIL"
done

banner "SUITE COMPLETE — SUMMARY TABLE"
"$PYTHON" -u summarize_textworld.py --folders "$RESULTS_DIR" "${READ_DIRS[@]}"
