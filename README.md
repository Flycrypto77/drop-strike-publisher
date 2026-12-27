# drop-strike-publisher

Publie **1 vidéo verticale par jour** de Drop Strike, tout seul, grâce à GitHub Actions.

- Les vidéos ne sont **pas** dans le dépôt : `queue.json` contient seulement leurs liens.
- **Simulation par défaut** : tant que tu n'as pas mis `DRY_RUN` sur `false`, rien n'est publié.
- Une vidéo n'est notée `published` que si la plateforme l'a confirmé.

## Ce qui marche, plateforme par plateforme

| Plateforme | Automatique ? | Il te faut |
|---|---|---|
| **Instagram** | Oui, la plus simple pour commencer | Un compte **professionnel** (créateur ou entreprise, gratuit) |
| **Facebook** | Oui, mais seulement sur une **Page** | Une Page Drop Strike. Un profil personnel ne marche pas |
| **YouTube** | Envoi oui, mais bloqué en **privé** au début | Une validation (« audit ») de ton projet par YouTube |
| **TikTok** | Pas inclus | Sans audit, TikTok n'accepte que des publications privées. Programme tes vidéos à la main dans TikTok Studio |

`queue.json` est réglé sur YouTube seul. Ajoute les autres quand elles sont prêtes :
`"platforms": ["youtube", "instagram"]`.

### ⚠️ YouTube : ne passe pas en réel avant la validation
Tant que ton projet Google n'est pas validé, YouTube bloque en privé chaque vidéo envoyée par le script.
Ce blocage ne se retire pas : il faut renvoyer la vidéo. Donc garde `DRY_RUN` sur `true`, remplis le
formulaire (étape 4), et en attendant programme tes vidéos dans YouTube Studio.
Si une vidéo est quand même bloquée, le script arrête tout seul les envois vers YouTube.

## Installation

### 1. Créer le dépôt
Crée un dépôt **public** nommé `drop-strike-publisher` et mets-y ces fichiers.
Public, car Instagram doit pouvoir télécharger les vidéos sans mot de passe. Tes secrets restent
invisibles, mais tout le monde peut voir les vidéos et les textes en attente.

Vérifie que le dossier `.github` est bien là : sans lui, rien ne se lance.

### 2. Mettre les vidéos en ligne
Dans le dépôt : **Releases → Create a new release**, étiquette `videos`, puis glisse tes MP4.
Le lien de chaque vidéo sera :

```
https://github.com/TON-COMPTE/drop-strike-publisher/releases/download/videos/NOM.mp4
```

Un lien Cloudflare R2 public marche aussi, et c'est la solution de secours si Instagram refuse les liens
GitHub. Évite Google Drive (il renvoie parfois une page web) et les liens signés, qui expirent.

Format : MP4 (H.264 + AAC), 1080 × 1920, de 3 à 90 secondes, 300 Mo au maximum.

### 3. Remplir `queue.json`
Une vidéo par bloc, publiées dans l'ordre :

```json
{
  "id": "drop-strike-001",
  "enabled": true,
  "title": "Titre (utilisé par YouTube)",
  "caption": "Texte de la publication #dropstrike #fps",
  "video_url": "https://…/drop-strike-001.mp4"
}
```

En option : `"not_before": "2027-01-15"` (pas avant cette date) et `"platforms": ["youtube"]`
(pour cette vidéo seulement). Les deux exemples fournis sont désactivés (`"enabled": false`).

### 4. Ajouter les secrets
**Settings → Secrets and variables → Actions → New repository secret**

| Secret | Pour |
|---|---|
| `IG_ACCESS_TOKEN` | Instagram |
| `FB_PAGE_ID`, `FB_PAGE_TOKEN` | Page Facebook |
| `YT_CLIENT_ID`, `YT_CLIENT_SECRET`, `YT_REFRESH_TOKEN` | YouTube |

Ne mets jamais ces valeurs dans un fichier, un message ou une capture d'écran.

- **Instagram** : sur developers.facebook.com, crée une application, ajoute *Instagram API with Instagram
  Login*, relie ton compte et génère un jeton avec `instagram_business_basic` et
  `instagram_business_content_publish`. Il dure 60 jours et le script le prolonge à chaque vraie publication.
- **Facebook** : jeton de **Page** longue durée, avec `pages_show_list`, `pages_read_engagement` et
  `pages_manage_posts`.
- **YouTube** : sur Google Cloud, active *YouTube Data API v3*, crée un identifiant OAuth de type
  **Application de bureau**, puis lance sur ton PC `python publish.py auth-youtube`. Passe l'application
  « En production », sinon le jeton expire au bout de 7 jours. Pour lever le blocage en privé, remplis le
  formulaire *YouTube API Services – Audit and Quota Extension*.

### 5. Tester sans risque
**Actions → Publication quotidienne → Run workflow**, en laissant la case **Simulation** cochée.
Le script contrôle `queue.json`, télécharge la vidéo, vérifie le jeton et dit ce qu'il publierait.

### 6. Première vraie vidéo
Relance avec la case **décochée** : une vidéo part tout de suite. Va la voir sur ton compte.

### 7. Activer l'automatique
**Settings → Secrets and variables → Actions → Variables → New repository variable** :
`DRY_RUN` = `false`. Une vidéo partira chaque jour vers 18h37, heure de Paris (GitHub a parfois du retard).
Pour tout arrêter : remets `DRY_RUN` sur `true`.

## Quand quelque chose ne va pas

Le lancement devient **rouge** dans l'onglet Actions, avec l'explication dans le résumé.

| Problème | Ce que fait le script |
|---|---|
| Lien mort, page web, MP4 abîmé, mauvaise durée | Essaie la vidéo suivante. Après 3 échecs, la vidéo passe en `failed` |
| Quota dépassé | S'arrête pour cette plateforme et réessaie le lendemain |
| Jeton expiré ou permission manquante | S'arrête pour cette plateforme, la vidéo reste en attente |
| Coupure au moment exact de publier | Note `needs_check` et ne renvoie pas la vidéo, pour éviter un doublon |
| YouTube bloque en privé | Note `uploaded_private` et arrête tous les envois vers YouTube |

**Pour débloquer une vidéo**, ouvre `queue.json` et trouve son bloc `results` :
- elle est bien en ligne → remplace `needs_check` par `published` ;
- elle n'est pas en ligne, ou bloquée en privé et ton projet est maintenant validé → supprime la partie
  de cette plateforme dans `results`, elle repartira ;
- elle est en `failed` → corrige le lien, puis supprime cette même partie.

## Fichiers

```
.github/workflows/publish_daily.yml   l'horaire et le lancement
queue.json                            la file d'attente et les résultats
publish.py                            le script
requirements.txt                      les dépendances Python
```
