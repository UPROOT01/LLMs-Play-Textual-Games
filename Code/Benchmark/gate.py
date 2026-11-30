"""The gates: who decides, before each move, whether the agent thinks (modes "g<gate>" of agent.parse_mode()).

The fixed modes think on a clock (e1 every move, r4 about every 4). A gate mode thinks only when its gate says so:
    goracle   the agent first answers without thinking (the fast move); the solver (c4solver.py) checks it: if the fast
              move changes the game-theoretic value (a blunder) or is not legal, the agent thinks instead. The ceiling
              of every gate: it thinks exactly when thinking could repair something. Connect Four only.
    gcrit<k>  the solver says the position is critical: at most k moves (default 1) keep the game value (a forced win,
              a forced block, a single saving move). No model tokens: the gate is the solver. Connect Four only.
    gself     the same model, without thinking, reads the board and answers YES / NO to "does this position need
              careful thought?" (a few tokens). The gate that could be used in practice.
    grand<p>  thinks with probability p% at each move: at the firing rate of another gate, it controls for the
              frequency of thinking alone (our earlier result: thinking more often wins more).
    gsurp     surprise: with the "predict" prompt (duel_prompts.py) the agent says, after each move, which move it
              expects from the other player. After every answer the same model, without thinking, in a context of its
              own, reads what the agent wrote (its reasoning when it thought, and its answer) and extracts the
              expected move (the second context window: the prediction is not parsed by hand only). Before the next
              move the gate compares it with the move the other player actually made: the agent thinks when it is
              surprised (the expected move was not played) or when it had no expectation (nothing extracted). The
              first move of a game is never a surprise (there is nothing to compare).
              Any game: no solver. The regex reading of the answer ("4 (expecting 3)") is recorded too, to measure
              how often the extractor and the answer agree.
    gtactic   a rule on the board, no solver and no model: the agent thinks when a win in one move is on the board, its
              own (to take) or the other player's (to block). Written after the 2026-11-11 measure: without thinking
              a threat is blocked 3-5% of the time, with thinking 40%, and these positions are 23% of the moves.
              Connect Four only (ConnectFour._winning_moves). Between the random gates and the solver's gates.
    gfail     the same idea for the textual games: the agent thinks when the game refused its last command (REJECTED:
              "That's not a verb I recognise", "You can't see any such thing"...). In the cooking games played so far
              thinking raises the share of turns that score 2.4 times after a refused command and 1.3 times after an
              accepted one (THESIS_LOG.md, 2026-11-11). Textual games only: it reads the game's reply.
The two event gates (tactic, fail) can have a second trigger, written after the gate's name, for the turns where
nothing visibly went wrong (written after the 2026-11-13 results: gfail never thinks after an accepted command, and
half of the 1.7B's games end in a loop of accepted commands like "go east" / "go west"):
    g<gate>idle<N>   also thinks when the agent has not thought in its last N turns (gfailidle4, gtacticidle3): a
                     floor under the event, so a run of turns without thinking is at most N turns long.
    gfailstuck<W>    also thinks when the agent is stuck: its last W commands are at most two different ones
                     (gfailstuck4: "go east", "go west", "go east", "go west"). Textual games only. It keeps thinking
                     on every turn until the last W commands are three different ones again.
The decision records which trigger fired (event: the gate's own; second: the idle floor or the stuck check).
A gate mode never thinks on a clock; "lg<gate>" also keeps the last reasoning in the context until the next one
(the "previous" memory of l1), "g<gate>" drops every reasoning (ephemeral, like e1).

Every decision is recorded (gate.py returns a dict per move, saved in the .moves.jsonl of the game by duel.py): the
fast move and its solver score, the solver's view of the position, the gate's answer and its tokens.
"""
import re

from c4solver import analyze_scores, move_quality

