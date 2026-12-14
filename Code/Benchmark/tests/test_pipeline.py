"""run.py and engine.py end to end, without GPU and without TextWorld: a fake vLLM backend answers the requests,
and fake games give a point for every "go north". Checks the records, the skipping of the games already played
(new ones and imported old ones) and the dry run.

    python tests/test_pipeline.py
"""
import json
import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from transformers import AutoTokenizer

import engine
import run
from records import LEGACY_RESULTS, game_path, load_table, record_path

TOKENIZER = AutoTokenizer.from_pretrained("Qwen/Qwen3-4B")


class FakeEnv:
    def __init__(self, path, max_steps):
        self.max_steps, self.steps, self.score = max_steps, 0, 0

    def _obs(self):
        return f"-= Kitchen =-\nA kitchen, {self.score} doors open.\n\n>   -= Kitchen =-{self.score}/{self.steps}"

    def reset(self):
        return self._obs(), {"max_score": 3}

    def step(self, command):
        self.steps += 1
        self.score += command == "go north"
        done = self.score == 3 or self.steps >= self.max_steps
        return self._obs(), self.score, done, {"max_score": 3}

    def close(self):
        pass


class FakeBackend:
    """Answers every request at the next step: self-evaluations go north, normal turns take the key."""

    def __init__(self):
        self.pending = []
        self.requests = 0

    def add_request(self, request_id, prompt, params):
        self.requests += 1
        think = params["max_tokens"] > 100
        text = "<think>\nnorth is the way\n</think>\n\ngo north" if think else "<think>\n\n</think>\n\ntake key"
        self.pending.append((request_id, TOKENIZER.encode(text, add_special_tokens=False) + [TOKENIZER.eos_token_id]))

    def step(self):
        outputs = [types.SimpleNamespace(request_id=request_id, finished=True,
                                         outputs=[types.SimpleNamespace(token_ids=ids, finish_reason="stop")])
                   for request_id, ids in self.pending]
        self.pending = []
        return outputs

    def abort_request(self, ids):
        pass


class FakeEngine(engine.Engine):
    loaded = []
    kv_capacity = None # unknown: "auto" plays engine.FALLBACK_PARALLEL games at a time
    last = None

    def __init__(self, model, gpu_memory_utilization=0.9, **settings):
        FakeEngine.loaded.append(model)
        self.model, self.tokenizer, self.backend = model, TOKENIZER, FakeBackend()
        self.max_model_len = settings["max_model_len"]
        self.description = dict(backend="fake", **settings)
        FakeEngine.last = self

    def _sampling_params(self, max_tokens, sampling):
        return dict(max_tokens=max_tokens, **(sampling or {}))

    def close(self):
        pass


def test_run_grid():
    engine.make_env = FakeEnv
    engine.Engine = FakeEngine
    FakeEngine.loaded = []
    results = tempfile.mkdtemp()
    grid = dict(run.DEFAULTS, models=["Qwen/Qwen3-4B", "Qwen/Qwen3-1.7B"], modes=["0", "er4", "e1"],
                prompts=["CoT"], games={"cooking": [1, 3]}, seeds=[1, 2, 3], max_steps=30, loop_window=10)

    # Qwen3-4B e1 and er4 with CoT on cooking 1/3 seeds 1-3 are old games (experiments 7 and 7e): not played again
    run.run_grid(grid, results, read=[LEGACY_RESULTS], n_parallel=4, verbose=False)
    table = load_table(results)
    assert len(table) == 2 * 3 * 2 * 3 - 12, len(table)
    assert set(table[table.model == "Qwen/Qwen3-4B"]["mode"]) == {"0"}
    assert FakeEngine.loaded == ["Qwen/Qwen3-4B", "Qwen/Qwen3-1.7B"]

    with open(record_path(results, "Qwen/Qwen3-1.7B", "cooking", "CoT", "er4", 3, 2)) as f:
        record = json.load(f)
    assert record["score"] == 3 and record["norm_score"] == 1 and record["source"] == "benchmark"
    assert record["tokens"]["think_turns"] == 3 and record["tokens"]["generated"] > 0
    assert len(record["trajectory"]) == record["steps"] + 1
    assert os.path.exists(record_path(results, "Qwen/Qwen3-1.7B", "cooking", "CoT", "er4", 3, 2)[:-5] + ".log")
    # 0-think never self-evaluates: it takes the key forever, and is stopped as a loop
    zero = table[table["mode"] == "0"]
    assert zero.loop_stopped.all() and (zero.steps == 10).all() and (zero.tokens_think_turns == 0).all()

    # running again plays nothing; a missing record is played again
    os.remove(record_path(results, "Qwen/Qwen3-1.7B", "cooking", "CoT", "0", 1, 1))
    FakeEngine.loaded = []
    run.run_grid(grid, results, read=[LEGACY_RESULTS], verbose=False)
    assert FakeEngine.loaded == ["Qwen/Qwen3-1.7B"] and len(load_table(results)) == 24

    # limit: a pilot of 2 games per model
    other = tempfile.mkdtemp()
    run.run_grid(grid, other, read=[], limit=2, verbose=False)
    assert len(load_table(other)) == 4
    run.summary(grid, results, [LEGACY_RESULTS])
    print("ok run_grid: records, skipping, resuming, limit")


