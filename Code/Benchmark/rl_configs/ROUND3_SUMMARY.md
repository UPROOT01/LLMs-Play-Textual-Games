# Round 3 — Native `</think>`-LoRA (AdaptThink-Style) Controlled Ablation (`R0 + R2 + R2.5`)

**Unified model:** `Qwen/Qwen3-8B-FP8` + single LoRA adapter (`r=16, alpha=32`, `q/k/v/o_proj`) enabled on every turn (`ladapt` mode, `keep=previous`, **zero** `[THINKING GATE]` calls).  
**Dataset:** Exact same 801 counterfactual states as Round 2.5 (`R0 399 + R2 388 + R2.5 14`; `639` train / `162` val on `seeds 9–10`, `0` truncated, `source_weights.round25_states = 1.5`).  
**Loss:** Advantage-weighted exact binary cross-entropy on token-0 log-odds `margin_think = logsumexp(z_{v != </think>}) - z_{</think>}` (`close_id = 151668`) + forward KL-to-base anchor (`cont_kl_weight = 0.50`, `KL(p_base || p_lora)` via `model.disable_adapter()`, `cont_ce_weight = 0.0`) on continuation tokens `1..C-1`.  
**Held-out live evaluation:** 50 unseen games (`cooking` levels `1, 3, 5, 7, 9`, seeds `1–10`) in [`results_round3/eval_cooking`](../results_round3/eval_cooking).

---

## 1. Offline Validation & Base-Model Drift (`162` Held-Out Val States)

Training report: [`results_round3/adapt_lora_r3/training_report.json`](../results_round3/adapt_lora_r3/training_report.json).

| Epoch | Train Loss | Val wBCE | AUROC | wAUROC | Val `@25%` $\Delta Q$ | Fire (`p≥0.5`) | `cont_kl` (skip / think) | `mid_P(</think>)` |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 0 (base) | — | 9.4536 | 0.460 | 0.475 | +0.0046 | 100.0% | 0.0000 (0.0000 / 0.0000) | 0.0000 |
| 1 | 2.2676 | 1.0355 | 0.553 | 0.513 | +0.0009 | 73.5% | 0.0159 (0.0161 / 0.0152) | 0.0000 |
| **2 (best)** | **0.7995** | **0.7662** | **0.627** | **0.597** | **−0.0016** | **30.2%** | **0.0154 (0.0157 / 0.0142)** | **0.0000** |
| 3 | 0.4793 | 0.7742 | 0.598 | 0.540 | −0.0027 | 32.1% | 0.0118 (0.0114 / 0.0134) | 0.0000 |
| 4 | 0.3253 | 0.8131 | 0.584 | 0.526 | −0.0059 | 22.2% | 0.0113 (0.0108 / 0.0133) | 0.0000 |
| *R2.5 Gate-LoRA (`ep4`)* | *0.5832* | ***0.6113*** | ***0.744*** | ***0.740*** | ***+0.0094*** | *35.2%* | *(frozen base)* | *—* |

- **KL-to-base anchor succeeded completely:** post-token-0 drift stayed tiny (`cont_kl = 0.0154`), and **`mid_thought_close_p = 0.0000`** across all 4 epochs — zero premature `</think>` leakage and zero generation collapse.
- **Classifier quality lagged Decoupled Gate-LoRA substantially:** on the exact same 162 val states, `R3 Adapt-LoRA` peaked at Epoch 2 (`wAUROC = 0.597`, negative `@25% = -0.0016`) vs `R2.5 Gate-LoRA` (`wAUROC = 0.740`, `@25% = +0.0094`). On critical Round 2.5 recovery regimes (`p ≥ 0.50`), `R3` fired on only `14.3%` of `stuck=True` (vs `85.7%`), `3.8%` of `never & t>=4` (vs `23.1%`), and `0/2` held-out `round25` rescues (`mean_p = 0.128` vs `0.759`).

---

## 2. Live Held-Out Results (`cooking` L1, 3, 5, 7, 9 · 50 games/mode)

| Mode | Norm | Win% | Loop% | 0-Thk | Fire% | Gen Tok | Gate Calls | L1 | L3 | L5 | L7 | L9 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `CoT` / `0` | 0.275 | 10% | 52% | 50 | 0.0% | 452 | 0 | 0.660 | 0.264 | 0.225 | 0.109 | 0.118 |
| **`R3 ladapt` (unified)** | **0.435** | **16%** | **22%** | **1** | **33.2%** | **11,329** | **0** | 0.580 | 0.627 | 0.388 | 0.345 | 0.236 |
| `R2.5 lglora60` | 0.491 | 32% | 10% | 12 | 7.0% | 2,849 | 2,930 | 0.760 | 0.555 | 0.512 | 0.345 | 0.282 |
| **`R2.5 lglora50`** | **0.574** | **38%** | **6%** | **6** | **16.7%** | **4,317** | 2,657 | 0.760 | 0.845 | 0.562 | 0.473 | 0.227 |
| `lgrand25` | 0.549 | 34% | 10% | 1 | 25.4% | 8,323 | 0 | 0.600 | 0.591 | 0.738 | 0.664 | 0.155 |
| `lr4` | 0.601 | 32% | 0% | 0 | 22.8% | 10,741 | 0 | 0.780 | 0.682 | 0.750 | 0.418 | 0.373 |

