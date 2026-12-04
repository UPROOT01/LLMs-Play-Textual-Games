"""Offline unit and integration tests for Round 1 Gate-LoRA (`gate_lora.py`, `train_gate_lora.py`,
`gate.py`, `engine.py`, and `run.py` LoRA hooks) — no GPU or PyTorch required.

    python tests/test_gate_lora.py
"""
import json
import os
import random
import sys
import tempfile
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from transformers import AutoTokenizer

import agent as agent_module
import engine
import gate
import gate_lora
import run
import train_gate_lora
from profiles import Qwen3
from records import load_table, record_path

TOKENIZER = AutoTokenizer.from_pretrained("Qwen/Qwen3-4B")
PROFILE = Qwen3()


def test_parse_lora_modes():
    assert gate.parse_gate("lora") == ("lora", 50)
    assert gate.parse_gate("lora35") == ("lora", 35)
    assert gate.parse_gate("lora0") == ("lora", 0)
    assert gate.parse_gate("lora100") == ("lora", 100)
    assert agent_module.parse_mode("glora50") == dict(
        selfeval_turns=0, random_turns=False, keep="none", gate="lora50", summarize=False
    )
    assert agent_module.parse_mode("lglora35") == dict(
        selfeval_turns=0, random_turns=False, keep="previous", gate="lora35", summarize=False
    )
    assert agent_module.parse_mode("lglora")["gate"] == "lora"
    for bad in ("glora101", "lglora999", "gloraidle4"):
        try:
            agent_module.parse_mode(bad)
        except ValueError:
            continue
        raise AssertionError(f"Expected ValueError for {bad!r}")
    g = gate.make_gate("lora65")
    assert isinstance(g, gate_lora.LoraGate) and g.threshold == 0.65
    print("ok parse: glora/lglora modes and thresholds")


def test_yes_no_ids_and_prompt_compression():
    yes_id, no_id = gate_lora.resolve_yes_no_ids(TOKENIZER)
    assert TOKENIZER.decode([yes_id]) == "YES"
    assert TOKENIZER.decode([no_id]) == "NO"

    # Build a synthetic long conversation (> 14k chars) where the cookbook recipe is early and
    # kept reasoning is in the middle
    pieces = [PROFILE.system("System prompt.")]
    recipe_piece = PROFILE.user("Recipe #1: dice red potato, roast red potato.", think=None) + PROFILE.assistant_start
    pieces.append(recipe_piece)
    pieces.append(PROFILE.answer("look"))
    for i in range(40):
        pieces.append(PROFILE.user(f"Turn {i}: " + ("filler room description " * 25), think=None) + PROFILE.assistant_start)
        pieces.append(PROFILE.answer("go east"))
    kept_idx = len(pieces)
    pieces.append("<think>\nRemember to dice the red potato!\n</think>\n\n")
    pieces.append(PROFILE.answer("take potato"))

    obs = "You take the red potato."
    prompt = gate_lora.build_gate_prompt(
        pieces=pieces,
        obs=obs,
        profile=PROFILE,
        turn=42,
        since_last_think=3,
        has_kept_reasoning=True,
        last_reasoning_idx=kept_idx,
        max_prompt_chars=5000,
    )
    assert len(prompt) <= 6500, f"Prompt unexpectedly large: {len(prompt)}"
    assert "System prompt." in prompt
    assert "Recipe #1: dice red potato" in prompt, "Pinned recipe piece was dropped!"
    assert "Remember to dice the red potato!" in prompt, "Pinned kept reasoning was dropped!"
    assert "[THINKING GATE]" in prompt
    assert "Turn: 42 | Turns since last think: 3 | Kept reasoning in context: yes" in prompt
    assert prompt.endswith("<|im_start|>assistant\n<think>\n\n</think>\n\n")

    # Verify exact train/inference prompt identity
    rec = dict(
        pieces=pieces,
        obs=obs,
        turn=42,
        since_last_think=3,
        has_kept_reasoning=True,
        last_reasoning=kept_idx,
    )
    assert gate_lora.build_gate_prompt_from_record(rec, PROFILE, max_prompt_chars=5000) == prompt
    print("ok prompt: YES/NO single-token IDs, recipe/reasoning pinning, zero train/eval skew")


