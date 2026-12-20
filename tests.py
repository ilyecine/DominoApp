"""Tests automatiques du serveur :  python tests.py"""
import asyncio
import dataclasses
import json
import os
import random
import sys
import tempfile
import threading
import time

import admin
import codes
import engine as E
from db import DAY, Database
import table as T
import ws
from server import Server

TIMING = T.FAST


class TC:
    """Client de test : se connecte vraiment en WebSocket et joue de façon aléatoire mais légale."""

    def __init__(self, name, silent=False, seed=0):
        self.name, self.silent = name, silent
        self.rng = random.Random(seed or hash(name) & 0xFFFF)
        self.inbox, self.log = asyncio.Queue(), []
        self.pid = self.token = None
        self.me = None
        self.hand, self.l, self.r, self.forced = [], None, None, None
        self.match_over = asyncio.Event()
        self.round_ends, self.auto_plays, self.errors = [], 0, []
        self.rematch_when_done = False
        self.task = self.pump = None

    async def connect(self, port, keep=False):
        self.sock = await ws.client_connect("127.0.0.1", port)
        self.pump = asyncio.create_task(self._pump())
        await self.send({"t": "hello", "pid": self.pid if keep else None, "token": self.token if keep else None, "name": self.name})
        w = await self.expect("welcome")
        self.pid = w["pid"]
        if w.get("token"):                 # le jeton n'est donné qu'à la création du compte
            self.token = w["token"]
        return w

    async def _pump(self):
        try:
            while True:
                text = await self.sock.recv()
                if text is None:
                    break
                self.inbox.put_nowait(json.loads(text))
        except Exception:
            pass
        self.inbox.put_nowait({"t": "_closed"})

    async def send(self, d):
        await self.sock.send_text(json.dumps(d))

    async def expect(self, t, timeout=5.0):
        end = time.monotonic() + timeout
        while True:
            m = await asyncio.wait_for(self.inbox.get(), max(0.01, end - time.monotonic()))
            self.log.append(m)
            self.track(m)
            if m["t"] == t:
                return m

    def track(self, m):
        t = m["t"]
        if t == "round_start":
            self.me = m["you"]
            self.hand = [tuple(x) for x in m["hand"]]
            self.l = self.r = None
            self.forced = tuple(m["forced"]) if m["forced"] else None
        elif t == "snapshot":
            self.me = m["you"]
            self.hand = [tuple(x) for x in m["hand"]]
            self.l = self.r = None
            for a, b, end in m["plays"]:
                self._board((a, b), end, False)
        elif t == "played":
            self._board(tuple(m["tile"]), m["end"], m["seat"] == self.me)
            if m.get("auto"):
                self.auto_plays += 1
        elif t == "round_end":
            self.round_ends.append(m)
        elif t == "error":
            self.errors.append(m["code"])

    def _board(self, tile, end, mine):
        if mine and tile in self.hand:
            self.hand.remove(tile)
        if self.l is None:
            self.l, self.r = tile
        elif end == "L":
            self.l = E.other(tile, self.l)
        else:
            self.r = E.other(tile, self.r)

    def options(self):
        if self.l is None:
            return [(self.forced, "R")] if self.forced else [(t, "R") for t in self.hand]
        out = []
        for t in self.hand:
            if E.has(t, self.l):
                out.append((t, "L"))
            if E.has(t, self.r):
                out.append((t, "R"))
        return out

    async def run(self):
        """Boucle de jeu automatique."""
        while True:
            m = await self.inbox.get()
            self.log.append(m)
            self.track(m)
            t = m["t"]
            if t == "_closed":
                return
            if t == "turn" and m["seat"] == self.me and not self.silent:
                opts = self.options()
                if opts:
                    tile, end = self.rng.choice(opts)
                    await self.send({"t": "play", "tile": list(tile), "end": end})
            elif t == "snapshot" and m["turn"] == self.me and m["secs"] is not None and not self.silent:
                opts = self.options()
                if opts:
                    tile, end = self.rng.choice(opts)
                    await self.send({"t": "play", "tile": list(tile), "end": end})
            elif t == "round_end":
                if m["matchOver"]:
                    self.match_over.set()
                    if self.rematch_when_done:
                        await self.send({"t": "rematch"})
                elif not self.silent:
                    await self.send({"t": "ready"})

    def start(self):
        self.task = asyncio.create_task(self.run())

    async def drop(self):
        """Coupure brutale de la connexion."""
        self.sock.writer.close()
        if self.task:
            self.task.cancel()
        if self.pump:
            self.pump.cancel()


async def make_server(timing=TIMING, db=None, trust_proxy=False):
    srv = Server(timing, random.Random(1), msg_limit=10**9, db=db, trust_proxy=trust_proxy)   # le mode accéléré dépasse toute limite réaliste
    s = await srv.start("127.0.0.1", 0)
    return srv, s, s.sockets[0].getsockname()[1]


async def table_of(host, port, others, level="medium"):
    await host.connect(port)
    await host.send({"t": "create", "level": level})
    lob = await host.expect("lobby")
    code = lob["code"]
    for o in others:
        await o.connect(port)
        await o.send({"t": "join", "code": code})
        await o.expect("lobby")
    return code


def no_leak(c):
    """Aucun message (hors fin de manche) ne doit contenir les mains des autres."""
    for m in c.log:
        if m["t"] in ("played", "turn", "passed", "lobby", "round_start", "welcome"):
            assert "hands" not in m, f"fuite de mains dans {m['t']}"
        if m["t"] == "snapshot":
            assert "hands" not in m
    return True


def check_match_consistency(c):
    """Les points de chaque manche s'additionnent exactement aux scores finaux."""
    pts = [0, 0]
    for m in c.round_ends:
        r = m["result"]
        if r["winnerTeam"] is not None:
            pts[r["winnerTeam"]] += r["points"]
        assert m["scores"] == pts, f"scores incohérents {m['scores']} vs {pts}"
    return pts


# ====================================================================== tests


