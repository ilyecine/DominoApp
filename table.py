"""Une table de domino en ligne : salon d'attente, parties, tours, robots, reconnexions."""
import asyncio
import logging
import random
import time
from dataclasses import dataclass

import bots as B
import engine as E

log = logging.getLogger("domino.table")

BOT_NAMES = ["Bot Yacine", "Bot Karim", "Bot Sofiane", "Bot Nadir"]
JOIN_ORDER = (2, 1, 3, 0)   # le 2e joueur devient le partenaire de l'hôte


@dataclass
class Timing:
    think_min: float = 0.8          # réflexion d'un robot (secondes)
    think_max: float = 1.6
    flight: float = 0.65            # trajet de la pierre côté appli
    pause: float = 0.75             # pause pour suivre ce qui s'est passé
    pass_delay: float = 0.9
    pass_pause: float = 0.75
    turn_seconds: float = 45.0      # temps imparti à un joueur humain
    afk_turn_seconds: float = 15.0  # temps imparti après 2 coups joués automatiquement
    reconnect_grace: float = 30.0   # attente d'un joueur déconnecté avant qu'un robot joue à sa place
    next_round_wait: float = 30.0   # attente des joueurs avant la manche suivante
    rematch_wait: float = 90.0      # attente des joueurs pour une nouvelle partie
    idle_close: float = 600.0       # fermeture d'une table abandonnée


FAST = Timing(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 4.0, 1.0, 0.6, 2.0, 2.0, 15.0)


class Player:
    def __init__(self, pid, name):
        self.pid = pid
        self.name = name
        self.token_hash = ""      # empreinte du jeton secret (le jeton lui-même n'est jamais conservé)
        self.premium_until = 0    # fin du Premium (secondes depuis 1970), 0 = compte gratuit
        self.conn = None          # connexion actuelle (ou None)
        self.table = None


class Seat:
    def __init__(self):
        self.reset()

    def reset(self):
        self.kind = "empty"   # empty | human | bot
        self.player = None
        self.name = None
        self.away = False     # humain remplacé par un robot (déconnecté ou absent)
        self.timeouts = 0
        self.ready = False
        self.rematch = False

    @property
    def connected(self):
        return self.player is not None and self.player.conn is not None


