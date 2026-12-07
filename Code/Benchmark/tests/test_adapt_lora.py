"""Unit & end-to-end tests for Round 3 Native `</think>`-LoRA (adapt_lora.py, train_adapt_lora.py, ladapt)."""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from transformers import AutoTokenizer

import adapt_lora
import agent as agent_mod
import engine
import run
import train_adapt_lora
from profiles import Qwen3
from records import record_path

TOKENIZER = AutoTokenizer.from_pretrained("Qwen/Qwen3-4B")


def test_parse_adapt_modes():
    for mode, expected_keep in [("ladapt", "previous"), ("eadapt", "none"), ("adapt", "all")]:
        s = agent_mod.parse_mode(mode)
        assert s["adaptive"] is True and s["keep"] == expected_keep and s["gate"] is None, (mode, s)
    assert not agent_mod.parse_mode("lr4").get("adaptive", False)
    assert not agent_mod.parse_mode("lglora50").get("adaptive", False)
    print("ok parse: ladapt / eadapt / adapt modes")


def test_close_id_prompt_and_zero_skew():
    close_id = adapt_lora.resolve_close_think_id(TOKENIZER)
    assert close_id == 151668, close_id

    profile = Qwen3()
    captured = []

    def fake_gen(prompt_ids, max_tokens, sampling, use_lora=False):
        assert use_lora is True, "ladapt must pass use_lora=True on single-pass turn"
        captured.append(TOKENIZER.decode(prompt_ids, skip_special_tokens=False))
        # Turn 0: THINK; Turn 1: SKIP (`</think>\n\ngo north`); Turn 2: THINK again
        if len(captured) in (1, 3):
            reply = f"Okay, let's think turn {len(captured)}.</think>\n\ntake item{len(captured)}<|im_end|>"
        else:
            reply = "</think>\n\ngo north<|im_end|>"
        return TOKENIZER.encode(reply, add_special_tokens=False), False

    fake_gen.lora_meta = dict(prompt_version="adapt_v1", max_prompt_chars=14000)
    ag = agent_mod.SelfEvalAgent(profile, TOKENIZER, fake_gen, "ladapt", "CoT+strictnothink")

    for t in range(3):
        obs = f"Room obs {t}"
        expected = adapt_lora.build_adapt_prompt(
            pieces=list(ag.pieces),
            obs=obs,
            profile=profile,
            last_reasoning_idx=ag.last_reasoning,
            max_prompt_chars=14000,
        )
        cmd = ag.act(obs)
        assert captured[-1] == expected, f"train/eval skew at turn {t}"
        assert "[THINKING GATE]" not in captured[-1]
        assert captured[-1].endswith("<|im_start|>assistant\n<think>\n")

    # Verify turn 0 = THINK, turn 1 = SKIP (preserving turn 0 reasoning!), turn 2 = THINK (replacing turn 0)
    stats = ag.token_stats()
    assert stats["gate_turns"] == 0 and stats["generated_gate"] == 0, stats
    assert stats["think_turns"] == 2 and stats["normal_turns"] == 1, stats
    assert stats["selfevaluations"] == 2 and stats["empty_reasonings"] == 0, stats
    # Turn 1 saw turn 0's kept reasoning; turn 2 ALSO saw turn 0's kept reasoning before replacing it!
    assert "Okay, let's think turn 1." in captured[1]
    assert "Okay, let's think turn 1." in captured[2]
    assert "Okay, let's think turn 3." in ag.context
    assert "Okay, let's think turn 1." not in ag.context
    print("ok close_id=151668, zero train/eval skew, single-pass ladapt memory semantics")