GATE_PATTERN = re.compile(r"^(?P<kind>oracle|crit|self|rand|surp|tactic|fail|lora)(?P<second>idle|stuck)?(?P<n>\d*)$")
SECOND_TRIGGERS = {"idle": ("tactic", "fail"), "stuck": ("fail",)} # second trigger -> the gates that can have it
STUCK_MAX_DISTINCT = 2 # stuck: the last W commands are at most this many different ones (as the loop detector of run.py)
TEXTUAL_GATES = ("fail", "rand", "lora") # the gates of the textual games: they need no board (agent.SelfEvalAgent makes them)
DUEL_ONLY_GATES = ("oracle", "crit", "self", "surp", "tactic") # they read the position of a two-player game
# what a textual game answers when it did not understand or could not do the command (memory_analysis.py reads the
# logs with the same pattern)
REJECTED = re.compile(r"(?i)that's not a verb i recognise|i didn't understand|you can't see any such thing|"
                      r"i only understood you as far as|you can't go that way|not something you can|"
                      r"you need to take|you can't|can't see|i beg your pardon|that's not something|"
                      r"is already|but you aren't|you haven't got|you seem to want|nothing happens|what do you want")
REJECTED_HEAD = 300 # characters of the reply read: the refusal is its first sentence
STATUS_BAR = re.compile(r">\s+-=.*") # "> -= Kitchen =-0/38": the room, the score and the moves, after the reply
EXTRACT_MAX_TOKENS = 12 # the extractor answers with a move or NONE
EXTRACT_TAIL = 8000 # characters of the end of a reasoning read by the extractor (the expectation is usually at the end)
EXTRACT_QUESTION = {
    "connect_four": "The text above was written by a Connect Four player who then dropped a disc in column {move}. "
                    "Which column does the player expect the other player to play next? Answer only with the column "
                    "number, or NONE if the text does not say.",
    "chess": "The text above was written by a chess player who then played {move}. Which move does the player expect "
             "the other player to make next? Answer only with the move in standard algebraic notation, or NONE if the "
             "text does not say.",
}
SELF_GATE_MAX_TOKENS = 12 # "<think>\n\n</think>\n\nYES" is 5 tokens for Qwen3
SELF_GATE_QUESTION = ("Before choosing a move: does this position need careful thought (a move that wins at once, "
                      "a threat that must be blocked, or a move that would give the other player a win), or is any "
                      "reasonable move fine? Answer only YES if careful thought is needed, or NO if it is not.")


def parse_gate(name):
    """(kind, parameter) of a gate name: "oracle", "crit" (k), "self", "rand" (percentage), "surp", "tactic",
    "fail". A second trigger ("failidle4") does not change the kind: see parse_second()."""
    match = GATE_PATTERN.match(name)
    if match is None:
        raise ValueError(f"unknown gate {name!r}: oracle, crit<k>, self, surp, tactic, fail or rand<p>")
    kind, n = match["kind"], match["n"]
    if match["second"]:
        parse_second(name) # raises if the gate cannot have it
        return kind, None
    if kind == "rand":
        if not n:
            raise ValueError("grand needs a percentage: e.g. grand30")
        return kind, int(n)
    if kind == "lora":
        pct = int(n) if n else 50
        if not (0 <= pct <= 100):
            raise ValueError(f"glora threshold must be between 0 and 100, got {pct}")
        return kind, pct
    if kind == "crit":
        return kind, int(n) if n else 1
    if n:
        raise ValueError(f"gate {kind!r} takes no number")
    return kind, None


def parse_second(name):
    """(second trigger, its number) of a gate name, or None: "failidle4" -> ("idle", 4), "fail" -> None."""
    match = GATE_PATTERN.match(name)
    if match is None or not match["second"]:
        return None
    kind, second, n = match["kind"], match["second"], match["n"]
    if kind not in SECOND_TRIGGERS[second]:
        raise ValueError(f"gate {kind!r} cannot have the trigger {second!r}: "
                         f"{second} goes with {' / '.join(SECOND_TRIGGERS[second])}")
    minimum = 1 if second == "idle" else STUCK_MAX_DISTINCT + 1
    if not n or int(n) < minimum:
        raise ValueError(f"{kind}{second} needs a number of turns, at least {minimum}: e.g. {kind}{second}4")
    return second, int(n)


