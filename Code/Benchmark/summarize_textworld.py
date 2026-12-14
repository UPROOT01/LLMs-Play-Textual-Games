"""Summarize all TextWorld benchmark results (simple, coin_collector, treasure_hunter, cooking)
as clean Markdown tables. Dependency-free (stdlib only) and deduplicated across results folders.

Usage:
    python summarize_textworld.py
    python summarize_textworld.py --game coin_collector treasure_hunter
    python summarize_textworld.py --out textworld_summary.md
"""
import argparse
import json
import os
from collections import defaultdict

TEXTWORLD_GAMES = ("simple", "coin_collector", "treasure_hunter", "cooking")
DEFAULT_FOLDERS = ("results", "results_cooking100/baselines", "results_ood_treasure_hunter/baselines")
MODE_ORDER = ("0", "r4", "r10", "er4", "er10", "lr4", "lsr4", "grand25", "lgrand25", "grand50",
              "gfail", "lgfail", "gfailidle4", "gfailstuck4", "e1")


def load_records(folders, games):
    seen = set()
    grouped = defaultdict(list)
    for folder in folders:
        if not os.path.isdir(folder):
            continue
        for root, _, files in os.walk(folder):
            for name in sorted(files):
                if not name.endswith(".json"):
                    continue
                path = os.path.join(root, name)
                try:
                    with open(path) as f:
                        rec = json.load(f)
                except Exception:
                    continue
                game = rec.get("game")
                if game not in games:
                    continue
                key = (rec.get("model"), game, rec.get("prompt"), str(rec.get("mode")), rec.get("level"), rec.get("seed"))
                if key in seen:
                    continue
                seen.add(key)
                grouped[(game, rec["model"], rec["prompt"], str(rec["mode"]))].append(rec)
    return grouped


def mode_rank(mode):
    return (MODE_ORDER.index(mode), mode) if mode in MODE_ORDER else (len(MODE_ORDER), mode)


def format_markdown(grouped, games):
    lines = ["# TextWorld Multi-Game Results Summary", ""]
    for game in games:
        keys = [k for k in grouped if k[0] == game]
        if not keys:
            continue
        keys.sort(key=lambda k: (k[1], k[2], mode_rank(k[3])))
        lines.append(f"## {game}")
        lines.append("")
        lines.append("| Model | Prompt | Mode | n | Levels | Seeds | Score | Win% | Loop% | Gen Tok | Thk Tok | capN% |")
        lines.append("|---|---|---|---:|---|---|---:|---:|---:|---:|---:|---:|")
        for _, model, prompt, mode in keys:
            recs = grouped[(game, model, prompt, mode)]
            n = len(recs)
            levels = sorted({r["level"] for r in recs if r.get("level") is not None})
            lvl_str = ",".join(str(x) for x in levels) if levels else "—"
            seeds = sorted({r["seed"] for r in recs if r.get("seed") is not None})
            seed_str = f"{seeds[0]}-{seeds[-1]}" if seeds else "—"
            score = sum(r.get("norm_score", 0.0) for r in recs) / n
            wins = sum(1 for r in recs if r.get("max_score", 0) > 0 and r.get("score") == r.get("max_score"))
            loops = sum(1 for r in recs if r.get("loop_stopped"))
            gt = [r["tokens"]["generated"] for r in recs if r.get("tokens") and r["tokens"].get("generated") is not None]
            tt = [r["tokens"]["generated_thinking"] for r in recs if r.get("tokens") and r["tokens"].get("generated_thinking") is not None]
            cap_n = sum(((r.get("tokens") or {}).get("capped_normal_turns") or 0) for r in recs)
            tot_n = sum(((r.get("tokens") or {}).get("normal_turns") or 0) for r in recs)
            gt_s = f"{sum(gt) / len(gt) / 1000:.1f}k" if gt else "—"
            tt_s = f"{sum(tt) / len(tt) / 1000:.1f}k" if tt else "—"
            cap_s = f"{cap_n / tot_n * 100:.1f}%" if tot_n > 0 else "—"
            short_model = model.split("/")[-1]
            lines.append(
                f"| `{short_model}` | `{prompt}` | `{mode}` | {n} | {lvl_str} | {seed_str} | "
                f"{score:.3f} | {wins / n * 100:.0f}% | {loops / n * 100:.0f}% | {gt_s} | {tt_s} | {cap_s} |"
            )
        lines.append("")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--folders", nargs="+", default=list(DEFAULT_FOLDERS),
                        help="Result folders to read (first folder wins on duplicate games)")
    parser.add_argument("--game", nargs="+", default=list(TEXTWORLD_GAMES),
                        help="TextWorld games to include")
    parser.add_argument("--out", default=None, help="Optional path to write the Markdown table")
    args = parser.parse_args()

    grouped = load_records(args.folders, tuple(args.game))
    md = format_markdown(grouped, tuple(args.game))
    if args.out:
        with open(args.out, "w") as f:
            f.write(md + "\n")
        print(f"Wrote {args.out}")
    else:
        print(md)


if __name__ == "__main__":
    main()