def test_malformed_skip_without_close_tag():
    """Guards agent.py:_adaptive_turn when the model emits a plain command without `</think>`."""
    profile = Qwen3()
    replies = [
        ("Let's plan to open the fridge first.</think>\n\nopen fridge<|im_end|>", False),
        # Malformed skip: plain command with NO `</think>` token (not capped)
        ("take milk<|im_end|>", False),
        # Normal skip afterwards: should STILL see Turn 0's kept reasoning!
        ("</think>\n\ngo east<|im_end|>", False),
        # Capped generation without `</think>`: must still be treated as a capped THINK turn
        ("Still thinking endlessly without closing", True),
    ]
    seen_prompts = []

    def fake_gen(prompt_ids, max_tokens, sampling, use_lora=False):
        seen_prompts.append(TOKENIZER.decode(prompt_ids, skip_special_tokens=False))
        text, hit_limit = replies[len(seen_prompts) - 1]
        return TOKENIZER.encode(text, add_special_tokens=False), hit_limit

    fake_gen.lora_meta = dict(prompt_version="adapt_v1", max_prompt_chars=14000)
    ag = agent_mod.SelfEvalAgent(profile, TOKENIZER, fake_gen, "ladapt", "CoT+strictnothink")

    c0 = ag.act("Turn 0 obs")
    assert c0 == "open fridge"
    kept_idx = ag.last_reasoning
    assert kept_idx is not None

    c1 = ag.act("Turn 1 obs")
    assert c1 == "take milk", c1
    assert ag.last_reasoning == kept_idx, "malformed skip must preserve last_reasoning"
    assert ag.turns[-1]["kind"] == "normal" and ag.turns[-1]["think"] is False
    assert ag.turns[-1].get("no_close") is True
    assert ag.selfevaluations == 1, "malformed skip must not increment selfevaluations"
    assert "<think>\n<|im_end|>" not in ag.context

    c2 = ag.act("Turn 2 obs")
    assert c2 == "go east"
    assert "Let's plan to open the fridge first." in seen_prompts[2]

    _ = ag.act("Turn 3 obs")
    assert ag.turns[-1]["kind"] == "think" and ag.turns[-1]["capped"] is True
    assert ag.selfevaluations == 2
    print("ok malformed skip (no </think>) preserved last_reasoning; capped turn still handled as think")


def test_kl_anchor_and_eval_validation():
    """Tests KL-to-base math and `_eval_validation` with `disable_adapter()` when PyTorch is available."""
    try:
        import contextlib
        import torch
        import torch.nn.functional as F
    except ImportError:
        print("skip torch KL math check (torch not installed in local venv)")
        return

    base_logits = torch.tensor([[2.0, 0.5, -1.0, 0.1], [-0.5, 1.5, 0.2, 0.0]], requires_grad=True)
    lora_same = base_logits.detach().clone().requires_grad_(True)
    kl0 = adapt_lora.continuation_kl_loss(lora_same, base_logits)
    assert abs(float(kl0.item())) < 1e-6, kl0.item()

    lora_shift = (base_logits.detach() + torch.tensor([[0.0, 0.0, 1.5, 0.0], [1.0, -0.5, 0.0, 0.0]])).requires_grad_(True)
    kl1 = adapt_lora.continuation_kl_loss(lora_shift, base_logits)
    assert float(kl1.item()) > 0.05, kl1.item()

    # Exact manual forward KL check: E_t[ sum_v p_base * (log p_base - log p_lora) ]
    p_base = F.softmax(base_logits.detach(), dim=-1)
    manual = (p_base * (F.log_softmax(base_logits.detach(), dim=-1) - F.log_softmax(lora_shift, dim=-1))).sum(dim=-1).mean()
    assert abs(float(kl1.item()) - float(manual.item())) < 1e-6, (kl1.item(), manual.item())

    kl1.backward()
    assert lora_shift.grad is not None and torch.all(torch.isfinite(lora_shift.grad))
    assert base_logits.grad is None, "KL anchor must detach base logits"

    # Tiny fake PeftModel with disable_adapter() for _eval_validation
    class FakePeft:
        def __init__(self):
            self.disabled = False
            self.vocab = 8

        def eval(self):
            return self

        @contextlib.contextmanager
        def disable_adapter(self):
            prev = self.disabled
            self.disabled = True
            try:
                yield
            finally:
                self.disabled = prev

        def __call__(self, input_ids, logits_to_keep=1, use_cache=False):
            logits = torch.zeros((1, int(logits_to_keep), self.vocab), dtype=torch.float32)
            # Base favors token 1 on continuations; adapter shifts token 0 toward close_id=2 when enabled
            logits[:, :, 1] = 2.0
            if not self.disabled:
                logits[:, 0, 2] = 3.0
            return type("Out", (), dict(logits=logits))()

    fake_examples = [
        dict(prompt_ids=[1, 2, 3], cont_ids=[2, 4, 5], target=dict(label=0.0, weight=1.0)),
        dict(prompt_ids=[1, 2, 4], cont_ids=[3, 4, 5, 6], target=dict(label=1.0, weight=1.0)),
    ]
    margins, drift = train_adapt_lora._eval_validation(FakePeft(), fake_examples, [0, 1], close_id=2, device="cpu")
    assert len(margins) == 2 and all(m < 0.0 for m in margins), margins
    assert drift["cont_kl"] == 0.0 and drift["cont_kl_skip"] == 0.0 and drift["cont_kl_think"] == 0.0, drift
    assert drift["mid_thought_close_p"] is not None and drift["mid_thought_close_p"] < 0.15, drift
    print("ok KL-to-base math, gradient isolation, and _eval_validation drift metrics")


