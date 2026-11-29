"""Offline diagnostic analysis for Round 0 counterfactual rollouts (no GPU / no TextWorld required).

Reads <out>/round0_states.jsonl (or <out>/states/*.json) and answers the key Go/No-Go question
before training a Gate-LoRA:
  1. Overall DeltaQ = E[R_think - R_skip] and its decomposition (score progress, deaths avoided, wins, tokens).
  2. Signal vs. noise: leave-one-out cross-validated Oracle vs. Random gate across thinking budgets
     (removes winner's-curse selection bias from noisy rollouts) + split-rollout correlation.
  3. Heuristic baselines on the exact same states (gfail, gfailstuck, since>=4, cookbook).
  4. Conditional DeltaQ breakdown across observable state features.
  5. Qualitative top/bottom states for manual inspection.

Usage:
    python analyze_round0.py results_round0
    python analyze_round0.py results_round0 --death-penalty 0.5 --win-bonus 0.25 --lambda-think 0.02
"""
import argparse
import json
import math
import os
import random
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from counterfactual import branch_return


def load_states(path):
    """Loads state records from a round0 output folder or a direct .jsonl file."""
    if os.path.isfile(path):
        with open(path) as f:
            return [json.loads(line) for line in f if line.strip()]
    jsonl = os.path.join(path, "round0_states.jsonl")
    if os.path.isfile(jsonl):
        with open(jsonl) as f:
            return [json.loads(line) for line in f if line.strip()]
    states_dir = os.path.join(path, "states")
    if os.path.isdir(states_dir):
        records = []
        for name in sorted(os.listdir(states_dir)):
            if name.endswith(".json"):
                with open(os.path.join(states_dir, name)) as f:
                    records.append(json.load(f))
        return records
    raise FileNotFoundError(f"no round0_states.jsonl or states/ found in {path}")


def _mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def _quantile(xs, q):
    if not xs:
        return 0.0
    s = sorted(xs)
    idx = q * (len(s) - 1)
    lo = int(math.floor(idx))
    hi = min(len(s) - 1, lo + 1)
    frac = idx - lo
    return s[lo] * (1 - frac) + s[hi] * frac


def _pearson(xs, ys):
    n = len(xs)
    if n < 2:
        return float("nan")
    mx, my = _mean(xs), _mean(ys)
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx <= 0 or vy <= 0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / math.sqrt(vx * vy)


def _bootstrap_ci(xs, n_boot=2000, seed=46):
    if not xs:
        return (0.0, 0.0)
    rng = random.Random(seed)
    n = len(xs)
    means = sorted(_mean([xs[rng.randrange(n)] for _ in range(n)]) for _ in range(n_boot))
    return _quantile(means, 0.025), _quantile(means, 0.975)


def _paired_p_value(diffs):
    """Two-sided p-value that mean/median diff != 0 (scipy Wilcoxon if available, else sign-flip permutation)."""
    nz = [d for d in diffs if abs(d) > 1e-12]
    if not nz:
        return 1.0, "no_nonzero"
    try:
        from scipy.stats import wilcoxon
        res = wilcoxon(nz)
        return float(res.pvalue), "wilcoxon"
    except Exception:
        rng = random.Random(46)
        obs = abs(_mean(diffs))
        n_perm = 4000
        ge = 0
        for _ in range(n_perm):
            m = abs(_mean([d if rng.random() < 0.5 else -d for d in diffs]))
            if m >= obs - 1e-12:
                ge += 1
        return (ge + 1) / (n_perm + 1), "sign_perm"


