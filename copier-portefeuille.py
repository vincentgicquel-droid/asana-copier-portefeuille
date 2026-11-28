#!/usr/bin/env python3
"""
Copier un portefeuille (portfolio) Asana d'un workspace vers un autre,
par defaut de la sandbox vers la production.

Le script lit le portefeuille source (champs personnalises, membres,
projets), puis reproduit son equivalent dans le workspace cible :

- portefeuille : cree avec le meme nom (ou --nom) et la meme couleur ;
  s'il existe deja dans le workspace cible (meme nom), il est reutilise
  (idempotence, aucune double creation) ;
- champs personnalises : ceux rattaches au portefeuille source sont
  retrouves par nom dans le workspace cible (accents, casse, emojis
  toleres) puis rattaches au portefeuille cible ; crees s'ils manquent
  (texte, nombre, enum et multi-enum avec leurs options) ; les champs de
  type Personnes ne sont pas creables via l'API : ils sont signales a
  creer a la main dans l'UI s'ils sont absents de la cible ;
- membres : emails des membres du portefeuille source resolus dans le
  workspace cible (--sans-membres pour desactiver) ;
- confidentialite : privacy_setting du portefeuille source recopie
  (--sans-confidentialite pour desactiver) ;
- projets (option --rattacher-projets) : projets du workspace cible
  rapproches des projets du portefeuille source par le champ PRJ_CODE
  (defaut) ou par nom (--par-nom), puis ajoutes au portefeuille cible.

Le script ne recopie pas : le contenu des projets (sections, taches,
sous-taches), les objectifs contenus dans le portefeuille, l'ordre des
elements, et ne peut pas transferer la propriete (le compte executant
devient proprietaire du portefeuille cible).

Securite : dry-run par defaut (--apply pour ecrire). L'environnement
cible est prod par defaut ; le bandeau rappelle toujours la source et
la cible a chaque lancement.

Configuration : module asana_config.py + fichier config.env commun.
Le workspace source vient de ASANA_WORKSPACE_SANDBOX (--source-env pour
le choisir), le workspace cible de ASANA_WORKSPACE_PROD (--env). Surcharge
ponctuelle : --source-workspace et --workspace.

Prerequis d'ecriture : le compte executant doit avoir le scope
portfolios:write (un compte limite a portfolios:read passe bien le
dry-run mais echouera en --apply) et les droits sur le workspace cible.

Reseau : le proxy est lu dans HTTPS_PROXY/HTTP_PROXY (variable
d'environnement ou config.env). La verification du certificat TLS est
desactivee pour passer le proxy d'entreprise. --ipv4 force IPv4
(liste blanche IP).

Usage :
    # lister les workspaces visibles par le token (lecture seule)
    python3 copier-portefeuille.py --workspaces

    # lister les portefeuilles du workspace source (lecture seule)
    python3 copier-portefeuille.py --liste

    # simuler la copie d'un portefeuille (lectures API, aucune ecriture)
    python3 copier-portefeuille.py --portfolio <gid|nom>

    # avec rattachement des projets cibles
    python3 copier-portefeuille.py --portfolio <gid|nom> --rattacher-projets

    # executer reellement
    python3 copier-portefeuille.py --portfolio <gid|nom> --rattacher-projets --apply

Options principales :
    --portfolio <gid|nom>    Portefeuille source (GID ou nom ; obligatoire sans --liste)
    --nom <nom>              Nom du portefeuille cible (defaut : nom du source)
    --couleur <valeur>       Couleur cible (defaut : couleur du source)
    --rattacher-projets      Rattacher les projets cibles correspondants
    --par-nom                Rapprochement des projets par nom seul (defaut : PRJ_CODE puis nom)
    --sans-membres           Ne pas copier les membres
    --sans-confidentialite   Ne pas recopier privacy_setting
    --liste                  Lister les portefeuilles du workspace source (lecture seule)
    --workspaces             Lister les workspaces visibles par le token (lecture seule)
    --source-env <env>       Environnement source : sandbox (defaut) ou prod
    --env <env>              Environnement cible : sandbox ou prod (defaut : prod)
    --source-workspace <gid> Surcharge ponctuelle du workspace source
    --workspace <gid>        Surcharge ponctuelle du workspace cible
    --pause <s>              Pause entre deux ecritures (defaut 0.5)
    --json <chemin>          Rapport JSON du run (defaut : runs/copie-portefeuille-<date>.json)
    --apply                  Effectuer les ecritures (defaut : dry-run)
    --ipv4                   Forcer IPv4 pour les appels API (liste blanche IP)
"""

import argparse
import json
import os
import re
import socket
import ssl
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from asana_config import resolve, merged_values, mask

API = "https://app.asana.com/api/1.0"
RUNS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runs")

LIST_FIELDS = "name,privacy_setting,owner.name,permalink_url,created_at,color"
DETAIL_FIELDS = (
    "name,color,privacy_setting,permalink_url,created_at,"
    "owner,owner.name,owner.email,members,members.name,members.email"
)
FIELD_SETTINGS_FIELDS = (
    "is_important,custom_field.name,custom_field.resource_subtype,"
    "custom_field.description,custom_field.format,custom_field.precision,"
    "custom_field.enum_options.name,custom_field.enum_options.enabled,"
    "custom_field.enum_options.color"
)

