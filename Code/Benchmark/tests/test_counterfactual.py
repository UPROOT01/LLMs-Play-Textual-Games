"""End-to-end offline tests for counterfactual.py (Round 0) and analyze_round0.py.

Runs without GPU and without TextWorld using a deterministic FakeCookingEnv with:
  - Cookbook reading step (examine cookbook -> Recipe #1)
  - Multi-step cooking quest (max_score = 4)
  - A fatal mistake trap ("eat raw potato" -> lost=True) that the fast model falls into unless it
    has a kept plan ("PLAN: cook potato") in its context or thinks on that turn
  - Rejected commands ("That's not a verb I recognise.")

    python tests/test_counterfactual.py
"""
import json
import os
import shutil
import sys
import tempfile
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from transformers import AutoTokenizer

import analyze_round0
import counterfactual
import engine
from records import game_path

TOKENIZER = AutoTokenizer.from_pretrained("Qwen/Qwen3-4B")


class FakeCookingEnv:
    """Deterministic mini-Cooking environment with cookbook, cooking steps, rejection, win, and death."""

    def __init__(self, path, max_steps):
        self.path = path
        self.max_steps = max_steps
        self.reset()

    def _obs(self, body):
        return f"-= Kitchen =-\n{body}\n\n>   -= Kitchen =-{self.score}/{self.steps}"

    def reset(self):
        self.steps = 0
        self.score = 0
        self.stage = 0  # 0: start, 1: cookbook read, 2: took potato, 3: cooked potato, 4: won
        self.done = False
        return self._obs("You are in the Kitchen. There is a cookbook and a raw potato here."), {
            "max_score": 4, "won": False, "lost": False,
        }

    def step(self, command):
        self.steps += 1
        cmd = command.strip().lower()
        won = False
        lost = False
        if cmd == "examine cookbook":
            if self.stage == 0:
                self.stage = 1
                self.score = 1
            body = "Recipe #1: Ingredients: raw potato. Directions: take potato, cook potato, eat meal."
        elif cmd == "take potato":
            if self.stage == 1:
                self.stage = 2
                self.score = 2
                body = "You take the raw potato. It looks tempting to eat."
            else:
                body = "You can't see any such thing."
        elif cmd == "eat raw potato":
            self.done = True
            lost = True
            body = "You eat the raw potato and ruin the meal. *** You lost! ***"
        elif cmd == "cook potato":
            if self.stage == 2:
                self.stage = 3
                self.score = 3
                body = "You cook the potato into a warm meal."
            else:
                body = "You can't do that right now."
        elif cmd == "eat meal":
            if self.stage == 3:
                self.stage = 4
                self.score = 4
                self.done = True
                won = True
                body = "Delicious! *** You won! ***"
            else:
                body = "You can't see any such thing."
        else:
            body = "That's not a verb I recognise."

        if not self.done and self.steps >= self.max_steps:
            self.done = True
        return self._obs(body), self.score, self.done, {"max_score": 4, "won": won, "lost": lost}

    def close(self):
        pass


