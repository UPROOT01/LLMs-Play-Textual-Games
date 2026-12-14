# Cooking Game Experiments Master Table & Critical Review (Post-Gregorio, Pre-LoRA Gate)

**Purpose:** Working foundation for finishing Gregorio Dimaglie's paper (*"Don't Overthink It: Intermittent Self-Evaluation in Reasoning Language Models Playing Textual Games"*, baseline draft: `2025_12_Dimaglie_Executive+summary.pdf`).  
**Scope:** All TextWorld Cooking experiments, diagnostics, and controls run after Gregorio's last commit (`598b47aa`, Jan 2026) and before the LoRA-gate line of work (Round 0 counterfactual diagnostic, Nov 29–30, 2026).  
**Primary sources:** `Code/Benchmark/THESIS_LOG.md`, `Code/Benchmark/presentation/findings.html`, `Code/Benchmark/presentation/update_nov26.html`, `Code/Experiments/Experiment5_CorrectedGraphs.ipynb`–`Experiment8_LastReasoning.ipynb`, `Code/Benchmark/analysis.ipynb`, `Code/Benchmark/why_lr4.ipynb`, and raw JSON/log records in `Code/Benchmark/results/`.

---

## 1. Direct Audit Against Gregorio's Executive Summary

Before adding new experiments, the current draft (`2025_12_Dimaglie_Executive+summary.pdf`) needs specific corrections and updates where post-thesis work overturned or sharpened its claims:

| Paper Section | Current Claim in Gregorio's Draft | What Post-Thesis Data Shows | Action for the Paper |
|---|---|---|---|
| **§1, §3.3 (Fig. 5), §3.5 (Fig. 6), §5** | *"Ephemerality is beneficial in the 1-think, detrimental at low n (between 2 and 8), and irrelevant at higher n."* Praises "non-ephemeral 4-think" (`0.42` vs `0.48`, 39.5% of execution time). | **Inverted-flag bug discovered in Exps 3 & 5:** both notebooks called `LLMAgentSelfEvaluate(..., reads_own_reasoning=ephemeral)`, swapping the ephemeral and non-ephemeral labels. The `0.42` run in Fig. 6 was actually **ephemeral `er4`**; true non-ephemeral `r4` scored **`0.252`**. | **Must correct.** Swap labels/legends in Fig. 5 & Fig. 6, and reverse the narrative: keeping *all* thoughts (`r4`) hurts; **ephemerality helps intermittent thinking too**. |
| **§3.5 (Fig. 7) & §3.6 (Fig. 8)** | Only evaluates non-ephemeral `r4` and `r10` on full Cooking (L1–9) because of the Exp 5 bug, leaving `er4` missing. | Running the missing `er4` (Exp 7e) recovers `0.40` vs `r4`'s `0.25` at 18% of `e1`'s tokens—reconciling why Fig. 7's `r4` looked much weaker than Fig. 6's mislabelled `0.42`. | **Insert `er4` (Exp 7e) and `lr4` (Exp 8)** into the core Cooking curves and tables. |
| **§2 (Methodology)** | Single model (`Qwen3-4B`), sequential HuggingFace execution, cost measured as CPU seconds (`time.process_time()`). | Scaled to **4 Qwen3 sizes** (`1.7B, 4B, 8B-FP8, 14B-AWQ`) + **3 other families** (`gpt-oss-20b`, `SmolLM3-3B`, `DeepSeek-R1-Distill-Llama-8B`) on vLLM; cost measured in **generated tokens/game** (hardware- and batching-independent). | **Upgrade methodology** to token-based cost and multi-scale / cross-family evaluation. |
| **§3.4 & §5 (Future Work: Adaptive `n`-think)** | Proposes jittered `random n-think` and leaves *adaptive/dynamic `n`-think* & *ask-to-think* for future work, motivated by uneven reasoning density (§1.1). | Tested random-rate (`grand25`, `grand50`) and rule-based event gates (`gfail`, `lgfail`, `gfailidle4`, `gfailstuck4`). **None of the heuristic gates beat random thinking at matched cost**, and `grand50` already saturates `e1`. | **Add a strong negative-result section** on naive heuristic gating; frame learned semantic gating as the actual open challenge. |
| **§1 & §5 (Semi-ephemerality)** | Mentions semi-ephemerality only in thesis future work; paper contrasts only `r4` (keep all) vs `e1` (keep none). | Completed full retention spectrum: `0`, `r4` (all), `er4` (none), `lr4` (last thought), `lsr4` (3-sentence summary), `e1`. Found a **scale-dependent capability sweet spot** (real win-rate & score gain at `8B`, absent at `1.7B–4B`, saturated by clean `er4` at `14B`). | **Make the retention spectrum a central contribution** alongside `n`-think. |
| **§3.6 (CoT Prompting)** | *"We can confidently hypothesize that a more advanced or game environment-specific prompt engineering would capitalize on these improvements."* | Testing a stricter game-agnostic grounded prompt (`CoT_grounded`) reveals **scale-inversion**: helps `3B` (`+0.072`) and `8B` (halves eat-losses), flat on `gpt-oss`, **hurts `14B` (`−0.072`, `e1` wins `48% → 22%`)**. | **Revise this hypothesis** with empirical evidence that defensive prompt rules can paralyze stronger RLMs. |
| **§3–§4 (Metrics)** | Reports only mean normalized score (and turn-level qualitative coding on `r4`). | Adding **win rate** (`score == max_score`) and **terminal failure-mode auditing** revealed that late `eat <ingredient>` mistakes preserve high partial score (`0.55–0.60`) while collapsing win rate (`12%` vs `32%`). | **Report Win % alongside Normalized Score** throughout the paper. |

---

## 2. Master Quantitative Tables ("What We Actually Have")

