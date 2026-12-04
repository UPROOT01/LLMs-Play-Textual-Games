"""Shared prompt builder, training targets, offline metrics, and live inference Gate for Gate-LoRA.

Keeping prompt formatting and YES/NO scoring in one module guarantees zero train/inference skew
between PyTorch QLoRA training (`train_gate_lora.py`) and vLLM LoRA inference (`engine.py` + `gate.py`).
"""
import json
import math
import os
import re
from collections import defaultdict

import numpy as np

from gate import Gate, STUCK_MAX_DISTINCT

DEFAULT_YES_TOKEN = "YES"
DEFAULT_NO_TOKEN = "NO"
DEFAULT_MAX_PROMPT_CHARS = 14000
DEFAULT_PROMPT_VERSION = "v1"
GATE_META_FILENAME = "gate_lora_meta.json"

# Generic goal/instruction patterns (e.g. TextWorld cookbook recipe) pinned during long-context compression
# so late-game turns (>14k chars) never lose the recipe/objective from the gate's view.
PINNED_OBJECTIVE_RE = re.compile(r"Recipe #|Cooking: A Modern Approach|Ingredients:\s*\n|Directions:\s*\n", re.I)

GATE_SUFFIX_TEMPLATE = (
    "\n\n[THINKING GATE]\n"
    "Turn: {turn} | Turns since last think: {since} | Kept reasoning in context: {has_kept}\n"
    "Decide whether generating a full step-by-step reasoning trace before acting now will meaningfully "
    "improve your next moves, or if you should act directly without thinking.\n"
    "Answer with a single word: YES or NO."
)

# Round 2 (v2) suffix: eliminates Round 1's two OOD shortcuts ("never" / "Kept reasoning: no" and unbounded
# large `since` integers) by bucketing effective turns-since-think into 0-2 / 3-5 / 6+ and adding a generic
# 4-turn command-repetition indicator.
GATE_SUFFIX_TEMPLATE_V2 = (
    "\n\n[THINKING GATE]\n"
    "Turn: {turn} | Turns since last think: {since_bucket} | Repeating recent commands: {repeating}\n"
    "Decide whether generating a full step-by-step reasoning trace before acting now will meaningfully "
    "improve your next moves, or if you should act directly without thinking.\n"
    "Answer with a single word: YES or NO."
)

# Round 2.5 no-header ablation (`v2_noheader`): identical [THINKING GATE] YES/NO question as v2,
# omitting the explicit `Turn | Turns since last think | Repeating recent commands` status header
# to test whether Gate-LoRA relies on that metadata or reads state directly from the conversation history.
GATE_SUFFIX_TEMPLATE_V2_NOHEADER = (
    "\n\n[THINKING GATE]\n"
    "Decide whether generating a full step-by-step reasoning trace before acting now will meaningfully "
    "improve your next moves, or if you should act directly without thinking.\n"
    "Answer with a single word: YES or NO."
)


def since_think_bucket(turn, since_last_think):
    """Maps (turn, since_last_think) to a bounded bucket ('0-2', '3-5', '6+').
    When the agent has not thought yet (`since_last_think is None`), uses `turn` itself so late turns without
    any thinking fall into '6+' rather than an OOD 'never' token."""
    eff = int(turn) if since_last_think is None else int(since_last_think)
    if eff <= 2:
        return "0-2"
    if eff <= 5:
        return "3-5"
    return "6+"


def is_repeating_commands(commands, window=4):
    """True when the last `window` normalized commands contain at most STUCK_MAX_DISTINCT distinct commands.
    Matches counterfactual._is_stuck() and gate.StuckTrigger identically."""
    if not commands or len(commands) < window:
        return False
    tail = [" ".join(str(c).lower().split()) for c in commands[-window:]]
    return len(set(tail)) <= STUCK_MAX_DISTINCT