class FakeAgent:
    def __init__(self, tokens):
        self.tokens = tokens

    def context_tokens(self):
        return self.tokens


def test_context_budget():
    budget = engine.ContextBudget(capacity=100000, fraction=0.9, prior=20000, min_parallel=2, max_parallel=6, max_wait=300)
    e1 = lambda tokens=0: (FakeAgent(tokens), "e1")
    # before 3 games of a group end, a game counts for the prior, or for its context if it is already larger
    assert budget.planned([e1(500), e1(30000)]) == 50000
    assert budget.choose(["e1"], [e1()] * 3, now=0) == 0 # 4 x 20000 <= 90000
    assert budget.choose(["e1"], [e1()] * 4, now=0) is None # 5 x 20000 > 90000
    assert budget.choose(["e1"], [e1(80000)], now=0) == 0 # at least 2 games
    assert budget.choose([], [], now=0) is None
    for tokens in (8000, 9000, 10000, 3000):
        budget.ended(FakeAgent(tokens), "0")
    assert budget.expected("0") == 9250 # 75th percentile of its games
    assert budget.expected("e1") == 9250 # fewer than 3 of its own: the games of every group
    assert budget.choose(["0"], [(FakeAgent(0), "0")] * 5, now=0) == 0
    assert budget.choose(["0"], [(FakeAgent(0), "0")] * 6, now=0) is None # max_parallel

    # backfill: the first e1 does not fit (4 x 20000 + 20000 > 90000), the first 0 after it does (+ 9250)
    budget = engine.ContextBudget(capacity=100000, prior=20000, max_wait=300)
    for tokens in (9000, 9000, 9000):
        budget.ended(FakeAgent(tokens), "0")
    for tokens in (20000, 20000, 20000): # e1 has its own estimate (otherwise the 0 games would be its estimate)
        budget.ended(FakeAgent(tokens), "e1")
    playing = [e1()] * 4
    assert budget.choose(["e1", "e1", "0", "0"], playing, now=1000) == 2
    assert budget.choose(["e1", "e1", "0"], playing + [(FakeAgent(0), "0")], now=1100) is None # no room left
    # a 0 would fit (80000 + 9000 <= 90000), but after max_wait seconds the first game waits no more behind the
    # backfill: nothing else starts
    assert budget.choose(["e1", "0"], [e1()] * 4, now=1299) == 1
    assert budget.choose(["e1", "0"], [e1()] * 4, now=1301) is None
    # when it finally fits, it starts, and the waiting time is reset
    assert budget.choose(["e1", "0"], [e1()] * 3, now=1400) == 0
    assert budget.first_waiting_since is None

    # before 3 games of a group end, the games of the other groups that ended are the estimate
    budget = engine.ContextBudget(capacity=100000, prior=20000)
    for tokens in (4000, 5000, 6000):
        budget.ended(FakeAgent(tokens), "0")
    assert budget.expected("e1") == 5500 and budget.expected("0") == 5500
    budget.ended(FakeAgent(9000), "e1")
    assert budget.expected("e1") == 6750 # all four games, until e1 has 3 of its own

    # what an agent holds: the average over the time spent generating, not its final context
    from agent import kv_occupancy
    turns = [dict(prompt=1000, generated=10), dict(prompt=2000, generated=4000), dict(prompt=6000, generated=10)]
    occupancy = kv_occupancy(turns)
    assert occupancy["peak"] == 6010 and abs(occupancy["mean"] - (10 * 1005 + 4000 * 4000 + 10 * 6005) / 4020) < 1e-6
    assert kv_occupancy([]) is None

    class Measured(FakeAgent):
        def kv_occupancy(self):
            return dict(peak=self.tokens, mean=self.tokens / 2)
    budget = engine.ContextBudget(capacity=100000, prior=20000)
    for tokens in (8000, 8000, 8000):
        budget.ended(Measured(tokens), "e1")
    assert budget.expected("e1") == 4000

    # a two-player game: one request at a time, so the larger of the two players, not their sum
    import duel

    class Player:
        def __init__(self, turns, last):
            self.turns, self.last = turns, last

        def context_tokens(self):
            return self.last
    pair = duel.Contestants(Player([dict(prompt=3000, generated=4000)], 7000), Player([dict(prompt=1000, generated=10)], 1010))
    assert pair.context_tokens() == 7000 and pair.kv_occupancy()["peak"] == 7000
    assert duel.Contestants(Player([], 0)).kv_occupancy() is None
    print("ok ContextBudget: expected occupancy, backfill, max_wait, pooled estimates, two-player games")