def test_targets_split_metrics_and_logprobs():
    # Prob from top logprobs: exact, yes_only, no_only, missing
    yes_id, no_id = gate_lora.resolve_yes_no_ids(TOKENIZER)
    p, m, src = gate_lora.prob_from_top_logprobs({yes_id: -0.2, no_id: -2.2}, yes_id, no_id)
    assert src == "exact" and abs(m - 2.0) < 1e-6 and p > 0.85
    p2, _, src2 = gate_lora.prob_from_top_logprobs({yes_id: types.SimpleNamespace(logprob=-0.01), 999: -5.0}, yes_id, no_id)
    assert src2 == "yes_only" and p2 > 0.99
    p3, _, src3 = gate_lora.prob_from_top_logprobs({no_id: -0.01, 999: -5.0}, yes_id, no_id)
    assert src3 == "no_only" and p3 < 0.01
    p4, _, src4 = gate_lora.prob_from_top_logprobs({999: -0.1}, yes_id, no_id)
    assert src4 == "missing" and p4 is None

    # Synthetic 10-game dataset across seeds 1..10
    records = []
    for seed in range(1, 11):
        for t in range(4):
            helpful = (t % 2 == 0)
            think_b = [dict(delta_norm_score=0.25 if helpful else 0.0, won=False, lost=False, tokens_think=400)] * 3
            skip_b = [dict(delta_norm_score=0.0, won=False, lost=False, tokens_think=0)] * 3
            records.append(
                dict(
                    state_id=f"level2-seed{seed}-t{t}",
                    level=2,
                    seed=seed,
                    turn=t,
                    obs="You are in the kitchen.",
                    pieces=[PROFILE.system("sys")],
                    since_last_think=None if t == 0 else t,
                    has_kept_reasoning=t > 0,
                    last_reasoning=None,
                    last_rejected=helpful,
                    just_read_cookbook=False,
                    saw_cookbook=True,
                    think=think_b,
                    skip=skip_b,
                )
            )

    train_idx, val_idx = gate_lora.split_by_game(records, val_seeds=[9, 10])
    assert len(train_idx) == 32 and len(val_idx) == 8
    assert not (set(records[i]["seed"] for i in train_idx) & set(records[i]["seed"] for i in val_idx))

    targets = gate_lora.compute_training_targets(records)
    # Perfect margins should give AUROC = 1.0
    perfect_margins = [2.0 if t["label"] > 0.5 else -2.0 for t in targets]
    metrics = gate_lora.evaluate_gate_scores(perfect_margins, targets)
    assert metrics["auroc"] == 1.0 and metrics["weighted_auroc"] == 1.0
    assert metrics["budget_curve"]["50%"]["gain_dq"] > metrics["budget_curve"]["50%"]["random_dq"]
    thr = gate_lora.calibrate_thresholds(perfect_margins)
    assert "fire_30%" in thr and thr["fire_30%"]["suggested_mode"].startswith("lglora")

    # Dry-run summary on synthetic JSONL file
    with tempfile.TemporaryDirectory() as tmp:
        jsonl = os.path.join(tmp, "round0_states.jsonl")
        with open(jsonl, "w") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")
        cfg = train_gate_lora.load_train_config(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "rl_configs", "round1_gate_lora_8b.yaml")
        )
        info = train_gate_lora.dry_run_summary(cfg, jsonl, tokenizer=TOKENIZER)
        assert info["n_total"] == 40 and info["n_train"] == 32 and info["n_val"] == 8
    print("ok targets, game-grouped split, metrics, calibration, and train_gate_lora dry-run")