# Sous-types de champs creables via POST /custom_fields. Le type "people"
# (champ Personnes) ne l'est pas : il passe en creation manuelle.
SUBTYPES_CREABLES = ("text", "enum", "multi_enum", "number")
CODE_FIELD_NORM = "prj code"  # champ PRJ_CODE du kit import (compare normalise)


def normalize(text):
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9%]+", " ", text.lower()).strip()


def pick_token(env, merged, fallback):
    """Token propre a un environnement (ex. ASANA_TOKEN_PROD) sinon token commun."""
    suffix = "ASANA_TOKEN_" + env.upper()
    return os.environ.get(suffix) or merged.get(suffix) or fallback


def force_ipv4():
    original = socket.getaddrinfo

    def ipv4_addresses(host, port, family=0, type=0, proto=0, flags=0):
        return original(host, port, socket.AF_INET, type, proto, flags)

    socket.getaddrinfo = ipv4_addresses


def build_opener():
    proxy_url = (
        os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
        or os.environ.get("HTTP_PROXY")
        or os.environ.get("http_proxy")
    )
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    handlers = []
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    handlers.append(urllib.request.HTTPSHandler(context=context))
    return urllib.request.build_opener(*handlers)


OPENER = None


def api_fetch(path, token, method="GET", body=None):
    global OPENER
    if OPENER is None:
        OPENER = build_opener()
    url = path if path.startswith("http") else API + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    for attempt in range(1, 7):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with OPENER.open(req, timeout=60) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            if exc.code in (429,) or exc.code >= 500:
                retry_after = int(exc.headers.get("Retry-After") or min(2 ** attempt, 30))
                sys.stderr.write(f"  ... HTTP {exc.code}, nouvelle tentative dans {retry_after}s\n")
                time.sleep(retry_after)
                continue
            payload = {}
            try:
                payload = json.loads(exc.read().decode())
            except Exception:
                pass
            msg = "; ".join(e.get("message", "") for e in payload.get("errors", [])) or str(exc)
            raise RuntimeError(f"{method} {path} -> HTTP {exc.code}: {msg}")
        except urllib.error.URLError as exc:
            if attempt < 6:
                sys.stderr.write(f"  ... erreur reseau ({exc.reason}), nouvelle tentative\n")
                time.sleep(min(2 ** attempt, 30))
                continue
            proxy_set = any(
                os.environ.get(name)
                for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
            )
            hint = ""
            if not proxy_set:
                hint = (
                    " ; aucun proxy detecte : demarrer le proxy local puis exporter "
                    "HTTPS_PROXY=http://127.0.0.1:<port> (ou renseigner HTTPS_PROXY dans config.env)"
                )
            raise RuntimeError(f"{method} {path} -> erreur reseau : {exc.reason}{hint}")
    raise RuntimeError(f"{method} {path} -> echecs repetes (429/5xx)")


def get_all(path, token):
    base, _, query = path.partition("?")
    params = dict(urllib.parse.parse_qs(query))
    out = []
    offset = None
    while True:
        p = dict(params)
        if offset is not None:
            p["offset"] = [offset]
        qs = urllib.parse.urlencode(p, doseq=True)
        payload = api_fetch(f"{base}?{qs}", token)
        out.extend(payload.get("data") or [])
        nxt = payload.get("next_page")
        offset = nxt.get("offset") if nxt else None
        if not offset:
            break
    return out


# ---------------------------------------------------------------- lectures


def fetch_portfolios(workspace, token):
    """Portfolios d'un workspace. Un PAT ne voit que les siens : repli owner=me."""
    last_error = None
    for extra in ({}, {"owner": "me"}):
        query = {"limit": 100, "opt_fields": LIST_FIELDS, "workspace": workspace}
        query.update(extra)
        try:
            return get_all("/portfolios?" + urllib.parse.urlencode(query), token)
        except RuntimeError as exc:
            last_error = exc
    raise last_error


def find_portfolio(portfolios, ref):
    ref = (ref or "").strip()
    if not ref:
        return None
    if ref.isdigit():
        for portfolio in portfolios:
            if portfolio["gid"] == ref:
                return portfolio
    wanted = normalize(ref)
    exact = [p for p in portfolios if normalize(p.get("name")) == wanted]
    if exact:
        return exact[0]
    return None


def fetch_portfolio_detail(gid, token):
    return api_fetch(f"/portfolios/{gid}?opt_fields={DETAIL_FIELDS}", token)["data"]


def resolve_members(members, token):
    """Membres avec nom + email (tolere les reponses compactes en GID)."""
    out = []
    for member in members or []:
        if isinstance(member, dict) and member.get("email"):
            out.append({"gid": member.get("gid"), "name": member.get("name"), "email": member["email"]})
            continue
        gid = member.get("gid") if isinstance(member, dict) else member
        try:
            user = api_fetch(f"/users/{gid}?opt_fields=name,email", token)["data"]
            out.append({"gid": user.get("gid"), "name": user.get("name"), "email": user.get("email")})
        except RuntimeError as exc:
            out.append({"gid": gid, "name": None, "email": None, "erreur": str(exc)})
        time.sleep(0.12)
    return out