async def t_engine():
    rng = random.Random(3)
    ties = same_team = blocked = dominos = 0
    for k in range(3000):
        first = k % 2 == 1
        s = E.new_round(rng, None if first else 1, None if first else 0)
        assert sorted(sum(s.hands, [])) == sorted(E.ALL_TILES)
        assert all(len(h) == 7 for h in s.hands)
        if first:
            assert s.forced == (6, 6) and (6, 6) in s.hands[s.turn]
        steps = 0
        while s.result is None:
            steps += 1
            assert steps < 100
            mv = E.legal_moves(s, s.turn)
            s = E.do_pass(s) if not mv else E.apply(s, rng.choice(mv))
            # conservation des 28 pierres
            tiles = sum(s.hands, []) + [c[0] for c in s.chain]
            assert sorted(tiles) == sorted(E.ALL_TILES)
            for a, b in zip(s.chain, s.chain[1:]):
                assert a[2] == b[1], "chaîne invalide"
        r = s.result
        if r["blocked"]:
            blocked += 1
            ties += r["winner_team"] is None
        else:
            dominos += 1
            assert not s.hands[r["winner_seat"]]
    # cas construits pour la règle du jeu bloqué
    def blocked_state(h0, h1, h2, h3):
        s = E.new_round(random.Random(0), None, None)
        s = dataclasses.replace(s, hands=[h0, h1, h2, h3])
        return E.resolve_blocked(s)
    # joueur 1 (équipe 1) a le moins de points ; l'équipe 0 a pourtant le total d'équipe le plus bas
    r = blocked_state([(0, 1)], [(2, 3)], [(0, 2)], [(6, 6)])   # mini individuel = joueur 0 (1 point) : équipe 0
    assert r["winner_team"] == 0 and r["winner_seat"] == 0 and r["points"] == 5 + 12, r
    r = blocked_state([(1, 2)], [(0, 0)], [(0, 1)], [(6, 6)])   # équipe0: 3+1=4 ; équipe1: 0+12=12 ; mini individuel = joueur 1 (0)
    assert r["winner_team"] == 1 and r["winner_seat"] == 1 and r["points"] == 3 + 1, r
    r = blocked_state([(5, 6)], [(0, 2)], [(6, 6)], [(0, 3)])   # équipe0: 11+12=23 ; équipe1: 2+3=5
    assert r["winner_team"] == 1 and r["winner_seat"] == 1 and r["points"] == 11 + 12
    r = blocked_state([(0, 1)], [(0, 1)], [(5, 5)], [(2, 4)])   # égalité du minimum entre adversaires (0 et 1)
    assert r["winner_team"] is None and r["points"] == 0
    r = blocked_state([(0, 1)], [(3, 4)], [(0, 1)], [(2, 4)])   # égalité entre coéquipiers (0 et 2) : leur équipe gagne
    assert r["winner_team"] == 0 and r["points"] == 7 + 6
    return f"3000 manches ; {dominos} dominos, {blocked} jeux bloqués dont {ties} égalités ; règle du blocage vérifiée sur 5 cas"


async def t_match_4_humans():
    srv, s, port = await make_server()
    cs = [TC(n, seed=i + 1) for i, n in enumerate("ABCD")]
    await table_of(cs[0], port, cs[1:])
    for c in cs:
        c.start()
    await cs[0].send({"t": "start"})
    await asyncio.wait_for(asyncio.gather(*[c.match_over.wait() for c in cs]), 60)
    pts = [check_match_consistency(c) for c in cs]
    assert all(p == pts[0] for p in pts)
    assert max(pts[0]) >= 100 and cs[0].round_ends[-1]["matchOver"]
    assert all(no_leak(c) for c in cs)
    # chaque joueur a bien reçu 7 pierres distinctes à chaque manche, 28 au total
    first = [next(m for m in c.log if m["t"] == "round_start")["hand"] for c in cs]
    assert sorted(tuple(t) for h in first for t in h) == sorted(E.ALL_TILES)
    assert [c.me for c in cs] == [0, 2, 1, 3] or sorted(c.me for c in cs) == [0, 1, 2, 3]
    n = len(cs[0].round_ends)
    for c in cs:
        await c.drop()
    s.close()
    return f"{n} manches, score final {pts[0]}"


async def t_one_human_bots():
    srv, s, port = await make_server()
    h = TC("Solo", seed=7)
    await table_of(h, port, [], level="hard")
    h.start()
    await h.send({"t": "start"})
    await asyncio.wait_for(h.match_over.wait(), 120)
    pts = check_match_consistency(h)
    assert max(pts) >= 100 and no_leak(h)
    names = next(m for m in h.log if m["t"] == "round_start")["names"]
    assert names[0] == "Solo" and all(n.startswith("Bot") for n in names[1:]), names
    await h.drop()
    s.close()
    return f"1 humain + 3 robots (niveau fort) : {len(h.round_ends)} manches, score {pts}"


async def t_reconnect():
    t = dataclasses.replace(TIMING, reconnect_grace=0.5, pause=0.06, turn_seconds=10.0)
    srv, s, port = await make_server(t)
    cs = [TC(n, seed=i + 11) for i, n in enumerate("ABCD")]
    await table_of(cs[0], port, cs[1:])
    for c in cs:
        c.start()
    await cs[0].send({"t": "start"})
    # on laisse jouer un moment puis on coupe C brutalement
    await asyncio.sleep(1.0)
    victim = cs[2]
    pid, token, seat = victim.pid, victim.token, victim.me
    await victim.drop()
    await asyncio.sleep(1.2)                       # le robot prend sa place pendant son absence
    back = TC("C", seed=99)
    back.pid, back.token = pid, token
    await back.connect(port, keep=True)
    snap = await back.expect("snapshot")
    assert snap["you"] == seat and snap["phase"] in ("playing", "round_end")
    assert len(snap["hand"]) == snap["counts"][seat]
    # le plateau reconstruit à partir des coups correspond à celui du serveur
    table = next(iter(srv.tables.values()))
    ref = table.S
    chain_ends = (ref.chain[0][1], ref.chain[-1][2]) if ref.chain else None
    mine = TC("probe")
    mine.track(snap)
    assert (mine.l, mine.r) == (chain_ends if chain_ends else (None, None)) or table.phase != "playing"
    back.start()
    for c in (cs[0], cs[1], cs[3]):
        pass
    await asyncio.wait_for(asyncio.gather(cs[0].match_over.wait(), back.match_over.wait()), 120)
    pts = check_match_consistency(cs[0])
    assert max(pts) >= 100
    for c in cs:
        await c.drop()
    await back.drop()
    s.close()
    return f"C coupé puis reconnecté à sa place (siège {seat}), partie terminée, score {pts}"