def test_lora_gate_end_to_end_in_engine_and_run_grid():
    yes_id, no_id = gate_lora.resolve_yes_no_ids(TOKENIZER)

    class FakeEnv:
        def __init__(self, path, max_steps):
            self.max_steps, self.steps, self.score = max_steps, 0, 0

        def reset(self):
            return "-= Kitchen =-\nCookbook on table.", {"max_score": 2}

        def step(self, command):
            self.steps += 1
            if command == "go north":
                self.score += 1
            done = self.score >= 2 or self.steps >= self.max_steps
            return f"-= Kitchen =-\nAfter {command}.", self.score, done, {"max_score": 2}

        def close(self):
            pass

    class FakeLoraBackend:
        """Gate requests (logprobs requested) must carry lora_request; player requests must NOT."""

        def __init__(self):
            self.pending = []
            self.gate_calls = 0
            self.player_calls = 0

        def add_request(self, request_id, prompt, params, lora_request=None):
            if params.get("logprobs"):
                assert lora_request == "FAKE_LORA_REQ", f"Gate request missing LoRA: {lora_request!r}"
                self.gate_calls += 1
                # Alternate high prob (think) on odd calls, low prob (skip) on even calls
                if self.gate_calls % 2 == 1:
                    lps = [{yes_id: types.SimpleNamespace(logprob=-0.1), no_id: types.SimpleNamespace(logprob=-2.5)}]
                    tok_ids = [yes_id]
                else:
                    lps = [{yes_id: types.SimpleNamespace(logprob=-2.5), no_id: types.SimpleNamespace(logprob=-0.1)}]
                    tok_ids = [no_id]
                self.pending.append((request_id, tok_ids, lps))
            else:
                assert lora_request is None, f"Player request must stay frozen (no LoRA), got {lora_request!r}"
                self.player_calls += 1
                think = params["max_tokens"] > 100
                text = "<think>\nplan north\n</think>\n\ngo north" if think else "look"
                ids = TOKENIZER.encode(text, add_special_tokens=False) + [TOKENIZER.eos_token_id]
                self.pending.append((request_id, ids, None))

        def step(self):
            outs = []
            for request_id, ids, lps in self.pending:
                comp = types.SimpleNamespace(token_ids=ids, finish_reason="stop", logprobs=lps)
                outs.append(types.SimpleNamespace(request_id=request_id, finished=True, outputs=[comp]))
            self.pending = []
            return outs

        def abort_request(self, ids):
            pass

    class FakeLoraEngine(engine.Engine):
        kv_capacity = None
        last = None

        def __init__(self, model, gpu_memory_utilization=0.9, lora_path=None, **settings):
            self.model = model
            self.tokenizer = TOKENIZER
            self.backend = FakeLoraBackend()
            self.max_model_len = settings.get("max_model_len", 40960)
            self.lora_path = lora_path
            self.lora_request = "FAKE_LORA_REQ" if lora_path else None
            self.description = dict(backend="fake_lora", lora_path=lora_path)
            FakeLoraEngine.last = self

        def _sampling_params(self, max_tokens, sampling):
            return dict(max_tokens=max_tokens, **(sampling or {}))

        def close(self):
            pass

    orig_env, orig_eng = engine.make_env, engine.Engine
    try:
        engine.make_env = FakeEnv
        engine.Engine = FakeLoraEngine
        with tempfile.TemporaryDirectory() as tmp:
            fake_adapter = os.path.join(tmp, "adapter")
            os.makedirs(fake_adapter)
            grid = dict(
                run.DEFAULTS,
                models=["Qwen/Qwen3-8B-FP8"],
                modes=["lglora50"],
                prompts=["CoT+strictnothink"],
                games={"cooking": [1]},
                seeds=[1],
                max_steps=10,
                loop_window=10,
            )
            res_dir = os.path.join(tmp, "results")
            run.run_grid(grid, res_dir, read=[], n_parallel=1, verbose=False, lora_path=fake_adapter)

            be = FakeLoraEngine.last.backend
            assert be.gate_calls == 3 and be.player_calls == 3, (be.gate_calls, be.player_calls)
            rec = json.load(open(record_path(res_dir, "Qwen/Qwen3-8B-FP8", "cooking", "CoT+strictnothink", "lglora50", 1, 1)))
            assert rec["score"] == 2 and rec["norm_score"] == 1.0 and rec["steps"] == 3
            assert rec["tokens"]["gate_turns"] == 3 and rec["tokens"]["generated_gate"] == 3
            assert rec["tokens"]["think_turns"] == 2 and rec["tokens"]["normal_turns"] == 1
            assert rec["settings"]["lora_path"] == fake_adapter
    finally:
        engine.make_env, engine.Engine = orig_env, orig_eng
    print("ok end-to-end: LoraGate + Engine LoRARequest isolation + logprob scoring + run_grid")


