"""Robots du serveur (sièges vides, joueurs déconnectés ou absents). Miroir de ai/Bots.kt.

Un robot ne regarde que sa propre main et les informations publiques (pierres posées, passes,
nombre de pierres de chacun) : jamais les mains des autres.
"""
import random
import engine as E

LEVELS = ("easy", "medium", "hard")


def heuristic(s, seat, move):
    t, end = move
    if not s.chain:
        x, y = t
    elif end == 'L':
        x, y = E.other(t, s.chain[0][1]), s.chain[-1][2]
    else:
        x, y = s.chain[0][1], E.other(t, s.chain[-1][2])
    rest = [q for q in s.hands[seat] if q != t]
    if not rest:
        return 1000.0                                   # on gagne la manche
    sc = E.pips(t) * 0.45                               # se débarrasser des grosses pierres
    if t[0] == t[1]:
        sc += 3.5                                       # les doubles se placent difficilement plus tard
    sc += 1.1 * (sum(E.has(q, x) for q in rest) + sum(E.has(q, y) for q in rest))
    sc += 0.4 * len({v for q in rest for v in q})       # garder de la variété
    for o in ((seat + 1) % 4, (seat + 3) % 4):
        if x in s.missing[o]:
            sc += 2.5                                   # un adversaire n'a pas ce chiffre
        if y in s.missing[o]:
            sc += 2.5
    p = E.partner_of(seat)
    if x in s.missing[p]:
        sc -= 2.5                                       # ne pas bloquer le partenaire
    if y in s.missing[p]:
        sc -= 2.5
    return sc


def easy(s, seat, rng):
    moves = E.legal_moves(s, seat)
    if rng.random() < 0.3:
        return max(moves, key=lambda m: heuristic(s, seat, m))
    return rng.choice(moves)


def medium(s, seat, rng):
    return max(E.legal_moves(s, seat), key=lambda m: heuristic(s, seat, m) + rng.random() * 1.2)


def _sample_hands(s, me, rng):
    """Répartition plausible des pierres inconnues (tailles de mains et passes respectées)."""
    played = E.played_tiles(s)
    mine = s.hands[me]
    unseen = [t for t in E.ALL_TILES if t not in played and t not in mine]
    sizes = [len(h) for h in s.hands]
    others = [i for i in range(4) if i != me]
    for _ in range(25):
        order = unseen[:]
        rng.shuffle(order)
        order.sort(key=lambda t: sum(all(not E.has(t, n) for n in s.missing[o]) for o in others))
        hands = [[] for _ in range(4)]
        hands[me] = list(mine)
        ok = True
        for t in order:
            elig = [o for o in others if len(hands[o]) < sizes[o] and all(not E.has(t, n) for n in s.missing[o])]
            if not elig:
                ok = False
                break
            hands[rng.choice(elig)].append(t)
        if ok:
            return hands
    shuffled = unseen[:]
    rng.shuffle(shuffled)
    hands = [[] for _ in range(4)]
    hands[me] = list(mine)
    i = 0
    for o in others:
        for _ in range(sizes[o]):
            hands[o].append(shuffled[i])
            i += 1
    return hands


def _rollout(s, my_team, rng):
    guard = 0
    while s.result is None and guard < 80:
        guard += 1
        moves = E.legal_moves(s, s.turn)
        if not moves:
            s = E.do_pass(s, record=False)
        elif len(moves) == 1:
            s = E.apply(s, moves[0], record=False)
        else:
            seat = s.turn
            s = E.apply(s, max(moves, key=lambda m: heuristic(s, seat, m) + rng.random() * 2.0), record=False)
    r = s.result
    if r is None or r["winner_team"] is None:
        return 0.0
    value = r["points"] + 5.0
    return value if r["winner_team"] == my_team else -value


def strong(samples):
    def choose(s, seat, rng):
        moves = E.legal_moves(s, seat)
        if len(moves) == 1:
            return moves[0]
        my_team = E.team_of(seat)
        totals = [0.0] * len(moves)
        for _ in range(samples):
            world = E.State(**{**s.__dict__, "hands": _sample_hands(s, seat, rng)})
            for i, m in enumerate(moves):
                totals[i] += _rollout(E.apply(world, m, record=False), my_team, rng)
        best = max(range(len(moves)), key=lambda i: totals[i] / samples + 0.05 * heuristic(s, seat, moves[i]))
        return moves[best]
    return choose


def choose(level, s, seat, rng=None):
    """Point d'entrée : choisit un coup légal pour le siège indiqué, selon le niveau."""
    rng = rng or random.Random()
    if level == "easy":
        return easy(s, seat, rng)
    if level == "hard":
        return strong(30)(s, seat, rng)
    return medium(s, seat, rng)