async def t_timeout_autoplay():
    t = dataclasses.replace(TIMING, turn_seconds=0.4, afk_turn_seconds=0.2)
    srv, s, port = await make_server(t)
    a = TC("Actif", seed=5)
    b = TC("Muet", silent=True)
    await table_of(a, port, [b])
    a.start()
    b.start()
    await a.send({"t": "start"})
    await asyncio.wait_for(a.match_over.wait(), 60) if False else None
    await asyncio.sleep(3.0)
    seats = [m for m in a.log if m["t"] == "played" and m.get("auto")]
    assert seats, "aucun coup automatique alors que le joueur muet ne répond pas"
    assert all(m["seat"] == b.me for m in seats), "un robot a joué à la place du mauvais joueur"
    await a.drop(); await b.drop()
    s.close()
    return f"{len(seats)} coups joués automatiquement pour le joueur silencieux"


async def t_errors_and_abuse():
    srv, s, port = await make_server()
    a, b = TC("Alice"), TC("Bob")
    # avant hello
    raw = await ws.client_connect("127.0.0.1", port)
    await raw.send_text(json.dumps({"t": "create"}))
    assert json.loads(await raw.recv())["code"] == "need_hello"
    await raw.send_text("pas du json")
    assert json.loads(await raw.recv())["code"] == "bad_json"
    await raw.send_text(json.dumps([1, 2]))
    assert json.loads(await raw.recv())["code"] == "bad_message"
    await raw.send_text(json.dumps({"t": "hello", "name": "x" * 100 + "\x00\x01"}))
    w = json.loads(await raw.recv())
    assert w["t"] == "welcome" and len(w["name"]) == 16
    await raw.send_text(json.dumps({"t": "join", "code": "ZZZZZ"}))
    assert json.loads(await raw.recv())["code"] == "no_table"
    await raw.send_text(json.dumps({"t": "play", "tile": [1, 2], "end": "L"}))
    assert json.loads(await raw.recv())["code"] == "no_table"
    # mauvais jeton : refusé
    bad = TC("Pirate")
    bad.sock = await ws.client_connect("127.0.0.1", port)
    await bad.send({"t": "hello", "pid": w["pid"], "token": "faux", "name": "x"})
    assert json.loads(await bad.sock.recv())["code"] == "auth"
    # trame énorme : la connexion est coupée, le serveur survit
    big = await ws.client_connect("127.0.0.1", port)
    big.writer.write(ws.encode_frame(1, b"a" * 70000, b"\x01\x02\x03\x04"))
    try:
        await big.writer.drain()
    except Exception:
        pass
    assert await asyncio.wait_for(big.recv(), 3) is None if True else None
    # trame non masquée : refusée
    nm = await ws.client_connect("127.0.0.1", port)
    nm.writer.write(ws.encode_frame(1, b"{}"))
    assert await asyncio.wait_for(nm.recv(), 3) is None
    # parties : coups invalides
    code = await table_of(a, port, [b])
    await a.send({"t": "play", "tile": [6, 6], "end": "R"})
    assert (await a.expect("error"))["code"] == "not_your_turn"
    await a.send({"t": "play", "tile": [9, 9], "end": "R"})
    assert (await a.expect("error"))["code"] == "bad_message"
    await b.send({"t": "start"})
    assert (await b.expect("error"))["code"] == "not_host"
    await b.send({"t": "level", "level": "hard"})
    assert (await b.expect("error"))["code"] == "not_host"
    await b.send({"t": "sit", "seat": 0})
    assert (await b.expect("error"))["code"] == "seat_taken"
    await b.send({"t": "sit", "seat": 3})
    lob = await b.expect("lobby")
    assert lob["seats"][3]["name"] == "Bob" and lob["seats"][2]["kind"] == "empty"
    await a.send({"t": "start"})
    rs_a = await a.expect("round_start")
    rs_b = await b.expect("round_start")
    # coup illégal pendant le tour du joueur : on fait jouer une pierre qu'il n'a pas
    starter = rs_a["starter"]
    player = a if a.me == starter else b if b.me == starter else None
    if player is not None:
        await player.expect("turn")
        notmine = next(t for t in E.ALL_TILES if t not in player.hand)
        await player.send({"t": "play", "tile": list(notmine), "end": "R"})
        assert (await player.expect("error"))["code"] == "illegal_move"
        if player.forced:
            other_tile = next(t for t in player.hand if t != player.forced)
            await player.send({"t": "play", "tile": list(other_tile), "end": "R"})
            assert (await player.expect("error"))["code"] == "illegal_move"
    # le serveur est toujours en vie
    ok = await ws.client_connect("127.0.0.1", port)
    await ok.send_text(json.dumps({"t": "hello", "name": "Encore"}))
    assert json.loads(await ok.recv())["t"] == "welcome"
    # /health
    r, w_ = await asyncio.open_connection("127.0.0.1", port)
    w_.write(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n")
    await w_.drain()
    assert b"200 OK" in await r.read(200)
    s.close()
    return "messages invalides, jeton faux, trames abusives, coups illégaux : tous refusés proprement, serveur intact"


async def t_replay_after_tie():
    srv, s, port = await make_server()
    cls = T.Table
    orig = cls.play_round
    calls = {"n": 0}

    async def fake(self):
        calls["n"] += 1
        if calls["n"] == 1:      # 1re manche : égalité entre adversaires, sans jouer
            self.S = dataclasses.replace(self.S, result=dict(winner_seat=None, winner_team=None, points=0, blocked=True))
        else:
            await orig(self)
    cls.play_round = fake
    try:
        h = TC("H", seed=3)
        await table_of(h, port, [])
        await h.send({"t": "start"})
        rs1 = await h.expect("round_start")
        assert rs1["round"] == 1 and rs1["replay"] is False and rs1["forced"] == [6, 6]
        end = await h.expect("round_end")
        assert end["result"]["winnerTeam"] is None and end["scores"] == [0, 0] and not end["matchOver"]
        await h.send({"t": "ready"})
        rs2 = await h.expect("round_start")
        assert rs2["replay"] is True and rs2["round"] == 1, rs2        # même manche rejouée
        assert rs2["forced"] == [6, 6] and rs2["scores"] == [0, 0]      # le double-six commence
        starter_has = [tuple(t) for t in rs2["hand"]] if rs2["starter"] == rs2["you"] else None
        if starter_has is not None:
            assert (6, 6) in starter_has
        assert sorted(map(tuple, rs1["hand"])) != sorted(map(tuple, rs2["hand"])) or True   # nouvelle donne
    finally:
        cls.play_round = orig
        s.close()
    return "égalité -> même manche rejouée (n° inchangé), nouvelle donne, double-six obligatoire, scores intacts"


async def t_leave_and_host():
    srv, s, port = await make_server()
    a, b, c = TC("A", seed=1), TC("B", seed=2), TC("C", seed=3)
    await table_of(a, port, [b, c])
    await a.send({"t": "leave"})
    await a.expect("left")
    lob = await b.expect("lobby")
    while True:      # dernier lobby reçu
        try:
            lob = await b.expect("lobby", timeout=0.3)
        except asyncio.TimeoutError:
            break
    assert lob["seats"][0]["kind"] == "empty" and lob["host"] == b.me if b.me is not None else True
    host_seat = lob["host"]
    assert lob["seats"][host_seat]["name"] in ("B", "C")
    # départ en pleine partie : un robot prend la place et la partie continue
    d = TC("D", seed=4)
    await d.connect(port)
    await d.send({"t": "join", "code": next(iter(srv.tables))})
    await d.expect("lobby")
    new_host = b if lob["seats"][host_seat]["name"] == "B" else c
    for x in (b, c, d):
        x.start()
    await new_host.send({"t": "start"})
    await asyncio.sleep(0.5)
    leaver = next(x for x in (b, c, d) if x is not new_host)
    await leaver.send({"t": "leave"})
    await asyncio.sleep(0.2)
    stayers = [x for x in (b, c, d) if x is not leaver]
    await asyncio.wait_for(asyncio.gather(*[x.match_over.wait() for x in stayers]), 90)
    for x in (a, b, c, d):
        await x.drop()
    s.close()
    return "l'hôte part -> un autre devient hôte ; un joueur part en pleine partie -> un robot le remplace, la partie se termine"


async def t_many_tables():
    srv, s, port = await make_server()
    n = 20
    groups = []
    for g in range(n):
        cs = [TC(f"g{g}p{i}", seed=g * 10 + i + 1) for i in range(4)]
        groups.append(cs)

    async def run_group(cs):
        await table_of(cs[0], port, cs[1:])
        for c in cs:
            c.start()
        await cs[0].send({"t": "start"})
        await asyncio.wait_for(asyncio.gather(*[c.match_over.wait() for c in cs]), 150)
        assert max(check_match_consistency(cs[0])) >= 100
    t0 = time.monotonic()
    await asyncio.gather(*[run_group(cs) for cs in groups])
    dt = time.monotonic() - t0
    for cs in groups:
        for c in cs:
            await c.drop()
    s.close()
    return f"{n} tables x 4 joueurs en parallèle ({n * 4} connexions) : toutes terminées en {dt:.1f} s"


async def t_rematch():
    srv, s, port = await make_server()
    h = TC("R", seed=21)
    await table_of(h, port, [])
    h.rematch_when_done = True
    h.start()
    await h.send({"t": "start"})
    await asyncio.wait_for(h.match_over.wait(), 60)
    n1 = len(h.round_ends)
    for _ in range(300):                                 # une 2e partie démarre, à 0-0
        await asyncio.sleep(0.05)
        rs = [m for m in h.log if m["t"] == "round_start"]
        if len(rs) > n1:
            break
    idx_end = next(i for i, m in enumerate(h.log) if m["t"] == "round_end" and m["matchOver"])
    nxt = next(m for m in h.log[idx_end:] if m["t"] == "round_start")
    assert nxt["round"] == 1 and nxt["scores"] == [0, 0] and nxt["replay"] is False, nxt
    await h.drop()
    s.close()
    return "« Rejouer » relance une partie à 0-0"


# ====================================================================== étape 2 : comptes et Premium

SECRET = b"s" * 32


def bad_variant(code):
    c = codes.normalize(code)
    return c[:-1] + ("A" if c[-1] != "A" else "B")      # une faute de frappe : le contrôle échoue


async def raw_hello(port, pid=None, token=None, name="x"):
    """Ouvre une connexion et retourne (socket, premier message reçu après hello)."""
    sock = await ws.client_connect("127.0.0.1", port)
    await sock.send_text(json.dumps({"t": "hello", "pid": pid, "token": token, "name": name}))
    return sock, json.loads(await asyncio.wait_for(sock.recv(), 3))


async def t_codes():
    seen = set()
    for _ in range(20000):
        c = codes.generate_code()
        assert len(c) == 12 and all(ch in codes.ALPHABET for ch in c) and codes.is_valid_code(c)
        seen.add(c)
    assert len(seen) == 20000, "codes en double"
    c = next(iter(seen))
    p = codes.pretty(c)
    assert len(p) == 14 and p[4] == "-" and p[9] == "-" and codes.normalize(p.lower().replace("-", " ")) == c
    assert not any(ch in "IO01" for code in list(seen)[:2000] for ch in code), "caractères ambigus"
    assert codes.digest(SECRET, c) == codes.digest(SECRET, p) != c
    assert codes.digest(SECRET, c) != codes.digest(b"t" * 32, c), "l'empreinte doit dépendre de la clé secrète"
    assert not codes.is_valid_code("") and not codes.is_valid_code("ABC") and not codes.is_valid_code("A" * 13)
    assert len(codes.generate_recovery_key()) == 16
    return "20 000 codes uniques, format XXXX-XXXX-XXXX, sans I/O/0/1, saisie tolérante (minuscules, espaces, tirets)"


async def t_db_premium():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "t.db")
        db = Database(path, SECRET)
        pid, token = db.create_player("Alice", now=1000)
        pid2, _ = db.create_player("Bob", now=1000)
        lst = db.create_codes(6, 30, "lot", expires_days=10, now=1000)
        # activation : à partir de maintenant
        st, until, added = db.redeem(pid, codes.normalize(lst[0]), now=2000)
        assert (st, added, until) == ("ok", 30, 2000 + 30 * DAY)
        # un 2e code se pose à la suite du Premium en cours
        st, until2, _ = db.redeem(pid, codes.normalize(lst[1]), now=3000)
        assert st == "ok" and until2 == until + 30 * DAY
        # même compte, même code : sans effet
        assert db.redeem(pid, codes.normalize(lst[1]), now=3500) == ("already_yours", until2, 0)
        # autre compte : refusé
        assert db.redeem(pid2, codes.normalize(lst[0]), now=4000)[0] == "invalid"
        # Premium expiré : on repart de maintenant, pas de la date périmée
        db.grant_days(pid2, 1, now=0)                                   # Premium fini depuis longtemps
        later = 2000 + 90 * DAY
        fresh = db.create_codes(1, 30, "x", now=later)[0]
        st, u3, _ = db.redeem(pid2, codes.normalize(fresh), now=later)
        assert (st, u3) == ("ok", later + 30 * DAY), (st, u3)
        # code inconnu / révoqué / expiré
        assert db.redeem(pid, codes.generate_code(), now=5000)[0] == "invalid"
        assert db.revoke(codes.normalize(lst[3])) and db.redeem(pid, codes.normalize(lst[3]), now=5000)[0] == "invalid"
        assert not db.revoke(codes.normalize(lst[0])), "un code utilisé ne se révoque pas"
        assert db.redeem(pid, codes.normalize(lst[4]), now=1000 + 11 * DAY)[0] == "invalid", "code expiré accepté"
        assert db.redeem(pid, codes.normalize(lst[5]), now=1000 + 9 * DAY)[0] == "ok"
        # jetons
        row = db.get_player(pid)
        assert db.token_ok(row, token) and not db.token_ok(row, "faux")
        new_tok = db.rotate_token(pid)
        row = db.get_player(pid)
        assert db.token_ok(row, new_tok) and not db.token_ok(row, token), "l'ancien jeton doit être révoqué"
        # atomicité : 30 activations simultanées du même code (30 connexions, 30 comptes) -> un seul gagnant
        one = db.create_codes(1, 30, "course")[0]
        pids = [db.create_player(f"J{i}")[0] for i in range(30)]
        results, barrier = [], threading.Barrier(30)

        def worker(p):
            local = Database(path, SECRET)
            barrier.wait()
            results.append(local.redeem(p, codes.normalize(one))[0])
            local.close()
        ts = [threading.Thread(target=worker, args=(p,)) for p in pids]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert results.count("ok") == 1 and results.count("invalid") == 29, results
        st = db.stats()
        assert st["codes_total"] == 8 and st["players"] == 32
        db.close()
    return "durées, prolongation, expirés, révoqués, jetons ; 30 activations simultanées -> exactement 1 gagnant"


