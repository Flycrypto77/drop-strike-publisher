#!/usr/bin/env python3
"""drop-strike-publisher : publie au maximum 1 vidéo verticale par jour et par plateforme.

Commandes :
    python publish.py                 lance la publication du jour (SIMULATION par défaut)
    python publish.py auth-youtube    à faire une fois sur ton PC : obtient le jeton YouTube

Règles de sécurité :
  - DRY_RUN vaut « true » par défaut. Seule la valeur exacte « false » publie pour de vrai.
  - Une vidéo n'est notée « published » qu'après confirmation de la plateforme.
  - Si on ne sait pas si l'envoi a abouti (coupure réseau au dernier moment), elle est notée
    « needs_check » : ni publiée, ni renvoyée, pour éviter un doublon. À vérifier à la main.
  - Aucun secret dans le code : tout vient des variables d'environnement (GitHub Secrets).
"""
from __future__ import annotations

import json
import os
import re
import struct
import sys
import tempfile
import time
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

import requests

QUEUE_PATH = Path(os.environ.get("QUEUE_PATH") or Path(__file__).with_name("queue.json"))
TZ = ZoneInfo("Europe/Paris")
META_VERSION = os.environ.get("META_API_VERSION") or "v26.0"
IG_API = f"https://graph.instagram.com/{META_VERSION}"
IG_REFRESH = "https://graph.instagram.com/refresh_access_token"
FB_API = f"https://graph.facebook.com/{META_VERSION}"
YT_TOKEN = "https://oauth2.googleapis.com/token"
YT_UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
YT_API = "https://www.googleapis.com/youtube/v3/videos"
YT_SCOPES = ("https://www.googleapis.com/auth/youtube.upload "
             "https://www.googleapis.com/auth/youtube.readonly")

MAX_ATTEMPTS = 3                 # après 3 échecs dus à la vidéo elle-même, on la met de côté
MAX_TRIES_PER_RUN = 3            # vidéos essayées au plus par passage si des liens sont morts
MAX_BYTES = 300 * 1024 * 1024
MIN_SECONDS, MAX_SECONDS = 3, 90
TIMEOUT = (15, 120)
POLL_SECONDS, POLL_TRIES = 60, 10

SECRETS = {
    "instagram": ["IG_ACCESS_TOKEN"],
    "facebook": ["FB_PAGE_ID", "FB_PAGE_TOKEN"],
    "youtube": ["YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN"],
}
# États qui terminent le travail sur une plateforme : on ne renvoie jamais la vidéo.
DONE = {"published", "needs_check", "uploaded_private"}


# --------------------------------------------------------------------------- erreurs
class PublishError(Exception):
    """Échec certain : rien n'a été publié."""
    kind = "error"


class ContentError(PublishError):
    """La vidéo ou son lien pose problème : on passe à la suivante."""
    kind = "video"


class AuthError(PublishError):
    """Jeton absent, expiré ou sans la bonne permission."""
    kind = "jeton"


class QuotaError(PublishError):
    """Limite de la plateforme atteinte."""
    kind = "quota"


class TransientError(PublishError):
    """Panne passagère : on réessaiera au prochain passage."""
    kind = "panne"


class UncertainError(Exception):
    """L'envoi final est parti, mais on ignore s'il a abouti."""


# --------------------------------------------------------------------------- outils
def redact(text) -> str:
    """Masque les secrets et les signatures de liens avant tout affichage ou enregistrement."""
    text = str(text)
    for names in SECRETS.values():
        for name in names:
            value = os.environ.get(name, "").strip()
            if len(value) >= 6 and name != "FB_PAGE_ID":
                text = text.replace(value, "***")
    text = re.sub(r"(https?://[^\s?\"']+)\?[^\s\"']+", r"\1?***", text)
    text = re.sub(r"((?:access_token|refresh_token|client_secret)=)[^&\s\"']+", r"\1***", text)
    return text[:500]


def log(message: str, level: str = "") -> None:
    message = redact(message).replace("\n", " ")
    if level and os.environ.get("GITHUB_ACTIONS"):
        print(f"::{level}::{message}", flush=True)
    else:
        print(f"{'[' + level.upper() + '] ' if level else ''}{message}", flush=True)