class ConcurrentGames:
    """Wraps engine.play_game to count the games played at the same time."""

    def __init__(self):
        import threading
        self.lock, self.now, self.max = threading.Lock(), 0, 0
        self.play_game = engine.play_game

    def __call__(self, *args, **kwargs):
        with self.lock:
            self.now += 1
            self.max = max(self.max, self.now)
        try:
            return self.play_game(*args, **kwargs)
        finally:
            with self.lock:
                self.now -= 1


def test_auto_parallel():
    engine.make_env = FakeEnv
    engine.Engine = FakeEngine
    original = engine.play_game

    def run_counting(results):
        engine.play_game = counter = ConcurrentGames()
        try:
            run.run_grid(grid, results, read=[], verbose=False)
        finally:
            engine.play_game = original
        return counter.max
    grid = dict(run.DEFAULTS, models=["Qwen/Qwen3-1.7B"], modes=["er4"], prompts=["CoT"],
                games={"cooking": [1, 3, 5, 7, 9]}, seeds=list(range(1, 9)), max_steps=30, loop_window=10)
    # unknown KV cache size: FALLBACK_PARALLEL games at a time
    assert run_counting(tempfile.mkdtemp()) == engine.FALLBACK_PARALLEL
    # KV cache of 50000 tokens: 2 games of the 20000-token prior at first, then many more once the first games
    # show that the contexts stay small (~1000 tokens), up to max_parallel (64), 40 games in total
    FakeEngine.kv_capacity = 50000
    results = tempfile.mkdtemp()
    most = run_counting(results)
    assert len(load_table(results)) == 40
    assert 8 < most <= 40, most
    FakeEngine.kv_capacity = 300 # too small for 2 games: still at least 2 games at a time
    assert run_counting(tempfile.mkdtemp()) == 2
    FakeEngine.kv_capacity = None
    print(f"ok auto n_parallel: {most} games at a time with a KV cache of 50000 tokens, at least 2")