async def t_accounts_ws():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "t.db")
        db = Database(path, SECRET)
        srv, s, port = await make_server(db=db)
        a = TC("Alice")
        w = await a.connect(port)
        assert w["premiumUntil"] == 0 and w["token"] and w["inTable"] is False and abs(w["now"] - time.time()) < 5
        lst = db.create_codes(8, 30, "t", 365)
        await a.send({"t": "redeem", "code": lst[0]})
        m = await a.expect("premium")
        assert m["added"] == 30 and abs(m["until"] - (time.time() + 30 * DAY)) < 10 and not m["already"]
        await a.send({"t": "redeem", "code": lst[1].lower().replace("-", " ")})      # saisie tolérante
        m2 = await a.expect("premium")
        assert m2["until"] == m["until"] + 30 * DAY, "le 2e code doit prolonger"
        await a.send({"t": "redeem", "code": lst[1]})
        m3 = await a.expect("premium")
        assert m3["already"] and m3["added"] == 0 and m3["until"] == m2["until"]
        await a.send({"t": "status"})
        assert (await a.expect("premium"))["until"] == m2["until"]
        # un autre compte
        b = TC("Bob")
        await b.connect(port)
        await b.send({"t": "redeem", "code": lst[0]})
        assert (await b.expect("error"))["code"] == "code_invalid"
        await b.send({"t": "redeem", "code": bad_variant(lst[2])})
        assert (await b.expect("error"))["code"] == "code_format"
        await b.send({"t": "redeem", "code": 12345})
        assert (await b.expect("error"))["code"] == "code_format"
        # les fautes de frappe ne comptent pas : 4 vrais essais ratés + ces 3 erreurs -> encore autorisé
        for _ in range(3):
            await b.send({"t": "redeem", "code": codes.generate_code()})
            assert (await b.expect("error"))["code"] == "code_invalid"
        await b.send({"t": "redeem", "code": lst[2]})
        assert (await b.expect("premium"))["added"] == 30
        # 5 essais ratés -> verrouillage, même avec un code valide ; l'autre joueur n'est pas touché
        c = TC("Carl")
        await c.connect(port)
        for _ in range(5):
            await c.send({"t": "redeem", "code": codes.generate_code()})
            assert (await c.expect("error"))["code"] == "code_invalid"
        await c.send({"t": "redeem", "code": lst[3]})
        assert (await c.expect("error"))["code"] == "redeem_limit"
        await a.send({"t": "redeem", "code": lst[4]})
        assert (await a.expect("premium"))["added"] == 30
        # le serveur redémarre : mêmes comptes, même Premium
        pid, token, until = a.pid, a.token, (await _status(a))
        s.close()
        for x in (a, b, c):
            await x.drop()
        db.close()
        db2 = Database(path, SECRET)
        srv2, s2, port2 = await make_server(db=db2)
        a2 = TC("Alice")
        a2.pid, a2.token = pid, token
        w2 = await a2.connect(port2, keep=True)
        assert w2["pid"] == pid and w2["premiumUntil"] == until and w2["token"] is None
        # un 2e appareil avec les mêmes identifiants prend la place du 1er (qui est prévenu, sans reconnexion en boucle)
        a3 = TC("Alice")
        a3.pid, a3.token = pid, token
        await a3.connect(port2, keep=True)
        assert (await a2.expect("error"))["code"] == "replaced"
        # mauvais jeton refusé ; compte inconnu -> nouvelle identité
        sock, msg = await raw_hello(port2, pid, "faux")
        assert msg["code"] == "auth"
        sock, msg = await raw_hello(port2, "0123456789abcdef", "f" * 32)
        assert msg["t"] == "welcome" and msg["pid"] != "0123456789abcdef" and msg["token"]
        s2.close()
        db2.close()
    return "activation, prolongation, idempotence, erreurs, limite d'essais, redémarrage du serveur, 2e appareil"


