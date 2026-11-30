# Round 0 — Counterfactual Gating Diagnostic Summary

**Model:** `Qwen/Qwen3-8B-FP8` · **Prompt:** `CoT+strictnothink` · **Base policy:** `lgrand25` (`keep=previous`)  
**Dataset:** 40 unseen training games (`cooking` levels `2, 4, 6, 8`, seeds `1–10`) → **399 distinct states**, $K=3$ rollouts per arm, horizon $H=5$ steps (~2,400 mini-rollouts).  
**Held-out evaluation split (untouched):** `cooking` levels `1, 3, 5, 7, 9`, seeds `1–10` (and `11–30`).

---

## 1. The Big Picture (Thesis Motivation)

In the textual-game benchmark, the agent decides on every turn whether to:
- **THINK:** generate a chain-of-thought reasoning trace before outputting a command, or
- **SKIP:** output a command directly without thinking.

Earlier benchmark experiments showed that:
- Always skipping (`0`) is cheap but scores poorly.
- Always thinking (`e1` / `1`) is very expensive and often fails to beat periodic thinking (`lr4`) in win rate.
- Rule-based gates like `gfail` ("think after a rejected command") help, but are rigid and miss non-error planning moments.

**Goal of the LoRA extension:** Keep the player LLM (`Qwen/Qwen3-8B`) **completely frozen** and train a lightweight **Gate-LoRA adapter** on top of it. Before each turn, the Gate-LoRA reads the current game context and makes a single fast binary decision (1 forward pass / 1 token): *"Is thinking worth it right now?"*

---

## 2. What Round 0 Did ("Parallel Universe" Counterfactuals)

Before training a LoRA, we needed (a) **ground-truth state-level labels** ("did thinking actually help in state $s$?") and (b) proof that a genuine, learnable signal exists.

Using [`counterfactual.py`](../counterfactual.py) and [`round0_cooking_8b.yaml`](round0_cooking_8b.yaml):
1. **Phase 1 (Base Trajectories):** Played 40 unseen training games under `lgrand25` (`keep=previous`) and saved exact pre-turn agent snapshots (`pieces`, `last_reasoning`, `counter`, `history_commands`, and observable features).
2. **Phase 2 (Counterfactual Branching):** Sampled up to 10 deduplicated states per game (**399 states total**). For each state $s$, we rewound deterministic TextWorld to that exact turn and forked it into two arms:
   - **THINK arm:** force THINK on step 0 (updating the kept reasoning via `keep=previous`), then play steps `1..4` without thinking (`rollout_mode="0"`).
   - **SKIP arm:** force SKIP on step 0, then play steps `1..4` without thinking.
   - Repeated each arm **$K=3$ independent times** to average out sampling stochasticity.
3. **Counterfactual Advantage:**
   $$\Delta Q(s) = \overline{R}_{\text{THINK}}(s) - \overline{R}_{\text{SKIP}}(s), \qquad R = \Delta(\text{norm\_score}) + 0.25 \cdot \mathbb{1}[\text{won}] - 0.50 \cdot \mathbb{1}[\text{lost}]$$
   - $\Delta Q(s) > 0$: thinking improved the next 5 turns.
   - $\Delta Q(s) = 0$: thinking made no difference (pure token waste).
   - $\Delta Q(s) < 0$: thinking actively hurt performance (overthinking / second-guessing).

---

## 3. Five Key Findings

### Finding 1 — Thinking helps overall, *but* 52% of turns are ties and 19% are harmed
| Metric (399 states, $H=5$) | THINK | SKIP | Advantage |
|---|---:|---:|---:|
| Normalized score progress | `+0.0716` | `+0.0525` | **`+0.0192`** (`+36%`, `+0.163` raw pts) |
| 5-step win rate | `3.4%` | `1.8%` | **`+1.6 pp`** (~1.9× win rate) |
| 5-step death (lost) rate | `6.5%` | `6.7%` | `+0.2 pp` avoided |
| 1st-command rejected rate | `33.8%` | `44.3%` | **`−10.5 pp`** |
| Mean thinking cost | `681 tok/turn` | `0` | `+675` extra tok/branch (`2.9%` capped, `1.2%` empty) |

