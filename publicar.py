"""
Spirit of Pyrenees - publicador automàtic d'Instagram.

Cada execució:
  1. Llegeix les últimes publicacions del compte (textos i imatges) per mantenir
     la coherència del feed i no repetir temes.
  2. Demana a Gemini (nivell gratuït) un tema nou, el text en català, el text
     alternatiu i la descripció de la imatge.
  3. Genera la imatge amb FLUX a Cloudflare Workers AI (nivell gratuït) o,
     si no hi ha compte de Cloudflare, amb Pollinations (gratuït, sense clau).
  4. Desa la imatge al repositori (URL pública) i la publica a Instagram,
     marcada com a contingut generat amb IA.

Variables d'entorn (secrets de GitHub):
  GEMINI_API_KEY, IG_ACCESS_TOKEN, IG_USER_ID
  CF_ACCOUNT_ID, CF_API_TOKEN   (recomanats; si falten s'usa Pollinations)
Opcionals:
  PUBLICAR=false        -> fa-ho tot menys publicar (mode prova)
  IMATGE_BASE_URL       -> URL pública on es veu la carpeta imatges/
  GEMINI_MODEL, CF_IMAGE_MODEL, IG_API_VERSION
"""

import base64
import io
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from PIL import Image, ImageFilter

ARREL = Path(__file__).resolve().parent
CARPETA_IMATGES = ARREL / "imatges"
HISTORIAL = ARREL / "historial.json"
ESTIL = ARREL / "estil.md"

GEMINI_MODEL = os.getenv("GEMINI_MODEL") or "gemini-flash-latest"
GEMINI_RESERVA = ["gemini-flash-lite-latest", "gemini-2.5-flash", "gemini-2.5-flash-lite"]
CF_IMAGE_MODEL = os.getenv("CF_IMAGE_MODEL") or "@cf/black-forest-labs/flux-2-dev"
CF_MODEL_RESERVA = "@cf/black-forest-labs/flux-1-schnell"
IG_API_VERSION = os.getenv("IG_API_VERSION", "v25.0")
# graph.facebook.com para el inicio de sesión unificado (por defecto);
# graph.instagram.com si la app usa el inicio de sesión de Instagram antiguo.
IG_API_HOST = os.getenv("IG_API_HOST") or "graph.facebook.com"
IG_HOST = f"https://{IG_API_HOST}/{IG_API_VERSION}"
PUBLICAR = os.getenv("PUBLICAR", "true").lower() == "true"
ETIQUETA_IA = (os.getenv("ETIQUETA_IA") or "false").lower() == "true"
# Ubicació de totes les publicacions: Parc Natural de l'Alt Pirineu
# (instagram.com/explore/locations/307532054). Variable IG_LOCATION_ID buida = "cap".
IG_LOCATION_ID = (os.getenv("IG_LOCATION_ID") or "307532054").strip()


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------- Instagram

def ig_get(path, **params):
    params["access_token"] = os.environ["IG_ACCESS_TOKEN"]
    r = requests.get(f"{IG_HOST}/{path}", params=params, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"Instagram GET {path}: {r.status_code} {r.text}")
    return r.json()


def ig_post(path, **data):
    data["access_token"] = os.environ["IG_ACCESS_TOKEN"]
    r = requests.post(f"{IG_HOST}/{path}", data=data, timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f"Instagram POST {path}: {r.status_code} {r.text}")
    return r.json()


def llegir_feed(n=12):
    """Últimes publicacions del compte: text i URL de la imatge."""
    try:
        dades = ig_get(
            f"{os.environ['IG_USER_ID']}/media",
            fields="caption,media_type,media_url,thumbnail_url,timestamp",
            limit=n,
        )
        return dades.get("data", [])
    except Exception as e:  # el sistema continua encara que no pugui llegir el feed
        log(f"Avís: no s'ha pogut llegir el feed ({e})")
        return []


