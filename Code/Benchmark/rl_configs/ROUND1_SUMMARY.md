# Round 1 — Off-Policy Gate-LoRA Results & Why We Need Round 2 (DAgger)

**Base player (frozen):** `Qwen/Qwen3-8B-FP8` · **Prompt:** `CoT+strictnothink` · **Memory:** `keep=previous`  
**Adapter:** 4-bit NF4 QLoRA (`r=16, alpha=32`, attention `q/k/v/o_proj`), trained on Round 0's 399 counterfactual states (`cooking` levels `2, 4, 6, 8`; 32 train games seeds `1–8` / 8 val games seeds `9–10`).  
**Held-out live evaluation:** 50 completely unseen games/mode (`cooking` levels `1, 3, 5, 7, 9`, seeds `1–10`) in [`results_round1/eval_cooking`](../results_round1/eval_cooking).

---

## 1. How the Gate-LoRA Works (Input & Output)

On every turn before the frozen player acts, [`gate_lora.py`](../gate_lora.py) runs a **single 1-token forward pass** with the LoRA adapter enabled (`lora_request=gate_lora`); the player's actual thinking and command turns stay 100% frozen (`lora_request=None`):

1. **Input:** the bounded game conversation (`max_prompt_chars = 14,000`, pinning system prompt + cookbook recipe + kept reasoning), the latest observation, and a `[THINKING GATE]` footer asking for a single word `YES` or `NO` after an empty `<think>\n\n</think>\n\n` prefill.
2. **Output:** reads the top-20 vLLM log-probabilities for the single tokens `YES` (`14004`) and `NO` (`8996`), computes $p(\text{YES}) = \sigma(\log P(\text{YES}) - \log P(\text{NO}))$, and triggers thinking iff $p(\text{YES}) \ge T/100$ (mode `lglora<T>`, e.g. `lglora50` → $p \ge 0.50$).

---

## 2. Offline Out-of-Game Validation (8 Held-Out Round 0 Games, 80 States)

Training on just **319 states** (32 games) produced a clean, monotonic climb across all 4 epochs on the 8 unseen validation games (`seeds 9–10`):

| Epoch | Val `wBCE` | Unweighted AUROC | **Weighted AUROC** | $r(\Delta Q)$ | $r(\Delta\text{Norm})$ | `p ≥ 0.5` Fire% | `p ≥ 0.5` Mean $\Delta Q$ Gain |
|---|---:|---:|---:|---:|---:|---:|---:|
| **Epoch 0 (zero-shot)** | 3.1537 | 0.597 | 0.570 | +0.084 | −0.022 | 8.8% | +0.0063 |
| Epoch 1 | 0.7462 | 0.633 | 0.674 | +0.161 | +0.216 | 83.8% | +0.0139 |
| Epoch 2 | 0.6921 | 0.683 | 0.686 | +0.099 | +0.139 | 53.8% | +0.0050 |
| Epoch 3 | **0.6471** | 0.724 | 0.757 | +0.155 | +0.200 | 46.2% | **+0.0185** |
| **Epoch 4 (`best_adapter`)** | 0.6617 | **0.751** | **0.767** | **+0.168** | **+0.205** | **32.5%** | **+0.0165** |
| *Val baselines:* Always-Think | — | — | — | — | — | 100% | +0.0090 |
| *Val baselines:* `gfail` | — | — | — | — | — | ~39% | +0.0104 |
| *Val ceiling:* Oracle @ 30% | — | — | — | — | — | 30% | +0.0390 |

**Takeaway:** Zero-shot `Qwen3-8B` cannot gate itself (`wBCE = 3.15`, `r(dN) = -0.022`, worse than `gfail` and Always-Think). After 4 epochs of QLoRA, the gate calibrates cleanly (`p ≥ 0.50` fires `32.5%`), beats `gfail` by **+59%** and Always-Think by **+83%** while thinking on under one-third of turns, and captures **~42% of the Oracle@30% ceiling** on unseen games.

---

## 3. Live End-to-End Evaluation (50 Unseen Games, Levels `1, 3, 5, 7, 9`)

