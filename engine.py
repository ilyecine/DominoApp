"""Règles du domino double-six, 4 joueurs (2 contre 2).

Miroir exact de app/.../engine/Rules.kt : si une règle change, elle doit changer aux deux endroits.
Sièges : 0, 1, 2, 3 dans le sens de jeu. Équipes : sièges 0 et 2 contre sièges 1 et 3 (équipe = siège % 2).
Une pierre est un tuple (a, b) avec a <= b. Les extrémités sont 'L' (gauche) et 'R' (droite).
"""
from dataclasses import dataclass, field, replace

TARGET = 100
ALL_TILES = [(i, j) for i in range(7) for j in range(i, 7)]


def team_of(seat): return seat % 2
def partner_of(seat): return (seat + 2) % 4
def pips(t): return t[0] + t[1]
def has(t, n): return t[0] == n or t[1] == n
def other(t, n): return t[1] if t[0] == n else t[0]


@dataclass
class State:
    hands: list            # 4 listes de pierres
    chain: list            # [(pierre, gauche, droite), ...]
    start: int             # index de la première pierre posée dans la chaîne
    turn: int
    starter: int
    forced: object         # pierre obligatoire pour le 1er coup, ou None
    passes: int
    missing: list          # 4 ensembles : chiffres que le joueur n'a forcément plus
    result: object = None  # dict ou None
    history: list = field(default_factory=list)  # ("P", siège, pierre, bout) / ("X", siège)


def new_round(rng, prev_winner, prev_starter):
    """1re manche (prev_starter None) : le détenteur du double-six commence et doit le poser.
    Ensuite : le gagnant de la manche précédente commence avec la pierre de son choix."""
    deck = ALL_TILES[:]
    rng.shuffle(deck)
    hands = [sorted(deck[s * 7:s * 7 + 7]) for s in range(4)]
    first = prev_starter is None
    if first:
        starter = next(i for i in range(4) if (6, 6) in hands[i])
    else:
        starter = prev_winner if prev_winner is not None else (prev_starter + 1) % 4
    return State(hands, [], 0, starter, starter, (6, 6) if first else None, 0,
                 [frozenset() for _ in range(4)])


def legal_moves(s, seat):
    """Coups possibles. Si les deux bouts sont identiques, un seul côté est proposé (le plus court)."""
    hand = s.hands[seat]
    if not s.chain:
        if s.forced is not None:
            return [(s.forced, 'R')]
        return [(t, 'R') for t in hand]
    l, r = s.chain[0][1], s.chain[-1][2]
    out = []
    if l == r:
        left_count = s.start
        right_count = len(s.chain) - 1 - s.start
        side = 'L' if left_count < right_count else 'R'
        out = [(t, side) for t in hand if has(t, r)]
    else:
        for t in hand:
            if has(t, r):
                out.append((t, 'R'))
            if has(t, l):
                out.append((t, 'L'))
    return out


def is_valid_play(s, seat, tile, end):
    """Validation d'un coup reçu d'un client : plus permissive que legal_moves (accepte les deux
    côtés quand les bouts sont identiques), mais jamais un coup contraire aux règles."""
    if tile not in s.hands[seat] or end not in ('L', 'R'):
        return False
    if not s.chain:
        return s.forced is None or tile == s.forced
    return has(tile, s.chain[0][1] if end == 'L' else s.chain[-1][2])


def apply(s, move, record=True):
    """Joue le coup du joueur dont c'est le tour."""
    seat = s.turn
    tile, end = move
    hands = [list(h) for h in s.hands]
    hands[seat].remove(tile)
    chain = list(s.chain)
    start = s.start
    if not chain:
        chain = [(tile, tile[0], tile[1])]
        start = 0
    elif end == 'L':
        v = chain[0][1]
        chain.insert(0, (tile, other(tile, v), v))
        start += 1
    else:
        v = chain[-1][2]
        chain.append((tile, v, other(tile, v)))
    hist = s.history + [("P", seat, tile, end)] if record else s.history
    n = replace(s, hands=hands, chain=chain, start=start, passes=0, forced=None, history=hist)
    if not hands[seat]:
        # Domino ! L'équipe marque les points restant chez les deux adversaires.
        pts = sum(pips(t) for t in hands[(seat + 1) % 4] + hands[(seat + 3) % 4])
        n.result = dict(winner_seat=seat, winner_team=team_of(seat), points=pts, blocked=False)
    else:
        n.turn = (seat + 1) % 4
    return n


def do_pass(s, record=True):
    """Le joueur dont c'est le tour passe (il n'a aucune pierre jouable)."""
    seat = s.turn
    ends = {s.chain[0][1], s.chain[-1][2]}
    missing = list(s.missing)
    missing[seat] = missing[seat] | ends
    hist = s.history + [("X", seat)] if record else s.history
    n = replace(s, missing=missing, passes=s.passes + 1, history=hist)
    if n.passes >= 4:
        n.result = resolve_blocked(n)
    else:
        n.turn = (seat + 1) % 4
    return n


def resolve_blocked(s):
    """Jeu bloqué : on compare les joueurs un par un. Celui qui a le moins de points dans sa main
    fait gagner son équipe, même si le total de ses deux mains est plus élevé que celui des
    adversaires. L'équipe gagnante marque la somme des points restant chez les deux adversaires.
    Si le plus petit total est partagé par des joueurs adverses : égalité, personne ne marque
    et la manche est rejouée (le détenteur du double-six commence)."""
    pts = [sum(pips(t) for t in s.hands[i]) for i in range(4)]
    m = min(pts)
    lowest = [i for i in range(4) if pts[i] == m]
    if len({team_of(i) for i in lowest}) > 1:
        return dict(winner_seat=None, winner_team=None, points=0, blocked=True)
    w = lowest[0]
    gain = pts[(w + 1) % 4] + pts[(w + 3) % 4]
    return dict(winner_seat=w, winner_team=team_of(w), points=gain, blocked=True)


def played_tiles(s):
    return {c[0] for c in s.chain}
