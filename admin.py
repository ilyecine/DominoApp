"""Outil d'administration : codes Premium, joueurs, statistiques.

Double-clic sur  lancer_admin.bat  (ou :  python admin.py)  pour le menu interactif.
Commandes directes :
  python admin.py gen --count 50 --days 30 --batch "decembre-1" --out codes.csv
  python admin.py info ABCD-EFGH-JKLM
  python admin.py revoke ABCD-EFGH-JKLM
  python admin.py stats
  python admin.py players --search Karim
  python admin.py grant Karim --days 30
  python admin.py credits Karim --count 3       (déblocages de fond de table offerts)

Cet outil lit la même base (domino.db) et la même clé secrète (secret.key) que le serveur ;
il peut tourner pendant que le serveur fonctionne. Lance-le depuis le dossier du serveur.
"""
import argparse
import csv
import sys
import time

import codes
from db import DAY, Database, credits_for_days, load_secret


def fmt(ts):
    return time.strftime("%d/%m/%Y %H:%M", time.localtime(ts)) if ts else "-"


def cmd_gen(db, a, out):
    batch = (a.batch or time.strftime("lot-%Y%m%d-%H%M")).strip()
    lst = db.create_codes(a.count, a.days, batch, a.expires_days)
    out(f"\n{len(lst)} codes de {a.days} jours créés (lot « {batch} »). "
        "ATTENTION : ils ne sont plus lisibles ensuite, copie-les maintenant.\n")
    for c in lst:
        out("  " + c)
    if a.out:
        with open(a.out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(["code", "jours", "lot", "expire_le"])
            exp = fmt(int(time.time()) + a.expires_days * DAY) if a.expires_days else "jamais"
            for c in lst:
                w.writerow([c, a.days, batch, exp])
        out(f"\nFichier enregistré : {a.out} (s'ouvre dans Excel)")
    return 0


def cmd_info(db, a, out):
    if not codes.is_valid_code(a.code):
        out("Ce code est incorrect (faute de frappe : le caractère de contrôle ne correspond pas).")
        return 1
    i = db.code_info(codes.normalize(a.code))
    if i is None:
        out("Code inconnu : il n'a pas été généré par ce serveur.")
        return 1
    out(f"Code {codes.pretty(a.code)}  -  lot « {i['batch']} », {i['days']} jours, créé le {fmt(i['created_at'])}")
    if i["revoked"]:
        out("Statut : RÉVOQUÉ (inutilisable).")
    elif i["redeemed_by"]:
        out(f"Statut : UTILISÉ le {fmt(i['redeemed_at'])} par {i['redeemer_name']} (compte {i['redeemed_by']}).")
    elif i["expires_at"] and i["expires_at"] < time.time():
        out(f"Statut : EXPIRÉ le {fmt(i['expires_at'])}.")
    else:
        exp = f", valable jusqu'au {fmt(i['expires_at'])}" if i["expires_at"] else ""
        out(f"Statut : VALIDE, pas encore utilisé{exp}.")
    return 0


def cmd_revoke(db, a, out):
    if not codes.is_valid_code(a.code) or not db.revoke(codes.normalize(a.code)):
        out("Impossible : code incorrect, inconnu, ou déjà utilisé (un code utilisé ne se révoque pas).")
        return 1
    out(f"Code {codes.pretty(a.code)} révoqué : il ne fonctionnera plus.")
    return 0


def cmd_stats(db, a, out):
    s = db.stats()
    out(f"Joueurs inscrits : {s['players']}   |   Premium actifs : {s['premium_active']}")
    out(f"Codes générés : {s['codes_total']}   |   utilisés : {s['codes_used']}   |   fonds débloqués : {s['unlocks']}")
    for b in s["batches"]:
        out(f"  lot « {b['batch']} » : {b['used']}/{b['total']} utilisés ({b['days']} jours)"
            + (f", {b['revoked']} révoqués" if b["revoked"] else ""))
    return 0


def cmd_players(db, a, out):
    rows = db.search_players(a.search or "")
    now = time.time()
    for r in rows:
        prem = f"Premium jusqu'au {fmt(r['premium_until'])}" if r["premium_until"] > now else "gratuit"
        out(f"  {r['name']:16s} {r['pid']}  vu le {fmt(r['last_seen'])}  {prem}, {r['bg_credits']} déblocage(s)")
    out(f"{len(rows)} joueur(s).")
    return 0


def cmd_grant(db, a, out):
    rows = [r for r in db.search_players(a.player, 200) if r["pid"] == a.player or r["name"] == a.player]
    if not rows:
        out("Aucun joueur trouvé (donne l'identifiant exact ou le pseudo exact).")
        return 1
    if len(rows) > 1:
        out("Plusieurs joueurs portent ce nom, utilise l'identifiant :")
        for r in rows:
            out(f"  {r['name']}  {r['pid']}")
        return 1
    until = db.grant_days(rows[0]["pid"], a.days)
    out(f"{a.days} jours offerts à {rows[0]['name']} : Premium jusqu'au {fmt(until)} "
        f"(+{credits_for_days(a.days)} déblocage(s) de fond).")
    return 0


def cmd_credits(db, a, out):
    rows = [r for r in db.search_players(a.player, 200) if r["pid"] == a.player or r["name"] == a.player]
    if len(rows) != 1:
        out("Donne le pseudo exact ou l'identifiant d'un seul joueur.")
        return 1
    total = db.grant_credits(rows[0]["pid"], a.count)
    out(f"{rows[0]['name']} a maintenant {total} déblocage(s) de fond de table disponible(s).")
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description="Administration du serveur de domino")
    ap.add_argument("--db", default="domino.db")
    ap.add_argument("--secret", default="secret.key")
    sub = ap.add_subparsers(dest="cmd")
    g = sub.add_parser("gen", help="générer des codes Premium")
    g.add_argument("--count", type=int, required=True)
    g.add_argument("--days", type=int, default=30)
    g.add_argument("--batch", default=None, help="nom du lot (ex. facebook-decembre)")
    g.add_argument("--expires-days", type=int, default=365, help="validité d'un code non utilisé (0 = illimitée)")
    g.add_argument("--out", default=None, help="fichier CSV à créer")
    i = sub.add_parser("info", help="voir l'état d'un code")
    i.add_argument("code")
    r = sub.add_parser("revoke", help="annuler un code non utilisé")
    r.add_argument("code")
    sub.add_parser("stats", help="statistiques")
    p = sub.add_parser("players", help="lister les joueurs")
    p.add_argument("--search", default="")
    gr = sub.add_parser("grant", help="offrir des jours de Premium")
    gr.add_argument("player", help="pseudo exact ou identifiant")
    gr.add_argument("--days", type=int, default=30)
    cr = sub.add_parser("credits", help="offrir des déblocages de fond de table")
    cr.add_argument("player", help="pseudo exact ou identifiant")
    cr.add_argument("--count", type=int, default=1)
    return ap


