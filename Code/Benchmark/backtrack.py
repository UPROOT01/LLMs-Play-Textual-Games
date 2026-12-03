"""Round 2.5 — Hindsight Counterfactual Backtracking for Textual Games.

Fixes the short-horizon (H=5) myopia of local counterfactuals by performing full-episode
hindsight backtracking on looped / stalled games using the current Gate-LoRA policy as
the continuation policy:

  1. Wave-batched Base Collection:
     Play `wave_size` training games under `base_mode` (e.g. `lglora35` with Round 2's adapter)
     so their token prefixes are immediately hot in vLLM's Automatic Prefix Cache.
  2. Target Selection:
     Select games that hit a loop (`loop_stopped=True`) or stalled with 0 score (`score==0`,
     `steps>=20`) — configurable via `target_mode`.
  3. Round 0 (Loop-Entry Probe — resolves most wandering/stuck loops in 1 round):
     Jump straight to `t_loop_start` (the entry into the loop, NOT turn T-1) and run `K`
     parallel full-episode continuations forcing `THINK` at step 0, then continuing under
     `continuation_mode` (default: same `lglora35`). All target games in the wave are batched
     together in one `Engine.play()` call.
  4. Rounds 1..M (Batched Binary Search — for irreversible earlier mistakes):
     For games NOT rescued at `t_loop_start`, run parallel binary search over
     `skip_turns = [t < t_loop_start where not base_think]` to find the *latest* turn `t*`
     where flipping `SKIP -> THINK` rescues the episode (improves final `norm_score` by at
     least `min_rescue_gain` or converts a non-win into a win).
  5. Clean Label Filtering (no poisoned `NO` labels):
     - Rescued `t*`: emitted as a full-episode counterfactual record (`round25_states.jsonl`),
       100% schema-compatible with `train_gate_lora.py`.
     - Too-late `FAIL` probes (`t > t*`) and unrescuable games: DROPPED cleanly.
     - Optional symmetric pruning (`prune_wins: true`): on high-scoring games, ablates
       `THINK -> SKIP` on sampled thinking turns; if score does not drop, emits a `NO` record.

Usage:
    python backtrack.py rl_configs/round25_backtrack_cooking_8b.yaml --dry-run
    # Fast pilot (~5-8 min): stop after backtracking at most 8 looped/stalled games
    python backtrack.py rl_configs/round25_backtrack_cooking_8b.yaml --out results_round25_pilot --max-backtrack-games 8
    # Full Round 2.5 run (levels 2,4,6,8; seeds 1-20)
    python backtrack.py rl_configs/round25_backtrack_cooking_8b.yaml --out results_round25
"""
import argparse
import json
import os
import random
import sys
import time
from datetime import datetime, timezone

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import counterfactual as cf
import engine as engine_mod
from agent import SelfEvalAgent, parse_mode
from gate import TEXTUAL_GATES, parse_gate
from profiles import model_settings
from records import game_path

DEFAULTS = dict(
    model="Qwen/Qwen3-8B-FP8",
    prompt="CoT+strictnothink",
    base_mode="lglora35",
    continuation_mode=None,      # defaults to base_mode
    keep="previous",
    lora_path=None,
    game="cooking",
    levels=[2, 4, 6, 8],
    seeds="1-20",
    max_steps=100,
    loop_window=20,
    loop_max_distinct=2,
    wave_size=40,                # base games per wave so binary search batches ~10-12 targets on GPU
    target_mode="loop_and_stall",  # "loop_and_stall" | "loop_only" | "all_failed"
    max_base_norm=0.80,          # skip near-complete games (e.g. 0.82 loop) that burn bsearch with tiny headroom
    k=2,                         # parallel rescue rollouts per probe
    min_rescue_gain=0.15,        # min final norm_score improvement over original game to count as rescued
    max_search_rounds=5,         # max binary search rounds after Round 0 (t_loop_start)
    prune_wins=False,            # optional symmetric THINK->SKIP pruning on winning/high-scoring games
    prune_min_norm=0.75,
    prune_turns_per_game=2,
    prune_max_drop=0.02,
    output_jsonl="round25_states.jsonl",
    state_id_prefix="r25-",
    win_bonus=0.25,
    death_penalty=0.50,
    thought_preview_chars=500,
    seed=48,
)


def load_config(path=None, overrides=None):
    cfg = dict(DEFAULTS)
    if path is not None:
        with open(path) as f:
            loaded = yaml.safe_load(f) or {}
        cfg.update(loaded)
    if overrides:
        for key, value in overrides.items():
            if value is not None:
                cfg[key] = value
    cfg["base_mode"] = str(cfg["base_mode"])
    cfg["continuation_mode"] = str(cfg["continuation_mode"] or cfg["base_mode"])
    seeds = cfg["seeds"]
    if isinstance(seeds, str):
        if "-" in seeds and "," not in seeds:
            first, last = (int(x) for x in seeds.split("-"))
            seeds = list(range(first, last + 1))
        else:
            seeds = [int(x) for x in seeds.split(",")]
    cfg["seeds"] = [int(s) for s in seeds]
    levels = cfg["levels"]
    if isinstance(levels, str):
        levels = [int(x) for x in levels.split(",")]
    cfg["levels"] = [int(lv) for lv in levels]
    if cfg["keep"] not in ("none", "last", "previous", "all"):
        raise ValueError(f"unknown keep mode {cfg['keep']!r}")
    if cfg["target_mode"] not in ("loop_and_stall", "loop_only", "all_failed"):
        raise ValueError(f"unknown target_mode {cfg['target_mode']!r}")
    parse_mode(cfg["base_mode"])
    if cfg["continuation_mode"] != "0":
        cm = parse_mode(cfg["continuation_mode"])
        if cm["gate"] is not None and parse_gate(cm["gate"])[0] not in TEXTUAL_GATES:
            raise ValueError(f"continuation_mode {cfg['continuation_mode']!r} is not a textual gate")
    return cfg


