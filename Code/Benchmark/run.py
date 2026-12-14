"""Plays the games of a grid (grids/*.yaml) that have not been played yet, one model at a time.

    python run.py grids/tier1.yaml --results /content/drive/MyDrive/LLMs-Play-Textual-Games/Benchmark/results
    python run.py grids/tier1.yaml --dry-run          # only shows what is done and what is left
    python run.py grids/tier1.yaml --model Qwen/Qwen3-8B-FP8 --limit 8   # a pilot: 8 games of one model

A game is skipped if its record exists in the results folder or in one of the folders to read
(by default the old games imported by import_legacy.py), whatever the settings it was played with.
The games are played seed by seed (all the levels and modes of seed 1, then seed 2, ...), so that when a run is
stopped every combination has the same seeds. Stopping and running again resumes from the games not yet saved.
"""
import argparse
import os
import random
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone

import yaml

import json

from records import LEGACY_RESULTS, episode_stem, game_path, model_folder, record_path, save_record

DEFAULTS = dict(prompts=["CoT"], max_steps=100, loop_window=20, loop_max_distinct=2)


def load_grid(path):
    with open(path) as f:
        grid = {**DEFAULTS, **yaml.safe_load(f)}
    grid["modes"] = [str(mode) for mode in grid["modes"]] # 0 is read as a number
    seeds = grid["seeds"]
    if isinstance(seeds, str): # "1-10"
        first, last = (int(n) for n in seeds.split("-"))
        seeds = list(range(first, last + 1))
    grid["seeds"] = list(seeds)
    return grid


def model_prompts(grid, model):
    """Prompts of one model in the grid: model_prompts[model] if set, otherwise grid['prompts']."""
    overrides = grid.get("model_prompts") or {}
    return list(overrides.get(model, grid.get("prompts", ())))


def check_modes(grid):
    """An unknown mode, unknown prompt/option, or a gate that needs the position of a two-player game fails now and
    not after loading the model (the textual games have the gates gfail and grand<p>: gate.TEXTUAL_GATES)."""
    from agent import PROMPT_OPTIONS, parse_mode
    from gate import TEXTUAL_GATES, parse_gate
    from prompts import PROMPTS
    for mode in grid["modes"]:
        gate = parse_mode(mode)["gate"]
        if gate is not None and parse_gate(gate)[0] not in TEXTUAL_GATES:
            raise ValueError(f"mode {mode} is for the two-player games (run_duel.py): the textual games have "
                             f"g{' / g'.join(TEXTUAL_GATES)}")
    for model in grid.get("models", ()):
        for prompt in model_prompts(grid, model):
            base, *options = prompt.split("+")
            if base not in PROMPTS:
                raise ValueError(f"unknown prompt {base!r} (in {prompt!r}): one of {sorted(PROMPTS)}")
            for option in options:
                if option not in PROMPT_OPTIONS:
                    raise ValueError(f"unknown prompt option {option!r} (in {prompt!r}): {', '.join(PROMPT_OPTIONS)}")


def grid_games(grid, models=None):
    """(model, game, prompt, mode, level, seed) of every game of the grid, model by model and seed by seed."""
    for model in grid["models"]:
        if models and model not in models:
            continue
        prompts = model_prompts(grid, model)
        for seed in grid["seeds"]:
            for game, levels in grid["games"].items():
                for level in levels:
                    for prompt in prompts:
                        for mode in grid["modes"]:
                            yield model, game, prompt, mode, level, seed


def is_played(folders, game_id):
    return any(os.path.exists(record_path(folder, *game_id)) for folder in folders)


def token_samples(grid, folders, per_mode=30):
    """Generated tokens of up to per_mode played games of each mode, as a rough estimate of the cost of the games left.
    Only the folders of the models, games and prompts of the grid are listed, and only per_mode records per mode are
    read, spread over all of them: reading every record of a results folder on Google Drive takes minutes."""
    tokens = {}
    for mode in grid["modes"]:
        paths = []
        for folder in folders:
            for model in grid["models"]:
                for game in grid["games"]:
                    for prompt in model_prompts(grid, model):
                        path = os.path.join(folder, model_folder(model), game, prompt, mode)
                        if os.path.isdir(path):
                            paths += [os.path.join(path, name) for name in sorted(os.listdir(path))
                                      if name.endswith(".json")]
        step = max(1, len(paths) / per_mode) # evenly spaced, so that all the levels and models count
        for path in [paths[int(i * step)] for i in range(min(per_mode, len(paths)))]:
            with open(path) as f:
                record = json.load(f)
            if record.get("tokens"):
                tokens.setdefault(mode, []).append(record["tokens"]["generated"])
    return tokens