def eval_state(rec, win_bonus, death_penalty, lambda_think=0.0, lambda_ktok=0.0):
    """Per-rollout and mean DeltaQ metrics for one state record under custom reward weights."""
    think_b = rec["think"]
    skip_b = rec["skip"]
    r_think = [
        branch_return(b, win_bonus, death_penalty)
        - lambda_think
        - lambda_ktok * (b["tokens_think"] / 1000.0)
        for b in think_b
    ]
    r_skip = [branch_return(b, win_bonus, death_penalty) for b in skip_b]
    k = min(len(r_think), len(r_skip))
    # Paired per-rollout differences for LOO cross-validated oracle
    per_rollout_dq = [r_think[i] - r_skip[i] for i in range(k)]
    return dict(
        state_id=rec["state_id"],
        rec=rec,
        r_think=r_think,
        r_skip=r_skip,
        per_rollout_dq=per_rollout_dq,
        delta_q=_mean(r_think) - _mean(r_skip),
        delta_norm_t=_mean([b["delta_norm_score"] for b in think_b]),
        delta_norm_s=_mean([b["delta_norm_score"] for b in skip_b]),
        delta_norm_adv=_mean([b["delta_norm_score"] for b in think_b]) - _mean([b["delta_norm_score"] for b in skip_b]),
        delta_score_adv=_mean([b["delta_score"] for b in think_b]) - _mean([b["delta_score"] for b in skip_b]),
        loss_t=_mean([1.0 if b["lost"] else 0.0 for b in think_b]),
        loss_s=_mean([1.0 if b["lost"] else 0.0 for b in skip_b]),
        loss_avoided=_mean([1.0 if b["lost"] else 0.0 for b in skip_b]) - _mean([1.0 if b["lost"] else 0.0 for b in think_b]),
        win_t=_mean([1.0 if b["won"] else 0.0 for b in think_b]),
        win_s=_mean([1.0 if b["won"] else 0.0 for b in skip_b]),
        win_gain=_mean([1.0 if b["won"] else 0.0 for b in think_b]) - _mean([1.0 if b["won"] else 0.0 for b in skip_b]),
        rej_t=_mean([1.0 if b["first_rejected"] else 0.0 for b in think_b]),
        rej_s=_mean([1.0 if b["first_rejected"] else 0.0 for b in skip_b]),
        think_tokens=_mean([b["tokens_think"] for b in think_b]),
        extra_tokens=_mean([b["tokens_generated"] for b in think_b]) - _mean([b["tokens_generated"] for b in skip_b]),
        capped_t=_mean([1.0 if b["capped"] else 0.0 for b in think_b]),
        empty_t=_mean([1.0 if b["empty_reasoning"] else 0.0 for b in think_b]),
    )


def oracle_headroom(evaluated, budgets=(0.10, 0.20, 0.25, 0.30, 0.50, 1.00)):
    """Compares Random, In-sample Oracle, and Leave-One-Out Cross-Validated Oracle at each budget p.

    Returns list of dicts with:
      - budget: fraction of states on which the gate fires
      - random_gain: expected per-state DeltaQ gain (= budget * mean(DeltaQ))
      - insample_gain: per-state gain if selecting top-p states by all-rollout DeltaQ (optimistic)
      - cv_oracle_gain: per-state gain when ranking on K-1 rollouts and evaluating on held-out rollout j
        (unbiased for rollout noise; requires K >= 2)
      - cv_selected_mean_dq: mean DeltaQ ON the selected top-p states (held-out rollout)
      - cv_skipped_mean_dq: mean DeltaQ ON the skipped (1-p) states (held-out rollout)
    """
    n = len(evaluated)
    if n == 0:
        return []
    mean_all = _mean([e["delta_q"] for e in evaluated])
    k = min(len(e["per_rollout_dq"]) for e in evaluated)
    rows = []
    for p in budgets:
        m = max(1, min(n, int(round(p * n))))
        # In-sample oracle
        ordered = sorted(evaluated, key=lambda e: e["delta_q"], reverse=True)
        insample_gain = sum(e["delta_q"] for e in ordered[:m]) / n
        # Cross-validated LOO oracle
        if k >= 2:
            fold_gains, fold_sel, fold_skip = [], [], []
            for hold in range(k):
                scored = []
                for e in evaluated:
                    train_vals = [e["per_rollout_dq"][j] for j in range(k) if j != hold]
                    test_val = e["per_rollout_dq"][hold]
                    scored.append((_mean(train_vals), test_val))
                scored.sort(key=lambda pair: pair[0], reverse=True)
                sel_test = [pair[1] for pair in scored[:m]]
                skip_test = [pair[1] for pair in scored[m:]]
                fold_gains.append(sum(sel_test) / n)
                fold_sel.append(_mean(sel_test))
                fold_skip.append(_mean(skip_test) if skip_test else 0.0)
            cv_gain = _mean(fold_gains)
            cv_sel = _mean(fold_sel)
            cv_skip = _mean(fold_skip)
        else:
            cv_gain = cv_sel = cv_skip = float("nan")
        rows.append(dict(
            budget=p,
            n_selected=m,
            random_gain=p * mean_all,
            insample_gain=insample_gain,
            cv_oracle_gain=cv_gain,
            cv_selected_mean_dq=cv_sel,
            cv_skipped_mean_dq=cv_skip,
        ))
    return rows


