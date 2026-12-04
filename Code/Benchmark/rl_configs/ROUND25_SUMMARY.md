# Round 2.5 — Hindsight Counterfactual Backtracking Breakthrough (`R0 + R2 + R2.5`)

**Base player (frozen):** `Qwen/Qwen3-8B-FP8` · **Prompt:** `CoT+strictnothink` · **Memory:** `keep=previous`  
**Adapter:** Gate-LoRA `v2` (`r=16, alpha=32`, attention `q/k/v/o_proj`), trained on **Round 0 (399) + Round 2 DAgger (388) + Round 2.5 Hindsight Backtracking (14) = 801 states** (`639` train / `162` val on `seeds 9–10`, `0` truncated, `source_weights.round25_states = 1.5`).  
**Held-out live evaluation:** 50 completely unseen games/mode (`cooking` levels `1, 3, 5, 7, 9`, seeds `1–10`) in [`results_round25/eval_cooking`](../results_round25/eval_cooking).

---

## 1. Hindsight Counterfactual Backtracking Harvest ([`backtrack.py`](../backtrack.py))

To cure Round 2's $H=5$ myopic horizon bias (where `R2 lglora35` ranked `#1` after reaching the cookbook at `0.667`, yet stranded 11/50 games at `0.035` before the kitchen), Round 2.5 ran wave-batched full-episode hindsight backtracking (`wave_size=40`, `base_mode = continuation_mode = lglora35`, `K=2`, `min_rescue_gain = 0.15`, `max_base_norm = 0.80`) across **80 training games** (`levels 2, 4, 6, 8`, `seeds 1–20`; eval levels `1, 3, 5, 7, 9` untouched):

- **Target looped/stalled games:** `21 / 80` (`59` non-target).
- **Rescued cleanly:** **`14 / 21` (`66.7%`)** — `6` in **Round 0** (single probe at `t_loop_start`) + `8` via **batched binary search** on `[0, t_loop_start - 1]` finding the exact latest tipping point $t^*$ (e.g. `L2-S4`: `t=17` won `1.000` in 236 tokens while `t=18` failed at `0.688`).
- **Breakdown of the 14 rescued `YES` states:**
  - **9 pre-cookbook rescues** (`saw_cookbook=False`, originally `0.00` → rescued to `0.27–0.59`, mean `~0.41`).
  - **5 mid-game loop rescues**, including **3 full `1.00` wins** (`L2-S4-t17`, `L2-S9-t10`, `L6-S3-t32`).
- **Zero poisoned labels:** `7` unrescuable games and all too-late `FAIL` probes (`t > t*`) were dropped cleanly.

---

## 2. Offline Validation: Myopia Broken Without Hand-Coded Rules

Training Gate-LoRA `v2` (`best_epoch = 4`, [`training_report.json`](../results_round25/gate_lora_r25/training_report.json)) on `R0 + R2 + R2.5` transformed the gate's regime calibration on the 162 held-out validation states (`p ≥ 0.50`):

| Validation Regime (`seeds 9–10`) | Round 2 (`H=5` only) | **Round 2.5 (`+14` rescues)** | Effect |
|---|---:|---:|---|
| `stuck=True` (repeating commands) | `16.7%` (`mean_p = 0.163`) | **`85.7%`** (`mean_p = 0.804`) | **5.1×** (stays `85.7%` even at `p ≥ 0.60`) |
| `never & t ≥ 4` (pre-cookbook stall) | `4.0%` (`mean_p = 0.094`) | **`23.1%`** (`mean_p = 0.243`) | **5.8×** selective wakeup |
| `saw_cookbook=False` (outside kitchen) | `3.2%` | **`12.5%`** | Still skips ~87% of wasteful turns |
| `eff_since` (`0–2` → `3–5` → `6+`) | `32.9% → 56.8% → 50.0%` | **`25.3% → 38.6% → 54.3%`** | Strictly monotonic |
| Held-out `round25` val rescues (`n=2`) | — | **`100.0%`** (`mean_p = 0.759`) | Fired even at `p ≥ 0.60` |
| Combined Val `@25%` $\Delta Q$ Gain | `+0.0032` | **`+0.0094`** | **2.9×** higher |

---

## 3. Live Held-Out Results (`cooking` L1, 3, 5, 7, 9 · 50 games/mode)

