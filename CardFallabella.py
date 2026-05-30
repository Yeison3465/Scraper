"""
Scraper: Tarjetas de Crédito CMR - Banco Falabella Colombia
============================================================

Flujo:
  1. Abre bancofalabella.com.co/tarjetas-credito-cmr
     → Recolecta links de CMR Clásica y CMR Black
     → Navega a cada página de detalle y extrae:
       - Cuota de manejo
       - Beneficios (h4.benefit-hedaline)
       - Requisitos (ul > li)

  2. Abre bancofalabella.com.co/tasas-tarifas
     → Encuentra los PDFs de cada tarjeta

  3. Descarga cada PDF y extrae la Tasa E.A. (Efectiva Anual)
     → Convierte E.A. → Tasa Efectiva Mensual (TEM)
     → Fórmula: TEM = (1 + EA/100)^(1/12) - 1

  4. Guarda banco + tarjetas en Supabase (upsert)
     → Valida si el banco ya existe antes de crear
     → interest_rate guarda la TEM (numeric 5,2)

Requiere:
    pip install playwright pdfplumber supabase python-dotenv
    playwright install chromium

.env:
    SUPABASE_URL=...
    SUPABASE_KEY=...
    BANK_NAME_FALLA=Banco Falabella
    HEADLESS=false
"""

import asyncio
import os
import re
import json
import tempfile
import urllib.request

import pdfplumber
from dotenv import load_dotenv
from supabase import create_client, Client
from playwright.async_api import async_playwright, Page

load_dotenv()

# ─────────────────────────────────────────────────────
# Config desde .env
# ─────────────────────────────────────────────────────
SUPABASE_URL  = os.getenv("SUPABASE_URL")
SUPABASE_KEY  = os.getenv("SUPABASE_KEY")
BANK_NAME     = os.getenv("BANK_NAME_FALLA", "Banco Falabella")
HEADLESS      = os.getenv("HEADLESS", "true").lower() != "false"

URL_CARDS     = "https://www.bancofalabella.com.co/tarjetas-credito-cmr"
URL_RATES     = "https://www.bancofalabella.com.co/tasas-tarifas"
DELAY_SECONDS = 6  # pausa entre cada petición


# ─────────────────────────────────────────────────────
# Supabase client
# ─────────────────────────────────────────────────────
def get_supabase() -> Client:
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise EnvironmentError("Faltan SUPABASE_URL o SUPABASE_KEY en .env")
    return create_client(SUPABASE_URL, SUPABASE_KEY)


# ─────────────────────────────────────────────────────
# Conversión de tasas
#   E.A. (Efectiva Anual) → Efectiva Mensual (TEM)
#   TEM = (1 + EA/100)^(1/12) - 1
#   Ejemplo: 1.832% E.A. → 0.1518% TEM
#   interest_rate es numeric(5,2) → máx 999.99, guardamos con 2 decimales
# ─────────────────────────────────────────────────────
def ea_to_tem(ea_pct: float) -> float:
    tem = (1 + ea_pct / 100) ** (1 / 12) - 1
    return round(tem * 100, 2)  # 2 decimales para numeric(5,2)

def tem_to_ea(tem_pct: float) -> float:
    ea = ((1 + tem_pct / 100) ** 12 - 1) * 100
    return round(ea, 4)


# ─────────────────────────────────────────────────────
# PASO 1a: Página principal → recolectar links
# ─────────────────────────────────────────────────────
async def get_card_links(page: Page) -> list[dict]:
    """
    Abre /tarjetas-credito-cmr y extrae nombre + href de cada tarjeta
    desde .card-product-selector_card_product_selector__Xn_YR
    """
    print(f"\n[PASO 1] Abriendo página principal: {URL_CARDS}")
    await page.goto(URL_CARDS, wait_until="networkidle", timeout=60_000)
    print(f"[PASO 1] Esperando {DELAY_SECONDS}s...")
    await asyncio.sleep(DELAY_SECONDS)

    await page.wait_for_selector(".row.total", timeout=15_000)

    cards = await page.evaluate("""
        () => {
            const results = [];
            document.querySelectorAll(
                '.card-product-selector_card_product_selector__Xn_YR'
            ).forEach(card => {
                const name = card.querySelector('h3')?.innerText
                    ?.replace(/\\u200B/g, '').trim() || '';
                const href = card.querySelector('a.card-link')?.href || '';
                if (name && href) results.push({ name, href });
            });
            return results;
        }
    """)

    print(f"[PASO 1] Tarjetas detectadas: {len(cards)}")
    for c in cards:
        print(f"         • {c['name']}  →  {c['href']}")

    return cards


