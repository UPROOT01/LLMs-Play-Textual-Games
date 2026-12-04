"""Round 3: Train and validate a Native `</think>`-LoRA (AdaptThink-style) on R0 + R2 + R2.5 states.

Unlike Round 1–2.5 Gate-LoRA (which uses a separate `[THINKING GATE]` 1-token prompt), Round 3 trains
a single unified LoRA adapter on the normal game prompt ending in `<|im_start|>assistant\\n<think>\\n`:
  - At token 0 (right after `<think>\\n`), exact advantage-weighted binary cross-entropy optimizes
        margin_think = logsumexp(z_{v != </think>}) - z_{</think>}
    so `sigmoid(margin_think) == P(token_0 != </think>) == P(THINK)`.
  - On tokens 1..C-1, a forward KL-to-base anchor (`cont_kl_weight`, computing `KL(p_base || p_lora)`
    via `model.disable_adapter()` in the same training loop — no second model in VRAM) keeps the unified
    adapter faithful to untouched Qwen3-8B after token 0: zero game-specific command/thought supervision
    and active protection against premature `</think>` leakage mid-thought.

Usage:
    # Fast local dry-run (no GPU / PyTorch required)
    python train_adapt_lora.py rl_configs/round3_adapt_lora_8b.yaml \
        --data results_round0/round0_states.jsonl results_round2/round2_states.jsonl results_round25/round25_states.jsonl \
        --dry-run

    # Train on hosted GPU (saves best_adapter/, last_adapter/, training_report.json, val_predictions.json)
    python train_adapt_lora.py rl_configs/round3_adapt_lora_8b.yaml \
        --data results_round0/round0_states.jsonl results_round2/round2_states.jsonl results_round25/round25_states.jsonl \
        --out results_round3/adapt_lora_r3
"""
import argparse
import gc
import json
import math
import os
import random
import time

import numpy as np
import yaml

from adapt_lora import (
    DEFAULT_ADAPT_PROMPT_VERSION,
    DEFAULT_CLOSE_TOKEN,
    VALID_ADAPT_PROMPT_VERSIONS,
    build_adapt_prompt_from_record,
    build_continuation_text,
    continuation_kl_from_log_probs,
    resolve_close_think_id,
    save_adapt_meta,
    think_margin_from_logits,
)
from gate_lora import (
    DEFAULT_MAX_PROMPT_CHARS,
    calibrate_thresholds,
    compute_training_targets,
    evaluate_gate_scores,
    split_by_game,
)
from profiles import PROFILES
from train_gate_lora import _print_val_line, load_records

DEFAULTS = dict(
    base_model="Qwen/Qwen3-8B",
    profile="qwen3",
    load_in_4bit=True,
    bf16=True,
    prompt_version=DEFAULT_ADAPT_PROMPT_VERSION,
    close_token=DEFAULT_CLOSE_TOKEN,
    max_prompt_chars=DEFAULT_MAX_PROMPT_CHARS,
    max_seq_tokens=4608,
    max_thought_tokens=96,
    win_bonus=0.10,
    death_penalty=0.20,
    token_penalty=0.015,
    clip_weight=0.25,
    tie_weight=0.01,
    cont_kl_weight=0.50,
    cont_ce_weight=0.0,
    source_weights={},
    val_seeds=[9, 10],
    lora_r=16,
    lora_alpha=32,
    lora_dropout=0.05,
    target_modules=["q_proj", "k_proj", "v_proj", "o_proj"],
    epochs=4,
    grad_accum_steps=8,
    learning_rate=1.0e-4,
    weight_decay=0.01,
    warmup_ratio=0.10,
    max_grad_norm=1.0,
    seed=49,
)