def needs_solver(name):
    return parse_gate(name)[0] in ("oracle", "crit")


class Gate:
    """decide(agent, obs) -> dict(think=bool, fast=the agent's preview of its fast answer or None, ...details).
    bind(game) is called by duel.py at the start of a game and before every move, so the gate reads the position;
    after(agent, command) by the agent after every answer (what the gate keeps from it: None for most gates);
    reset() by the agent at the start of a game."""
    name = None

    def __init__(self):
        self.game = None

    def bind(self, game):
        self.game = game

    def reset(self):
        pass

    def decide(self, agent, obs):
        raise NotImplementedError

    def after(self, agent, command):
        return None

    def _position(self):
        """The solver's view of the position (None when there is no solver or the game has no solver)."""
        return None


class SolverGate(Gate):
    def __init__(self, solver):
        super().__init__()
        self.solver = solver

    def _scores(self):
        if self.game is None:
            raise RuntimeError("the gate is not bound to a game")
        if self.game.name != "connect_four":
            raise ValueError(f"the {self.name} gate needs the Connect Four solver: {self.game.name} has none")
        return self.solver.scores(self.game.history)


class OracleGate(SolverGate):
    name = "oracle"

    def decide(self, agent, obs):
        fast = agent.preview(obs)
        move = self.game.parse(fast["command"])
        scores = self._scores()
        quality = move_quality(scores, move) if scores else dict(score=None, cls=None, blunder=None, lost=None)
        think = move is None or bool(quality["blunder"])
        return dict(think=think, fast=fast, fast_move=move, fast_quality=quality,
                    position=analyze_scores(scores) if scores else None,
                    reason="illegal fast answer" if move is None else ("blunder" if think else "fast move keeps the value"))


class CriticalGate(SolverGate):
    name = "crit"

    def __init__(self, solver, k=1):
        super().__init__(solver)
        self.k = k

    def decide(self, agent, obs):
        scores = self._scores()
        position = analyze_scores(scores) if scores else None
        think = position is not None and position["n_safe"] <= self.k
        return dict(think=think, fast=None, position=position,
                    reason=f"{position['n_safe']} safe moves" if position else "no solver scores")


class SelfGate(Gate):
    """The model itself, without thinking, says whether the position needs thought. It reads the board as the agent
    does (the game's observation), in a context of its own: the gate's answer never enters the agent's context."""
    name = "self"

    def decide(self, agent, obs):
        board = self.game.observation(self.game.turn) if self.game is not None else obs
        board = board.rsplit("\n", 1)[0] if self.game is not None else board # without "Your move:"
        profile = agent.profile
        prompt = (profile.system(agent.system_prompt) + profile.user(board + "\n" + SELF_GATE_QUESTION, think=False)
                  + profile.assistant_start + agent._nothink_prefill())
        output_ids, capped = agent._generate(think=False, prompt=prompt, kind="gate", max_tokens=SELF_GATE_MAX_TOKENS)
        answer = agent._clean(agent._decode(output_ids[agent._answer_start(output_ids):]))
        word = re.search(r"\b(yes|no)\b", answer, re.I)
        think = bool(word and word.group(1).lower() == "yes")
        return dict(think=think, fast=None, answer=answer, parsed=word.group(1).lower() if word else None,
                    gate_tokens=len(output_ids), reason="the model says " + (word.group(1).upper() if word else "nothing clear"))


class RandomGate(Gate):
    name = "rand"

    def __init__(self, percent):
        super().__init__()
        self.p = percent / 100

    def decide(self, agent, obs):
        draw = agent.rng.random()
        return dict(think=draw < self.p, fast=None, draw=round(draw, 4), reason=f"p = {self.p}")


