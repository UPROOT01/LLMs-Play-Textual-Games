# Round 2 — On-Policy DAgger Results, Myopic Horizon Discovery ($H=5$), and Round 2.5 (Hindsight Backtracking)

**Base player (frozen):** `Qwen/Qwen3-8B-FP8` · **Prompt:** `CoT+strictnothink` · **Memory:** `keep=previous`  
**Adapter:** Gate-LoRA `v2` (`r=16, alpha=32`, attention `q/k/v/o_proj`), trained on **Round 0 (399 states) + Round 2 DAgger (388 states) = 787 states** (`627` train / `160` val on `seeds 9–10`, `0` truncated).  
**Held-out live evaluation:** 50 completely unseen games/mode (`cooking` levels `1, 3, 5, 7, 9`, seeds `1–10`) in [`results_round2/eval_cooking`](../results_round2/eval_cooking).

---

## 1. Offline Validation Improvement (Round 1 → Round 2 DAgger)

- **On Round 0's exact same 80 held-out val states:** `wBCE` dropped `0.6617 → 0.5576`, `wAUROC` climbed `0.767 → 0.791`, `r(dN)` climbed `+0.205 → +0.251`, `r(dQ)` climbed `+0.168 → +0.218`, and `@25%` gain jumped **2.4×** (`+0.0064 → +0.0156`).
- **On the new Round 2 DAgger val slice (80 states):** **`AUROC = 0.868`**, **`wAUROC = 0.826`**, `wBCE = 0.5377`, delivering **`2.63×` Always-Think `dNorm` gain** at `p ≥ 0.50`.
- **Silence Trap inverted:** firing climbed monotonically with idleness (`0–2`: `22.0%` → `3–5`: `36.4%` → `6+`: `47.1%` at `p≥0.57`, `50.0%` at `p≥0.50`), instead of collapsing to `1.3%–6.5%`.

---

## 2. Live Held-Out Results (`cooking` L1, 3, 5, 7, 9 · 50 games/mode)

| Mode | Norm | Win% | Loop% | 0-Thk | Fire% | Gen Tok | L1 | L3 | L5 | L7 | L9 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `CoT` / `0` | 0.275 | 10% | 52% | 50 | 0.0% | 452 | 0.660 | 0.264 | 0.225 | 0.109 | 0.118 |
| `R2 lglora65` | 0.355 | 18% | 32% | 21 | 3.8% | 1,890 | 0.580 | 0.491 | 0.312 | 0.318 | 0.073 |
| `R1 lglora50` | 0.426 | 20% | 34% | 8 | 10.2% | 2,649 | 0.700 | 0.436 | 0.475 | 0.345 | 0.173 |
| **`R2 lglora50`** | **0.447** | 20% | 36% | 9 | 12.9% | **3,433** | **0.780** | 0.555 | 0.375 | 0.345 | 0.182 |
| `lgfail` | 0.406 | 26% | 22% | 15 | 20.9% | 4,376 | 0.600 | 0.700 | 0.275 | 0.336 | 0.118 |
| **`R2 lglora35`** | **0.528** | **28%** | **20%** | 6 | **24.7%** | **5,865** | 0.680 | **0.736** | 0.525 | 0.464 | **0.236** |
| `lgrand25` | 0.549 | 34% | 10% | 1 | 25.4% | 8,323 | 0.600 | 0.591 | 0.738 | 0.664 | 0.155 |
| `lsr4` | 0.508 | 28% | 0% | 0 | 24.0% | 9,490 | 0.740 | 0.718 | 0.438 | 0.309 | 0.336 |
| `lr4` | 0.601 | 32% | 0% | 0 | 22.8% | 10,741 | 0.780 | 0.682 | 0.750 | 0.418 | 0.373 |
| `er4` | 0.428 | 14% | 4% | 0 | 23.8% | 14,631 | 0.480 | 0.500 | 0.550 | 0.345 | 0.264 |
| `CoT` / `e1` | 0.545 | 12% | 0% | 0 | 97.7% | 43,550 | 0.620 | 0.618 | 0.588 | 0.600 | 0.300 |

