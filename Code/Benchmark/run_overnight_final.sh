#!/usr/bin/env bash
# Final unattended thesis suite (~9 hours total on 1x GPU; safely resumable if interrupted):
#   Block 1 (Stages 1-3,  ~1.7h): Zero-Shot OOD Transfer on `treasure_hunter` (L15,18,20,23,25 x S1-10 = 50g/mode)
#                                 R2.5 v2, R2.5 noheader (no retraining!), and baselines (0, er4, lr4, lgrand25, lgfail)
#   Block 2 (Stages 4-6,  ~3.3h): Expand held-out `cooking` to 100 games (L1,3,5,7,9 x S1-20; skips existing S1-10!)
#                                 R2.5 v2, R2.5 noheader, and baselines (0, er4, lr4, lgrand25, lgfail)
#   Block 3 (Stages 7-10, ~3.8h): Ephemeral AdaptThink (`R3.2 eadapt`, er4-equivalent — zero old <think> in context)
#                                 R3.2a (no header) + R3.2b (with [STATUS] header), trained on 801 states + 100g cooking eval
#
# Usage:
#   # Fast preflight check (no GPU needed; validates every dataset, adapter, config, and CLI flag):
#   bash run_overnight_final.sh --dry-run
#
#   # Launch unattended overnight (survives SSH disconnect):
#   nohup bash run_overnight_final.sh > overnight_final.log 2>&1 &
#   tail -f overnight_final.log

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

R25_V2_ADAPTER="results_round25/gate_lora_r25/best_adapter"
R25_NH_ADAPTER="results_round25_noheader/gate_lora_r25_noheader/best_adapter"
R32A_OUT="results_round32/adapt_lora_r32a_eadapt_noheader"
R32B_OUT="results_round32/adapt_lora_r32b_eadapt_header"

ts() { date "+%Y-%m-%d %H:%M:%S"; }
banner() {
  echo ""
  echo "================================================================================"
  echo "[$(ts)] $1"
  echo "================================================================================"
}

for f in "${DATA_FILES[@]}"; do
  if [[ ! -f "$f" ]]; then
    echo "ERROR: Required dataset file missing: $SCRIPT_DIR/$f" >&2
    exit 1
  fi
done
for d in "$R25_V2_ADAPTER" "$R25_NH_ADAPTER"; do
  if [[ ! -d "$d" ]]; then
    echo "ERROR: Required Gate-LoRA adapter missing: $SCRIPT_DIR/$d" >&2
    exit 1
  fi
done

banner "PREFLIGHT CHECK (dry-run of all 10 stages: OOD + Cooking-100 + Ephemeral eadapt)"
"$PYTHON" -u run.py rl_configs/ood_treasure_hunter_gate_lora_8b.yaml \
  --results results_ood_treasure_hunter/r25_v2 --read results \
  --lora-path "$R25_V2_ADAPTER" --n-parallel "$N_PARALLEL" --dry-run
"$PYTHON" -u run.py rl_configs/ood_treasure_hunter_gate_lora_8b.yaml \
  --results results_ood_treasure_hunter/r25_noheader --read results \
  --lora-path "$R25_NH_ADAPTER" --n-parallel "$N_PARALLEL" --dry-run
"$PYTHON" -u run.py rl_configs/ood_treasure_hunter_baselines_8b.yaml \
  --results results_ood_treasure_hunter/baselines --read results \
  --n-parallel "$N_PARALLEL" --dry-run

"$PYTHON" -u run.py rl_configs/round25_eval_cooking100_8b.yaml \
  --results results_round25/eval_cooking --read results \
  --lora-path "$R25_V2_ADAPTER" --n-parallel "$N_PARALLEL" --dry-run
"$PYTHON" -u run.py rl_configs/round25_noheader_eval_cooking100_8b.yaml \
  --results results_round25_noheader/eval_cooking --read results \
  --lora-path "$R25_NH_ADAPTER" --n-parallel "$N_PARALLEL" --dry-run
"$PYTHON" -u run.py rl_configs/cooking100_baselines_8b.yaml \
  --results results_cooking100/baselines --read results results_round1/eval_cooking \
  --n-parallel "$N_PARALLEL" --dry-run

"$PYTHON" -u train_adapt_lora.py rl_configs/round32a_eadapt_noheader_adapt_lora_8b.yaml \
  --data "${DATA_FILES[@]}" --dry-run