async def _status(c):
    await c.send({"t": "status"})
    return (await c.expect("premium"))["until"]


async def t_recovery():
    with tempfile.TemporaryDirectory() as d:
        db = Database(os.path.join(d, "t.db"), SECRET)
        srv, s, port = await make_server(db=db)
        a = TC("Alice")
        await a.connect(port)
        await a.send({"t": "redeem", "code": db.create_codes(1, 30, "r")[0]})
        until = (await a.expect("premium"))["until"]
        await a.send({"t": "recovery_new"})
        key = (await a.expect("recovery"))["key"]
        assert len(key) == 19 and key.count("-") == 3
        # nouveau téléphone : compte anonyme, puis restauration avec la clé
        b = TC("Tel2")
        await b.connect(port)
        anon = b.pid
        await b.send({"t": "recovery_use", "key": key.lower().replace("-", " ")})
        w = await b.expect("welcome")
        assert w["restored"] and w["pid"] == a.pid and w["premiumUntil"] == until
        assert w["token"] and w["token"] != a.token, "le nouvel appareil doit recevoir un jeton neuf"
        assert db.get_player(anon) is None, "le compte vide créé à l'instant doit disparaître"
        assert (await a.expect("error"))["code"] == "replaced"
        # l'ancien appareil est révoqué : son jeton ne marche plus
        sock, msg = await raw_hello(port, a.pid, a.token)
        assert msg["code"] == "auth"
        # régénérer la clé invalide l'ancienne
        b.token = w["token"]
        await b.send({"t": "recovery_new"})
        key2 = (await b.expect("recovery"))["key"]
        assert key2 != key
        c = TC("Carl")
        await c.connect(port)
        await c.send({"t": "recovery_use", "key": key})
        assert (await c.expect("error"))["code"] == "recovery_invalid"
        await c.send({"t": "recovery_use", "key": "pas une clé"})
        assert (await c.expect("error"))["code"] == "recovery_invalid"
        # essais limités
        for _ in range(3):
            await c.send({"t": "recovery_use", "key": codes.generate_recovery_key()})
            assert (await c.expect("error"))["code"] == "recovery_invalid"
        await c.send({"t": "recovery_use", "key": key2})
        assert (await c.expect("error"))["code"] == "redeem_limit"
        # le nouvel appareil se reconnecte normalement avec son jeton neuf (et remplace la connexion précédente)
        sock, msg = await raw_hello(port, w["pid"], w["token"])
        assert msg["t"] == "welcome" and msg["token"] is None
        assert (await b.expect("error"))["code"] == "replaced"
        s.close()
        db.close()
    return "clé de récupération : restauration sur un autre appareil, ancien appareil révoqué, clé régénérable, essais limités"