def split_reliability(evaluated):
    """Mean Pearson correlation of DeltaQ between rollouts i and j across states (measures state-level signal)."""
    k = min((len(e["per_rollout_dq"]) for e in evaluated), default=0)
    if k < 2 or len(evaluated) < 3:
        return dict(k=k, pairwise_r=float("nan"), loo_r=float("nan"))
    pair_rs = []
    for i in range(k):
        for j in range(i + 1, k):
            xs = [e["per_rollout_dq"][i] for e in evaluated]
            ys = [e["per_rollout_dq"][j] for e in evaluated]
            pair_rs.append(_pearson(xs, ys))
    loo_rs = []
    for hold in range(k):
        xs = [_mean([e["per_rollout_dq"][j] for j in range(k) if j != hold]) for e in evaluated]
        ys = [e["per_rollout_dq"][hold] for e in evaluated]
        loo_rs.append(_pearson(xs, ys))
    return dict(k=k, pairwise_r=_mean(pair_rs), loo_r=_mean(loo_rs))


def feature_buckets(rec):
    """Returns dict of feature_name -> bucket_label for conditional DeltaQ analysis."""
    slt = rec.get("since_last_think")
    if slt is None:
        slt_b = "never"
    elif slt == 1:
        slt_b = "1"
    elif slt == 2:
        slt_b = "2"
    elif slt == 3:
        slt_b = "3"
    else:
        slt_b = "4+"

    tss = rec.get("turns_since_score", 0)
    tss_b = "0-1" if tss <= 1 else ("2-4" if tss <= 4 else "5+")

    t = rec.get("turn", 0)
    if t == 0:
        phase = "0 (start)"
    elif t <= 5:
        phase = "1-5 (early)"
    elif t <= 15:
        phase = "6-15 (mid)"
    else:
        phase = "16+ (late)"

    return {
        "last_rejected": str(bool(rec.get("last_rejected"))),
        "stuck": str(bool(rec.get("stuck"))),
        "just_read_cookbook": str(bool(rec.get("just_read_cookbook"))),
        "saw_cookbook": str(bool(rec.get("saw_cookbook"))),
        "has_kept_reasoning": str(bool(rec.get("has_kept_reasoning"))),
        "since_last_think": slt_b,
        "turns_since_score": tss_b,
        "turn_phase": phase,
        "in_kitchen": str(bool(rec.get("in_kitchen"))),
        "level": f"level{rec.get('level')}",
    }


def heuristic_baselines(evaluated):
    """Evaluates simple rule-based gates on the exact same Round 0 states."""
    rules = [
        ("gfail (last_rejected)", lambda r: bool(r.get("last_rejected"))),
        ("gfailstuck4", lambda r: bool(r.get("last_rejected")) or bool(r.get("stuck"))),
        ("just_read_cookbook", lambda r: bool(r.get("just_read_cookbook"))),
        ("no_kept_reasoning", lambda r: not bool(r.get("has_kept_reasoning"))),
        ("since>=4 or never", lambda r: r.get("since_last_think") is None or r.get("since_last_think") >= 4),
        ("fail | stuck | cookbook", lambda r: bool(r.get("last_rejected")) or bool(r.get("stuck")) or bool(r.get("just_read_cookbook"))),
        ("turns_since_score>=5", lambda r: r.get("turns_since_score", 0) >= 5),
    ]
    n = len(evaluated)
    mean_all = _mean([e["delta_q"] for e in evaluated])
    out = []
    for name, fn in rules:
        sel = [e for e in evaluated if fn(e["rec"])]
        rate = len(sel) / n if n else 0.0
        gain = sum(e["delta_q"] for e in sel) / n if n else 0.0
        sel_mean = _mean([e["delta_q"] for e in sel])
        out.append(dict(
            name=name,
            fire_rate=rate,
            n_fired=len(sel),
            selected_mean_dq=sel_mean,
            per_state_gain=gain,
            random_at_same_rate=rate * mean_all,
            lift_over_random=gain - rate * mean_all,
        ))
    return out