"$PYTHON" -u run.py rl_configs/round32a_eadapt_noheader_eval_cooking100_8b.yaml \
  --results results_round32/eval_r32a_eadapt_noheader --read results \
  --lora-path "$R32A_OUT/best_adapter" --n-parallel "$N_PARALLEL" --dry-run

"$PYTHON" -u train_adapt_lora.py rl_configs/round32b_eadapt_header_adapt_lora_8b.yaml \
  --data "${DATA_FILES[@]}" --dry-run
"$PYTHON" -u run.py rl_configs/round32b_eadapt_header_eval_cooking100_8b.yaml \
  --results results_round32/eval_r32b_eadapt_header --read results \
  --lora-path "$R32B_OUT/best_adapter" --n-parallel "$N_PARALLEL" --dry-run

if [[ "$DRY_RUN" -eq 1 ]]; then
  banner "DRY-RUN PASSED: all 10 stages validated cleanly."
  exit 0
fi

# ==============================================================================
# BLOCK 1: ZERO-SHOT OOD TRANSFER ON TREASURE HUNTER (50 unseen games/mode)
# ==============================================================================
banner "STAGE 1/10: Zero-Shot OOD treasure_hunter — R2.5 v2 (lglora50, lglora60)"
NO_FP8_KV_CACHE="$NO_FP8_KV_CACHE" MAX_MODEL_LEN="$MAX_MODEL_LEN" VLLM_USE_FLASHINFER_SAMPLER="$VLLM_USE_FLASHINFER_SAMPLER" \
"$PYTHON" -u run.py rl_configs/ood_treasure_hunter_gate_lora_8b.yaml \
  --results results_ood_treasure_hunter/r25_v2 \
  --read results \
  --lora-path "$R25_V2_ADAPTER" \
  --n-parallel "$N_PARALLEL"

banner "STAGE 2/10: Zero-Shot OOD treasure_hunter — R2.5 noheader (lglora50, lglora60)"
NO_FP8_KV_CACHE="$NO_FP8_KV_CACHE" MAX_MODEL_LEN="$MAX_MODEL_LEN" VLLM_USE_FLASHINFER_SAMPLER="$VLLM_USE_FLASHINFER_SAMPLER" \
"$PYTHON" -u run.py rl_configs/ood_treasure_hunter_gate_lora_8b.yaml \
  --results results_ood_treasure_hunter/r25_noheader \
  --read results \
  --lora-path "$R25_NH_ADAPTER" \
  --n-parallel "$N_PARALLEL"

banner "STAGE 3/10: Zero-Shot OOD treasure_hunter — Baselines (0, er4, lr4, lgrand25, lgfail)"
NO_FP8_KV_CACHE="$NO_FP8_KV_CACHE" MAX_MODEL_LEN="$MAX_MODEL_LEN" VLLM_USE_FLASHINFER_SAMPLER="$VLLM_USE_FLASHINFER_SAMPLER" \
"$PYTHON" -u run.py rl_configs/ood_treasure_hunter_baselines_8b.yaml \
  --results results_ood_treasure_hunter/baselines \
  --read results \
  --n-parallel "$N_PARALLEL"

# ==============================================================================
# BLOCK 2: EXPAND HELD-OUT COOKING TO 100 GAMES (seeds 1-20; skips existing 1-10)
# ==============================================================================
banner "STAGE 4/10: Cooking-100 — R2.5 v2 (adds seeds 11-20 for lglora50, lglora60)"
NO_FP8_KV_CACHE="$NO_FP8_KV_CACHE" MAX_MODEL_LEN="$MAX_MODEL_LEN" VLLM_USE_FLASHINFER_SAMPLER="$VLLM_USE_FLASHINFER_SAMPLER" \
"$PYTHON" -u run.py rl_configs/round25_eval_cooking100_8b.yaml \
  --results results_round25/eval_cooking \
  --read results \
  --lora-path "$R25_V2_ADAPTER" \
  --n-parallel "$N_PARALLEL"

banner "STAGE 5/10: Cooking-100 — R2.5 noheader (adds seeds 11-20 for lglora50, lglora60)"
NO_FP8_KV_CACHE="$NO_FP8_KV_CACHE" MAX_MODEL_LEN="$MAX_MODEL_LEN" VLLM_USE_FLASHINFER_SAMPLER="$VLLM_USE_FLASHINFER_SAMPLER" \
"$PYTHON" -u run.py rl_configs/round25_noheader_eval_cooking100_8b.yaml \
  --results results_round25_noheader/eval_cooking \
  --read results \
  --lora-path "$R25_NH_ADAPTER" \
  --n-parallel "$N_PARALLEL"