- **Overall $\Delta Q$:** mean **`+0.0240`** (95% bootstrap CI `[+0.0079, +0.0403]`, Wilcoxon **$p = 0.0217$**).
- **Direction split:** `29.1%` positive · `51.9%` tie · **`19.0%` negative**.

### Finding 2 — The signal is real and reproducible, not rollout noise
Across the $K=3$ independent stochastic rollouts per state:
- **Pairwise rollout correlation:** $r = +0.515$
- **Leave-one-out correlation:** **$r = +0.594$** (**$r = +0.654$** on pure `delta_norm_score`, and **$r = +0.632$** under mild terminal weights `+0.10*won - 0.20*lost`).

This proves $\Delta Q(s)$ is a real, state-dependent property rather than sampling luck.

### Finding 3 — Selective thinking can *beat* Always-Think using ~70% fewer thinking turns
Evaluating out-of-fold across the $K=3$ rollouts (filtering out winner's curse):

| Thinking Budget | Random Gating | **CV-Oracle (out-of-fold)** | Selected $\Delta Q$ | Skipped $\Delta Q$ |
|---:|---:|---:|---:|---:|
| 10% | `+0.0024` | **`+0.0309`** | `+0.3086` | `−0.0078` |
| 20% | `+0.0048` | **`+0.0379`** | `+0.1890` | `−0.0174` |
| 25% | `+0.0060` | **`+0.0400`** | `+0.1594` | `−0.0214` |
| **30%** | `+0.0072` | **`+0.0413`** | `+0.1374` | `−0.0248` |
| 50% | `+0.0120` | **`+0.0407`** | `+0.0812` | `−0.0336` |
| 100% (Always-Think) | `+0.0240` | `+0.0240` | `+0.0240` | `0.0000` |

**Core thesis justification:** Always-Think (`+0.0240`) is dragged down by the 19% harmful turns. Thinking selectively on the right **30%** of turns reaches **`+0.0413`** (**1.72× Always-Think** and **5.7× Random**) while cutting thinking turns by ~70%.

### Finding 4 — Thinking without information is both harmful *and* 2× more expensive
| State Regime | $n$ | Mean $\Delta Q$ | Pos% | Mean Think Tokens | $\Delta Q$ / 1k tok |
|---|---:|---:|---:|---:|---:|
| `just_read_cookbook = True` | 42 | **`+0.0464`** | `45.2%` | 674 | `+0.0689` |
| `since_last_think = 3` | 59 | **`+0.0436`** | `28.8%` | 664 | `+0.0657` |
| `since_last_think >= 4` | 98 | **`+0.0403`** | `39.8%` | 552 | `+0.0730` |
| `saw_cookbook = True` | 314 | **`+0.0332`** | `34.7%` | 564 | `+0.0589` |
| `last_rejected = True` | 155 | **`+0.0315`** | `28.4%` | 607 | `+0.0519` |
| `in_kitchen = True` | 333 | **`+0.0285`** | `33.6%` | 545 | `+0.0522` |
| `since_last_think = 1` | 104 | `+0.0114` | `24.0%` | 840 | `+0.0136` |
| `in_kitchen = False` | 66 | `+0.0013` | `6.1%` | **1,370** | `+0.0009` |
| `saw_cookbook = False` | 85 | **`−0.0101`** | `8.2%` | **1,115** | `−0.0091` |
| `turn == 0` (start) | 24 | **`−0.0478`** | `4.2%` | 386 | `−0.1238` |

When the agent does not yet have the cookbook recipe (or is wandering outside the kitchen), thinking generates **2× as many tokens** (1,115–1,370 vs. 545–564) and produces **zero or negative** gain.

### Finding 5 — Simple heuristics & surface metadata cannot close the gap (why Gate-LoRA is needed)
| Policy / Baseline | Fire% | Expected $\Delta Q$ Gain | Lift over Random |
|---|---:|---:|---:|
| `just_read_cookbook` | `10.5%` | `+0.0049` | `+0.0024` |
| `gfail` (`last_rejected`) | `38.8%` | `+0.0122` | `+0.0029` |
| `fail \| stuck \| cookbook` | `47.6%` | `+0.0167` | `+0.0053` |
| `saw_cb & (rej \| cb \| slt>=3)` | `60.9%` | `+0.0225` | `+0.0079` |
| 6-feature linear model (8-fold out-of-game CV, @25%) | `25.0%` | `+0.0058` | `−0.0002` |
| **CV-Oracle @ 25% / 30%** | `25% / 30%` | **`+0.0400` / `+0.0413`** | **`+0.0340` / `+0.0341`** |

**Why metadata fails:** Two states can have *identical* surface flags (`last_rejected=False`, `saw_cookbook=True`, `in_kitchen=True`, just scored a point), yet have opposite counterfactual outcomes:
- `level4-seed4-t9` (`dQ = +0.700`): SKIP blindly runs `chop yellow potato with knife` and **dies**; THINK checks the recipe in context and runs `dice yellow potato`, saving the game.
- `level6-seed6-t29` (`dQ = −0.500`): SKIP already has the exact right next step (`dice yellow potato with knife`) in its kept reasoning; THINK overthinks, runs `take yellow potato`, and **dies**.

Separating these requires reading the **actual semantic prompt** (recipe, inventory, recent observations, and kept reasoning) — which is exactly what a Gate-LoRA on `Qwen3-8B` can do.

---

## 4. Direct Design Decisions for Round 1 (Gate-LoRA)

Round 0 directly informs four concrete choices for Round 1 (`train_gate_lora.py`, `gate_lora.py`, `round1_gate_lora_8b.yaml`):

1. **Mild terminal weights + token-cost penalty + clipped advantage-weighted BCE:**
   - Because leave-one-out reliability increases when terminal death swings are moderated (`r = +0.632` with `+0.10*won - 0.20*lost`, `r = +0.654` on `dNorm`) and 1–2 extreme `±0.5`/`+1.35` outliers dominate raw MSE, we define net utility:
     $$u_i = \Delta Q_i^{\text{mild}} - \lambda \cdot \frac{\overline{\text{think\_tok}}_i}{1000}, \qquad \lambda = 0.015$$
   - Binary target $y_i = \mathbb{1}[u_i > 0]$ (`28.6%` positive, `114/399` — matching the 25–30% CV-Oracle sweet spot!) with clipped sample weight $w_i = \max(0.01, \min(|u_i|, 0.25))$, giving an almost perfectly balanced `52.9% / 47.1%` positive/negative weight split.
2. **Single-token `YES` / `NO` logit-margin objective + continuous threshold sweep:**
   - In Qwen3's tokenizer, `"YES"` (`14004`) and `"NO"` (`8996`) are single tokens.
   - Training optimizes weighted `BCEWithLogits(logit[YES] - logit[NO], y)` plus a small `0.05 * CE` anchor so `YES`/`NO` stay the top-2 tokens in vLLM `logprobs`.
   - At inference, vLLM runs the LoRA adapter (`LoRARequest`) for **1 token** (`max_tokens=1, logprobs=20`) and computes $p = \sigma(\log P(\text{YES}) - \log P(\text{NO}))$, letting a single trained adapter sweep any thinking budget via mode `lglora<T>` (think iff $p \ge T/100$).
3. **Bounded, recipe-preserving gate prompt (`max_prompt_chars = 14000`):**
   - Full conversations reach up to 70k chars (~20k tokens), which would OOM QLoRA training on an L4 (24 GB), while naive tail truncation at 12k chars drops the cookbook recipe on 45% of late-game turns.
   - `build_gate_prompt()` keeps `pieces[0]` (system prompt), pins the recipe/objective piece and `last_reasoning` when truncating, and fills the rest with the newest complete turns — shared identically between training and live inference.
4. **Strict no-leakage validation before live evaluation:**
   - Game-grouped split of the 40 Round 0 games into **32 train games** (seeds `1–8`) and **8 val games** (seeds `9–10`), reporting Epoch 0 (zero-shot base model) vs. each training epoch on out-of-game AUROC, budget-curve gain, and calibrated thresholds, before ever touching held-out eval levels `1, 3, 5, 7, 9`.