class Table:
    def __init__(self, code, host, server, timing, rng):
        self.code = code
        self.server = server
        self.timing = timing
        self.rng = rng
        self.seats = [Seat() for _ in range(4)]
        self.level = "medium"
        self.host_pid = host.pid
        self.phase = "lobby"       # lobby | playing | round_end | match_end | closed
        self.S = None
        self.scores = [0, 0]
        self.round_no = 0
        self.replay = False
        self.start_evt = asyncio.Event()
        self.flag = asyncio.Event()
        self.closed = False
        self.move_future = None
        self.move_seat = None
        self.turn_deadline = 0.0
        self.last_end_msg = None
        self.task = None
        self.last_activity = time.monotonic()
        self._sit(0, host)

    # ------------------------------------------------------------------ utilitaires

    def touch(self):
        self.last_activity = time.monotonic()

    def seat_of(self, player):
        for i, s in enumerate(self.seats):
            if s.player is player:
                return i
        return None

    def host_seat(self):
        for i, s in enumerate(self.seats):
            if s.player is not None and s.player.pid == self.host_pid:
                return i
        return 0

    def names(self):
        return [s.name or "" for s in self.seats]

    def send(self, i, msg):
        p = self.seats[i].player
        if p is not None and p.conn is not None:
            p.conn.send(msg)

    def broadcast(self, msg):
        for i in range(4):
            self.send(i, msg)

    def humans_connected(self):
        return [s for s in self.seats if s.kind == "human" and s.connected]

    def _sit(self, i, player):
        s = self.seats[i]
        s.reset()
        s.kind = "human"
        s.player = player
        s.name = player.name
        player.table = self

    # ------------------------------------------------------------------ salon d'attente

    def lobby_msg(self, i):
        return {
            "t": "lobby", "code": self.code, "you": i, "host": self.host_seat(), "level": self.level,
            "seats": [{"kind": s.kind, "name": s.name, "online": s.connected} for s in self.seats],
        }

    def broadcast_lobby(self):
        for i in range(4):
            self.send(i, self.lobby_msg(i))

    def join(self, player):
        """Retourne None si OK, sinon un code d'erreur."""
        if self.closed:
            return "no_table"
        if self.seat_of(player) is not None:
            return None
        if self.phase != "lobby":
            return "in_progress"
        for i in JOIN_ORDER:
            if self.seats[i].kind == "empty":
                self._sit(i, player)
                self.touch()
                self.broadcast_lobby()
                return None
        return "table_full"

    def sit(self, player, target):
        if self.phase != "lobby":
            return "bad_phase"
        i = self.seat_of(player)
        if i is None or not isinstance(target, int) or not 0 <= target <= 3:
            return "bad_seat"
        if target == i:
            return None
        if self.seats[target].kind != "empty":
            return "seat_taken"
        self.seats[i].reset()
        self._sit(target, player)
        self.broadcast_lobby()
        return None

    def set_level(self, player, level):
        if self.phase != "lobby":
            return "bad_phase"
        if self.seat_of(player) != self.host_seat():
            return "not_host"
        if level not in B.LEVELS:
            return "bad_level"
        self.level = level
        self.broadcast_lobby()
        return None

    def start(self, player):
        if self.phase != "lobby":
            return "bad_phase"
        if self.seat_of(player) != self.host_seat():
            return "not_host"
        for i, s in enumerate(self.seats):
            if s.kind == "empty":
                s.kind = "bot"
                s.name = BOT_NAMES[i]
        self.touch()
        self.start_evt.set()
        return None

    def leave(self, player):
        i = self.seat_of(player)
        if i is None:
            return
        player.table = None
        seat = self.seats[i]
        if self.phase == "lobby":
            seat.reset()
            if player.pid == self.host_pid:
                nxt = next((s.player for s in self.seats if s.kind == "human"), None)
                if nxt is None:
                    self.close("empty")
                    return
                self.host_pid = nxt.pid
            self.broadcast_lobby()
        else:
            # En partie : un robot prend définitivement la place.
            seat.kind = "bot"
            seat.player = None
            seat.away = False
            seat.name = (seat.name or "Joueur") + " (bot)"
            if not any(s.kind == "human" for s in self.seats):
                self.close("empty")
                return
            if player.pid == self.host_pid:
                self.host_pid = next(s.player.pid for s in self.seats if s.kind == "human")
            self.flag.set()

    def on_disconnect(self, player):
        i = self.seat_of(player)
        if i is None:
            return
        if self.phase == "lobby":
            self.leave(player)
        else:
            self.flag.set()

    def on_reconnect(self, player):
        i = self.seat_of(player)
        if i is None:
            return
        self.touch()
        if self.phase == "lobby":
            self.broadcast_lobby()
            return
        self.seats[i].away = False
        loop = asyncio.get_running_loop()
        if self.move_seat == i:
            self.turn_deadline = max(self.turn_deadline, loop.time() + 10.0)
        self.send(i, self.snapshot(i))
        self.flag.set()

    # ------------------------------------------------------------------ messages de jeu

    def hand_json(self, i):
        return [list(t) for t in self.S.hands[i]]

    def round_start_msg(self, i):
        S = self.S
        return {
            "t": "round_start", "you": i, "round": self.round_no, "scores": list(self.scores),
            "hand": self.hand_json(i), "starter": S.starter,
            "forced": list(S.forced) if S.forced else None,
            "names": self.names(), "replay": self.replay,
        }

    def snapshot(self, i):
        """État complet pour un joueur qui se reconnecte."""
        S = self.S
        secs = None
        if self.move_seat == i and self.move_future is not None and not self.move_future.done():
            secs = max(1.0, self.turn_deadline - asyncio.get_running_loop().time())
        return {
            "t": "snapshot", "phase": self.phase, "you": i, "round": self.round_no,
            "scores": list(self.scores), "names": self.names(), "hand": self.hand_json(i),
            "plays": [[h[2][0], h[2][1], h[3]] for h in S.history if h[0] == "P"],
            "counts": [len(h) for h in S.hands],
            "missing": [sorted(m) for m in S.missing],
            "turn": S.turn, "starter": S.starter,
            "forced": list(S.forced) if S.forced else None,
            "secs": secs,
            "end": self.last_end_msg if self.phase in ("round_end", "match_end") else None,
        }

    def end_msg(self, res, match_winner):
        return {
            "t": "round_end", "round": self.round_no,
            "result": {"winnerSeat": res["winner_seat"], "winnerTeam": res["winner_team"],
                       "points": res["points"], "blocked": res["blocked"]},
            "hands": [[list(t) for t in h] for h in self.S.hands],
            "scores": list(self.scores), "matchOver": match_winner is not None,
            "matchWinner": match_winner,
        }

    # ------------------------------------------------------------------ actions des joueurs

    def on_play(self, player, tile, end):
        i = self.seat_of(player)
        if i is None:
            return "no_table"
        self.touch()
        fut = self.move_future
        if self.phase != "playing" or fut is None or fut.done() or self.move_seat != i:
            return "not_your_turn"
        if not E.is_valid_play(self.S, i, tile, end):
            return "illegal_move"
        self.seats[i].timeouts = 0
        fut.set_result((tile, end))
        return None

    def on_ready(self, player):
        i = self.seat_of(player)
        if i is not None:
            self.seats[i].ready = True
            self.touch()
            self.flag.set()

    def on_rematch(self, player):
        i = self.seat_of(player)
        if i is not None and self.phase == "match_end":
            self.seats[i].rematch = True
            self.touch()
            self.flag.set()

    # ------------------------------------------------------------------ déroulement

    async def run(self):
        try:
            try:
                await asyncio.wait_for(self.start_evt.wait(), self.timing.idle_close)
            except asyncio.TimeoutError:
                self.close("idle")
                return
            while not self.closed:
                await self.run_match()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("table %s : erreur", self.code)
            self.close("error")

    async def run_match(self):
        self.scores = [0, 0]
        self.round_no = 0
        prev_winner = prev_starter = None
        self.replay = False
        while not self.closed:
            first = self.round_no == 0 or self.replay
            self.S = E.new_round(self.rng, None if first else prev_winner, None if first else prev_starter)
            if not self.replay:
                self.round_no += 1
            self.phase = "playing"
            for s in self.seats:
                s.ready = False
                s.rematch = False
            for i in range(4):
                self.send(i, self.round_start_msg(i))
            await asyncio.sleep(self.timing.pause)
            await self.play_round()
            if self.closed:
                return
            res = self.S.result
            if res["winner_team"] is not None:
                self.scores[res["winner_team"]] += res["points"]
            mw = next((t for t, v in enumerate(self.scores) if v >= E.TARGET), None)
            self.phase = "match_end" if mw is not None else "round_end"
            self.last_end_msg = self.end_msg(res, mw)
            self.broadcast(self.last_end_msg)
            if mw is not None:
                if not await self.wait_flags("rematch", self.timing.rematch_wait):
                    self.close("inactive")
                return
            await self.wait_flags("ready", self.timing.next_round_wait)
            if res["winner_team"] is None:
                self.replay = True          # égalité : même manche rejouée, le double-six commence
            else:
                self.replay = False
                prev_winner, prev_starter = res["winner_seat"], self.S.starter

    async def wait_flags(self, attr, timeout):
        """Attend que tous les humains connectés aient levé le drapeau (ready / rematch).
        Retourne False si le délai est dépassé pour 'rematch' sans aucun vote."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not self.closed:
            humans = self.humans_connected()
            if humans and all(getattr(s, attr) for s in humans):
                return True
            if loop.time() >= deadline:
                return attr != "rematch" or any(getattr(s, attr) for s in self.seats if s.kind == "human")
            self.flag.clear()
            try:
                await asyncio.wait_for(self.flag.wait(), 0.25)
            except asyncio.TimeoutError:
                pass
        return False

    async def wait_for_humans(self):
        """La partie est suspendue tant qu'aucun humain n'est connecté."""
        loop = asyncio.get_running_loop()
        while not self.closed and not self.humans_connected():
            if time.monotonic() - self.last_activity > self.timing.idle_close:
                self.close("idle")
                return
            await asyncio.sleep(0.25)

    async def play_round(self):
        t = self.timing
        while self.S.result is None and not self.closed:
            await self.wait_for_humans()
            if self.closed:
                return
            s = self.S
            seat = s.turn
            st = self.seats[seat]
            moves = E.legal_moves(s, seat)
            secs = None
            if st.kind == "human" and not st.away:
                secs = t.turn_seconds if st.timeouts < 2 else t.afk_turn_seconds
            self.broadcast({"t": "turn", "seat": seat, "secs": secs})
            if not moves:
                await asyncio.sleep(t.pass_delay)
                self.S = E.do_pass(s)
                self.broadcast({"t": "passed", "seat": seat})
                if self.S.result is None:
                    await asyncio.sleep(t.pass_pause)
                continue
            move, auto = await self.decide(s, seat, secs)
            self.S = E.apply(s, move)
            self.broadcast({
                "t": "played", "seat": seat, "tile": list(move[0]), "end": move[1],
                "counts": [len(h) for h in self.S.hands], "auto": auto,
            })
            if self.S.result is None:
                await asyncio.sleep(t.flight + t.pause)

    async def decide(self, s, seat, secs):
        st = self.seats[seat]
        t = self.timing
        if st.kind == "human" and not st.away:
            res = await self.wait_human(seat, secs or t.turn_seconds)
            if res is not None:
                return res, False
        else:
            await asyncio.sleep(self.rng.uniform(t.think_min, t.think_max))
        level = self.level if st.kind == "bot" else "medium"
        rng = random.Random(self.rng.random())
        loop = asyncio.get_running_loop()
        move = await loop.run_in_executor(None, B.choose, level, s, seat, rng)
        return move, st.kind == "human"

    async def wait_human(self, seat, secs):
        """Attend le coup d'un humain. Retourne (pierre, bout), ou None si un robot doit jouer
        à sa place (temps écoulé, ou déconnecté trop longtemps)."""
        loop = asyncio.get_running_loop()
        st = self.seats[seat]
        fut = loop.create_future()
        self.move_future, self.move_seat = fut, seat
        self.turn_deadline = loop.time() + secs
        grace_end = None
        try:
            while not self.closed:
                if fut.done():
                    return fut.result()
                if st.kind != "human":
                    return None
                now = loop.time()
                if st.connected:
                    grace_end = None
                    if now >= self.turn_deadline:
                        st.timeouts += 1
                        return None
                else:
                    if grace_end is None:
                        grace_end = now + self.timing.reconnect_grace
                    if now >= grace_end:
                        st.away = True
                        return None
                await asyncio.wait({fut}, timeout=0.05)
            return None
        finally:
            self.move_future = None
            self.move_seat = None

    # ------------------------------------------------------------------ fermeture

    def close(self, reason="closed"):
        if self.closed:
            return
        self.closed = True
        self.phase = "closed"
        for i, s in enumerate(self.seats):
            if s.player is not None:
                self.send(i, {"t": "closed", "reason": reason})
                if s.player.table is self:
                    s.player.table = None
        self.server.tables.pop(self.code, None)
        if self.move_future is not None and not self.move_future.done():
            self.move_future.cancel()
        self.start_evt.set()
        self.flag.set()
        if self.task is not None and self.task is not asyncio.current_task():
            self.task.cancel()
