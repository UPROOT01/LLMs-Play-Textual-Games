"""Round 1: Train and validate a single-token YES/NO Gate-LoRA on Round 0 counterfactual states.

Usage:
    # Fast local dry-run (no GPU / PyTorch required): checks data, split, prompt lengths, label balance
    python train_gate_lora.py rl_configs/round1_gate_lora_8b.yaml --data results_round0/round0_states.jsonl --dry-run

    # Train on 32 games (seeds 1-8) and validate out-of-game on 8 games (seeds 9-10)
    python train_gate_lora.py rl_configs/round1_gate_lora_8b.yaml \
        --data results_round0/round0_states.jsonl \
        --out results_round1/gate_lora_r1

    # Optional: after checking val results, train on all 40 games
    python train_gate_lora.py rl_configs/round1_gate_lora_8b.yaml \
        --data results_round0/round0_states.jsonl \
        --out results_round1/gate_lora_r1_full --full-train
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

from gate_lora import (
    DEFAULT_MAX_PROMPT_CHARS,
    DEFAULT_NO_TOKEN,
    DEFAULT_PROMPT_VERSION,
    DEFAULT_YES_TOKEN,
    build_gate_prompt_from_record,
    calibrate_thresholds,
    compute_training_targets,
    evaluate_gate_scores,
    resolve_yes_no_ids,
    save_gate_meta,
    split_by_game,
)
from profiles import PROFILES

DEFAULTS = dict(
    base_model="Qwen/Qwen3-8B",
    profile="qwen3",
    load_in_4bit=True,
    bf16=True,
    prompt_version=DEFAULT_PROMPT_VERSION,
    max_prompt_chars=DEFAULT_MAX_PROMPT_CHARS,
    max_seq_tokens=4608,
    yes_token=DEFAULT_YES_TOKEN,
    no_token=DEFAULT_NO_TOKEN,
    win_bonus=0.10,
    death_penalty=0.20,
    token_penalty=0.015,
    clip_weight=0.25,
    tie_weight=0.01,
    anchor_ce_weight=0.05,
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
    seed=46,
)


def load_train_config(path):
    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    cfg = {**DEFAULTS, **raw}
    if cfg["profile"] not in PROFILES:
        raise ValueError(f"unknown profile {cfg['profile']!r}: {sorted(PROFILES)}")
    for key in ("yes_token", "no_token"):
        if not isinstance(cfg[key], str):
            raise ValueError(f"{key} must be a quoted string in YAML (got {cfg[key]!r})")
    return cfg


def _resolve_jsonl_path(path):
    if os.path.isdir(path):
        for candidate in ("round0_states.jsonl", "round2_states.jsonl", "round25_states.jsonl", "states.jsonl"):
            p = os.path.join(path, candidate)
            if os.path.isfile(p):
                return p
        jsonls = sorted(f for f in os.listdir(path) if f.endswith(".jsonl"))
        if len(jsonls) == 1:
            return os.path.join(path, jsonls[0])
        raise FileNotFoundError(f"No states .jsonl found in directory: {path!r}")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Counterfactual dataset not found: {path!r}")
    return path


def load_records(data_paths):
    """Loads counterfactual states from one or more JSONL files/folders (supporting DAgger dataset aggregation).
    Deduplicates by `state_id` and tags each record with `_source` (file stem)."""
    if isinstance(data_paths, str):
        paths = [data_paths]
    else:
        paths = list(data_paths)
    rows = []
    seen_ids = set()
    for raw_path in paths:
        resolved = _resolve_jsonl_path(raw_path)
        source_tag = os.path.splitext(os.path.basename(resolved))[0]
        with open(resolved) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                sid = rec.get("state_id")
                if sid is not None and sid in seen_ids:
                    continue
                if sid is not None:
                    seen_ids.add(sid)
                rec["_source"] = source_tag
                rows.append(rec)
    if not rows:
        raise ValueError(f"No states found in {data_paths!r}")
    return rows


def prepare_examples(records, cfg, tokenizer):
    """Builds exact gate prompts, token IDs (bounded to `max_seq_tokens`), and training targets."""
    profile = PROFILES[cfg["profile"]]()
    prompt_version = str(cfg.get("prompt_version", DEFAULT_PROMPT_VERSION))
    targets = compute_training_targets(
        records,
        win_bonus=cfg["win_bonus"],
        death_penalty=cfg["death_penalty"],
        token_penalty=cfg["token_penalty"],
        clip_weight=cfg["clip_weight"],
        tie_weight=cfg["tie_weight"],
    )
    max_seq = int(cfg["max_seq_tokens"])
    src_weights = dict(cfg.get("source_weights") or {})
    examples = []
    truncated = 0
    for rec, tgt in zip(records, targets):
        src = rec.get("_source", "data")
        if src in src_weights:
            tgt = dict(tgt, weight=float(tgt["weight"]) * float(src_weights[src]))
        prompt = build_gate_prompt_from_record(
            rec,
            profile,
            max_prompt_chars=cfg["max_prompt_chars"],
            prompt_version=prompt_version,
        )
        ids = tokenizer.encode(prompt, add_special_tokens=False)
        if len(ids) > max_seq:
            # Keep system prompt prefix (first 160 tokens) + tail up to max_seq so the gate suffix is intact
            head = min(160, max_seq // 8)
            ids = ids[:head] + ids[-(max_seq - head):]
            truncated += 1
        examples.append(dict(input_ids=ids, n_tokens=len(ids), target=tgt, source=src))
    return examples, truncated


def dry_run_summary(cfg, data_path, tokenizer=None, full_train=False):
    """Zero-GPU inspection of dataset, train/val split, label balance, and sequence lengths."""
    records = load_records(data_path)
    if tokenizer is None:
        from transformers import AutoTokenizer
        tokenizer = AutoTokenizer.from_pretrained(cfg["base_model"])
    yes_id, no_id = resolve_yes_no_ids(tokenizer, cfg["yes_token"], cfg["no_token"])
    examples, truncated = prepare_examples(records, cfg, tokenizer)
    if full_train:
        train_idx, val_idx = list(range(len(examples))), []
    else:
        train_idx, val_idx = split_by_game(records, val_seeds=cfg["val_seeds"])

    lens = np.array([ex["n_tokens"] for ex in examples])
    ys = np.array([ex["target"]["label"] for ex in examples])
    ws = np.array([ex["target"]["weight"] for ex in examples])
    pos_w_share = ws[ys > 0.5].sum() / ws.sum() if ws.sum() > 0 else 0.0

    train_games = sorted(set(examples[i]["target"]["game_key"] for i in train_idx))
    val_games = sorted(set(examples[i]["target"]["game_key"] for i in val_idx))
    assert not (set(train_games) & set(val_games)), "Leakage: game appears in both train and val!"

    by_src = {}
    for ex in examples:
        by_src[ex["source"]] = by_src.get(ex["source"], 0) + 1
    src_str = ", ".join(f"{k}={v}" for k, v in sorted(by_src.items()))

    print(f"Gate-LoRA config: base={cfg['base_model']} profile={cfg['profile']} prompt_version={cfg['prompt_version']} "
          f"r={cfg['lora_r']} alpha={cfg['lora_alpha']} targets={cfg['target_modules']}")
    print(f"Sources ({len(examples)} states): {src_str}")
    print(f"Tokens: YES={cfg['yes_token']!r}({yes_id}), NO={cfg['no_token']!r}({no_id}) | "
          f"seq_len median={int(np.median(lens))}, p90={int(np.percentile(lens, 90))}, "
          f"max={int(lens.max())} (token-truncated: {truncated}/{len(examples)})")
    print(f"Split: train={len(train_idx)} states ({len(train_games)} games) | "
          f"val={len(val_idx)} states ({len(val_games)} games, seeds={cfg['val_seeds']})")
    print(f"Labels (win={cfg['win_bonus']}, death={cfg['death_penalty']}, tok_pen={cfg['token_penalty']}): "
          f"pos={ys.mean()*100:.1f}% ({int(ys.sum())}/{len(ys)}), pos_weight_share={pos_w_share*100:.1f}%, "
          f"mean_w={ws.mean():.4f}")
    if val_idx:
        vy = np.array([examples[i]["target"]["label"] for i in val_idx])
        vdq = np.array([examples[i]["target"]["delta_q_eval"] for i in val_idx])
        print(f"Val slice: pos={vy.mean()*100:.1f}% ({int(vy.sum())}/{len(vy)}), "
              f"mean_dQ={vdq.mean():+.4f}")
    return dict(
        n_total=len(examples),
        n_train=len(train_idx),
        n_val=len(val_idx),
        sources=by_src,
        prompt_version=cfg["prompt_version"],
        yes_id=yes_id,
        no_id=no_id,
        max_tokens=int(lens.max()),
        truncated=truncated,
    )


def _last_token_logits(model, input_ids):
    """Computes only the final-position logits `(batch, vocab)` to avoid allocating `(batch, seq, vocab)`."""
    try:
        out = model(input_ids=input_ids, logits_to_keep=1, use_cache=False)
        logits = out.logits
        if logits.ndim == 3:
            return logits[:, -1, :]
        return logits
    except TypeError:
        out = model(input_ids=input_ids, use_cache=False)
        return out.logits[:, -1, :]


def _score_dataset(model, examples, indices, yes_id, no_id, device):
    """Evaluates logit margin `logit(YES) - logit(NO)` on each indexed example with `torch.no_grad()`."""
    import torch

    model.eval()
    margins = []
    with torch.no_grad():
        for idx in indices:
            ids = torch.tensor([examples[idx]["input_ids"]], dtype=torch.long, device=device)
            logits = _last_token_logits(model, ids).float()
            margin = float((logits[0, yes_id] - logits[0, no_id]).item())
            margins.append(margin)
            del ids, logits
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
    return margins


def _print_val_line(tag, metrics):
    bc = metrics["budget_curve"]
    b25 = bc.get("25%", {})
    b35 = bc.get("35%", {})
    print(
        f"[{tag:<8}] wBCE={metrics['weighted_bce']:.4f} | "
        f"AUROC={metrics['auroc'] or 0:.3f} (w={metrics['weighted_auroc'] or 0:.3f}) | "
        f"r(dQ)={metrics['pearson_dq']:+.3f} r(dN)={metrics['pearson_dnorm']:+.3f} | "
        f"@25%={b25.get('gain_dq', 0):+.4f} (lift {b25.get('lift_dq', 0):+.4f}) | "
        f"@35%={b35.get('gain_dq', 0):+.4f} | "
        f"p>=.5({metrics['fire_at_50']*100:4.1f}%)={metrics['gain_at_50_dq']:+.4f} "
        f"[gfail={metrics['gfail_gain_dq']:+.4f}, all={metrics['always_think_dq']:+.4f}, "
        f"oracle30={metrics['oracle_30_dq']:+.4f}]"
    )


def train_gate_lora(cfg, data_path, out_dir, full_train=False):
    """Trains the single-token YES/NO Gate-LoRA, evaluates Epoch 0 + every epoch on held-out val games,
    saves `best_adapter/`, `last_adapter/`, `thresholds.json`, and `training_report.json`."""
    import torch
    import torch.nn.functional as F
    from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig, get_cosine_schedule_with_warmup

    assert torch.cuda.is_available(), "CUDA GPU is required for Gate-LoRA training"
    os.makedirs(out_dir, exist_ok=True)

    seed = int(cfg["seed"])
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.cuda.manual_seed_all(seed)

    records = load_records(data_path)
    tokenizer = AutoTokenizer.from_pretrained(cfg["base_model"])
    yes_id, no_id = resolve_yes_no_ids(tokenizer, cfg["yes_token"], cfg["no_token"])
    examples, truncated = prepare_examples(records, cfg, tokenizer)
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
        model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=True)
    else:
        model.gradient_checkpointing_enable()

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
    print(f"Model ready in {time.perf_counter() - t0:.1f} s\n")

    val_targets = [examples[i]["target"] for i in val_idx]
    history = []

    # Epoch 0: zero-shot base model baseline (before any LoRA updates)
    best_score = -1e9
    best_epoch = 0
    best_val_margins = None
    best_adapter_dir = os.path.join(out_dir, "best_adapter")
    last_adapter_dir = os.path.join(out_dir, "last_adapter")

    if val_idx:
        m0 = _score_dataset(model, examples, val_idx, yes_id, no_id, device)
        val0 = evaluate_gate_scores(m0, val_targets)
        _print_val_line("epoch 0", val0)
        history.append(dict(epoch=0, train_loss=None, val=val0))
        best_val_margins = m0

    # Optimizer & schedule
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

    # Normalize per-example weights so mean train weight == 1.0 (keeps lr scale invariant to weight clipping)
    mean_train_w = float(np.mean([examples[i]["target"]["weight"] for i in train_idx])) or 1.0
    anchor_w = float(cfg["anchor_ce_weight"])
    rng = random.Random(seed)

    for epoch in range(1, epochs + 1):
        ep_start = time.perf_counter()
        model.train()
        order = list(train_idx)
        rng.shuffle(order)

        optimizer.zero_grad(set_to_none=True)
        running_loss = 0.0
        running_wsum = 0.0
        accum_count = 0

        for step_i, idx in enumerate(order, 1):
            ex = examples[idx]
            tgt = ex["target"]
            ids = torch.tensor([ex["input_ids"]], dtype=torch.long, device=device)
            logits = _last_token_logits(model, ids).float()
            margin = logits[:, yes_id] - logits[:, no_id]

            y_t = torch.tensor([tgt["label"]], dtype=torch.float32, device=device)
            w_norm = tgt["weight"] / mean_train_w
            bce = F.binary_cross_entropy_with_logits(margin, y_t)

            if anchor_w > 0.0:
                tok_target = torch.tensor([yes_id if tgt["label"] > 0.5 else no_id], dtype=torch.long, device=device)
                ce = F.cross_entropy(logits, tok_target)
                ex_loss = w_norm * (bce + anchor_w * ce)
                del tok_target, ce
            else:
                ex_loss = w_norm * bce

            # Scale loss by effective batch size in this accumulation bucket
            bucket_size = min(grad_accum, len(order) - ((step_i - 1) // grad_accum) * grad_accum)
            (ex_loss / bucket_size).backward()

            running_loss += float(ex_loss.item())
            running_wsum += w_norm
            accum_count += 1
            del ids, logits, margin, y_t, bce, ex_loss

            if accum_count == bucket_size:
                torch.nn.utils.clip_grad_norm_(trainable_params, float(cfg["max_grad_norm"]))
                optimizer.step()
                scheduler.step()
                optimizer.zero_grad(set_to_none=True)
                accum_count = 0

        if torch.cuda.is_available():
            torch.cuda.empty_cache()

        avg_loss = running_loss / max(running_wsum, 1e-8)
        ep_sec = time.perf_counter() - ep_start

        if val_idx:
            val_margins = _score_dataset(model, examples, val_idx, yes_id, no_id, device)
            val_metrics = evaluate_gate_scores(val_margins, val_targets)
            _print_val_line(f"epoch {epoch}", val_metrics)
            print(f"           train_loss={avg_loss:.4f} ({ep_sec:.0f} s)")
            history.append(dict(epoch=epoch, train_loss=round(avg_loss, 5), seconds=round(ep_sec, 1), val=val_metrics))

            # Select best checkpoint by weighted AUROC + small tie-breaker on @25% budget gain
            w_auc = val_metrics["weighted_auroc"]
            b25_gain = val_metrics["budget_curve"].get("25%", {}).get("gain_dq", 0.0)
            score = (w_auc if w_auc is not None else -val_metrics["weighted_bce"]) + 0.5 * b25_gain
            if score > best_score:
                best_score = score
                best_epoch = epoch
                best_val_margins = val_margins
                model.save_pretrained(best_adapter_dir)
                save_gate_meta(
                    best_adapter_dir,
                    prompt_version=cfg["prompt_version"],
                    max_prompt_chars=cfg["max_prompt_chars"],
                    yes_token=cfg["yes_token"],
                    no_token=cfg["no_token"],
                )
        else:
            print(f"[epoch {epoch}] train_loss={avg_loss:.4f} ({ep_sec:.0f} s)")
            history.append(dict(epoch=epoch, train_loss=round(avg_loss, 5), seconds=round(ep_sec, 1), val=None))

    model.save_pretrained(last_adapter_dir)
    save_gate_meta(
        last_adapter_dir,
        prompt_version=cfg["prompt_version"],
        max_prompt_chars=cfg["max_prompt_chars"],
        yes_token=cfg["yes_token"],
        no_token=cfg["no_token"],
    )
    if not val_idx:
        model.save_pretrained(best_adapter_dir)
        save_gate_meta(
            best_adapter_dir,
            prompt_version=cfg["prompt_version"],
            max_prompt_chars=cfg["max_prompt_chars"],
            yes_token=cfg["yes_token"],
            no_token=cfg["no_token"],
        )
        best_epoch = epochs

    # Per-source validation breakdown (e.g. Round 0 vs Round 2 DAgger val slices)
    val_by_source = {}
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

    thresholds = calibrate_thresholds(best_val_margins) if best_val_margins is not None else None
    if thresholds:
        with open(os.path.join(out_dir, "thresholds.json"), "w") as f:
            json.dump(thresholds, f, indent=2)
        print(f"\nBest checkpoint: epoch {best_epoch} -> {best_adapter_dir}")
        print("Calibrated validation thresholds (suggested vLLM modes):")
        for k, v in thresholds.items():
            print(f"  {k:<10}: p >= {v['prob_threshold']:.4f} -> {v['suggested_mode']} "
                  f"(val fire={v['actual_val_fire']*100:.1f}%)")

    if best_val_margins is not None:
        val_preds = [
            dict(
                state_id=t["state_id"],
                game_key=t["game_key"],
                source=examples[i]["source"],
                margin=round(float(m), 4),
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
        yes_id=yes_id,
        no_id=no_id,
        best_epoch=best_epoch,
        best_adapter_dir=best_adapter_dir,
        last_adapter_dir=last_adapter_dir,
        thresholds=thresholds,
        val_by_source=val_by_source,
        history=history,
    )
    with open(os.path.join(out_dir, "training_report.json"), "w") as f:
        json.dump(report, f, indent=2)

    # Explicitly free GPU memory so the caller (e.g. notebook) can cleanly load vLLM next
    del model, optimizer, scheduler, trainable_params
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.synchronize()
        torch.cuda.empty_cache()

    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("config", help="YAML training config (e.g. rl_configs/round1_gate_lora_8b.yaml)")
    parser.add_argument("--data", nargs="+", required=True,
                        help="One or more counterfactual .jsonl files or folders (e.g. round0 + round2 DAgger)")
    parser.add_argument("--out", default="results_round1/gate_lora_r1", help="Output folder for adapter and reports")
    parser.add_argument("--dry-run", action="store_true", help="Inspect split, prompts, and label balance without GPU")
    parser.add_argument("--full-train", action="store_true", help="Train on all games (no validation split)")
    args = parser.parse_args()

    cfg = load_train_config(args.config)
    data_arg = args.data[0] if len(args.data) == 1 else args.data
    if args.dry_run:
        dry_run_summary(cfg, data_arg, full_train=args.full_train)
    else:
        train_gate_lora(cfg, data_arg, args.out, full_train=args.full_train)


if __name__ == "__main__":
    main()