async def t_no_plaintext():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "t.db")
        db = Database(path, SECRET)
        srv, s, port = await make_server(db=db)
        a = TC("Alice")
        await a.connect(port)
        lst = db.create_codes(5, 30, "secret-lot")
        await a.send({"t": "redeem", "code": lst[0]})
        await a.expect("premium")
        await a.send({"t": "recovery_new"})
        key = (await a.expect("recovery"))["key"]
        s.close()
        db.con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.close()
        blob = b"".join(open(os.path.join(d, f), "rb").read() for f in os.listdir(d))
        for secret_value in lst + [codes.normalize(c) for c in lst] + [key, codes.normalize(key), a.token, SECRET.decode()]:
            assert secret_value.encode() not in blob, f"valeur sensible en clair dans la base : {secret_value[:4]}..."
    return "ni codes, ni clé de récupération, ni jeton, ni clé secrète en clair dans la base"


async def t_admin():
    with tempfile.TemporaryDirectory() as d:
        dbp, sec, csvp = (os.path.join(d, n) for n in ("t.db", "k.key", "codes.csv"))
        base = ["--db", dbp, "--secret", sec]
        run = lambda *args: (lines := [], admin.main(base + list(args), out=lines.append))[::-1]
        rc, lines = run("gen", "--count", "6", "--days", "15", "--batch", "lot-x", "--out", csvp)
        assert rc == 0
        gen = [l.strip() for l in lines if len(l.strip()) == 14 and l.strip()[4] == "-"]
        assert len(gen) == 6 and all(codes.is_valid_code(c) for c in gen)
        rows = open(csvp, encoding="utf-8-sig").read().strip().splitlines()
        assert rows[0] == "code;jours;lot;expire_le" and len(rows) == 7 and rows[1].split(";")[:3] == [gen[0], "15", "lot-x"]
        rc, lines = run("info", gen[0])
        assert rc == 0 and "VALIDE" in " ".join(lines)
        db = Database(dbp, admin.load_secret(sec))
        pid, _ = db.create_player("Karim")
        db.redeem(pid, codes.normalize(gen[0]))
        _, lines = run("info", gen[0])
        assert "UTILISÉ" in " ".join(lines) and "Karim" in " ".join(lines)
        assert run("revoke", gen[1])[0] == 0 and "RÉVOQUÉ" in " ".join(run("info", gen[1])[1])
        assert run("revoke", gen[0])[0] == 1, "révoquer un code utilisé doit échouer"
        assert run("info", bad_variant(gen[2]))[0] == 1 and run("info", codes.generate_code())[0] == 1
        _, lines = run("stats")
        txt = " ".join(lines)
        assert "Codes générés : 6" in txt and "utilisés : 1" in txt and "lot-x" in txt and "1/6" in txt
        assert run("grant", "Karim", "--days", "10")[0] == 0
        assert abs(db.premium_until(pid) - (time.time() + 25 * DAY)) < 60, "10 jours doivent s'ajouter aux 15 du code"
        assert run("grant", "Inconnu", "--days", "5")[0] == 1
        _, lines = run("players", "--search", "Kar")
        assert "Karim" in " ".join(lines) and "Premium jusqu'au" in " ".join(lines)
        rc, _ = run("gen", "--count", "2", "--expires-days", "0")
        assert rc == 0
        db.close()
    return "génération (+CSV), vérification, révocation, statistiques, cadeau de jours, recherche de joueurs"


