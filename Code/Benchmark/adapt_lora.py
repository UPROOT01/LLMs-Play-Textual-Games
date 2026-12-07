"""Round 3: Shared prompt builder, continuation targets, and log-odds helpers for Native `</think>`-LoRA.

Implements the AdaptThink (2505.13417v1) single-pass mechanism on top of our cured Round 0 + Round 2 +
Round 2.5 counterfactual dataset:
  - NO separate `[THINKING GATE]` prompt or extra 1-token gate call.
  - Every turn feeds the normal game context + `<|im_start|>user\n{obs}/think<|im_end|>\n<|im_start|>assistant\n<think>\n`.
  - On token 0 right after `<think>\n`, the unified model natively emits `</think>` (`151668`) to SKIP
    thinking (followed immediately by `\n\n<command><|im_end|>`), or starts a reasoning trace to THINK.
  - On tokens `1..C-1`, a forward KL-to-base anchor (`KL(p_base || p_lora)`, computed via
    `model.disable_adapter()` in the same training loop) keeps the unified adapter faithful to untouched
    Qwen3-8B after token 0 — zero game-specific command supervision, and no premature `</think>` leakage.
"""
import re

from gate_lora import (
    DEFAULT_MAX_PROMPT_CHARS,
    compress_pieces,
    is_repeating_commands,
    save_gate_meta,
    since_think_bucket,
)
from prompts import PROMPTS

DEFAULT_CLOSE_TOKEN = "</think>"
DEFAULT_THINK_OPEN = "<think>\n"
DEFAULT_SKIP_BRIDGE = "</think>\n\n"
DEFAULT_ADAPT_PROMPT_VERSION = "adapt_v1"
ADAPT_HEADER_VERSIONS = ("adapt_v2_header", "adapt_v2_ephemeral_header")
ADAPT_EPHEMERAL_VERSIONS = ("adapt_v2_ephemeral", "adapt_v2_ephemeral_header")
VALID_ADAPT_PROMPT_VERSIONS = (
    "adapt_v1",
    "adapt_v2_noheader",
    "adapt_v2_header",
    "adapt_v2_ephemeral",
    "adapt_v2_ephemeral_header",
)
ADAPT_V2_SYSTEM_PROMPT = "CoT_adapt"
ADAPT_STATUS_HEADER_TEMPLATE = (
    "\n\n[STATUS]\n"
    "Turn: {turn} | Turns since last think: {since_bucket} | Repeating recent commands: {repeating}"
)
_OPEN_TAG_RE = re.compile(r"^\s*<think>\s*\n?")


def resolve_close_think_id(tokenizer, close_token=DEFAULT_CLOSE_TOKEN):
    """Returns single-token ID for `</think>` (151668 in Qwen3), raising if multi-token."""
    tid = tokenizer.convert_tokens_to_ids(close_token)
    if tid is None or tid == tokenizer.unk_token_id:
        ids = tokenizer.encode(close_token, add_special_tokens=False)
        if len(ids) != 1:
            raise ValueError(f"close_token {close_token!r} must be a single token, got {ids}")
        tid = int(ids[0])
    return int(tid)


def think_open_prefix(profile):
    """Opening tag before the model's native `</think>` vs. reasoning decision."""
    return profile.think_prefill or DEFAULT_THINK_OPEN


def normalize_adapt_pieces(
    pieces,
    profile,
    system_prompt_name=ADAPT_V2_SYSTEM_PROMPT,
    *,
    strip_reasoning=False,
    last_reasoning_idx=None,
):
    """Normalizes historical `pieces` from R0/R2/R2.5 trajectories to match live Round 3.1/3.2 `ladapt`/`eadapt` exactly:
      - Replaces `pieces[0]` with `profile.system(PROMPTS[system_prompt_name]['system'])` (concise anti-loop system prompt).
      - Strips injected per-turn `selfeval` prompts and `/think` / `/no_think` soft tags from past user turns so
        every historical user turn has the clean `profile.user(obs, think=None) + profile.assistant_start` format.
      - When `strip_reasoning=True` (Round 3.2 `eadapt`, ephemeral `er4`-style AdaptThink), removes all prior
        `<think>...</think>` reasoning pieces so history matches `keep="none"` with zero train/inference skew.
      - Preserves exact piece indices (so `last_reasoning_idx` remains valid when kept).
    """
    if not pieces:
        return []
    end = profile.end_of_turn or "<|im_end|>\n"
    user_prefix = profile.user("", think=None).split(end)[0]
    selfevals = tuple(p["selfeval"] for p in PROMPTS.values() if p.get("selfeval"))
    out = list(pieces)
    out[0] = profile.system(PROMPTS[system_prompt_name]["system"])
    for i in range(1, len(out)):
        piece = out[i]
        if not piece:
            continue
        if strip_reasoning and (i == last_reasoning_idx or piece.lstrip().startswith("<think>")):
            out[i] = ""
            continue
        if not piece.startswith(user_prefix):
            continue
        cleaned = piece
        for se in selfevals:
            if se in cleaned:
                cleaned = cleaned.replace(se, "")
        cleaned = cleaned.replace(f"/think{end}", end).replace(f"/no_think{end}", end)
        out[i] = cleaned
    return out