class SurpriseGate(Gate):
    """Thinks when the other player did not play the move the agent expected (see the module docstring).
    expected: the move extracted from the agent's last answer (normalized as the game writes its moves), pending: the
    one extracted during the current move (it becomes expected at the next ply: after an illegal answer the agent
    answers again at the same ply, and its expectation must not change under it)."""
    name = "surp"

    def __init__(self):
        super().__init__()
        self.reset()

    def reset(self):
        self.expected = None
        self.pending = None
        self.ply = None

    def bind(self, game):
        if game is not self.game:
            self.reset()
        super().bind(game)

    def decide(self, agent, obs):
        if self.game is None:
            raise RuntimeError("the gate is not bound to a game")
        ply = len(self.game.history)
        if ply != self.ply: # a new move: what was extracted during the last one is now the expectation
            self.expected, self.pending, self.ply = self.pending, None, ply
        actual = self.game.history[-1] if self.game.history else None
        if actual is None:
            think, surprised, reason = False, None, "first move of the game"
        elif self.expected is None:
            think, surprised, reason = True, None, "no expectation"
        elif self.expected == actual:
            think, surprised, reason = False, False, f"as expected: {actual}"
        else:
            think, surprised, reason = True, True, f"surprised: expected {self.expected}, got {actual}"
        return dict(think=think, fast=None, expected=self.expected, actual=actual, surprised=surprised, reason=reason)

    def after(self, agent, command):
        """Reads the agent's answer (and its reasoning when it thought) with the extractor and keeps the expected
        move. Returns dict(expected, raw: the extractor's answer, regex: the prediction parsed from the answer by hand,
        gate_tokens)."""
        game = self.game
        regex = game.parse_prediction(command) if game is not None else None
        thought = bool(agent.last_move_info and agent.last_move_info.get("think"))
        text = ((agent.last_thought or "") if thought else "").replace("<think>", "").replace("</think>", "").strip()
        text = text[-EXTRACT_TAIL:]
        move = game.parse(command) if game is not None else None
        if not text and (regex is None and len(command.split()) <= 1):
            # a bare move without reasoning: there is nothing to read
            self.pending = None
            return dict(expected=None, raw=None, regex=regex, gate_tokens=0)
        question = EXTRACT_QUESTION.get(game.name if game is not None else "", EXTRACT_QUESTION["connect_four"])
        profile = agent.profile
        body = (text + "\n\n" if text else "") + f"Answer: {command}\n\n" + question.format(move=move or command)
        prompt = (profile.system(agent.system_prompt) + profile.user(body, think=False) + profile.assistant_start
                  + agent._nothink_prefill())
        output_ids, _ = agent._generate(think=False, prompt=prompt, kind="gate", max_tokens=EXTRACT_MAX_TOKENS)
        raw = agent._clean(agent._decode(output_ids[agent._answer_start(output_ids):])).strip()
        expected = None if re.search(r"\bnone\b", raw, re.I) else (game._prediction(raw) if game is not None else None)
        self.pending = expected
        return dict(expected=expected, raw=raw, regex=regex, gate_tokens=len(output_ids))


class TacticGate(Gate):
    """Thinks when a win in one move is on the board: the agent's own, or the other player's (see the module
    docstring). The rule reads the board only: it does not tell the agent what it saw, it only turns the thinking on."""
    name = "tactic"

    def decide(self, agent, obs):
        if self.game is None:
            raise RuntimeError("the gate is not bound to a game")
        if self.game.name != "connect_four":
            raise ValueError(f"the tactic gate reads a Connect Four board: {self.game.name} has no rule")
        side = self.game.turn
        wins, threats = self.game._winning_moves(side), self.game._winning_moves(1 - side)
        reason = "a win in one" if wins else ("a threat to block" if threats else "no win in one on the board")
        return dict(think=bool(wins or threats), fast=None, wins=wins, threats=threats, reason=reason)


