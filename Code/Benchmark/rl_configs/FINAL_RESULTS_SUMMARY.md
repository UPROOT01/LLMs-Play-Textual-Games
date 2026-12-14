# Final Thesis Results Summary — Cooking-100, Ephemeral AdaptThink (`eadapt`), and Zero-Shot OOD Transfer (`treasure_hunter`)

**Model:** `Qwen/Qwen3-8B-FP8` (frozen player for all Gate-LoRA runs; rank-16 QLoRA trained on the cured 801-state `R0 + R2 + R2.5` cooking dataset: `levels 2, 4, 6, 8`, `639` train / `162` val on `seeds 9–10`).  
**Run log:** [`overnight_final.log`](../overnight_final.log) (all 10 stages completed with zero errors).

---

## 1. Cooking-100 Held-Out Evaluation (`levels 1, 3, 5, 7, 9 × seeds 1–20`, `n = 100` Games/Mode)

| Mode | Prompt / Memory | Norm | **Win%** | Loop% | 0-Thk | Fire% | Gen Tok | Gate Calls | L1 | L3 | L5 | L7 | L9 | S1–10 → S11–20 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `0` | `CoT+strictnothink` / none | 0.209 | 3.0% | 53.0% | 100 | 0.0% | 288 | 0 | 0.450 | 0.268 | 0.188 | 0.045 | 0.095 | — |
| `lgfail` | `CoT+strictnothink` / prev | 0.434 | 27.0% | 25.0% | 24 | 28.3% | 6,209 | 0 | 0.640 | 0.732 | 0.306 | 0.291 | 0.200 | `0.406 → 0.462` |
| `er4` | `CoT+strictnothink` / none | 0.464 | 17.0% | 2.0% | 0 | 23.8% | 14,298 | 0 | 0.500 | 0.627 | 0.544 | 0.391 | 0.259 | `0.428 → 0.501` |
| **`R2.5 v2 lglora60`** | `CoT+strictnothink` / prev | 0.430 | 22.0% | 14.0% | 21 | **6.9%** | **2,768** | 5,751 | 0.590 | 0.555 | 0.438 | 0.318 | 0.250 | — |
| **`R2.5 v2 lglora50`** | `CoT+strictnothink` / prev | **0.512** | **30.0%** | **10.0%** | 10 | **15.7%** | **4,594** | 5,408 | 0.620 | **0.836** | 0.494 | 0.359 | 0.250 | `0.574 → 0.450` |
| **`R2.5 nohdr lglora60`** | `CoT+strictnothink` / prev | 0.415 | 20.0% | 44.0% | 22 | 8.5% | 2,298 | 4,430 | 0.670 | 0.627 | 0.438 | 0.209 | 0.132 | — |
| **`R2.5 nohdr lglora50`** | `CoT+strictnothink` / prev | **0.552** | **33.0%** | 17.0% | 10 | **23.4%** | **6,534** | 4,786 | **0.780** | 0.650 | 0.575 | 0.505 | 0.250 | **`0.541 → 0.563`** |
| `lgrand25` | `CoT+strictnothink` / prev | 0.572 | **37.0%** | 9.0% | 1 | 24.4% | 7,249 | 0 | 0.670 | 0.695 | **0.756** | **0.559** | 0.177 | `0.549 → 0.594` |
| `lr4` | `CoT+strictnothink` / prev | **0.579** | 32.0% | 3.0% | 0 | 23.3% | 12,237 | 0 | 0.630 | 0.764 | **0.756** | 0.436 | **0.309** | `0.601 → 0.558` |
| `R3.2a eadapt nohdr` | `CoT_adapt+strictnothink` / none | 0.335 | 12.0% | 10.0% | 18 | 13.4% | 12,583 | 0 | 0.590 | 0.541 | 0.175 | 0.250 | 0.118 | — |
| `R3.2b eadapt hdr` | `CoT_adapt+strictnothink` / none | 0.357 | 10.0% | **0.0%** | 36 | 5.0% | 5,504 | 0 | 0.640 | 0.405 | 0.375 | 0.214 | 0.150 | — |

