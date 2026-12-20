"""Codes Premium (12 caractères) et clés de récupération.

Code Premium : 11 caractères tirés au hasard + 1 caractère de contrôle, affichés XXXX-XXXX-XXXX.
Le caractère de contrôle détecte toute faute de frappe sur un caractère : l'appli peut dire
« vérifie ta saisie » sans même interroger le serveur. Environ 3,6 x 10^16 codes possibles.
Alphabet de 32 caractères, sans I, O, 0, 1 (on les confond).
"""
import hashlib
import hmac
import secrets

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LEN = 12
RECOVERY_LEN = 16   # 80 bits : impossible à deviner


def normalize(raw):
    """Majuscules, sans tirets ni espaces."""
    return "".join(ch for ch in str(raw).upper() if ch.isalnum())


def check_char(body):
    """Caractère de contrôle : somme pondérée (poids impairs 1, 3, 5... donc inversibles modulo 32)."""
    return ALPHABET[sum((2 * i + 1) * ALPHABET.index(c) for i, c in enumerate(body)) % 32]


def is_valid_code(code):
    c = normalize(code)
    return len(c) == CODE_LEN and all(ch in ALPHABET for ch in c) and check_char(c[:-1]) == c[-1]


def generate_code():
    body = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN - 1))
    return body + check_char(body)


def generate_recovery_key():
    return "".join(secrets.choice(ALPHABET) for _ in range(RECOVERY_LEN))


def is_valid_recovery_key(key):
    c = normalize(key)
    return len(c) == RECOVERY_LEN and all(ch in ALPHABET for ch in c)


def pretty(code):
    """XXXX-XXXX-XXXX"""
    c = normalize(code)
    return "-".join(c[i:i + 4] for i in range(0, len(c), 4))


def digest(secret: bytes, value: str) -> str:
    """Empreinte HMAC : la base de données ne contient jamais un code ou une clé en clair."""
    return hmac.new(secret, normalize(value).encode(), hashlib.sha256).hexdigest()