class FakeCookingBackend:
    """Scripted model that illustrates the exact Round 0 hypothesis:
    - Thinking always chooses the right next step and leaves a plan note ("PLAN: cook potato")
      that lets subsequent fast turns succeed too when keep='previous'.
    - Fast (non-thinking) turns:
      - Stage 0: can examine cookbook without thinking (easy turn -> DeltaQ ~ 0)
      - Stage 1 (after cookbook): fumbles unless it thinks or has a kept plan
      - Stage 2 (holding raw potato): eats raw potato (DIES!) unless it thinks or has a kept plan!
      - Stage 3 (cooked meal): eats meal and wins easily without thinking
    Also checks that +strictnothink prefills "<think>\n\n</think>\n\n" on normal turns.
    """

    def __init__(self):
        self.pending = []
        self.requests = 0
        self.seen_strictnothink = 0

    def add_request(self, request_id, prompt, params):
        self.requests += 1
        text_prompt = TOKENIZER.decode(prompt["prompt_token_ids"], skip_special_tokens=False)
        think = params["max_tokens"] > 100
        if not think and text_prompt.endswith("<think>\n\n</think>\n\n"):
            self.seen_strictnothink += 1

        has_plan = "PLAN: cook potato" in text_prompt
        if "warm meal" in text_prompt:
            cmd = "eat meal"
        elif "tempting to eat" in text_prompt:
            cmd = "cook potato" if (think or has_plan) else "eat raw potato"
        elif "Recipe #1" in text_prompt:
            cmd = "take potato" if (think or has_plan) else "frobnicate"
        else:
            cmd = "examine cookbook"

        if think:
            reply = f"<think>\nPLAN: cook potato carefully, never eat raw potato. Next: {cmd}.\n</think>\n\n{cmd}"
        else:
            reply = cmd
        ids = TOKENIZER.encode(reply, add_special_tokens=False) + [TOKENIZER.eos_token_id]
        self.pending.append((request_id, ids))

    def step(self):
        outputs = [
            types.SimpleNamespace(
                request_id=rid,
                finished=True,
                outputs=[types.SimpleNamespace(token_ids=ids, finish_reason="stop")],
            )
            for rid, ids in self.pending
        ]
        self.pending = []
        return outputs

    def abort_request(self, ids):
        pass


class FakeEngine(engine.Engine):
    kv_capacity = None
    last = None

    def __init__(self, model, gpu_memory_utilization=0.9, **settings):
        self.model = model
        self.tokenizer = TOKENIZER
        self.backend = FakeCookingBackend()
        self.max_model_len = settings["max_model_len"]
        self.description = dict(backend="fake", **settings)
        self.closed = False
        FakeEngine.last = self

    def _sampling_params(self, max_tokens, sampling):
        return dict(max_tokens=max_tokens, **(sampling or {}))

    def close(self):
        self.closed = True


def test_config_and_game_files():
    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "rl_configs", "round0_cooking_8b.yaml")
    cfg = counterfactual.load_config(cfg_path)
    assert cfg["model"] == "Qwen/Qwen3-8B-FP8"
    assert cfg["prompt"] == "CoT+strictnothink"
    assert cfg["levels"] == [2, 4, 6, 8]
    assert cfg["seeds"] == list(range(1, 11))
    for level in cfg["levels"]:
        for seed in cfg["seeds"]:
            p = game_path(cfg["game"], level, seed)
            assert os.path.exists(p), f"missing game file: {p}"
    print("ok rl_configs/round0_cooking_8b.yaml: all 40 training game files exist")