# ─────────────────────────────────────────────────────
# PASO 1b: Detalle de cada tarjeta
# ─────────────────────────────────────────────────────
async def scrape_card_detail(page: Page, name: str, href: str, is_black: bool = False) -> dict:
    """
    Navega a la página de detalle y extrae:
      CMR Clásica → cuota: p.main-ph | requisitos: div[align="justify"].container.px-3.mb-2
      CMR Black   → cuota: .box--normal p.main-ph  | requisitos: .list_list--dot--sm__0PJ4C ul li
    """
    label = "CMR Black" if is_black else "CMR Clásica"
    print(f"\n[PASO 1] Navegando a {label}: {href}")
    await page.goto(href, wait_until="networkidle", timeout=60_000)
    print(f"[PASO 1] Esperando {DELAY_SECONDS}s...")
    await asyncio.sleep(DELAY_SECONDS)

    # ── Cuota de manejo ─────────────────────────────────────────────
    if is_black:
        handling_fee_raw = await page.evaluate("""
            () => {
                const box = document.querySelector('.box--normal');
                const p   = box ? box.querySelector('p.main-ph') : null;
                return p ? p.innerText : '';
            }
        """)
    else:
        handling_fee_raw = await page.evaluate("""
            () => {
                const p = document.querySelector('p.main-ph');
                return p ? p.innerText : '';
            }
        """)

    fee_match    = re.search(r"\$([\d.]+)", handling_fee_raw or "")
    handling_fee = float(fee_match.group(1).replace(".", "")) if fee_match else None
    if handling_fee:
        print(f"[PASO 1] Cuota de manejo: ${handling_fee:,.0f}")
    else:
        print("[PASO 1] Cuota de manejo: no encontrada")

    # ── Beneficios ──────────────────────────────────────────────────
    # Ambas tarjetas usan h4.benefit-hedaline + p.benefit-ph
    benefits_raw = await page.evaluate("""
        () => {
            const items = [];
            document.querySelectorAll('h4.benefit-hedaline').forEach(h4 => {
                const title = h4.querySelector('strong')?.innerText?.trim()
                            ?.replace(/\\u200B/g, '')
                            || h4.innerText?.trim();
                const col  = h4.closest('.col-12');
                const phs  = col ? Array.from(col.querySelectorAll('p.benefit-ph')) : [];
                const desc = phs
                    .map(p => p.innerText?.trim().replace(/\\u200B/g, ''))
                    .filter(t => t && t.length > 5 && !t.match(/^Con[oó]c/i))
                    .join(' ');
                if (title) items.push(desc ? `${title}: ${desc}` : title);
            });
            return items;
        }
    """)
    benefits_text = "\n".join(benefits_raw)
    print(f"[PASO 1] Beneficios encontrados: {len(benefits_raw)}")
    for b in benefits_raw:
        print(f"         • {b[:80]}{'...' if len(b) > 80 else ''}")

    # ── Requisitos ──────────────────────────────────────────────────
    if is_black:
        # Black: .list_list--dot--sm__0PJ4C .container.px-3.mb-2 ul li
        requirements_raw = await page.evaluate("""
            () => {
                const items = [];
                const container = document.querySelector(
                    '.list_list--dot--sm__0PJ4C .container.px-3.mb-2'
                );
                if (container) {
                    container.querySelectorAll('ul li').forEach(li => {
                        const t = li.innerText?.trim();
                        if (t && t.length > 5 && !t.match(/^Conoce|^Sube|^Si tu/i))
                            items.push('• ' + t);
                    });
                }
                return items;
            }
        """)
    else:
        # Clásica: div[align="justify"].container.px-3.mb-2 ul li
        requirements_raw = await page.evaluate("""
            () => {
                const items = [];
                const container = document.querySelector(
                    'div[align="justify"].container.px-3.mb-2'
                );
                if (container) {
                    container.querySelectorAll('ul li').forEach(li => {
                        const t = li.innerText?.trim();
                        if (t) items.push('• ' + t);
                    });
                }
                return items;
            }
        """)

    requirements_text = "\n".join(requirements_raw)
    print(f"[PASO 1] Requisitos encontrados: {len(requirements_raw)}")
    for r in requirements_raw:
        print(f"         {r}")

    return {
        "name":         name,
        "handling_fee": handling_fee,
        "benefits":     benefits_text,
        "requirements": requirements_text,
        "interest_rate": None,  # se asigna después del PDF
    }


# ─────────────────────────────────────────────────────
# PASO 1 completo
# ─────────────────────────────────────────────────────
async def scrape_cards(page: Page) -> list[dict]:
    card_links = await get_card_links(page)

    # Procesar CMR Clásica (mastercard) + Black
    TARGET_HREFS = ["mastercard", "black"]
    filtered = [
        c for c in card_links
        if any(t in c["href"].lower() for t in TARGET_HREFS)
    ]
    print(f"[PASO 1] Tarjetas a procesar: {len(filtered)}")

    cards = []
    for card in filtered:
        is_black = "black" in card["href"].lower()
        detail   = await scrape_card_detail(page, card["name"], card["href"], is_black=is_black)
        cards.append(detail)

    return cards