def publicar_instagram(url_imatge, text, alt_text):
    camps = dict(image_url=url_imatge, caption=text, alt_text=alt_text)
    if ETIQUETA_IA:
        camps["is_ai_generated"] = "true"  # etiqueta "Info d'IA"
    if IG_LOCATION_ID and IG_LOCATION_ID.lower() != "cap":
        try:
            contenidor = ig_post(f"{os.environ['IG_USER_ID']}/media",
                                 location_id=IG_LOCATION_ID, **camps)["id"]
        except RuntimeError as e:  # si Instagram rebutja la ubicació, es publica sense
            log(f"Avís: Instagram no ha acceptat la ubicació ({e}); es publica sense")
            contenidor = ig_post(f"{os.environ['IG_USER_ID']}/media", **camps)["id"]
    else:
        contenidor = ig_post(f"{os.environ['IG_USER_ID']}/media", **camps)["id"]
    log(f"Contenidor creat: {contenidor}")

    for _ in range(30):  # espera fins que Instagram ha processat la imatge
        estat = ig_get(contenidor, fields="status_code").get("status_code")
        if estat == "FINISHED":
            break
        if estat in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram ha rebutjat la imatge (estat {estat})")
        time.sleep(5)
    else:
        raise RuntimeError("Instagram no ha acabat de processar la imatge a temps")

    return ig_post(f"{os.environ['IG_USER_ID']}/media_publish", creation_id=contenidor)["id"]


def renovar_token():
    """Els tokens duren 60 dies; renovar-los a cada execució els manté vius."""
    try:
        r = requests.get(
            "https://graph.instagram.com/refresh_access_token",
            params={"grant_type": "ig_refresh_token",
                    "access_token": os.environ["IG_ACCESS_TOKEN"]},
            timeout=60,
        )
        nou = r.json().get("access_token")
        if nou and nou != os.environ["IG_ACCESS_TOKEN"]:
            os.environ["IG_ACCESS_TOKEN"] = nou
            if os.getenv("GH_TOKEN_SECRETS"):  # actualitza el secret de GitHub si es pot
                subprocess.run(["gh", "secret", "set", "IG_ACCESS_TOKEN", "--body", nou],
                               check=True, env={**os.environ, "GH_TOKEN": os.environ["GH_TOKEN_SECRETS"]})
                log("Token d'Instagram renovat i desat")
            else:
                log("Token renovat (afegeix GH_TOKEN_SECRETS per desar-lo automàticament)")
    except Exception as e:
        log(f"Avís: no s'ha pogut renovar el token ({e})")


# ---------------------------------------------------------------- Text (Gemini)