def load_gate_meta(adapter_dir):
    """Loads `gate_lora_meta.json` from a LoRA adapter directory (empty dict if absent, e.g. Round 1)."""
    if not adapter_dir:
        return {}
    meta_path = os.path.join(adapter_dir, GATE_META_FILENAME)
    if not os.path.isfile(meta_path):
        return {}
    with open(meta_path) as f:
        return json.load(f)


def save_gate_meta(adapter_dir, *, prompt_version=DEFAULT_PROMPT_VERSION,
                   max_prompt_chars=DEFAULT_MAX_PROMPT_CHARS,
                   yes_token=DEFAULT_YES_TOKEN, no_token=DEFAULT_NO_TOKEN):
    """Writes `gate_lora_meta.json` inside a saved adapter directory so inference matches training automatically."""
    os.makedirs(adapter_dir, exist_ok=True)
    meta = dict(
        prompt_version=str(prompt_version),
        max_prompt_chars=int(max_prompt_chars) if max_prompt_chars is not None else None,
        yes_token=str(yes_token),
        no_token=str(no_token),
    )
    with open(os.path.join(adapter_dir, GATE_META_FILENAME), "w") as f:
        json.dump(meta, f, indent=2)
    return meta


def resolve_yes_no_ids(tokenizer, yes_token=DEFAULT_YES_TOKEN, no_token=DEFAULT_NO_TOKEN):
    """Returns single-token (yes_id, no_id) for the given tokenizer, raising if either is multi-token."""
    yes_ids = tokenizer.encode(yes_token, add_special_tokens=False)
    no_ids = tokenizer.encode(no_token, add_special_tokens=False)
    if len(yes_ids) != 1 or len(no_ids) != 1:
        raise ValueError(
            f"Gate tokens must each be a single token, got {yes_token!r}->{yes_ids}, {no_token!r}->{no_ids}"
        )
    return int(yes_ids[0]), int(no_ids[0])


def compress_pieces(pieces, obs_chars, last_reasoning_idx=None, max_prompt_chars=DEFAULT_MAX_PROMPT_CHARS):
    """Selects a bounded-length ordered subset of `pieces` (always keeping `pieces[0]`, the newest complete
    pieces that fit in `max_prompt_chars`, and — only when truncation occurs — pinning the latest recipe/objective
    piece and `last_reasoning_idx` if they would otherwise be dropped)."""
    if not pieces:
        return ""
    total = sum(len(p) for p in pieces) + obs_chars
    if max_prompt_chars is None or total <= max_prompt_chars:
        return "".join(pieces)

    kept = {0}
    used = len(pieces[0]) + obs_chars

    # Pin the latest objective/recipe piece and kept-reasoning piece if present
    pinned = []
    if last_reasoning_idx is not None and 0 < last_reasoning_idx < len(pieces) and pieces[last_reasoning_idx]:
        pinned.append(last_reasoning_idx)
    for i in range(len(pieces) - 1, 0, -1):
        if pieces[i] and PINNED_OBJECTIVE_RE.search(pieces[i]):
            if i not in pinned:
                pinned.append(i)
            break

    for idx in pinned:
        piece_len = len(pieces[idx])
        if used + piece_len <= max_prompt_chars:
            kept.add(idx)
            used += piece_len

    # Fill remaining budget with newest complete pieces from the tail
    for i in range(len(pieces) - 1, 0, -1):
        if i in kept or not pieces[i]:
            continue
        piece_len = len(pieces[i])
        if used + piece_len <= max_prompt_chars:
            kept.add(i)
            used += piece_len
        elif len(kept) > 1 + len(pinned):
            # Keep contiguous tail once we hit the budget
            break

    ordered = sorted(kept)
    parts = []
    prev = None
    for idx in ordered:
        if prev is not None and idx > prev + 1:
            parts.append("\n[... earlier turns omitted ...]\n")
        parts.append(pieces[idx])
        prev = idx
    return "".join(parts)