def fetch_field_settings(gid, token):
    return get_all(
        f"/portfolios/{gid}/custom_field_settings?limit=100&opt_fields={FIELD_SETTINGS_FIELDS}",
        token,
    )


def fetch_items(gid, token):
    items = get_all(
        f"/portfolios/{gid}/items?" + urllib.parse.urlencode(
            {"limit": 100, "opt_fields": "name,resource_type"}
        ),
        token,
    )
    projects = [i for i in items if i.get("resource_type") == "project"]
    goals = [i for i in items if i.get("resource_type") == "goal"]
    return projects, goals


def fetch_workspace_fields(workspace, token):
    rows = get_all(
        f"/workspaces/{workspace}/custom_fields?"
        + urllib.parse.urlencode({"limit": 100, "opt_fields": "name,resource_subtype"}),
        token,
    )
    index = {}
    for row in rows:
        name = row.get("name")
        if not name:
            continue
        index.setdefault(normalize(name), []).append(row)
    return index


def pick_target_field(index, key, subtype):
    """Champ cible par nom : même type prioritaire (homonymes fréquents), sinon premier."""
    candidates = index.get(key) or []
    for candidate in candidates:
        if candidate.get("resource_subtype") == subtype:
            return candidate
    return candidates[0] if candidates else None


def fetch_workspace_users(workspace, token):
    rows = get_all(
        f"/workspaces/{workspace}/users?"
        + urllib.parse.urlencode({"limit": 100, "opt_fields": "name,email"}),
        token,
    )
    by_email = {}
    for row in rows:
        email = (row.get("email") or "").strip().lower()
        if email:
            by_email[email] = row
    return by_email, len(rows)


def fetch_workspace_projects(workspace, token):
    return get_all(
        f"/projects?workspace={workspace}&"
        + urllib.parse.urlencode(
            {"limit": 100, "opt_fields": "name,permalink_url,custom_fields"}
        ),
        token,
    )


def fetch_project_detail(gid, token):
    return api_fetch(
        f"/projects/{gid}?opt_fields=name,permalink_url,custom_fields", token
    )["data"]


def project_field_value(project, normalized_name):
    """Valeur d'un champ personnalise d'un projet (champ retrouve par nom)."""
    for cf in project.get("custom_fields") or []:
        if normalize(cf.get("name")) == normalized_name:
            for key in ("display_value", "text_value", "number_value"):
                value = cf.get(key)
                if value not in (None, ""):
                    return str(value)
    return None


# ------------------------------------------------------------------- plan


def plan_fields(source_settings, target_index, target_attached_gids):
    """Plan par champ : existant a rattacher, a creer, ou creation manuelle."""
    plan = []
    for setting in source_settings:
        field = setting.get("custom_field") or {}
        name = field.get("name") or "?"
        subtype = field.get("resource_subtype") or field.get("type") or "?"
        key = normalize(name)
        existing = pick_target_field(target_index, key, subtype)
        entry = {
            "nom": name,
            "type": subtype,
            "gid_source": field.get("gid"),
            "is_important": bool(setting.get("is_important")),
        }
        if existing:
            gid = existing["gid"]
            entry.update(
                {
                    "statut": "existant",
                    "gid_cible": gid,
                    "action": "attacher" if gid not in target_attached_gids else "deja_attache",
                }
            )
            if existing.get("resource_subtype") != subtype:
                entry["note"] = (
                    f"cible : type {existing.get('resource_subtype')} (source : {subtype})"
                )
        elif subtype in SUBTYPES_CREABLES:
            entry.update(
                {
                    "statut": "absent",
                    "action": "creer",
                    "description": field.get("description") or "",
                    "format": field.get("format"),
                    "precision": field.get("precision"),
                    "options": [
                        {
                            "name": option.get("name"),
                            "enabled": option.get("enabled"),
                            "color": option.get("color"),
                        }
                        for option in field.get("enum_options") or []
                        if option.get("name")
                    ],
                }
            )
        else:
            entry.update(
                {
                    "statut": "absent",
                    "action": "creation_manuelle",
                    "note": "type non creable via l'API : a creer a la main dans l'UI",
                }
            )
        plan.append(entry)
    return plan


def plan_members(source_members, target_users, me_gid):
    """Plan membres : emails resolus dans le workspace cible."""
    to_add, unresolved, skipped = [], [], []
    for member in source_members:
        email = (member.get("email") or "").strip().lower()
        name = member.get("name") or "?"
        if not email:
            skipped.append({"nom": name, "raison": "email indisponible"})
            continue
        if member.get("gid") == me_gid:
            skipped.append(
                {"nom": name, "email": email, "raison": "compte executant (propriétaire du portefeuille cible)"}
            )
            continue
        user = target_users.get(email)
        if user:
            to_add.append({"nom": user.get("name"), "email": email, "gid_cible": user["gid"]})
        else:
            unresolved.append({"nom": name, "email": email})
    return to_add, unresolved, skipped