INSTRUCCIONS = """Ets la persona que porta el compte d'Instagram "Spirit of Pyrenees", \
un compte de divulgació sobre cavalls, natura i el Pirineu, escrit sempre en català.

GUIA D'ESTIL DEL COMPTE:
{estil}

TEMES JA PUBLICATS (no els repeteixis ni en facis variants massa semblants):
{temes}

TEXTOS RECENTS DEL FEED (imita'n el to i la llargada si n'hi ha):
{textos}

Prepara la propera publicació. Ha de girar al voltant dels cavalls (raça, comportament, \
cura, història, relació amb la muntanya, ramaderia extensiva, etc.), connectats amb la \
natura i el Pirineu sempre que es pugui.

Regles:
- Català correcte i natural, ortografia normativa.
- Només dades que siguin coneixement ben establert. Si no n'estàs segur, no posis xifres.
- No presentis la imatge com una foto real d'un lloc o d'un animal concret.
- Text MOLT SINTÈTIC: 2 o 3 frases curtes, 40 paraules com a màxim. Una sola idea o \
dada interessant, dita de manera directa. Cap introducció ni farciment. 1 emoji com a \
màxim. SENSE HASHTAGS: no posis cap paraula amb #.
- La imatge ha de semblar una FOTOGRAFIA REAL feta per un fotògraf de natura, mai una \
il·lustració ni una imatge "perfecta". Si et passo imatges recents del feed, segueix-ne \
la llum, els colors i l'enquadrament.
- A prompt_imatge escriu-ho com la fitxa d'una foto real: escena senzilla i creïble, \
llum natural concreta (boira, cel ennuvolat, sol baix), i detalls de càmera, per exemple \
"shot on Canon EOS R5 with a 70-200mm lens at f/4, natural light, documentary wildlife \
photography, subtle film grain, true-to-life muted colors, slight imperfections, \
mud and dust on the coat". Evita paraules com "epic", "stunning", "magical", "fantasy", \
"cinematic", "HDR" o "hyper-detailed", que fan que sembli artificial.
- Res de text, logotips ni marques d'aigua dins la imatge.
- Els generadors d'imatges sovint deformen els cavalls (potes de més, caps estranys). \
Per evitar-ho, a prompt_imatge: com a màxim 1-3 cavalls; preferiblement de cos sencer, \
de perfil o tres quarts, a distància mitjana o llunyana dins el paisatge; postures \
senzilles (pasturant, dempeus, caminant); res de primers plans de cares, cavalls \
encavalcats, salts ni grups grans. Inclou sempre: "anatomically correct horse, four legs, \
natural proportions, realistic hooves and mane".

Respon NOMÉS amb un JSON vàlid amb aquestes claus:
{{"tema": "tema en 3-6 paraules",
  "text": "text complet de la publicació, sense hashtags",
  "alt_text": "descripció breu de la imatge en català per a persones cegues",
  "prompt_imatge": "descripció detallada de la imatge en anglès, amb estil, llum, \
enquadrament vertical 4:5 i sense text"}}"""


def preparar_contingut(feed, historial):
    estil = ESTIL.read_text(encoding="utf-8") if ESTIL.exists() else "(sense guia)"
    temes = "\n".join(f"- {h['tema']}" for h in historial[-60:]) or "(cap)"
    textos = "\n---\n".join((p.get("caption") or "")[:600] for p in feed[:6]) or "(cap)"

    parts = [{"text": INSTRUCCIONS.format(estil=estil, temes=temes, textos=textos)}]
    for p in feed[:4]:  # imatges recents perquè Gemini en vegi l'estil
        url = p.get("media_url") or p.get("thumbnail_url")
        if not url:
            continue
        try:
            r = requests.get(url, timeout=30)
            r.raise_for_status()
            parts.append({"inline_data": {"mime_type": "image/jpeg",
                                          "data": base64.b64encode(r.content).decode()}})
        except Exception as e:
            log(f"Avís: no s'ha pogut baixar una imatge del feed ({e})")

    cos = {"contents": [{"role": "user", "parts": parts}],
           "generationConfig": {"responseMimeType": "application/json", "temperature": 0.9}}
    r = None
    # Si un model està saturat (503) o sense quota (429), es prova el següent.
    for model in dict.fromkeys([GEMINI_MODEL, *GEMINI_RESERVA]):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for espera in (20, 60, 0):
            r = requests.post(url, json=cos, timeout=180,
                              headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]})
            if r.status_code == 200 or r.status_code not in (429, 500, 503, 504):
                break
            if espera:
                log(f"Gemini {model}: {r.status_code}, reintent en {espera} s")
                time.sleep(espera)
        if r.status_code == 200:
            log(f"Text generat amb {model}")
            break
        log(f"Gemini {model} no disponible ({r.status_code}); es prova un altre model")
    if r is None or r.status_code != 200:
        raise RuntimeError(f"Gemini: {r.status_code} {r.text}")

    brut = "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
    coincidencia = re.search(r"\{.*\}", brut, re.S)
    if not coincidencia:
        raise RuntimeError(f"Gemini no ha retornat JSON:\n{brut}")
    dades = json.loads(coincidencia.group(0))
    for clau in ("tema", "text", "alt_text", "prompt_imatge"):
        if not dades.get(clau):
            raise RuntimeError(f"Falta '{clau}' a la resposta de Gemini")
    dades["text"] = treure_hashtags(dades["text"])
    return dades