def build_gate_prompt(
    pieces,
    obs,
    profile,
    *,
    turn,
    since_last_think,
    has_kept_reasoning,
    last_reasoning_idx=None,
    max_prompt_chars=DEFAULT_MAX_PROMPT_CHARS,
    nothink_prefill=None,
    prompt_version=DEFAULT_PROMPT_VERSION,
    stuck=False,
):
    """Builds the exact single-token YES/NO gate prompt used identically during training and live inference.

    prompt_version:
      - "v1": Round 1 status line (`Turn | Turns since last think | Kept reasoning in context`)
      - "v2": Round 2/2.5 DAgger status line (`Turn | Turns since last think: 0-2/3-5/6+ | Repeating recent commands: yes/no`)
      - "v2_noheader": Round 2.5 ablation without the status header line (raw conversation history + gate question only)
    """
    if prompt_version == "v1":
        since_str = "never" if since_last_think is None else str(int(since_last_think))
        has_kept_str = "yes" if has_kept_reasoning else "no"
        suffix = GATE_SUFFIX_TEMPLATE.format(turn=int(turn), since=since_str, has_kept=has_kept_str)
    elif prompt_version == "v2":
        suffix = GATE_SUFFIX_TEMPLATE_V2.format(
            turn=int(turn),
            since_bucket=since_think_bucket(turn, since_last_think),
            repeating="yes" if stuck else "no",
        )
    elif prompt_version == "v2_noheader":
        suffix = GATE_SUFFIX_TEMPLATE_V2_NOHEADER
    else:
        raise ValueError(
            f"unknown gate prompt_version {prompt_version!r}: expected 'v1', 'v2', or 'v2_noheader'"
        )
    if nothink_prefill is None:
        nothink_prefill = profile.nothink_prefill or "<think>\n\n</think>\n\n"
    query_piece = profile.user(obs + suffix, think=False) + profile.assistant_start + nothink_prefill
    history = compress_pieces(
        pieces,
        obs_chars=len(query_piece),
        last_reasoning_idx=last_reasoning_idx,
        max_prompt_chars=max_prompt_chars,
    )
    return history + query_piece


def build_gate_prompt_from_record(
    record,
    profile,
    max_prompt_chars=DEFAULT_MAX_PROMPT_CHARS,
    prompt_version=DEFAULT_PROMPT_VERSION,
):
    """Convenience wrapper building the exact gate prompt from a Round 0 / Round 2 JSONL state record."""
    nothink_prefill = profile.nothink_prefill or "<think>\n\n</think>\n\n"
    if "stuck" in record:
        stuck = bool(record["stuck"])
    else:
        stuck = is_repeating_commands(record.get("history_commands") or [])
    return build_gate_prompt(
        pieces=record["pieces"],
        obs=record["obs"],
        profile=profile,
        turn=record["turn"],
        since_last_think=record["since_last_think"],
        has_kept_reasoning=bool(record["has_kept_reasoning"]),
        last_reasoning_idx=record.get("last_reasoning"),
        max_prompt_chars=max_prompt_chars,
        nothink_prefill=nothink_prefill,
        prompt_version=prompt_version,
        stuck=stuck,
    )


