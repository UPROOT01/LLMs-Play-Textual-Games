"""Round 0 (and iterative online RL) counterfactual rollout collector for textual games.

Measures the marginal value of thinking on a single turn x_t by branching the exact same game state
and agent context into K THINK rollouts and K SKIP rollouts of horizon H steps:

    DeltaQ(x_t) = mean(R_think) - mean(R_skip)

Two-phase pipeline, fully resumable and batched through engine.Engine (vLLM continuous batching +
prefix caching):
  Phase 1 (base):   Play base games on unseen training levels (e.g. cooking levels 2, 4, 6, 8) using
                    a base policy (default: lgrand25), saving exact pre-turn snapshots to
                    <out>/trajectories/level<L>-seed<S>.json.
  Phase 2 (branch): Sample states_per_game turns per trajectory, queue all 2*K branches of each
                    state consecutively (maximizing vLLM KV prefix cache reuse), replay the exact
                    TextWorld command history, force THINK or SKIP on step 0, and roll out H steps.
                    Saves each finished state atomically to <out>/states/<state_id>.json and compiles
                    <out>/round0_states.jsonl (self-contained for both analysis and Gate-LoRA training).

Usage:
    python counterfactual.py rl_configs/round0_cooking_8b.yaml --dry-run
    python counterfactual.py rl_configs/round0_cooking_8b.yaml --limit-games 4 --out results_round0_pilot
    python counterfactual.py rl_configs/round0_cooking_8b.yaml --out results_round0
"""
import argparse
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timezone

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import engine as engine_mod
from agent import SelfEvalAgent, parse_mode
from gate import Gate, REJECTED, REJECTED_HEAD, STATUS_BAR, STUCK_MAX_DISTINCT, TEXTUAL_GATES, make_gate, parse_gate
from profiles import model_settings
from records import game_path

ROOM_RE = re.compile(r"-=\s*(.+?)\s*=-")
COOKBOOK_RE = re.compile(r"(?i)recipe\s*#|ingredients\s*:|directions\s*:")

DEFAULTS = dict(
    model="Qwen/Qwen3-8B-FP8",
    prompt="CoT+strictnothink",
    base_mode="lgrand25",
    rollout_mode="0",
    keep="previous",
    lora_path=None,
    game="cooking",
    levels=[2, 4, 6, 8],
    seeds="1-10",
    max_steps=100,
    loop_window=20,
    loop_max_distinct=2,
    states_per_game=10,
    sampling_strategy="uniform",
    dagger_focus_fraction=0.5,
    output_jsonl="round0_states.jsonl",
    state_id_prefix="",
    k=3,
    horizon=5,
    win_bonus=0.25,
    death_penalty=0.50,
    thought_preview_chars=500,
    seed=46,
)


def make_env(path, max_steps):
    """TextWorld env requesting won/lost flags in addition to admissible_commands and max_score.
    Replaced by a fake env in unit tests."""
    import textworld
    import textworld.gym
    infos = textworld.EnvInfos(admissible_commands=True, max_score=True, won=True, lost=True)
    env_id = textworld.gym.register_games([path], request_infos=infos, max_episode_steps=max_steps)
    return textworld.gym.make(env_id)