def analyze(records, win_bonus=0.25, death_penalty=0.50, lambda_think=0.0, lambda_ktok=0.0):
    evaluated = [eval_state(r, win_bonus, death_penalty, lambda_think, lambda_ktok) for r in records]
    dqs = [e["delta_q"] for e in evaluated]
    ci_lo, ci_hi = _bootstrap_ci(dqs)
    pval, pmethod = _paired_p_value(dqs)
    games = {(r["level"], r["seed"]): (r.get("base_game_score", 0), r.get("base_game_max_score", 1),
                                       r.get("base_game_won", False), r.get("base_game_lost", False))
             for r in records}
    overall = dict(
        n_states=len(evaluated),
        n_games=len(games),
        k=min((len(e["per_rollout_dq"]) for e in evaluated), default=0),
        horizon=records[0]["horizon"] if records else 0,
        model=records[0]["model"] if records else None,
        prompt=records[0]["prompt"] if records else None,
        base_mode=records[0]["base_mode"] if records else None,
        keep=records[0]["keep"] if records else None,
        win_bonus=win_bonus,
        death_penalty=death_penalty,
        lambda_think=lambda_think,
        lambda_ktok=lambda_ktok,
        mean_dq=_mean(dqs),
        median_dq=_quantile(dqs, 0.5),
        std_dq=statistics.stdev(dqs) if len(dqs) > 1 else 0.0,
        q25_dq=_quantile(dqs, 0.25),
        q75_dq=_quantile(dqs, 0.75),
        ci95_dq=[ci_lo, ci_hi],
        p_value=pval,
        p_method=pmethod,
        frac_pos=_mean([1.0 if d > 1e-9 else 0.0 for d in dqs]),
        frac_neg=_mean([1.0 if d < -1e-9 else 0.0 for d in dqs]),
        frac_tie=_mean([1.0 if abs(d) <= 1e-9 else 0.0 for d in dqs]),
        mean_delta_norm_think=_mean([e["delta_norm_t"] for e in evaluated]),
        mean_delta_norm_skip=_mean([e["delta_norm_s"] for e in evaluated]),
        mean_delta_norm_adv=_mean([e["delta_norm_adv"] for e in evaluated]),
        mean_delta_score_adv=_mean([e["delta_score_adv"] for e in evaluated]),
        loss_rate_think=_mean([e["loss_t"] for e in evaluated]),
        loss_rate_skip=_mean([e["loss_s"] for e in evaluated]),
        loss_avoided=_mean([e["loss_avoided"] for e in evaluated]),
        win_rate_think=_mean([e["win_t"] for e in evaluated]),
        win_rate_skip=_mean([e["win_s"] for e in evaluated]),
        win_gain=_mean([e["win_gain"] for e in evaluated]),
        first_rejected_think=_mean([e["rej_t"] for e in evaluated]),
        first_rejected_skip=_mean([e["rej_s"] for e in evaluated]),
        mean_think_tokens=_mean([e["think_tokens"] for e in evaluated]),
        mean_extra_tokens=_mean([e["extra_tokens"] for e in evaluated]),
        capped_think_rate=_mean([e["capped_t"] for e in evaluated]),
        empty_think_rate=_mean([e["empty_t"] for e in evaluated]),
    )

    # Feature breakdown
    by_feature = {}
    for e in evaluated:
        buckets = feature_buckets(e["rec"])
        for fname, bval in buckets.items():
            by_feature.setdefault(fname, {}).setdefault(bval, []).append(e)
    feature_summary = {}
    for fname, groups in by_feature.items():
        feature_summary[fname] = {
            bval: dict(
                n=len(items),
                mean_dq=_mean([x["delta_q"] for x in items]),
                frac_pos=_mean([1.0 if x["delta_q"] > 1e-9 else 0.0 for x in items]),
                delta_norm_adv=_mean([x["delta_norm_adv"] for x in items]),
                loss_avoided=_mean([x["loss_avoided"] for x in items]),
                think_tokens=_mean([x["think_tokens"] for x in items]),
            )
            for bval, items in sorted(groups.items())
        }

    headroom = oracle_headroom(evaluated)
    reliability = split_reliability(evaluated)
    heuristics = heuristic_baselines(evaluated)

    ordered = sorted(evaluated, key=lambda e: e["delta_q"], reverse=True)
    def _brief(e):
        r = e["rec"]
        return dict(
            state_id=e["state_id"],
            turn=r["turn"],
            score=f"{r['score']}/{r['max_score']}",
            delta_q=round(e["delta_q"], 4),
            delta_norm_adv=round(e["delta_norm_adv"], 4),
            loss_avoided=round(e["loss_avoided"], 3),
            last_rejected=r.get("last_rejected"),
            since_last_think=r.get("since_last_think"),
            just_read_cookbook=r.get("just_read_cookbook"),
            think_cmds=[b["first_command"] for b in r["think"]],
            skip_cmds=[b["first_command"] for b in r["skip"]],
            obs_head=r.get("clean_obs", "").replace("\n", " ")[:140],
        )

    return dict(
        overall=overall,
        reliability=reliability,
        headroom=headroom,
        heuristics=heuristics,
        features=feature_summary,
        top5=[_brief(e) for e in ordered[:5]],
        bottom5=[_brief(e) for e in ordered[-5:][::-1]],
    )