class FailGate(Gate):
    """Thinks when the game refused the agent's last command (see the module docstring). Never on the first turn of
    a game: there is no command yet, and the first observation (the description of the game) is not a reply."""
    name = "fail"

    def __init__(self):
        super().__init__()
        self.reset()

    def reset(self):
        self.played = False # a command was played: the observation is the reply to it

    def decide(self, agent, obs):
        reply = STATUS_BAR.sub("", obs).strip()[:REJECTED_HEAD]
        refused = REJECTED.search(reply) if self.played else None
        return dict(think=bool(refused), fast=None, refused=refused.group(0).lower() if refused else None,
                    reason="the game refused the last command" if refused else
                           ("the last command was accepted" if self.played else "first turn of the game"))

    def after(self, agent, command):
        self.played = True
        return None


class SecondTrigger(Gate):
    """An event gate (tactic, fail) with a second trigger for the quiet turns (see the module docstring). The
    decision is the event gate's, plus event (the gate's own answer), second (the second trigger fired; False when
    the event already did) and think = one of the two. The agent is not told which one fired."""

    def __init__(self, base, n):
        super().__init__()
        self.base = base
        self.n = n
        self.reset_second()

    def bind(self, game):
        super().bind(game)
        self.base.bind(game)

    def reset(self):
        self.base.reset()
        self.reset_second()

    def reset_second(self):
        pass

    def fires(self):
        """(does the second trigger fire now, the reason to record)."""
        raise NotImplementedError

    def decide(self, agent, obs):
        decision = self.base.decide(agent, obs)
        event = bool(decision["think"])
        second, reason = (False, None) if event else self.fires()
        decision.update(event=event, second=second, think=event or second)
        if second:
            decision["reason"] = reason
        self.decided(decision["think"])
        return decision

    def decided(self, think):
        pass

    def after(self, agent, command):
        return self.base.after(agent, command)


class IdleTrigger(SecondTrigger):
    """idle<N>: also thinks when the last N decisions were all without thinking. A decision is a turn of the agent
    (in a two-player game an illegal answer asked again is a decision too)."""
    name = "idle"

    def reset_second(self):
        self.quiet = 0 # decisions without thinking since the last thinking one (or the start of the game)

    def fires(self):
        return self.quiet >= self.n, f"{self.n} turns without thinking"

    def decided(self, think):
        self.quiet = 0 if think else self.quiet + 1


class StuckTrigger(SecondTrigger):
    """stuck<W>: also thinks when the last W commands are at most STUCK_MAX_DISTINCT different ones."""
    name = "stuck"

    def reset_second(self):
        self.commands = [] # the last W commands of the game, lower case and single spaces

    def fires(self):
        stuck = len(self.commands) == self.n and len(set(self.commands)) <= STUCK_MAX_DISTINCT
        return stuck, f"stuck: the last {self.n} commands are {len(set(self.commands))} different ones"

    def after(self, agent, command):
        self.commands = (self.commands + [" ".join(command.lower().split())])[-self.n:]
        return super().after(agent, command)


def make_gate(name, solver=None):
    """The gate of a gate name ("oracle", "crit2", "self", "rand30", "surp", "tactic", "fail", "failidle4",
    "failstuck4", "tacticidle3"). solver: a c4solver.Solver for oracle / crit."""
    kind, n = parse_gate(name)
    second = parse_second(name)
    if second is not None:
        base = TacticGate() if kind == "tactic" else FailGate()
        return (IdleTrigger if second[0] == "idle" else StuckTrigger)(base, second[1])
    if kind in ("oracle", "crit"):
        if solver is None:
            from c4solver import shared_solver
            solver = shared_solver()
        return OracleGate(solver) if kind == "oracle" else CriticalGate(solver, n)
    if kind == "self":
        return SelfGate()
    if kind == "surp":
        return SurpriseGate()
    if kind == "tactic":
        return TacticGate()
    if kind == "fail":
        return FailGate()
    if kind == "lora":
        from gate_lora import LoraGate
        return LoraGate(threshold_percent=n)
    return RandomGate(n)