def compute_training_targets(
    records,
    *,
    win_bonus=0.10,
    death_penalty=0.20,
    token_penalty=0.015,
    clip_weight=0.25,
    tie_weight=0.01,
    eval_win_bonus=0.25,
    eval_death_penalty=0.50,
):
    """Computes clipped advantage-weighted binary targets for Gate-LoRA training alongside canonical eval ΔQ.

    For each state:
      - `delta_q_mild`: mean_think(dNorm + win_bonus*won - death_penalty*lost) - mean_skip(...)
      - `utility`: delta_q_mild - token_penalty * (mean_think_tokens / 1000)
      - `label`: 1.0 if utility > 0 else 0.0
      - `weight`: max(tie_weight, min(abs(utility), clip_weight))
      - `delta_q_eval`: canonical Round 0 ΔQ (default +0.25*won - 0.50*lost) for apples-to-apples reporting
    """
    out = []
    for r in records:
        think_b = r["think"]
        skip_b = r["skip"]

        def _reward(branches, wb, dp):
            return [b["delta_norm_score"] + wb * float(b["won"]) - dp * float(b["lost"]) for b in branches]

        rt_mild = _reward(think_b, win_bonus, death_penalty)
        rs_mild = _reward(skip_b, win_bonus, death_penalty)
        dq_mild = float(np.mean(rt_mild) - np.mean(rs_mild))

        rt_eval = _reward(think_b, eval_win_bonus, eval_death_penalty)
        rs_eval = _reward(skip_b, eval_win_bonus, eval_death_penalty)
        dq_eval = float(np.mean(rt_eval) - np.mean(rs_eval))

        dnorm = float(np.mean([b["delta_norm_score"] for b in think_b]) - np.mean([b["delta_norm_score"] for b in skip_b]))
        mean_tok = float(np.mean([b["tokens_think"] for b in think_b]))
        utility = dq_mild - token_penalty * (mean_tok / 1000.0)
        label = 1.0 if utility > 0.0 else 0.0
        weight = max(float(tie_weight), min(abs(utility), float(clip_weight)))

        out.append(
            dict(
                state_id=r["state_id"],
                level=int(r["level"]),
                seed=int(r["seed"]),
                game_key=f"level{r['level']}-seed{r['seed']}",
                delta_q_mild=dq_mild,
                delta_q_eval=dq_eval,
                delta_norm=dnorm,
                mean_think_tokens=mean_tok,
                utility=utility,
                label=label,
                weight=weight,
                last_rejected=bool(r.get("last_rejected", False)),
                just_read_cookbook=bool(r.get("just_read_cookbook", False)),
                saw_cookbook=bool(r.get("saw_cookbook", False)),
            )
        )
    return out