banner "STAGE 6/10: Cooking-100 — Baselines (0, er4, lr4, lgrand25, lgfail)"
NO_FP8_KV_CACHE="$NO_FP8_KV_CACHE" MAX_MODEL_LEN="$MAX_MODEL_LEN" VLLM_USE_FLASHINFER_SAMPLER="$VLLM_USE_FLASHINFER_SAMPLER" \
"$PYTHON" -u run.py rl_configs/cooking100_baselines_8b.yaml \
  --results results_cooking100/baselines \
  --read results results_round1/eval_cooking \
  --n-parallel "$N_PARALLEL"

# ==============================================================================
# BLOCK 3: EPHEMERAL ADAPTTHINK (`eadapt`, er4-equivalent, zero old <think>)
# ==============================================================================
if [[ -f "$R32A_OUT/training_report.json" && -d "$R32A_OUT/best_adapter" ]]; then
  banner "STAGE 7/10 [SKIP]: $R32A_OUT already trained"
else
  banner "STAGE 7/10: Train R3.2a Ephemeral AdaptThink WITHOUT header (adapt_v2_ephemeral)"
  "$PYTHON" -u train_adapt_lora.py rl_configs/round32a_eadapt_noheader_adapt_lora_8b.yaml \
    --data "${DATA_FILES[@]}" \
    --out "$R32A_OUT"
fi

banner "STAGE 8/10: Eval R3.2a Ephemeral AdaptThink WITHOUT header (eadapt, 100 cooking games)"
NO_FP8_KV_CACHE="$NO_FP8_KV_CACHE" MAX_MODEL_LEN="$MAX_MODEL_LEN" VLLM_USE_FLASHINFER_SAMPLER="$VLLM_USE_FLASHINFER_SAMPLER" \
"$PYTHON" -u run.py rl_configs/round32a_eadapt_noheader_eval_cooking100_8b.yaml \
  --results results_round32/eval_r32a_eadapt_noheader \
  --read results \
  --lora-path "$R32A_OUT/best_adapter" \
  --n-parallel "$N_PARALLEL"

if [[ -f "$R32B_OUT/training_report.json" && -d "$R32B_OUT/best_adapter" ]]; then
  banner "STAGE 9/10 [SKIP]: $R32B_OUT already trained"
else
  banner "STAGE 9/10: Train R3.2b Ephemeral AdaptThink WITH [STATUS] header (adapt_v2_ephemeral_header)"
  "$PYTHON" -u train_adapt_lora.py rl_configs/round32b_eadapt_header_adapt_lora_8b.yaml \
    --data "${DATA_FILES[@]}" \
    --out "$R32B_OUT"
fi

banner "STAGE 10/10: Eval R3.2b Ephemeral AdaptThink WITH [STATUS] header (eadapt, 100 cooking games)"
NO_FP8_KV_CACHE="$NO_FP8_KV_CACHE" MAX_MODEL_LEN="$MAX_MODEL_LEN" VLLM_USE_FLASHINFER_SAMPLER="$VLLM_USE_FLASHINFER_SAMPLER" \
"$PYTHON" -u run.py rl_configs/round32b_eadapt_header_eval_cooking100_8b.yaml \
  --results results_round32/eval_r32b_eadapt_header \
  --read results \
  --lora-path "$R32B_OUT/best_adapter" \
  --n-parallel "$N_PARALLEL"

# ==============================================================================
# FINAL SUMMARY TABLES
# ==============================================================================
banner "ALL 10 STAGES COMPLETE — FINAL SUMMARY"
"$PYTHON" - <<'PYEOF'
import glob, json, os, numpy as np

def summarize_dirs(label, dirs):
    by_key = {}
    for d in dirs:
        for p in sorted(glob.glob(os.path.join(d, "*.json"))):
            r = json.load(open(p))
            by_key[(r["level"], r["seed"])] = r
    recs = list(by_key.values())
    if not recs:
        print(f"{label:<30s} {'0':>3s}  (missing)")
        return
    norm = np.mean([r["norm_score"] for r in recs])
    win = 100.0 * np.mean([r["score"] == r["max_score"] for r in recs])
    loop = 100.0 * np.mean([r["loop_stopped"] for r in recs])
    thk = sum(r["tokens"]["think_turns"] for r in recs)
    nor = sum(r["tokens"]["normal_turns"] for r in recs)
    fire = 100.0 * thk / max(1, thk + nor)
    tok = np.mean([r["tokens"]["generated"] for r in recs])
    gate = sum(r["tokens"].get("gate_turns", 0) for r in recs)
    print(f"{label:<30s} {len(recs):3d} {norm:6.3f} {win:5.1f}% {loop:5.1f}% {fire:5.1f}% {tok:8.0f} {gate:6d}")