def _atomic_json_dump(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.replace(tmp, path)


def _strip_status_bar(obs):
    return STATUS_BAR.sub("", obs).strip()


def _is_rejected(obs, played):
    if not played:
        return False
    return bool(REJECTED.search(_strip_status_bar(obs)[:REJECTED_HEAD]))


def _is_stuck(commands, window=4):
    if len(commands) < window:
        return False
    tail = [" ".join(c.lower().split()) for c in commands[-window:]]
    return len(set(tail)) <= STUCK_MAX_DISTINCT


def _parse_room(obs):
    m = ROOM_RE.search(obs)
    return m.group(1).strip() if m else None


def _outcome_flags(score, max_score, done, infos, steps, env_max_steps):
    won = bool(infos.get("won")) if "won" in infos else (bool(done) and max_score > 0 and score >= max_score)
    if "lost" in infos:
        lost = bool(infos["lost"])
    else:
        lost = bool(done) and not won and steps < env_max_steps
    return won, lost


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
    cfg["rollout_mode"] = str(cfg["rollout_mode"])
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
        raise ValueError(f"unknown keep mode {cfg['keep']!r}: none, last, previous, all")
    if cfg["sampling_strategy"] not in ("uniform", "dagger"):
        raise ValueError(f"unknown sampling_strategy {cfg['sampling_strategy']!r}: expected 'uniform' or 'dagger'")
    # Validate modes early
    parse_mode(cfg["base_mode"])
    if cfg["rollout_mode"] != "0":
        rm = parse_mode(cfg["rollout_mode"])
        if rm["gate"] is not None and parse_gate(rm["gate"])[0] not in TEXTUAL_GATES:
            raise ValueError(f"rollout_mode {cfg['rollout_mode']!r} is not a textual gate")
    return cfg


class _NeverThinkGate(Gate):
    name = "never"

    def decide(self, agent, obs):
        return dict(think=False, fast=None, reason="rollout_mode=0")


class _ClockGate(Gate):
    """Emulates a clock mode (e.g. er4, lr4, e1) inside a gate slot for branch continuations."""
    name = "clock"

    def __init__(self, mean_turns, random_turns, rng):
        super().__init__()
        self.mean_turns = mean_turns
        self.random_turns = random_turns
        self.rng = rng
        self.target = mean_turns
        self.counter = 0

    def reset(self):
        self.counter = 0
        self._draw()

    def _draw(self):
        if self.random_turns:
            import math
            m = self.mean_turns
            self.target = self.rng.randint(max(1, math.floor(m / 2)), math.ceil(m + m / 2))
        else:
            self.target = self.mean_turns

    def decide(self, agent, obs):
        think = self.mean_turns > 0 and self.counter >= self.target
        if think:
            self.counter = 0
            self._draw()
        else:
            self.counter += 1
        return dict(think=think, fast=None, reason="clock")


class FirstTurnOverrideGate(Gate):
    """Forces THINK or SKIP on step 0 of a counterfactual branch, then delegates steps 1..H-1
    to the configured continuation policy (default: never think)."""
    name = "override"

    def __init__(self, first_think, continuation_gate):
        super().__init__()
        self.first_think = bool(first_think)
        self.continuation = continuation_gate
        self.step_index = 0

    def reset(self):
        self.step_index = 0
        self.continuation.reset()

    def decide(self, agent, obs):
        if self.step_index == 0:
            self.step_index += 1
            if self.first_think and hasattr(self.continuation, "last_think_turn") and hasattr(self.continuation, "turn"):
                self.continuation.last_think_turn = self.continuation.turn
            return dict(think=self.first_think, fast=None,
                        reason=f"counterfactual_arm={'think' if self.first_think else 'skip'}")
        self.step_index += 1
        return self.continuation.decide(agent, obs)

    def after(self, agent, command):
        return self.continuation.after(agent, command)


def _make_continuation_gate(rollout_mode, rng, snapshot):
    """Builds the continuation gate for turns t+1.., warmed up with pre-branch state."""
    if rollout_mode == "0":
        return _NeverThinkGate()
    settings = parse_mode(rollout_mode)
    if settings["gate"] is not None:
        g = make_gate(settings["gate"])
        # Warm up textual gate state from snapshot
        history = snapshot["history_commands"]
        base = getattr(g, "base", g)
        if hasattr(base, "played"):
            base.played = len(history) > 0
        if hasattr(base, "turn"):
            base.turn = int(snapshot["turn"])
        if hasattr(base, "last_think_turn"):
            since = snapshot.get("since_last_think")
            base.last_think_turn = (int(snapshot["turn"]) - int(since)) if since is not None else None
        if hasattr(base, "recent_commands"):
            base.recent_commands = [" ".join(str(c).lower().split()) for c in history[-4:]]
        if hasattr(g, "quiet"):
            g.quiet = int(snapshot["counter"])
        if hasattr(g, "commands") and hasattr(g, "n"):
            g.commands = [" ".join(str(c).lower().split()) for c in history[-g.n:]]
        return g
    cg = _ClockGate(settings["selfeval_turns"], settings["random_turns"], rng)
    cg.counter = int(snapshot["counter"])
    return cg


def play_base_game(agent, path, max_steps=100, loop_window=20, loop_max_distinct=2):
    """Plays one base game and captures the exact pre-turn agent snapshot at every turn t."""
    with engine_mod._env_lock:
        env = make_env(path, max_steps)
    try:
        start = time.perf_counter()
        with engine_mod._env_lock:
            obs, infos = env.reset()
        max_score = infos["max_score"]
        score, done, moves = 0, False, 0
        won, lost = False, False
        trajectory = [(0, 0, 0.0)]
        loop_pairs = []
        loop = False
        history_commands = []
        snapshots = []
        last_think_turn = None
        last_score_turn = 0
        saw_cookbook = bool(COOKBOOK_RE.search(obs))

        while not done:
            clean_obs = _strip_status_bar(obs)
            just_read_cookbook = bool(COOKBOOK_RE.search(obs)) or (
                bool(history_commands) and "cookbook" in history_commands[-1].lower()
            )
            if just_read_cookbook:
                saw_cookbook = True
            room = _parse_room(obs)
            has_kept = agent.last_reasoning is not None and bool(agent.pieces[agent.last_reasoning])

            snap = dict(
                turn=moves,
                score=score,
                max_score=max_score,
                norm_score=(score / max_score) if max_score else 0.0,
                obs=obs,
                clean_obs=clean_obs,
                history_commands=list(history_commands),
                last_command=history_commands[-1] if history_commands else None,
                last_rejected=_is_rejected(obs, played=moves > 0),
                stuck=_is_stuck(history_commands, window=4),
                since_last_think=(moves - last_think_turn) if last_think_turn is not None else None,
                has_kept_reasoning=has_kept,
                think_count_so_far=agent.selfevaluations,
                turns_since_score=moves - last_score_turn,
                saw_cookbook=saw_cookbook,
                just_read_cookbook=just_read_cookbook,
                room=room,
                in_kitchen=(room == "Kitchen"),
                # Exact agent state before agent.act(obs)
                pieces=list(agent.pieces),
                after_selfeval=bool(agent.after_selfeval),
                last_reasoning=agent.last_reasoning,
                last_thought=agent.last_thought,
                last_summary=agent.last_summary,
                counter=int(agent.counter),
                context_chars=sum(len(p) for p in agent.pieces),
            )

            command = agent.act(obs)
            info = agent.last_move_info or {}
            snap["base_think"] = bool(info.get("think", False))
            snap["base_command"] = command
            snapshots.append(snap)

            if snap["base_think"]:
                last_think_turn = moves

            loop_pairs.append((clean_obs, command))
            history_commands.append(command)
            timestamp = time.perf_counter()
            prev_score = score
            with engine_mod._env_lock:
                obs, score, done, infos = env.step(engine_mod._safe_env_command(command))
            moves += 1
            if score > prev_score:
                last_score_turn = moves
            trajectory.append((moves, score, round(timestamp - start, 3)))
            won, lost = _outcome_flags(score, max_score, done, infos, moves, max_steps)

            if not done and loop_window and len(loop_pairs) >= loop_window \
                    and len(set(loop_pairs[-loop_window:])) <= loop_max_distinct:
                loop = True
                break

        return dict(
            trajectory=trajectory,
            score=score,
            max_score=max_score,
            norm_score=(score / max_score) if max_score else 0.0,
            steps=moves,
            won=won,
            lost=lost,
            loop_stopped=loop,
            seconds=round(time.perf_counter() - start, 1),
            tokens=agent.token_stats(),
            snapshots=snapshots,
        )
    finally:
        with engine_mod._env_lock:
            env.close()


def _stratified_sample(items, count, rng):
    if count <= 0 or not items:
        return []
    if len(items) <= count:
        return list(items)
    n = len(items)
    chosen = []
    for i in range(count):
        lo = int(i * n / count)
        hi = max(lo + 1, int((i + 1) * n / count))
        chosen.append(items[rng.randrange(lo, hi)])
    return chosen


def _is_dagger_focus(snap):
    """True for states in the Round 1 Silence Trap blind spots: repeating/stuck commands, never having thought
    by turn >= 4, long silence (>= 6 turns since last think), or a refused command where the gate stayed silent."""
    if snap.get("stuck"):
        return True
    since = snap.get("since_last_think")
    if since is None and int(snap.get("turn", 0)) >= 4:
        return True
    if since is not None and int(since) >= 6:
        return True
    if snap.get("last_rejected") and not snap.get("base_think"):
        return True
    return False


def select_branch_turns(snapshots, states_per_game, rng, strategy="uniform", focus_fraction=0.5):
    """Selects up to states_per_game turns from a base trajectory.

    - strategy="uniform" (Round 0): deduplicates repeated (clean_obs, last_command) states and stratifies evenly.
    - strategy="dagger"  (Round 2): preserves at least one stuck/long-idle revisit of repeated states and
      dedicates up to `focus_fraction` of the budget to Silence Trap blind-spot states, filling the rest
      with stratified normal-play turns.
    """
    if not snapshots or states_per_game <= 0:
        return []
    if strategy == "uniform":
        seen = set()
        candidates = []
        for snap in snapshots:
            key = (snap["clean_obs"], snap["last_command"])
            if snap["turn"] >= 2 and key in seen:
                continue
            seen.add(key)
            candidates.append(snap)
        return _stratified_sample(candidates, states_per_game, rng)

    seen = set()
    candidates = []
    for snap in snapshots:
        since = snap.get("since_last_think")
        eff_since = int(snap.get("turn", 0)) if since is None else int(since)
        key = (snap["clean_obs"], snap["last_command"], bool(snap.get("stuck")), eff_since >= 6)
        if snap["turn"] >= 2 and key in seen:
            continue
        seen.add(key)
        candidates.append(snap)
    if len(candidates) <= states_per_game:
        return list(candidates)

    focus_cands = [s for s in candidates if _is_dagger_focus(s)]
    normal_cands = [s for s in candidates if not _is_dagger_focus(s)]
    if not focus_cands:
        return _stratified_sample(candidates, states_per_game, rng)

    focus_quota = min(len(focus_cands), max(1, int(round(states_per_game * float(focus_fraction)))))
    chosen = _stratified_sample(focus_cands, focus_quota, rng)
    remaining = states_per_game - len(chosen)
    if remaining > 0:
        chosen.extend(_stratified_sample(normal_cands, remaining, rng))
    if len(chosen) < states_per_game:
        chosen_turns = {s["turn"] for s in chosen}
        leftovers = [s for s in focus_cands if s["turn"] not in chosen_turns]
        chosen.extend(_stratified_sample(leftovers, states_per_game - len(chosen), rng))
    chosen.sort(key=lambda s: s["turn"])
    return chosen


def play_counterfactual_branch(agent, path, snapshot, arm, horizon, keep, rollout_mode,
                               max_steps=100, thought_preview_chars=500):
    """Replays the game to snapshot['turn'], restores agent state, forces THINK or SKIP on step 0,
    and plays up to `horizon` steps."""
    history_commands = snapshot["history_commands"]
    env_max_steps = max_steps + horizon + 5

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
    cont_gate = _make_continuation_gate(rollout_mode, agent.rng, snapshot)
    agent.gate = FirstTurnOverrideGate(first_think=(arm == "think"), continuation_gate=cont_gate)

    with engine_mod._env_lock:
        env = make_env(path, env_max_steps)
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
        scores = [start_score]
        first_rejected = False
        first_thought = ""
        first_capped = False
        first_empty = False
        won, lost = False, False
        steps_played = 0
        total_moves = len(history_commands)

        for step_i in range(horizon):
            if done:
                break
            command = agent.act(obs)
            commands.append(command)
            if step_i == 0:
                if agent.turns:
                    first_capped = bool(agent.turns[0]["capped"])
                first_empty = agent.empty_reasonings > 0
                if arm == "think" and agent.last_thought:
                    first_thought = agent.last_thought[:thought_preview_chars]

            with engine_mod._env_lock:
                obs, score, done, infos = env.step(engine_mod._safe_env_command(command))
            steps_played += 1
            total_moves += 1
            scores.append(score)
            if step_i == 0:
                first_rejected = _is_rejected(obs, played=True)
            won, lost = _outcome_flags(score, max_score, done, infos, total_moves, env_max_steps)

        stats = agent.token_stats()
        delta_score = score - start_score
        delta_norm = (delta_score / max_score) if max_score else 0.0
        return dict(
            arm=arm,
            start_score=start_score,
            end_score=score,
            score=score,          # for Engine.play verbose logging
            max_score=max_score,
            steps=steps_played,   # for Engine.play verbose logging
            loop_stopped=False,   # for Engine.play verbose logging
            delta_score=delta_score,
            delta_norm_score=delta_norm,
            steps_played=steps_played,
            done=bool(done),
            won=won,
            lost=lost,
            first_command=commands[0] if commands else None,
            first_rejected=first_rejected,
            commands=commands,
            scores=scores,
            tokens_generated=stats["generated"],
            tokens_think=stats["generated_thinking"],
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


def branch_return(branch, win_bonus=0.25, death_penalty=0.50):
    """Scalar return R of one counterfactual branch."""
    return (
        float(branch["delta_norm_score"])
        + (win_bonus if branch["won"] else 0.0)
        - (death_penalty if branch["lost"] else 0.0)
    )


def compute_state_summary(think_branches, skip_branches, win_bonus=0.25, death_penalty=0.50):
    """Aggregates K THINK and K SKIP rollouts at one state x_t."""
    def _mean(xs):
        return sum(xs) / len(xs) if xs else 0.0

    r_think = [branch_return(b, win_bonus, death_penalty) for b in think_branches]
    r_skip = [branch_return(b, win_bonus, death_penalty) for b in skip_branches]
    mean_ds_t = _mean([b["delta_score"] for b in think_branches])
    mean_ds_s = _mean([b["delta_score"] for b in skip_branches])
    mean_dn_t = _mean([b["delta_norm_score"] for b in think_branches])
    mean_dn_s = _mean([b["delta_norm_score"] for b in skip_branches])
    loss_t = _mean([1.0 if b["lost"] else 0.0 for b in think_branches])
    loss_s = _mean([1.0 if b["lost"] else 0.0 for b in skip_branches])
    win_t = _mean([1.0 if b["won"] else 0.0 for b in think_branches])
    win_s = _mean([1.0 if b["won"] else 0.0 for b in skip_branches])
    tok_t = _mean([b["tokens_generated"] for b in think_branches])
    tok_s = _mean([b["tokens_generated"] for b in skip_branches])
    think_only_tok = _mean([b["tokens_think"] for b in think_branches])
    return dict(
        mean_r_think=_mean(r_think),
        mean_r_skip=_mean(r_skip),
        delta_q=_mean(r_think) - _mean(r_skip),
        mean_delta_score_think=mean_ds_t,
        mean_delta_score_skip=mean_ds_s,
        delta_score_adv=mean_ds_t - mean_ds_s,
        mean_delta_norm_think=mean_dn_t,
        mean_delta_norm_skip=mean_dn_s,
        delta_norm_adv=mean_dn_t - mean_dn_s,
        loss_rate_think=loss_t,
        loss_rate_skip=loss_s,
        loss_avoided=loss_s - loss_t,
        win_rate_think=win_t,
        win_rate_skip=win_s,
        win_gain=win_t - win_s,
        mean_tokens_think_branch=tok_t,
        mean_tokens_skip_branch=tok_s,
        mean_think_tokens=think_only_tok,
        extra_tokens=tok_t - tok_s,
        win_bonus=win_bonus,
        death_penalty=death_penalty,
    )


def _traj_path(out_dir, level, seed):
    return os.path.join(out_dir, "trajectories", f"level{level}-seed{seed}.json")


def _state_path(out_dir, state_id):
    return os.path.join(out_dir, "states", f"{state_id}.json")


def _compile_jsonl(out_dir, output_jsonl="round0_states.jsonl"):
    states_dir = os.path.join(out_dir, "states")
    if not os.path.isdir(states_dir):
        return 0
    files = sorted(f for f in os.listdir(states_dir) if f.endswith(".json"))
    out_jsonl = os.path.join(out_dir, output_jsonl)
    tmp = out_jsonl + ".tmp"
    count = 0
    with open(tmp, "w") as out_f:
        for name in files:
            with open(os.path.join(states_dir, name)) as in_f:
                record = json.load(in_f)
            out_f.write(json.dumps(record, separators=(",", ":")) + "\n")
            count += 1
    os.replace(tmp, out_jsonl)
    return count


def game_list(cfg, limit_games=None):
    """List of (level, seed) pairs ordered seed-by-seed so partial runs stay balanced across levels."""
    pairs = [(level, seed) for seed in cfg["seeds"] for level in cfg["levels"]]
    if limit_games is not None:
        pairs = pairs[:limit_games]
    return pairs


def dry_run_summary(cfg, out_dir, limit_games=None):
    pairs = game_list(cfg, limit_games)
    done_traj = [p for p in pairs if os.path.exists(_traj_path(out_dir, *p))]
    left_traj = [p for p in pairs if not os.path.exists(_traj_path(out_dir, *p))]
    est_states = len(pairs) * cfg["states_per_game"]
    done_states = 0
    states_dir = os.path.join(out_dir, "states")
    if os.path.isdir(states_dir):
        done_states = sum(1 for f in os.listdir(states_dir) if f.endswith(".json"))
    branches_total = est_states * 2 * cfg["k"]
    # Rough token estimate: ~10k/base game, ~550/think branch, ~40/skip branch
    est_mtok = (len(left_traj) * 10000 + max(0, est_states - done_states) * cfg["k"] * 590) / 1e6
    print(f"Counterfactual config: model={cfg['model']} prompt={cfg['prompt']} base_mode={cfg['base_mode']} "
          f"rollout_mode={cfg['rollout_mode']} keep={cfg['keep']} sampling={cfg['sampling_strategy']}"
          + (f" lora={cfg['lora_path']}" if cfg.get("lora_path") else ""))
    print(f"Games: {cfg['game']} levels={cfg['levels']} seeds={cfg['seeds'][0]}..{cfg['seeds'][-1]} "
          f"({len(pairs)} games total)")
    print(f"Phase 1 (base trajectories): {len(done_traj)} done, {len(left_traj)} left")
    print(f"Phase 2 (counterfactuals):   {done_states} states saved, ~{est_states} target "
          f"(K={cfg['k']} x 2 arms x H={cfg['horizon']} => ~{branches_total} branches)")
    print(f"Output folder: {out_dir} -> {cfg['output_jsonl']} (~{est_mtok:.2f} M generated tokens remaining)")


def run_round0(cfg, out_dir, phase="all", limit_games=None, n_parallel="auto",
               gpu_memory_utilization=0.9, verbose=True):
    """Runs Phase 1 (base trajectories) and/or Phase 2 (counterfactual branching).
    Both phases are resumable and reuse one loaded vLLM Engine."""
    os.makedirs(out_dir, exist_ok=True)
    _atomic_json_dump(os.path.join(out_dir, "config.json"), cfg)

    pairs = game_list(cfg, limit_games)
    pending_traj = [p for p in pairs if not os.path.exists(_traj_path(out_dir, *p))]

    need_phase1 = phase in ("all", "base") and bool(pending_traj)
    need_phase2 = phase in ("all", "branch")

    # Check if we even need to load the engine before Phase 2 state selection
    engine = None
    profile, settings = model_settings(cfg["model"])
    engine_kwargs = dict(settings)
    if cfg.get("lora_path"):
        engine_kwargs["lora_path"] = cfg["lora_path"]

    def _ensure_engine():
        nonlocal engine
        if engine is None:
            engine = engine_mod.Engine(cfg["model"], gpu_memory_utilization=gpu_memory_utilization,
                                       seed=cfg["seed"], **engine_kwargs)
        return engine

    try:
        # ---------------- Phase 1: Base trajectories ----------------
        if need_phase1:
            eng = _ensure_engine()
            if verbose:
                print(f"[Phase 1] Playing {len(pending_traj)} base games ({cfg['base_mode']}, {cfg['prompt']})")

            def make_base_job(pair):
                level, seed = pair
                key = ("base", level, seed)

                def make_agent(generate):
                    return SelfEvalAgent(
                        profile, eng.tokenizer, generate, cfg["base_mode"], cfg["prompt"],
                        rng=random.Random(f"round0-base|{cfg['model']}|{cfg['prompt']}|{cfg['base_mode']}|{level}|{seed}"),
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
                _atomic_json_dump(_traj_path(out_dir, level, seed), record)

            t0 = time.perf_counter()
            eng.play(
                [make_base_job(p) for p in pending_traj],
                n_parallel=n_parallel,
                on_result=on_base_result,
                verbose=verbose,
                group=lambda key: "base",
                play_function=play_base_game,
            )
            if verbose:
                print(f"[Phase 1] Done in {(time.perf_counter() - t0) / 60:.1f} min")

        if not need_phase2:
            return out_dir

        # ---------------- Phase 2: Select states & run counterfactual branches ----------------
        selected_states = []
        prefix = str(cfg.get("state_id_prefix") or "")
        output_jsonl = str(cfg.get("output_jsonl") or "round0_states.jsonl")
        for level, seed in pairs:
            tpath = _traj_path(out_dir, level, seed)
            if not os.path.exists(tpath):
                continue
            with open(tpath) as f:
                traj = json.load(f)
            rng = random.Random(f"round0-select|{level}|{seed}|{cfg['states_per_game']}|{cfg['seed']}")
            chosen = select_branch_turns(
                traj["snapshots"],
                cfg["states_per_game"],
                rng,
                strategy=cfg["sampling_strategy"],
                focus_fraction=cfg["dagger_focus_fraction"],
            )
            for snap in chosen:
                state_id = f"{prefix}level{level}-seed{seed}-t{snap['turn']}"
                if os.path.exists(_state_path(out_dir, state_id)):
                    continue
                selected_states.append((state_id, level, seed, traj, snap))

        if not selected_states:
            n_compiled = _compile_jsonl(out_dir, output_jsonl=output_jsonl)
            if verbose:
                print(f"[Phase 2] All states already complete ({n_compiled} states in {output_jsonl})")
            return out_dir

        eng = _ensure_engine()
        k = int(cfg["k"])
        horizon = int(cfg["horizon"])
        if verbose:
            print(f"[Phase 2] Branching {len(selected_states)} states x 2 arms x K={k} (H={horizon}) "
                  f"= {len(selected_states) * 2 * k} branches")

        # Accumulate finished branches per state_id; flush atomically as soon as all 2*K complete
        state_meta = {}
        state_buffers = {}
        jobs = []

        for state_id, level, seed, traj, snap in selected_states:
            state_meta[state_id] = (level, seed, traj, snap)
            state_buffers[state_id] = dict(think=[None] * k, skip=[None] * k, remaining=2 * k)
            # Queue all 2*K branches of the SAME state consecutively so vLLM prefix caching hits maximally
            for arm in ("think", "skip"):
                for r_idx in range(k):
                    key = (state_id, arm, r_idx)

                    def _make_agent(generate, _sid=state_id, _arm=arm, _r=r_idx):
                        return SelfEvalAgent(
                            profile, eng.tokenizer, generate, "0", cfg["prompt"],
                            rng=random.Random(f"round0-branch|{_sid}|{_arm}|{_r}|{cfg['seed']}"),
                        )

                    play_kwargs = dict(
                        path=game_path(cfg["game"], level, seed),
                        snapshot=snap,
                        arm=arm,
                        horizon=horizon,
                        keep=cfg["keep"],
                        rollout_mode=cfg["rollout_mode"],
                        max_steps=cfg["max_steps"],
                        thought_preview_chars=cfg["thought_preview_chars"],
                    )
                    jobs.append((key, _make_agent, play_kwargs))

        completed_states = [0]

        def on_branch_result(key, agent, result):
            state_id, arm, r_idx = key
            buf = state_buffers[state_id]
            branch_rec = {kk: vv for kk, vv in result.items() if kk not in ("score", "steps", "loop_stopped")}
            branch_rec["rollout_idx"] = r_idx
            buf[arm][r_idx] = branch_rec
            buf["remaining"] -= 1
            if buf["remaining"] == 0:
                level, seed, traj, snap = state_meta.pop(state_id)
                del state_buffers[state_id]
                summary = compute_state_summary(
                    buf["think"], buf["skip"],
                    win_bonus=cfg["win_bonus"], death_penalty=cfg["death_penalty"],
                )
                state_record = dict(
                    state_id=state_id,
                    model=cfg["model"],
                    prompt=cfg["prompt"],
                    base_mode=cfg["base_mode"],
                    rollout_mode=cfg["rollout_mode"],
                    keep=cfg["keep"],
                    game=cfg["game"],
                    level=level,
                    seed=seed,
                    horizon=horizon,
                    k=k,
                    base_game_score=traj["score"],
                    base_game_max_score=traj["max_score"],
                    base_game_won=traj["won"],
                    base_game_lost=traj["lost"],
                    base_game_steps=traj["steps"],
                    # Snapshot fields (including exact pieces for future Gate-LoRA training)
                    **snap,
                    think=buf["think"],
                    skip=buf["skip"],
                    summary=summary,
                    created=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                )
                _atomic_json_dump(_state_path(out_dir, state_id), state_record)
                completed_states[0] += 1
                if verbose and (completed_states[0] % 10 == 0 or completed_states[0] == len(selected_states)):
                    print(f"  saved {completed_states[0]}/{len(selected_states)} states "
                          f"(last {state_id}: dQ={summary['delta_q']:+.3f}, "
                          f"dNorm={summary['delta_norm_adv']:+.3f}, "
                          f"lossAvoid={summary['loss_avoided']:+.2f})")

        t0 = time.perf_counter()
        eng.play(
            jobs,
            n_parallel=n_parallel,
            on_result=on_branch_result,
            verbose=verbose,
            group=lambda key: key[1],  # "think" vs "skip" KV occupancy groups
            play_function=play_counterfactual_branch,
        )
        n_compiled = _compile_jsonl(out_dir, output_jsonl=output_jsonl)
        if verbose:
            print(f"[Phase 2] Done in {(time.perf_counter() - t0) / 60:.1f} min -> "
                  f"{n_compiled} total states in {os.path.join(out_dir, output_jsonl)}")
        return out_dir
    finally:
        if engine is not None:
            engine.close()


def main():
    os.environ.setdefault("VLLM_USE_FLASHINFER_SAMPLER", "0")  # match run_remote.py
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("config", nargs="?", default=None, help="YAML config file (e.g. rl_configs/round0_cooking_8b.yaml)")
    parser.add_argument("--out", default="results_round0", help="output directory (resumable)")
    parser.add_argument("--model", help="override model name")
    parser.add_argument("--prompt", help="override prompt (e.g. CoT+strictnothink)")
    parser.add_argument("--base-mode", help="override base collection mode (e.g. lgrand25, lr4, lglora50)")
    parser.add_argument("--rollout-mode", help="override continuation mode (e.g. 0, lgrand25)")
    parser.add_argument("--keep", choices=["none", "last", "previous", "all"], help="override kept reasoning policy")
    parser.add_argument("--lora-path", help="optional PEFT LoRA adapter folder for on-policy base_mode (e.g. lglora50)")
    parser.add_argument("--sampling-strategy", choices=["uniform", "dagger"], help="state selection strategy")
    parser.add_argument("--levels", help="comma-separated levels (e.g. 2,4,6,8)")
    parser.add_argument("--seeds", help="seed range or comma list (e.g. 1-10)")
    parser.add_argument("--states-per-game", type=int, help="states sampled per base trajectory")
    parser.add_argument("--k", type=int, help="rollouts per arm (THINK and SKIP)")
    parser.add_argument("--horizon", type=int, help="branch horizon H in turns")
    parser.add_argument("--limit-games", type=int, help="cap number of base games (e.g. 4 for a pilot)")
    parser.add_argument("--phase", choices=["all", "base", "branch"], default="all")
    parser.add_argument("--n-parallel", default=os.environ.get("N_PARALLEL", "auto"),
                        help="parallel jobs or 'auto'")
    parser.add_argument("--gpu-memory-utilization", type=float, default=0.9)
    parser.add_argument("--dry-run", action="store_true", help="show plan and remaining work without loading GPU")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    cfg = load_config(args.config, overrides=dict(
        model=args.model,
        prompt=args.prompt,
        base_mode=args.base_mode,
        rollout_mode=args.rollout_mode,
        keep=args.keep,
        lora_path=args.lora_path,
        sampling_strategy=args.sampling_strategy,
        levels=args.levels,
        seeds=args.seeds,
        states_per_game=args.states_per_game,
        k=args.k,
        horizon=args.horizon,
    ))
    if args.dry_run:
        dry_run_summary(cfg, args.out, limit_games=args.limit_games)
        return
    n_parallel = args.n_parallel if args.n_parallel == "auto" else int(args.n_parallel)
    run_round0(cfg, args.out, phase=args.phase, limit_games=args.limit_games,
               n_parallel=n_parallel, gpu_memory_utilization=args.gpu_memory_utilization,
               verbose=not args.quiet)


if __name__ == "__main__":
    main()