def test_measured_budget():
    """With vLLM's usage measured for a window, the room comes from it; the target follows the pauses."""
    class FakeAgent:
        def context_tokens(self):
            return 5000
    budget = engine.ContextBudget(capacity=100000, prior=20000, window=60, target=0.92, max_preemptions=5)
    playing = [(FakeAgent(), "e1")] * 4
    # before a full window: the estimates (4 x 20000 + 20000 > 90000)
    budget.measure(0.40, 0, now=0)
    assert not budget.measuring(now=30)
    assert budget.choose(["e1"], playing, now=30) is None
    # a window measured at 40%: room = 92000 - 40000 = 52000, two games of 20000 fit, the third does not
    for t in range(1, 61):
        budget.measure(0.40, 0, now=t)
    assert budget.measuring(now=60)
    assert abs(budget.room(playing, now=60) - 52000) < 1e-6
    assert budget.choose(["e1"], playing, now=60) == 0
    assert budget.choose(["e1"], playing, now=60) == 0
    assert budget.choose(["e1"], playing, now=60) is None # the two just started count until the window passes
    # the started games leave the room estimate after the window (by then they are in the measured mean)
    for t in range(61, 122):
        budget.measure(0.40, 0, now=t)
    assert budget.choose(["e1"], playing, now=121) == 0
    # many pauses in a window: the target goes down by 0.05, once per window
    for t in range(122, 190):
        budget.measure(0.95, (t - 121) // 5, now=t) # 13 pauses in the window
    assert abs(budget.target - 0.87) < 1e-9, budget.target
    # a window without pauses: back up by 0.02, never above the start value
    for t in range(190, 700): # the pauses leave the window first (one more lowering), then +0.02 per window
        budget.measure(0.80, 13, now=t)
    assert abs(budget.target - 0.92) < 1e-9, budget.target
    # no samples in the last window (nothing generated): back to the estimates
    assert not budget.measuring(now=1000)
    # unknown pauses (vLLM where they cannot be counted): the target never changes
    budget = engine.ContextBudget(capacity=100000, window=60)
    for t in range(0, 200):
        budget.measure(0.99, None, now=t)
    assert budget.target == 0.92 and budget.measuring(now=199)
    print("ok measured budget: room from the measured usage, target lowered by pauses and raised back")


def test_kv_usage_display():
    """The status line shows the expected and the actual KV cache usage (read from vLLM's scheduler)."""
    engine.make_env = FakeEnv
    engine.Engine = FakeEngine
    texts = []
    original_show = engine._show
    engine._show = lambda text, handle: texts.append(text)
    grid = dict(run.DEFAULTS, models=["Qwen/Qwen3-1.7B"], modes=["er4"], prompts=["CoT"],
                games={"cooking": [1]}, seeds=[1, 2, 3], max_steps=10, loop_window=10)
    try:
        # vLLM that cannot be read: only the expected usage, said not to be readable
        FakeEngine.kv_capacity = 50000
        run.run_grid(grid, tempfile.mkdtemp(), read=[], verbose=True)
        assert texts and "expected" in texts[-1] and "actual not readable" in texts[-1], texts[-1:]
        assert FakeEngine.last.kv_usage() is None
        # vLLM whose scheduler tells its usage
        texts.clear()
        scheduler = types.SimpleNamespace(kv_cache_manager=types.SimpleNamespace(usage=0.25))
        original_init = FakeEngine.__init__

        def init(self, *args, **kwargs):
            original_init(self, *args, **kwargs)
            self.backend.engine_core = types.SimpleNamespace(engine_core=types.SimpleNamespace(scheduler=scheduler))
            self.preemptions = 2
        FakeEngine.__init__ = init
        try:
            run.run_grid(grid, tempfile.mkdtemp(), read=[], verbose=True)
        finally:
            FakeEngine.__init__ = original_init
        assert FakeEngine.last.kv_usage() == 0.25
        assert "expected" in texts[-1] and "actual 25% on average since the start" in texts[-1], texts[-1]
        assert "0 requests paused (preempted) in the last" in texts[-1] and "2 since the start" in texts[-1], texts[-1]
        print("ok kv usage display:", texts[-1][-120:])
    finally:
        engine._show = original_show
        FakeEngine.kv_capacity = None


def test_grid_files():
    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "grids")
    from profiles import model_settings
    for name in sorted(os.listdir(folder)):
        if name.startswith("duel_"): # two-player games: checked by test_duel.py
            continue
        grid = run.load_grid(os.path.join(folder, name))
        for model in grid["models"]:
            model_settings(model)
        for game, levels in grid["games"].items():
            for level in levels:
                for seed in grid["seeds"]:
                    assert os.path.exists(game_path(game, level, seed)), (game, level, seed)
        print(f"ok {name}: {len(list(run.grid_games(grid)))} games")


def test_model_prompts_and_isolation():
    """Per-model prompts (model_prompts), Engine.close() shutdown, and multi-model subprocess dispatch."""
    grid = run.load_grid(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "grids", "cooking_grounded.yaml"))
    run.check_modes(grid)
    assert run.model_prompts(grid, "openai/gpt-oss-20b") == ["CoT+oneline", "CoT_grounded+oneline"]
    assert run.model_prompts(grid, "Qwen/Qwen3-8B-FP8") == ["CoT", "CoT_grounded"]
    # Engine.close() restores scheduler._preempt_request and shuts down engine_core + model_executor
    closed = []
    orig_preempt = lambda *a, **k: None
    scheduler = types.SimpleNamespace(_preempt_request=lambda *a, **k: None)
    executor = types.SimpleNamespace(shutdown=lambda: closed.append("executor"))
    inner_core = types.SimpleNamespace(scheduler=scheduler, model_executor=executor)
    outer_core = types.SimpleNamespace(engine_core=inner_core, shutdown=lambda: closed.append("core"))
    real_engine = FakeEngine.__bases__[0]
    e = object.__new__(real_engine)
    e.llm = object()
    e.tokenizer = object()
    e.backend = types.SimpleNamespace(engine_core=outer_core, shutdown=lambda: closed.append("backend"))
    e._preempt_restore = (scheduler, orig_preempt)
    e.close()
    assert scheduler._preempt_request is orig_preempt
    assert closed == ["core", "backend", "executor"] and not hasattr(e, "llm") and not hasattr(e, "backend")
    # isolate_models=True dispatches one subprocess per model with unplayed work (skipping done ones)
    spawned = []
    orig_sub = run._run_model_subprocess
    run._run_model_subprocess = lambda script, g, model, *a: spawned.append(model)
    try:
        small = dict(run.DEFAULTS, models=["Qwen/Qwen3-1.7B", "Qwen/Qwen3-4B"], modes=["0"],
                     prompts=["CoT"], games={"cooking": [1]}, seeds=[1])
        run.run_grid(small, tempfile.mkdtemp(), read=[], isolate_models=True, verbose=False)
        assert spawned == ["Qwen/Qwen3-1.7B", "Qwen/Qwen3-4B"], spawned
    finally:
        run._run_model_subprocess = orig_sub
    print("ok model_prompts, Engine.close() shutdown, and multi-model subprocess isolation")


