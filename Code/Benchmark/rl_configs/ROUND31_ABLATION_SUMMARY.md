# Controlled 2×2 Ablation — Header × Architecture (`R2.5_noheader`, `R3.1a`, `R3.1b`)

**Dataset (identical across all 4 cells):** 801 counterfactual states (`R0 399 + R2 388 + R2.5 14`; `639` train / `162` val on `seeds 9–10`, `0` truncated, `source_weights.round25_states = 1.5`).  
**Held-out live evaluation:** 50 unseen cooking games (`levels 1, 3, 5, 7, 9`, `seeds 1–10`) on `Qwen/Qwen3-8B-FP8`.  
**Runner log:** [`overnight_ablations.log`](../overnight_ablations.log).

---

## 1. Offline Validation (`162` Held-Out States, `seeds 9–10`)

| Model | Prompt Version | Best Ep | `ep0` wBCE | Val wBCE | AUROC | wAUROC | `@25%` $\Delta Q$ | Fire (`p≥0.5`) | `stuck=T` (`≥0.5`) | `r25` (`≥0.5`) | `cont_kl` / `mid_P` |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| **`R2.5 v2` (header)** | `v2` | 4 | 3.053 | **0.6113** | 0.744 | **0.740** | **+0.0094** | 35.2% | 85.7% | 100% | frozen |
| **`R2.5 noheader`** | `v2_noheader` | 3 | 2.418 | 0.7211 | **0.746** | 0.705 | +0.0070 | 56.8% | 14.3% | 50% | frozen |
| `R3 v1` (ref) | `adapt_v1` | 2 | 9.454 | 0.7662 | 0.627 | 0.597 | −0.0016 | 30.2% | 14.3% | 0% | 0.0154 / 0.0000 |
| **`R3.1b` (header)** | `adapt_v2_header` | 3 | 3.740 | 0.8635 | 0.609 | 0.636 | +0.0042 | 54.3% | 100.0% | 100% | 0.0214 / 0.0000 |
| **`R3.1a` (noheader)** | `adapt_v2_noheader` | 1 | 12.244 | 0.8297 | 0.687 | 0.667 | +0.0022 | 59.3% | 28.6% | 50% | 0.0114 / 0.0000 |

---

## 2. Live 2×2 Held-Out Results (`cooking` L1, 3, 5, 7, 9 · 50 games/mode)

| Mode | Header | Norm | **Win%** | Loop% | 0-Thk | Fire% | Gen Tok | Gate | `saw_cb` (F→T) | `stuck4` (F→T) | Weird Cmds |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|---:|
| `CoT / 0` | — | 0.275 | 10.0% | 52.0% | 50 | 0.0% | 452 | 0 | — | — | — |
| **`R2.5 v2 lglora50`** | **Yes** | **0.574** | **38.0%** | **6.0%** | 6 | **16.7%** | **4,317** | 2,657 | `3.1% → 25.1%` | `13.6% → 46.1%` | 0.11% |
| **`R2.5 v2 lglora60`** | **Yes** | 0.491 | 32.0% | 10.0% | 12 | **7.0%** | **2,849** | 2,930 | — | — | — |
| **`R2.5 noheader lglora50`** | **No** | **0.541** | **40.0%** | 14.0% | 3 | 22.2% | 5,455 | 2,238 | `11.4% → 28.9%` | `23.4% → 12.9%` | 0.94% |
| **`R2.5 noheader lglora60`** | **No** | 0.432 | 22.0% | 42.0% | 8 | 9.0% | 2,200 | 2,216 | `4.7% → 11.6%` | `10.7% → 2.2%` | 1.90% |
| `R3 v1 ladapt` | No | 0.435 | 16.0% | 22.0% | 1 | 33.2% | 11,329 | 0 | `27.7% → 37.7%` | `31.3% → 41.3%` | 5.22% |
| **`R3.1b hdr ladapt`** | **Yes** | 0.346 | 10.0% | **2.0%** | 18 | 3.2% | 2,700 | 0 | `1.2% → 4.9%` | **`0.0% → 44.6%`** | 1.17% |
| **`R3.1a nohdr ladapt`** | **No** | 0.473 | 10.0% | 36.0% | 0 | 65.8% | 20,065 | 0 | `51.7% → 69.8%` | `58.6% → 87.3%` | 3.21% |
| `lgrand25` | — | 0.549 | 34.0% | 10.0% | 1 | 25.4% | 8,323 | 0 | — | — | 4.90% |
| `lr4` | — | 0.601 | 32.0% | 0.0% | 0 | 22.8% | 10,741 | 0 | — | — | — |