def test_ladapt_end_to_end_in_engine_and_run_grid():
    class FakeEnv:
        def __init__(self, path, max_steps):
            self.step_i = 0

        def reset(self):
            return "You are in the kitchen. Cookbook on table.", dict(max_score=2, admissible_commands=[])

        def step(self, cmd):
            self.step_i += 1
            done = self.step_i >= 3
            return f"After {cmd} ({self.step_i})", min(self.step_i, 2), done, dict(max_score=2, admissible_commands=[])

        def close(self):
            pass

    class FakeAdaptBackend:
        def __init__(self):
            self.pending = []
            self.lora_calls = 0
            self.non_lora_calls = 0

        def add_request(self, request_id, prompt, sampling_params, lora_request=None):
            if lora_request is not None:
                self.lora_calls += 1
            else:
                self.non_lora_calls += 1
            self.pending.append((request_id, self.lora_calls))

        def step(self):
            outs = []
            for req_id, call_i in self.pending:
                # Call 1: native SKIP (`</think>\n\ntake cookbook`), Call 2: native THINK, Call 3: native SKIP
                if call_i == 2:
                    text = "Let's read the recipe and cook.</think>\n\nread cookbook<|im_end|>"
                else:
                    text = "</think>\n\ntake cookbook<|im_end|>"
                tids = TOKENIZER.encode(text, add_special_tokens=False)
                comp = type("Comp", (), dict(token_ids=tids, finish_reason="stop", logprobs=None))()
                outs.append(type("Out", (), dict(request_id=req_id, finished=True, outputs=[comp]))())
            self.pending = []
            return outs

        def abort_request(self, ids):
            pass

    class FakeAdaptEngine(engine.Engine):
        last = None

        def __init__(self, model, gpu_memory_utilization=0.9, lora_path=None, **settings):
            self.model = model
            self.tokenizer = TOKENIZER
            self.backend = FakeAdaptBackend()
            self.max_model_len = settings.get("max_model_len", 24576)
            self.lora_path = lora_path
            self.lora_meta = dict(prompt_version="adapt_v1", max_prompt_chars=14000)
            self.lora_request = "FAKE_ADAPT_LORA" if lora_path else None
            self.description = dict(backend="fake_adapt", lora_path=lora_path, lora_meta=self.lora_meta)
            FakeAdaptEngine.last = self

        def _sampling_params(self, max_tokens, sampling):
            return dict(max_tokens=max_tokens, **(sampling or {}))

        def close(self):
            pass

    orig_env, orig_eng = engine.make_env, engine.Engine
    try:
        engine.make_env = FakeEnv
        engine.Engine = FakeAdaptEngine
        with tempfile.TemporaryDirectory() as tmp:
            fake_adapter = os.path.join(tmp, "adapt_adapter")
            adapt_lora.save_adapt_meta(fake_adapter)
            grid = dict(
                run.DEFAULTS,
                models=["Qwen/Qwen3-8B-FP8"],
                modes=["ladapt"],
                prompts=["CoT+strictnothink"],
                games={"cooking": [1]},
                seeds=[1],
                max_steps=10,
                loop_window=10,
            )
            res_dir = os.path.join(tmp, "results")
            run.run_grid(grid, res_dir, read=[], n_parallel=1, verbose=False, lora_path=fake_adapter)

            be = FakeAdaptEngine.last.backend
            assert be.lora_calls == 3 and be.non_lora_calls == 0, (be.lora_calls, be.non_lora_calls)
            rec = json.load(open(record_path(res_dir, "Qwen/Qwen3-8B-FP8", "cooking", "CoT+strictnothink", "ladapt", 1, 1)))
            assert rec["score"] == 2 and rec["norm_score"] == 1.0 and rec["steps"] == 3
            assert rec["tokens"]["gate_turns"] == 0 and rec["tokens"]["generated_gate"] == 0
            assert rec["tokens"]["think_turns"] == 1 and rec["tokens"]["normal_turns"] == 2
    finally:
        engine.make_env, engine.Engine = orig_env, orig_eng
    print("ok end-to-end ladapt: unified single-pass Engine + zero gate_turns + run_grid")