def treure_hashtags(text):
    """Treu les línies fetes només de hashtags; dins una frase, deixa la paraula sense #."""
    linies = []
    for l in text.splitlines():
        sense = re.sub(r"(?<!\w)#\w+", "", l).strip()
        if l.strip() and not sense:
            continue  # línia només de hashtags
        l = re.sub(r"(\s*#\w+)+\s*$", "", l)  # hashtags enganxats al final de la frase
        linies.append(re.sub(r"(?<!\w)#(\w)", r"\1", l).rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(linies)).strip()


# ---------------------------------------------------------------- Imatge

def generar_imatge(prompt, desti):
    if os.getenv("CF_ACCOUNT_ID") and os.getenv("CF_API_TOKEN"):
        dades_img = imatge_cloudflare(prompt)
    else:
        log("Sense compte de Cloudflare: s'usa Pollinations")
        r = requests.get(
            "https://image.pollinations.ai/prompt/" + requests.utils.quote(prompt),
            params={"width": 1080, "height": 1350, "nologo": "true", "model": "flux",
                    "seed": int(time.time()) % 100000},
            timeout=300,
        )
        if r.status_code != 200 or not r.headers.get("content-type", "").startswith("image"):
            raise RuntimeError(f"Pollinations: {r.status_code} {r.text[:300]}")
        dades_img = r.content

    img = Image.open(io.BytesIO(dades_img)).convert("RGB")
    img = acabat_fotografic(retallar_4_5(img))
    img.save(desti, "JPEG", quality=90)  # sense metadades de l'origen
    return desti


def imatge_cloudflare(prompt):
    base = f"https://api.cloudflare.com/client/v4/accounts/{os.environ['CF_ACCOUNT_ID'].strip()}/ai/run/"
    cap = {"Authorization": f"Bearer {os.environ['CF_API_TOKEN'].strip()}"}

    def extreu(r):
        if r.status_code != 200:
            raise RuntimeError(f"{r.status_code} {r.text[:300]}")
        if r.headers.get("content-type", "").startswith("image"):
            return r.content
        dades = r.json()
        return base64.b64decode((dades.get("result") or dades)["image"])

    try:  # FLUX.2: millor anatomia i realisme; rep les dades en multipart
        camps = {"prompt": prompt, "width": "1024", "height": "1280", "steps": "28"}
        r = requests.post(base + CF_IMAGE_MODEL, headers=cap, timeout=300,
                          files={k: (None, v) for k, v in camps.items()})
        return extreu(r)
    except Exception as e:
        log(f"Avís: {CF_IMAGE_MODEL} ha fallat ({e}); s'usa {CF_MODEL_RESERVA}")
    r = requests.post(base + CF_MODEL_RESERVA, headers=cap, timeout=180,
                      json={"prompt": prompt, "steps": 8})
    return extreu(r)


def acabat_fotografic(img):
    """Gra molt suau, com el d'una càmera: treu l'aspecte massa llis de les imatges generades."""
    soroll = Image.effect_noise(img.size, 40).filter(ImageFilter.GaussianBlur(0.6)).convert("RGB")
    return Image.blend(img, soroll, 0.035)


def retallar_4_5(img):
    """Instagram no accepta imatges més verticals que 4:5."""
    w, h = img.size
    alt_objectiu = int(w * 5 / 4)
    if h > alt_objectiu:
        dalt = (h - alt_objectiu) // 2
        img = img.crop((0, dalt, w, dalt + alt_objectiu))
    return img


