"""Serveur de domino en ligne.

Lancement :  python server.py            (port 8765, base domino.db, clé secret.key)
             python server.py --port 9000 --db autre.db
Bibliothèque standard uniquement : rien à installer.
"""
import argparse
import asyncio
import json
import logging
import random
import time

import codes
import ws
from db import Database, load_secret
from table import FAST, Player, Table, Timing

log = logging.getLogger("domino")

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # sans I, O, 0, 1 (on les confond)
MAX_CONNS = 2000
MAX_TABLES = 500
IDLE_RECV = 75.0                                       # sans aucun message pendant ce délai : on coupe

ERRORS = {
    "bad_json": "Message illisible.", "bad_message": "Message invalide.", "need_hello": "Identification requise.",
    "auth": "Identification refusée.", "already_in_table": "Tu es déjà à une table.",
    "no_table": "Cette table n'existe pas.", "table_full": "La table est complète.",
    "in_progress": "La partie a déjà commencé.", "not_host": "Seul l'hôte peut faire ça.",
    "bad_phase": "Action impossible maintenant.", "bad_seat": "Place invalide.", "seat_taken": "Place déjà prise.",
    "bad_level": "Niveau invalide.", "not_your_turn": "Ce n'est pas ton tour.", "illegal_move": "Coup interdit.",
    "too_many_tables": "Le serveur est complet, réessaie plus tard.", "rate_limit": "Trop de messages.",
    "code_format": "Code incorrect : vérifie ta saisie.", "code_invalid": "Code invalide ou déjà utilisé.",
    "redeem_limit": "Trop d'essais. Réessaie dans une heure.", "recovery_invalid": "Clé de récupération invalide.",
    "replaced": "Ton compte s'est connecté depuis un autre appareil.",
    "bg_no_credit": "Aucun déblocage disponible : chaque mois de Premium en donne un.",
    "bg_no_premium": "Active ton Premium pour débloquer un fond.", "bg_invalid": "Fond inconnu.",
}


class FailureLimiter:
    """Limite les essais ratés (codes Premium, clés de récupération) : au plus [maximum] par [window] secondes."""

    def __init__(self, maximum, window):
        self.maximum, self.window, self.hits = maximum, window, {}

    def _recent(self, key, now):
        recent = [t for t in self.hits.get(key, []) if now - t < self.window]
        if recent:
            self.hits[key] = recent
        else:
            self.hits.pop(key, None)
        return recent

    def blocked(self, key, now=None):
        return len(self._recent(key, now if now is not None else time.monotonic())) >= self.maximum

    def fail(self, key, now=None):
        now = now if now is not None else time.monotonic()
        self._recent(key, now)
        self.hits.setdefault(key, []).append(now)


def clean_name(raw):
    name = "".join(ch for ch in str(raw or "") if ch.isprintable()).strip()[:16]
    return name or "Joueur"


class Conn:
    """Une connexion WebSocket avec une file d'envoi : un client lent ne bloque jamais une table."""

    def __init__(self, sock, peer, limit=40):
        self.sock = sock
        self.peer = peer
        self.limit = limit
        self.q = asyncio.Queue()
        self.closed = False
        self.player = None
        self.window_start = time.monotonic()
        self.window_count = 0

    def send(self, msg):
        if self.closed:
            return
        if self.q.qsize() > 300:
            self.close()
            return
        self.q.put_nowait(json.dumps(msg, separators=(",", ":")))

    async def writer_loop(self):
        try:
            while True:
                m = await self.q.get()
                if m is None:
                    break
                await self.sock.send_text(m)
        except Exception:
            pass
        finally:
            self.closed = True
            await self.sock.close()

    def close(self):
        if not self.closed:
            self.closed = True
            self.q.put_nowait(None)

    def allow(self):
        now = time.monotonic()
        if now - self.window_start > 2.0:
            self.window_start, self.window_count = now, 0
        self.window_count += 1
        return self.window_count <= self.limit