def is_target_game(traj, target_mode="loop_and_stall", max_base_norm=0.80):
    """True when a base trajectory should undergo hindsight backtracking."""
    if traj.get("won"):
        return False
    if max_base_norm is not None and float(traj.get("norm_score", 0.0)) >= float(max_base_norm):
        return False
    if target_mode == "loop_only":
        return bool(traj.get("loop_stopped"))
    if target_mode == "loop_and_stall":
        if traj.get("loop_stopped"):
            return True
        # Also catch 0-score wandering stalls (e.g. 3-room cycles that hit max_steps without triggering loop_window)
        return int(traj.get("score", 0)) == 0 and int(traj.get("steps", 0)) >= 20
    if target_mode == "all_failed":
        return float(traj.get("norm_score", 0.0)) < 0.5
    raise ValueError(f"unknown target_mode {target_mode!r}")


def _nearest_skip_turn(snapshots, target_idx):
    """Returns the closest turn index <= target_idx (falling back to > target_idx) where `not base_think`."""
    n = len(snapshots)
    if n == 0:
        return None
    target_idx = max(0, min(n - 1, int(target_idx)))
    for i in range(target_idx, -1, -1):
        if not snapshots[i].get("base_think"):
            return i
    for i in range(target_idx + 1, n):
        if not snapshots[i].get("base_think"):
            return i
    return None


