"""Base de données SQLite : comptes joueurs, Premium, codes.

Rien de sensible n'est stocké en clair : jetons, clés de récupération et codes Premium sont enregistrés
sous forme d'empreintes HMAC (clé secrète dans secret.key, à sauvegarder avec domino.db).
"""
import hmac
import os
import re
import secrets
import sqlite3
import time

import codes

DAY = 86400
BG_ID = re.compile(r"^[a-z0-9_]{1,40}$")   # identifiant d'un fond de table (nom du fichier image, en minuscules)


def credits_for_days(days):
    """Déblocages de fond offerts par une durée de Premium : 1 par tranche de 30 jours (au moins 1)."""
    days = int(days)
    return max(1, days // 30) if days > 0 else 0

SCHEMA = """
CREATE TABLE IF NOT EXISTS players (
    pid            TEXT PRIMARY KEY,
    token_hash     TEXT NOT NULL,
    name           TEXT NOT NULL,
    created_at     INTEGER NOT NULL,
    last_seen      INTEGER NOT NULL,
    premium_until  INTEGER NOT NULL DEFAULT 0,
    recovery_hash  TEXT UNIQUE,
    bg_credits     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS unlocks (
    pid          TEXT NOT NULL,
    bg_id        TEXT NOT NULL,
    unlocked_at  INTEGER NOT NULL,
    PRIMARY KEY (pid, bg_id)
);
CREATE TABLE IF NOT EXISTS codes (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    code_hash    TEXT NOT NULL UNIQUE,
    batch        TEXT NOT NULL,
    days         INTEGER NOT NULL,
    created_at   INTEGER NOT NULL,
    expires_at   INTEGER,
    revoked      INTEGER NOT NULL DEFAULT 0,
    redeemed_by  TEXT,
    redeemed_at  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_codes_batch ON codes(batch);
"""


def load_secret(path):
    """Lit (ou crée au premier lancement) la clé secrète du serveur."""
    if os.path.exists(path):
        with open(path, "rb") as f:
            data = f.read()
        if len(data) >= 16:
            return data
    data = secrets.token_bytes(32)
    with open(path, "wb") as f:
        f.write(data)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return data


class Database:
    def __init__(self, path, secret: bytes):
        self.secret = secret
        self.con = sqlite3.connect(path, timeout=10, isolation_level=None)   # transactions gérées à la main
        self.con.row_factory = sqlite3.Row
        if path != ":memory:":
            self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA busy_timeout=10000")
        self.con.executescript(SCHEMA)
        self._migrate()

    def _migrate(self):
        """Met à niveau une base créée par une version précédente (sans perdre de données)."""
        cols = {r["name"] for r in self.con.execute("PRAGMA table_info(players)")}
        if "bg_credits" not in cols:
            self.con.execute("ALTER TABLE players ADD COLUMN bg_credits INTEGER NOT NULL DEFAULT 0")

    def close(self):
        self.con.close()

    def _h(self, value):
        return codes.digest(self.secret, value)

    # ------------------------------------------------------------------ joueurs

    def create_player(self, name, now=None):
        """Crée un compte anonyme. Retourne (pid, token) : le token n'est donné qu'ici."""
        now = int(now if now is not None else time.time())
        pid = secrets.token_hex(8)
        token = secrets.token_hex(16)
        self.con.execute(
            "INSERT INTO players (pid, token_hash, name, created_at, last_seen) VALUES (?,?,?,?,?)",
            (pid, self._h(token), name, now, now))
        return pid, token

    def get_player(self, pid):
        r = self.con.execute("SELECT * FROM players WHERE pid=?", (pid,)).fetchone()
        return dict(r) if r else None

    def token_ok(self, row, token):
        return hmac.compare_digest(row["token_hash"], self._h(token))

    def touch_player(self, pid, name, now=None):
        now = int(now if now is not None else time.time())
        self.con.execute("UPDATE players SET name=?, last_seen=? WHERE pid=?", (name, now, pid))

    def rotate_token(self, pid):
        token = secrets.token_hex(16)
        self.con.execute("UPDATE players SET token_hash=? WHERE pid=?", (self._h(token), pid))
        return token

    def delete_player(self, pid):
        self.con.execute("DELETE FROM players WHERE pid=?", (pid,))

    def premium_until(self, pid):
        r = self.con.execute("SELECT premium_until FROM players WHERE pid=?", (pid,)).fetchone()
        return int(r["premium_until"]) if r else 0

    def new_recovery_key(self, pid):
        """Génère une nouvelle clé de récupération (l'ancienne cesse de fonctionner)."""
        while True:
            key = codes.generate_recovery_key()
            try:
                self.con.execute("UPDATE players SET recovery_hash=? WHERE pid=?", (self._h(key), pid))
                return codes.pretty(key)
            except sqlite3.IntegrityError:
                continue

    def find_by_recovery(self, key):
        r = self.con.execute("SELECT pid FROM players WHERE recovery_hash=?", (self._h(key),)).fetchone()
        return r["pid"] if r else None

    def search_players(self, query="", limit=50):
        q = f"%{query}%"
        rows = self.con.execute(
            "SELECT pid, name, created_at, last_seen, premium_until, bg_credits FROM players "
            "WHERE name LIKE ? OR pid LIKE ? ORDER BY last_seen DESC LIMIT ?", (q, q, limit)).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ Premium

    def grant_days(self, pid, days, now=None, credits=None):
        """Offre des jours de Premium (à partir de maintenant, ou de la fin du Premium en cours),
        avec les déblocages de fond correspondants (par défaut 1 par tranche de 30 jours)."""
        now = int(now if now is not None else time.time())
        self.con.execute("BEGIN IMMEDIATE")
        try:
            r = self.con.execute("SELECT premium_until FROM players WHERE pid=?", (pid,)).fetchone()
            if r is None:
                self.con.execute("ROLLBACK")
                return None
            until = max(now, int(r["premium_until"])) + int(days) * DAY
            gained = credits_for_days(days) if credits is None else int(credits)
            self.con.execute("UPDATE players SET premium_until=?, bg_credits=bg_credits+? WHERE pid=?",
                             (until, gained, pid))
            self.con.execute("COMMIT")
            return until
        except Exception:
            self.con.execute("ROLLBACK")
            raise

    # ------------------------------------------------------------------ fonds de table

    def bg_state(self, pid):
        """Déblocages disponibles et fonds déjà débloqués du joueur."""
        r = self.con.execute("SELECT bg_credits FROM players WHERE pid=?", (pid,)).fetchone()
        if r is None:
            return {"credits": 0, "unlocked": []}
        rows = self.con.execute("SELECT bg_id FROM unlocks WHERE pid=? ORDER BY unlocked_at, rowid", (pid,)).fetchall()
        return {"credits": int(r["bg_credits"]), "unlocked": [x["bg_id"] for x in rows]}

    def grant_credits(self, pid, count):
        """Ajoute des déblocages de fond (administration). Retourne le nouveau total, ou None si joueur inconnu."""
        cur = self.con.execute("UPDATE players SET bg_credits=MAX(0, bg_credits+?) WHERE pid=?", (int(count), pid))
        return self.bg_state(pid)["credits"] if cur.rowcount == 1 else None

    def bg_unlock(self, pid, bg_id, now=None):
        """Débloque un fond en dépensant un déblocage. Statut : ok | already | no_premium | no_credit | invalid_id."""
        if not isinstance(bg_id, str) or not BG_ID.match(bg_id):
            return "invalid_id"
        now = int(now if now is not None else time.time())
        self.con.execute("BEGIN IMMEDIATE")
        try:
            r = self.con.execute("SELECT premium_until, bg_credits FROM players WHERE pid=?", (pid,)).fetchone()
            if r is None:
                status = "invalid_id"
            elif self.con.execute("SELECT 1 FROM unlocks WHERE pid=? AND bg_id=?", (pid, bg_id)).fetchone():
                status = "already"                       # déjà à toi : gratuit, sans condition
            elif int(r["premium_until"]) <= now:
                status = "no_premium"
            elif int(r["bg_credits"]) <= 0:
                status = "no_credit"
            else:
                self.con.execute("UPDATE players SET bg_credits=bg_credits-1 WHERE pid=?", (pid,))
                self.con.execute("INSERT INTO unlocks (pid, bg_id, unlocked_at) VALUES (?,?,?)", (pid, bg_id, now))
                status = "ok"
            self.con.execute("COMMIT")
            return status
        except Exception:
            self.con.execute("ROLLBACK")
            raise

    # ------------------------------------------------------------------ codes

    def create_codes(self, count, days, batch, expires_days=None, now=None):
        """Génère des codes. Retourne la liste en clair : c'est la SEULE fois où on peut les lire."""
        now = int(now if now is not None else time.time())
        expires = now + int(expires_days) * DAY if expires_days else None
        out = []
        self.con.execute("BEGIN IMMEDIATE")
        try:
            while len(out) < count:
                code = codes.generate_code()
                try:
                    self.con.execute(
                        "INSERT INTO codes (code_hash, batch, days, created_at, expires_at) VALUES (?,?,?,?,?)",
                        (self._h(code), batch, int(days), now, expires))
                except sqlite3.IntegrityError:
                    continue
                out.append(codes.pretty(code))
            self.con.execute("COMMIT")
        except Exception:
            self.con.execute("ROLLBACK")
            raise
        return out

    def redeem(self, pid, code, now=None):
        """Active un code pour un joueur, de façon atomique : un code ne sert jamais deux fois.
        Retourne (statut, premium_until, jours_ajoutés), statut = ok | already_yours | invalid."""
        now = int(now if now is not None else time.time())
        h = self._h(code)
        self.con.execute("BEGIN IMMEDIATE")
        try:
            cur = self.con.execute(
                "UPDATE codes SET redeemed_by=?, redeemed_at=? WHERE code_hash=? AND redeemed_by IS NULL "
                "AND revoked=0 AND (expires_at IS NULL OR expires_at > ?)", (pid, now, h, now))
            if cur.rowcount == 1:
                days = self.con.execute("SELECT days FROM codes WHERE code_hash=?", (h,)).fetchone()["days"]
                r = self.con.execute("SELECT premium_until FROM players WHERE pid=?", (pid,)).fetchone()
                until = max(now, int(r["premium_until"])) + days * DAY
                self.con.execute("UPDATE players SET premium_until=?, bg_credits=bg_credits+? WHERE pid=?",
                                 (until, credits_for_days(days), pid))
                self.con.execute("COMMIT")
                return "ok", until, days
            row = self.con.execute("SELECT redeemed_by FROM codes WHERE code_hash=?", (h,)).fetchone()
            until = self.premium_until(pid)
            self.con.execute("COMMIT")
            if row is not None and row["redeemed_by"] == pid:
                return "already_yours", until, 0
            return "invalid", until, 0
        except Exception:
            self.con.execute("ROLLBACK")
            raise

    def code_info(self, code):
        r = self.con.execute(
            "SELECT c.*, p.name AS redeemer_name FROM codes c LEFT JOIN players p ON p.pid=c.redeemed_by "
            "WHERE c.code_hash=?", (self._h(code),)).fetchone()
        return dict(r) if r else None

    def revoke(self, code):
        cur = self.con.execute("UPDATE codes SET revoked=1 WHERE code_hash=? AND redeemed_by IS NULL",
                               (self._h(code),))
        return cur.rowcount == 1

    def stats(self, now=None):
        now = int(now if now is not None else time.time())
        q = lambda sql, *a: self.con.execute(sql, a).fetchone()[0]
        batches = [dict(r) for r in self.con.execute(
            "SELECT batch, COUNT(*) AS total, SUM(redeemed_by IS NOT NULL) AS used, SUM(revoked) AS revoked, "
            "MIN(days) AS days FROM codes GROUP BY batch ORDER BY MIN(created_at)").fetchall()]
        return {
            "players": q("SELECT COUNT(*) FROM players"),
            "premium_active": q("SELECT COUNT(*) FROM players WHERE premium_until > ?", now),
            "codes_total": q("SELECT COUNT(*) FROM codes"),
            "codes_used": q("SELECT COUNT(*) FROM codes WHERE redeemed_by IS NOT NULL"),
            "unlocks": q("SELECT COUNT(*) FROM unlocks"),
            "batches": batches,
        }
