"""Unit & end-to-end tests for Round 2.5 Hindsight Counterfactual Backtracking (backtrack.py)."""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from transformers import AutoTokenizer

import backtrack
import counterfactual as cf
import engine
import gate_lora
import run
import train_gate_lora
from profiles import Qwen3

TOKENIZER = AutoTokenizer.from_pretrained("Qwen/Qwen3-4B")


def test_find_loop_start_and_targets():
    # 1. Loop-stopped game: 4 normal turns, then 20 turns of repeating (livingroom/corridor)
    snaps = []
    for t in range(24):
        if t < 4:
            obs, cmd, stuck = f"Room {t}", f"go dir{t}", False
        else:
            obs = "Livingroom" if t % 2 == 0 else "Corridor"
            cmd = "go south" if t % 2 == 0 else "go north"
            stuck = t >= 7  # 4th repeated command in loop
        snaps.append(dict(turn=t, clean_obs=obs, base_command=cmd, base_think=False, stuck=stuck))
    traj_loop = dict(snapshots=snaps, loop_stopped=True, won=False, score=0, max_score=5, norm_score=0.0, steps=24)
    assert backtrack.is_target_game(traj_loop, "loop_and_stall")
    assert backtrack.is_target_game(traj_loop, "loop_only")
    t_start, kind = backtrack.find_loop_start(traj_loop, loop_window=20, loop_max_distinct=2)
    assert t_start == 7 and kind == "loop_entry_stuck", (t_start, kind)
    assert t_start < 20  # NOT step T-1!

    # 2. Zero-score multi-room wandering stall (no loop_stopped, 40 steps, first revisit at t=6)
    snaps_stall = [
        dict(turn=t, clean_obs=f"Room {t % 4}", base_command=f"go {t % 4}", base_think=False, stuck=False)
        for t in range(40)
    ]
    traj_stall = dict(snapshots=snaps_stall, loop_stopped=False, won=False, score=0, max_score=5, norm_score=0.0, steps=40)
    assert backtrack.is_target_game(traj_stall, "loop_and_stall")
    assert not backtrack.is_target_game(traj_stall, "loop_only")
    t_s, kind_s = backtrack.find_loop_start(traj_stall)
    assert t_s == 4 and kind_s == "stall_first_revisit", (t_s, kind_s)

    # 3. Won game is never targeted
    traj_win = dict(snapshots=snaps[:5], loop_stopped=False, won=True, score=5, max_score=5, norm_score=1.0, steps=5)
    assert not backtrack.is_target_game(traj_win, "loop_and_stall")
    assert not backtrack.is_target_game(traj_win, "all_failed")
    print("ok find_loop_start & is_target_game")


def test_loragate_continuation_warmup():
    import random
    snap = dict(
        turn=8,
        since_last_think=None,
        counter=8,
        history_commands=["go north", "go south", "go north", "go south"],
    )
    g = cf._make_continuation_gate("lglora35", random.Random(1), snap)
    assert g.name == "lora" and g.threshold_percent == 35
    assert g.turn == 8 and g.last_think_turn is None
    assert g.recent_commands == ["go north", "go south", "go north", "go south"]
    ov = cf.FirstTurnOverrideGate(first_think=True, continuation_gate=g)
    dec0 = ov.decide(None, "obs")
    assert dec0["think"] is True
    assert g.last_think_turn == 8  # updated when step 0 forces THINK!
    ov.after(None, "go east")
    assert g.turn == 9 and g.recent_commands[-1] == "go east"
    print("ok LoraGate continuation warmup + FirstTurnOverrideGate")


