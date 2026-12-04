#!/usr/bin/env bash
# Unsupervised overnight ablation suite (controlled 2x2: Header x Architecture on the exact same 801 states):
#   1. R2.5_noheader : Decoupled Gate-LoRA WITHOUT the status header (`v2_noheader`) -> train + eval (lglora50, lglora60)
#   2. R3.1b_header  : Unified </think>-LoRA WITH [STATUS] header (`adapt_v2_header`) -> train + eval (ladapt)
#   3. R3.1a_noheader: Unified </think>-LoRA WITHOUT status header (`adapt_v2_noheader`) -> train + eval (ladapt)
#
# Usage:
#   # Verify every config, dataset, and CLI flag in ~5 seconds (no GPU needed):
#   bash run_overnight_ablations.sh --dry-run
#
#   # Run the full suite unattended (~6.5 h total on 1x GPU; safely resumable if interrupted):
#   bash run_overnight_ablations.sh
#
#   # Or detached with nohup (survives SSH disconnect):
#   nohup bash run_overnight_ablations.sh > overnight_ablations.log 2>&1 &
#   tail -f overnight_ablations.log

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

DRY_RUN=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    -h|--help)
      sed -n '2,18p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown argument: $arg (expected --dry-run or --help)" >&2
      exit 2
      ;;
  esac
done

PYTHON="${PYTHON:-python}"
N_PARALLEL="${N_PARALLEL:-16}"
NO_FP8_KV_CACHE="${NO_FP8_KV_CACHE:-1}"
MAX_MODEL_LEN="${MAX_MODEL_LEN:-24576}"
VLLM_USE_FLASHINFER_SAMPLER="${VLLM_USE_FLASHINFER_SAMPLER:-0}"

DATA_FILES=(
  results_round0/round0_states.jsonl
  results_round2/round2_states.jsonl
  results_round25/round25_states.jsonl
)

ts() { date "+%Y-%m-%d %H:%M:%S"; }
banner() {
  echo ""
  echo "================================================================================"
  echo "[$(ts)] $1"
  echo "================================================================================"
}

# Verify data files exist before doing anything
for f in "${DATA_FILES[@]}"; do
  if [[ ! -f "$f" ]]; then
    echo "ERROR: Required dataset file missing: $SCRIPT_DIR/$f" >&2
    exit 1
  fi
done

banner "PREFLIGHT CHECK (dry-run of all 3 trainings + all 3 eval grids)"
"$PYTHON" -u train_gate_lora.py rl_configs/round25_noheader_gate_lora_8b.yaml \
  --data "${DATA_FILES[@]}" --dry-run
"$PYTHON" -u run.py rl_configs/round25_noheader_eval_cooking_8b.yaml \
  --results results_round25_noheader/eval_cooking --read results --dry-run

"$PYTHON" -u train_adapt_lora.py rl_configs/round31b_header_adapt_lora_8b.yaml \
  --data "${DATA_FILES[@]}" --dry-run
"$PYTHON" -u run.py rl_configs/round31b_header_eval_cooking_8b.yaml \
  --results results_round31/eval_r31b_header --read results --dry-run

"$PYTHON" -u train_adapt_lora.py rl_configs/round31a_noheader_adapt_lora_8b.yaml \
  --data "${DATA_FILES[@]}" --dry-run
"$PYTHON" -u run.py rl_configs/round31a_noheader_eval_cooking_8b.yaml \
  --results results_round31/eval_r31a_noheader --read results --dry-run

if [[ "$DRY_RUN" -eq 1 ]]; then
  banner "DRY-RUN PASSED: all 6 stages validated cleanly."
  exit 0
fi

# ------------------------------------------------------------------------------
# STAGE 1/6: Train Round 2.5 Gate-LoRA WITHOUT status header (`v2_noheader`)
# ------------------------------------------------------------------------------
R25_NH_OUT="results_round25_noheader/gate_lora_r25_noheader"
if [[ -f "$R25_NH_OUT/training_report.json" && -d "$R25_NH_OUT/best_adapter" ]]; then
  banner "STAGE 1/6 [SKIP]: $R25_NH_OUT already trained"
else
  banner "STAGE 1/6: Train R2.5_noheader Gate-LoRA (v2_noheader)"
  "$PYTHON" -u train_gate_lora.py rl_configs/round25_noheader_gate_lora_8b.yaml \
    --data "${DATA_FILES[@]}" \
    --out "$R25_NH_OUT"
fi

# ------------------------------------------------------------------------------
# STAGE 2/6: Eval Round 2.5 Gate-LoRA WITHOUT status header (lglora50, lglora60)
# ------------------------------------------------------------------------------
banner "STAGE 2/6: Eval R2.5_noheader Gate-LoRA on 50 held-out cooking games x 2 modes"
NO_FP8_KV_CACHE="$NO_FP8_KV_CACHE" \
MAX_MODEL_LEN="$MAX_MODEL_LEN" \
VLLM_USE_FLASHINFER_SAMPLER="$VLLM_USE_FLASHINFER_SAMPLER" \
"$PYTHON" -u run.py rl_configs/round25_noheader_eval_cooking_8b.yaml \
  --results results_round25_noheader/eval_cooking \
  --read results \
  --lora-path "$R25_NH_OUT/best_adapter" \
  --n-parallel "$N_PARALLEL"

# ------------------------------------------------------------------------------
# STAGE 3/6: Train Round 3.1b Unified </think>-LoRA WITH [STATUS] header
# ------------------------------------------------------------------------------
R31B_OUT="results_round31/adapt_lora_r31b_header"
if [[ -f "$R31B_OUT/training_report.json" && -d "$R31B_OUT/best_adapter" ]]; then
  banner "STAGE 3/6 [SKIP]: $R31B_OUT already trained"