### Key Paired Bootstrap Tests (10,000 resamples across 50 games)
- `R2.5 noheader lglora50 − R2.5 v2 lglora50`: **`−0.033`** (95% CI `[−0.140, +0.071]`, `P(>0) = 0.276`, `13W / 24T / 13L` — statistically tied; `40%` vs `38%` wins).
- `R2.5 noheader lglora50 − CoT/0`: **`+0.266`** (95% CI `[+0.156, +0.377]`, **`P(>0) = 1.000`**, `28W / 14T / 8L`).
- `R2.5 noheader lglora50 − lgrand25`: **`−0.008`** (`P = 0.442`) at `34%` fewer tokens (`5,455` vs `8,323`).
- `R3.1b hdr ladapt − R2.5 v2 lglora50`: **`−0.227`** (95% CI `[−0.325, −0.127]`, **`P(>0) = 0.000`**, `8W / 12T / 30L`).
- `R3.1a nohdr ladapt − R2.5 noheader lglora50`: **`−0.068`** (`P = 0.123`) with **`10%` vs `40%` wins** at `3.7×` more tokens (`20,065` vs `5,455`).
- `R3.1a nohdr ladapt − R3 v1 ladapt`: **`+0.038`** (`P = 0.740`, n.s.) at `1.8×` more tokens.

---

## 3. Core Findings

1. **The status header is NOT a confound — Gate-LoRA's gain is genuine:**
   - Completely removing `Turn | Turns since last think | Repeating recent commands` still yields **`40.0%` full wins (`20/50`)** — the highest win rate of any method tested — and `0.541` norm score (`+0.266` over mode `0`, `P = 1.000`), with offline `AUROC = 0.746`.
   - What the header specifically contributes is **reliable loop detection & tight-budget stability**: without it, `stuck4=True` firing drops `46.1% → 12.9%` (`lglora50`) and `2.2%` (`lglora60`), raising loops `6% → 14%` (`lglora50`, `+26%` tokens) and `10% → 42%` (`lglora60`, `32% → 22%` wins).

2. **Why Unified `</think>`-LoRA (`R3` / `R3.1a` / `R3.1b`) diverges from AdaptThink (`2505.13417`) and loses to Decoupled Gate-LoRA:**
   - **Closed-loop `kept=F` vs `kept=T` bifurcation:** In a multi-turn agent (`keep="previous"`), whether a prior `<think>...</think>` trace sits in context strongly shifts token-0 margins:
     - `R3.1b hdr`: `kept=F, cb=T, stuck=F` had `med_m = −1.24` (`0% ≥ 0.5`) vs `kept=T` `med_m = +0.85` and `stuck=T` `med_m = +5.01`. Live, `R3.1b` fired **`0 / 3,396` (`0.0%`)** on `stuck=F` and `44.6%` on `stuck=T`, dropping loops to `2%` while timing out at 100 steps on `50%` of games.
     - `R3.1a nohdr`: once any reasoning entered context (`kept=T, cb=T`, `p90 = +2.87`, `max = +6.55`), positive feedback locked it into `65.8%` firing (`20,065` tokens, `36%` loops).
   - **Asymmetric token-0 competition under stochastic sampling (`temp = 0.65, min_p = 0.05`):** Pitting one `</think>` token against dispersed thought-starter tokens under `T < 1` sharpens `</think>` with **no test-time threshold knob**, whereas Decoupled Gate-LoRA compares 1 token vs 1 token (`YES` vs `NO`) deterministically with an explicit budget threshold (`lglora50`/`lglora60`).
   - **Missing conditional `CoT` 3-step selfeval prompt on frozen base player:** AdaptThink co-trains full weights on ~40k 1-turn math examples (`32 × H800`); offline KL-anchored LoRA preserves base generation (`cont_kl = 0.011–0.021`, `mid_P(</think>) = 0.0000`) but cannot inject `PROMPTS["CoT"]["selfeval"]` conditionally on THINK turns (`10–16%` wins vs `38–40%` for Decoupled Gate-LoRA).

---

## 4. Next Suite (`run_overnight_final.sh`)

1. **Expand Held-Out Cooking to 100 Games (`seeds 1–20`):** `R2.5 v2`, `R2.5 noheader`, and frozen baselines (`0`, `er4`, `lr4`, `lgrand25`, `lgfail`) for tighter confidence intervals.
2. **Ephemeral AdaptThink (`R3.2 eadapt`, `er4`-equivalent):** Strip all `<think>...</think>` traces from training history (`adapt_v2_ephemeral` and `adapt_v2_ephemeral_header`) and evaluate in `eadapt` (`keep="none"`) to directly test whether eliminating old thoughts from context cures the `kept=F/T` bifurcation.
3. **Zero-Shot OOD Transfer (`treasure_hunter` L15, 18, 20, 23, 25 · 50 games):** Evaluate `R2.5 v2` and `R2.5 noheader` **without retraining** against `0`, `er4`, `lr4`, `lgrand25`, `lgfail`.