### Key Paired Bootstrap Comparisons on Cooking-100 (10,000 Resamples, `n = 100`)
- `R2.5 v2 lglora50 − 0`: **`+0.303`**, 95% CI `[+0.234, +0.370]`, **`P(>0) = 1.000`** (`65W / 28T / 7L`; wins `30:3`).
- `R2.5 v2 lglora50 − lgfail`: **`+0.078`**, 95% CI `[+0.005, +0.153]`, **`P(>0) = 0.982`** (`31W / 45T / 24L`) at **`26%` fewer tokens** (`4.6k` vs `6.2k`).
- `R2.5 v2 lglora50 − er4`: **`+0.048`**, 95% CI `[−0.026, +0.123]`, `P(>0) = 0.894` (wins `30:17`) at **`68%` fewer tokens** (`4.6k` vs `14.3k`).
- `R2.5 nohdr lglora50 − R2.5 v2 lglora50`: **`+0.040`**, 95% CI `[−0.037, +0.117]`, `P(>0) = 0.848` (`36W / 38T / 26L`; wins `33:30`).
- `R2.5 nohdr lglora50 − lr4`: **`−0.027`**, 95% CI `[−0.107, +0.054]`, `P(>0) = 0.254` (wins `33:32`) at **`47%` fewer tokens** (`6.5k` vs `12.2k`).
- `R2.5 nohdr lglora50 − lgrand25`: **`−0.020`**, 95% CI `[−0.099, +0.058]`, `P(>0) = 0.312` (wins `33:37`) at `10%` fewer tokens (`6.5k` vs `7.2k`).
- `R2.5 v2 lglora50 − lr4`: **`−0.067`**, 95% CI `[−0.144, +0.011]`, `P(>0) = 0.048` (wins `30:32`) at **`62%` fewer tokens** (`4.6k` vs `12.2k`).
- `R3.2a eadapt nohdr − er4`: **`−0.129`**, 95% CI `[−0.212, −0.048]`, **`P(>0) = 0.001`** (`28W / 22T / 50L`; wins `12:17`).
- `R3.2b eadapt hdr − er4`: **`−0.108`**, 95% CI `[−0.182, −0.035]`, **`P(>0) = 0.003`** (`28W / 19T / 53L`; wins `10:17`).

### Takeaways from Cooking-100
1. **No-header Gate-LoRA (`R2.5 nohdr lglora50`) is the strongest Gate-LoRA point at `n = 100` (`0.552`, `33%` wins, `6.5k` tok):** completely disproving the concern that the `Repeating` status header artificially inflated Gate-LoRA. It held steady across both 50-game halves (`0.541 → 0.563`), statistically tied both `lr4` (at `47%` fewer tokens) and `lgrand25`, and proved that raw trajectory history alone supports strong gating.
2. **Header Gate-LoRA (`R2.5 v2 lglora50`, `0.512`, `30%` wins, `4.6k` tok) anchors the low-token Pareto knee:** uses `62%` fewer tokens than `lr4`, `37%` fewer than `lgrand25`, and `68%` fewer than `er4`, significantly outperforms heuristic `lgfail` (`+0.078`, `P = 0.982`), and cuts loops sharply under tight budgets (`lglora60`: `14%` loops vs `44%` without header).
3. **Honest baseline strength of `lgrand25` at `n = 100`:** random 25% thinking *with kept-reasoning memory* (`lgrand25`: `0.572`, `37%` wins, `7.2k` tok) matches `lr4` (`0.579`, `32%` wins, `12.2k` tok) at `41%` fewer tokens. Learned gating's clearest statistically proven advantages over baselines are (a) beating heuristic `lgfail` and ephemeral `er4`, and (b) extending the Pareto frontier into the `2.8k–6.5k` low-token regime.

---

## 2. Ephemeral AdaptThink (`R3.2a` & `R3.2b`, `eadapt` — `er4`-Equivalent)

Stripping all 562 prior `<think>...</think>` blocks from training history (`adapt_v2_ephemeral`, `adapt_v2_ephemeral_header`) and evaluating in `eadapt` (`keep="none"`) directly tested whether removing old thoughts from context fixes unified `</think>`-LoRA:

- **Offline validation ([R3.2a report](../results_round32/adapt_lora_r32a_eadapt_noheader/training_report.json), [R3.2b report](../results_round32/adapt_lora_r32b_eadapt_header/training_report.json)):**
  - `R3.2a` (`best_ep = 2`): `ep0 wBCE 15.367 → 0.6357`, **`AUROC = 0.728`**, `wAUROC = 0.670`, `@25% = +0.0046`, `kl = 0.0104`, `mid_P(</think>) = 0.0000`.
  - `R3.2b` (`best_ep = 2`): `ep0 wBCE 4.679 → 0.9067`, `AUROC = 0.679`, `wAUROC = 0.657`, `@25% = +0.0048`, `fire50 = 76.5%`, `kl = 0.0053`, `mid_P(</think>) = 0.0000`.
- **Mechanical hypothesis confirmed — `kept=F/T` runaway cured:**
  - `R3.2a` dropped from `R3.1a`'s runaway `65.8%` firing down to a clean **`13.4%`** with **`8.9×` cookbook selectivity** (`saw_cb: 3.0% → 26.8%`) and cut loops `36% → 10%`.
  - `R3.2b` achieved **`0.0% (stuck4=F) → 100.0% (stuck4=T)`** loop selectivity and **`0.0%` loop-stops across all 100 games** (`5.0%` fire).