def is_dry_run() -> bool:
    # Même comparaison que dans publish_daily.yml : on ne publie jamais sans enregistrer ensuite.
    return os.environ.get("DRY_RUN", "true").lower() != "false"


def now() -> datetime:
    return datetime.now(TZ).replace(microsecond=0)


def secret(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise AuthError(f"secret manquant : {name}")
    return value


def http(method: str, url: str, **kw) -> requests.Response:
    """Requête dont l'échec réseau veut dire « rien n'a été publié »."""
    kw.setdefault("timeout", TIMEOUT)
    try:
        return requests.request(method, url, **kw)
    except requests.RequestException as e:
        raise TransientError(f"réseau : {type(e).__name__}") from None


def body(r: requests.Response) -> dict:
    try:
        data = r.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


# --------------------------------------------------------------------------- file d'attente
def load_queue() -> dict:
    try:
        queue = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SystemExit(f"Fichier introuvable : {QUEUE_PATH}")
    except json.JSONDecodeError as e:
        raise SystemExit(f"queue.json est mal écrit, ligne {e.lineno} : {e.msg}")
    problems = validate(queue)
    if problems:
        for p in problems:
            log(p, "error")
        raise SystemExit("queue.json contient des erreurs : rien n'a été publié.")
    return queue


def validate(queue) -> list[str]:
    if not isinstance(queue, dict) or not isinstance(queue.get("videos"), list):
        return ["queue.json doit contenir une liste « videos »."]
    problems, seen = [], set()

    def check_platforms(value, where):
        if not isinstance(value, list) or not value:
            problems.append(f"{where} : « platforms » doit être une liste non vide")
        else:
            problems.extend(f"{where} : plateforme inconnue « {p} »" for p in value if p not in SECRETS)

    check_platforms(queue.get("platforms"), "réglage général")
    for n, item in enumerate(queue["videos"], 1):
        if not isinstance(item, dict):
            problems.append(f"vidéo n°{n} : format invalide")
            continue
        vid = item.get("id")
        where = f"vidéo « {vid or n} »"
        if not isinstance(vid, str) or not vid:
            problems.append(f"{where} : « id » manquant")
        elif vid in seen:
            problems.append(f"{where} : « id » utilisé deux fois")
        else:
            seen.add(vid)
        if "platforms" in item:
            check_platforms(item["platforms"], where)
        if not isinstance(item.get("results", {}), dict):
            problems.append(f"{where} : « results » invalide")
        if not item.get("enabled", True):
            continue                                   # les exemples désactivés sont ignorés
        if urlsplit(str(item.get("video_url", ""))).scheme != "https":
            problems.append(f"{where} : « video_url » doit commencer par https://")
        caption, title = item.get("caption"), item.get("title")
        if not isinstance(caption, str) or not caption.strip():
            problems.append(f"{where} : « caption » manquant")
        elif len(caption) > 2200:
            problems.append(f"{where} : « caption » dépasse 2200 caractères")
        if not isinstance(title, str) or not title.strip():
            problems.append(f"{where} : « title » manquant")
        elif len(title) > 100 or re.search(r"[<>]", title):
            problems.append(f"{where} : « title » : 100 caractères au maximum, sans < ni >")
        if item.get("not_before"):
            try:
                date.fromisoformat(item["not_before"])
            except (TypeError, ValueError):
                problems.append(f"{where} : « not_before » doit être au format AAAA-MM-JJ")
    return problems


def save_queue(queue: dict) -> None:
    """Écriture en deux temps : le fichier n'est jamais à moitié écrit."""
    tmp = QUEUE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(queue, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, QUEUE_PATH)


def platforms_of(queue: dict, item: dict) -> list[str]:
    return item.get("platforms") or queue["platforms"]


def result_of(item: dict, platform: str) -> dict:
    return item.get("results", {}).get(platform, {})


def refresh_status(queue: dict, item: dict) -> None:
    """« published » seulement si TOUTES les plateformes de la vidéo ont confirmé."""
    results = [result_of(item, p) for p in platforms_of(queue, item)]
    states = [r.get("status") for r in results]
    if all(s == "published" for s in states):
        item["status"] = "published"
    elif any(s in ("needs_check", "uploaded_private") for s in states):
        item["status"] = "needs_check"
    elif any(r.get("attempts", 0) >= MAX_ATTEMPTS for r in results):
        item["status"] = "failed"
    elif "published" in states:
        item["status"] = "partial"
    else:
        item["status"] = "pending"


def used_today(queue: dict, platform: str) -> bool:
    today = now().date().isoformat()
    return any(result_of(i, platform).get("status") in DONE
               and str(result_of(i, platform).get("at", "")).startswith(today)
               for i in queue["videos"])


def candidates(queue: dict, platform: str) -> list[dict]:
    today = now().date().isoformat()
    return [i for i in queue["videos"]
            if i.get("enabled", True)
            and platform in platforms_of(queue, i)
            and result_of(i, platform).get("status") not in DONE
            and result_of(i, platform).get("attempts", 0) < MAX_ATTEMPTS
            and (i.get("not_before") or "") <= today]


# --------------------------------------------------------------------------- vidéo
def direct_url(url: str) -> str:
    """Transforme un lien de partage Google Drive en lien de téléchargement."""
    m = re.match(r"https://drive\.google\.com/file/d/([\w-]+)", url)
    return f"https://drive.google.com/uc?export=download&id={m.group(1)}" if m else url


def mp4_seconds(path: Path) -> float | None:
    """Durée lue dans l'en-tête du MP4 (blocs moov > mvhd). None si illisible."""
    def boxes(f, end):
        while f.tell() + 8 <= end:
            start = f.tell()
            size, kind = struct.unpack(">I4s", f.read(8))
            if size == 1:
                size = struct.unpack(">Q", f.read(8))[0]
            elif size == 0:
                size = end - start
            if size < 8 or start + size > end:       # bloc coupé : fichier incomplet
                raise ValueError("MP4 incomplet")
            yield kind, start + size
            f.seek(start + size)

    seconds = None
    try:
        with open(path, "rb") as f:
            for kind, end in boxes(f, path.stat().st_size):   # on va jusqu'au bout du fichier
                if kind != b"moov":
                    continue
                for sub, _ in boxes(f, end):
                    if sub == b"mvhd":
                        version = f.read(4)[0]
                        f.read(16 if version else 8)
                        scale, length = struct.unpack(">IQ" if version else ">II", f.read(12 if version else 8))
                        seconds = length / scale if scale else None
                        break
                f.seek(end)
    except (OSError, struct.error, IndexError, ValueError):
        return None
    return seconds


def fetch_video(url: str, dest: Path) -> Path:
    """Télécharge et contrôle la vidéo : lien vivant, fichier complet, vrai MP4, bonne durée."""
    r = http("GET", direct_url(url), stream=True)
    with r:
        if r.status_code >= 500 or r.status_code == 429:
            raise TransientError(f"l'hébergeur de la vidéo répond HTTP {r.status_code}")
        if r.status_code in (404, 410):
            raise ContentError(f"vidéo introuvable, lien mort (HTTP {r.status_code})")
        if r.status_code in (401, 403):
            raise ContentError(f"lien privé ou signature expirée (HTTP {r.status_code})")
        if r.status_code != 200:
            raise ContentError(f"lien inutilisable (HTTP {r.status_code})")
        size = 0
        try:
            with open(dest, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise ContentError("vidéo trop lourde (300 Mo au maximum)")
                    f.write(chunk)
        except requests.RequestException as e:
            raise TransientError(f"téléchargement interrompu : {type(e).__name__}") from None
        expected = r.headers.get("Content-Length", "")
        if expected.isdigit() and not r.headers.get("Content-Encoding") and int(expected) != size:
            raise TransientError("téléchargement incomplet")
    with open(dest, "rb") as f:
        if f.read(12)[4:8] != b"ftyp":
            raise ContentError("le lien ne donne pas une vidéo MP4 (sans doute une page web)")
    seconds = mp4_seconds(dest)
    if seconds is None:
        raise ContentError("MP4 abîmé ou illisible")
    if not MIN_SECONDS <= seconds <= MAX_SECONDS:
        raise ContentError(f"durée de {seconds:.0f} s, il faut entre {MIN_SECONDS} et {MAX_SECONDS} s")
    log(f"  vidéo vérifiée : {seconds:.1f} s, {size / 1e6:.1f} Mo")
    return dest


# --------------------------------------------------------------------------- Meta (Instagram, Facebook)
def meta_check(r: requests.Response) -> dict:
    data = body(r)
    err = data.get("error")
    if r.ok and data and not err:
        return data
    err = err if isinstance(err, dict) else {}
    code = err.get("code")
    message = f"{err.get('message') or 'réponse inattendue'} (HTTP {r.status_code}, code {code})"
    if code in (102, 190) or r.status_code == 401:
        raise AuthError(f"jeton expiré ou invalide : {message}")
    if code in (4, 9, 17, 32, 613) or (isinstance(code, int) and 80000 <= code <= 80014) or r.status_code == 429:
        raise QuotaError(message)
    if code in (3, 10) or (isinstance(code, int) and 200 <= code <= 299):
        raise AuthError(f"permission manquante : {message}")
    if r.status_code >= 500 or err.get("is_transient") or code in (1, 2) or not err:
        raise TransientError(message)
    raise ContentError(message)


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def ig_account() -> dict:
    r = http("GET", f"{IG_API}/me", params={"fields": "user_id,username"}, headers=bearer(secret("IG_ACCESS_TOKEN")))
    return meta_check(r)


def ig_refresh() -> None:
    """Prolonge le jeton Instagram de 60 jours. Un échec ici n'empêche pas de publier."""
    token = secret("IG_ACCESS_TOKEN")
    try:
        data = meta_check(http("GET", IG_REFRESH, params={"grant_type": "ig_refresh_token", "access_token": token}))
        log(f"  jeton Instagram prolongé ({int(data.get('expires_in', 0)) // 86400} jours)")
        if data.get("access_token") and data["access_token"] != token:
            log("Instagram a renvoyé un nouveau jeton. Par prudence, régénère IG_ACCESS_TOKEN avant 60 jours.", "warning")
    except PublishError as e:
        log(f"jeton Instagram non prolongé (normal s'il a moins de 24 h) : {e}", "warning")


def publish_instagram(item: dict, video: Path) -> dict:
    head = bearer(secret("IG_ACCESS_TOKEN"))
    user = ig_account()["user_id"]
    ig_refresh()
    # Instagram va chercher lui-même la vidéo : le lien doit être public.
    box = meta_check(http("POST", f"{IG_API}/{user}/media", headers=head, data={
        "media_type": "REELS", "video_url": direct_url(item["video_url"]),
        "caption": item["caption"], "share_to_feed": "true"}))["id"]

    def state() -> dict:
        return meta_check(http("GET", f"{IG_API}/{box}", headers=head, params={"fields": "status_code,status"}))

    for _ in range(POLL_TRIES):
        time.sleep(POLL_SECONDS)
        try:
            s = state()
        except TransientError:
            continue
        if s.get("status_code") == "FINISHED":
            break
        if s.get("status_code") in ("ERROR", "EXPIRED"):
            raise ContentError(f"Instagram refuse la vidéo : {s.get('status') or s['status_code']}")
    else:
        raise TransientError("Instagram met trop de temps à préparer la vidéo")

    try:
        media = final_call("POST", f"{IG_API}/{user}/media_publish", headers=head, data={"creation_id": box})["id"]
    except UncertainError:
        for _ in range(3):
            time.sleep(POLL_SECONDS)
            try:
                if state().get("status_code") == "PUBLISHED":
                    return {"id": box, "url": ""}
            except PublishError:
                pass
        raise
    try:
        link = meta_check(http("GET", f"{IG_API}/{media}", headers=head, params={"fields": "permalink"})).get("permalink", "")
    except PublishError:
        link = ""
    return {"id": media, "url": link}


def final_call(method: str, url: str, **kw) -> dict:
    """Appel qui rend la vidéo publique : une coupure ou un HTTP 5xx laisse un doute."""
    try:
        r = requests.request(method, url, timeout=TIMEOUT, **kw)
    except requests.ConnectTimeout:
        raise TransientError("réseau : connexion impossible") from None
    except requests.RequestException as e:
        raise UncertainError(f"coupure pendant la publication ({type(e).__name__})") from None
    if r.status_code >= 500 or (r.ok and not body(r)):
        raise UncertainError(f"réponse HTTP {r.status_code} pendant la publication")
    try:
        return meta_check(r)
    except TransientError as e:
        raise UncertainError(str(e)) from None


def publish_facebook(item: dict, video: Path) -> dict:
    page, token = secret("FB_PAGE_ID"), secret("FB_PAGE_TOKEN")
    head = bearer(token)
    start = meta_check(http("POST", f"{FB_API}/{page}/video_reels", headers=head, data={"upload_phase": "start"}))
    vid = start["video_id"]
    with open(video, "rb") as f:
        sent = meta_check(http("POST", start["upload_url"], data=f, timeout=(15, 600), headers={
            "Authorization": f"OAuth {token}", "offset": "0", "file_size": str(video.stat().st_size),
            "Content-Type": "application/octet-stream"}))
    if not sent.get("success"):
        raise TransientError("Facebook n'a pas confirmé la réception du fichier")

    doubt = ""
    try:
        done = final_call("POST", f"{FB_API}/{page}/video_reels", headers=head, data={
            "upload_phase": "finish", "video_id": vid, "video_state": "PUBLISHED", "description": item["caption"]})
        if not done.get("success"):
            doubt = "Facebook n'a pas confirmé la publication"
    except UncertainError as e:
        doubt = str(e)
    for _ in range(POLL_TRIES):
        time.sleep(POLL_SECONDS)
        try:
            status = meta_check(http("GET", f"{FB_API}/{vid}", headers=head, params={"fields": "status"})).get("status", {})
        except PublishError:
            continue
        phases = [status.get(k) or {} for k in ("uploading_phase", "processing_phase", "publishing_phase")]
        if phases[2].get("status") == "complete":
            return {"id": vid, "url": f"https://www.facebook.com/reel/{vid}"}
        if status.get("video_status") == "error" or any(p.get("status") == "error" for p in phases):
            raise ContentError("Facebook a refusé la vidéo pendant le traitement")
    raise UncertainError(doubt or "Facebook traite encore la vidéo")


# --------------------------------------------------------------------------- YouTube
def yt_check(r: requests.Response) -> dict:
    data = body(r)
    if r.ok:
        return data
    err = data.get("error")
    if isinstance(err, str):                                  # réponse du serveur de jetons
        raise AuthError(f"jeton YouTube expiré ou révoqué : {err}")
    err = err if isinstance(err, dict) else {}
    reasons = {e.get("reason") for e in err.get("errors", []) if isinstance(e, dict)}
    message = f"{err.get('message') or 'réponse inattendue'} (HTTP {r.status_code}, {', '.join(map(str, reasons)) or '-'})"
    if r.status_code == 429 or reasons & {"quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded",
                                          "userRateLimitExceeded", "uploadLimitExceeded"}:
        raise QuotaError(message)
    if r.status_code in (401, 403):
        raise AuthError(message)
    if r.status_code >= 500:
        raise TransientError(message)
    raise ContentError(message)


def yt_access_token() -> str:
    r = http("POST", YT_TOKEN, data={
        "client_id": secret("YT_CLIENT_ID"), "client_secret": secret("YT_CLIENT_SECRET"),
        "refresh_token": secret("YT_REFRESH_TOKEN"), "grant_type": "refresh_token"})
    if r.status_code >= 500:
        raise TransientError(f"Google répond HTTP {r.status_code}")
    token = yt_check(r).get("access_token")
    if not token:
        raise TransientError("Google n'a pas renvoyé de jeton")
    return token


def publish_youtube(item: dict, video: Path) -> dict:
    head = bearer(yt_access_token())
    size = video.stat().st_size
    r = http("POST", YT_UPLOAD, params={"uploadType": "resumable", "part": "snippet,status"},
             headers={**head, "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)},
             json={"snippet": {"title": item["title"], "description": item["caption"], "categoryId": "20"},
                   "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False}})
    yt_check(r)
    session = r.headers.get("Location")
    if not session:
        raise TransientError("YouTube n'a pas ouvert l'envoi")

    offset, data = 0, None
    for attempt in range(5):
        try:
            with open(video, "rb") as f:
                f.seek(offset)
                extra = {"Content-Range": f"bytes {offset}-{size - 1}/{size}"} if offset else {}
                r = requests.put(session, data=f, timeout=(15, 600),
                                 headers={**head, "Content-Type": "video/mp4", "Content-Length": str(size - offset), **extra})
        except requests.RequestException:
            r = None
        if r is None or r.status_code >= 500 or r.status_code == 308:
            # On demande à YouTube où il en est avant de reprendre : jamais deux envois.
            time.sleep(min(60, 5 * 2 ** attempt))
            try:
                r = requests.put(session, timeout=TIMEOUT, headers={**head, "Content-Range": f"bytes */{size}", "Content-Length": "0"})
            except requests.RequestException:
                continue
            if r.status_code == 308:
                m = re.search(r"-(\d+)$", r.headers.get("Range", ""))
                offset = int(m.group(1)) + 1 if m else 0
                continue
            if r.status_code >= 500:
                continue
        data = yt_check(r)
        break
    if not data or not data.get("id"):
        raise UncertainError("YouTube n'a pas confirmé la fin de l'envoi")

    privacy = (data.get("status") or {}).get("privacyStatus")
    try:                                                      # deuxième lecture, plus fiable
        time.sleep(10)
        found = yt_check(http("GET", YT_API, headers=head, params={"part": "status", "id": data["id"]})).get("items") or []
        privacy = found[0]["status"]["privacyStatus"] if found else privacy
    except (PublishError, KeyError, IndexError):
        pass
    out = {"id": data["id"], "url": f"https://youtube.com/shorts/{data['id']}"}
    if privacy != "public":
        out["private"] = True
    return out


# --------------------------------------------------------------------------- déroulement
PUBLISHERS = {"instagram": publish_instagram, "facebook": publish_facebook, "youtube": publish_youtube}


def check_access(platform: str) -> str:
    """Contrôle du jeton en lecture seule (rien n'est publié)."""
    for name in SECRETS[platform]:
        secret(name)
    if platform == "instagram":
        return f"compte @{ig_account().get('username', '?')}"
    if platform == "facebook":
        r = http("GET", f"{FB_API}/{secret('FB_PAGE_ID')}", params={"fields": "name"}, headers=bearer(secret("FB_PAGE_TOKEN")))
        return f"page « {meta_check(r).get('name', '?')} »"
    yt_access_token()
    return "accès YouTube valide"


def run() -> int:
    dry = is_dry_run()
    queue = load_queue()
    lines, problems = [], 0
    log(f"=== {'SIMULATION : rien ne sera publié' if dry else 'PUBLICATION RÉELLE'} | {now():%d/%m/%Y %H:%M} ===")

    def note(platform, text, bad=False):
        nonlocal problems
        problems += bad
        lines.append(f"- {'❌' if bad else '✅'} **{platform}** : {redact(text)}")
        log(f"{platform} : {text}", "error" if bad else "")

    active = [p for p in SECRETS if p in queue["platforms"] or any(
        p in platforms_of(queue, i) for i in queue["videos"] if i.get("enabled", True))]
    with tempfile.TemporaryDirectory() as tmp:
        checked: dict[str, Path] = {}
        for platform in active:
            if dry:
                try:
                    note(platform, check_access(platform))
                except PublishError as e:
                    # Sans secrets, la simulation reste utile : c'est une information, pas un échec.
                    missing = str(e).startswith("secret manquant")
                    note(platform, f"{e}{' (à ajouter avant la vraie publication)' if missing else ''}", bad=not missing)
            locked = [i["id"] for i in queue["videos"] if result_of(i, platform).get("status") == "uploaded_private"]
            if locked:
                # Une vidéo bloquée l'est pour de bon : on arrête d'en envoyer d'autres.
                note(platform, f"envois arrêtés, « {locked[0]} » est bloquée en privé (voir README, partie YouTube)", bad=True)
                continue
            if used_today(queue, platform):
                note(platform, "une vidéo est déjà partie aujourd'hui")
                continue
            todo = candidates(queue, platform)
            if not todo:
                note(platform, "aucune vidéo en attente")
                log(f"{platform} : la file d'attente est vide, ajoute des vidéos", "warning")
                continue
            if len(todo) <= 3:
                log(f"{platform} : plus que {len(todo)} vidéo(s) en attente", "warning")

            for item in todo[:MAX_TRIES_PER_RUN]:
                try:
                    if item["id"] not in checked:
                        checked[item["id"]] = fetch_video(item["video_url"], Path(tmp) / f"{len(checked)}.mp4")
                    if dry:
                        note(platform, f"publierait « {item['id']} »")
                        break
                    outcome = PUBLISHERS[platform](item, checked[item["id"]])
                except UncertainError as e:
                    record(queue, item, platform, "needs_check", error=e)
                    note(platform, f"« {item['id']} » : {e}. Regarde sur ton compte si la vidéo y est.", bad=True)
                    break
                except PublishError as e:
                    note(platform, f"« {item['id']} » ({e.kind}) : {e}", bad=True)
                    if not dry:
                        record(queue, item, platform, "error", error=e, count=isinstance(e, ContentError))
                    if isinstance(e, ContentError):
                        continue          # cette vidéo est en cause : on essaie la suivante
                    break                 # la plateforme est en cause : inutile d'insister
                except Exception as e:    # bug ou réponse imprévue : on ne sait pas, donc prudence
                    if dry:
                        note(platform, f"« {item['id']} » : erreur imprévue {type(e).__name__}", bad=True)
                        break
                    record(queue, item, platform, "needs_check", error=f"erreur imprévue {type(e).__name__}")
                    note(platform, f"« {item['id']} » : erreur imprévue {type(e).__name__}, à vérifier", bad=True)
                    break
                if outcome.pop("private", False):
                    record(queue, item, platform, "uploaded_private", **outcome)
                    note(platform, f"« {item['id']} » envoyée mais bloquée en privé (voir README, partie YouTube)", bad=True)
                else:
                    record(queue, item, platform, "published", **outcome)
                    note(platform, f"« {item['id']} » publiée {outcome.get('url', '')}")
                break

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"## {'Simulation' if dry else 'Publication'} du {now():%d/%m/%Y}\n" + "\n".join(lines) + "\n")
    return 1 if problems else 0


def record(queue: dict, item: dict, platform: str, status: str, error=None, count=False, **info) -> None:
    """Note le résultat et enregistre tout de suite, avant de passer à la suite."""
    old = result_of(item, platform)
    entry = {"status": status, "at": now().isoformat(), **{k: v for k, v in info.items() if v}}
    attempts = old.get("attempts", 0) + (1 if count else 0)
    if attempts and status == "error":
        entry["attempts"] = attempts
    if error:
        entry["error"] = redact(error)
    item.setdefault("results", {})[platform] = entry
    refresh_status(queue, item)
    save_queue(queue)


# --------------------------------------------------------------------------- jeton YouTube (sur ton PC)
def auth_youtube() -> int:
    import getpass
    import secrets as rnd
    import webbrowser
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs

    client_id = os.environ.get("YT_CLIENT_ID") or input("Client ID : ").strip()
    client_secret = os.environ.get("YT_CLIENT_SECRET") or getpass.getpass("Client secret (il reste invisible) : ").strip()
    state, answer = rnd.token_urlsafe(16), {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            query = parse_qs(urlsplit(self.path).query)
            if query.get("state") == [state]:
                answer.update({k: v[0] for k, v in query.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("C'est bon, tu peux fermer cette page.".encode())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    redirect = f"http://127.0.0.1:{server.server_port}"
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect, "response_type": "code", "scope": YT_SCOPES,
        "access_type": "offline", "prompt": "consent", "state": state})
    print("Une page Google va s'ouvrir. Sinon, copie ce lien dans ton navigateur :\n", url)
    webbrowser.open(url)
    while not answer:
        server.handle_request()
    server.server_close()
    if "code" not in answer:
        print("Autorisation refusée :", answer.get("error"))
        return 1
    r = http("POST", YT_TOKEN, data={"client_id": client_id, "client_secret": client_secret, "code": answer["code"],
                                     "grant_type": "authorization_code", "redirect_uri": redirect})
    token = body(r).get("refresh_token")
    if not token:
        print("Google n'a pas donné de jeton :", body(r).get("error"))
        return 1
    print("\nColle cette valeur dans le secret GitHub YT_REFRESH_TOKEN, et nulle part ailleurs :\n")
    print(token)
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["auth-youtube"]:
        sys.exit(auth_youtube())
    if sys.argv[1:]:
        sys.exit("Commande inconnue. Utilise : python publish.py  ou  python publish.py auth-youtube")
    sys.exit(run())