def test_round3_configs_and_real_dry_run():
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    t3 = train_adapt_lora.load_train_config(os.path.join(base, "rl_configs", "round3_adapt_lora_8b.yaml"))
    assert t3["close_token"] == "</think>"
    assert t3["cont_kl_weight"] == 0.50 and t3["cont_ce_weight"] == 0.0, t3
    assert t3["source_weights"].get("round25_states") == 1.5
    e3 = run.load_grid(os.path.join(base, "rl_configs", "round3_eval_cooking_8b.yaml"))
    run.check_modes(e3)
    assert e3["modes"] == ["ladapt"] and e3["games"]["cooking"] == [1, 3, 5, 7, 9]

    data_files = [
        os.path.join(base, "results_round0", "round0_states.jsonl"),
        os.path.join(base, "results_round2", "round2_states.jsonl"),
        os.path.join(base, "results_round25", "round25_states.jsonl"),
    ]
    if all(os.path.isfile(p) for p in data_files):
        info = train_adapt_lora.dry_run_summary(t3, data_files, tokenizer=TOKENIZER)
        assert info["n_total"] == 801 and info["truncated"] == 0, info
        assert info["n_train"] == 639 and info["n_val"] == 162, info
        assert info["cont_kl_weight"] == 0.50 and info["cont_ce_weight"] == 0.0, info
    print("ok rl_configs/round3_{adapt_lora,eval_cooking}_8b.yaml & real 801-state dry-run valid")