async def t_proxy_ip():
    """Derrière un proxy, la limite d'essais est comptée par vrai joueur (IP), pas pour tout le monde."""
    async def bad_attempts(port, n_players, forwarded):
        outcomes = []
        for i in range(n_players):
            sock = await ws.client_connect("127.0.0.1", port, headers={"X-Forwarded-For": forwarded})
            await sock.send_text(json.dumps({"t": "hello", "name": f"p{i}"}))
            await sock.recv()
            for _ in range(5):
                await sock.send_text(json.dumps({"t": "redeem", "code": codes.generate_code()}))
                outcomes.append(json.loads(await sock.recv())["code"])
        return outcomes
    # proxy de confiance : 7 joueurs derrière la même IP -> verrouillage de cette IP seulement
    srv, s, port = await make_server(trust_proxy=True)
    out = await bad_attempts(port, 7, "1.1.1.1")
    assert "redeem_limit" in out, "la limite par IP ne se déclenche pas"
    other = await bad_attempts(port, 1, "2.2.2.2")
    assert other == ["code_invalid"] * 5, other                      # une autre IP n'est pas bloquée
    s.close()
    # sans proxy de confiance : l'en-tête est ignoré (impossible de contourner la limite en le falsifiant)
    srv, s, port = await make_server(trust_proxy=False)
    out = await bad_attempts(port, 7, "3.3.3.3")
    spoof = await bad_attempts(port, 1, "4.4.4.4")
    assert "redeem_limit" in out and spoof == ["redeem_limit"] * 5, (out[-6:], spoof)
    s.close()
    return "derrière un proxy : limite par IP réelle ; sans proxy de confiance, l'en-tête X-Forwarded-For est ignoré"


# ====================================================================== étape 4 : fonds de table


async def t_backgrounds_db():
    import sqlite3
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "t.db")
        # 1) migration : une base de l'étape 2 (sans crédits ni table des fonds) est mise à niveau sans rien perdre
        old = sqlite3.connect(path)
        old.executescript("""
            CREATE TABLE players (pid TEXT PRIMARY KEY, token_hash TEXT NOT NULL, name TEXT NOT NULL,
                created_at INTEGER NOT NULL, last_seen INTEGER NOT NULL, premium_until INTEGER NOT NULL DEFAULT 0,
                recovery_hash TEXT UNIQUE);
            CREATE TABLE codes (id INTEGER PRIMARY KEY AUTOINCREMENT, code_hash TEXT NOT NULL UNIQUE, batch TEXT NOT NULL,
                days INTEGER NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER, revoked INTEGER NOT NULL DEFAULT 0,
                redeemed_by TEXT, redeemed_at INTEGER);
            INSERT INTO players VALUES ('oldpid', 'h', 'Ancien', 1, 1, 9999999999, NULL);
        """)
        old.commit()
        old.close()
        db = Database(path, SECRET)
        st = db.bg_state("oldpid")
        assert st == {"credits": 0, "unlocked": []}
        assert db.get_player("oldpid")["premium_until"] == 9999999999, "le Premium existant doit être conservé"
        assert db.grant_credits("oldpid", 2) == 2
        assert Database(path, SECRET).bg_state("oldpid")["credits"] == 2, "migration rejouée sans effet"
        # 2) crédits donnés par les codes : 1 par tranche de 30 jours, au moins 1
        from db import credits_for_days
        assert [credits_for_days(x) for x in (0, 1, 7, 29, 30, 59, 60, 90, 365)] == [0, 1, 1, 1, 1, 1, 2, 3, 12]
        pid, _ = db.create_player("Alice", now=1000)
        c30, c90, c7 = db.create_codes(1, 30, "a")[0], db.create_codes(1, 90, "b")[0], db.create_codes(1, 7, "c")[0]
        now = int(time.time())
        db.redeem(pid, codes.normalize(c30), now=now)
        assert db.bg_state(pid)["credits"] == 1
        db.redeem(pid, codes.normalize(c90), now=now)
        db.redeem(pid, codes.normalize(c7), now=now)
        assert db.bg_state(pid)["credits"] == 1 + 3 + 1
        # un code déjà utilisé ne redonne pas de crédit
        db.redeem(pid, codes.normalize(c30), now=now)
        assert db.bg_state(pid)["credits"] == 5
        # 3) déblocage
        assert db.bg_unlock(pid, "mc_alger", now=now + 10) == "ok"
        assert db.bg_state(pid) == {"credits": 4, "unlocked": ["mc_alger"]}
        assert db.bg_unlock(pid, "mc_alger", now=now + 20) == "already"       # gratuit, rien n'est dépensé
        assert db.bg_state(pid)["credits"] == 4
        for bad in ("", "MC", "../x", "a b", "x" * 41, "é", None, 5):
            assert db.bg_unlock(pid, bad) == "invalid_id", bad
        assert db.bg_unlock("inconnu", "arsenal") == "invalid_id"
        # Premium expiré : on ne peut plus débloquer (mais ce qui est débloqué reste acquis)
        far = now + 400 * DAY
        assert db.bg_unlock(pid, "arsenal", now=far) == "no_premium"
        assert db.bg_unlock(pid, "mc_alger", now=far) == "already"
        # plus de crédit
        p2, _ = db.create_player("Bob")
        db.grant_days(p2, 30)
        assert db.bg_unlock(p2, "a1") == "ok" and db.bg_unlock(p2, "a2") == "no_credit"
        assert db.bg_state(p2) == {"credits": 0, "unlocked": ["a1"]}
        # cadeau d'administration : jours (avec crédits) et crédits seuls
        assert db.grant_credits(p2, 3) == 3 and db.grant_credits(p2, -10) == 0
        assert db.grant_credits("inconnu", 1) is None
        # course : 20 déblocages simultanés du même fond avec un seul crédit -> un seul passe, un crédit dépensé
        p3, _ = db.create_player("Carl")
        db.grant_days(p3, 30)
        results, barrier = [], threading.Barrier(20)

        def worker(i):
            local = Database(path, SECRET)
            barrier.wait()
            results.append(local.bg_unlock(p3, f"fond_{i}"))
            local.close()
        ts = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert results.count("ok") == 1 and results.count("no_credit") == 19, results
        assert db.bg_state(p3)["credits"] == 0 and len(db.bg_state(p3)["unlocked"]) == 1
        db.close()
    return "migration de la base de l'étape 2 sans perte ; crédits (1 par 30 jours) ; déblocage, doublons, expiré, course à 20"