def test_safe_env_command():
    assert engine._safe_env_command("go north") == "go north"
    assert engine._safe_env_command("look\x00around") == "lookaround"
    # Multi-byte UTF-8 characters straddling byte 190 must not raise or leave broken UTF-8
    for pad in (188, 189, 190, 195):
        long_cmd = "a" * pad + "—🚀" * 10
        safe = engine._safe_env_command(long_cmd)
        assert len(safe.encode("utf-8")) <= engine.JERICHO_MAX_COMMAND_BYTES
        assert safe.encode("utf-8").decode("utf-8") == safe
    # play_game() passes the sanitized command to env.step()
    seen = []

    class CaptureEnv:
        def reset(self):
            return "Room", {"max_score": 1}

        def step(self, cmd):
            seen.append(cmd)
            return "Done", 1, True, {"max_score": 1}

        def close(self):
            pass

    class LongAgent:
        def act(self, obs, done=False):
            return ":)" if done else ("x" * 189 + "—tail")

        def _write_log(self, text):
            pass

    orig_make = engine.make_env
    engine.make_env = lambda path, max_steps: CaptureEnv()
    try:
        engine.play_game(LongAgent(), "fake.z8", max_steps=5)
    finally:
        engine.make_env = orig_make
    assert seen == ["x" * 189], seen
    print("ok _safe_env_command (UTF-8 truncation & NUL stripping before env.step)")


def test_levelless_simple_game():
    """Level-less games like `simple` (seed1.z8 .. seed50.z8) use level=None and seed<S>.json/.log paths."""
    assert os.path.exists(game_path("simple", None, 1)), game_path("simple", None, 1)
    assert game_path("simple", None, 1).endswith(os.path.join("simple", "seed1.z8"))
    assert record_path("res", "Qwen/Qwen3-4B", "simple", "CoT", "er4", None, 7).endswith(
        os.path.join("er4", "seed7.json")
    )
    engine.make_env = FakeEnv
    engine.Engine = FakeEngine
    FakeEngine.loaded = []
    results = tempfile.mkdtemp()
    grid = dict(run.DEFAULTS, models=["Qwen/Qwen3-4B"], modes=["0", "er4"],
                prompts=["CoT+nonempty+strictnothink"], games={"simple": [None]},
                seeds=[1, 2], max_steps=10, loop_window=10)
    run.run_grid(grid, results, read=[], n_parallel=2, verbose=False)
    rec_file = record_path(results, "Qwen/Qwen3-4B", "simple", "CoT+nonempty+strictnothink", "er4", None, 1)
    assert os.path.exists(rec_file) and os.path.exists(rec_file[:-5] + ".log")
    rec = json.load(open(rec_file))
    assert rec["level"] is None and rec["seed"] == 1 and rec["log"] == "seed1.log"
    table = load_table(results)
    assert len(table) == 4, len(table)
    # Re-running skips all 4 finished games
    FakeEngine.loaded = []
    run.run_grid(grid, results, read=[], n_parallel=2, verbose=False)
    assert FakeEngine.loaded == [], FakeEngine.loaded
    print("ok level-less simple game: paths, run_grid, skipping, load_table")


if __name__ == "__main__":
    test_grid_files()
    test_context_budget()
    test_auto_parallel()
    test_measured_budget()
    test_kv_usage_display()
    test_model_prompts_and_isolation()
    test_safe_env_command()
    test_levelless_simple_game()
    test_run_grid()
