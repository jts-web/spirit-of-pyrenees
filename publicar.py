"""
Spirit of Pyrenees - publicador d'Instagram amb aprovació.

Dos passos (els executa GitHub Actions):
  MODE=generar  -> llegeix el feed, Gemini escriu el text, FLUX fa la imatge,
                   es crea una vista prèvia de com quedaria al mòbil i la proposta
                   queda pendent a pendent.json.
  MODE=publicar -> només si l'has aprovat a GitHub: publica la proposta pendent.

Secrets: GEMINI_API_KEY, IG_ACCESS_TOKEN, IG_USER_ID, CF_ACCOUNT_ID, CF_API_TOKEN
Variables opcionals: GEMINI_MODEL, IG_API_HOST, ETIQUETA_IA, IG_LOCATION_ID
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
# Cost aproximat per imatge (quota gratuïta: 10.000 neurones/dia, es renova a les 00:00 UTC):
#   flux-2-klein-9b ~1.400 · flux-2-klein-4b ~150 · flux-1-schnell ~100 · flux-2-dev ~5.250
CF_IMAGE_MODEL = os.getenv("CF_IMAGE_MODEL") or "@cf/black-forest-labs/flux-2-klein-9b"
CF_MODELS_RESERVA = ["@cf/black-forest-labs/flux-2-klein-4b", "@cf/black-forest-labs/flux-1-schnell"]
IG_API_VERSION = os.getenv("IG_API_VERSION", "v25.0")
# graph.facebook.com para el inicio de sesión unificado (por defecto);
# graph.instagram.com si la app usa el inicio de sesión de Instagram antiguo.
IG_API_HOST = os.getenv("IG_API_HOST") or "graph.facebook.com"
IG_HOST = f"https://{IG_API_HOST}/{IG_API_VERSION}"
# Etiqueta oficial "Info d'IA" d'Instagram (surt sota el nom del compte). Variable ETIQUETA_IA=false per treure-la.
ETIQUETA_IA = (os.getenv("ETIQUETA_IA") or "true").lower() == "true"
# Sense ubicació per defecte. Per posar-ne una, variable IG_LOCATION_ID amb el número del lloc
# (p. ex. 307532054 = Parc Natural de l'Alt Pirineu; Instagram el va rebutjar amb aquest token).
IG_LOCATION_ID = (os.getenv("IG_LOCATION_ID") or "cap").strip()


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
    for p in feed[:2]:  # imatges recents perquè Gemini en vegi l'estil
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
    # Si un model està saturat (503), sense quota (429) o no respon a temps, es prova
    # el següent. Cada model té 2 intents curts perquè el total no s'allargui massa.
    r, darrer_error = None, ""
    for model in dict.fromkeys([GEMINI_MODEL, *GEMINI_RESERVA]):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for intent in range(2):
            try:
                r = requests.post(url, json=cos, timeout=90,
                                  headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]})
                darrer_error = f"{r.status_code} {str(r.text)[:300]}"
            except requests.RequestException as e:  # temps esgotat o connexió tallada
                r, darrer_error = None, f"sense resposta ({type(e).__name__})"
            if r is not None and r.status_code == 200:
                break
            if r is not None and r.status_code not in (429, 500, 503, 504):
                break  # error que no s'arregla reintentant (p. ex. model inexistent)
            if intent == 0:
                log(f"Gemini {model}: {darrer_error[:60]}, reintent en 15 s")
                time.sleep(15)
        if r is not None and r.status_code == 200:
            log(f"Text generat amb {model}")
            break
        log(f"Gemini {model} no disponible ({darrer_error[:60]}); es prova un altre model")
    else:
        raise RuntimeError(f"Cap model de Gemini disponible ara mateix. Torna-ho a provar "
                           f"més tard. Darrer error: {darrer_error}")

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


class QuotaEsgotada(RuntimeError):
    pass


def imatge_cloudflare(prompt):
    base = f"https://api.cloudflare.com/client/v4/accounts/{os.environ['CF_ACCOUNT_ID'].strip()}/ai/run/"
    cap = {"Authorization": f"Bearer {os.environ['CF_API_TOKEN'].strip()}"}

    def extreu(r):
        if r.status_code == 429 or "daily free allocation" in str(r.text):
            raise QuotaEsgotada(
                "S'ha acabat la quota gratuïta diària de Cloudflare per a imatges. "
                "Es renova cada dia a la 01:00 (hora de Madrid a l'hivern): torna-ho a provar després.")
        if r.status_code != 200:
            raise RuntimeError(f"{r.status_code} {str(r.text)[:300]}")
        if r.headers.get("content-type", "").startswith("image"):
            return r.content
        dades = r.json()
        return base64.b64decode((dades.get("result") or dades)["image"])

    for model in dict.fromkeys([CF_IMAGE_MODEL, *CF_MODELS_RESERVA]):
        try:
            if "flux-2" in model:  # FLUX.2: rep les dades en multipart
                camps = {"prompt": prompt, "width": "1024", "height": "1280"}
                if "flux-2-dev" in model:
                    camps["steps"] = "28"
                r = requests.post(base + model, headers=cap, timeout=300,
                                  files={k: (None, v) for k, v in camps.items()})
            else:
                r = requests.post(base + model, headers=cap, timeout=180,
                                  json={"prompt": prompt, "steps": 8})
            dades = extreu(r)
            log(f"Imatge feta amb {model.split('/')[-1]}")
            return dades
        except QuotaEsgotada:
            raise  # la quota és la mateixa per a tots els models: no cal provar-ne d'altres
        except Exception as e:
            log(f"Avís: {model.split('/')[-1]} ha fallat ({str(e)[:200]}); es prova un altre model")
    raise RuntimeError("Cap model d'imatge de Cloudflare ha funcionat")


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
    subprocess.run(["git", "commit", "-q", "-m", missatge], check=True)
    # --autostash: les imatges antigues esborrades només a la còpia de treball no molesten
    subprocess.run(["git", "pull", "-q", "--rebase", "--autostash"], check=True)
    subprocess.run(["git", "push", "-q"], check=True)


def esperar_url(url, intents=12):
    for _ in range(intents):
        r = requests.head(url, timeout=30, allow_redirects=True)
        if r.status_code == 200:
            return
        time.sleep(5)
    raise RuntimeError(f"La imatge no és accessible públicament: {url}")


# ---------------------------------------------------------------- Vista prèvia

PENDENT = ARREL / "pendent.json"          # proposta que espera el teu OK
CARPETA_PREVIES = ARREL / "previsualitzacio"

PLANTILLA = """<!DOCTYPE html><html lang="ca"><head><meta charset="utf-8">
<style>
body{margin:0;background:#e9e9ee;font-family:-apple-system,"Segoe UI",Roboto,"DejaVu Sans",Arial,sans-serif;padding:20px}
.phone{width:390px;background:#fff;border-radius:36px;overflow:hidden;border:10px solid #111}
.top{display:flex;justify-content:space-between;padding:10px 14px;border-bottom:1px solid #efefef;font-size:22px;font-weight:600}
.head{display:flex;align-items:center;padding:10px 12px;gap:10px}
.av{width:34px;height:34px;border-radius:50%;padding:2px;background:linear-gradient(45deg,#f9ce34,#ee2a7b,#6228d7)}
.av div{width:100%;height:100%;border-radius:50%;background:#d8b48f;border:2px solid #fff;box-sizing:border-box;display:flex;align-items:center;justify-content:center;font-size:15px}
.user{font-weight:600;font-size:14px}.loc{font-size:12px;color:#262626}
img{width:100%;display:block;aspect-ratio:4/5;object-fit:cover}
.icons{padding:10px 12px 4px;font-size:22px;letter-spacing:10px}
.cap{font-size:14px;line-height:1.4;padding:4px 12px 18px;color:#262626;white-space:pre-wrap}
.cap b{font-weight:600}
</style></head><body><div class="phone">
<div class="top"><span>Instagram</span><span>♡ ✉</span></div>
<div class="head"><div class="av"><div>🐴</div></div><div><div class="user">spiritofpyrenees</div>
<div class="loc">__LOC__</div></div></div>
<img src="data:image/jpeg;base64,__IMG__">
<div class="icons">♡ 💬 ➤</div>
<div class="cap"><b>spiritofpyrenees</b> __TEXT__</div>
</div></body></html>"""


def crear_previsualitzacio(fitxer_imatge, text, desti):
    """Fa una captura de com quedaria el post al mòbil (amb el Chrome del servidor)."""
    import html
    import shutil
    loc = "Info d'IA" if ETIQUETA_IA else ""  # on Instagram mostra l'etiqueta
    pagina = (PLANTILLA.replace("__LOC__", html.escape(loc))
              .replace("__TEXT__", html.escape(text))
              .replace("__IMG__", base64.b64encode(fitxer_imatge.read_bytes()).decode()))
    fitxer_html = desti.with_suffix(".html")
    fitxer_html.write_text(pagina, encoding="utf-8")
    chrome = next((c for c in ("google-chrome", "chromium", "chromium-browser") if shutil.which(c)), None)
    if not chrome:
        log("Avís: no hi ha Chrome per fer la captura de la vista prèvia")
        return None
    captura = desti.with_suffix(".png")
    subprocess.run([chrome, "--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
                    "--force-device-scale-factor=2", "--window-size=430,1300",
                    f"--screenshot={captura}", fitxer_html.as_uri()],
                   check=True, capture_output=True, timeout=120)
    fitxer_html.unlink()
    # retalla el fons sobrant al voltant del mòbil
    img = Image.open(captura).convert("RGB")
    captura.unlink()
    fons = Image.new("RGB", img.size, img.getpixel((2, 2)))
    from PIL import ImageChops
    caixa = ImageChops.difference(img, fons).getbbox()
    if caixa:
        img = img.crop((max(caixa[0] - 20, 0), max(caixa[1] - 20, 0),
                        min(caixa[2] + 20, img.width), min(caixa[3] + 20, img.height)))
    img.save(desti, "JPEG", quality=82)  # JPG: ocupa unes 5 vegades menys que PNG
    return desti


def resum_github(text_markdown):
    """Escriu al resum de l'execució (es veu a GitHub, també des del mòbil)."""
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text_markdown + "\n")


def url_raw(ruta_relativa):
    repo = os.environ.get("GITHUB_REPOSITORY", "usuari/spirit-of-pyrenees")
    branca = os.getenv("GITHUB_REF_NAME", "main")
    return f"https://raw.githubusercontent.com/{repo}/{branca}/{ruta_relativa}"


# ---------------------------------------------------------------- Principal

def netejar_secrets():
    for clau in ("GEMINI_API_KEY", "IG_ACCESS_TOKEN", "IG_USER_ID", "CF_ACCOUNT_ID", "CF_API_TOKEN"):
        if os.getenv(clau):  # treu espais i salts de línia enganxats sense voler
            os.environ[clau] = os.environ[clau].strip()


def treure_del_repositori(rutes):
    """Esborra fitxers del repositori (a GitHub) o només de la carpeta (en local)."""
    for ruta in rutes:
        if os.getenv("GITHUB_ACTIONS"):
            subprocess.run(["git", "rm", "-q", "--ignore-unmatch", str(ruta)], check=False)
        if ruta.exists():
            ruta.unlink()


def llegir_historial():
    return json.loads(HISTORIAL.read_text(encoding="utf-8")) if HISTORIAL.exists() else []


def desar_historial(historial):
    HISTORIAL.write_text(json.dumps(historial, ensure_ascii=False, indent=2), encoding="utf-8")


def generar():
    """Pas 1: prepara la proposta (text + imatge + vista prèvia) i la deixa pendent."""
    historial = llegir_historial()
    CARPETA_IMATGES.mkdir(exist_ok=True)
    CARPETA_PREVIES.mkdir(exist_ok=True)

    # Una proposta que encara és pendent vol dir que es va rebutjar (o no es va aprovar):
    # s'anota com a "rebutjada" (perquè no es repeteixi el tema) i se n'esborra la imatge.
    if PENDENT.exists():
        vella = json.loads(PENDENT.read_text(encoding="utf-8"))
        for h in historial:
            if h.get("data") == vella.get("data") and not h.get("publicat"):
                h["estat"] = "rebutjada"
                h.pop("imatge", None)
        treure_del_repositori([ARREL / vella["imatge"], PENDENT])
        log(f"Proposta anterior no aprovada, esborrada: {vella.get('tema')}")
    # Les vistes prèvies només serveixen per decidir: s'esborren les anteriors.
    treure_del_repositori([*CARPETA_PREVIES.glob("*.png"), *CARPETA_PREVIES.glob("*.jpg")])

    # La descàrrega de GitHub inclou totes les imatges de la carpeta: s'esborren les
    # antigues només d'aquesta còpia de treball (al repositori es mantenen).
    for antiga in CARPETA_IMATGES.glob("*.jpg"):
        antiga.unlink()

    if IG_API_HOST == "graph.instagram.com":  # només els tokens d'Instagram Login caduquen
        renovar_token()
    feed = llegir_feed() if os.getenv("IG_ACCESS_TOKEN") else []
    log(f"Publicacions del feed llegides: {len(feed)}")

    dades = preparar_contingut(feed, historial)
    log(f"Tema: {dades['tema']}")

    marca = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    fitxer = CARPETA_IMATGES / f"{marca}.jpg"
    generar_imatge(dades["prompt_imatge"], fitxer)
    log(f"Imatge generada: {fitxer.name}")

    previa = None
    try:
        previa = crear_previsualitzacio(fitxer, dades["text"], CARPETA_PREVIES / f"{marca}.jpg")
    except Exception as e:
        log(f"Avís: no s'ha pogut fer la vista prèvia ({e})")

    entrada = {"data": marca, "tema": dades["tema"], "text": dades["text"],
               "alt_text": dades["alt_text"], "prompt_imatge": dades["prompt_imatge"],
               "imatge": f"imatges/{fitxer.name}", "estat": "pendent", "publicat": False}
    historial.append(entrada)
    desar_historial(historial)
    PENDENT.write_text(json.dumps(entrada, ensure_ascii=False, indent=2), encoding="utf-8")

    fitxers = [fitxer, HISTORIAL, PENDENT] + ([previa] if previa else [])
    pujar_al_repositori(fitxers, f"Proposta: {dades['tema']}")

    log("Text proposat:\n\n" + dades["text"])
    imatge_resum = url_raw(f"previsualitzacio/{previa.name}") if previa else url_raw(entrada["imatge"])
    resum_github(
        f"## Proposta per a Instagram: {dades['tema']}\n\n"
        f'<img src="{imatge_resum}" width="380">\n\n'
        f"**Text:**\n\n> {dades['text']}\n\n"
        "---\n**Per publicar-la:** a dalt d'aquesta pàgina, prem **Review deployments**, "
        "marca **instagram** i prem **Approve and deploy**. Per descartar-la, prem **Reject**: "
        "la imatge s'esborrarà a la propera proposta.\n"
    )


def publicar():
    """Pas 2: només s'executa si has aprovat la proposta a GitHub."""
    if not PENDENT.exists():
        raise RuntimeError("No hi ha cap proposta pendent de publicar")
    entrada = json.loads(PENDENT.read_text(encoding="utf-8"))
    fitxer = ARREL / entrada["imatge"]
    url = url_publica(fitxer)
    esperar_url(url)
    media_id = publicar_instagram(url, entrada["text"], entrada["alt_text"])
    log(f"Publicat a Instagram: {media_id}")

    historial = llegir_historial()
    for h in historial:
        if h.get("data") == entrada["data"]:
            h.update(estat="publicat", publicat=True, media_id=media_id)
    desar_historial(historial)
    treure_del_repositori([PENDENT, CARPETA_PREVIES / f"{entrada['data']}.jpg"])
    pujar_al_repositori([HISTORIAL], f"Publicat: {entrada['tema']}")
    resum_github(f"## ✅ Publicat a Instagram: {entrada['tema']}\n")


def main():
    netejar_secrets()
    mode = (os.getenv("MODE") or "generar").lower()
    if mode == "generar":
        generar()
    elif mode == "publicar":
        publicar()
    else:
        raise RuntimeError(f"MODE desconegut: {mode}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"ERROR: {e}")
        sys.exit(1)