def test_round31_adapt_v2_noheader_and_header_zero_skew():
    from prompts import PROMPTS

    profile = Qwen3()

    # 1. Verify normalize_adapt_pieces cleans legacy R0/R2/R2.5 pieces while preserving indices
    legacy_pieces = [
        profile.system(PROMPTS["CoT"]["system"]),
        profile.user("Room 0", think=None) + profile.assistant_start,
        profile.answer("look"),
        profile.user("Room 1" + PROMPTS["CoT"]["selfeval"], think=True) + profile.assistant_start,
        "<think>\nPlan 1\n</think>\n\n",
        profile.answer("take apple"),
        profile.user("Room 2", think=False) + profile.assistant_start,
        profile.answer("go east"),
    ]
    norm = adapt_lora.normalize_adapt_pieces(legacy_pieces, profile)
    assert len(norm) == len(legacy_pieces)
    assert norm[0] == profile.system(PROMPTS["CoT_adapt"]["system"])
    assert norm[3] == profile.user("Room 1", think=None) + profile.assistant_start
    assert norm[4] == "<think>\nPlan 1\n</think>\n\n"
    assert norm[6] == profile.user("Room 2", think=None) + profile.assistant_start
    assert "FIRST STEP:" not in "".join(norm)
    assert "/think<|im_end|>" not in "".join(norm)
    assert "/no_think<|im_end|>" not in "".join(norm)

    # 2. Live ladapt vs build_adapt_prompt_from_record: exact zero train/eval skew for BOTH v2 variants
    for pv in ("adapt_v2_noheader", "adapt_v2_header"):
        captured = []

        def fake_gen(prompt_ids, max_tokens, sampling, use_lora=False):
            assert use_lora is True
            captured.append(TOKENIZER.decode(prompt_ids, skip_special_tokens=False))
            # Turn 0: THINK -> "go north"; Turns 1..5: SKIP -> "go north" (triggers repeating at turn 4 & 5!)
            if len(captured) == 1:
                reply = "Let's try going north.</think>\n\ngo north<|im_end|>"
            else:
                reply = "</think>\n\ngo north<|im_end|>"
            return TOKENIZER.encode(reply, add_special_tokens=False), False

        fake_gen.lora_meta = dict(prompt_version=pv, max_prompt_chars=14000)
        ag = agent_mod.SelfEvalAgent(profile, TOKENIZER, fake_gen, "ladapt", "CoT_adapt+strictnothink")

        last_think_t = None
        hist_cmds = []
        for t in range(6):
            obs = f"Room obs {t}"
            since = (t - last_think_t) if last_think_t is not None else None
            rec = dict(
                pieces=list(ag.pieces),
                obs=obs,
                last_reasoning=ag.last_reasoning,
                turn=t,
                since_last_think=since,
                history_commands=list(hist_cmds),
            )
            expected = adapt_lora.build_adapt_prompt_from_record(
                rec, profile, max_prompt_chars=14000, prompt_version=pv
            )
            cmd = ag.act(obs)
            assert captured[-1] == expected, f"{pv} train/eval skew at turn {t}"
            if pv == "adapt_v2_header":
                assert "[STATUS]" in captured[-1]
                # Past turns must NOT leak stale [STATUS] headers into history
                assert captured[-1].count("[STATUS]") == 1, f"stale [STATUS] leaked into history at turn {t}"
            else:
                assert "[STATUS]" not in captured[-1]
                assert "Repeating recent commands" not in captured[-1]
            # Past turns must NOT contain `/think<|im_end|>` — only the current query turn has it
            assert captured[-1].count("/think<|im_end|>") == 1, f"stale /think leaked into history at turn {t}"
            if t == 0:
                last_think_t = 0
            hist_cmds.append(cmd)

        if pv == "adapt_v2_header":
            assert "Turns since last think: 0-2 | Repeating recent commands: no" in captured[0]
            assert "Turns since last think: 3-5 | Repeating recent commands: no" in captured[3]
            assert "Turns since last think: 3-5 | Repeating recent commands: yes" in captured[4]
            assert "Turns since last think: 3-5 | Repeating recent commands: yes" in captured[5]

        # Meta round-trip
        with tempfile.TemporaryDirectory() as tmp:
            meta = adapt_lora.save_adapt_meta(tmp, prompt_version=pv)
            assert meta["prompt_version"] == pv and meta["system_prompt"] == "CoT_adapt"

    # 3. Validate all four Round 3.1 YAML configs + real 801-state dry runs
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    data_files = [
        os.path.join(base, "results_round0", "round0_states.jsonl"),
        os.path.join(base, "results_round2", "round2_states.jsonl"),
        os.path.join(base, "results_round25", "round25_states.jsonl"),
    ]
    for train_yaml, eval_yaml, expected_pv in [
        ("round31a_noheader_adapt_lora_8b.yaml", "round31a_noheader_eval_cooking_8b.yaml", "adapt_v2_noheader"),
        ("round31b_header_adapt_lora_8b.yaml", "round31b_header_eval_cooking_8b.yaml", "adapt_v2_header"),
    ]:
        tcfg = train_adapt_lora.load_train_config(os.path.join(base, "rl_configs", train_yaml))
        assert tcfg["prompt_version"] == expected_pv and tcfg["cont_kl_weight"] == 0.50
        ecfg = run.load_grid(os.path.join(base, "rl_configs", eval_yaml))
        run.check_modes(ecfg)
        assert ecfg["modes"] == ["ladapt"] and ecfg["prompts"] == ["CoT_adapt+strictnothink"]
        if all(os.path.isfile(p) for p in data_files):
            info = train_adapt_lora.dry_run_summary(tcfg, data_files, tokenizer=TOKENIZER)
            assert info["n_total"] == 801 and info["truncated"] == 0 and info["prompt_version"] == expected_pv, info
    print("ok Round 3.1: CoT_adapt, clean history normalization, zero skew (noheader & header), configs & 801-state dry-runs")