def find_loop_start(traj, loop_window=20, loop_max_distinct=2):
    """Locates the ideal initial backtrack probe turn `t_loop_start` (NOT turn T-1 of a 20-turn loop!).

    - For `loop_stopped=True`: walks backward over the repeating tail `(clean_obs, base_command)` pairs
      to find where the loop entered (`t_enter`), then picks the first turn inside `[t_enter, T-1]`
      where `stuck=True` and `not base_think` (so the agent has genuinely started repeating and v2's
      `Repeating recent commands: yes` cue is active), falling back to `t_enter + 2` / `t_enter`.
    - For 0-score wandering stalls: picks the first turn >= 4 where `not base_think` and either
      `stuck=True` or the observation was already seen earlier (first room revisit).
    - For general failed games: picks the midpoint non-think turn.

    Returns `(turn_index, probe_kind)` or `(None, "no_skip_turns")`.
    """
    snapshots = traj.get("snapshots") or []
    n = len(snapshots)
    if n == 0:
        return None, "empty"

    if traj.get("loop_stopped"):
        pairs = [(s.get("clean_obs", ""), s.get("base_command", "")) for s in snapshots]
        w = min(int(loop_window), n)
        loop_set = set(pairs[-w:])
        t_enter = n - w
        while t_enter > 0 and pairs[t_enter - 1] in loop_set:
            t_enter -= 1
        # Prefer the first turn inside the loop where `stuck` becomes True (usually t_enter + 2..4)
        for i in range(t_enter, n):
            if snapshots[i].get("stuck") and not snapshots[i].get("base_think"):
                return i, "loop_entry_stuck"
        # Otherwise pick shortly after loop entry (2nd cycle visit) so repetition is visible in context
        preferred = min(n - 1, t_enter + min(2, max(0, len(loop_set))))
        idx = _nearest_skip_turn(snapshots, preferred)
        return idx, "loop_entry"

    # Zero-score wandering stall (multi-room cycle without hitting 2-command loop_window)
    if int(traj.get("score", 0)) == 0:
        seen_obs = set()
        for i, s in enumerate(snapshots):
            obs_key = s.get("clean_obs", "")
            if i >= 4 and not s.get("base_think") and (s.get("stuck") or obs_key in seen_obs):
                return i, "stall_first_revisit"
            seen_obs.add(obs_key)
        idx = _nearest_skip_turn(snapshots, min(n - 1, max(4, n // 3)))
        return idx, "stall_fallback"

    # General failed game: probe near 2/3 of episode (binary search will refine if too late)
    idx = _nearest_skip_turn(snapshots, max(0, (2 * (n - 1)) // 3))
    return idx, "failed_probe"


def is_rescue(branches, base_traj, min_rescue_gain=0.15):
    """True when forcing THINK at the probed turn meaningfully rescues the episode."""
    if not branches:
        return False
    base_norm = float(base_traj.get("norm_score", 0.0))
    base_won = bool(base_traj.get("won", False))
    base_loop = bool(base_traj.get("loop_stopped", False))

    mean_norm = sum(float(b["final_norm_score"]) for b in branches) / len(branches)
    win_rate = sum(1.0 if b["won"] else 0.0 for b in branches) / len(branches)
    loop_rate = sum(1.0 if b["loop_stopped"] else 0.0 for b in branches) / len(branches)
    gain = mean_norm - base_norm

    if not base_won and win_rate > 0.0 and gain >= 0.0:
        return True
    if gain >= float(min_rescue_gain):
        if base_loop and loop_rate >= 1.0:
            # All branches still looped even though they picked up points; require strong gain (>2x)
            return gain >= 2.0 * float(min_rescue_gain)
        return True
    return False


def play_backtrack_branch(agent, path, snapshot, arm, continuation_mode, keep,
                          max_steps=100, loop_window=20, loop_max_distinct=2,
                          thought_preview_chars=500):
    """Replays the game to `snapshot['turn']`, forces THINK or SKIP on step 0, and plays out
    the remainder of the episode (up to `max_steps` total moves) under `continuation_mode`."""
    history_commands = snapshot["history_commands"]

    # Restore exact agent state before turn t
    agent.pieces = list(snapshot["pieces"])
    agent.after_selfeval = bool(snapshot["after_selfeval"])
    agent.last_reasoning = snapshot["last_reasoning"]
    agent.last_thought = snapshot.get("last_thought")
    agent.last_summary = snapshot.get("last_summary")
    agent.counter = int(snapshot["counter"])
    agent.selfevaluations = 0
    agent.empty_reasonings = 0
    agent.nonempty_retries = 0
    agent.turns = []
    agent.keep = keep
    agent.gate_name = "override"
    cont_gate = cf._make_continuation_gate(continuation_mode, agent.rng, snapshot)
    agent.gate = cf.FirstTurnOverrideGate(first_think=(arm == "think"), continuation_gate=cont_gate)

    with engine_mod._env_lock:
        env = cf.make_env(path, max_steps)
    try:
        start = time.perf_counter()
        with engine_mod._env_lock:
            obs, infos = env.reset()
            score = 0
            done = False
            for cmd in history_commands:
                obs, score, done, infos = env.step(engine_mod._safe_env_command(cmd))
                if done:
                    raise RuntimeError(f"replay ended early before turn {snapshot['turn']} in {path}")
        if score != snapshot["score"]:
            raise RuntimeError(f"replay score mismatch at turn {snapshot['turn']}: got {score}, expected {snapshot['score']}")

        max_score = infos["max_score"]
        start_score = score
        commands = []
        loop_pairs = []
        loop_stopped = False
        first_rejected = False
        first_thought = ""
        first_think_tokens = 0
        first_capped = False
        first_empty = False
        won, lost = False, False
        steps_played = 0
        total_moves = len(history_commands)

        while not done and total_moves < max_steps:
            clean_obs = cf._strip_status_bar(obs)
            turns_before = len(agent.turns)
            command = agent.act(obs)
            commands.append(command)
            if steps_played == 0:
                new_turns = agent.turns[turns_before:]
                if new_turns:
                    first_capped = bool(new_turns[-1].get("capped", False))
                    if arm == "think":
                        first_think_tokens = sum(int(t["generated"]) for t in new_turns if t.get("think"))
                first_empty = agent.empty_reasonings > 0
                if arm == "think" and agent.last_thought:
                    first_thought = agent.last_thought[:thought_preview_chars]

            loop_pairs.append((clean_obs, command))
            with engine_mod._env_lock:
                obs, score, done, infos = env.step(engine_mod._safe_env_command(command))
            steps_played += 1
            total_moves += 1
            if steps_played == 1:
                first_rejected = cf._is_rejected(obs, played=True)
            won, lost = cf._outcome_flags(score, max_score, done, infos, total_moves, max_steps)

            if not done and loop_window and len(loop_pairs) >= loop_window \
                    and len(set(loop_pairs[-loop_window:])) <= loop_max_distinct:
                loop_stopped = True
                break

        stats = agent.token_stats()
        delta_score = score - start_score
        delta_norm = (delta_score / max_score) if max_score else 0.0
        final_norm = (score / max_score) if max_score else 0.0
        return dict(
            arm=arm,
            start_score=start_score,
            end_score=score,
            score=score,                  # for Engine.play verbose logging
            max_score=max_score,
            steps=steps_played,           # for Engine.play verbose logging
            total_steps=total_moves,
            loop_stopped=loop_stopped,
            delta_score=delta_score,
            delta_norm_score=delta_norm,
            final_norm_score=final_norm,
            steps_played=steps_played,
            done=bool(done),
            won=won,
            lost=lost,
            first_command=commands[0] if commands else None,
            first_rejected=first_rejected,
            tokens_generated=stats["generated"],
            # Marginal step-0 thinking cost for Gate-LoRA's token_penalty (matches Round 0/2 semantics)
            tokens_think=first_think_tokens if arm == "think" else 0,
            tokens_think_total=stats["generated_thinking"],
            tokens_normal=stats["generated_normal"],
            think_turns=stats["think_turns"],
            capped=first_capped,
            empty_reasoning=first_empty,
            first_thought=first_thought,
            seconds=round(time.perf_counter() - start, 2),
        )
    finally:
        with engine_mod._env_lock:
            env.close()


def _orig_continuation_branch(traj, snap, arm):
    """Builds the baseline branch record representing the original base trajectory from `snap['turn']` to end."""
    max_score = traj["max_score"]
    start_score = snap["score"]
    end_score = traj["score"]
    delta_score = end_score - start_score
    delta_norm = (delta_score / max_score) if max_score else 0.0
    final_norm = (end_score / max_score) if max_score else 0.0
    # Approximate step-0 think cost for pruned THINK->SKIP records (fallback 600 if unknown)
    est_think_tok = 0
    if arm == "think":
        thk_turns = max(1, int(traj.get("tokens", {}).get("think_turns", 1)))
        est_think_tok = int(round(traj.get("tokens", {}).get("generated_thinking", 600) / thk_turns))
    return dict(
        arm=arm,
        start_score=start_score,
        end_score=end_score,
        max_score=max_score,
        total_steps=traj["steps"],
        loop_stopped=bool(traj["loop_stopped"]),
        delta_score=delta_score,
        delta_norm_score=delta_norm,
        final_norm_score=final_norm,
        steps_played=max(0, traj["steps"] - snap["turn"]),
        done=not bool(traj["loop_stopped"]),
        won=bool(traj["won"]),
        lost=bool(traj["lost"]),
        first_command=snap.get("base_command"),
        tokens_generated=0,
        tokens_think=est_think_tok,
        tokens_think_total=est_think_tok,
        tokens_normal=0,
        think_turns=1 if arm == "think" else 0,
        source="original_trajectory",
    )


def _bt_game_path(out_dir, level, seed):
    return os.path.join(out_dir, "backtrack_games", f"level{level}-seed{seed}.json")


def _emit_state_record(out_dir, cfg, level, seed, traj, snap, think_branches, skip_branches,
                       backtrack_meta):
    prefix = str(cfg.get("state_id_prefix") or "r25-")
    state_id = f"{prefix}level{level}-seed{seed}-t{snap['turn']}"
    summary = cf.compute_state_summary(
        think_branches, skip_branches,
        win_bonus=cfg["win_bonus"], death_penalty=cfg["death_penalty"],
    )
    record = dict(
        state_id=state_id,
        model=cfg["model"],
        prompt=cfg["prompt"],
        base_mode=cfg["base_mode"],
        rollout_mode=cfg["continuation_mode"],
        keep=cfg["keep"],
        game=cfg["game"],
        level=level,
        seed=seed,
        horizon="full_episode",
        k=len(think_branches) if backtrack_meta.get("kind") == "rescue" else len(skip_branches),
        base_game_score=traj["score"],
        base_game_max_score=traj["max_score"],
        base_game_won=traj["won"],
        base_game_lost=traj["lost"],
        base_game_loop=traj["loop_stopped"],
        base_game_steps=traj["steps"],
        **snap,
        think=think_branches,
        skip=skip_branches,
        summary=summary,
        backtrack=backtrack_meta,
        created=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    cf._atomic_json_dump(cf._state_path(out_dir, state_id), record)
    return state_id, summary


def dry_run_summary(cfg, out_dir, limit_games=None, max_backtrack_games=None):
    pairs = cf.game_list(cfg, limit_games)
    done_traj = [p for p in pairs if os.path.exists(cf._traj_path(out_dir, *p))]
    done_bt = [p for p in pairs if os.path.exists(_bt_game_path(out_dir, *p))]
    states_dir = os.path.join(out_dir, "states")
    n_states = sum(1 for f in os.listdir(states_dir) if f.endswith(".json")) if os.path.isdir(states_dir) else 0
    print(f"Round 2.5 Backtrack config: model={cfg['model']} prompt={cfg['prompt']} "
          f"base_mode={cfg['base_mode']} continuation={cfg['continuation_mode']} "
          f"target_mode={cfg['target_mode']} K={cfg['k']} min_gain={cfg['min_rescue_gain']}")
    if cfg.get("lora_path"):
        print(f"LoRA adapter: {cfg['lora_path']}")
    print(f"Games: {cfg['game']} levels={cfg['levels']} seeds={cfg['seeds'][0]}..{cfg['seeds'][-1]} "
          f"({len(pairs)} games total, wave_size={cfg['wave_size']})"
          + (f" [max_backtrack_games={max_backtrack_games}]" if max_backtrack_games else ""))
    print(f"Progress: {len(done_traj)}/{len(pairs)} base trajectories, "
          f"{len(done_bt)}/{len(pairs)} backtrack-resolved, {n_states} states saved -> {cfg['output_jsonl']}")


def run_backtrack(cfg, out_dir, limit_games=None, max_backtrack_games=None,
                  n_parallel="auto", gpu_memory_utilization=0.92, verbose=True):
    """Runs wave-batched base trajectories + hindsight counterfactual backtracking (Round 0 at
    t_loop_start + parallel binary search over [0, t_loop_start-1]). Resumable per game."""
    os.makedirs(out_dir, exist_ok=True)
    cf._atomic_json_dump(os.path.join(out_dir, "config.json"), cfg)

    pairs = cf.game_list(cfg, limit_games)
    wave_size = max(1, int(cfg["wave_size"]))
    k = int(cfg["k"])
    max_rounds = int(cfg["max_search_rounds"])
    output_jsonl = str(cfg.get("output_jsonl") or "round25_states.jsonl")

    profile, settings = model_settings(cfg["model"])
    engine_kwargs = dict(settings)
    if cfg.get("lora_path"):
        engine_kwargs["lora_path"] = cfg["lora_path"]

    engine = None

    def _ensure_engine():
        nonlocal engine
        if engine is None:
            engine = engine_mod.Engine(cfg["model"], gpu_memory_utilization=gpu_memory_utilization,
                                       seed=cfg["seed"], **engine_kwargs)
        return engine

    def _run_probe_batch(probe_items, arm, round_tag):
        """Runs K parallel full-episode rollouts for every `(level, seed, traj, snap)` in `probe_items`."""
        eng = _ensure_engine()
        jobs = []
        results_by_game = {}
        for level, seed, traj, snap in probe_items:
            gkey = (level, seed)
            results_by_game[gkey] = [None] * k
            for r_idx in range(k):
                key = (round_tag, level, seed, snap["turn"], r_idx)

                def _make_agent(generate, _l=level, _s=seed, _t=snap["turn"], _r=r_idx, _arm=arm):
                    return SelfEvalAgent(
                        profile, eng.tokenizer, generate, "0", cfg["prompt"],
                        rng=random.Random(f"r25-bt|{_arm}|{_l}|{_s}|{_t}|{_r}|{cfg['seed']}"),
                    )

                play_kwargs = dict(
                    path=game_path(cfg["game"], level, seed),
                    snapshot=snap,
                    arm=arm,
                    continuation_mode=cfg["continuation_mode"],
                    keep=cfg["keep"],
                    max_steps=cfg["max_steps"],
                    loop_window=cfg["loop_window"],
                    loop_max_distinct=cfg["loop_max_distinct"],
                    thought_preview_chars=cfg["thought_preview_chars"],
                )
                jobs.append((key, _make_agent, play_kwargs))

        def _on_res(key, agent, result):
            _, level, seed, _, r_idx = key
            rec = {kk: vv for kk, vv in result.items() if kk not in ("score", "steps")}
            rec["rollout_idx"] = r_idx
            results_by_game[(level, seed)][r_idx] = rec

        t0 = time.perf_counter()
        eng.play(
            jobs,
            n_parallel=n_parallel,
            on_result=_on_res,
            verbose=verbose,
            group=lambda key: f"{arm}_{round_tag}",
            play_function=play_backtrack_branch,
        )
        return results_by_game, round(time.perf_counter() - t0, 1)

    report = dict(
        config=cfg,
        waves=[],
        timing_seconds=dict(base=0.0, round0=0.0, binary_search=0.0, prune=0.0),
        counts=dict(
            base_games=0,
            target_games=0,
            rescued_at_loop_start=0,
            rescued_by_binary_search=0,
            unrescuable=0,
            non_target=0,
            pruned_no_states=0,
        ),
        games=[],
    )
    backtracked_so_far = 0

    try:
        for w_idx in range(0, len(pairs), wave_size):
            if max_backtrack_games is not None and backtracked_so_far >= max_backtrack_games:
                break
            wave_pairs = pairs[w_idx:w_idx + wave_size]
            pending_base = [p for p in wave_pairs if not os.path.exists(cf._traj_path(out_dir, *p))]

            # 1. Play missing base trajectories in this wave (warms vLLM prefix cache!)
            base_sec = 0.0
            if pending_base:
                eng = _ensure_engine()
                if verbose:
                    print(f"\n[Wave {w_idx // wave_size + 1}] Playing {len(pending_base)} base games ({cfg['base_mode']})")

                def make_base_job(pair):
                    level, seed = pair
                    key = ("base", level, seed)

                    def make_agent(generate):
                        return SelfEvalAgent(
                            profile, eng.tokenizer, generate, cfg["base_mode"], cfg["prompt"],
                            rng=random.Random(f"r25-base|{cfg['model']}|{cfg['prompt']}|{cfg['base_mode']}|{level}|{seed}"),
                        )

                    play_kwargs = dict(
                        path=game_path(cfg["game"], level, seed),
                        max_steps=cfg["max_steps"],
                        loop_window=cfg["loop_window"],
                        loop_max_distinct=cfg["loop_max_distinct"],
                    )
                    return key, make_agent, play_kwargs

                def on_base_result(key, agent, result):
                    _, level, seed = key
                    record = dict(
                        model=cfg["model"],
                        prompt=cfg["prompt"],
                        base_mode=cfg["base_mode"],
                        game=cfg["game"],
                        level=level,
                        seed=seed,
                        created=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        **result,
                    )
                    cf._atomic_json_dump(cf._traj_path(out_dir, level, seed), record)

                t0 = time.perf_counter()
                eng.play(
                    [make_base_job(p) for p in pending_base],
                    n_parallel=n_parallel,
                    on_result=on_base_result,
                    verbose=verbose,
                    group=lambda key: "base",
                    play_function=cf.play_base_game,
                )
                base_sec = round(time.perf_counter() - t0, 1)
                report["timing_seconds"]["base"] = round(report["timing_seconds"]["base"] + base_sec, 1)

            # 2. Load wave trajectories & classify unresolved games
            wave_targets = []
            wave_prune_candidates = []
            for level, seed in wave_pairs:
                tpath = cf._traj_path(out_dir, level, seed)
                if not os.path.exists(tpath):
                    continue
                traj = json.load(open(tpath))
                report["counts"]["base_games"] += 1

                bt_path = _bt_game_path(out_dir, level, seed)
                if os.path.exists(bt_path):
                    prev = json.load(open(bt_path))
                    status = prev.get("status")
                    if status in ("rescued_at_loop_start", "rescued_by_binary_search", "unrescuable"):
                        report["counts"]["target_games"] += 1
                        report["counts"][status] += 1
                        backtracked_so_far += 1
                    else:
                        report["counts"]["non_target"] += 1
                    report["games"].append(prev)
                    continue

                if is_target_game(traj, target_mode=cfg["target_mode"], max_base_norm=cfg.get("max_base_norm")):
                    if max_backtrack_games is not None and backtracked_so_far + len(wave_targets) >= max_backtrack_games:
                        continue
                    t_start, probe_kind = find_loop_start(
                        traj, loop_window=cfg["loop_window"], loop_max_distinct=cfg["loop_max_distinct"]
                    )
                    if t_start is None:
                        rec = dict(level=level, seed=seed, status="unrescuable", reason="no_skip_turns",
                                   base_norm=traj["norm_score"], base_loop=traj["loop_stopped"])
                        cf._atomic_json_dump(bt_path, rec)
                        report["counts"]["target_games"] += 1
                        report["counts"]["unrescuable"] += 1
                        report["games"].append(rec)
                        backtracked_so_far += 1
                        continue
                    wave_targets.append(dict(
                        level=level,
                        seed=seed,
                        traj=traj,
                        t_loop_start=t_start,
                        probe_kind=probe_kind,
                        probes=[],
                    ))
                else:
                    rec = dict(level=level, seed=seed, status="non_target",
                               base_norm=traj["norm_score"], base_won=traj["won"],
                               base_loop=traj["loop_stopped"], base_steps=traj["steps"])
                    cf._atomic_json_dump(bt_path, rec)
                    report["counts"]["non_target"] += 1
                    report["games"].append(rec)
                    if cfg["prune_wins"] and float(traj["norm_score"]) >= float(cfg["prune_min_norm"]):
                        wave_prune_candidates.append((level, seed, traj))

            if not wave_targets and not wave_prune_candidates:
                continue

            # 3. Round 0: Probe t_loop_start for ALL target games in this wave in parallel!
            active_bsearch = []
            round0_sec = 0.0
            if wave_targets:
                if verbose:
                    print(f"[Wave {w_idx // wave_size + 1} / Round 0] Probing t_loop_start for {len(wave_targets)} "
                          f"looped/stalled games (K={k} => {len(wave_targets) * k} rollouts)")
                probe_items = [
                    (item["level"], item["seed"], item["traj"], item["traj"]["snapshots"][item["t_loop_start"]])
                    for item in wave_targets
                ]
                res0, round0_sec = _run_probe_batch(probe_items, arm="think", round_tag="r0")
                report["timing_seconds"]["round0"] = round(report["timing_seconds"]["round0"] + round0_sec, 1)

                for item in wave_targets:
                    level, seed, traj = item["level"], item["seed"], item["traj"]
                    t0_idx = item["t_loop_start"]
                    branches = res0[(level, seed)]
                    mean_norm = sum(b["final_norm_score"] for b in branches) / len(branches)
                    ok = is_rescue(branches, traj, min_rescue_gain=cfg["min_rescue_gain"])
                    item["probes"].append(dict(
                        round=0, turn=t0_idx, ok=ok,
                        mean_norm=round(mean_norm, 4),
                        base_norm=round(traj["norm_score"], 4),
                        loop_rate=round(sum(1 for b in branches if b["loop_stopped"]) / len(branches), 3),
                        win_rate=round(sum(1 for b in branches if b["won"]) / len(branches), 3),
                    ))
                    report["counts"]["target_games"] += 1
                    backtracked_so_far += 1
                    if ok:
                        snap = traj["snapshots"][t0_idx]
                        skip_orig = [_orig_continuation_branch(traj, snap, arm="skip")]
                        bt_meta = dict(
                            kind="rescue",
                            stage="round0_loop_start",
                            probe_kind=item["probe_kind"],
                            t_loop_start=t0_idx,
                            rescued_turn=t0_idx,
                            rounds_used=1,
                            base_norm=round(traj["norm_score"], 4),
                            rescued_mean_norm=round(mean_norm, 4),
                        )
                        sid, summ = _emit_state_record(out_dir, cfg, level, seed, traj, snap, branches, skip_orig, bt_meta)
                        g_rec = dict(level=level, seed=seed, status="rescued_at_loop_start",
                                     state_id=sid, t_loop_start=t0_idx, rescued_turn=t0_idx,
                                     base_norm=round(traj["norm_score"], 4),
                                     rescued_mean_norm=round(mean_norm, 4),
                                     delta_norm=round(summ["delta_norm_adv"], 4),
                                     probes=item["probes"])
                        cf._atomic_json_dump(_bt_game_path(out_dir, level, seed), g_rec)
                        report["counts"]["rescued_at_loop_start"] += 1
                        report["games"].append(g_rec)
                        if verbose:
                            print(f"  [RESCUED R0] L{level}-S{seed} @ t={t0_idx} ({item['probe_kind']}): "
                                  f"{traj['norm_score']:.3f} -> {mean_norm:.3f} (saved {sid})")
                    else:
                        # Queue for batched binary search over non-think turns in [0, t_loop_start - 1]
                        skip_turns = [
                            i for i in range(t0_idx)
                            if not traj["snapshots"][i].get("base_think")
                        ]
                        if skip_turns:
                            item["skip_turns"] = skip_turns
                            item["lo"] = 0
                            item["hi"] = len(skip_turns) - 1
                            item["best_ok"] = None
                            active_bsearch.append(item)
                        else:
                            g_rec = dict(level=level, seed=seed, status="unrescuable",
                                         t_loop_start=t0_idx, base_norm=round(traj["norm_score"], 4),
                                         probes=item["probes"])
                            cf._atomic_json_dump(_bt_game_path(out_dir, level, seed), g_rec)
                            report["counts"]["unrescuable"] += 1
                            report["games"].append(g_rec)

            # 4. Rounds 1..max_rounds: Batched Binary Search for remaining unrescued games
            bsearch_sec = 0.0
            for r_num in range(1, max_rounds + 1):
                still_active = [it for it in active_bsearch if it["lo"] <= it["hi"]]
                if not still_active:
                    break
                probe_items = []
                mid_map = {}
                for it in still_active:
                    mid = (it["lo"] + it["hi"]) // 2
                    t_mid = it["skip_turns"][mid]
                    mid_map[(it["level"], it["seed"])] = (mid, t_mid)
                    probe_items.append((it["level"], it["seed"], it["traj"], it["traj"]["snapshots"][t_mid]))

                if verbose:
                    print(f"[Wave {w_idx // wave_size + 1} / BSearch Round {r_num}] "
                          f"Probing {len(still_active)} games (K={k} => {len(still_active) * k} rollouts)")
                res_r, sec_r = _run_probe_batch(probe_items, arm="think", round_tag=f"bs{r_num}")
                bsearch_sec = round(bsearch_sec + sec_r, 1)
                report["timing_seconds"]["binary_search"] = round(report["timing_seconds"]["binary_search"] + sec_r, 1)

                for it in still_active:
                    level, seed, traj = it["level"], it["seed"], it["traj"]
                    mid, t_mid = mid_map[(level, seed)]
                    branches = res_r[(level, seed)]
                    mean_norm = sum(b["final_norm_score"] for b in branches) / len(branches)
                    ok = is_rescue(branches, traj, min_rescue_gain=cfg["min_rescue_gain"])
                    it["probes"].append(dict(
                        round=r_num, turn=t_mid, ok=ok,
                        mean_norm=round(mean_norm, 4),
                        base_norm=round(traj["norm_score"], 4),
                        loop_rate=round(sum(1 for b in branches if b["loop_stopped"]) / len(branches), 3),
                        win_rate=round(sum(1 for b in branches if b["won"]) / len(branches), 3),
                    ))
                    if ok:
                        # Record latest rescue point so far and search RIGHT for even later rescue
                        it["best_ok"] = (t_mid, branches, mean_norm, r_num + 1)
                        it["lo"] = mid + 1
                    else:
                        # Too late -> search LEFT (never emit FAIL probes as training labels!)
                        it["hi"] = mid - 1

            # Finalize binary-search games
            for it in active_bsearch:
                level, seed, traj = it["level"], it["seed"], it["traj"]
                if it["best_ok"] is not None:
                    t_star, branches, mean_norm, rounds_used = it["best_ok"]
                    snap = traj["snapshots"][t_star]
                    skip_orig = [_orig_continuation_branch(traj, snap, arm="skip")]
                    bt_meta = dict(
                        kind="rescue",
                        stage="binary_search",
                        probe_kind=it["probe_kind"],
                        t_loop_start=it["t_loop_start"],
                        rescued_turn=t_star,
                        rounds_used=rounds_used,
                        base_norm=round(traj["norm_score"], 4),
                        rescued_mean_norm=round(mean_norm, 4),
                    )
                    sid, summ = _emit_state_record(out_dir, cfg, level, seed, traj, snap, branches, skip_orig, bt_meta)
                    g_rec = dict(level=level, seed=seed, status="rescued_by_binary_search",
                                 state_id=sid, t_loop_start=it["t_loop_start"], rescued_turn=t_star,
                                 base_norm=round(traj["norm_score"], 4),
                                 rescued_mean_norm=round(mean_norm, 4),
                                 delta_norm=round(summ["delta_norm_adv"], 4),
                                 probes=it["probes"])
                    cf._atomic_json_dump(_bt_game_path(out_dir, level, seed), g_rec)
                    report["counts"]["rescued_by_binary_search"] += 1
                    report["games"].append(g_rec)
                    if verbose:
                        print(f"  [RESCUED BS] L{level}-S{seed} @ t*={t_star} (loop_start={it['t_loop_start']}): "
                              f"{traj['norm_score']:.3f} -> {mean_norm:.3f} (saved {sid})")
                else:
                    g_rec = dict(level=level, seed=seed, status="unrescuable",
                                 t_loop_start=it["t_loop_start"],
                                 base_norm=round(traj["norm_score"], 4),
                                 probes=it["probes"])
                    cf._atomic_json_dump(_bt_game_path(out_dir, level, seed), g_rec)
                    report["counts"]["unrescuable"] += 1
                    report["games"].append(g_rec)
                    if verbose:
                        print(f"  [UNRESCUABLE] L{level}-S{seed} (loop_start={it['t_loop_start']}): dropped cleanly")

            # 5. Optional symmetric pruning on high-scoring games (THINK -> SKIP)
            prune_sec = 0.0
            if cfg["prune_wins"] and wave_prune_candidates:
                prune_items = []
                for level, seed, traj in wave_prune_candidates:
                    think_snaps = [s for s in traj["snapshots"] if s.get("base_think")]
                    if not think_snaps:
                        continue
                    rng = random.Random(f"r25-prune|{level}|{seed}|{cfg['seed']}")
                    chosen = cf._stratified_sample(think_snaps, int(cfg["prune_turns_per_game"]), rng)
                    for snap in chosen:
                        prune_items.append((level, seed, traj, snap))
                if prune_items:
                    # Run each pruned turn as a distinct key `(level, seed, turn)`
                    eng = _ensure_engine()
                    jobs = []
                    p_buf = {}
                    for level, seed, traj, snap in prune_items:
                        pkey = (level, seed, snap["turn"])
                        p_buf[pkey] = [None] * k
                        for r_idx in range(k):
                            key = ("prune", level, seed, snap["turn"], r_idx)

                            def _make_agent(generate, _l=level, _s=seed, _t=snap["turn"], _r=r_idx):
                                return SelfEvalAgent(
                                    profile, eng.tokenizer, generate, "0", cfg["prompt"],
                                    rng=random.Random(f"r25-prune|{_l}|{_s}|{_t}|{_r}|{cfg['seed']}"),
                                )

                            jobs.append((key, _make_agent, dict(
                                path=game_path(cfg["game"], level, seed),
                                snapshot=snap,
                                arm="skip",
                                continuation_mode=cfg["continuation_mode"],
                                keep=cfg["keep"],
                                max_steps=cfg["max_steps"],
                                loop_window=cfg["loop_window"],
                                loop_max_distinct=cfg["loop_max_distinct"],
                                thought_preview_chars=cfg["thought_preview_chars"],
                            )))

                    def _on_p(key, agent, result):
                        _, level, seed, turn, r_idx = key
                        rec = {kk: vv for kk, vv in result.items() if kk not in ("score", "steps")}
                        rec["rollout_idx"] = r_idx
                        p_buf[(level, seed, turn)][r_idx] = rec

                    t0 = time.perf_counter()
                    eng.play(jobs, n_parallel=n_parallel, on_result=_on_p, verbose=verbose,
                             group=lambda key: "prune", play_function=play_backtrack_branch)
                    prune_sec = round(time.perf_counter() - t0, 1)
                    report["timing_seconds"]["prune"] = round(report["timing_seconds"]["prune"] + prune_sec, 1)

                    for level, seed, traj, snap in prune_items:
                        skip_b = p_buf[(level, seed, snap["turn"])]
                        mean_skip_norm = sum(b["final_norm_score"] for b in skip_b) / len(skip_b)
                        skip_loops = sum(1 for b in skip_b if b["loop_stopped"])
                        if (traj["norm_score"] - mean_skip_norm) <= float(cfg["prune_max_drop"]) and skip_loops == 0:
                            think_orig = [_orig_continuation_branch(traj, snap, arm="think")]
                            _emit_state_record(
                                out_dir, cfg, level, seed, traj, snap, think_orig, skip_b,
                                dict(kind="prune_no", base_norm=round(traj["norm_score"], 4),
                                     skip_mean_norm=round(mean_skip_norm, 4)),
                            )
                            report["counts"]["pruned_no_states"] += 1

            report["waves"].append(dict(
                wave=w_idx // wave_size + 1,
                games=len(wave_pairs),
                targets=len(wave_targets),
                base_sec=base_sec,
                round0_sec=round0_sec,
                bsearch_sec=bsearch_sec,
                prune_sec=prune_sec,
            ))

        n_compiled = cf._compile_jsonl(out_dir, output_jsonl=output_jsonl)
        report["n_compiled_states"] = n_compiled
        cf._atomic_json_dump(os.path.join(out_dir, "backtrack_report.json"), report)

        if verbose:
            c = report["counts"]
            t = report["timing_seconds"]
            print(f"\n=== Round 2.5 Backtrack Complete ===")
            print(f"Base games: {c['base_games']} | Target looped/stalled: {c['target_games']} "
                  f"| Non-target: {c['non_target']}")
            print(f"Rescued @ Round 0 (t_loop_start): {c['rescued_at_loop_start']} "
                  f"| Rescued by binary search: {c['rescued_by_binary_search']} "
                  f"| Unrescuable (dropped): {c['unrescuable']}"
                  + (f" | Pruned NO: {c['pruned_no_states']}" if c["pruned_no_states"] else ""))
            print(f"Timing: base={t['base']}s, round0={t['round0']}s, bsearch={t['binary_search']}s, prune={t['prune']}s")
            print(f"Compiled {n_compiled} states -> {os.path.join(out_dir, output_jsonl)}")
        return report
    finally:
        if engine is not None:
            engine.close()


def main():
    os.environ.setdefault("VLLM_USE_FLASHINFER_SAMPLER", "0")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("config", nargs="?", default=None, help="YAML config (e.g. rl_configs/round25_backtrack_cooking_8b.yaml)")
    parser.add_argument("--out", default="results_round25", help="Output directory (resumable)")
    parser.add_argument("--model", help="Override model name")
    parser.add_argument("--base-mode", help="Override base policy mode (e.g. lglora35)")
    parser.add_argument("--continuation-mode", help="Override continuation mode (default: base_mode)")
    parser.add_argument("--lora-path", help="Override Gate-LoRA adapter folder")
    parser.add_argument("--levels", help="Comma-separated levels (e.g. 2,4,6,8)")
    parser.add_argument("--seeds", help="Seed range or comma list (e.g. 1-20)")
    parser.add_argument("--target-mode", choices=["loop_and_stall", "loop_only", "all_failed"])
    parser.add_argument("--k", type=int, help="Parallel rollouts per probe")
    parser.add_argument("--wave-size", type=int, help="Base games per wave for KV cache locality")
    parser.add_argument("--min-rescue-gain", type=float, help="Min final norm_score gain for rescue")
    parser.add_argument("--prune-wins", action="store_true", help="Also prune unnecessary THINKs on high-scoring games")
    parser.add_argument("--limit-games", type=int, help="Cap total base games")
    parser.add_argument("--max-backtrack-games", type=int, help="Stop after backtracking this many looped/stalled games (pilot mode)")
    parser.add_argument("--n-parallel", default=os.environ.get("N_PARALLEL", "auto"))
    parser.add_argument("--gpu-memory-utilization", type=float, default=0.92)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    cfg = load_config(args.config, overrides=dict(
        model=args.model,
        base_mode=args.base_mode,
        continuation_mode=args.continuation_mode,
        lora_path=args.lora_path,
        levels=args.levels,
        seeds=args.seeds,
        target_mode=args.target_mode,
        k=args.k,
        wave_size=args.wave_size,
        min_rescue_gain=args.min_rescue_gain,
        prune_wins=True if args.prune_wins else None,
    ))
    if args.dry_run:
        dry_run_summary(cfg, args.out, limit_games=args.limit_games, max_backtrack_games=args.max_backtrack_games)
        return
    n_parallel = args.n_parallel if args.n_parallel == "auto" else int(args.n_parallel)
    run_backtrack(
        cfg, args.out,
        limit_games=args.limit_games,
        max_backtrack_games=args.max_backtrack_games,
        n_parallel=n_parallel,
        gpu_memory_utilization=args.gpu_memory_utilization,
        verbose=not args.quiet,
    )


if __name__ == "__main__":
    main()