def played_by_folder(grid, folders, models=None):
    """Prints where the games of the grid already played are: for each folder (e.g. Drive and the git clone), how many
    of them it holds and how many only it holds. A game is skipped when any folder has it."""
    found = {folder: set() for folder in folders}
    games = list(grid_games(grid, models))
    for game_id in games:
        for folder in folders:
            if os.path.exists(record_path(folder, *game_id)):
                found[folder].add(game_id)
    for folder in folders:
        others = set().union(*(found[other] for other in folders if other != folder))
        exists = "" if os.path.isdir(folder) else " (the folder does not exist yet)"
        print(f"{folder}: {len(found[folder])} games of the grid, {len(found[folder] - others)} only here{exists}")
    print(f"played in at least one folder: {len(set().union(*found.values()))} of {len(games)}")


def summary(grid, results, read, models=None):
    """Prints, for every model and mode, how many games are played and how many are left."""
    folders = [results, *read]
    done, left = Counter(), Counter()
    for game_id in grid_games(grid, models):
        (done if is_played(folders, game_id) else left)[game_id[0], game_id[3]] += 1
    tokens = token_samples(grid, folders)
    print(f"{'model':<45}{'mode':>6}{'played':>8}{'left':>6}{'~Mtokens left':>15}")
    for model in grid["models"]:
        if models and model not in models:
            continue
        for mode in grid["modes"]:
            estimate = ""
            if mode in tokens:
                estimate = f"{left[model, mode] * sum(tokens[mode]) / len(tokens[mode]) / 1e6:.1f}"
            print(f"{model:<45}{mode:>6}{done[model, mode]:>8}{left[model, mode]:>6}{estimate:>15}")
    print(f"total: {sum(done.values())} played, {sum(left.values())} left "
          "(the token estimate uses some games already played with the same mode, models, games and prompts of the grid)")