def plan_projects(source_projects, target_projects, par_nom, target_item_gids):
    """Plan projets : rapprochement par PRJ_CODE (defaut) puis par nom."""
    by_code, by_name = {}, {}
    dup_codes, dup_names = set(), set()
    for project in target_projects:
        name = normalize(project.get("name"))
        if name:
            if name in by_name:
                dup_names.add(name)
            else:
                by_name[name] = project
        code = normalize(project_field_value(project, CODE_FIELD_NORM))
        if code:
            if code in by_code:
                dup_codes.add(code)
            else:
                by_code[code] = project

    plan = []
    for source in source_projects:
        gid = source["gid"]
        name = source.get("name") or "?"
        entry = {"nom_source": name, "gid_source": gid}
        match = None
        critere = None
        if not par_nom:
            code_raw = project_field_value(source, CODE_FIELD_NORM)
            code = normalize(code_raw)
            if code:
                if code in dup_codes:
                    entry["note"] = f"code PRJ_CODE {code_raw} ambigu dans la cible"
                elif code in by_code:
                    match, critere = by_code[code], f"PRJ_CODE {code_raw}"
        if match is None:
            key = normalize(name)
            if key in dup_names:
                entry.setdefault("note", "nom ambigu dans la cible")
            elif key in by_name:
                match, critere = by_name[key], "nom"
        if match is None:
            entry.update(
                {
                    "statut": "sans_rapprochement",
                    "action": "aucune",
                    "note": entry.get(
                        "note", "aucun projet cible trouve (ni PRJ_CODE ni nom)"
                    ),
                }
            )
        else:
            deja = match["gid"] in target_item_gids
            entry.update(
                {
                    "statut": "rapproche",
                    "critere": critere,
                    "gid_cible": match["gid"],
                    "nom_cible": match.get("name"),
                    "action": "deja_dans_le_portefeuille" if deja else "ajouter",
                }
            )
        plan.append(entry)
    return plan


# ------------------------------------------------------------------ apply