def build_adapt_prompt(
    pieces,
    obs,
    profile,
    *,
    last_reasoning_idx=None,
    max_prompt_chars=DEFAULT_MAX_PROMPT_CHARS,
    prompt_version=DEFAULT_ADAPT_PROMPT_VERSION,
    turn=0,
    since_last_think=None,
    stuck=False,
):
    """Builds the exact single-pass native `</think>` prompt used identically during training and `ladapt`/`eadapt` inference.

    prompt_version:
      - "adapt_v1": Round 3 baseline (no status header; uses `pieces` as-is).
      - "adapt_v2_noheader": Round 3.1a (`ladapt`, CoT_adapt system prompt + clean history; NO status header).
      - "adapt_v2_header": Round 3.1b (`ladapt`, CoT_adapt system prompt + clean history + 1-line `[STATUS]` header).
      - "adapt_v2_ephemeral": Round 3.2a (`eadapt`, `er4`-style — NO old `<think>` in history, NO status header).
      - "adapt_v2_ephemeral_header": Round 3.2b (`eadapt`, `er4`-style — NO old `<think>` in history + `[STATUS]` header).
    """
    if prompt_version not in VALID_ADAPT_PROMPT_VERSIONS:
        raise ValueError(
            f"unknown adapt prompt_version {prompt_version!r}: expected one of {VALID_ADAPT_PROMPT_VERSIONS}"
        )
    obs_query = obs
    if prompt_version in ADAPT_HEADER_VERSIONS:
        obs_query = obs + ADAPT_STATUS_HEADER_TEMPLATE.format(
            turn=int(turn),
            since_bucket=since_think_bucket(turn, since_last_think),
            repeating="yes" if stuck else "no",
        )
    query_piece = profile.user(obs_query, think=True) + profile.assistant_start + think_open_prefix(profile)
    history = compress_pieces(
        pieces,
        obs_chars=len(query_piece),
        last_reasoning_idx=None if prompt_version in ADAPT_EPHEMERAL_VERSIONS else last_reasoning_idx,
        max_prompt_chars=max_prompt_chars,
    )
    return history + query_piece


def build_adapt_prompt_from_record(
    record,
    profile,
    max_prompt_chars=DEFAULT_MAX_PROMPT_CHARS,
    prompt_version=DEFAULT_ADAPT_PROMPT_VERSION,
):
    """Builds the exact native `</think>` training prompt from a Round 0 / Round 2 / Round 2.5 JSONL record."""
    if prompt_version not in VALID_ADAPT_PROMPT_VERSIONS:
        raise ValueError(
            f"unknown adapt prompt_version {prompt_version!r}: expected one of {VALID_ADAPT_PROMPT_VERSIONS}"
        )
    pieces = record["pieces"]
    is_ephemeral = prompt_version in ADAPT_EPHEMERAL_VERSIONS
    if prompt_version != "adapt_v1":
        pieces = normalize_adapt_pieces(
            pieces,
            profile,
            strip_reasoning=is_ephemeral,
            last_reasoning_idx=record.get("last_reasoning"),
        )
    if "stuck" in record:
        stuck = bool(record["stuck"])
    else:
        stuck = is_repeating_commands(record.get("history_commands") or [])
    return build_adapt_prompt(
        pieces=pieces,
        obs=record["obs"],
        profile=profile,
        last_reasoning_idx=None if is_ephemeral else record.get("last_reasoning"),
        max_prompt_chars=max_prompt_chars,
        prompt_version=prompt_version,
        turn=int(record.get("turn", 0)),
        since_last_think=record.get("since_last_think"),
        stuck=stuck,
    )


def _branch_score(branch, win_bonus=0.10, death_penalty=0.20):
    return (
        float(branch.get("delta_norm_score", 0.0))
        + win_bonus * float(branch.get("won", False))
        - death_penalty * float(branch.get("lost", False))
    )


def extract_best_skip_command(record, win_bonus=0.10, death_penalty=0.20):
    """Returns the highest-return SKIP branch's first command (cleaned, non-empty)."""
    branches = record.get("skip") or []
    ranked = sorted(branches, key=lambda b: _branch_score(b, win_bonus, death_penalty), reverse=True)
    for b in ranked:
        cmd = (b.get("first_command") or "").strip()
        if cmd:
            return cmd
    cmd = (record.get("base_command") or "").strip()
    return cmd or "look"