COMMANDS = {"gen": cmd_gen, "info": cmd_info, "revoke": cmd_revoke, "stats": cmd_stats,
            "players": cmd_players, "grant": cmd_grant, "credits": cmd_credits}


def ask(prompt, default=None, cast=str):
    while True:
        raw = input(prompt + (f" [{default}]" if default is not None else "") + " : ").strip()
        if not raw and default is not None:
            return default
        try:
            return cast(raw)
        except ValueError:
            print("  Réponse invalide, réessaie.")


def interactive(db, out=print):
    ap = build_parser()
    while True:
        print("\n=== Administration du domino ===")
        print(" 1) Générer des codes Premium")
        print(" 2) Vérifier un code")
        print(" 3) Révoquer un code")
        print(" 4) Statistiques")
        print(" 5) Lister les joueurs")
        print(" 6) Offrir du Premium à un joueur")
        print(" 7) Offrir des déblocages de fond de table")
        print(" 0) Quitter")
        choice = input("Ton choix : ").strip()
        try:
            if choice == "1":
                n = ask("Combien de codes", 10, int)
                d = ask("Durée en jours", 30, int)
                b = ask("Nom du lot (pour t'y retrouver)", time.strftime("lot-%Y%m%d"))
                f = ask("Fichier CSV à créer (laisse vide pour aucun)", "")
                args = ["gen", "--count", str(n), "--days", str(d), "--batch", b] + (["--out", f] if f else [])
            elif choice == "2":
                args = ["info", ask("Code")]
            elif choice == "3":
                args = ["revoke", ask("Code")]
            elif choice == "4":
                args = ["stats"]
            elif choice == "5":
                args = ["players", "--search", ask("Rechercher (vide = tous)", "")]
            elif choice == "6":
                args = ["grant", ask("Pseudo exact ou identifiant"), "--days", str(ask("Nombre de jours", 30, int))]
            elif choice == "7":
                args = ["credits", ask("Pseudo exact ou identifiant"), "--count", str(ask("Nombre de déblocages", 1, int))]
            elif choice == "0":
                return 0
            else:
                continue
            a = ap.parse_args(args)
            if a.cmd == "gen" and a.expires_days == 0:
                a.expires_days = None
            COMMANDS[a.cmd](db, a, out)
        except (EOFError, KeyboardInterrupt):
            return 0


def main(argv=None, out=print):
    ap = build_parser()
    a = ap.parse_args(argv)
    db = Database(a.db, load_secret(a.secret))
    try:
        if not a.cmd:
            return interactive(db, out)
        if a.cmd == "gen" and a.expires_days == 0:
            a.expires_days = None
        return COMMANDS[a.cmd](db, a, out)
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