> **Conventions across all tables below:**
> - **Standard benchmark slice:** TextWorld Cooking odd levels `1, 3, 5, 7, 9`, seeds `1–10` (`n = 50` games/cell), `max_steps = 100`, loop stop `window = 20, max_distinct = 2`. Exceptions (`L1–9`, `S11–30`, legacy HF runs without loop stop) are marked explicitly.
> - **Score:** mean normalized score (`score / max_score`). **Win%:** fraction reaching `score == max_score`. **Eat%:** fraction ended early by the game on an `eat <ingredient>` command (from log audits in `THESIS_LOG.md`). **Loop%:** fraction stopped by the loop detector.
> - **Gen / Thk:** mean total generated tokens / thinking-only tokens per game (in thousands, `k`).
> - **`capN%`:** share of *normal* (non-thinking) turns that hit `NORMAL_MAX_TOKENS = 100` (primary diagnostic of Qwen3's soft `/no_think` drift confound; **`>5%` flagged with `⚠`**).

### Table 2A — Erratum & Core Ephemerality Completion on Gregorio's Model (`Qwen3-4B`)

| Source / Slice | Prompt | Mode | `n` | Score | Win% | Loop% | Gen Tok | Tok/Step | Notes |
|---|---|---|---:|---:|---:|---:|---:|---:|---|
| **Exp 5 corrected** (Cooking L1, S1–50) | `default` | `0` | 50 | 0.064 | — | — | *(32s CPU)* | — | Unaffected by flag bug |
| Exp 5 corrected (Cooking L1, S1–50) | `default` | `r4` *(was `er4`)* | 50 | 0.252 | — | — | *(189s CPU)* | — | True non-ephemeral (`reads_own_reasoning=True`) |
| Exp 5 corrected (Cooking L1, S1–50) | `default` | **`er4`** *(was `r4`)* | 50 | **0.420** | — | — | *(347s CPU)* | — | True ephemeral (`+0.168` over `r4`) |
| Exp 5 corrected (Cooking L1, S1–50) | `default` | `r10` *(was `er10`)* | 50 | 0.204 | — | — | *(169s CPU)* | — | True non-ephemeral |
| Exp 5 corrected (Cooking L1, S1–50) | `default` | **`er10`** *(was `r10`)* | 50 | **0.248** | — | — | *(231s CPU)* | — | True ephemeral (`+0.044` over `r10`) |
| Exp 5 corrected (Cooking L1, S1–50) | `default` | `e1` | 50 | **0.480** | — | — | *(879s CPU)* | — | Unaffected by flag bug |
| **Exp 7 / 7e / 8** (Cooking L1–9, S1–10) | `default` | `0` *(Exp 6)* | 90 | 0.079 | 0% | 0%* | — | — | *Legacy HF runner (no loop detector) |
| Exp 7 / 7e / 8 (Cooking L1–9, S1–10) | `CoT` | `r4` *(Exp 7)* | 90 | 0.249 | 2% | 0%* | 7.2k | 82 | Keep all thoughts → collapses |
| Exp 7 / 7e / 8 (Cooking L1–9, S1–10) | `CoT` | **`er4`** *(Exp 7e)* | 90 | **0.398** | **9%** | 22% | 10.8k | 146 | Ephemeral: 84% of `e1` score at 18% tokens |
| Exp 7 / 7e / 8 (Cooking L1–9, S1–10) | `CoT` | **`lr4`** *(Exp 8)* | 90 | **0.420** | 8% | 17% | 11.8k | — | `lr4 − er4 = +0.02` (`p = 0.28`, n.s.); `r4 − lr4 = −0.17` (`p < 0.001`) |
| Exp 7 / 7e / 8 (Cooking L1–9, S1–10) | `CoT` | `e1` *(Exp 7)* | 90 | **0.475** | 8% | 0%* | 59.6k | 777 | 5.5× token cost of `er4`, same win rate |

---

### Table 2B — Core Multi-Scale & Cross-Family Matrix (Retention Spectrum: `0`, `r4`, `er4`, `lr4`, `lsr4`, `e1`)

*All rows on Cooking odd levels `1, 3, 5, 7, 9`, seeds `1–10` (`n = 50`/cell), except DeepSeek (partial `n = 5–28`). **Bold control rows** mark the cleanest, confound-free comparison for each model.*

| Model (Family) | Prompt / Control | Mode | `n` | Score | Win% | Eat% | Loop% | Gen Tok | Thk Tok | `capN%` | Status / Validity |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| **`Qwen3-1.7B`** | `CoT` | `0` | 50 | 0.015 | 0% | 0% | 48% | 1.6k | 0.0k | 0.5% | Clean baseline |
| `Qwen3-1.7B` | `CoT` | `r4` | 50 | 0.053 | 0% | — | 26% | 5.1k | 2.5k | 4.1% | Confounded: 77–93% empty thinks |
| `Qwen3-1.7B` | `CoT` | `er4` | 50 | 0.035 | 0% | — | 14% | 2.4k | 1.6k | 0.1% | Confounded: 93% empty thinks |
| `Qwen3-1.7B` | `CoT` | `lr4` | 50 | 0.056 | 0% | — | 6% | 3.0k | 2.0k | 0.3% | Confounded: 92% empty thinks |
| `Qwen3-1.7B` | `CoT` | `e1` | 50 | 0.207 | 0% | — | 16% | 42.9k | 42.9k | 0.0% | Clean (8% empty thinks) |
| **`Qwen3-1.7B`** | **`CoT+nonempty`** | `r4` | 50 | 0.054 | 0% | — | 30% | 6.4k | 5.3k | 0.2% | **Clean** (18% unclosed `</think>`) |
| **`Qwen3-1.7B`** | **`CoT+nonempty`** | `er4` | 50 | 0.120 | 0% | — | 14% | 10.0k | 9.2k | 0.4% | **Clean** (`+0.085`, `p=0.003` vs `CoT`) |
| **`Qwen3-1.7B`** | **`CoT+nonempty`** | **`lr4`** | 50 | **0.165** | 0% | — | 18% | 11.9k | 10.6k | 0.7% | **Clean** (`≈ e1`, `p=0.25`, at ¼ tok) |
| **`SmolLM3-3B`** *(HF)* | **`CoT`** *(fixed)* | `0` | 50 | 0.047 | 0% | 0% | 80% | 0.4k | 0.0k | 0.0% | **Clean** (re-run w/ `think_prefill` + `rep_pen=1.08`) |
| `SmolLM3-3B` | `CoT` *(fixed)* | `er4` | 50 | 0.104 | 0% | — | 2% | 16.1k | 15.3k | 0.2% | **Clean** (0.5% capped thinks) |
| `SmolLM3-3B` | `CoT` *(fixed)* | `lr4` | 50 | 0.146 | 0% | — | 0% | 17.8k | 16.9k | 1.3% | **Clean** (`lr4−er4 = +0.042`, `p=0.17` n.s.) |
| `SmolLM3-3B` | `CoT` *(fixed)* | `lsr4` | 50 | 0.080 | 0% | — | 0% | 16.9k | 13.3k | 4.0% | **Clean** |
| `SmolLM3-3B` | `CoT` *(fixed)* | `e1` | 50 | 0.162 | 0% | — | 2% | 61.1k | 61.1k | 0.0% | **Clean** (0% wins across all modes) |
| **`Qwen3-4B`** | `default` *(legacy)* | `0` | 50 | 0.073 | 0% | 0% | 0%* | — | — | — | Legacy HF baseline (no loop stop) |
| `Qwen3-4B` | `CoT` *(legacy)* | `r4` | 50 | 0.237 | 2% | 2%† | 0%* | 7.0k‡ | 6.4k‡ | 0.0% | Legacy HF (~20% empty thinks; ‡S11–20 logs) |
| `Qwen3-4B` | `CoT` *(legacy)* | `er4` | 50 | 0.346 | 6% | 6%† | 24% | 10.9k | 10.4k | 0.0% | Exp 7e (~20% empty thinks) |
| `Qwen3-4B` | `CoT` *(legacy)* | `lr4` | 50 | 0.425 | 6% | 1%† | 16% | 11.7k | 11.1k | 0.0% | Exp 8 (~20% empty thinks) |
| `Qwen3-4B` | `CoT` *(legacy)* | `e1` | 50 | 0.469 | 8% | 20%† | 0%* | 61.7k | 61.6k | 0.0% | Legacy HF (†Eat% on L1–9 logs) |
| **`Qwen3-4B`** | **`CoT+nonempty`** | `r4` | 50 | 0.339 | 8% | 2% | 36% | 5.2k | 4.7k | 0.0% | **Clean** vLLM (`r4` still worst) |
| **`Qwen3-4B`** | **`CoT+nonempty`** | `er4` | 50 | 0.403 | 8% | 4% | 12% | 14.0k | 13.4k | 0.2% | **Clean** vLLM |
| **`Qwen3-4B`** | **`CoT+nonempty`** | **`lr4`** | 50 | **0.426** | 4% | 4% | 4% | 16.8k | 16.2k | 0.6% | **Clean** vLLM (`lr4−er4 = +0.023`, `p=0.61` n.s.) |
| **`Qwen3-8B-FP8`** | `CoT` | `0` | 50 | 0.275 | 10% | 8% | 52% | 0.5k | 0.0k | 0.1% | Clean baseline |
| `Qwen3-8B-FP8` | `CoT` | `r4` | 50 | 0.480 | 20% | 18% | 0% | 6.2k | 5.4k | **8.8% ⚠** | Mild `/no_think` drift |
| `Qwen3-8B-FP8` | `CoT` | `er4` | 50 | 0.413 | 12% | 36% | 0% | 16.4k | 15.3k | **18.1% ⚠** | **Confounded** by `/no_think` drift |
| `Qwen3-8B-FP8` | `CoT` | `lr4` | 50 | 0.579 | 32% | 10% | 2% | 9.5k | 9.2k | 0.6% | Clean (also `n=100` S11–30: `0.561`, 25% win) |
| `Qwen3-8B-FP8` | `CoT` | `lsr4` | 50 | 0.511 | 22% | 16% | 2% | 14.0k | 12.8k | 4.1% | Mild drift + 6.9% empty-summary bug |
| `Qwen3-8B-FP8` | `CoT` | `e1` | 50 | 0.545 | 12% | 30% | 0% | 43.6k | 43.5k | 0.0% | **Clean** (no normal turns → 0% drift) |
| **`Qwen3-8B-FP8`** | **`CoT+strictnothink`** | `er4` | 50 | 0.428 | 14% | 8% | 4% | 14.6k | 14.4k | **0.0%** | **Clean** (eat-losses dropped `36% → 8%`) |
| **`Qwen3-8B-FP8`** | **`CoT+strictnothink`** | **`lr4`** | 50 | **0.601** | **32%** | 14% | 0% | 10.7k | 10.6k | **0.0%** | **Clean — Best 8B** (`+0.173, p=0.004` vs `er4`) |
| **`Qwen3-8B-FP8`** | **`CoT+strictnothink`** | **`lsr4`** | 50 | 0.508 | **28%** | **4%** | 0% | **9.5k** | 8.7k | **0.0%** | **Clean** (beats `e1` wins `p=0.022` at 22% tok) |
| **`DeepSeek-R1-8B`** | `CoT` | `0 / er4 / lr4 / e1` | 5–28 | 0.00–0.06 | 0% | — | 0–100% | 0.4–77k | 0–77k | **2–60% ⚠** | **Dropped:** outputs prose instead of commands |
| **`Qwen3-14B-AWQ`** | `CoT` | `0` | 50 | 0.144 | 4% | 4% | 26% | 0.8k | 0.0k | 0.0% | Clean baseline |
| `Qwen3-14B-AWQ` | `CoT` | `er4` | 50 | 0.628 | 32% | 14% | 0% | 9.6k | 8.5k | **16.9% ⚠** | **Confounded** by `/no_think` drift |
| `Qwen3-14B-AWQ` | `CoT` | `lr4` | 50 | 0.735 | 44% | 12% | 0% | 7.1k | 6.5k | **5.8% ⚠** | Mild drift |
| `Qwen3-14B-AWQ` | `CoT` | `lsr4` | 50 | 0.608 | 30% | 16% | 0% | 7.1k | 5.0k | **19.9% ⚠** | **Confounded** by `/no_think` drift |
| `Qwen3-14B-AWQ` | `CoT` | `e1` | 50 | **0.746** | **48%** | **2%** | 2% | 25.3k | 25.3k | 0.0% | **Clean** (no normal turns) |
| **`Qwen3-14B-AWQ`** | **`CoT+strictnothink`** | **`er4`** | 50 | **0.685** | **48%** | **4%** | 0% | 7.5k | 7.3k | **0.0%** | **Clean — matches `e1` wins (24 vs 24) at 30% tok!** |
| **`Qwen3-14B-AWQ`** | **`CoT+strictnothink`** | `lr4` | 50 | 0.657 | 42% | 8% | 2% | 6.2k | 6.0k | **0.2%** | **Clean** (`lr4−er4 = −0.029`, `p=0.48` n.s.) |
| **`Qwen3-14B-AWQ`** | **`CoT+strictnothink`** | `lsr4` | 50 | 0.618 | 38% | **4%** | 4% | **5.6k** | 4.7k | **0.1%** | **Clean** |
| **`gpt-oss-20b`** *(OAI)* | **`CoT+ne+oneline`** *(Run 1)* | `0` | 50 | 0.331 | 12% | — | 52% | 0.7k | 0.0k | 7.2% | **Clean** (after `+oneline`; raw `0` was 0.185) |
| `gpt-oss-20b` | `CoT+ne+oneline` *(Run 1)* | `r4` | 50 | 0.379 | 14% | 16% | 2% | 2.6k | 2.1k | 4.4% | **Clean** (`r4−er4 = −0.113`, `p=0.041`) |
| `gpt-oss-20b` | `CoT+ne+oneline` *(Run 1)* | **`er4`** | 50 | **0.493** | 12% | 24% | 0% | 6.4k | 5.7k | 9.4% | **Clean** (`er4−0 = +0.162`, `p=0.005`) |
| `gpt-oss-20b` | `CoT+ne+oneline` *(Run 1)* | `lr4` | 50 | 0.451 | 16% | 14% | 0% | 5.5k | 5.1k | 4.5% | **Clean** (`lr4−er4 = −0.042`, `p=0.39`) |
| `gpt-oss-20b` | `CoT+ne+oneline` *(Run 1)* | `e1` | 50 | 0.451 | 10% | 18% | 0% | 36.9k | 36.9k | 0.0% | **Clean** (6× `er4` tok, no gain) |
| **`gpt-oss-20b`** | **`CoT+oneline`** *(Run 2)* | `0` | 50 | 0.289 | 6% | 4% | 54% | 0.8k | 0.0k | 7.7% | Replicate (0 retries in Run 1 → identical setup) |
| `gpt-oss-20b` | `CoT+oneline` *(Run 2)* | `er4` | 50 | 0.425 | 12% | 14% | 0% | 6.6k | 6.0k | 7.9% | Pooled `n=100`: `0.459`, 12% win, 6.5k tok |
| `gpt-oss-20b` | `CoT+oneline` *(Run 2)* | **`lr4`** | 50 | **0.550** | **26%** | 20% | 0% | 5.7k | 5.3k | 5.6% | Pooled `n=100`: **`0.501`, 21% win** (`> e1` `p=0.0044`; vs `er4` `p=0.078`) |
| `gpt-oss-20b` | `CoT+oneline` *(Run 2)* | `lsr4` | 50 | 0.437 | 16% | 12% | 0% | 4.4k | 2.9k | 3.0% | Shrank thoughts `477 → 194` tok/think |
| `gpt-oss-20b` | `CoT+oneline` *(Run 2)* | `e1` | 50 | 0.458 | 6% | 24% | 0% | 40.3k | 40.3k | 0.0% | Pooled `n=100`: `0.454`, 8% win, 38.6k tok |

---

### Table 2C — Adaptive / Event-Based Gating vs Random Gating (`cooking_fail`, `cooking_fail2`, `cooking_lgfail_8b`, `gpt-oss`)

*Tests Gregorio's "adaptive/dynamic `n`-think" hypothesis: do simple reactive triggers (`gfail` = think after refused command; `gfailidle4` = +think after 4 quiet turns; `gfailstuck4` = +think when ≤2 distinct cmds in last 4) beat random-turn thinking (`grand25`, `grand50`)?*

| Model | Prompt | Seeds (`n`) | Mode | Score | Win% | Loop% | Gen Tok | Thk Tok | `capN%` | Verdict vs Matched Random Control |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| `Qwen3-1.7B` | `CoT+nonempty` | S1–10 (50) | `grand25` | 0.179 | 0% | 22% | 10.6k | 9.9k | 0.5% | Control (25% random) |
| `Qwen3-1.7B` | `CoT+nonempty` | S1–10 (50) | **`grand50`** | **0.199** | 0% | 6% | 20.2k | 19.7k | 0.2% | Control (`≈ e1` 0.207 at ½ tok) |
| `Qwen3-1.7B` | `CoT+nonempty` | S1–10 (50) | `gfail` | 0.109 | 0% | **50%** | 14.7k | 14.4k | 0.2% | **Worse** than `grand25` (`−0.070`, `p=0.017`) |
| `Qwen3-1.7B` | `CoT+nonempty` | S1–10 (50) | `lgfail` | 0.067 | 0% | **84%** | 8.7k | 8.5k | 1.3% | Collapses into repeated-refusal loops |
| `Qwen3-1.7B` | `CoT+nonempty` | S1–10 (50) | `gfailidle4` | 0.172 | 0% | 18% | 23.6k | 23.3k | 0.1% | Below `grand50` at higher cost |
| `Qwen3-1.7B` | `CoT+nonempty` | S1–10 (50) | `gfailstuck4` | 0.194 | 0% | 2% | 26.0k | 25.7k | 0.2% | Ties `grand50` at +30% more tokens |
| `Qwen3-4B` | `CoT+nonempty` | S1–10 (50) | `grand25` | 0.328 | 6% | 20% | 13.0k | 12.5k | 0.2% | Control (25% random) |
| `Qwen3-4B` | `CoT+nonempty` | S1–10 (50) | **`grand50`** | **0.487** | 10% | 6% | 29.7k | 29.3k | 0.6% | Control (`≥ e1` 0.469 at ½ tok) |
| `Qwen3-4B` | `CoT+nonempty` | S1–10 (50) | `gfail` | 0.289 | 2% | 28% | 28.3k | 28.1k | 0.3% | Worse than `grand25` at >2× tokens |
| `Qwen3-4B` | `CoT+nonempty` | S1–10 (50) | `lgfail` | 0.241 | 6% | **72%** | 10.2k | 9.7k | **8.0% ⚠** | Collapses into repeated-refusal loops |
| `Qwen3-4B` | `CoT+nonempty` | S1–10 (50) | `gfailidle4` | 0.443 | 10% | 4% | 31.8k | 31.5k | 0.1% | Below `grand50` (`−0.044`, n.s.) at same cost |
| `Qwen3-4B` | `CoT+nonempty` | S1–10 (50) | `gfailstuck4` | 0.345 | 4% | 6% | 38.1k | 37.8k | 0.1% | **Worse** than `grand50` (`−0.142`, `p=0.005`) |
| `Qwen3-8B-FP8` | `CoT+nonempty` | S1–10 (50) | `grand25` | 0.485 | 16% | 0% | 12.8k | 11.7k | **22.2% ⚠** | Control (soft `/no_think` drift present!) |
| `Qwen3-8B-FP8` | `CoT+nonempty` | S1–10 (50) | `grand50` | 0.502 | 12% | 0% | 22.1k | 21.6k | **14.5% ⚠** | Control (`≈ e1` 0.545 at ½ tok) |
| `Qwen3-8B-FP8` | `CoT+nonempty` | S1–10 (50) | `gfail` | 0.405 | 18% | 8% | 9.2k | 8.0k | **19.2% ⚠** | Below `grand25` (`−0.080`, `p=0.12`) |
| `Qwen3-8B-FP8` | `CoT+nonempty` | S1–10 (50) | `lgfail` | 0.493 | 32% | 8% | 3.6k | 3.3k | 0.8% | Apparent winner → **failed replication below** |
| `Qwen3-8B-FP8` | `CoT+nonempty` | S1–10 (50) | `gfailidle4` | 0.422 | 14% | 0% | 22.0k | 21.6k | **8.6% ⚠** | Below `grand50` (`−0.080`) at same cost |
| `Qwen3-8B-FP8` | `CoT+nonempty` | S1–10 (50) | `gfailstuck4` | 0.453 | 20% | 0% | 16.0k | 15.7k | 3.6% | Below `grand25`/`grand50` |
| **`Qwen3-8B-FP8`** | **`CoT+nonempty`** | **S11–30 (100)** | **`grand25`** | **0.509** | 13% | 0% | 12.7k | 11.7k | **20.2% ⚠** | Replication (`all 150`: `0.501`, 14% win) |
| **`Qwen3-8B-FP8`** | **`CoT+nonempty`** | **S11–30 (100)** | `lgfail` | **0.409** | 18% | **22%** | 8.2k | 7.8k | **6.1% ⚠** | **Failed replication:** `−0.100` vs `grand25` (`p=0.018`); `all 150`: `0.437`, 23% win |
| **`Qwen3-8B-FP8`** | **`CoT+nonempty`** | **S11–30 (100)** | **`lr4`** | **0.561** | **25%** | 2% | 12.5k | 12.2k | 0.7% | **Replicated!** `all 150`: `0.567`, **27% win** (`> grand25` score `p=0.041`, wins `p=0.0005`) |
| `gpt-oss-20b` | `CoT+ne+oneline` | S1–10 (50) | `grand25` | 0.438 | 12% | 0% | 6.6k | 6.1k | 7.2% | `≈ er4` 0.493 (`p=0.28`) |
| `gpt-oss-20b` | `CoT+ne+oneline` | S1–10 (50) | `grand50` | 0.487 | 10% | 0% | 12.3k | 12.0k | 9.2% | `≈ e1` 0.451 (`p=0.33`) at ⅓ tok |

**Pooled Event-Gate Tests (`1.7B + 4B + 8B`, `n = 150`):**
- `gfail − grand25 = −0.063` (`p = 0.007`); `gfail − grand50 = −0.128` (`p < 0.001`).
- `gfailidle4 − gfail = +0.078` (`p = 0.005`), still `−0.050` vs `grand50` (`p = 0.074`).
- `gfailstuck4 − gfail = +0.063` (`p = 0.015`), still `−0.065` vs `grand50` (`p = 0.015`).
- `grand50 − e1 = −0.011` (`p = 0.44`); `grand25 − er4 = +0.019` (`p = 0.43`).

---

### Table 2D — Prompt Engineering (`CoT_grounded` vs `CoT`) Across 4 Finished Models (`cooking_grounded.yaml`)

*Each cell `n = 50` (L1,3,5,7,9, S1–10). Pooled `Δ` aggregates the 4 thinking modes (`er4, lr4, lsr4, e1`; `n = 200`/model).*

| Model | Mode `0` (`CoT → G`) | `er4` (`CoT → G`) | `lr4` (`CoT → G`) | `lsr4` (`CoT → G`) | `e1` (`CoT → G`) | Pooled Think `Δ` Score (`p`) | Wins (`CoT → G`) | Eat-Loss (`CoT → G`) | Token `Δ` | `capN%` in `G` (`er4/lsr4`) |
|---|---|---|---|---|---|---:|---:|---:|---:|---:|
| **`SmolLM3-3B`** | 0.047 → 0.050 | 0.104 → **0.190** | 0.146 → **0.210** | 0.080 → **0.137** | 0.162 → **0.241** | **`+0.072`** (`3×10⁻⁶`) | 0 → 0 | — | +0% | 0.1% / 5.2% |
| **`Qwen3-8B-FP8`** | 0.275 → **0.182** (`p=.012`) | 0.413 → **0.513** | 0.579 → 0.565 | 0.511 → **0.568** | 0.545 → 0.568 | `+0.042` (`0.10`) | 39 → 48 | **23% → 12%** (`p=.0021`) | +41% | **17.8% ⚠** / 3.8% |
| **`gpt-oss-20b`** *(+oneline)* | 0.289 → 0.251 | 0.425 → **0.527** | 0.550 → 0.467 | 0.437 → 0.451 | 0.458 → 0.485 | `+0.015` (`0.51`) | 31 → 30 | 18% → 18% | +17% | 8.4% / 6.0% |
| **`Qwen3-14B-AWQ`** | 0.144 → **0.077** (`p=.008`) | 0.628 → **0.522** | 0.735 → 0.666 | 0.608 → 0.606 | 0.746 → **0.636** (`p=.022`) | **`−0.072`** (`0.0015`) | **77 → 53** (`p=.0027`) | 11% → 14% | +42% | **20.2% ⚠** / **16.9% ⚠** |

---

### Table 2E — Mechanistic & Methodological Controls Summary

| Control / Diagnostic | What Was Measured | Key Quantitative Finding | Impact on Interpretation |
|---|---|---|---|
| **Empty `<think>` audit & `+nonempty`** (`why_lr4.ipynb`, `cooking_nonempty.yaml`) | Share of thinking turns closing `<think>\n\n</think>` within ≤4 tokens. | `CoT` intermittent modes: **77–93%** (`1.7B`), **~20%** (`4B`), **2–5%** (`8B`). `+nonempty` prefill raised `1.7B` non-empty rate `7% → 99%` and `lr4` score `0.056 → 0.165` (`p=0.002`). | Refuted the false conclusion that `n`-think fails at `1.7B`. |
| **Multi-line output audit & `+oneline`** (`check_answers.py`, `cooking_gptoss_oneline.yaml`) | Share of normal-turn answers that were multi-line plans / lists / prose on `gpt-oss-20b`. | Raw `CoT+nonempty`: only **55%** valid commands in `0` (`0.185`), **58–71%** in clock modes vs **99.7%** in `e1`. `+oneline` removed 100% of multi-line/list errors and doubled mode `0` (`0.185 → 0.331`). | Without `+oneline`, thinking gains over mode `0` and `e1` over `er4` were inflated by format corruption. |
| **Soft `/no_think` drift audit & `+strictnothink`** (`cooking_strictnothink.yaml`) | `capN%` by `since` (turns since last thought) and paired `CoT` vs `CoT+strictnothink`. | In `CoT er4`, `capN%` rises from `1–2%` (`since=1`) to `43–53%` (`since≥4`, `71%` in `14B lsr4`). `+strictnothink` cut `capN%` to **`0.0–0.2%`**, cut tokens `15–22%`, cut pooled eat-losses **4× (`20.5% → 5.0%`, `p=2×10⁻⁶`)**, confirmed `8B lr4 > er4` (`+0.173, p=0.004`), and eliminated `14B`'s apparent memory gap (`er4` jumped `32% → 48%` wins, matching `e1`). | **Essential control:** separates genuine memory gain (`8B`) from `/no_think` drift (`14B`). |
| **Blind Reasoning Content Coding** (`why_lr4.ipynb`, `n=180` items; Claude judge, κ = 0.70–1.00) | Durable facts, forward planning, fallbacks, state errors, validity in `lr4`/`er4`. | Cooking thoughts state durable facts **100%** (`8B` & `4B`), name later steps **47%** (`8B`) / **28%** (`4B`), fallbacks **33% / 28%**. Valid thoughts score on next turns **62%** (`8B`) / **30%** (`4B`) vs **6% / 2%** when wrong. | Explains *why* kept reasoning works in Cooking (acts as a durable task-state scratchpad) unlike reactive board games. |
| **Kept-Note Comparison (`8B` vs `gpt-oss`)** (`THESIS_LOG.md` 2026-11-19) | Word counts & turns 1–3 progress after `lr4` vs `er4`. | `8B lr4`: 445 median words, 7.2 state words, 6.9 quoted cmds → turns 1–3 score **17% vs 11%** (`p=0.012`). `gpt-oss lr4`: 197 words, 2.8 state words, 22.7 quoted cmds → follows note more (`63% vs 51%`, `p=0.004`) but scores **15% vs 14%** (`p=0.85`). | Whether `lr4` helps depends on *what the model writes* in its thought (state tracking vs command-phrasing trial). |

---

## 3. Experimental Design Rationale ("Why We Did It This Way")

1. **Fix the foundation before scaling (Exps 5 → 7e → 8):**  
   Before building a new benchmark, we audited Gregorio's pickles and caught the inverted `reads_own_reasoning=ephemeral` bug in Exps 3 and 5. Completing `er4` (Exp 7e) and `lr4` (Exp 8) on the *exact same* `Qwen3-4B` L1–9 seeds established continuity with the thesis before changing infrastructure.
2. **Switch from sequential HF + CPU seconds to vLLM + generated tokens:**  
   Sequential HuggingFace runs took hours per model and made wall-clock times hardware-dependent. Moving to vLLM with continuous batching, prefix caching, and measured KV-cache concurrency (`ContextBudget`) enabled ~4,000+ Cooking games across 7 models. Because concurrent batching makes wall-clock seconds non-comparable across runs, **generated tokens per game** became the primary cost metric.
3. **Standardize on odd Cooking levels `1, 3, 5, 7, 9` × seeds `1–10` (`n = 50`/cell), with `11–30` held out for replication:**  
   Odd levels span the full difficulty spectrum (1–9) while cutting compute ~45% so we could test more models, modes, and controls on identical paired `(level, seed)` instances (allowing paired Wilcoxon / McNemar tests). When an unexpected positive result appeared (`8B lgfail`), reserving unseen seeds `11–30` (`n = 100`) let us run a clean out-of-sample replication—which caught a false positive (`lgfail`) while confirming `lr4`.
4. **Complete the retention axis (`r4` → `er4` → `lr4` → `lsr4`):**  
   Rather than treating ephemerality as binary, we tested four retention levels at fixed `n = 4`: keep all (`r4`), keep none (`er4`), keep last raw thought (`lr4`), and keep a 3-sentence summary (`lsr4`). This isolates *context bloat* (`r4` vs `lr4`), *memory value* (`lr4` vs `er4`), and *compression* (`lsr4` vs `lr4`).
5. **Benchmark reactive event gates against matched random-rate controls (`grand25`, `grand50`):**  
   To test Gregorio's "adaptive `n`-think" proposal rigorously, every event gate (`gfail`, `lgfail`, `gfailidle4`, `gfailstuck4`) had to beat not just `0` or `e1`, but **random thinking at the same token budget** (`grand25`/`grand50`). Without random controls, `gfailidle4` or `gfailstuck4` would look artificially successful simply because they think ~40–65% of the time.
6. **Isolate output/template fixes as explicit prompt options (`+nonempty`, `+oneline`, `+strictnothink`):**  
   Each methodological fix was encoded into the prompt identifier and record path rather than mutating existing profiles or overwriting old runs. This kept every before/after comparison strictly controlled, traceable, and reproducible.
7. **Audit win rates and terminal failure modes alongside normalized score:**  
   Because TextWorld Cooking awards partial points for gathering/cutting/cooking ingredients even when the agent fatally eats an ingredient on turn 45, mean normalized score compresses real behavioral differences. Auditing the final command of early-terminated games exposed the `eat <ingredient>` failure mechanism and later verified the 4× drop under `+strictnothink`.

---

## 4. Critical Commentary & Paper-Readiness Audit

### A. Claims That Are Rock-Solid (Ready to Publish as Core Results)
1. **Ephemerality helps intermittent thinking too; keeping all thoughts (`r4`) consistently hurts.**  
   Confirmed on corrected Exp 5, Exp 7e/8 (`Qwen3-4B`: `r4` 0.249 vs `er4` 0.398 / `lr4` 0.420), `Qwen3-1.7B+nonempty` (`r4` 0.054 vs `lr4` 0.165), `Qwen3-8B` (`r4` 0.480 vs `lr4` 0.579), and `gpt-oss-20b` (`r4` 0.379 vs `er4` 0.493, `p = 0.041`).
2. **Low thinking-frequency ceiling across scales and families.**  
   Thinking every turn (`e1`) wastes 2–6× tokens for minimal or zero gain:
   - `grand50 ≈ e1` across `Qwen3-1.7B, 4B, 8B` (pooled `−0.011`, `p = 0.44`) and `gpt-oss-20b` (`0.487` vs `0.451`).
   - Clean `er4` already matches `e1`'s 48% win rate on `Qwen3-14B` at **30% of the tokens** (`7.5k` vs `25.3k`), and matches/exceeds `e1` on `gpt-oss-20b` at **17% of the tokens** (`6.4k` vs `36.9k`).
3. **Simple reactive event gates do not beat random thinking.**  
   Across `1.7B`, `4B`, and `8B`, `gfail` significantly underperforms `grand25` (`−0.063, p = 0.007`) and `grand50` (`−0.128, p < 0.001`) due to uncovered accepted-command loops. Adding idle/stuck second triggers eliminates loops and restores performance, but still fails to beat `grand50`. The one promising cell (`8B lgfail`) failed out-of-sample replication on 100 new seeds (`0.409` vs `0.509`, `p = 0.018`).
4. **Semi-ephemeral memory (`lr4` / `lsr4`) has a genuine, scale-dependent "capability sweet spot."**  
   - **Small models (`1.7B`, `SmolLM3-3B`, `4B`):** no significant `lr4 > er4` gain (`+0.02` to `+0.04`, all `p ≥ 0.06`, 0–8% wins).
   - **Mid-scale (`Qwen3-8B`):** large, replicated gain that survives `+strictnothink` at `0.0%` capping (`lr4` **0.601 / 32% win** vs `er4` **0.428 / 14% win**, `p = 0.004` score / `p = 0.035` wins; `lsr4` **28% win** at `9.5k` tok; both beat `e1` 12% wins at ¼ tokens; replicated on seeds `11–30`).
   - **Stronger scale (`Qwen3-14B`):** under `+strictnothink`, clean `er4` jumps to **0.685 / 48% win**, eliminating the `lr4` edge (`lr4 − er4 = −0.029`, `p = 0.48`).
5. **Defensive prompt grounding (`CoT_grounded`) is scale-inverted.**  
   Helps `SmolLM3-3B` (`+0.072, p = 3×10⁻⁶`) and modestly helps `Qwen3-8B` (halves eat-losses), leaves `gpt-oss-20b` flat (`+0.015`), and significantly **hurts `Qwen3-14B`** (`−0.072, p = 0.0015`; `e1` wins collapse `48% → 22%`, `p = 0.0072` from rigid over-compliance on `prepare meal`). *(Note: `14B e1` has 0% `capN`, so the `e1` regression is 100% free of the `/no_think` drift confound!)*
6. **Multi-turn RLM evaluation requires hard thinking control (`+nonempty`, `+oneline`, `+strictnothink`).**  
   Without them, three silent artefacts distort conclusions: empty `<think>` mimicry in small models (`1.7B`), multi-line plan drift in channel models (`gpt-oss-20b`), and soft `/no_think` decay in mid/large Qwen3 models (`8B/14B`, causing 17–20% capped normal turns and 4× inflated `eat <ingredient>` losses).

---

### B. Critical Limitations & Confounds to Disclose (or Patch Before Submission)

Be upfront about these—any careful reviewer will spot them immediately:

1. **Residual soft `/no_think` drift (`capN%`) in pre-Nov-24 `8B` and `14B` runs:**
   - **Unaffected (completely clean):** All `Qwen3-1.7B`, `Qwen3-4B`, `SmolLM3-3B`, all `e1` runs (0 normal turns), and all `CoT+strictnothink` runs (`8B` and `14B` `er4/lr4/lsr4`).
   - **Affected (`⚠` in tables above):**
     - `Qwen3-8B` `grand25` (`20–22%` `capN`), `grand50` (`14.5%`), and `gfail` (`19.2%`). *Impact:* `gfail` vs `grand25` had similar drift (and `gfail` also lost cleanly on `1.7B` and `4B` where `capN < 0.6%`), so the negative event-gate conclusion still stands. **However**, the `8B lr4` vs `8B grand25` comparison in `cooking_lgfail_8b.yaml` (`0.567` vs `0.501`, `27%` vs `14%` wins) compared clean `lr4` (`0.7%` `capN`) against drifted `grand25` (`20–22%` `capN`). We already proved `8B lr4 > er4` at `0.0%` `capN` under `+strictnothink`, so we should cite `+strictnothink` `er4` (`0.428 / 14% win`) rather than drifted `grand25` as the primary clean baseline for `8B lr4`—or rerun `8B grand25`/`grand50` with `+strictnothink` if we want them in the main paper table.
     - `Qwen3-8B` and `Qwen3-14B` `CoT_grounded` `er4`/`lsr4` (`17–20%` `capN`). *Impact:* Both `CoT` and `CoT_grounded` suffered comparable drift in `er4`/`lsr4`, and `14B`'s worst `CoT_grounded` drop occurred in **`e1` (`0.746 → 0.636`, wins `48% → 22%`) where `capN = 0.0%`**, so the scale-inversion conclusion holds—but `er4`/`lsr4` cells of `CoT_grounded` should be footnoted as pre-`strictnothink`.
2. **Statistical power floor at `n = 50`:**  
   With 50 games per cell (5 levels × 10 seeds), differences smaller than `~0.08–0.10` in normalized score are underpowered. In particular, `gpt-oss-20b` `lr4` vs `er4` (`0.501` vs `0.459`, `21%` vs `12%` wins even when pooled to `n = 100`, `p = 0.078`) should be reported as *suggestive / inconclusive*, not a confirmed gain (whereas `gpt-oss lr4 > e1` in wins `21% vs 8%`, `p = 0.0044`, is solid).
3. **Legacy HF vs vLLM pipeline mismatch on `Qwen3-4B`:**  
   Gregorio's `Qwen3-4B` `0`, `r4`, and `e1` runs used sequential HuggingFace Transformers *without* the `window=20, max_distinct=2` loop detector, while `er4`/`lr4` (Exps 7e/8) and all vLLM runs used the loop detector. Loop-stopping does not change final scores (a looped game has stopped scoring), so scores remain comparable, but `tokens/game` and `loop%` for legacy `4B` are not strictly comparable to vLLM cells unless we compare `tok/step` or re-run `4B e1`/`0` on vLLM.
4. **Incomplete failure regex in `gfail` (`gate.REJECTED`):**  
   Post-hoc log inspection found that `gate.REJECTED` missed ~20–33% of domain-specific refusals (e.g., *"Cutting something requires a knife."*, *"You still miss something."*). Frame `gfail` honestly as a *generic, game-agnostic* refusal detector (matching Gregorio's domain-agnostic goal), and note that `gfailstuck4` catches repeated failed commands regardless of parser wording—yet still failed to beat `grand50`.
5. **Post-hoc discovery of win rate & eat-ingredient failure mode:**  
   Win rate was not pre-registered before running Tier 1; what makes it credible is that (a) it replicated on 100 unseen seeds (`11–30`), and (b) it replicated again under `+strictnothink`. Note also that early-ended game messages are not logged, so "ate an ingredient" is inferred from the final command being `eat <non-meal>`.
6. **Scope of cross-family claims (`gpt-oss-20b`, `SmolLM3-3B`, `DeepSeek-R1-8B`):**  
   - `gpt-oss-20b` was tested in turn-by-turn chat format (where its official template drops prior `analysis` channels, just like Qwen3) rather than tool-call format; it also retains `3–9%` `capN` on normal turns.
   - `SmolLM3-3B` (0% wins across 500 clean games) and `DeepSeek-R1-Distill-Llama-8B` (0% wins, aborted at 109 games due to conversational prose) show that small/distilled RLMs struggle with strict multi-turn command adherence; present them in a brief *"Small & Distilled Model Failure Modes"* subsection rather than inflating the main comparison table.
7. **Qualitative coding judge (`why_lr4.ipynb`):**  
   The 180-item reasoning classification used Claude as judge (high self-consistency κ = 0.70–1.00 on 30 double-coded items), but has not yet had a human spot-check (`labels/memory_sample.jsonl`). Either do a quick 30-item human check or explicitly note LLM-as-a-judge in Limitations.

---

### C. Recommended Minimal Pre-Submission Checklist (Optional Polish)

If you want to make the paper completely airtight with minimal extra GPU time before freezing the manuscript:
1. **Regenerate Fig. 5 & Fig. 6** from Gregorio's draft with corrected ephemeral/non-ephemeral labels (`Experiment5_CorrectedGraphs.ipynb` already has Fig. 6 corrected; apply the same label fix to Exp 3 / Fig. 5).
2. *(Optional, ~1–2 h on 4090)* Run **`Qwen3-8B` `grand25` + `grand50` on `CoT+strictnothink`** (100 games) so the random-gate ceiling and `lr4` vs `grand25` comparison on `8B` are 100% free of the `20%` `capN` drift.
3. *(Optional, ~30 min)* Run **`Qwen3-4B` `0` + `e1` on vLLM `CoT+nonempty`** (100 games) if you want all `Qwen3-1.7B / 4B / 8B / 14B` rows in the main paper table to come from one single uniform vLLM pipeline.
4. *(Optional, ~20 min manual)* Human-check 30 items of `labels/memory_sample.jsonl` to validate the `why_lr4.ipynb` rubric with human–LLM Cohen's κ.