def url_publica(fitxer):
    base = os.getenv("IMATGE_BASE_URL")
    if not base:
        repo = os.environ["GITHUB_REPOSITORY"]  # p. ex. usuari/spirit-of-pyrenees
        branca = os.getenv("GITHUB_REF_NAME", "main")
        base = f"https://raw.githubusercontent.com/{repo}/{branca}/imatges"
    return f"{base.rstrip('/')}/{fitxer.name}"


def pujar_al_repositori(fitxers, missatge):
    if not os.getenv("GITHUB_ACTIONS"):
        log("Fora de GitHub Actions: no es fa commit")
        return
    subprocess.run(["git", "config", "user.name", "spirit-bot"], check=True)
    subprocess.run(["git", "config", "user.email", "bot@users.noreply.github.com"], check=True)
    subprocess.run(["git", "add", *map(str, fitxers)], check=True)
    subprocess.run(["git", "commit", "-m", missatge], check=True)
    subprocess.run(["git", "push"], check=True)


def esperar_url(url, intents=12):
    for _ in range(intents):
        r = requests.head(url, timeout=30, allow_redirects=True)
        if r.status_code == 200:
            return
        time.sleep(5)
    raise RuntimeError(f"La imatge no és accessible públicament: {url}")


# ---------------------------------------------------------------- Principal

def main():
    for clau in ("GEMINI_API_KEY", "IG_ACCESS_TOKEN", "IG_USER_ID", "CF_ACCOUNT_ID", "CF_API_TOKEN"):
        if os.getenv(clau):  # treu espais i salts de línia enganxats sense voler
            os.environ[clau] = os.environ[clau].strip()
    historial = json.loads(HISTORIAL.read_text(encoding="utf-8")) if HISTORIAL.exists() else []
    CARPETA_IMATGES.mkdir(exist_ok=True)
    # La descàrrega de GitHub inclou totes les imatges de la carpeta: s'esborren les
    # antigues només d'aquesta còpia de treball (al repositori es mantenen).
    for antiga in CARPETA_IMATGES.glob("*.jpg"):
        antiga.unlink()

    if PUBLICAR and IG_API_HOST == "graph.instagram.com":  # solo los tokens de Instagram Login caducan a 60 días
        renovar_token()
    feed = llegir_feed() if os.getenv("IG_ACCESS_TOKEN") else []
    log(f"Publicacions del feed llegides: {len(feed)}")

    dades = preparar_contingut(feed, historial)
    log(f"Tema: {dades['tema']}")

    marca = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    fitxer = CARPETA_IMATGES / f"{marca}.jpg"
    generar_imatge(dades["prompt_imatge"], fitxer)
    log(f"Imatge generada: {fitxer.name}")

    entrada = {"data": marca, "tema": dades["tema"], "text": dades["text"],
               "alt_text": dades["alt_text"], "prompt_imatge": dades["prompt_imatge"],
               "imatge": f"imatges/{fitxer.name}", "publicat": False}
    historial.append(entrada)
    HISTORIAL.write_text(json.dumps(historial, ensure_ascii=False, indent=2), encoding="utf-8")

    if not PUBLICAR:
        log("MODE PROVA: no es publica. Text generat:\n\n" + dades["text"])
        pujar_al_repositori([fitxer, HISTORIAL], f"Prova: {dades['tema']}")
        return

    pujar_al_repositori([fitxer, HISTORIAL], f"Imatge: {dades['tema']}")
    url = url_publica(fitxer)
    esperar_url(url)
    media_id = publicar_instagram(url, dades["text"], dades["alt_text"])
    log(f"Publicat a Instagram: {media_id}")

    entrada.update(publicat=True, media_id=media_id)
    HISTORIAL.write_text(json.dumps(historial, ensure_ascii=False, indent=2), encoding="utf-8")
    pujar_al_repositori([HISTORIAL], f"Publicat: {dades['tema']}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"ERROR: {e}")
        sys.exit(1)