def _run_model_subprocess(script, grid, model, results, read, limit, n_parallel, gpu_memory_utilization, verbose,
                          lora_path=None):
    """Runs one model of a grid in a fresh Python process so the OS reclaims 100% of GPU memory when it finishes."""
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tmp:
        yaml.safe_dump(grid, tmp, sort_keys=False)
        tmp_path = tmp.name
    try:
        cmd = [sys.executable, script, tmp_path, "--results", results, "--model", model,
               "--n-parallel", str(n_parallel), "--gpu-memory-utilization", str(gpu_memory_utilization),
               "--in-process"]
        if limit is not None:
            cmd += ["--limit", str(limit)]
        if lora_path:
            cmd += ["--lora-path", lora_path]
        if not verbose:
            cmd += ["--quiet"]
        cmd += ["--read", *list(read)]
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        subprocess.run(cmd, check=True, env=env)
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def run_grid(grid, results, read=(LEGACY_RESULTS,), models=None, limit=None, n_parallel="auto",
             gpu_memory_utilization=0.9, verbose=True, isolate_models="auto", lora_path=None):
    """Plays the games of the grid (a path or a dict of load_grid()) not yet played, and saves their records in results.
    read: other results folders whose games are not played again. models: only these models of the grid.
    limit: at most this many games per model (e.g. for a pilot).
    n_parallel: games played at the same time, or "auto": as many as fit in the GPU memory (see engine.ContextBudget).
    isolate_models: True runs each model in its own subprocess so the OS reclaims all VRAM between models (preventing
    vLLM V1 multi-model OOM); "auto" isolates whenever >1 model has unplayed games and Engine is not monkeypatched.
    lora_path: optional PEFT LoRA adapter folder for `glora<T>` / `lglora<T>` modes (overrides grid['lora_path'])."""
    import engine as engine_mod
    from agent import SelfEvalAgent
    from profiles import model_settings

    if isinstance(grid, str):
        grid = load_grid(grid)
    check_modes(grid)
    lora_path = lora_path if lora_path is not None else grid.get("lora_path")
    folders = [results, *read]
    selected = [m for m in grid["models"] if not models or m in models]
    pending = [(m, [g for g in grid_games(grid, [m]) if not is_played(folders, g)]) for m in selected]
    if limit is not None:
        pending = [(m, games[:limit]) for m, games in pending]
    with_work = [m for m, games in pending if games]
    use_subprocess = (isolate_models is True) or (
        isolate_models == "auto" and len(with_work) > 1 and engine_mod.Engine.__module__ == "engine"
    )
    if use_subprocess:
        for model, to_play in pending:
            if not to_play:
                print(f"{model}: 0 games to play")
                continue
            print(f"{model}: launching isolated process ({len(to_play)} games to play)")
            _run_model_subprocess(os.path.abspath(__file__), grid, model, results, read,
                                  limit, n_parallel, gpu_memory_utilization, verbose, lora_path=lora_path)
        return

    Engine = engine_mod.Engine
    for model, to_play in pending:
        print(f"{model}: {len(to_play)} games to play")
        if not to_play:
            continue
        profile, settings = model_settings(model)
        engine_kwargs = dict(settings)
        if lora_path:
            engine_kwargs["lora_path"] = lora_path
        engine = Engine(model, gpu_memory_utilization=gpu_memory_utilization, **engine_kwargs)

        def make_job(game_id):
            model, game, prompt, mode, level, seed = game_id
            path = record_path(results, *game_id)
            os.makedirs(os.path.dirname(path), exist_ok=True)

            def make_agent(generate):
                return SelfEvalAgent(profile, engine.tokenizer, generate, mode, prompt,
                                     rng=random.Random("|".join(str(part) for part in game_id)),
                                     log=path[:-len(".json")] + ".log")
            play_kwargs = dict(path=game_path(game, level, seed), max_steps=grid["max_steps"],
                               loop_window=grid["loop_window"], loop_max_distinct=grid["loop_max_distinct"])
            return game_id, make_agent, play_kwargs

        def on_result(game_id, agent, result):
            model, game, prompt, mode, level, seed = game_id
            record = dict(model=model, mode=mode, prompt=prompt, game=game, level=level, seed=seed,
                          score=result["score"], max_score=result["max_score"],
                          norm_score=result["score"] / result["max_score"],
                          steps=result["steps"], loop_stopped=result["loop_stopped"], seconds=result["seconds"],
                          trajectory=result["trajectory"], max_steps=grid["max_steps"],
                          loop_window=grid["loop_window"], loop_max_distinct=grid["loop_max_distinct"],
                          tokens=agent.token_stats(), time_kind="wall", profile=profile.name,
                          settings=engine.description, source="benchmark",
                          log=f"{episode_stem(level, seed)}.log",
                          created=datetime.now(timezone.utc).isoformat(timespec="seconds"))
            save_record(record_path(results, *game_id), record)

        start = time.perf_counter()
        try:
            engine.play([make_job(game_id) for game_id in to_play], n_parallel=n_parallel,
                        on_result=on_result, verbose=verbose,
                        group=lambda game_id: game_id[3]) # the contexts of the games of a mode grow alike
        finally:
            engine.close()
        print(f"{model}: done in {(time.perf_counter() - start) / 60:.0f} min")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("grid", help="grid file, e.g. grids/tier1.yaml")
    parser.add_argument("--results", default="results_new", help="folder where the new records are saved")
    parser.add_argument("--read", nargs="*", default=[LEGACY_RESULTS],
                        help="other results folders whose games are not played again (default: the imported old games)")
    parser.add_argument("--model", nargs="*", help="only these models of the grid")
    parser.add_argument("--limit", type=int, help="at most this many games per model (e.g. a pilot)")
    parser.add_argument("--n-parallel", default="auto",
                        help="games played at the same time, or auto: as many as fit in the GPU memory")
    parser.add_argument("--gpu-memory-utilization", type=float, default=0.9)
    parser.add_argument("--lora-path", default=None, help="optional PEFT LoRA adapter folder for glora/lglora modes")
    parser.add_argument("--dry-run", action="store_true", help="only show what is played and what is left")
    parser.add_argument("--in-process", action="store_true",
                        help="do not spawn one subprocess per model (used internally by isolated runs)")
    parser.add_argument("--quiet", action="store_true", help="suppress per-game progress output")
    args = parser.parse_args()
    grid = load_grid(args.grid)
    if args.dry_run:
        summary(grid, args.results, args.read, args.model)
    else:
        n_parallel = args.n_parallel if args.n_parallel == "auto" else int(args.n_parallel)
        run_grid(grid, args.results, args.read, args.model, args.limit, n_parallel, args.gpu_memory_utilization,
                 verbose=not args.quiet, isolate_models=False if args.in_process else "auto",
                 lora_path=args.lora_path)


if __name__ == "__main__":
    main()
