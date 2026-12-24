# Spirit of Pyrenees: publicación automática en Instagram

Tres veces por semana, el sistema hace esto solo:

1. Lee tus últimas publicaciones (textos e imágenes) para mantener el estilo del feed y no repetir temas.
2. Gemini (Google) elige un tema sobre caballos y escribe el texto en catalán, con hashtags y texto alternativo.
3. FLUX genera la imagen en Cloudflare, siguiendo el estilo de `estil.md` y de tu feed.

**Todo es gratis.** Ninguno de estos servicios pide tarjeta para el uso que hace el sistema (unas pocas llamadas a la semana, muy por debajo de los límites gratuitos).
4. La publica en Instagram con la etiqueta oficial "Info de IA".

Se ejecuta gratis en GitHub Actions, así que no depende de que tu ordenador esté encendido.

## Lo que necesitas

| Qué | Dónde | Coste |
|---|---|---|
| Cuenta de Instagram profesional (creador o empresa) | Instagram, Configuración > Tipo de cuenta | Gratis |
| App de desarrollador de Meta | developers.facebook.com | Gratis |
| Clave de la API de Gemini | aistudio.google.com | Gratis (nivel gratuito) |
| Cuenta de Cloudflare | dash.cloudflare.com | Gratis (10.000 "neuronas" al día; cada imagen gasta menos de 100) |
| Cuenta de GitHub | github.com | Gratis |

**No actives la facturación** en Google AI Studio ni en Cloudflare: así es imposible que te cobren. Si se pasara del límite, la ejecución simplemente falla ese día.

**Privacidad:** en el nivel gratuito de Gemini, Google puede usar lo que le envías para mejorar sus productos. Aquí solo le llegan los textos e imágenes públicos de tu cuenta.

## Instalación (unos 30-45 minutos, solo una vez)

### 1. Token de Instagram

1. En developers.facebook.com, crea una app con el caso de uso **Administrar mensajes y contenido en Instagram**.
2. Entra en el caso de uso > **API setup with Unified login**. Si pide un **portfolio comercial**, pulsa **+ Portfolio comercial** y crea uno nuevo (gratis; solo nombre, tu nombre y un correo).
3. En el paso de cuentas, pulsa **Agregar cuenta** e invita a `spiritofpyrenees` como tester de Instagram.
4. Acepta la invitación en instagram.com (Configuración > Apps y sitios web > Invitaciones de evaluador).
5. Vuelve, pulsa **Generar token**, inicia sesión con Instagram y **copia el token: solo se muestra una vez**. Copia también el **ID de la cuenta de Instagram** que aparece junto a ella.

La app puede quedarse en modo desarrollo: para publicar en tu propia cuenta no hace falta revisión de Meta.

Si tu app usa el inicio de sesión de Instagram antiguo (pestaña "Configuración de la API con inicio de sesión de Instagram"), crea además una variable `IG_API_HOST` con el valor `graph.instagram.com`.

### 2. Claves de Gemini y Cloudflare

- **Gemini:** entra en aistudio.google.com con tu cuenta de Google > **Get API key** > **Create API key**. No añadas método de pago.
- **Cloudflare:** crea una cuenta gratuita en dash.cloudflare.com.
  1. Copia tu **Account ID**: aparece en la página principal del panel, o en la URL (`dash.cloudflare.com/<account-id>/...`).
  2. Ve a **Manage account > Account API tokens > Create token**, elige la plantilla **Workers AI** y crea el token. Cópialo.

Cloudflare es opcional: si no lo configuras, el sistema usa Pollinations, que no pide cuenta pero es menos fiable y a veces va lento o falla.

### 3. Repositorio en GitHub

1. Crea un repositorio **público** llamado `spirit-of-pyrenees`. Tiene que ser público porque Instagram descarga la imagen desde una URL abierta; solo contiene las imágenes que acabarán en Instagram igualmente.
2. Sube todos los archivos de esta carpeta, incluida `.github/workflows/publicar.yml`. En la web: **Add file > Upload files** y arrastra la carpeta entera.
3. Ve a **Settings > Secrets and variables > Actions > New repository secret** y crea estos:

| Nombre | Valor |
|---|---|
| `GEMINI_API_KEY` | tu clave de Gemini |
| `CF_ACCOUNT_ID` | el Account ID de Cloudflare |
| `CF_API_TOKEN` | el token de Workers AI de Cloudflare |
| `IG_ACCESS_TOKEN` | el token de Instagram |
| `IG_USER_ID` | el ID de usuario de Instagram |

**Solo si usas el inicio de sesión de Instagram antiguo:** ese token caduca a los 60 días. El sistema lo renueva en cada ejecución, y para que guarde el nuevo crea un token de GitHub (Settings de tu perfil > Developer settings > Fine-grained tokens, solo para este repositorio, permiso **Secrets: Read and write**) y guárdalo como secreto `GH_TOKEN_SECRETS`. Si no lo haces, tendrás que generar un token nuevo cada dos meses.

### 4. Probar

1. Pestaña **Actions** > **Publicar a Instagram** > **Run workflow** > elige `false` > **Run**.
2. Al acabar (2-3 minutos), abre la ejecución y descarga el adjunto **publicacio**: verás la imagen y el texto sin que se haya publicado nada.
3. Si te gusta, repite con `true` y se publicará.

Ahora mismo **solo se ejecuta cuando tú lo lanzas** así. Para que publique solo lunes, miércoles y viernes a las 19:30, edita `.github/workflows/publicar.yml` y quita los `#` de las líneas `schedule:` y `- cron:`.

## Ajustes

- **Estilo, temas y tono:** edita `estil.md` en GitHub. Lo lee en cada publicación.
- **Días y hora:** cambia la línea `cron` de `.github/workflows/publicar.yml`. La hora va en UTC (Madrid = UTC+1 en invierno, UTC+2 en verano). Ejemplos: `30 18 * * *` diario; `30 18 * * 2,6` martes y sábado.
- **Pausar:** Actions > Publicar a Instagram > menú `...` > **Disable workflow**.
- **Historial:** `historial.json` guarda cada tema, texto y prompt. El sistema lo usa para no repetirse.
- **Modelo de texto:** usa el modelo Flash más reciente de Gemini. Para fijar otro, crea una variable (no secreto) `GEMINI_MODEL` en Settings > Secrets and variables > Actions > Variables.

## Si algo falla

GitHub te envía un correo cuando una ejecución falla. Abre la ejecución en Actions y busca la línea `ERROR:`.

- **Instagram 190 / token:** el token ha caducado. Genera uno nuevo (paso 1.3) y actualiza el secreto.
- **"La imagen no es accesible públicamente":** el repositorio no es público o la rama no se llama `main`.
- **Gemini 429:** has llegado al límite gratuito; el sistema reintenta, y si no, lo hará en la siguiente ejecución.
- **Gemini 404 / model not found:** Google ha cambiado los nombres de los modelos. Crea la variable `GEMINI_MODEL` con uno que aparezca en AI Studio.
- **Cloudflare 401 / 403:** el token no tiene permiso de Workers AI o el Account ID no es el correcto.
- **Instagram 9 / límite:** has superado el límite diario de publicaciones por API.

## Avisos

- Los textos son de divulgación: revisa de vez en cuando que los datos sean correctos. Claude tiene instrucciones de no inventar cifras, pero puede equivocarse.
- Las imágenes llevan la etiqueta "Info de IA" de Instagram para no presentarlas como fotos reales.