# ─────────────────────────────────────────────────────
# PASO 2: Encontrar PDFs en /tasas-tarifas
# ─────────────────────────────────────────────────────
async def get_pdf_urls(page: Page) -> dict:
    """
    Retorna: { "clasica": url_o_None, "black": url_o_None }
    Si la Black no tiene PDF propio, reutiliza el de la Clásica.
    """
    print(f"\n[PASO 2] Abriendo {URL_RATES}")
    await page.goto(URL_RATES, wait_until="networkidle", timeout=60_000)
    print(f"[PASO 2] Esperando {DELAY_SECONDS}s...")
    await asyncio.sleep(DELAY_SECONDS)

    pdf_urls = await page.evaluate("""
        () => {
            const result = { clasica: null, black: null };
            const rows = document.querySelectorAll('.row.segmented-childs');
            for (const row of rows) {
                const text = row.innerText || '';
                const link = row.querySelector('a[href$=".pdf"]');
                if (!link) continue;
                const href = link.href;
                if (text.includes('CMR Mastercard') && !text.includes('Black')) {
                    result.clasica = href;
                }
                if (text.includes('CMR Black') || href.toLowerCase().includes('black')) {
                    result.black = href;
                }
            }
            // Fallbacks por href
            if (!result.clasica) {
                const fb = document.querySelector(
                    'a[href*="vtu-cmr"][href$=".pdf"]:not([href*="black"])'
                );
                if (fb) result.clasica = fb.href;
            }
            if (!result.black) {
                const fb = document.querySelector('a[href*="black"][href$=".pdf"]');
                if (fb) result.black = fb.href;
            }
            return result;
        }
    """)

    print(f"[PASO 2] PDF Clásica : {pdf_urls.get('clasica') or '⚠️ no encontrado'}")
    print(f"[PASO 2] PDF Black   : {pdf_urls.get('black')   or '⚠️ no encontrado (usará mismo PDF)'}")

    # Si la Black no tiene PDF propio, comparte el de la Clásica
    if not pdf_urls.get("black") and pdf_urls.get("clasica"):
        pdf_urls["black"] = pdf_urls["clasica"]
        print("[PASO 2] Black usará el mismo PDF que la Clásica")

    return pdf_urls


# ─────────────────────────────────────────────────────
# PASO 2b: Descarga de PDF
# ─────────────────────────────────────────────────────
def download_pdf(url: str, dest: str) -> bool:
    print(f"[PASO 2] Descargando: {url}")
    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
                )
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp, \
             open(dest, "wb") as f:
            f.write(resp.read())
        size_kb = os.path.getsize(dest) / 1024
        print(f"[PASO 2] Guardado ({size_kb:.1f} KB)")
        return True
    except Exception as e:
        print(f"[PASO 2] ⚠️  Error al descargar: {e}")
        return False


# ─────────────────────────────────────────────────────
# PASO 3: Extraer Tasa E.A. del PDF
# ─────────────────────────────────────────────────────
def extract_ea_from_pdf(pdf_path: str) -> float | None:
    """
    Busca la fila 'Tasa de interés (N.M.V)' en el PDF.
    El valor aparece como 'X,XXX% E.A.' (Efectiva Anual).
    """
    with pdfplumber.open(pdf_path) as pdf:
        full_text = "\n".join(page.extract_text() or "" for page in pdf.pages)

    print("\n── Texto del PDF (primeros 5000 chars) ──")
    print(full_text[:5000])
    print("─────────────────────────────────────────\n")

    patterns = [
        # "Tasa de interés (N.M.V) ... X,XXX% E.A."
        re.compile(
            r"[Tt]asa\s+de\s+inter[eé]s\s*\(N\.M\.V\)[\s\S]{0,60}?"
            r"(\d{1,2}[.,]\d{1,4})\s*%\s*E\.A\.",
            re.IGNORECASE,
        ),
        # "N.M.V ... X,XXX% E.A."
        re.compile(
            r"N\.M\.V[\s\S]{0,80}?(\d{1,2}[.,]\d{1,4})\s*%\s*E\.A\.",
            re.IGNORECASE,
        ),
        # Cualquier "X,XXX% E.A." (fallback)
        re.compile(
            r"(\d{1,2}[.,]\d{1,4})\s*%\s*E\.A\.",
            re.IGNORECASE,
        ),
    ]

    for i, pattern in enumerate(patterns, 1):
        m = pattern.search(full_text)
        if m:
            ea = float(m.group(1).replace(",", "."))
            print(f"[PDF] Tasa E.A. encontrada con patrón {i}: {ea}%")
            return ea

    print("[PDF] ⚠️  No se encontró tasa E.A. Líneas con porcentajes:")
    for line in full_text.splitlines():
        if "%" in line:
            print(f"      {line.strip()}")
    return None