def apply_copy(plan, args, token_cible, cible_ws):
    """Execute le plan. Renvoie le dictionnaire d'execution pour le rapport.

    Toutes les ecritures visent le workspace cible : le token passe ici
    est celui de l'environnement cible.
    """
    token = token_cible
    pause = args.pause
    result = {
        "portefeuille_cree": False,
        "portefeuille_cible_gid": None,
        "privacy_appliquee": False,
        "champs_crees": [],
        "champs_rattaches": [],
        "membres_ajoutes": [],
        "projets_ajoutes": [],
        "erreurs": [],
    }
    mode_note = " (simule)" if not args.apply else ""

    # 1. Portefeuille cible
    target = plan["portefeuille"]["existant"]
    if target is None:
        body = {"data": {"name": plan["portefeuille"]["nom"], "workspace": cible_ws}}
        color = plan["portefeuille"]["couleur"]
        if color:
            body["data"]["color"] = color
        if args.apply:
            try:
                target = api_fetch("/portfolios", token, method="POST", body=body)["data"]
                time.sleep(pause)
                result["portefeuille_cree"] = True
                result["portefeuille_cible_gid"] = target["gid"]
            except RuntimeError as exc:
                if "color" in body["data"] and ("color" in str(exc).lower() or "400" in str(exc)):
                    del body["data"]["color"]
                    target = api_fetch("/portfolios", token, method="POST", body=body)["data"]
                    time.sleep(pause)
                    result["portefeuille_cree"] = True
                    result["portefeuille_cible_gid"] = target["gid"]
                else:
                    raise
            print(f"Portefeuille cible cree : {target.get('name')} ({target['gid']}){mode_note}")
        else:
            print(
                f"Créerait le portefeuille cible : \"{plan['portefeuille']['nom']}\""
                f" dans le workspace {cible_ws}"
            )
            return result
    else:
        result["portefeuille_cible_gid"] = target["gid"]
        print(f"Portefeuille cible existant réutilisé : {target.get('name')} ({target['gid']}){mode_note}")

    target_gid = target["gid"]

    # 2. Confidentialite
    privacy = plan["portefeuille"]["privacy"]
    if privacy and not args.sans_confidentialite:
        if args.apply:
            try:
                api_fetch(
                    f"/portfolios/{target_gid}",
                    token,
                    method="PUT",
                    body={"data": {"privacy_setting": privacy}},
                )
                time.sleep(pause)
                result["privacy_appliquee"] = True
                print(f"Confidentialité recopiée : {privacy}{mode_note}")
            except RuntimeError as exc:
                result["erreurs"].append({"etape": "privacy", "erreur": str(exc)})
                print(f"! échec confidentialité : {exc}")
        else:
            print(f"Recopierait la confidentialité : {privacy}{mode_note}")

    # 3. Champs personnalises : creation puis rattachement
    for entry in plan["champs"]:
        action = entry["action"]
        label = f"champ \"{entry['nom']}\" ({entry['type']})"
        if action == "deja_attache":
            continue
        if action == "creer":
            body = {"data": {"workspace": cible_ws, "name": entry["nom"], "resource_subtype": entry["type"]}}
            if entry.get("description"):
                body["data"]["description"] = entry["description"]
            if entry["type"] == "number":
                body["data"]["format"] = entry.get("format") or "custom"
                if entry.get("precision") is not None:
                    body["data"]["precision"] = entry["precision"]
            if entry["type"] in ("enum", "multi_enum"):
                body["data"]["enum_options"] = entry.get("options") or []
            if args.apply:
                try:
                    created = api_fetch("/custom_fields", token, method="POST", body=body)["data"]
                    time.sleep(pause)
                    entry["gid_cible"] = created["gid"]
                    entry["action"] = "attacher"
                    result["champs_crees"].append({"nom": entry["nom"], "gid_cible": created["gid"]})
                    print(f"Champ créé : {label} -> {created['gid']}{mode_note}")
                except RuntimeError as exc:
                    result["erreurs"].append({"etape": "creation_champ", "champ": entry["nom"], "erreur": str(exc)})
                    print(f"! échec création {label} : {exc}")
                    continue
            else:
                print(f"Créerait le champ : {label}{mode_note}")
        if action == "attacher":
            if args.apply:
                try:
                    api_fetch(
                        f"/portfolios/{target_gid}/addCustomFieldSetting",
                        token,
                        method="POST",
                        body={"data": {"custom_field": entry["gid_cible"], "is_important": entry["is_important"]}},
                    )
                    time.sleep(pause)
                    result["champs_rattaches"].append({"nom": entry["nom"], "gid_cible": entry["gid_cible"]})
                    print(f"Champ rattaché au portefeuille cible : {label}{mode_note}")
                except RuntimeError as exc:
                    result["erreurs"].append({"etape": "rattachement_champ", "champ": entry["nom"], "erreur": str(exc)})
                    print(f"! échec rattachement {label} : {exc}")
            else:
                print(f"Rattacherait le champ au portefeuille cible : {label}{mode_note}")
        elif action == "creation_manuelle" and entry.get("statut") == "absent":
            print(f"À créer à la main dans l'UI : {label} (type non géré par l'API)")

    # 4. Membres
    if plan["membres"]["a_ajouter"]:
        gids = [m["gid_cible"] for m in plan["membres"]["a_ajouter"]]
        if args.apply:
            try:
                api_fetch(
                    f"/portfolios/{target_gid}/addMembers",
                    token,
                    method="POST",
                    body={"data": {"members": gids}},
                )
                time.sleep(pause)
                result["membres_ajoutes"] = plan["membres"]["a_ajouter"]
                print(f"Membres ajoutés : {len(gids)}{mode_note}")
            except RuntimeError as exc:
                if "404" in str(exc):
                    try:
                        current = fetch_portfolio_detail(target_gid, token)
                        existing = [m.get("gid") for m in current.get("members") or [] if isinstance(m, dict)]
                        api_fetch(
                            f"/portfolios/{target_gid}",
                            token,
                            method="PUT",
                            body={"data": {"members": existing + gids}},
                        )
                        time.sleep(pause)
                        result["membres_ajoutes"] = plan["membres"]["a_ajouter"]
                        print(f"Membres ajoutés (via PUT) : {len(gids)}{mode_note}")
                    except RuntimeError as exc2:
                        result["erreurs"].append({"etape": "membres", "erreur": str(exc2)})
                        print(f"! échec membres : {exc2}")
                else:
                    result["erreurs"].append({"etape": "membres", "erreur": str(exc)})
                    print(f"! échec membres : {exc}")
        else:
            for member in plan["membres"]["a_ajouter"]:
                print(f"Ajouterait le membre : {member['nom']} <{member['email']}>{mode_note}")

    # 5. Projets
    for entry in plan["projets"]:
        if entry.get("action") != "ajouter":
            continue
        if args.apply:
            try:
                api_fetch(
                    f"/portfolios/{target_gid}/addItem",
                    token,
                    method="POST",
                    body={"data": {"item": entry["gid_cible"]}},
                )
                time.sleep(pause)
                result["projets_ajoutes"].append(
                    {"nom_cible": entry.get("nom_cible"), "gid_cible": entry["gid_cible"]}
                )
                print(f"Projet ajouté au portefeuille : {entry.get('nom_cible')}{mode_note}")
            except RuntimeError as exc:
                result["erreurs"].append({"etape": "ajout_projet", "projet": entry.get("nom_cible"), "erreur": str(exc)})
                print(f"! échec ajout projet {entry.get('nom_cible')} : {exc}")
        else:
            print(f"Ajouterait le projet au portefeuille : {entry.get('nom_cible')}{mode_note}")

    return result


# ------------------------------------------------------------------- main