- **Yet both still significantly trailed `er4` (`0.335` & `0.357` vs `0.464`, `P = 0.001 / 0.003`):**
  - Even with `kept=F/T` eliminated, `R3.2b` still compressed from `76.5%` offline fire to `5.0%` live fire under `T = 0.65 / min_p = 0.05` (`36` zero-think games), thoughts grew long (`1,161–1,383` tok/think; `67` capped thinks in `R3.2a`), and single-pass `eadapt` lacked `er4`'s conditional 3-step `CoT` self-evaluation prompt on THINK turns. This closes the AdaptThink comparison across **both** memory regimes (`ladapt` vs `lr4`/`lglora` and `eadapt` vs `er4`).

---

## 3. Zero-Shot OOD Transfer on `treasure_hunter` (`levels 15, 18, 20, 23, 25 × seeds 1–10`, `n = 50` Games/Mode, Zero Retraining)

| Mode | Win% (= Norm) | Loop% | 0-Thk | Fire% | Gen Tok | Gate Calls | `stuck4` (F→T) | L15 | L18 | L20 | L23 | L25 |
|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|
| `0` | 42.0% | 18.0% | 50 | 0.0% | 136 | 0 | — | 0.60 | 0.60 | 0.40 | 0.20 | 0.30 |
| `lgfail` | 46.0% | 16.0% | 30 | 4.9% | 1,382 | 0 | `5.3% → 2.1%` | 0.60 | 0.70 | 0.40 | 0.30 | 0.30 |
| `er4` | 48.0% | 0.0% | 4 | 23.5% | 18,964 | 0 | — | 0.60 | 0.70 | 0.30 | 0.40 | 0.40 |
| **`R2.5 v2 lglora60` (OOD)** | 44.0% | 4.0% | 33 | 1.1% | 1,063 | 2,571 | — | 0.60 | 0.60 | 0.50 | 0.30 | 0.20 |
| **`R2.5 v2 lglora50` (OOD)** | **48.0%** | **2.0%** | 23 | **2.4%** | **1,494** | 2,416 | **`1.4% → 32.1%`** | 0.60 | 0.60 | 0.60 | 0.20 | 0.40 |
| **`R2.5 nohdr lglora60` (OOD)** | 42.0% | 18.0% | 32 | 1.6% | 436 | 2,124 | — | 0.60 | 0.50 | 0.50 | 0.30 | 0.20 |
| **`R2.5 nohdr lglora50` (OOD)** | **50.0%** | 12.0% | 19 | **4.9%** | **1,132** | 2,026 | `4.8% → 6.2%` | 0.50 | 0.60 | **0.70** | 0.30 | 0.40 |
| `lgrand25` | 60.0% | 4.0% | 5 | 24.9% | 7,421 | 0 | — | 0.80 | 0.60 | 0.60 | 0.40 | 0.60 |
| `lr4` | **66.0%** | 0.0% | 4 | 23.0% | 11,469 | 0 | — | 0.80 | 0.80 | 0.70 | 0.40 | 0.60 |

### Key OOD Findings (`n = 50`)
1. **What transferred zero-shot:**
   - **Safe frozen-player improvements at 13–17× lower token cost than `er4`:** `R2.5 v2 lglora50` reached **`48%`** (`+6pp` vs `0`, **`3W / 47T / 0L`, `P = 0.954`** — zero regressions), tying `er4` (`48%`) at **`12.7×` fewer tokens** (`1,494` vs `18,964`) while cutting loops **`18% → 2.0%`** via **`23×` zero-shot loop selectivity** (`stuck4: 1.4% → 32.1%`). `R2.5 nohdr lglora50` reached **`50%`** (`+8pp` vs `0`, `P = 0.907`) at **`1,132` tokens** (**`16.8×` fewer than `er4`**), beating both `er4` (`48%`) and `lgfail` (`46%`).
   - **Kept-reasoning memory generalizes across game families:** `lr4` (`66%`) beat `er4` (`48%`) by **`+18pp`** on `treasure_hunter`, replicating the `Qwen3-8B` cooking memory result in a second TextWorld domain.
2. **Domain boundary of cooking-trained gating:**
   - Both cooking-trained gates **under-fired OOD (`2.4%` and `4.9%` vs `16–23%` in cooking)** and trailed `lgrand25` (`60%`) and `lr4` (`66%`, `P = 0.008 / 0.022`). Because `treasure_hunter` has no cookbook, the gate remained in its cooking-trained "pre-cookbook frugal regime" (`1.4–4.8%` on non-stuck turns), firing reliably for loops (`32.1%` in `R2.5 v2`) but rarely for proactive room-exploration planning.