# ─────────────────────────────────────────────────────
# PASO 4: Supabase
# ─────────────────────────────────────────────────────
def get_or_create_bank(sb: Client, bank_name: str) -> str:
    res = sb.table("banks").select("id").eq("name", bank_name).execute()
    if res.data:
        bank_id = res.data[0]["id"]
        print(f"[DB] Banco ya existe: '{bank_name}' → {bank_id}")
        return bank_id
    res = sb.table("banks").insert({"name": bank_name}).execute()
    bank_id = res.data[0]["id"]
    print(f"[DB] Banco creado: '{bank_name}' → {bank_id}")
    return bank_id


def upsert_credit_card(sb: Client, card: dict, bank_id: str):
    res = (
        sb.table("credit_cards")
        .select("id")
        .eq("bank_id", bank_id)
        .eq("name", card["name"])
        .execute()
    )
    payload = {
        "bank_id":       bank_id,
        "name":          card["name"],
        "interest_rate": card["interest_rate"],   # TEM numeric(5,2)
        "handling_fee":  card["handling_fee"],
        "benefits":      card["benefits"],
        "requirements":  card["requirements"],
    }
    if res.data:
        sb.table("credit_cards").update(payload).eq("id", res.data[0]["id"]).execute()
        print(f"[DB] Actualizada : {card['name']}")
    else:
        sb.table("credit_cards").insert(payload).execute()
        print(f"[DB] Insertada   : {card['name']}")


# ─────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────
async def main():
    print("=" * 60)
    print(f"  Scraper CMR Falabella  |  headless={HEADLESS}")
    print("=" * 60)

    sb = get_supabase()

    with tempfile.TemporaryDirectory() as tmp_dir:

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=HEADLESS)
            context = await browser.new_context(accept_downloads=True)
            page    = await context.new_page()

            # ── Paso 1: scraping tarjetas ────────────────────────
            cards = await scrape_cards(page)

            # ── Paso 2: URLs de PDFs ─────────────────────────────
            pdf_urls = await get_pdf_urls(page)

            await browser.close()

        # ── Paso 2b + 3: descargar PDFs y extraer tasa ──────────
        print(f"\n[PASO 3] Esperando {DELAY_SECONDS}s antes de descargar PDFs...")
        await asyncio.sleep(DELAY_SECONDS)

        # Cache: evita descargar el mismo PDF dos veces
        # clave = url, valor = TEM calculada (float o None)
        tem_cache: dict[str, float | None] = {}

        def resolve_tem(url: str | None, label: str) -> float | None:
            """Descarga el PDF (si no está en caché) y retorna la TEM."""
            if not url:
                return None
            if url in tem_cache:
                print(f"[PASO 3] {label}: TEM en caché → {tem_cache[url]}%")
                return tem_cache[url]
            dest = os.path.join(tmp_dir, f"pdf-{label}.pdf")
            if not download_pdf(url, dest):
                tem_cache[url] = None
                return None
            ea_val = extract_ea_from_pdf(dest)
            if ea_val is not None:
                tem_val = ea_to_tem(ea_val)
                print(f"[PASO 3] {label} → E.A.: {ea_val}%  →  TEM: {tem_val}%")
            else:
                tem_val = None
                print(f"[PASO 3] {label} → ⚠️  Tasa no encontrada, se guardará como NULL.")
            tem_cache[url] = tem_val
            return tem_val

        tem_clasica = resolve_tem(pdf_urls.get("clasica"), "clasica")
        tem_black   = resolve_tem(pdf_urls.get("black"),   "black")

        # ── Asignar TEM a cada tarjeta ───────────────────────────
        for card in cards:
            if "black" in card["name"].lower():
                card["interest_rate"] = tem_black
            else:
                card["interest_rate"] = tem_clasica

        # ── Paso 4: guardar en Supabase ──────────────────────────
        print("\n[PASO 4] Guardando en Supabase...")
        bank_id = get_or_create_bank(sb, BANK_NAME)
        for card in cards:
            upsert_credit_card(sb, card, bank_id)

        # ── Resumen ──────────────────────────────────────────────
        summary = [
            {
                "banco":                   BANK_NAME,
                "tarjeta":                 c["name"],
                "cuota_manejo_COP":        c["handling_fee"],
                "tasa_EA_%":               tem_to_ea(c["interest_rate"]) if c["interest_rate"] else None,
                "tasa_efectiva_mensual_%": c["interest_rate"],
            }
            for c in cards
        ]
        print("\n── Resumen final ──")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        print("\n✅ Proceso completado.")


if __name__ == "__main__":
    asyncio.run(main())