def main():
    timestamp = datetime.now().strftime("%Y-%m-%d-%H%M")

    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--portfolio", default=None, help="Portefeuille source (GID ou nom)")
    parser.add_argument("--nom", default=None, help="Nom du portefeuille cible (defaut : nom du source)")
    parser.add_argument("--couleur", default=None, help="Couleur cible (defaut : couleur du source)")
    parser.add_argument("--rattacher-projets", action="store_true")
    parser.add_argument("--par-nom", action="store_true")
    parser.add_argument("--sans-membres", action="store_true")
    parser.add_argument("--sans-confidentialite", action="store_true")
    parser.add_argument("--liste", action="store_true")
    parser.add_argument("--workspaces", action="store_true")
    parser.add_argument("--source-env", choices=("sandbox", "prod"), default="sandbox")
    parser.add_argument("--env", choices=("sandbox", "prod"), default="prod")
    parser.add_argument("--source-workspace", default=None)
    parser.add_argument("--workspace", default=None)
    parser.add_argument("--pause", type=float, default=0.5)
    parser.add_argument("--json", default=None)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--ipv4", action="store_true")
    args = parser.parse_args()

    if args.ipv4:
        force_ipv4()

    # Configuration : deux environnements, un token par environnement si besoin
    # (ASANA_TOKEN_<ENV> prioritaire, sinon ASANA_TOKEN commun aux deux).
    merged = merged_values(os.path.dirname(os.path.abspath(__file__)))
    source_cfg = resolve(env=args.source_env)
    cible_cfg = resolve(env=args.env)
    token_source = pick_token(args.source_env, merged, source_cfg["token"] or cible_cfg["token"])
    token_cible = pick_token(args.env, merged, cible_cfg["token"] or token_source)
    token = token_source  # toutes les lectures source utilisent le token source
    if not token_source:
        sys.stderr.write(
            "Erreur fatale : token manquant.\n"
            "Renseigner ASANA_TOKEN dans config.env (a cote du script, dans un dossier\n"
            "parent, ou ~/.asana/config.env), ou exporter ASANA_TOKEN=xxx.\n"
        )
        sys.exit(1)
    source_ws = args.source_workspace or source_cfg["workspace_gid"]
    cible_ws = args.workspace or cible_cfg["workspace_gid"]
    if not source_ws:
        sys.stderr.write(
            f"Erreur fatale : GID du workspace source ({args.source_env}) manquant.\n"
            f"Renseigner ASANA_WORKSPACE_{args.source_env.upper()} dans config.env,\n"
            "ou passer --source-workspace <gid>.\n"
        )
        sys.exit(1)
    if not cible_ws and not args.liste and not args.workspaces:
        sys.stderr.write(
            f"Erreur fatale : GID du workspace cible ({args.env}) manquant.\n"
            f"Renseigner ASANA_WORKSPACE_{args.env.upper()} dans config.env,\n"
            "ou passer --workspace <gid>.\n"
        )
        sys.exit(1)

    me = api_fetch("/users/me?opt_fields=name,email", token_source)["data"]
    me_cible = None
    tokens_distincts = token_cible != token_source
    if tokens_distincts:
        try:
            me_cible = api_fetch("/users/me?opt_fields=name,email", token_cible)["data"]
        except RuntimeError as exc:
            print(f"! Compte cible illisible avec le token cible : {exc}")
    mode = "APPLY (modifications reelles)" if args.apply else "DRY-RUN (lecture seule)"
    print(f"Compte exécutant (source) : {me.get('name')} ({me.get('gid')})")
    if tokens_distincts:
        if me_cible:
            print(f"Compte exécutant (cible) : {me_cible.get('name')} ({me_cible.get('gid')})")
        else:
            print("Compte exécutant (cible) : indéterminé (voir erreur ci-dessus)")
    print(
        f"Source : {args.source_env.upper()} (workspace {source_ws})"
        f" -> Cible : {args.env.upper()} (workspace {cible_ws})"
    )
    print(f"Mode : {mode}")
    print()

    os.makedirs(RUNS_DIR, exist_ok=True)
    json_path = args.json or os.path.join(RUNS_DIR, f"copie-portefeuille-{timestamp}.json")
    report = {
        "generated_at": datetime.now().isoformat(),
        "apply": args.apply,
        "source_env": args.source_env,
        "cible_env": args.env,
        "source_workspace": source_ws,
        "cible_workspace": cible_ws,
        "compte": {"nom": me.get("name"), "gid": me.get("gid")},
        "compte_cible": {"nom": me_cible.get("name"), "gid": me_cible.get("gid")} if me_cible else None,
        "tokens": {"source": mask(token_source), "cible": mask(token_cible)},
    }

    # --- Mode liste
    if args.workspaces:
        pairs = [("source " + args.source_env, token_source)]
        if tokens_distincts:
            pairs.append(("cible " + args.env, token_cible))
        report["workspaces"] = {}
        for label, tok in pairs:
            rows = get_all(
                "/workspaces?" + urllib.parse.urlencode(
                    {"limit": 100, "opt_fields": "name,gid,is_organization"}
                ),
                tok,
            )
            print(f"Workspaces visibles par le token {label} : {len(rows)}\n")
            for ws in rows:
                suffixe = " [organisation]" if ws.get("is_organization") else ""
                print(f"- {ws.get('name') or '?'} ({ws['gid']}){suffixe}")
            report["workspaces"][label] = [
                {"gid": ws["gid"], "nom": ws.get("name"), "organisation": bool(ws.get("is_organization"))}
                for ws in rows
            ]
            print()
        print(
            "Renseigner les GID dans config.env : ASANA_WORKSPACE_SANDBOX (source)\n"
            "et ASANA_WORKSPACE_PROD (cible) ; si la cible exige un token distinct :\n"
            "ASANA_TOKEN_<ENV>. Lecture seule, rien modifié."
        )
        with open(json_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
        print(f"\nRapport écrit : {json_path}")
        return

    if args.liste:
        portfolios = fetch_portfolios(source_ws, token)
        print(f"Portfolios du workspace source : {len(portfolios)}\n")
        for portfolio in sorted(portfolios, key=lambda p: (p.get("name") or "").lower()):
            owner = (portfolio.get("owner") or {}).get("name") if isinstance(portfolio.get("owner"), dict) else None
            print(
                f"- {portfolio.get('name') or '?'} ({portfolio['gid']})"
                f" | confidentialité : {portfolio.get('privacy_setting') or '?'}"
                f" | proprio : {owner or '?'}"
            )
        print(f"\nTotal : {len(portfolios)} portfolio(s). Lecture seule, rien modifié.")
        report["portfolios_source"] = [
            {"gid": p["gid"], "nom": p.get("name"), "privacy": p.get("privacy_setting")} for p in portfolios
        ]
        with open(json_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
        print(f"Rapport écrit : {json_path}")
        return

    # --- Portefeuille source
    if not args.portfolio:
        sys.stderr.write(
            "Erreur fatale : donner le portefeuille source via --portfolio <gid|nom>\n"
            "(ou utiliser --liste pour lister les portefeuilles du workspace source).\n"
        )
        sys.exit(1)

    portfolios_source = fetch_portfolios(source_ws, token)
    source = find_portfolio(portfolios_source, args.portfolio)
    if source is None:
        sys.stderr.write(
            f"Erreur fatale : portefeuille source \"{args.portfolio}\" introuvable dans le\n"
            f"workspace {args.source_env} ({source_ws}). Utiliser --liste pour voir les\n"
            "portefeuilles accessibles au compte exécutant.\n"
        )
        sys.exit(1)
    source_gid = source["gid"]
    print(f"Portefeuille source : {source.get('name')} ({source_gid})")
    time.sleep(0.12)

    source_detail = fetch_portfolio_detail(source_gid, token)
    source_members = resolve_members(source_detail.get("members"), token)
    time.sleep(0.12)
    source_settings = fetch_field_settings(source_gid, token)
    time.sleep(0.12)
    source_projects, source_goals = fetch_items(source_gid, token)
    time.sleep(0.12)
    print(
        f"Contenu source : {len(source_settings)} champ(s), {len(source_members)} membre(s),"
        f" {len(source_projects)} projet(s), {len(source_goals)} objectif(s)\n"
    )

    # --- Lecture du workspace cible
    target_index, target_dupes = {}, []
    target_users, target_users_count = {}, 0
    target_projects = []
    target_portfolios = []
    target_readable = True
    try:
        target_portfolios = fetch_portfolios(cible_ws, token_cible)
        time.sleep(0.12)
        target_index = fetch_workspace_fields(cible_ws, token_cible)
        time.sleep(0.12)
        if not args.sans_membres:
            target_users, target_users_count = fetch_workspace_users(cible_ws, token_cible)
            time.sleep(0.12)
        if args.rattacher_projets:
            target_projects = fetch_workspace_projects(cible_ws, token_cible)
            time.sleep(0.12)
    except RuntimeError as exc:
        target_readable = False
        print(
            f"! Workspace cible illisible ({exc}).\n"
            "  Causes possibles : liste blanche IP (lancer depuis le poste autorisé),\n"
            "  token cible ne voyant pas ce workspace (ASANA_TOKEN_<ENV> à renseigner),\n"
            "  scope portfolios:read absente, proxy non démarré.\n"
        )
        if args.apply:
            sys.stderr.write(
                "Erreur fatale : sans lecture du workspace cible, l'exécution réelle est\n"
                "impossible (idempotence non garantie). Corriger l'accès puis relancer.\n"
            )
            sys.exit(1)
        print("  DRY-RUN dégradé : tout est planifié comme création, aucune détection d'existant.\n")

    # --- Plan portefeuille
    target_nom = args.nom or source_detail.get("name") or source.get("name")
    target_couleur = args.couleur or source_detail.get("color")
    target_privacy = None if args.sans_confidentialite else source_detail.get("privacy_setting")
    existing_target = None
    if target_readable:
        existing_target = find_portfolio(target_portfolios, target_nom)
    plan = {
        "portefeuille": {
            "nom": target_nom,
            "couleur": target_couleur,
            "privacy": target_privacy,
            "existant": existing_target,
        }
    }
    if existing_target:
        print(f"Portefeuille cible trouvé (réutilisé, aucune double création) : {existing_target.get('name')} ({existing_target['gid']})")
        target_gid = existing_target["gid"]
        target_detail = fetch_portfolio_detail(target_gid, token_cible)
        time.sleep(0.12)
        target_settings = fetch_field_settings(target_gid, token_cible)
        time.sleep(0.12)
        attached_gids = {
            (s.get("custom_field") or {}).get("gid")
            for s in target_settings
            if isinstance(s.get("custom_field"), dict)
        }
    else:
        target_gid = None
        attached_gids = set()
    if target_readable:
        homonymes = sum(1 for rows in target_index.values() if len(rows) > 1)
        if homonymes:
            print(f"Note : {homonymes} nom(s) de champ en doublon dans le workspace cible (même type priorisé, sinon premier conservé).")
    print()

    # --- Plan champs
    plan["champs"] = plan_fields(source_settings, target_index, attached_gids)

    # --- Plan membres
    if args.sans_membres:
        plan["membres"] = {"a_ajouter": [], "non_resolus": [], "ignores": [], "desactive": True}
    else:
        a_ajouter, non_resolus, ignores = plan_members(
            source_members,
            target_users if target_readable else {},
            me_cible["gid"] if me_cible else me.get("gid"),
        )
        plan["membres"] = {
            "a_ajouter": a_ajouter,
            "non_resolus": non_resolus,
            "ignores": ignores,
            "desactive": False,
        }

    # --- Plan projets
    if not args.rattacher_projets:
        plan["projets"] = []
        plan["projets_desactives"] = True
    else:
        target_item_gids = set()
        if target_gid and target_readable:
            items, _ = fetch_items(target_gid, token_cible)
            target_item_gids = {i["gid"] for i in items}
            time.sleep(0.12)
        detailed_sources = []
        for project in source_projects:
            try:
                detailed_sources.append(fetch_project_detail(project["gid"], token))
            except RuntimeError as exc:
                detailed_sources.append({"gid": project["gid"], "name": project.get("name"), "erreur": str(exc)})
            time.sleep(0.12)
        plan["projets"] = plan_projects(
            detailed_sources,
            target_projects if target_readable else [],
            args.par_nom,
            target_item_gids,
        )
        plan["projets_desactives"] = False

    # --- Affichage du plan
    print("== Plan de copie ==")
    print(
        f"Portefeuille : "
        + (
            f"réutiliser {existing_target.get('name')} ({existing_target['gid']})"
            if existing_target
            else f"créer \"{target_nom}\""
        )
    )
    for entry in plan["champs"]:
        action = {
            "attacher": "rattacher (existe déjà)",
            "deja_attache": "déjà rattaché",
            "creer": "créer puis rattacher",
            "creation_manuelle": "À CRÉER À LA MAIN (type non géré par l'API)",
        }[entry["action"]]
        print(f"  champ : {entry['nom']} ({entry['type']}) -> {action}")
    if not plan["membres"]["desactive"]:
        print(f"  membres : {len(plan['membres']['a_ajouter'])} à ajouter,"
              f" {len(plan['membres']['non_resolus'])} email(s) non résolu(s),"
              f" {len(plan['membres']['ignores'])} ignoré(s)")
        for member in plan["membres"]["non_resolus"]:
            print(f"    non résolu : {member['nom']} <{member['email']}>")
    if not plan["projets_desactives"]:
        rattaches = [p for p in plan["projets"] if p.get("statut") == "rapproche"]
        sans = [p for p in plan["projets"] if p.get("statut") == "sans_rapprochement"]
        print(f"  projets : {len(rattaches)} rapproché(s), {len(sans)} sans rapprochement")
        for entry in plan["projets"]:
            if entry.get("statut") == "rapproche":
                print(
                    f"    {entry['nom_source']} -> {entry['nom_cible']}"
                    f" [{entry['critere']}, {entry['action']}]"
                )
            else:
                print(f"    {entry['nom_source']} -> sans rapprochement ({entry.get('note')})")
    if source_goals:
        noms = "; ".join(g.get("name") or "?" for g in source_goals)
        print(f"  objectifs contenus (non recopiés) : {len(source_goals)} -> {noms}")
    print()

    # --- Execution
    execution = {}
    if args.apply:
        try:
            execution = apply_copy(plan, args, token_cible, cible_ws)
        except RuntimeError as exc:
            hint = ""
            if "403" in str(exc):
                hint = (
                    " ; vérifier le scope portfolios:write du compte exécutant"
                    " et ses droits sur le workspace cible"
                )
            sys.stderr.write(f"\nErreur fatale pendant l'exécution : {exc}{hint}\n")
            report["erreur_fatale"] = str(exc)
            execution = {"erreurs": [{"etape": "fatal", "erreur": str(exc)}]}
    else:
        print("DRY-RUN terminé : aucune écriture effectuée.")
        print(
            "Commande d'exécution : python3 copier-portefeuille.py"
            f" --portfolio {args.portfolio}"
            + (" --rattacher-projets" if args.rattacher_projets else "")
            + " --apply"
        )

    # --- Rapport
    report.update(
        {
            "portefeuille_source": {
                "gid": source_gid,
                "nom": source_detail.get("name"),
                "privacy": source_detail.get("privacy_setting"),
                "couleur": source_detail.get("color"),
                "owner": (source_detail.get("owner") or {}).get("name")
                if isinstance(source_detail.get("owner"), dict)
                else None,
                "url": source_detail.get("permalink_url"),
            },
            "plan": {
                "portefeuille": {
                    "nom": target_nom,
                    "couleur": target_couleur,
                    "privacy": target_privacy,
                    "existant_gid": existing_target["gid"] if existing_target else None,
                },
                "champs": plan["champs"],
                "membres": plan["membres"],
                "projets": plan["projets"],
                "cible_lisible": target_readable,
            },
            "execution": execution,
        }
    )
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    print(f"\nRapport écrit : {json_path}")
    if execution.get("erreurs"):
        print(f"Erreurs : {len(execution['erreurs'])} (voir le rapport).")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (RuntimeError, OSError) as exc:
        sys.stderr.write(f"\nErreur fatale : {exc}\n")
        sys.exit(1)