| Mode | Norm | **Win%** | Loop% | 0-Thk | Fire% | Gen Tok | L1 | L3 | L5 | L7 | L9 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `CoT` / `0` | 0.275 | 10% | 52% | 50 | 0.0% | 452 | 0.660 | 0.264 | 0.225 | 0.109 | 0.118 |
| **`R2.5 lglora60`** | **0.491** | **32%** | **10%** | 12 | **7.0%** | **2,849** | 0.760 | 0.555 | 0.512 | 0.345 | **0.282** |
| **`R2.5 lglora50`** | **0.574** | **38%** | **6%** | 6 | **16.7%** | **4,317** | 0.760 | **0.845** | 0.562 | 0.473 | 0.227 |
| `R2 lglora35` | 0.528 | 28% | 20% | 6 | 24.7% | 5,865 | 0.680 | 0.736 | 0.525 | 0.464 | 0.236 |
| `R2 lglora50` | 0.447 | 20% | 36% | 9 | 12.9% | 3,433 | 0.780 | 0.555 | 0.375 | 0.345 | 0.182 |
| `R1 lglora50` | 0.426 | 20% | 34% | 8 | 10.2% | 2,649 | 0.700 | 0.436 | 0.475 | 0.345 | 0.173 |
| `lgfail` | 0.406 | 26% | 22% | 15 | 20.9% | 4,376 | 0.600 | 0.700 | 0.275 | 0.336 | 0.118 |
| `lgrand25` | 0.549 | 34% | 10% | 1 | 25.4% | 8,323 | 0.600 | 0.591 | 0.738 | 0.664 | 0.155 |
| `lsr4` | 0.508 | 28% | 0% | 0 | 24.0% | 9,490 | 0.740 | 0.718 | 0.438 | 0.309 | 0.336 |
| `er4` | 0.428 | 14% | 4% | 0 | 23.8% | 14,631 | 0.480 | 0.500 | 0.550 | 0.345 | 0.264 |
| `lr4` | 0.601 | 32% | 0% | 0 | 22.8% | 10,741 | 0.780 | 0.682 | 0.750 | 0.418 | 0.373 |
| `CoT` / `e1` | 0.545 | 12% | 0% | 0 | 97.7% | 43,550 | 0.620 | 0.618 | 0.588 | 0.600 | 0.300 |

### Headline Findings
1. **Strict Pareto Dominance & `#1` Full-Win Rate (`R2.5 lglora50`):**
   - Achieves **`38.0%` full wins (`19/50`)** — the highest win rate of any method on `Qwen3-8B-FP8` (ahead of `lgrand25` `34%`, `lr4` `32%`, and `3.2×` Always-Think `e1`'s `12%`).
   - Strictly Pareto-dominates `lgfail` (`+0.168`, 95% CI `[+0.066, +0.277]`, **`P(>0) = 1.000`** at the exact same `4.3k` token budget), `er4` (`+0.146` at `0.30×` tokens), `lsr4` (`+0.066` at `0.45×` tokens), `lgrand25` (`+0.024` at **`0.52×` tokens**), and Always-Think `e1` (`+0.029` at **`0.10×` tokens**).
   - Statistically matches `lr4` on score (`0.574` vs `0.601`, `p = 0.30`) while beating `lr4` on win rate (`38%` vs `32%`) using **`60%` fewer tokens** (`4,317` vs `10,741`).
   - Statistically significantly beats Round 1 `lglora50` (`+0.148`, `P = 0.992`) and Round 2 `lglora50` (`+0.126`, `P = 0.989`), and beats Round 2 `lglora35` (`+0.045`) using `26%` fewer tokens.
2. **Ultra-Frugal Frontier (`R2.5 lglora60`):**
   - Fires on just **`7.0%` of turns** (`2,849` tok/game — `15.3×` fewer than `e1` and `3.8×` fewer than `lr4`), yet **ties `lr4`'s `32%` win rate** (`0.491` norm, `0.282` on hardest Level 9).
3. **Exact Causal Proof:**
   - Live `stuck4=True` firing rose **`3.6%` (R1) → `6.5%` (R2-35) → `46.1%` (R2.5-50)** (`25.2%` even at `R2.5-60`, `5.3×` above non-stuck `4.8%`), collapsing loop-stops from **`34% → 20% → 6.0%`** (`3/50` games).
   - Score on Round 2's 11 formerly lost pre-cookbook games jumped **8.3× (`0.035 → 0.290`)** while keeping `saw_cb=False` fire rate at **`3.1%`** and maintaining **`0.653`** on the 39 cookbook-reached games (still ahead of `lr4`'s `0.638`).

---

## 4. Transition to Round 3 — Native `</think>`-LoRA (AdaptThink-Style)

With the combined 801-state dataset (`R0 + R2 + R2.5`) now cured of both Covariate Shift and $H=5$ Myopia, **Round 3** removes the separate `[THINKING GATE]` prompt and extra 1-token forward pass completely, matching the **AdaptThink** mechanism (`2505.13417v1.pdf`):
- Single generation pass per turn (`ladapt` mode in [`agent.py`](../agent.py)) starting from `<|im_start|>assistant\n<think>\n`.
- The unified model natively emits `</think>` (`151668`) as token 0 to skip thinking, or starts a reasoning trace to think.
- Trained in [`train_adapt_lora.py`](../train_adapt_lora.py) with exact log-odds binary cross-entropy on `m_think = logsumexp(z_{v != </think>}) - z_{</think>}` plus a forward KL-to-base anchor (`cont_kl_weight: 0.50`, `KL(p_base || p_lora)` via `model.disable_adapter()`, `cont_ce_weight: 0.0`) on continuation tokens `1..C-1`, keeping post-token-0 behavior anchored to untouched `Qwen3-8B` with zero game-specific command supervision.