def print_report(rep):
    o = rep["overall"]
    r = rep["reliability"]
    print("=" * 88)
    print(f"ROUND 0 COUNTERFACTUAL DIAGNOSTIC | {o['model']} | {o['prompt']} | base={o['base_mode']} keep={o['keep']}")
    print(f"States: {o['n_states']} across {o['n_games']} games (K={o['k']} per arm, H={o['horizon']} steps)")
    print(f"Reward: delta_norm + {o['win_bonus']}*won - {o['death_penalty']}*lost"
          + (f" - {o['lambda_think']}*think" if o["lambda_think"] else "")
          + (f" - {o['lambda_ktok']}*ktok" if o["lambda_ktok"] else ""))
    print("=" * 88)
    print(f"DeltaQ: mean={o['mean_dq']:+.4f} (95% CI [{o['ci95_dq'][0]:+.4f}, {o['ci95_dq'][1]:+.4f}], "
          f"p={o['p_value']:.4g} [{o['p_method']}])")
    print(f"        median={o['median_dq']:+.4f}, std={o['std_dq']:.4f}, IQR=[{o['q25_dq']:+.4f}, {o['q75_dq']:+.4f}]")
    print(f"        pos={o['frac_pos']:.1%} | tie={o['frac_tie']:.1%} | neg={o['frac_neg']:.1%}")
    print("-" * 88)
    print("Outcome decomposition (THINK vs SKIP over H steps):")
    print(f"  norm_score progress : THINK {o['mean_delta_norm_think']:+.4f} vs SKIP {o['mean_delta_norm_skip']:+.4f} "
          f"(adv {o['mean_delta_norm_adv']:+.4f}, raw pts {o['mean_delta_score_adv']:+.3f})")
    print(f"  death (lost) rate   : THINK {o['loss_rate_think']:6.1%} vs SKIP {o['loss_rate_skip']:6.1%} "
          f"(avoided {o['loss_avoided']:+.1%})")
    print(f"  win rate            : THINK {o['win_rate_think']:6.1%} vs SKIP {o['win_rate_skip']:6.1%} "
          f"(gain {o['win_gain']:+.1%})")
    print(f"  1st-cmd rejected    : THINK {o['first_rejected_think']:6.1%} vs SKIP {o['first_rejected_skip']:6.1%}")
    print(f"  cost                : {o['mean_think_tokens']:.0f} think tok/turn "
          f"(+{o['mean_extra_tokens']:.0f} extra/branch; capped {o['capped_think_rate']:.1%}, empty {o['empty_think_rate']:.1%})")
    print("-" * 88)
    print(f"Signal-to-Noise (across K={r['k']} independent rollouts per state):")
    print(f"  pairwise rollout r = {r['pairwise_r']:+.3f} | leave-one-out r = {r['loo_r']:+.3f}")
    print(f"  {'budget':>7} {'random':>10} {'CV-oracle':>11} {'in-sample':>11} {'CV sel dQ':>11} {'CV skip dQ':>11}")
    for row in rep["headroom"]:
        print(f"  {row['budget']:6.0%} {row['random_gain']:+10.4f} {row['cv_oracle_gain']:+11.4f} "
              f"{row['insample_gain']:+11.4f} {row['cv_selected_mean_dq']:+11.4f} {row['cv_skipped_mean_dq']:+11.4f}")
    print("-" * 88)
    print("Rule-based heuristics on the exact same states:")
    print(f"  {'heuristic':<26} {'fire%':>7} {'sel dQ':>9} {'gain':>9} {'rand':>9} {'lift':>9}")
    for h in rep["heuristics"]:
        print(f"  {h['name']:<26} {h['fire_rate']:6.1%} {h['selected_mean_dq']:+9.4f} "
              f"{h['per_state_gain']:+9.4f} {h['random_at_same_rate']:+9.4f} {h['lift_over_random']:+9.4f}")
    print("-" * 88)
    print("Conditional DeltaQ by observable state features:")
    for fname, groups in rep["features"].items():
        print(f"  [{fname}]")
        for bval, s in groups.items():
            print(f"    {bval:<16} n={s['n']:>4}  dQ={s['mean_dq']:+.4f}  pos={s['frac_pos']:5.1%}  "
                  f"dNorm={s['delta_norm_adv']:+.4f}  lossAvoid={s['loss_avoided']:+.1%}  tok={s['think_tokens']:.0f}")
    print("-" * 88)
    print("Top 5 highest-DeltaQ states:")
    for item in rep["top5"]:
        print(f"  {item['state_id']:<18} dQ={item['delta_q']:+.3f} dNorm={item['delta_norm_adv']:+.3f} "
              f"lossAv={item['loss_avoided']:+.2f} rej={item['last_rejected']} slt={item['since_last_think']}")
        print(f"    THINK={item['think_cmds']}  SKIP={item['skip_cmds']}")
        print(f"    obs: {item['obs_head']}")
    print("Bottom 5 lowest-DeltaQ states:")
    for item in rep["bottom5"]:
        print(f"  {item['state_id']:<18} dQ={item['delta_q']:+.3f} dNorm={item['delta_norm_adv']:+.3f} "
              f"lossAv={item['loss_avoided']:+.2f} rej={item['last_rejected']} slt={item['since_last_think']}")
        print(f"    THINK={item['think_cmds']}  SKIP={item['skip_cmds']}")
        print(f"    obs: {item['obs_head']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("path", help="Round 0 output directory or round0_states.jsonl file")
    parser.add_argument("--win-bonus", type=float, default=0.25)
    parser.add_argument("--death-penalty", type=float, default=0.50)
    parser.add_argument("--lambda-think", type=float, default=0.0, help="per-thinking-turn cost penalty")
    parser.add_argument("--lambda-ktok", type=float, default=0.0, help="per-1k-thinking-tokens cost penalty")
    parser.add_argument("--out-json", help="optional path to save structured JSON report")
    args = parser.parse_args()

    records = load_states(args.path)
    rep = analyze(records, win_bonus=args.win_bonus, death_penalty=args.death_penalty,
                  lambda_think=args.lambda_think, lambda_ktok=args.lambda_ktok)
    print_report(rep)
    out_json = args.out_json or (os.path.join(args.path, "round0_report.json") if os.path.isdir(args.path) else None)
    if out_json:
        with open(out_json, "w") as f:
            json.dump(rep, f, indent=2)
        print(f"\nSaved report to {out_json}")


if __name__ == "__main__":
    main()