else
  banner "STAGE 3/6: Train R3.1b Unified </think>-LoRA WITH [STATUS] header (adapt_v2_header)"
  "$PYTHON" -u train_adapt_lora.py rl_configs/round31b_header_adapt_lora_8b.yaml \
    --data "${DATA_FILES[@]}" \
    --out "$R31B_OUT"
fi

# ------------------------------------------------------------------------------
# STAGE 4/6: Eval Round 3.1b Unified </think>-LoRA WITH [STATUS] header (ladapt)
# ------------------------------------------------------------------------------
banner "STAGE 4/6: Eval R3.1b (with header) ladapt on 50 held-out cooking games"
NO_FP8_KV_CACHE="$NO_FP8_KV_CACHE" \
MAX_MODEL_LEN="$MAX_MODEL_LEN" \
VLLM_USE_FLASHINFER_SAMPLER="$VLLM_USE_FLASHINFER_SAMPLER" \
"$PYTHON" -u run.py rl_configs/round31b_header_eval_cooking_8b.yaml \
  --results results_round31/eval_r31b_header \
  --read results \
  --lora-path "$R31B_OUT/best_adapter" \
  --n-parallel "$N_PARALLEL"

# ------------------------------------------------------------------------------
# STAGE 5/6: Train Round 3.1a Unified </think>-LoRA WITHOUT status header
# ------------------------------------------------------------------------------
R31A_OUT="results_round31/adapt_lora_r31a_noheader"
if [[ -f "$R31A_OUT/training_report.json" && -d "$R31A_OUT/best_adapter" ]]; then
  banner "STAGE 5/6 [SKIP]: $R31A_OUT already trained"
else
  banner "STAGE 5/6: Train R3.1a Unified </think>-LoRA WITHOUT status header (adapt_v2_noheader)"
  "$PYTHON" -u train_adapt_lora.py rl_configs/round31a_noheader_adapt_lora_8b.yaml \
    --data "${DATA_FILES[@]}" \
    --out "$R31A_OUT"
fi

# ------------------------------------------------------------------------------
# STAGE 6/6: Eval Round 3.1a Unified </think>-LoRA WITHOUT status header (ladapt)
# ------------------------------------------------------------------------------
banner "STAGE 6/6: Eval R3.1a (no header) ladapt on 50 held-out cooking games"
NO_FP8_KV_CACHE="$NO_FP8_KV_CACHE" \
MAX_MODEL_LEN="$MAX_MODEL_LEN" \
VLLM_USE_FLASHINFER_SAMPLER="$VLLM_USE_FLASHINFER_SAMPLER" \
"$PYTHON" -u run.py rl_configs/round31a_noheader_eval_cooking_8b.yaml \
  --results results_round31/eval_r31a_noheader \
  --read results \
  --lora-path "$R31A_OUT/best_adapter" \
  --n-parallel "$N_PARALLEL"

# ------------------------------------------------------------------------------
# FINAL SUMMARY TABLE
# ------------------------------------------------------------------------------
banner "ALL 6 STAGES COMPLETE — HELD-OUT SUMMARY (50 COOKING GAMES EACH)"
"$PYTHON" - <<'PYEOF'
import glob, json, os, numpy as np

runs = [
    ("R2.5 v2      lglora50 (ref)", "results_round25/eval_cooking/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/lglora50"),
    ("R2.5 v2      lglora60 (ref)", "results_round25/eval_cooking/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/lglora60"),
    ("R2.5 nohdr   lglora50",       "results_round25_noheader/eval_cooking/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/lglora50"),
    ("R2.5 nohdr   lglora60",       "results_round25_noheader/eval_cooking/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/lglora60"),
    ("R3   v1      ladapt   (ref)", "results_round3/eval_cooking/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/ladapt"),
    ("R3.1b hdr    ladapt",         "results_round31/eval_r31b_header/Qwen__Qwen3-8B-FP8/cooking/CoT_adapt+strictnothink/ladapt"),
    ("R3.1a nohdr  ladapt",         "results_round31/eval_r31a_noheader/Qwen__Qwen3-8B-FP8/cooking/CoT_adapt+strictnothink/ladapt"),
]
print(f"{'Run':<30s} {'N':>3s} {'Norm':>6s} {'Win%':>6s} {'Loop%':>6s} {'Fire%':>6s} {'GenTok':>8s} {'Gate':>6s}")
print("-" * 77)
for label, d in runs:
    paths = sorted(glob.glob(os.path.join(d, "*.json")))
    if not paths:
        print(f"{label:<30s} {'0':>3s}  (missing)")
        continue
    recs = [json.load(open(p)) for p in paths]
    norm = np.mean([r["norm_score"] for r in recs])
    win = 100.0 * np.mean([r["score"] == r["max_score"] for r in recs])
    loop = 100.0 * np.mean([r["loop_stopped"] for r in recs])
    thk = sum(r["tokens"]["think_turns"] for r in recs)
    nor = sum(r["tokens"]["normal_turns"] for r in recs)
    fire = 100.0 * thk / max(1, thk + nor)
    tok = np.mean([r["tokens"]["generated"] for r in recs])
    gate = sum(r["tokens"]["gate_turns"] for r in recs)
    print(f"{label:<30s} {len(recs):3d} {norm:6.3f} {win:5.1f}% {loop:5.1f}% {fire:5.1f}% {tok:8.0f} {gate:6d}")
PYEOF