def split_by_game(records, val_seeds=(9, 10)):
    """Splits records into (train_indices, val_indices) strictly grouped by (level, seed) so no game
    appears in both splits. If `val_seeds` is empty or matches nothing, falls back to the last 20% of seeds."""
    val_seed_set = set(int(s) for s in (val_seeds or ()))
    all_seeds = sorted(set(int(r["seed"]) for r in records))
    if not (val_seed_set & set(all_seeds)):
        n_val = max(1, len(all_seeds) // 5)
        val_seed_set = set(all_seeds[-n_val:])
    train_idx = [i for i, r in enumerate(records) if int(r["seed"]) not in val_seed_set]
    val_idx = [i for i, r in enumerate(records) if int(r["seed"]) in val_seed_set]
    return train_idx, val_idx


def _binary_auroc(y_true, scores, weights=None):
    """Exact (weighted) AUROC via pairwise ranking, without requiring scikit-learn."""
    y = np.asarray(y_true, dtype=float)
    s = np.asarray(scores, dtype=float)
    w = np.ones_like(y) if weights is None else np.asarray(weights, dtype=float)
    pos = y > 0.5
    neg = ~pos
    if not pos.any() or not neg.any():
        return float("nan")
    s_pos, w_pos = s[pos], w[pos]
    s_neg, w_neg = s[neg], w[neg]
    diff = s_pos[:, None] - s_neg[None, :]
    pair_w = w_pos[:, None] * w_neg[None, :]
    correct = np.where(diff > 0, 1.0, np.where(diff == 0, 0.5, 0.0))
    return float((correct * pair_w).sum() / pair_w.sum())


def _spearman(x, y):
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    if len(x) < 2 or np.std(x) < 1e-12 or np.std(y) < 1e-12:
        return 0.0
    rx = np.argsort(np.argsort(x)).astype(float)
    ry = np.argsort(np.argsort(y)).astype(float)
    return float(np.corrcoef(rx, ry)[0, 1])


def _sigmoid(x):
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def evaluate_gate_scores(margins, targets, budgets=(0.15, 0.25, 0.35, 0.50)):
    """Evaluates continuous gate logit margins (`logit(YES) - logit(NO)`) against counterfactual targets.

    Returns AUROC (unweighted & advantage-weighted), weighted BCE, Pearson/Spearman r with ΔQ and dNorm,
    budget-curve expected ΔQ gain vs. Random and Always-Think, and gfail comparison on the exact same slice.
    """
    m = np.asarray(margins, dtype=float)
    probs = np.array([_sigmoid(float(v)) for v in m], dtype=float)
    y = np.array([t["label"] for t in targets], dtype=float)
    w = np.array([t["weight"] for t in targets], dtype=float)
    dq = np.array([t["delta_q_eval"] for t in targets], dtype=float)
    dq_mild = np.array([t["delta_q_mild"] for t in targets], dtype=float)
    dnorm = np.array([t["delta_norm"] for t in targets], dtype=float)
    toks = np.array([t["mean_think_tokens"] for t in targets], dtype=float)
    util = np.array([t["utility"] for t in targets], dtype=float)
    n = len(targets)

    # Numerically stable weighted BCE
    bce_per = np.logaddexp(0.0, m) - y * m
    weighted_bce = float(np.sum(w * bce_per) / np.sum(w))
    auroc = _binary_auroc(y, m)
    w_auroc = _binary_auroc(y, m, weights=w)

    r_dq = float(np.corrcoef(m, dq)[0, 1]) if n > 1 and np.std(m) > 1e-12 and np.std(dq) > 1e-12 else 0.0
    r_dnorm = float(np.corrcoef(m, dnorm)[0, 1]) if n > 1 and np.std(m) > 1e-12 and np.std(dnorm) > 1e-12 else 0.0
    rho_dq = _spearman(m, dq)
    rho_util = _spearman(m, util)

    always_think_dq = float(dq.mean()) if n else 0.0
    always_think_tok = float(toks.mean()) if n else 0.0

    # Budget curve: select top-b% states by predicted margin
    order = np.argsort(m)
    budget_curve = {}
    for b in budgets:
        k = max(1, min(n, int(round(b * n))))
        sel = order[-k:]
        gain = float(dq[sel].sum() / n)
        gain_mild = float(dq_mild[sel].sum() / n)
        rand = float((k / n) * always_think_dq)
        sel_tok = float(toks[sel].mean())
        tok_per_turn = float(toks[sel].sum() / n)
        budget_curve[f"{int(round(b * 100))}%"] = dict(
            k=int(k),
            fire_rate=round(k / n, 4),
            gain_dq=round(gain, 5),
            gain_mild=round(gain_mild, 5),
            random_dq=round(rand, 5),
            lift_dq=round(gain - rand, 5),
            sel_dq=round(float(dq[sel].mean()), 5),
            sel_tok=round(sel_tok, 1),
            tok_per_turn=round(tok_per_turn, 1),
            min_prob=round(float(probs[sel[0]]), 4),
        )

    # Heuristic baseline on exact same split: gfail
    rej = np.array([t["last_rejected"] for t in targets], dtype=bool)
    gfail_gain = float(dq[rej].sum() / n) if rej.any() else 0.0
    gfail_fire = float(rej.mean()) if n else 0.0

    # In-sample ceiling on this split (for context)
    oracle_order = np.argsort(dq)
    k30 = max(1, min(n, int(round(0.30 * n))))
    oracle_30 = float(dq[oracle_order[-k30:]].sum() / n)

    # Fire rate at p >= 0.50 (margin >= 0)
    pred_pos = probs >= 0.50
    gain_at_50 = float(dq[pred_pos].sum() / n) if pred_pos.any() else 0.0
    fire_at_50 = float(pred_pos.mean()) if n else 0.0

    return dict(
        n=int(n),
        weighted_bce=round(weighted_bce, 5),
        auroc=round(auroc, 4) if not math.isnan(auroc) else None,
        weighted_auroc=round(w_auroc, 4) if not math.isnan(w_auroc) else None,
        pearson_dq=round(r_dq, 4),
        pearson_dnorm=round(r_dnorm, 4),
        spearman_dq=round(rho_dq, 4),
        spearman_util=round(rho_util, 4),
        always_think_dq=round(always_think_dq, 5),
        always_think_tok=round(always_think_tok, 1),
        oracle_30_dq=round(oracle_30, 5),
        gfail_fire=round(gfail_fire, 4),
        gfail_gain_dq=round(gfail_gain, 5),
        fire_at_50=round(fire_at_50, 4),
        gain_at_50_dq=round(gain_at_50, 5),
        lift_at_50_dq=round(gain_at_50 - fire_at_50 * always_think_dq, 5),
        budget_curve=budget_curve,
    )


def calibrate_thresholds(margins, target_rates=(0.20, 0.30, 0.40, 0.50)):
    """Computes probability thresholds (and suggested `lglora<T>` mode names) that achieve the
    requested firing rates on a validation set of logit margins."""
    probs = np.array([_sigmoid(float(v)) for v in margins], dtype=float)
    out = {}
    for rate in target_rates:
        q = max(0.0, min(1.0, 1.0 - float(rate)))
        thr = float(np.quantile(probs, q))
        pct = int(max(1, min(99, round(thr * 100))))
        out[f"fire_{int(round(rate * 100))}%"] = dict(
            prob_threshold=round(thr, 4),
            mode_pct=pct,
            suggested_mode=f"lglora{pct}",
            actual_val_fire=round(float((probs >= pct / 100.0).mean()), 4),
        )
    return out


def prob_from_top_logprobs(top_logprobs, yes_id, no_id):
    """Computes (prob_yes, margin, source) from a dict {token_id: logprob_or_Logprob_obj}.

    Handles three cases cleanly:
      1. Both `yes_id` and `no_id` in top_logprobs -> exact logit margin `lp[yes] - lp[no]`.
      2. Only one present -> uses `min(top_logprobs) - 1.0` as a conservative upper bound for the missing one.
      3. Neither present -> returns `(None, None, 'missing')` so caller can fall back to text parsing.
    """
    if not top_logprobs:
        return None, None, "missing"
    lps = {}
    for tid, val in top_logprobs.items():
        lps[int(tid)] = float(getattr(val, "logprob", val))
    min_lp = min(lps.values()) - 1.0
    has_yes = yes_id in lps
    has_no = no_id in lps
    if has_yes and has_no:
        margin = lps[yes_id] - lps[no_id]
        return _sigmoid(margin), margin, "exact"
    if has_yes:
        margin = lps[yes_id] - min_lp
        return _sigmoid(margin), margin, "yes_only"
    if has_no:
        margin = min_lp - lps[no_id]
        return _sigmoid(margin), margin, "no_only"
    return None, None, "missing"


class LoraGate(Gate):
    """Learned Gate-LoRA policy (`glora<T>` / `lglora<T>`).

    On every turn, runs a 1-token forward pass through the Gate-LoRA adapter on top of the frozen base LLM,
    computes `prob_yes = sigmoid(log P(YES) - log P(NO))`, and triggers thinking iff `prob_yes >= threshold`.
    Threshold `<T>` is an integer percentage 0..100 (default 50 -> `prob_yes >= 0.50`).
    """
    name = "lora"

    def __init__(self, threshold_percent=50, max_prompt_chars=DEFAULT_MAX_PROMPT_CHARS,
                 use_lora=True, prompt_version=None):
        super().__init__()
        self.threshold_percent = int(threshold_percent)
        self.threshold = self.threshold_percent / 100.0
        self.max_prompt_chars = max_prompt_chars
        self.use_lora = bool(use_lora)
        self.prompt_version = prompt_version  # None -> auto from generate.lora_meta (defaults to "v1")
        self._yes_no_ids = None
        self.reset()

    def reset(self):
        self.turn = 0
        self.last_think_turn = None
        self.recent_commands = []

    def _ids(self, tokenizer, yes_token=DEFAULT_YES_TOKEN, no_token=DEFAULT_NO_TOKEN):
        if self._yes_no_ids is None:
            self._yes_no_ids = resolve_yes_no_ids(tokenizer, yes_token=yes_token, no_token=no_token)
        return self._yes_no_ids

    def decide(self, agent, obs):
        meta = getattr(agent.generate, "lora_meta", None) or {}
        prompt_version = self.prompt_version or meta.get("prompt_version", DEFAULT_PROMPT_VERSION)
        max_prompt_chars = meta.get("max_prompt_chars", self.max_prompt_chars)
        yes_token = meta.get("yes_token", DEFAULT_YES_TOKEN)
        no_token = meta.get("no_token", DEFAULT_NO_TOKEN)

        since = (self.turn - self.last_think_turn) if self.last_think_turn is not None else None
        has_kept = agent.last_reasoning is not None and bool(agent.pieces[agent.last_reasoning])
        stuck = is_repeating_commands(self.recent_commands, window=4)
        prompt = build_gate_prompt(
            pieces=agent.pieces,
            obs=obs,
            profile=agent.profile,
            turn=self.turn,
            since_last_think=since,
            has_kept_reasoning=has_kept,
            last_reasoning_idx=agent.last_reasoning,
            max_prompt_chars=max_prompt_chars,
            nothink_prefill=agent._nothink_prefill() or "<think>\n\n</think>\n\n",
            prompt_version=prompt_version,
            stuck=stuck,
        )
        yes_id, no_id = self._ids(agent.tokenizer, yes_token=yes_token, no_token=no_token)
        prompt_ids = agent.tokenizer.encode(prompt, add_special_tokens=False)

        score_fn = getattr(agent.generate, "score_tokens", None)
        if callable(score_fn):
            prob_yes, margin, output_ids, source = score_fn(
                prompt_ids, yes_id, no_id, use_lora=self.use_lora
            )
            agent.turns.append(
                dict(think=False, kind="gate", generated=len(output_ids), prompt=len(prompt_ids), capped=False)
            )
            if prob_yes is None:
                answer = agent._clean(agent._decode(output_ids))
                word = re.search(r"\b(yes|no)\b", answer, re.I)
                think = bool(word and word.group(1).lower() == "yes")
                prob_yes = 1.0 if think else 0.0
                margin = 0.0
                source = "text_fallback"
            else:
                think = bool(prob_yes >= self.threshold)
        else:
            # Offline fallback (e.g. simple fake generate() in tests without score_tokens)
            output_ids, _ = agent._generate(think=False, prompt=prompt, kind="gate", max_tokens=4)
            answer = agent._clean(agent._decode(output_ids[agent._answer_start(output_ids):]))
            word = re.search(r"\b(yes|no)\b", answer, re.I)
            think = bool(word and word.group(1).lower() == "yes")
            prob_yes = 1.0 if think else 0.0
            margin = 0.0
            source = "generate_fallback"

        if think:
            self.last_think_turn = self.turn

        return dict(
            think=think,
            fast=None,
            prob_yes=round(float(prob_yes), 4),
            margin=round(float(margin), 4),
            threshold=self.threshold,
            source=source,
            prompt_version=prompt_version,
            gate_tokens=len(output_ids),
            reason=f"lora({prompt_version}) p={prob_yes:.3f} {'>=' if think else '<'} {self.threshold:.2f} ({source})",
        )

    def after(self, agent, command):
        self.recent_commands = (self.recent_commands + [" ".join(str(command).lower().split())])[-4:]
        self.turn += 1
        return None