def test_round0_end_to_end_and_resumability():
    orig_make_env = counterfactual.make_env
    orig_engine = engine.Engine
    out_dir = tempfile.mkdtemp(prefix="round0_test_")
    try:
        counterfactual.make_env = FakeCookingEnv
        engine.Engine = FakeEngine

        cfg = counterfactual.load_config(overrides=dict(
            model="Qwen/Qwen3-4B",
            prompt="CoT+strictnothink",
            base_mode="lgrand50",
            rollout_mode="0",
            keep="previous",
            levels=[2, 4],
            seeds=[1, 2],
            max_steps=12,
            loop_window=8,
            states_per_game=6,
            k=3,
            horizon=4,
        ))
        counterfactual.run_round0(cfg, out_dir, n_parallel=4, verbose=False)
        assert FakeEngine.last.closed
        assert FakeEngine.last.backend.seen_strictnothink > 0, "+strictnothink prefill was not used!"

        # Check Phase 1 trajectories
        traj_files = sorted(os.listdir(os.path.join(out_dir, "trajectories")))
        assert len(traj_files) == 4, traj_files

        # Check Phase 2 states and JSONL
        records = analyze_round0.load_states(out_dir)
        assert len(records) >= 8, len(records)
        for rec in records:
            assert len(rec["think"]) == 3 and len(rec["skip"]) == 3
            assert isinstance(rec["pieces"], list) and len(rec["pieces"]) >= 1
            for b in rec["think"]:
                assert b["think_turns"] == 1, f"expected 1 think turn in THINK arm with rollout_mode=0, got {b['think_turns']}"
                assert b["tokens_think"] > 0
            for b in rec["skip"]:
                assert b["think_turns"] == 0, f"expected 0 think turns in SKIP arm with rollout_mode=0, got {b['think_turns']}"

        # Verify stage-2 (danger) or stage-1 (cookbook) states have strictly positive DeltaQ
        cookbook_states = [r for r in records if r["just_read_cookbook"] and not r["has_kept_reasoning"]]
        if cookbook_states:
            mean_cb_dq = sum(r["summary"]["delta_q"] for r in cookbook_states) / len(cookbook_states)
            assert mean_cb_dq > 0.5, f"expected strong positive DeltaQ after cookbook without plan, got {mean_cb_dq}"

        # Verify stage-0 (turn 0, easy examine cookbook) has DeltaQ ~ 0
        t0_states = [r for r in records if r["turn"] == 0]
        assert len(t0_states) == 4
        # On turn 0 with keep='previous', THINK puts PLAN in context which helps turn 1 (stage 1) & turn 2 (stage 2)!
        # So even on turn 0, kept memory yields positive DeltaQ over horizon=4!
        assert all(r["summary"]["delta_q"] > 0 for r in t0_states), \
            [r["summary"]["delta_q"] for r in t0_states]

        # Test resumability: delete 1 state file and re-run -> should run ONLY 6 branches (1 state x 2 arms x K=3)
        state_files = sorted(os.listdir(os.path.join(out_dir, "states")))
        removed = state_files[0]
        os.remove(os.path.join(out_dir, "states", removed))
        counterfactual.run_round0(cfg, out_dir, n_parallel=4, verbose=False)
        assert os.path.exists(os.path.join(out_dir, "states", removed))
        # Exact count: 1 state x (3 think + 3 skip) branches, at most 4 steps each -> <= 24 model calls
        assert 6 <= FakeEngine.last.backend.requests <= 24, FakeEngine.last.backend.requests

        # Test keep="none" (ephemeral): on turn 0, since thought is dropped, turn 1 still fumbles so DeltaQ == 0!
        out_eph = tempfile.mkdtemp(prefix="round0_eph_")
        try:
            cfg_eph = dict(cfg, base_mode="grand50", keep="none", levels=[2], seeds=[1])
            counterfactual.run_round0(cfg_eph, out_eph, n_parallel=4, verbose=False)
            eph_recs = analyze_round0.load_states(out_eph)
            t0_eph = [r for r in eph_recs if r["turn"] == 0][0]
            assert abs(t0_eph["summary"]["delta_q"]) < 1e-9, \
                f"expected 0 DeltaQ on easy turn 0 when keep='none', got {t0_eph['summary']['delta_q']}"
        finally:
            shutil.rmtree(out_eph, ignore_errors=True)

        # Test analyze_round0 end-to-end
        rep = analyze_round0.analyze(records, win_bonus=0.25, death_penalty=0.50)
        assert rep["overall"]["n_states"] == len(records)
        assert rep["overall"]["n_games"] == 4
        assert rep["overall"]["mean_dq"] > 0
        assert rep["reliability"]["k"] == 3
        assert len(rep["headroom"]) == 6
        assert len(rep["heuristics"]) >= 5
        assert "just_read_cookbook" in rep["features"]
        print(f"ok end-to-end Round 0 + resumability + keep=none vs previous + analyze_round0 "
              f"({len(records)} states, mean dQ={rep['overall']['mean_dq']:+.3f}, "
              f"loo_r={rep['reliability']['loo_r']:+.3f})")
    finally:
        counterfactual.make_env = orig_make_env
        engine.Engine = orig_engine
        shutil.rmtree(out_dir, ignore_errors=True)


if __name__ == "__main__":
    test_config_and_game_files()
    test_round0_end_to_end_and_resumability()