def load_train_config(path):
    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    cfg = {**DEFAULTS, **raw}
    if cfg["profile"] not in PROFILES:
        raise ValueError(f"unknown profile {cfg['profile']!r}: {sorted(PROFILES)}")
    if cfg["prompt_version"] not in VALID_ADAPT_PROMPT_VERSIONS:
        raise ValueError(
            f"unknown prompt_version {cfg['prompt_version']!r}: expected one of {VALID_ADAPT_PROMPT_VERSIONS}"
        )
    if not isinstance(cfg["close_token"], str) or not cfg["close_token"]:
        raise ValueError(f"close_token must be a non-empty string, got {cfg['close_token']!r}")
    if float(cfg["cont_kl_weight"]) < 0.0 or float(cfg["cont_ce_weight"]) < 0.0:
        raise ValueError(
            f"cont_kl_weight ({cfg['cont_kl_weight']}) and cont_ce_weight ({cfg['cont_ce_weight']}) must be >= 0"
        )
    return cfg


def prepare_examples(records, cfg, tokenizer, close_id):
    """Builds native `</think>` prompts, continuation token IDs, and advantage-weighted targets."""
    profile = PROFILES[cfg["profile"]]()
    targets = compute_training_targets(
        records,
        win_bonus=cfg["win_bonus"],
        death_penalty=cfg["death_penalty"],
        token_penalty=cfg["token_penalty"],
        clip_weight=cfg["clip_weight"],
        tie_weight=cfg["tie_weight"],
    )
    max_seq = int(cfg["max_seq_tokens"])
    max_thought = int(cfg["max_thought_tokens"])
    src_weights = dict(cfg.get("source_weights") or {})
    examples = []
    truncated = 0

    for rec, tgt in zip(records, targets):
        src = rec.get("_source", "data")
        if src in src_weights:
            tgt = dict(tgt, weight=float(tgt["weight"]) * float(src_weights[src]))

        prompt = build_adapt_prompt_from_record(
            rec,
            profile,
            max_prompt_chars=cfg["max_prompt_chars"],
            prompt_version=cfg["prompt_version"],
        )
        prompt_ids = tokenizer.encode(prompt, add_special_tokens=False)

        cont_text = build_continuation_text(
            rec, tgt["label"], profile, win_bonus=cfg["win_bonus"], death_penalty=cfg["death_penalty"]
        )
        cont_ids = tokenizer.encode(cont_text, add_special_tokens=False)
        if tgt["label"] > 0.5:
            cont_ids = cont_ids[:max_thought]
        if not cont_ids:
            cont_ids = [close_id] if tgt["label"] <= 0.5 else tokenizer.encode("Okay", add_special_tokens=False)

        # Ensure prompt + continuation fits within max_seq_tokens (preserving head system prompt + tail)
        max_prompt_tok = max(64, max_seq - len(cont_ids))
        if len(prompt_ids) > max_prompt_tok:
            head = min(160, max_prompt_tok // 8)
            prompt_ids = prompt_ids[:head] + prompt_ids[-(max_prompt_tok - head):]
            truncated += 1

        examples.append(dict(
            prompt_ids=prompt_ids,
            cont_ids=cont_ids,
            n_prompt_tokens=len(prompt_ids),
            n_cont_tokens=len(cont_ids),
            n_tokens=len(prompt_ids) + len(cont_ids),
            target=tgt,
            source=src,
            meta=dict(
                saw_cookbook=bool(rec.get("saw_cookbook")),
                stuck=bool(rec.get("stuck")),
                last_rejected=bool(rec.get("last_rejected")),
                turn=int(rec.get("turn", 0)),
                since_last_think=rec.get("since_last_think"),
            ),
        ))
    return examples, truncated


def dry_run_summary(cfg, data_path, tokenizer=None, full_train=False):
    """Zero-GPU inspection of dataset, train/val split, label balance, and sequence lengths."""
    records = load_records(data_path)
    if tokenizer is None:
        from transformers import AutoTokenizer
        tokenizer = AutoTokenizer.from_pretrained(cfg["base_model"])
    close_id = resolve_close_think_id(tokenizer, cfg["close_token"])
    examples, truncated = prepare_examples(records, cfg, tokenizer, close_id)
    if full_train:
        train_idx, val_idx = list(range(len(examples))), []
    else:
        train_idx, val_idx = split_by_game(records, val_seeds=cfg["val_seeds"])

    lens = np.array([ex["n_tokens"] for ex in examples])
    c_lens = np.array([ex["n_cont_tokens"] for ex in examples])
    ys = np.array([ex["target"]["label"] for ex in examples])
    ws = np.array([ex["target"]["weight"] for ex in examples])
    pos_w_share = ws[ys > 0.5].sum() / ws.sum() if ws.sum() > 0 else 0.0

    # Sanity check: every SKIP example's cont_ids[0] == close_id, every THINK example's cont_ids[0] != close_id
    skip_ok = all(ex["cont_ids"][0] == close_id for ex in examples if ex["target"]["label"] <= 0.5)
    think_ok = all(ex["cont_ids"][0] != close_id for ex in examples if ex["target"]["label"] > 0.5)
    assert skip_ok, "SKIP continuation did not start with close_id!"
    assert think_ok, "THINK continuation started with close_id!"

    train_games = sorted(set(examples[i]["target"]["game_key"] for i in train_idx))
    val_games = sorted(set(examples[i]["target"]["game_key"] for i in val_idx))
    assert not (set(train_games) & set(val_games)), "Leakage: game appears in both train and val!"

    by_src = {}
    for ex in examples:
        by_src[ex["source"]] = by_src.get(ex["source"], 0) + 1
    src_str = ", ".join(f"{k}={v}" for k, v in sorted(by_src.items()))

    print(f"Round 3 Native </think>-LoRA config: base={cfg['base_model']} profile={cfg['profile']} "
          f"prompt_version={cfg['prompt_version']} r={cfg['lora_r']} alpha={cfg['lora_alpha']} "
          f"cont_kl={cfg['cont_kl_weight']} cont_ce={cfg['cont_ce_weight']}")
    print(f"Sources ({len(examples)} states): {src_str}")
    print(f"Close token: {cfg['close_token']!r}({close_id}) | "
          f"seq_len median={int(np.median(lens))}, p90={int(np.percentile(lens, 90))}, "
          f"max={int(lens.max())} (cont median={int(np.median(c_lens))}, max={int(c_lens.max())}; "
          f"truncated: {truncated}/{len(examples)})")
    print(f"Split: train={len(train_idx)} states ({len(train_games)} games) | "
          f"val={len(val_idx)} states ({len(val_games)} games, seeds={cfg['val_seeds']})")
    print(f"Labels: pos={ys.mean()*100:.1f}% ({int(ys.sum())}/{len(ys)}), "
          f"pos_weight_share={pos_w_share*100:.1f}%, mean_w={ws.mean():.4f}")
    return dict(
        n_total=len(examples),
        n_train=len(train_idx),
        n_val=len(val_idx),
        sources=by_src,
        prompt_version=cfg["prompt_version"],
        close_id=close_id,
        cont_kl_weight=float(cfg["cont_kl_weight"]),
        cont_ce_weight=float(cfg["cont_ce_weight"]),
        max_tokens=int(lens.max()),
        truncated=truncated,
    )


def _tail_logits(model, input_ids, keep_k):
    """Computes only the final `keep_k` positions' logits `(1, keep_k, vocab)` to minimize VRAM."""
    try:
        out = model(input_ids=input_ids, logits_to_keep=int(keep_k), use_cache=False)
        logits = out.logits
        if logits.ndim == 2:
            logits = logits.unsqueeze(1)
        return logits
    except TypeError:
        out = model(input_ids=input_ids, use_cache=False)
        return out.logits[:, -int(keep_k):, :]


def _eval_validation(model, examples, indices, close_id, device, measure_drift=True):
    """Evaluates token-0 `margin_think` and post-token-0 base-model drift (`KL(p_base || p_lora)` and
    mid-thought `P(</think>)`) on held-out validation games."""
    import torch
    import torch.nn.functional as F

    model.eval()
    margins = []
    kl_all, kl_skip, kl_think, mid_close_ps = [], [], [], []
    with torch.no_grad():
        for idx in indices:
            ex = examples[idx]
            cont_ids = ex["cont_ids"]
            c_len = len(cont_ids)
            use_cont = measure_drift and c_len > 1
            full_in = (ex["prompt_ids"] + cont_ids[:-1]) if use_cont else ex["prompt_ids"]
            keep_k = c_len if use_cont else 1
            ids = torch.tensor([full_in], dtype=torch.long, device=device)

            log_p_base = None
            if use_cont:
                with model.disable_adapter():
                    base_tail = _tail_logits(model, ids, keep_k=keep_k)
                    log_p_base = F.log_softmax(base_tail[0, 1:, :].float(), dim=-1)
                    del base_tail

            tail = _tail_logits(model, ids, keep_k=keep_k)
            margin = float(think_margin_from_logits(tail[0, 0, :], close_id).item())
            margins.append(margin)

            if use_cont:
                cont_logits = tail[0, 1:, :]
                kl_val = float(continuation_kl_from_log_probs(cont_logits, log_p_base).item())
                kl_all.append(kl_val)
                if ex["target"]["label"] > 0.5:
                    kl_think.append(kl_val)
                    p_close = float(F.softmax(cont_logits.float(), dim=-1)[:, close_id].mean().item())
                    mid_close_ps.append(p_close)
                else:
                    kl_skip.append(kl_val)
                del log_p_base, cont_logits

            del ids, tail

    if torch.cuda.is_available():
        torch.cuda.empty_cache()

    drift = dict(
        cont_kl=round(float(np.mean(kl_all)), 5) if kl_all else None,
        cont_kl_skip=round(float(np.mean(kl_skip)), 5) if kl_skip else None,
        cont_kl_think=round(float(np.mean(kl_think)), 5) if kl_think else None,
        mid_thought_close_p=round(float(np.mean(mid_close_ps)), 5) if mid_close_ps else None,
    )
    return margins, drift


def _format_drift(drift):
    if not drift or drift.get("cont_kl") is None:
        return ""
    fmt = lambda v: f"{v:.4f}" if v is not None else "n/a"
    return (
        f"val_kl={fmt(drift['cont_kl'])} "
        f"(skip={fmt(drift['cont_kl_skip'])}, think={fmt(drift['cont_kl_think'])}) | "
        f"mid_P(</think>)={fmt(drift['mid_thought_close_p'])}"
    )


def _regime_breakdown(margins, examples, val_idx):
    """Reports P(THINK) firing rates across key cooking regimes (checks if status-line-free model learned recovery)."""
    def _sig(x):
        return 1.0 / (1.0 + math.exp(-x)) if x >= 0 else math.exp(x) / (1.0 + math.exp(x))

    items = [(_sig(float(m)), examples[i]["meta"], examples[i]["source"]) for m, i in zip(margins, val_idx)]
    regimes = [
        ("saw_cookbook=F", lambda m, s: not m["saw_cookbook"]),
        ("saw_cookbook=T", lambda m, s: m["saw_cookbook"]),
        ("never & t>=4",   lambda m, s: m["since_last_think"] is None and m["turn"] >= 4),
        ("stuck=True",     lambda m, s: m["stuck"]),
        ("eff_since 0-2",  lambda m, s: (m["turn"] if m["since_last_think"] is None else m["since_last_think"]) <= 2),
        ("eff_since 3-5",  lambda m, s: 3 <= (m["turn"] if m["since_last_think"] is None else m["since_last_think"]) <= 5),
        ("eff_since 6+",   lambda m, s: (m["turn"] if m["since_last_think"] is None else m["since_last_think"]) >= 6),
        ("last_rejected",  lambda m, s: m["last_rejected"]),
        ("source==r25",    lambda m, s: s == "round25_states"),
    ]
    out = {}
    print("\nBest-epoch validation firing by regime (native P(THINK), no status line):")
    for name, fn in regimes:
        ps = [p for p, m, s in items if fn(m, s)]
        if not ps:
            continue
        rec = dict(
            n=len(ps),
            mean_p=round(float(np.mean(ps)), 4),
            fire_35=round(float(np.mean([p >= 0.35 for p in ps])), 4),
            fire_50=round(float(np.mean([p >= 0.50 for p in ps])), 4),
            fire_60=round(float(np.mean([p >= 0.60 for p in ps])), 4),
        )
        out[name] = rec
        print(f"  {name:<16}: n={rec['n']:3d} | mean_p={rec['mean_p']:.3f} | "
              f"@35={rec['fire_35']*100:5.1f}% | @50={rec['fire_50']*100:5.1f}% | @60={rec['fire_60']*100:5.1f}%")
    return out


def train_adapt_lora(cfg, data_path, out_dir, full_train=False):
    """Trains the native `</think>`-LoRA, evaluates Epoch 0 + every epoch on held-out val games,
    and saves `best_adapter/`, `last_adapter/`, `thresholds.json`, and `training_report.json`."""
    import torch
    import torch.nn.functional as F
    from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig, get_cosine_schedule_with_warmup

    assert torch.cuda.is_available(), "CUDA GPU is required for Native </think>-LoRA training"
    os.makedirs(out_dir, exist_ok=True)

    seed = int(cfg["seed"])
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.cuda.manual_seed_all(seed)

    records = load_records(data_path)
    tokenizer = AutoTokenizer.from_pretrained(cfg["base_model"])
    close_id = resolve_close_think_id(tokenizer, cfg["close_token"])
    examples, truncated = prepare_examples(records, cfg, tokenizer, close_id)
    if full_train:
        train_idx, val_idx = list(range(len(examples))), []
    else:
        train_idx, val_idx = split_by_game(records, val_seeds=cfg["val_seeds"])

    dry_run_summary(cfg, data_path, tokenizer=tokenizer, full_train=full_train)

    compute_dtype = torch.bfloat16 if cfg["bf16"] else torch.float16
    load_kwargs = dict(device_map={"": 0}, torch_dtype=compute_dtype)
    if cfg["load_in_4bit"]:
        load_kwargs["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True,
            bnb_4bit_compute_dtype=compute_dtype,
        )

    print(f"\nLoading {cfg['base_model']} ({'4-bit NF4 QLoRA' if cfg['load_in_4bit'] else 'bf16 LoRA'})...")
    t0 = time.perf_counter()
    model = AutoModelForCausalLM.from_pretrained(cfg["base_model"], **load_kwargs)
    model.config.use_cache = False
    if cfg["load_in_4bit"]:
        model = prepare_model_for_kbit_training(
            model, use_gradient_checkpointing=True, gradient_checkpointing_kwargs={"use_reentrant": False},
        )
    else:
        model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})

    lora_cfg = LoraConfig(
        r=int(cfg["lora_r"]),
        lora_alpha=int(cfg["lora_alpha"]),
        lora_dropout=float(cfg["lora_dropout"]),
        target_modules=list(cfg["target_modules"]),
        bias="none",
        task_type="CAUSAL_LM",
    )
    model = get_peft_model(model, lora_cfg)
    model.print_trainable_parameters()
    device = next(model.parameters()).device
    print(f"Model ready in {time.perf_counter() - t0:.1f}s\n")

    val_targets = [examples[i]["target"] for i in val_idx]
    history = []

    best_score = -1e9
    best_epoch = 0
    best_val_margins = None
    best_val_drift = None
    best_adapter_dir = os.path.join(out_dir, "best_adapter")
    last_adapter_dir = os.path.join(out_dir, "last_adapter")

    if val_idx:
        m0, drift0 = _eval_validation(model, examples, val_idx, close_id, device, measure_drift=True)
        val0 = evaluate_gate_scores(m0, val_targets)
        _print_val_line("epoch 0", val0)
        if drift0.get("cont_kl") is not None:
            print(f"           {_format_drift(drift0)}")
        history.append(dict(epoch=0, train_loss=None, val=val0, val_drift=drift0))
        best_val_margins = m0
        best_val_drift = drift0

    epochs = int(cfg["epochs"])
    grad_accum = int(cfg["grad_accum_steps"])
    steps_per_epoch = max(1, math.ceil(len(train_idx) / grad_accum))
    total_steps = steps_per_epoch * epochs
    warmup_steps = int(round(total_steps * float(cfg["warmup_ratio"])))

    trainable_params = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(
        trainable_params,
        lr=float(cfg["learning_rate"]),
        weight_decay=float(cfg["weight_decay"]),
    )
    scheduler = get_cosine_schedule_with_warmup(optimizer, warmup_steps, total_steps)

    mean_train_w = float(np.mean([examples[i]["target"]["weight"] for i in train_idx])) or 1.0
    cont_kl_w = float(cfg["cont_kl_weight"])
    cont_ce_w = float(cfg["cont_ce_weight"])
    rng = random.Random(seed)

    for epoch in range(1, epochs + 1):
        ep_start = time.perf_counter()
        model.train()
        order = list(train_idx)
        rng.shuffle(order)

        optimizer.zero_grad(set_to_none=True)
        running_loss = 0.0
        running_dec = 0.0
        running_kl = 0.0
        running_ce = 0.0
        running_wsum = 0.0
        accum_count = 0

        for step_i, idx in enumerate(order, 1):
            ex = examples[idx]
            tgt = ex["target"]
            cont_ids = ex["cont_ids"]
            c_len = len(cont_ids)
            use_cont = (c_len > 1) and (cont_kl_w > 0.0 or cont_ce_w > 0.0)
            # Input ends at full_ids[:-1]; tail `keep_k` logits predict `cont_ids[0..keep_k-1]`
            full_in = (ex["prompt_ids"] + cont_ids[:-1]) if use_cont else ex["prompt_ids"]
            keep_k = c_len if use_cont else 1
            ids = torch.tensor([full_in], dtype=torch.long, device=device)

            # Frozen base continuation log-probs FIRST (no grad, adapter disabled) so base
            # activations never overlap in VRAM with the LoRA autograd graph.
            log_p_base = None
            if use_cont and cont_kl_w > 0.0:
                with torch.no_grad(), model.disable_adapter():
                    base_tail = _tail_logits(model, ids, keep_k=keep_k)
                    log_p_base = F.log_softmax(base_tail[0, 1:, :].float(), dim=-1)
                    del base_tail

            tail = _tail_logits(model, ids, keep_k=keep_k)

            # Position 0: exact AdaptThink binary log-odds for THINK vs `</think>`
            margin = think_margin_from_logits(tail[:, 0, :], close_id)
            y_t = torch.tensor([tgt["label"]], dtype=torch.float32, device=device)
            w_norm = tgt["weight"] / mean_train_w
            dec_loss = w_norm * F.binary_cross_entropy_with_logits(margin, y_t)
            ex_loss = dec_loss

            # Positions 1..c_len-1: KL-to-base anchor (`KL(p_base || p_lora)`, zero game supervision)
            kl_val = 0.0
            if log_p_base is not None:
                kl_loss = continuation_kl_from_log_probs(tail[0, 1:, :], log_p_base)
                ex_loss = ex_loss + cont_kl_w * kl_loss
                kl_val = float(kl_loss.item())
                del log_p_base, kl_loss

            # Optional legacy continuation CE (default 0.0; kept only for ablations)
            ce_val = 0.0
            if use_cont and cont_ce_w > 0.0:
                cont_t = torch.tensor(cont_ids[1:], dtype=torch.long, device=device)
                ce_loss = F.cross_entropy(tail[0, 1:, :].float(), cont_t)
                ex_loss = ex_loss + cont_ce_w * ce_loss
                ce_val = float(ce_loss.item())
                del cont_t, ce_loss

            bucket_size = min(grad_accum, len(order) - ((step_i - 1) // grad_accum) * grad_accum)
            (ex_loss / bucket_size).backward()

            running_loss += float(ex_loss.item())
            running_dec += float(dec_loss.item())
            running_kl += kl_val
            running_ce += ce_val
            running_wsum += w_norm
            accum_count += 1
            del ids, tail, margin, y_t, dec_loss, ex_loss

            if accum_count == bucket_size:
                torch.nn.utils.clip_grad_norm_(trainable_params, float(cfg["max_grad_norm"]))
                optimizer.step()
                scheduler.step()
                optimizer.zero_grad(set_to_none=True)
                accum_count = 0

        if torch.cuda.is_available():
            torch.cuda.empty_cache()

        avg_loss = running_loss / max(running_wsum, 1e-8)
        avg_dec = running_dec / max(running_wsum, 1e-8)
        avg_kl = running_kl / max(len(order), 1)
        avg_ce = running_ce / max(len(order), 1)
        ep_sec = time.perf_counter() - ep_start

        extra_terms = f"dec={avg_dec:.4f}, cont_kl={avg_kl:.4f}"
        if cont_ce_w > 0.0:
            extra_terms += f", cont_ce={avg_ce:.4f}"

        if val_idx:
            val_margins, val_drift = _eval_validation(model, examples, val_idx, close_id, device, measure_drift=True)
            val_metrics = evaluate_gate_scores(val_margins, val_targets)
            _print_val_line(f"epoch {epoch}", val_metrics)
            drift_str = _format_drift(val_drift)
            print(f"           train_loss={avg_loss:.4f} ({extra_terms}) | {drift_str} ({ep_sec:.0f} s)")
            history.append(dict(
                epoch=epoch,
                train_loss=round(avg_loss, 5),
                train_dec_loss=round(avg_dec, 5),
                train_cont_kl=round(avg_kl, 5),
                train_cont_ce=round(avg_ce, 5),
                seconds=round(ep_sec, 1),
                val=val_metrics,
                val_drift=val_drift,
            ))
            w_auc = val_metrics["weighted_auroc"]
            b25_gain = val_metrics["budget_curve"].get("25%", {}).get("gain_dq", 0.0)
            score = (w_auc if w_auc is not None else -val_metrics["weighted_bce"]) + 0.5 * b25_gain
            if score > best_score:
                best_score = score
                best_epoch = epoch
                best_val_margins = val_margins
                best_val_drift = val_drift
                model.save_pretrained(best_adapter_dir)
                save_adapt_meta(
                    best_adapter_dir,
                    prompt_version=cfg["prompt_version"],
                    max_prompt_chars=cfg["max_prompt_chars"],
                    close_token=cfg["close_token"],
                )
        else:
            print(f"[epoch {epoch}] train_loss={avg_loss:.4f} ({extra_terms}) ({ep_sec:.0f} s)")
            history.append(dict(
                epoch=epoch,
                train_loss=round(avg_loss, 5),
                train_dec_loss=round(avg_dec, 5),
                train_cont_kl=round(avg_kl, 5),
                train_cont_ce=round(avg_ce, 5),
                seconds=round(ep_sec, 1),
                val=None,
            ))

    model.save_pretrained(last_adapter_dir)
    save_adapt_meta(
        last_adapter_dir,
        prompt_version=cfg["prompt_version"],
        max_prompt_chars=cfg["max_prompt_chars"],
        close_token=cfg["close_token"],
    )
    if not val_idx:
        model.save_pretrained(best_adapter_dir)
        save_adapt_meta(
            best_adapter_dir,
            prompt_version=cfg["prompt_version"],
            max_prompt_chars=cfg["max_prompt_chars"],
            close_token=cfg["close_token"],
        )
        best_epoch = epochs

    val_by_source = {}
    val_by_regime = {}
    if best_val_margins is not None and val_idx:
        sources = sorted(set(examples[i]["source"] for i in val_idx))
        if len(sources) > 1:
            print("\nBest-epoch validation breakdown by source:")
            for src in sources:
                sub_m = [m for m, i in zip(best_val_margins, val_idx) if examples[i]["source"] == src]
                sub_t = [t for t, i in zip(val_targets, val_idx) if examples[i]["source"] == src]
                sub_metrics = evaluate_gate_scores(sub_m, sub_t)
                val_by_source[src] = sub_metrics
                _print_val_line(src[:8], sub_metrics)
        val_by_regime = _regime_breakdown(best_val_margins, examples, val_idx)

    thresholds = calibrate_thresholds(best_val_margins) if best_val_margins is not None else None
    if thresholds:
        with open(os.path.join(out_dir, "thresholds.json"), "w") as f:
            json.dump(thresholds, f, indent=2)
        print(f"\nBest checkpoint: epoch {best_epoch} -> {best_adapter_dir}")

    if best_val_margins is not None:
        val_preds = [
            dict(
                state_id=t["state_id"],
                game_key=t["game_key"],
                source=examples[i]["source"],
                margin_think=round(float(m), 4),
                delta_q_eval=round(t["delta_q_eval"], 5),
                delta_norm=round(t["delta_norm"], 5),
                utility=round(t["utility"], 5),
                label=t["label"],
                weight=round(t["weight"], 5),
            )
            for m, t, i in zip(best_val_margins, val_targets, val_idx)
        ]
        with open(os.path.join(out_dir, "val_predictions.json"), "w") as f:
            json.dump(val_preds, f, indent=2)

    report = dict(
        config=cfg,
        data_path=data_path,
        full_train=bool(full_train),
        n_total=len(examples),
        n_train=len(train_idx),
        n_val=len(val_idx),
        truncated_examples=truncated,
        close_id=close_id,
        best_epoch=best_epoch,
        best_val_drift=best_val_drift,
        best_adapter_dir=best_adapter_dir,
        last_adapter_dir=last_adapter_dir,
        thresholds=thresholds,
        val_by_source=val_by_source,
        val_by_regime=val_by_regime,
        history=history,
    )
    with open(os.path.join(out_dir, "training_report.json"), "w") as f:
        json.dump(report, f, indent=2)

    del model, optimizer, scheduler, trainable_params
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.synchronize()
        torch.cuda.empty_cache()

    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("config", help="YAML training config (e.g. rl_configs/round3_adapt_lora_8b.yaml)")
    parser.add_argument("--data", nargs="+", required=True,
                        help="One or more counterfactual .jsonl files or folders (e.g. R0 + R2 + R2.5)")
    parser.add_argument("--out", default="results_round3/adapt_lora_r3", help="Output folder for adapter and reports")
    parser.add_argument("--dry-run", action="store_true", help="Inspect split, prompts, and label balance without GPU")
    parser.add_argument("--full-train", action="store_true", help="Train on all games (no validation split)")
    args = parser.parse_args()

    cfg = load_train_config(args.config)
    data_arg = args.data[0] if len(args.data) == 1 else args.data
    if args.dry_run:
        dry_run_summary(cfg, data_arg, full_train=args.full_train)
    else:
        train_adapt_lora(cfg, data_arg, args.out, full_train=args.full_train)


if __name__ == "__main__":
    main()