def test_round32_ephemeral_eadapt_zero_skew_and_configs():
    from prompts import PROMPTS

    profile = Qwen3()

    # 1. strip_reasoning=True removes ALL <think>...</think> reasoning traces from training history
    legacy_pieces = [
        profile.system(PROMPTS["CoT"]["system"]),
        profile.user("Room 0", think=None) + profile.assistant_start,
        profile.answer("look"),
        profile.user("Room 1" + PROMPTS["CoT"]["selfeval"], think=True) + profile.assistant_start,
        "<think>\nOld thought that must be removed!\n</think>\n\n",
        profile.answer("take apple"),
        profile.user("Room 2", think=False) + profile.assistant_start,
        profile.answer("go east"),
    ]
    eph = adapt_lora.normalize_adapt_pieces(legacy_pieces, profile, strip_reasoning=True, last_reasoning_idx=4)
    assert len(eph) == len(legacy_pieces)
    assert eph[4] == "", f"Expected stripped reasoning piece, got {eph[4]!r}"
    assert "<think>" not in "".join(eph) and "</think>" not in "".join(eph)
    assert "Old thought" not in "".join(eph)
    assert eph[0] == profile.system(PROMPTS["CoT_adapt"]["system"])

    # 2. Live `eadapt` (`keep="none"`) vs `build_adapt_prompt_from_record`: ZERO skew for BOTH ephemeral variants
    for pv in ("adapt_v2_ephemeral", "adapt_v2_ephemeral_header"):
        captured = []

        def fake_gen(prompt_ids, max_tokens, sampling, use_lora=False):
            assert use_lora is True
            captured.append(TOKENIZER.decode(prompt_ids, skip_special_tokens=False))
            # Turn 0: THINK; Turns 1..5: SKIP -> verify turn 0's thought NEVER enters subsequent prompts!
            if len(captured) == 1:
                reply = "Secret thought from turn 0.</think>\n\ngo north<|im_end|>"
            else:
                reply = "</think>\n\ngo north<|im_end|>"
            return TOKENIZER.encode(reply, add_special_tokens=False), False

        fake_gen.lora_meta = dict(prompt_version=pv, max_prompt_chars=14000)
        ag = agent_mod.SelfEvalAgent(profile, TOKENIZER, fake_gen, "eadapt", "CoT_adapt+strictnothink")
        assert ag.keep == "none" and ag.adaptive is True

        last_think_t = None
        hist_cmds = []
        for t in range(6):
            obs = f"Room obs {t}"
            since = (t - last_think_t) if last_think_t is not None else None
            # Simulate a training record that STILL had a reasoning piece before ephemeral stripping
            fake_train_pieces = list(ag.pieces)
            fake_lr = None
            if t >= 1:
                fake_train_pieces.insert(-1, "<think>\nSecret thought from turn 0.\n</think>\n\n")
                fake_lr = len(fake_train_pieces) - 2
            rec = dict(
                pieces=fake_train_pieces,
                obs=obs,
                last_reasoning=fake_lr,
                turn=t,
                since_last_think=since,
                history_commands=list(hist_cmds),
            )
            expected = adapt_lora.build_adapt_prompt_from_record(
                rec, profile, max_prompt_chars=14000, prompt_version=pv
            )
            cmd = ag.act(obs)
            assert captured[-1] == expected, f"{pv} eadapt train/eval skew at turn {t}"
            assert "Secret thought from turn 0." not in captured[-1], f"ephemeral leaked old thought at turn {t}"
            assert ag.last_reasoning is None
            if pv == "adapt_v2_ephemeral_header":
                assert captured[-1].count("[STATUS]") == 1
            else:
                assert "[STATUS]" not in captured[-1]
            if t == 0:
                last_think_t = 0
            hist_cmds.append(cmd)

        if pv == "adapt_v2_ephemeral_header":
            assert "Turns since last think: 3-5 | Repeating recent commands: yes" in captured[4]

        with tempfile.TemporaryDirectory() as tmp:
            meta = adapt_lora.save_adapt_meta(tmp, prompt_version=pv)
            assert meta["prompt_version"] == pv and meta["ephemeral"] is True and meta["system_prompt"] == "CoT_adapt"

    # 3. Validate all Round 3.2, Cooking-100, and OOD Treasure Hunter YAML configs + 801-state dry-runs
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    data_files = [
        os.path.join(base, "results_round0", "round0_states.jsonl"),
        os.path.join(base, "results_round2", "round2_states.jsonl"),
        os.path.join(base, "results_round25", "round25_states.jsonl"),
    ]
    for train_yaml, eval_yaml, expected_pv in [
        ("round32a_eadapt_noheader_adapt_lora_8b.yaml", "round32a_eadapt_noheader_eval_cooking100_8b.yaml", "adapt_v2_ephemeral"),
        ("round32b_eadapt_header_adapt_lora_8b.yaml", "round32b_eadapt_header_eval_cooking100_8b.yaml", "adapt_v2_ephemeral_header"),
    ]:
        tcfg = train_adapt_lora.load_train_config(os.path.join(base, "rl_configs", train_yaml))
        assert tcfg["prompt_version"] == expected_pv
        ecfg = run.load_grid(os.path.join(base, "rl_configs", eval_yaml))
        run.check_modes(ecfg)
        assert ecfg["modes"] == ["eadapt"] and len(ecfg["seeds"]) == 20
        if all(os.path.isfile(p) for p in data_files):
            info = train_adapt_lora.dry_run_summary(tcfg, data_files, tokenizer=TOKENIZER)
            assert info["n_total"] == 801 and info["truncated"] == 0 and info["prompt_version"] == expected_pv, info

    for grid_yaml in (
        "cooking100_baselines_8b.yaml",
        "round25_eval_cooking100_8b.yaml",
        "round25_noheader_eval_cooking100_8b.yaml",
        "ood_treasure_hunter_baselines_8b.yaml",
        "ood_treasure_hunter_gate_lora_8b.yaml",
    ):
        g = run.load_grid(os.path.join(base, "rl_configs", grid_yaml))
        run.check_modes(g)
    print("ok Round 3.2 eadapt (ephemeral noheader & header), Cooking-100 & OOD treasure_hunter configs valid")


if __name__ == "__main__":
    test_parse_adapt_modes()
    test_close_id_prompt_and_zero_skew()
    test_malformed_skip_without_close_tag()
    test_kl_anchor_and_eval_validation()
    test_ladapt_end_to_end_in_engine_and_run_grid()
    test_round3_configs_and_real_dry_run()
    test_round31_adapt_v2_noheader_and_header_zero_skew()
    test_round32_ephemeral_eadapt_zero_skew_and_configs()