def test_end_to_end_backtrack_round0_binary_search_and_drop():
    """Tests 4 distinct synthetic games in one wave:
      - seed 1 (looped): rescued right at Round 0 (`t_loop_start`) -> 1 round only, emits YES state
      - seed 2 (looped): irreversible mistake at t=3 -> Round 0 FAILS, binary search finds exact
                         latest tipping point t*=3 and drops all t>3 FAIL probes!
      - seed 3 (looped): unrescuable even at t=0 -> dropped cleanly (0 records emitted)
      - seed 4 (won):    non-target -> skipped (and pruned when prune_wins=True)
    """
    class FakeEnv:
        def __init__(self, path, max_steps):
            self.seed = int(os.path.basename(path).split("seed")[1].split(".")[0])
            self.max_steps = max_steps
            self.reset()

        def reset(self):
            self.t = 0
            self.score = 0
            self.ruined = False
            self.rescued = False
            return f"Start seed {self.seed}", dict(max_score=4, won=False, lost=False, admissible_commands=[])

        def step(self, cmd):
            self.t += 1
            if self.seed == 4:
                # Winning base game
                self.score = min(4, self.score + 1)
                done = self.score >= 4
                return f"Good step {self.t}", self.score, done, dict(max_score=4, won=done, lost=False)

            if self.seed == 2 and self.t == 5 and cmd != "rescue_cmd" and not self.rescued:
                # Irreversible mistake happened on turn 4 (t transitions 4->5): anything at t>=5 cannot recover!
                self.ruined = True

            if cmd == "rescue_cmd":
                if self.seed == 1:
                    self.rescued = True
                elif self.seed == 2 and not self.ruined:
                    self.rescued = True
                # seed 3 is unrescuable!

            if self.rescued:
                self.score = min(4, self.score + 1)
                done = self.score >= 4
                return f"Rescued step {self.t}", self.score, done, dict(max_score=4, won=done, lost=False)

            # Loop after turn 6 (repeating obs/cmd)
            if self.t >= 6:
                obs = "Stuck room A" if self.t % 2 == 0 else "Stuck room B"
            else:
                obs = f"Explore room {self.t}"
            return obs, self.score, False, dict(max_score=4, won=False, lost=False)

        def close(self):
            pass

    class FakeEngine:
        def __init__(self, model, gpu_memory_utilization=0.9, lora_path=None, **settings):
            self.model = model
            self.tokenizer = TOKENIZER
            self.lora_path = lora_path
            self.lora_meta = gate_lora.load_gate_meta(lora_path) if lora_path else {}
            self.max_model_len = 24576

        def play(self, jobs, n_parallel="auto", on_result=None, verbose=True, group=None, play_function=None):
            def generate(prompt_ids, max_tokens, sampling):
                text = TOKENIZER.decode(prompt_ids, skip_special_tokens=False)
                # Forced THINK turns include the CoT self-eval instruction ("FIRST STEP:")
                if "FIRST STEP:" in text:
                    reply = "<think>I am stuck, let's rescue!</think>rescue_cmd<|im_end|>"
                elif "Rescued step" in text:
                    reply = "continue_win<|im_end|>"
                else:
                    reply = "wander<|im_end|>"
                return TOKENIZER.encode(reply, add_special_tokens=False), False

            def score_tokens(prompt_ids, yes_id, no_id, use_lora=True):
                # Base gate never thinks so seeds 1,2,3 loop cleanly; seed 4 still wins
                return 0.05, -2.9, [no_id], "exact"

            generate.score_tokens = score_tokens
            generate.lora_meta = dict(self.lora_meta)

            for key, make_agent, play_kwargs in jobs:
                agent = make_agent(generate)
                res = play_function(agent, **play_kwargs)
                if on_result is not None:
                    on_result(key, agent, res)

        def close(self):
            pass

    orig_make_env, orig_eng, orig_game_path = cf.make_env, engine.Engine, backtrack.game_path
    try:
        cf.make_env = FakeEnv
        engine.Engine = FakeEngine
        backtrack.game_path = lambda game, level, seed: f"/fake/{game}/level{level}-seed{seed}.z8"

        with tempfile.TemporaryDirectory() as tmp:
            adapter_dir = os.path.join(tmp, "r2_adapter")
            gate_lora.save_gate_meta(adapter_dir, prompt_version="v2", max_prompt_chars=14000)

            cfg = backtrack.load_config(overrides=dict(
                levels=[2],
                seeds="1-4",
                lora_path=adapter_dir,
                base_mode="lglora35",
                continuation_mode="lglora35",
                k=2,
                wave_size=4,
                max_steps=40,
                loop_window=8,
                loop_max_distinct=2,
                min_rescue_gain=0.15,
                max_search_rounds=5,
            ))
            out_dir = os.path.join(tmp, "out")
            rep = backtrack.run_backtrack(cfg, out_dir, n_parallel=1, verbose=False)

            c = rep["counts"]
            assert c["base_games"] == 4, c
            assert c["non_target"] == 1, c                 # seed 4 won
            assert c["target_games"] == 3, c               # seeds 1, 2, 3 looped
            assert c["rescued_at_loop_start"] == 1, c      # seed 1 rescued in Round 0!
            assert c["rescued_by_binary_search"] == 1, c   # seed 2 rescued by binary search!
            assert c["unrescuable"] == 1, c                # seed 3 dropped cleanly!
            assert rep["n_compiled_states"] == 2, rep      # ONLY the 2 rescued states (zero poisoned FAILs!)

            # Check exact rescued turn for seed 2 (mistake happens at t=4->5, so latest rescue is t*=3!)
            by_seed = {g["seed"]: g for g in rep["games"]}
            assert by_seed[1]["status"] == "rescued_at_loop_start"
            assert by_seed[2]["status"] == "rescued_by_binary_search"
            assert by_seed[2]["rescued_turn"] == 4, by_seed[2]  # turn 4 plays rescue_cmd on t 4->5 before ruin!
            assert by_seed[3]["status"] == "unrescuable"

            # Verify round25_states.jsonl integrates seamlessly with train_gate_lora.py!
            jsonl_path = os.path.join(out_dir, "round25_states.jsonl")
            recs = train_gate_lora.load_records([jsonl_path])
            assert len(recs) == 2
            tgts = gate_lora.compute_training_targets(recs)
            assert all(t["label"] == 1.0 for t in tgts), tgts
            assert all(t["delta_norm"] == 1.0 for t in tgts), tgts

            # Verify source_weights works in train_gate_lora.prepare_examples
            tcfg = train_gate_lora.load_train_config(
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "rl_configs", "round25_gate_lora_8b.yaml")
            )
            exs, trunc = train_gate_lora.prepare_examples(recs, tcfg, TOKENIZER)
            assert trunc == 0 and len(exs) == 2
            assert abs(exs[0]["target"]["weight"] - 0.25 * 1.5) < 1e-6

            # Verify resumability: re-running does 0 extra work and preserves all counts
            rep2 = backtrack.run_backtrack(cfg, out_dir, n_parallel=1, verbose=False)
            assert rep2["counts"] == rep["counts"] and rep2["n_compiled_states"] == 2
    finally:
        cf.make_env, engine.Engine, backtrack.game_path = orig_make_env, orig_eng, orig_game_path
    print("ok end-to-end backtrack: Round 0 rescue, binary search exact t*, drop unrescuable, resumability & train_gate_lora integration")


def test_round25_configs_valid():
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    c25 = backtrack.load_config(os.path.join(base, "rl_configs", "round25_backtrack_cooking_8b.yaml"))
    assert c25["base_mode"] == "lglora35" and c25["continuation_mode"] == "lglora35"
    assert c25["levels"] == [2, 4, 6, 8] and c25["seeds"] == list(range(1, 21))
    t25 = train_gate_lora.load_train_config(os.path.join(base, "rl_configs", "round25_gate_lora_8b.yaml"))
    assert t25["prompt_version"] == "v2" and t25["source_weights"].get("round25_states") == 1.5
    e25 = run.load_grid(os.path.join(base, "rl_configs", "round25_eval_cooking_8b.yaml"))
    run.check_modes(e25)
    assert e25["games"]["cooking"] == [1, 3, 5, 7, 9]
    print("ok rl_configs/round25_{backtrack,gate_lora,eval}_cooking_8b.yaml valid")


if __name__ == "__main__":
    test_find_loop_start_and_targets()
    test_loragate_continuation_warmup()
    test_end_to_end_backtrack_round0_binary_search_and_drop()
    test_round25_configs_valid()