print("\n=== COOKING HELD-OUT (L1,3,5,7,9 x S1-20 = 100 games) ===")
print(f"{'Run':<30s} {'N':>3s} {'Norm':>6s} {'Win%':>6s} {'Loop%':>6s} {'Fire%':>6s} {'GenTok':>8s} {'Gate':>6s}")
print("-" * 77)
for label, dirs in [
    ("0 (CoT+strictnothink)",      ["results_cooking100/baselines/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/0"]),
    ("er4",                        ["results/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/er4", "results_cooking100/baselines/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/er4"]),
    ("lgfail",                     ["results_round1/eval_cooking/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/lgfail", "results_cooking100/baselines/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/lgfail"]),
    ("lgrand25",                   ["results_round1/eval_cooking/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/lgrand25", "results_cooking100/baselines/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/lgrand25"]),
    ("lr4",                        ["results/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/lr4", "results_cooking100/baselines/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/lr4"]),
    ("R2.5 v2      lglora50",      ["results_round25/eval_cooking/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/lglora50"]),
    ("R2.5 v2      lglora60",      ["results_round25/eval_cooking/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/lglora60"]),
    ("R2.5 nohdr   lglora50",      ["results_round25_noheader/eval_cooking/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/lglora50"]),
    ("R2.5 nohdr   lglora60",      ["results_round25_noheader/eval_cooking/Qwen__Qwen3-8B-FP8/cooking/CoT+strictnothink/lglora60"]),
    ("R3.2a eadapt nohdr",         ["results_round32/eval_r32a_eadapt_noheader/Qwen__Qwen3-8B-FP8/cooking/CoT_adapt+strictnothink/eadapt"]),
    ("R3.2b eadapt hdr",           ["results_round32/eval_r32b_eadapt_header/Qwen__Qwen3-8B-FP8/cooking/CoT_adapt+strictnothink/eadapt"]),
]:
    summarize_dirs(label, dirs)

print("\n=== ZERO-SHOT OOD: TREASURE HUNTER (L15,18,20,23,25 x S1-10 = 50 games) ===")
print(f"{'Run':<30s} {'N':>3s} {'Norm':>6s} {'Win%':>6s} {'Loop%':>6s} {'Fire%':>6s} {'GenTok':>8s} {'Gate':>6s}")
print("-" * 77)
for label, dirs in [
    ("0",                          ["results_ood_treasure_hunter/baselines/Qwen__Qwen3-8B-FP8/treasure_hunter/CoT+strictnothink/0"]),
    ("er4",                        ["results_ood_treasure_hunter/baselines/Qwen__Qwen3-8B-FP8/treasure_hunter/CoT+strictnothink/er4"]),
    ("lgfail",                     ["results_ood_treasure_hunter/baselines/Qwen__Qwen3-8B-FP8/treasure_hunter/CoT+strictnothink/lgfail"]),
    ("lgrand25",                   ["results_ood_treasure_hunter/baselines/Qwen__Qwen3-8B-FP8/treasure_hunter/CoT+strictnothink/lgrand25"]),
    ("lr4",                        ["results_ood_treasure_hunter/baselines/Qwen__Qwen3-8B-FP8/treasure_hunter/CoT+strictnothink/lr4"]),
    ("R2.5 v2      lglora50 (OOD)",["results_ood_treasure_hunter/r25_v2/Qwen__Qwen3-8B-FP8/treasure_hunter/CoT+strictnothink/lglora50"]),
    ("R2.5 v2      lglora60 (OOD)",["results_ood_treasure_hunter/r25_v2/Qwen__Qwen3-8B-FP8/treasure_hunter/CoT+strictnothink/lglora60"]),
    ("R2.5 nohdr   lglora50 (OOD)",["results_ood_treasure_hunter/r25_noheader/Qwen__Qwen3-8B-FP8/treasure_hunter/CoT+strictnothink/lglora50"]),
    ("R2.5 nohdr   lglora60 (OOD)",["results_ood_treasure_hunter/r25_noheader/Qwen__Qwen3-8B-FP8/treasure_hunter/CoT+strictnothink/lglora60"]),
]:
    summarize_dirs(label, dirs)
PYEOF