def extract_best_think_continuation(record, win_bonus=0.10, death_penalty=0.20):
    """Returns the highest-return THINK branch's reasoning continuation right after `<think>\n`."""
    branches = record.get("think") or []
    ranked = sorted(branches, key=lambda b: _branch_score(b, win_bonus, death_penalty), reverse=True)
    for b in ranked:
        raw = b.get("first_thought") or ""
        stripped = _OPEN_TAG_RE.sub("", raw, count=1)
        # Ensure the continuation does not immediately close `</think>`
        if stripped.strip() and not stripped.lstrip().startswith("</think>"):
            return stripped
    return "Okay, let's check the current situation and pick the best next action."


def build_continuation_text(record, label, profile, win_bonus=0.10, death_penalty=0.20):
    """Builds the target continuation text immediately following `<think>\n`:
      - label == 0 (SKIP):  `</think>\n\n<best_skip_cmd><end_of_turn>`
      - label == 1 (THINK): `<best_think_reasoning_prefix>` (starting directly with reasoning tokens)
    """
    if float(label) <= 0.5:
        cmd = extract_best_skip_command(record, win_bonus=win_bonus, death_penalty=death_penalty)
        end = (profile.end_of_turn or "<|im_end|>\n").rstrip("\n")
        return DEFAULT_SKIP_BRIDGE + cmd + end
    return extract_best_think_continuation(record, win_bonus=win_bonus, death_penalty=death_penalty)


def think_margin_from_logits(logits_0, close_id):
    """Exact log-odds for THINK vs SKIP (`</think>`) at token position 0.

    `logits_0`: tensor of shape `(..., vocab)` (float32 recommended).
    Returns `logsumexp(logits_0[v != close_id]) - logits_0[close_id]`, so
    `sigmoid(margin) == 1 - softmax(logits_0)[close_id] == P(token_0 != </think>)`.
    """
    import torch
    z = logits_0.float()
    z_close = z[..., close_id]
    # Mask close_id to -inf via scatter/index_fill without mutating caller's tensor
    mask = torch.zeros_like(z, dtype=torch.bool)
    mask[..., close_id] = True
    z_other = z.masked_fill(mask, float("-inf"))
    lse_other = torch.logsumexp(z_other, dim=-1)
    return lse_other - z_close


def continuation_kl_from_log_probs(lora_cont_logits, base_log_probs):
    """Mean per-token forward KL `KL(p_base || p_lora)` on continuation positions `(..., T, vocab)`.

    `base_log_probs` is `log_softmax(z_base, dim=-1)` from the frozen base model (`model.disable_adapter()`).
    Anchoring tokens `1..C-1` to `p_base` avoids supervising any game-specific commands or reasoning traces
    while actively blocking token-0 `</think>` updates from leaking into mid-thought tokens or answers.
    """
    import torch.nn.functional as F
    z_lora = lora_cont_logits.float().reshape(-1, lora_cont_logits.shape[-1])
    lp_base = base_log_probs.detach().float().reshape(-1, base_log_probs.shape[-1])
    log_p_lora = F.log_softmax(z_lora, dim=-1)
    return F.kl_div(log_p_lora, lp_base, log_target=True, reduction="batchmean")


def continuation_kl_loss(lora_cont_logits, base_cont_logits):
    """Convenience wrapper computing `KL(p_base || p_lora)` directly from base and LoRA continuation logits."""
    import torch.nn.functional as F
    base_log_probs = F.log_softmax(base_cont_logits.detach().float(), dim=-1)
    return continuation_kl_from_log_probs(lora_cont_logits, base_log_probs)


def save_adapt_meta(
    adapter_dir,
    *,
    prompt_version=DEFAULT_ADAPT_PROMPT_VERSION,
    max_prompt_chars=DEFAULT_MAX_PROMPT_CHARS,
    close_token=DEFAULT_CLOSE_TOKEN,
):
    """Writes `gate_lora_meta.json` inside a Round 3 / 3.1 native `</think>` adapter directory."""
    if prompt_version not in VALID_ADAPT_PROMPT_VERSIONS:
        raise ValueError(
            f"unknown adapt prompt_version {prompt_version!r}: expected one of {VALID_ADAPT_PROMPT_VERSIONS}"
        )
    meta = save_gate_meta(
        adapter_dir,
        prompt_version=prompt_version,
        max_prompt_chars=max_prompt_chars,
    )
    meta["close_token"] = str(close_token)
    if prompt_version != "adapt_v1":
        meta["system_prompt"] = ADAPT_V2_SYSTEM_PROMPT
    if prompt_version in ADAPT_EPHEMERAL_VERSIONS:
        meta["ephemeral"] = True
    import json, os
    from gate_lora import GATE_META_FILENAME
    with open(os.path.join(adapter_dir, GATE_META_FILENAME), "w") as f:
        json.dump(meta, f, indent=2)
    return meta