def test_real_round0_configs():
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    cfg = train_gate_lora.load_train_config(os.path.join(base, "rl_configs", "round1_gate_lora_8b.yaml"))
    assert cfg["lora_r"] == 16 and cfg["val_seeds"] == [9, 10] and cfg["prompt_version"] == "v1"
    ev = run.load_grid(os.path.join(base, "rl_configs", "round1_eval_cooking_8b.yaml"))
    run.check_modes(ev)
    assert ev["games"]["cooking"] == [1, 3, 5, 7, 9]
    print("ok rl_configs/round1_gate_lora_8b.yaml & round1_eval_cooking_8b.yaml valid")


def test_round2_v2_prompt_meta_dagger_and_configs():
    import random
    import counterfactual
    import profiles
    from agent import SelfEvalAgent

    # 1. since_think_bucket & v2 prompt formatting (no 'never' or 'Kept reasoning' shortcut)
    assert gate_lora.since_think_bucket(0, None) == "0-2"
    assert gate_lora.since_think_bucket(4, None) == "3-5"
    assert gate_lora.since_think_bucket(14, None) == "6+"
    assert gate_lora.since_think_bucket(30, 2) == "0-2"
    assert gate_lora.since_think_bucket(30, 5) == "3-5"
    assert gate_lora.since_think_bucket(30, 22) == "6+"

    p_v2 = gate_lora.build_gate_prompt(
        pieces=[Qwen3().system("sys")],
        obs="That's not a verb I recognise.",
        profile=Qwen3(),
        turn=25,
        since_last_think=None,
        has_kept_reasoning=False,
        prompt_version="v2",
        stuck=True,
    )
    assert "Turns since last think: 6+" in p_v2
    assert "Repeating recent commands: yes" in p_v2
    assert "never" not in p_v2.lower()
    assert "Kept reasoning" not in p_v2

    # 2. Zero train/eval skew for v2 via LoraGate + generate.lora_meta
    captured = []

    def fake_gen(ids, max_tokens, sampling):
        return TOKENIZER.encode("go north<|im_end|>", add_special_tokens=False), False

    def fake_score(prompt_ids, yes_id, no_id, use_lora=True):
        captured.append(TOKENIZER.decode(prompt_ids, skip_special_tokens=False))
        return 0.1, -2.2, [no_id], "exact"

    fake_gen.score_tokens = fake_score
    fake_gen.lora_meta = dict(prompt_version="v2", max_prompt_chars=14000)

    agent = SelfEvalAgent(Qwen3(), TOKENIZER, fake_gen, "lglora50", "CoT+strictnothink")
    history = []
    for t in range(6):
        obs = f"Room obs {t}"
        expected = gate_lora.build_gate_prompt(
            pieces=list(agent.pieces),
            obs=obs,
            profile=Qwen3(),
            turn=t,
            since_last_think=None,
            has_kept_reasoning=False,
            prompt_version="v2",
            stuck=gate_lora.is_repeating_commands(history, window=4),
        )
        cmd = agent.act(obs)
        assert captured[-1] == expected, f"v2 train/eval skew at turn {t}"
        history.append(cmd)
    # Turn 4 & 5 had 4 identical "go north" commands prior -> stuck=True in v2!
    assert "Repeating recent commands: no" in captured[3]
    assert "Repeating recent commands: yes" in captured[4]
    assert "Turns since last think: 3-5" in captured[4]

    # 3. gate_lora_meta.json save/load round-trip
    with tempfile.TemporaryDirectory() as tmp:
        assert gate_lora.load_gate_meta(tmp) == {}  # Round 1 adapter without meta -> defaults to v1
        gate_lora.save_gate_meta(tmp, prompt_version="v2", max_prompt_chars=14000)
        meta = gate_lora.load_gate_meta(tmp)
        assert meta["prompt_version"] == "v2" and meta["max_prompt_chars"] == 14000

    # 4. DAgger state selector preserves stuck/long-idle revisits & prioritizes blind-spot states
    snaps = []
    for t in range(25):
        # First 5 turns normal, then 20 turns stuck repeating the same obs+cmd with no thinking
        is_loop = t >= 5
        snaps.append(dict(
            turn=t,
            clean_obs="That's not a verb I recognise." if is_loop else f"Normal obs {t}",
            last_command="roast pepper" if is_loop else f"cmd {t}",
            stuck=(t >= 9),
            since_last_think=None if t >= 5 else (t if t > 0 else None),
            last_rejected=is_loop,
            base_think=(t == 2),
        ))
    chosen_u = counterfactual.select_branch_turns(snaps, 6, random.Random(1), strategy="uniform")
    chosen_d = counterfactual.select_branch_turns(snaps, 6, random.Random(1), strategy="dagger")
    # Uniform drops t>=6 as duplicates of t=5 so it gets 0 stuck states; DAgger preserves & selects stuck states!
    assert sum(1 for s in chosen_u if s["stuck"]) == 0
    assert sum(1 for s in chosen_d if s["stuck"]) >= 1
    assert any(s["turn"] < 5 for s in chosen_d)  # still includes normal turns

    # 5. Multi-dataset loading & game-grouped no-leakage split in train_gate_lora
    with tempfile.TemporaryDirectory() as tmp:
        r0_p = os.path.join(tmp, "round0_states.jsonl")
        r2_p = os.path.join(tmp, "round2_states.jsonl")
        base_rec = dict(
            pieces=[Qwen3().system("sys")], obs="obs", turn=5, since_last_think=5,
            has_kept_reasoning=False, last_reasoning=None, stuck=True, last_rejected=True,
            think=[dict(delta_norm_score=0.2, won=False, lost=False, tokens_think=400)],
            skip=[dict(delta_norm_score=0.0, won=False, lost=False, tokens_think=0)],
        )
        with open(r0_p, "w") as f:
            for s in (1, 9):
                f.write(json.dumps({**base_rec, "state_id": f"level2-seed{s}-t5", "level": 2, "seed": s}) + "\n")
        with open(r2_p, "w") as f:
            for s in (1, 9):
                f.write(json.dumps({**base_rec, "state_id": f"r2-level2-seed{s}-t5", "level": 2, "seed": s}) + "\n")
        recs = train_gate_lora.load_records([r0_p, r2_p])
        assert len(recs) == 4
        assert {r["_source"] for r in recs} == {"round0_states", "round2_states"}
        tr, va = gate_lora.split_by_game(recs, val_seeds=[9, 10])
        assert len(tr) == 2 and len(va) == 2
        assert {recs[i]["seed"] for i in tr} == {1} and {recs[i]["seed"] for i in va} == {9}

    # 6. MAX_MODEL_LEN env override in profiles.py
    old_env = os.environ.get("MAX_MODEL_LEN")
    try:
        os.environ["MAX_MODEL_LEN"] = "24576"
        _, s = profiles.model_settings("Qwen/Qwen3-8B-FP8")
        assert s["max_model_len"] == 24576
    finally:
        if old_env is None:
            os.environ.pop("MAX_MODEL_LEN", None)
        else:
            os.environ["MAX_MODEL_LEN"] = old_env

    # 7. Validate all three Round 2 YAML configs
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    c2 = counterfactual.load_config(os.path.join(base, "rl_configs", "round2_dagger_cooking_8b.yaml"))
    assert c2["base_mode"] == "lglora50" and c2["sampling_strategy"] == "dagger" and c2["state_id_prefix"] == "r2-"
    assert c2["levels"] == [2, 4, 6, 8] and c2["output_jsonl"] == "round2_states.jsonl"
    t2 = train_gate_lora.load_train_config(os.path.join(base, "rl_configs", "round2_gate_lora_8b.yaml"))
    assert t2["prompt_version"] == "v2" and t2["val_seeds"] == [9, 10]
    e2 = run.load_grid(os.path.join(base, "rl_configs", "round2_eval_cooking_8b.yaml"))
    run.check_modes(e2)
    assert e2["games"]["cooking"] == [1, 3, 5, 7, 9]
    print("ok Round 2: v2 prompt/skew, gate_lora_meta, DAgger selector, multi-dataset split, MAX_MODEL_LEN & configs")