| Prompt / Mode | Norm | Win% | Loop% | Fire% | Gen Tok/Game | L1 | L3 | L5 | L7 | L9 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `CoT` / `0` (never think) | 0.275 | 10% | 52% | 0.0% | 452 | 0.660 | 0.264 | 0.225 | 0.109 | 0.118 |
| **`CoT+strictnothink` / `lglora50`** | **0.426** | **20%** | **34%** | **10.2%** | **2,649** | **0.700** | 0.436 | **0.475** | **0.345** | **0.173** |
| `CoT+strictnothink` / `lgfail` | 0.406 | 26% | 22% | 20.9% | 4,376 | 0.600 | 0.700 | 0.275 | 0.336 | 0.118 |
| `CoT+strictnothink` / `lgrand25` | 0.549 | 34% | 10% | 25.4% | 8,323 | 0.600 | 0.591 | 0.738 | 0.664 | 0.155 |
| `CoT+strictnothink` / `lr4` | 0.601 | 32% | 0% | 22.8% | 10,741 | 0.780 | 0.682 | 0.750 | 0.418 | 0.373 |
| `CoT+strictnothink` / `er4` | 0.428 | 14% | 4% | 23.8% | 14,631 | 0.480 | 0.500 | 0.550 | 0.345 | 0.264 |
| `CoT` / `e1` (always think) | 0.545 | 12% | 0% | 97.7% | 43,550 | 0.620 | 0.618 | 0.588 | 0.600 | 0.300 |

### What worked (efficiency & in-distribution quality)
- **Strict Pareto dominance at ultra-low budget:** Firing on only **10.2%** of turns (`2,649` tokens/game), `lglora50` beats `lgfail` (`0.426` vs `0.406`, winning 4/5 levels) using **39% fewer tokens**, ties `er4` (`0.428`) using **5.5× fewer tokens**, and beats Never-Think `0` by **`+0.151`** (95% CI `[+0.049, +0.250]`, `P(>0) = 0.998`).
- **Strong when not loop-trapped:** On the **33 non-loop games**, `lglora50` averaged **`0.545`** (matching `lgrand25`'s `0.549` and `e1`'s `0.545`); on the **26 games with `4+` thinks**, it scored **`0.563`**. Examples:
  - `level1-seed1`: **won `1.000`** in 2 thinks / **459 tok** (vs `lgrand25` `1.000` / 1,985 tok; `lr4` `0.600` / 2,423 tok).
  - `level1-seed7`: **won `1.000`** in 3 thinks / **864 tok** (vs `lr4` `1.000` / 12,480 tok = **14× cheaper**).
  - `level3-seed4`: **won `1.000`** in 7 thinks / **2,204 tok** (vs `lgrand25` `0.364`; `lr4` `0.818` / 5,861 tok).

### What went wrong (why it trailed `lgrand25` and `lr4`)
Despite calibrating to **`32.5%`** firing on Round 0 validation states, **`lglora50` only fired `10.2%` of the time live**, causing **`34%` of games (`17/50`) to loop-stop** (averaging `0.194`, including **8 games with `0` thinks total** averaging `0.038`).

---

## 4. Root Cause: Closed-Loop Covariate Shift ("The Silence Trap")

This is a textbook example of the **DAgger / off-policy covariate shift problem** (Ross et al., 2011).

Crucial distinction between **how labels were obtained** vs. **which states were visited**:
- Round 0's **labels** were 100% counterfactual (`THINK` vs `SKIP` forks of horizon $H=5$).
- **However**, the **states** that Round 0 labeled were visited by `base_mode = lgrand25`, which flips a 25% coin on every turn (so $(0.75)^{16} \approx 1\%$ chance of going 16 turns without thinking).

Consequently, in all **399** Round 0 training states:
- Only **`2 / 399` (`0.5%`)** were `stuck=True` (repeating commands).
- Only **`12 / 399` (`3.0%`)** had `since_last_think >= 8` (and **0** had `>= 18`), even though those 12 had an **`~85%`** positive label rate.
- `Turns since last think: never` and `Kept reasoning in context: no` **only ever appeared in turns `0–3`**, where thinking rarely helped (`17.3%` positive vs `31.4%` when `has_kept=True`).

When `lglora50` was put in closed-loop control live in Jericho, two self-reinforcing traps emerged:

1. **The "Never-Woke-Up" Trap (`L5-S10`, `L7-S10`, `L5-S1`, `L7-S1`, `L9-S3`, `L9-S10`, `L3-S8`):**
   - The LoRA learned a shortcut on the v1 status line: `Turns since last think: never | Kept reasoning in context: no` → `NO`.
   - When the agent spawned outside the kitchen and wandered `go north` / `go south`, saying `NO` on turns 1–4 kept `since=never` and `has_kept=no` forever — locking the gate into **`0` fires for 25–100 consecutive turns** (`8/50` games, `0.038` mean score; e.g., on `L7-S10` `lglora50` scored `0.000` with 0 thinks while `lgrand25` **won `1.000`**).

2. **The "Mid-Game Silence Trap" (`L5-S2`, `L7-S5`, `L3-S2`):**
   - In `L5-S2`, `lglora50` started cleanly (3 thinks on turns 5, 7, 8 → read cookbook, diced pepper, `3/8` score by turn 12).
   - At turn 15 it missed a parser verb (`use stove on green hot pepper` → `"That's not a verb I recognise."`) and then looped `roast green hot pepper with oven fire/heat` for **37 straight turns** (turns 15–52) until loop-death (`0.375`, while `lgrand25` **won `1.000`**).
   - Because Round 0 almost never contained parser loops or large `since_last_think`, live firing **collapsed monotonically with idleness**:

| Live State Regime (`lglora50`, 50 games) | Fired / Total | Live Fire% |
|---|---:|---:|
| `since_think = 1–3` *(in-distribution)* | 111 / 487 | **22.8%** |
| `since_think = 4–8` | 48 / 350 | 13.7% |
| `since_think = 9–15` | 14 / 216 | 6.5% |
| `since_think = never` *(never thought yet)* | 42 / 651 | 6.5% |
| `stuck_4 = True` *(≤2 distinct cmds in last 4)* | 14 / 384 | **3.6%** |
| `gfail = True & stuck_4 = True` | 10 / 324 | **3.1%** |
| `since_think = 16+` | 6 / 459 | **1.3%** |

*Analogy:* Training a self-driving car exclusively on expert human footage achieves high offline accuracy on human-camera photos (`0.767` AUROC), but the moment the car drifts onto the gravel shoulder (= skips thinking and enters a loop), it sees an unvisited state and freezes instead of steering back onto the road.

---

## 5. Why Round 2 (DAgger) Makes Theoretical & Practical Sense

In **Round 2**, we keep the **exact same counterfactual oracle** (Step B: $K=3$ `THINK` vs `SKIP` forks, $H=5$, frozen player) and fix **both** causes of the Silence Trap cleanly — without any hand-coded rule overrides at inference time:

1. **On-Policy DAgger State Collection (`round2_dagger_cooking_8b.yaml`):**
   - Run Phase 1 on the **same training split** (`cooking` levels `2, 4, 6, 8`, seeds `1–10` — held-out eval levels `1, 3, 5, 7, 9` remain 100% untouched!) using **Round 1's `lglora50` itself** (`best_adapter`) as the trajectory collector.
   - This naturally drives the agent into the exact blind spots Round 0 missed (`never`-thought wandering, `since_think >= 6`, and mid-game refusal/navigation loops).
   - `sampling_strategy: dagger` in [`counterfactual.py`](../counterfactual.py) deduplicates by `(clean_obs, last_command, stuck, idle>=6)` so stuck/long-idle turns are not discarded as duplicates of the first visit, and dedicates up to half of each game's sampled states (`states_per_game: 10`) to blind-spot turns while stratifying the rest across normal play.
   - Phase 2 runs the exact same frozen-player `THINK` vs `SKIP` counterfactual rollouts (`rollout_mode: "0"`, `lora_request=None`), labeling recovery states with strong positive $\Delta Q$ whenever `THINK` breaks a loop that `SKIP` stays trapped in.

2. **Shortcut-Free, Bounded Gate Prompt (`prompt_version: v2` in [`gate_lora.py`](../gate_lora.py)):**
   - Replace the v1 status line (`Turns since last think: never | Kept reasoning in context: no`) with:
     ```text
     Turn: {turn} | Turns since last think: {0-2 | 3-5 | 6+} | Repeating recent commands: {yes | no}
     ```
   - `effective_since = turn if since_last_think is None else since_last_think`, bucketed into **`0-2` / `3-5` / `6+`**.
   - **Zero `"never"` token, zero `"Kept reasoning: no"` shortcut, zero unbounded OOD integers (`22`, `44`, `95`),** plus a 100% game-agnostic `Repeating recent commands: yes/no` cue (`<= 2` distinct commands in last 4 turns).
   - `train_gate_lora.py` writes `gate_lora_meta.json` inside each saved adapter folder so `Engine` + `LoraGate` automatically load `v1` for Round 1 adapters and `v2` for Round 2 adapters with zero train/eval skew.

3. **Dataset Aggregation (Round 0 + Round 2 → ~750–800 States):**
   - Train Round 2 Gate-LoRA (`round2_gate_lora_8b.yaml`) on the **union** of Round 0 (`lgrand25`-visited states, ~399) and Round 2 (`lglora50`-visited states, ~350–400), strictly grouped by game (`seeds 1–8` train vs `seeds 9–10` val across **both** rounds, zero game leakage).
   - Validation reports both aggregate metrics and per-source metrics (`val_round0` and `val_round2`) so we verify the model preserves normal-play ranking while mastering loop/silence recovery.

4. **Held-Out Evaluation (`round2_eval_cooking_8b.yaml`):**
   - Evaluate Round 2's Gate-LoRA (`lglora50` + calibrated budget sweep) on the exact same untouched held-out split (`cooking` levels `1, 3, 5, 7, 9`, seeds `1–10`) to test whether eliminating the Silence Trap lifts `lglora` from `0.426` toward `lgrand25` (`0.549`) and `lr4` (`0.601`) at substantially fewer tokens.