### Paired Bootstrap (`R3 ladapt` minus baseline, 10,000 resamples across 50 games)
- vs `CoT / 0`: **`+0.160`**, 95% CI `[+0.060, +0.259]`, `P(>0) = 0.999` (`28W / 16T / 6L`)
- vs `R2.5 lglora50`: **`−0.138`**, 95% CI `[−0.241, −0.037]`, `P(>0) = 0.004` (`12W / 17T / 21L`)
- vs `R2.5 lglora60`: **`−0.056`**, 95% CI `[−0.185, +0.072]`, `P(>0) = 0.204` (`19W / 12T / 19L`)
- vs `lgrand25`: **`−0.114`**, 95% CI `[−0.240, +0.011]`, `P(>0) = 0.036` (`16W / 11T / 23L`)
- vs `lr4`: **`−0.165`**, 95% CI `[−0.270, −0.054]`, `P(>0) = 0.002` (`10W / 7T / 33L`)

**Single-pass mechanics were spotless:** `0` gate calls, `0` empty reasonings, `0/1,777` capped skip turns, `6.9` tok/skip (`</think>\n\n` + command), `626.9` tok/think, and `16/884 (1.8%)` capped think turns.

---

## 3. Root-Cause Diagnosis: Why `R3 ladapt` Trailed Both `R2.5 lglora50` and `lgrand25`

Three concrete, measurable causes account for the `-0.138` gap vs `R2.5 lglora50` and `-0.114` gap vs `lgrand25`:

1. **Missing `CoT` 3-step anti-loop instruction on THINK turns (`agent.py`):**
   - Because a single-pass prompt does not know in advance whether the model will think, `ladapt` omitted `PROMPTS["CoT"]["selfeval"]` (notably Step 3: break loops by changing verbs/synonyms, and *"Only output the command, nothing else"*).
   - Live logs show the model reasoning itself into repeating rejected verbs until loop-stopped (`22%` loops vs `6%` in `R2.5 lglora50`) and emitting conversational/long sentences on **`5.26%`** (`139/2,645`) of turns vs **`0.11%`** (`3/2,654`) in `R2.5 lglora50`.
2. **Weaker token-0 decision boundary & missing status header cues:**
   - Base `Qwen3` starts at `P(think) ≈ 1.0` after `/think` + `<think>\n` (`ep0 wBCE = 9.45` vs Gate-LoRA's `3.05`), forcing LoRA capacity to overcome a ~15-logit base prior wall under `cont_kl = 0.50` regularization on the same attention weights.
   - Without the explicit `[THINKING GATE] v2` status header (`Turn | Turns since last think | Repeating recent commands`), live selectivity flattened (`saw_cookbook` ratio dropped from `8.1×` to `1.36×`; `stuck` ratio dropped from `3.4×` to `1.32×`) and firing doubled (`33.2%` vs `16.7%`, burning `2.6×` more tokens: `11,329` vs `4,317`).
3. **Train/inference history-tag skew:**
   - In the 801 training records, past turns contain `2,830` `selfeval + /think` turns, `1,809` `/no_think` turns, and `6,976` untagged turns; live `adapt_v1` stored `/think` on 100% of past turns and never wrote `selfeval` or `/no_think`.

---

## 4. Next: Controlled 2×2 Ablation (`R2.5_noheader`, `R3.1a`, `R3.1b`)

To isolate **both** (a) whether the status header (`Turn | Turns since last think | Repeating recent commands`) is what drives `R2.5`'s advantage, and (b) how much of the unified `</think>`-LoRA gap is recovered by fixing the anti-loop system prompt + history skew (with and without the status header), we run three controlled ablations on the exact same 801 states:

| Experiment | Architecture | Status Header | Prompt / History Fix | Configs |
|---|---|---|---|---|
| **`R2.5_noheader`** | Decoupled Gate-LoRA (`v2_noheader`) | **No** | Exact R2.5 setup minus status header line | `round25_noheader_{gate_lora,eval_cooking}_8b.yaml` |
| **`R3.1a`** | Unified `</think>`-LoRA (`adapt_v2_noheader`) | **No** | `CoT_adapt` anti-loop system prompt + clean history | `round31a_noheader_{adapt_lora,eval_cooking}_8b.yaml` |
| **`R3.1b`** | Unified `</think>`-LoRA (`adapt_v2_header`) | **Yes** (`[STATUS]`) | `CoT_adapt` anti-loop system prompt + clean history + status header | `round31b_header_{adapt_lora,eval_cooking}_8b.yaml` |