class Server:
    def __init__(self, timing=None, rng=None, msg_limit=40, db=None, trust_proxy=False):
        # trust_proxy : à n'activer que si le serveur est derrière un proxy HTTPS (Caddy, nginx...) et
        # injoignable autrement : l'adresse IP du joueur est alors lue dans l'en-tête X-Forwarded-For.
        self.trust_proxy = trust_proxy
        self.db = db or Database(":memory:", b"domino-test-secret-0123456789abcdef")
        self.redeem_fail = FailureLimiter(5, 3600)     # essais ratés par joueur
        self.ip_fail = FailureLimiter(30, 3600)        # essais ratés par adresse IP
        self.timing = timing or Timing()
        self.msg_limit = msg_limit          # messages max par client toutes les 2 secondes
        self.rng = rng or random.Random()
        self.players = {}    # pid -> Player (en mémoire ; la vérité est dans la base)
        self.tables = {}     # code -> Table
        self.conns = set()

    def new_code(self):
        while True:
            code = "".join(self.rng.choice(CODE_ALPHABET) for _ in range(5))
            if code not in self.tables:
                return code

    @staticmethod
    def error(conn, code):
        conn.send({"t": "error", "code": code, "msg": ERRORS.get(code, code)})

    async def start(self, host, port):
        return await asyncio.start_server(self.handle, host, port)

    async def handle(self, reader, writer):
        conn = None
        writer_task = None
        try:
            if len(self.conns) >= MAX_CONNS:
                writer.close()
                return
            headers = await asyncio.wait_for(ws.server_handshake(reader, writer), 10)
            if headers is None:
                writer.close()
                return
            peer = writer.get_extra_info("peername")
            ip = peer[0] if peer else "?"
            if self.trust_proxy and headers.get("x-forwarded-for"):
                ip = headers["x-forwarded-for"].split(",")[0].strip()[:64] or ip
            conn = Conn(ws.WebSocket(reader, writer), ip, self.msg_limit)
            self.conns.add(conn)
            writer_task = asyncio.create_task(conn.writer_loop())
            while not conn.closed:
                text = await asyncio.wait_for(conn.sock.recv(), IDLE_RECV)
                if text is None:
                    break
                if not conn.allow():
                    self.error(conn, "rate_limit")
                    break
                self.on_message(conn, text)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, ws.ProtocolError, UnicodeDecodeError):
            pass
        except Exception:
            log.exception("erreur de connexion")
        finally:
            if conn is not None:
                self.conns.discard(conn)
                p = conn.player
                if p is not None and p.conn is conn:
                    p.conn = None
                    if p.table is not None:
                        p.table.on_disconnect(p)
                conn.close()
                if writer_task is not None:
                    try:
                        await asyncio.wait_for(writer_task, 3)
                    except Exception:
                        writer_task.cancel()

    # ------------------------------------------------------------------ messages

    def on_message(self, conn, text):
        try:
            msg = json.loads(text)
        except ValueError:
            return self.error(conn, "bad_json")
        if not isinstance(msg, dict) or not isinstance(msg.get("t"), str):
            return self.error(conn, "bad_message")
        t = msg["t"]
        if t == "hello":
            return self.hello(conn, msg)
        p = conn.player
        if p is None:
            return self.error(conn, "need_hello")
        if t == "ping":
            return conn.send({"t": "pong"})
        if t == "redeem":
            return self.redeem(conn, p, msg)
        if t == "bg_unlock":
            return self.bg_unlock(conn, p, msg)
        if t == "status":
            return self.send_premium(conn, p)
        if t == "recovery_new":
            conn.send({"t": "recovery", "key": self.db.new_recovery_key(p.pid)})
            return
        if t == "recovery_use":
            return self.recovery_use(conn, p, msg)
        if t == "create":
            return self.create(conn, p, msg)
        if t == "join":
            return self.join(conn, p, msg)
        table = p.table
        if table is None:
            return self.error(conn, "no_table")
        err = None
        if t == "sit":
            err = table.sit(p, msg.get("seat"))
        elif t == "level":
            err = table.set_level(p, msg.get("level"))
        elif t == "start":
            err = table.start(p)
        elif t == "play":
            tile = msg.get("tile")
            end = msg.get("end")
            ok = (isinstance(tile, list) and len(tile) == 2 and all(type(v) is int and 0 <= v <= 6 for v in tile)
                  and tile[0] <= tile[1] and end in ("L", "R"))
            err = table.on_play(p, tuple(tile), end) if ok else "bad_message"
        elif t == "ready":
            table.on_ready(p)
        elif t == "rematch":
            table.on_rematch(p)
        elif t == "leave":
            table.leave(p)
            conn.send({"t": "left"})
        else:
            err = "bad_message"
        if err:
            self.error(conn, err)

    def player_for(self, pid):
        """(Player, ligne de la base) pour ce pid, ou (None, None) si le compte n'existe pas."""
        row = self.db.get_player(pid)
        if row is None:
            self.players.pop(pid, None)
            return None, None
        p = self.players.get(pid)
        if p is None:
            p = Player(pid, row["name"])
            self.players[pid] = p
        p.token_hash = row["token_hash"]
        p.premium_until = row["premium_until"]
        return p, row

    def hello(self, conn, msg):
        pid, token = msg.get("pid"), msg.get("token")
        name = clean_name(msg.get("name"))
        p, issued = None, None
        if isinstance(pid, str) and isinstance(token, str):
            p, row = self.player_for(pid)
            if p is not None and not self.db.token_ok(row, token):
                self.error(conn, "auth")
                conn.close()
                return
        if p is None:                      # nouveau joueur (ou compte inconnu de ce serveur)
            pid, issued = self.db.create_player(name)
            p, _ = self.player_for(pid)
        self.attach(conn, p, name, issued)

    def attach(self, conn, p, name, issued_token=None, restored=False):
        """Associe la connexion au compte et envoie « welcome » (le jeton n'est donné que s'il est nouveau)."""
        self.db.touch_player(p.pid, name)
        p.name = name
        p.premium_until = self.db.premium_until(p.pid)
        old = p.conn
        if old is not None and old is not conn:
            old.send({"t": "error", "code": "replaced", "msg": ERRORS["replaced"]})
            old.player = None
            old.close()
        p.conn = conn
        conn.player = p
        conn.send({"t": "welcome", "pid": p.pid, "token": issued_token, "name": p.name,
                   "premiumUntil": p.premium_until, "now": int(time.time()),
                   "inTable": p.table is not None, "restored": restored, "bg": self.db.bg_state(p.pid)})
        if p.table is not None:
            p.table.on_reconnect(p)

    def send_premium(self, conn, p, added=0, already=False):
        p.premium_until = self.db.premium_until(p.pid)
        conn.send({"t": "premium", "until": p.premium_until, "now": int(time.time()),
                   "added": added, "already": already, "bg": self.db.bg_state(p.pid)})

    def bg_unlock(self, conn, p, msg):
        status = self.db.bg_unlock(p.pid, msg.get("id"))
        if status in ("ok", "already"):
            conn.send({"t": "backgrounds", **self.db.bg_state(p.pid), "new": msg["id"] if status == "ok" else None})
        else:
            self.error(conn, {"no_credit": "bg_no_credit", "no_premium": "bg_no_premium"}.get(status, "bg_invalid"))

    @staticmethod
    def _ip(conn):
        return conn.peer or "?"

    def redeem(self, conn, p, msg):
        ip = self._ip(conn)
        if self.redeem_fail.blocked(p.pid) or self.ip_fail.blocked(ip):
            return self.error(conn, "redeem_limit")
        raw = msg.get("code")
        if not isinstance(raw, str) or not codes.is_valid_code(raw):
            return self.error(conn, "code_format")      # faute de frappe : ne compte pas comme une tentative
        status, until, added = self.db.redeem(p.pid, codes.normalize(raw))
        if status == "invalid":
            self.redeem_fail.fail(p.pid)
            self.ip_fail.fail(ip)
            return self.error(conn, "code_invalid")
        self.send_premium(conn, p, added=added, already=(status == "already_yours"))

    def recovery_use(self, conn, p, msg):
        """Restaure un compte sur un nouvel appareil grâce à la clé de récupération."""
        ip = self._ip(conn)
        if self.redeem_fail.blocked(p.pid) or self.ip_fail.blocked(ip):
            return self.error(conn, "redeem_limit")
        key = msg.get("key")
        pid2 = self.db.find_by_recovery(key) if isinstance(key, str) and codes.is_valid_recovery_key(key) else None
        if pid2 is None:
            self.redeem_fail.fail(p.pid)
            self.ip_fail.fail(ip)
            return self.error(conn, "recovery_invalid")
        if pid2 == p.pid:
            return self.send_premium(conn, p)
        if p.table is not None:
            return self.error(conn, "already_in_table")
        target, _ = self.player_for(pid2)
        token = self.db.rotate_token(pid2)           # le nouvel appareil reçoit un jeton neuf, l'ancien est révoqué
        old = p
        old.conn = None
        if old.premium_until == 0:                   # on supprime le compte vide créé à l'instant
            self.db.delete_player(old.pid)
            self.players.pop(old.pid, None)
        self.attach(conn, target, target.name, issued_token=token, restored=True)

    def create(self, conn, p, msg):
        if p.table is not None:
            return self.error(conn, "already_in_table")
        if len(self.tables) >= MAX_TABLES:
            return self.error(conn, "too_many_tables")
        table = Table(self.new_code(), p, self, self.timing, random.Random(self.rng.random()))
        level = msg.get("level")
        if level in ("easy", "medium", "hard"):
            table.level = level
        self.tables[table.code] = table
        table.task = asyncio.create_task(table.run())
        table.broadcast_lobby()

    def join(self, conn, p, msg):
        code = str(msg.get("code", "")).strip().upper()
        table = self.tables.get(code)
        if table is None:
            return self.error(conn, "no_table")
        if p.table is not None and p.table is not table:
            return self.error(conn, "already_in_table")
        err = table.join(p)
        if err:
            self.error(conn, err)


async def main():
    ap = argparse.ArgumentParser(description="Serveur de domino en ligne")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--db", default="domino.db", help="fichier de la base de données")
    ap.add_argument("--secret", default="secret.key", help="fichier de la clé secrète (à sauvegarder avec la base)")
    ap.add_argument("--trust-proxy", action="store_true",
                    help="lire l'IP des joueurs dans X-Forwarded-For (uniquement derrière un proxy HTTPS)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    server = Server(db=Database(args.db, load_secret(args.secret)), trust_proxy=args.trust_proxy)
    srv = await server.start(args.host, args.port)
    log.info("Serveur de domino prêt sur le port %d (Ctrl+C pour arrêter)", args.port)
    async with srv:
        await srv.serve_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