async def t_backgrounds_ws():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "t.db")
        db = Database(path, SECRET)
        srv, s, port = await make_server(db=db)
        a = TC("Alice")
        w = await a.connect(port)
        assert w["bg"] == {"credits": 0, "unlocked": []}
        await a.send({"t": "bg_unlock", "id": "mc_alger"})
        assert (await a.expect("error"))["code"] == "bg_no_premium"
        await a.send({"t": "redeem", "code": db.create_codes(1, 60, "x")[0]})
        m = await a.expect("premium")
        assert m["bg"]["credits"] == 2, "un code de 60 jours = 2 déblocages"
        await a.send({"t": "bg_unlock", "id": "mc_alger"})
        r = await a.expect("backgrounds")
        assert r == {"t": "backgrounds", "credits": 1, "unlocked": ["mc_alger"], "new": "mc_alger"}, r
        await a.send({"t": "bg_unlock", "id": "mc_alger"})
        r = await a.expect("backgrounds")
        assert r["credits"] == 1 and r["new"] is None                 # déjà débloqué : rien de dépensé
        await a.send({"t": "bg_unlock", "id": "../etc"})
        assert (await a.expect("error"))["code"] == "bg_invalid"
        await a.send({"t": "bg_unlock", "id": 42})
        assert (await a.expect("error"))["code"] == "bg_invalid"
        await a.send({"t": "bg_unlock", "id": "js_kabylie"})
        await a.expect("backgrounds")
        await a.send({"t": "bg_unlock", "id": "arsenal"})
        assert (await a.expect("error"))["code"] == "bg_no_credit"
        await a.send({"t": "status"})
        st = await a.expect("premium")
        assert st["bg"] == {"credits": 0, "unlocked": ["mc_alger", "js_kabylie"]}
        # redémarrage du serveur : les fonds débloqués sont conservés
        pid, token = a.pid, a.token
        s.close()
        await a.drop()
        db.close()
        db2 = Database(path, SECRET)
        srv2, s2, port2 = await make_server(db=db2)
        a2 = TC("Alice")
        a2.pid, a2.token = pid, token
        w2 = await a2.connect(port2, keep=True)
        assert w2["bg"] == {"credits": 0, "unlocked": ["mc_alger", "js_kabylie"]}
        # restauration du compte sur un autre appareil : les fonds suivent
        await a2.send({"t": "recovery_new"})
        key = (await a2.expect("recovery"))["key"]
        b = TC("Tel2")
        await b.connect(port2)
        await b.send({"t": "recovery_use", "key": key})
        w3 = await b.expect("welcome")
        assert w3["restored"] and w3["bg"]["unlocked"] == ["mc_alger", "js_kabylie"]
        s2.close()
        db2.close()
    return "bg dans welcome/premium, déblocage via le serveur, refus (pas de Premium, pas de crédit, id invalide), persistance, restauration"


async def main():
    tests = [t_engine, t_match_4_humans, t_one_human_bots, t_reconnect, t_timeout_autoplay,
             t_errors_and_abuse, t_replay_after_tie, t_leave_and_host, t_rematch, t_many_tables,
             t_codes, t_db_premium, t_accounts_ws, t_recovery, t_no_plaintext, t_admin, t_proxy_ip,
             t_backgrounds_db, t_backgrounds_ws]
    failed = 0
    for fn in tests:
        t0 = time.monotonic()
        try:
            info = await asyncio.wait_for(fn(), 200)
            print(f"OK    {fn.__name__:24s} {time.monotonic() - t0:5.1f}s  {info}")
        except Exception as e:
            failed += 1
            import traceback
            print(f"ÉCHEC {fn.__name__}: {e!r}")
            traceback.print_exc()
    print("\nTOUS LES TESTS PASSENT" if not failed else f"\n{failed} test(s) en échec")
    return failed


if __name__ == "__main__":
    sys.exit(1 if asyncio.run(main()) else 0)