- **`R2 lglora35` (`0.528`, `5,865` tok)** statistically significantly beats **Round 1 `lglora50`** (`+0.102`, 95% CI `[+0.005, +0.203]`, `P(>0) = 0.980`) and **`lgfail`** (`+0.122`, `P(>0) = 0.979`), beats `lsr4` at **−38% tokens**, beats `er4` at **−60% tokens**, and ties Always-Think `e1` with **2.3× the win rate (`28%` vs `12%`) at `7.4×` fewer tokens**.
- At the **same firing rate** as `lgrand25` (`24.7%` vs `25.4%`), `R2 lglora35` uses **30% fewer tokens** (`5,865` vs `8,323`) because it avoids burning `1,370`-token thoughts outside the kitchen.

---

## 3. Root Cause of Remaining Gap: Myopic Horizon Bias ($H = 5$)

Splitting the 50 held-out games by whether `R2 lglora35` ever reached the cookbook reveals **100% of the gap to `lr4`**:

| Mode | All 50 games | **39 games w/ Cookbook (in-horizon)** | **11 games No-Cookbook (>5-step nav)** |
|---|---:|---:|---:|
| **`R2 lglora35`** | 0.528 (`5.9k` tok) | **`0.667` (`35.9%` wins, `7.1k` tok) — #1** | **`0.035`** (`0%` wins, `1.6k` tok) |
| `lr4` | 0.601 (`10.7k` tok) | 0.638 (`35.9%` wins, `7.6k` tok) | 0.466 (`18.2%` wins, `21.8k` tok) |
| `lgrand25` | 0.549 (`8.3k` tok) | 0.610 (`38.5%` wins, `6.2k` tok) | 0.335 (`18.2%` wins, `16.0k` tok) |
| `lsr4` | 0.508 (`9.5k` tok) | 0.526 (`28.2%` wins, `7.1k` tok) | 0.444 (`27.3%` wins, `18.0k` tok) |
| `R1 lglora50` | 0.426 (`2.6k` tok) | 0.516 (`25.6%` wins, `3.2k` tok) | 0.105 (`0%` wins, `0.8k` tok) |
| `lgfail` | 0.406 (`4.4k` tok) | 0.476 (`30.8%` wins, `5.5k` tok) | 0.157 (`9.1%` wins, `0.5k` tok) |

- Once the cookbook is reached (rewards arrive within 5 steps), **`R2 lglora35` beats EVERY baseline in the benchmark, including `lr4` (`0.667` vs `0.638` at fewer tokens!)**.
- Before the cookbook is reached (spawning far from the kitchen in L5/L7/L9), finding the kitchen + reading the recipe + scoring takes **10–25 steps** — strictly longer than our $H=5$ counterfactual rollout. Thus the $H=5$ oracle labeled `97%` of pre-cookbook states `NO`, leaving `11/50` games stranded in wandering loops (`0.035`).

---

## 4. Round 2.5 Plan — Hindsight Counterfactual Backtracking (`backtrack.py`)

Before moving to Round 3 (native `</think>`-LoRA), **Round 2.5** eliminates the $H=5$ horizon blindness directly using **full-episode hindsight counterfactual backtracking** (`backtrack.py`, `rl_configs/round25_backtrack_cooking_8b.yaml`):

1. **Wave-batched base rollouts (`wave_size=10`):** play training games (`levels 2, 4, 6, 8`, `seeds 1–20`) under `lglora35` (`gate_lora_r2/best_adapter`) so their prefixes stay hot in vLLM's Automatic Prefix Cache.
2. **Target looped & zero-score stalled games (`target_mode: loop_and_stall`):** catch both `loop_stopped=True` games and 0-score multi-room wandering stalls.
3. **Round 0 (`t_loop_start` probe):** jump straight to the loop entry (first `stuck=True` / 2nd cycle visit, NOT step `T-1`) and run $K=2$ parallel full-episode continuations forcing `THINK` at step 0, then continuing under **`lglora35`** itself. Most wandering loops rescue in a single round.
4. **Batched binary search (`Rounds 1..5`):** only for games where `t_loop_start` fails (earlier irreversible mistake), binary search `[0, t_loop_start - 1]` across all remaining games in parallel to find the *latest* rescuing turn $t^*$.
5. **Clean label filtering (zero poisoned `NO`s):** emit ONLY rescued $t^*$ states (`round25_states.jsonl`, schema-compatible with `train_gate_lora.py`, using step-0 `first_think_tokens` for the token penalty). Drop too-late `FAIL` probes and unrescuable games cleanly, and mix the rescued `YES` states with Round 0 + Round 2 (`round25_gate_lora_8b.yaml`) so the gate learns *when* to wake up from loops without giving up its 30% token savings on normal turns.