def test_round25_noheader_prompt_skew_and_configs():
    from agent import SelfEvalAgent

    # 1. v2_noheader omits Turn / Turns since last think / Repeating recent commands completely
    p_nh = gate_lora.build_gate_prompt(
        pieces=[Qwen3().system("sys")],
        obs="That's not a verb I recognise.",
        profile=Qwen3(),
        turn=25,
        since_last_think=None,
        has_kept_reasoning=False,
        prompt_version="v2_noheader",
        stuck=True,
    )
    assert "[THINKING GATE]" in p_nh
    assert "Answer with a single word: YES or NO." in p_nh
    assert "Turn:" not in p_nh
    assert "Turns since last think" not in p_nh
    assert "Repeating recent commands" not in p_nh
    assert "Kept reasoning" not in p_nh

    # 2. Zero train/eval skew via LoraGate + generate.lora_meta
    captured = []

    def fake_gen(ids, max_tokens, sampling):
        return TOKENIZER.encode("go north<|im_end|>", add_special_tokens=False), False

    def fake_score(prompt_ids, yes_id, no_id, use_lora=True):
        captured.append(TOKENIZER.decode(prompt_ids, skip_special_tokens=False))
        return 0.2, -1.4, [no_id], "exact"

    fake_gen.score_tokens = fake_score
    fake_gen.lora_meta = dict(prompt_version="v2_noheader", max_prompt_chars=14000)

    agent = SelfEvalAgent(Qwen3(), TOKENIZER, fake_gen, "lglora50", "CoT+strictnothink")
    for t in range(5):
        obs = f"Room obs {t}"
        rec = dict(
            pieces=list(agent.pieces),
            obs=obs,
            turn=t,
            since_last_think=None,
            has_kept_reasoning=False,
            last_reasoning=agent.last_reasoning,
            stuck=(t >= 4),
        )
        expected = gate_lora.build_gate_prompt_from_record(
            rec, Qwen3(), max_prompt_chars=14000, prompt_version="v2_noheader"
        )
        agent.act(obs)
        assert captured[-1] == expected, f"v2_noheader train/eval skew at turn {t}"
        assert "Repeating recent commands" not in captured[-1]

    # 3. Validate Round 2.5 no-header YAML configs
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    t25_nh = train_gate_lora.load_train_config(
        os.path.join(base, "rl_configs", "round25_noheader_gate_lora_8b.yaml")
    )
    assert t25_nh["prompt_version"] == "v2_noheader"
    assert t25_nh["source_weights"].get("round25_states") == 1.5
    e25_nh = run.load_grid(os.path.join(base, "rl_configs", "round25_noheader_eval_cooking_8b.yaml"))
    run.check_modes(e25_nh)
    assert e25_nh["modes"] == ["lglora50", "lglora60"] and e25_nh["games"]["cooking"] == [1, 3, 5, 7, 9]
    print("ok Round 2.5 no-header: v2_noheader prompt/skew & configs valid")


if __name__ == "__main__":
    test_parse_lora_modes()
    test_yes_no_ids_and_prompt_compression()
    test_targets_split_metrics_and_logprobs()
    test_lora_gate_end_to_end_in_engine_and_run_grid()
    test_real_round0_configs()
    test_round2_v2_prompt_meta_dagger_and_configs()
    test_round25_noheader_prompt_skew_and_configs()
