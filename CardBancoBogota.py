"""
Scraper: Tarjetas de Crédito - Banco de Bogotá
===============================================

Flujo:
  1. Abre bancodebogota.com/personas/tarjetas-de-credito
     → Extrae todas las tarjetas del listado
     → Por cada tarjeta hace clic en "Conoce más"

  2. En la página de detalle extrae:
     - Cuota de manejo → slot "elmt-1-description"
                         Busca monto en texto tipo "*primeros 3 meses, luego $54.990"
                         Si no aparece o dice GRATIS → 0

  3. Tasa de interés → PDF de tasas del mes actual en:
     https://www.bancodebogota.com/tasas-y-tarifas/tasas-2026
     Descarga el primer PDF (mes más reciente), lee la tabla
     "Tarjeta de Crédito" y extrae la columna
     "Tasa de Interés Efectiva Anual" por nombre de producto.

  4. Guarda banco + tarjetas en Supabase (upsert)

.env:
    SUPABASE_URL=...
    SUPABASE_KEY=...
    BANK_NAME_BDB=Banco de Bogotá
    HEADLESS=true
"""

import asyncio
import os
import re
import json
import tempfile

import pdfplumber
from dotenv import load_dotenv
from supabase import create_client, Client
from playwright.async_api import async_playwright, Page

load_dotenv()

# ─────────────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────────────
SUPABASE_URL  = os.getenv("SUPABASE_URL")
SUPABASE_KEY  = os.getenv("SUPABASE_KEY")
BANK_NAME     = os.getenv("BANK_NAME_BDB", "Banco de Bogotá")
HEADLESS      = os.getenv("HEADLESS", "true").lower() != "false"
DELAY_SECONDS = 8

URL_CARDS = "https://www.bancodebogota.com/personas/tarjetas-de-credito"
URL_RATES = "https://www.bancodebogota.com/tasas-y-tarifas/tasas-2026"


# ─────────────────────────────────────────────────────
# Supabase
# ─────────────────────────────────────────────────────
def get_supabase() -> Client:
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise EnvironmentError("Faltan SUPABASE_URL o SUPABASE_KEY en .env")
    return create_client(SUPABASE_URL, SUPABASE_KEY)


# ─────────────────────────────────────────────────────
# TASAS: descarga el PDF del mes más reciente y extrae
# la tabla de Tarjetas de Crédito
# ─────────────────────────────────────────────────────
async def get_rates_from_pdf(page: Page) -> dict:
    """
    Navega a la página de tasas, encuentra el primer link de PDF
    (mes más reciente), lo descarga y parsea la tabla de tarjetas.

    Retorna un dict:
        { "nombre_producto_normalizado": tasa_ea_float, ... }

    Ejemplo:
        { "compras nacionales avances compras internacionales": 28.14 }
    """
    print(f"\n[TASAS] Abriendo: {URL_RATES}")
    await page.goto(URL_RATES, wait_until="domcontentloaded", timeout=90_000)
    await asyncio.sleep(DELAY_SECONDS)

    # ── Encontrar el primer link al PDF del mes más reciente ─────────
    pdf_url = await page.evaluate("""
        () => {
            // Buscar links con href que apunten a documentos de tasas
            const anchors = Array.from(document.querySelectorAll('a[href*="tasas-"]'));
            for (const a of anchors) {
                if (a.href && a.href.includes('/documents/')) {
                    return a.href;
                }
            }
            // Fallback: cualquier link con patrón "tasas-mes-año"
            for (const a of document.querySelectorAll('a')) {
                if (a.href && /tasas-[a-z]+-\d{4}/.test(a.href)) {
                    return a.href;
                }
            }
            return null;
        }
    """)

    if not pdf_url:
        print("[TASAS] ⚠️  No se encontró link al PDF de tasas.")
        return {}

    print(f"[TASAS] PDF encontrado: {pdf_url}")

    # ── Descargar el PDF usando Playwright ──────────────────────────
    pdf_bytes = None

    # Método 1: interceptar descarga
    try:
        async with page.expect_download(timeout=30_000) as download_info:
            await page.evaluate(f"""
                () => {{
                    const a = document.createElement('a');
                    a.href = '{pdf_url}';
                    a.download = 'tasas.pdf';
                    document.body.appendChild(a);
                    a.click();
                    document.body.removeChild(a);
                }}
            """)
        download = await download_info.value
        tmp_path = await download.path()
        if tmp_path:
            with open(tmp_path, "rb") as f:
                pdf_bytes = f.read()
            print(f"[TASAS] PDF descargado via download: {len(pdf_bytes)} bytes")
    except Exception as e:
        print(f"[TASAS] Download interceptado falló ({e}), intentando fetch directo...")

    # Método 2: fetch directo
    if not pdf_bytes:
        try:
            response = await page.request.get(pdf_url)
            pdf_bytes = await response.body()
            print(f"[TASAS] PDF descargado via fetch: {len(pdf_bytes)} bytes")
        except Exception as e:
            print(f"[TASAS] ⚠️  No se pudo descargar el PDF: {e}")
            return {}

    # ── Guardar y parsear ────────────────────────────────────────────
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp.write(pdf_bytes)
        tmp_path = tmp.name

    rates = parse_rates_pdf(tmp_path)
    os.unlink(tmp_path)
    return rates


def parse_rates_pdf(pdf_path: str) -> dict:
    """
    Lee el PDF de tasas de Banco de Bogotá y extrae la sección
    "Tarjeta de Crédito", devolviendo un dict con la tasa EA por producto.

    Estructura esperada en el PDF (tabla):
        PRODUCTO                                        | Tasa MV  | Tasa EA
        -----------------------------------------------------------------------
        TARJETA DE CRÉDITO NEGOCIOS/ELITE NEGOCIOS      |          |
        Compras Nacionales / Avances / Compras Intern.  | 2.088%   | 28.140%
        Pago de Impuestos                               | 1.510%   | 19.698%
        Compra de Cartera                               | Desde... | Desde...
    """
    rates: dict = {}

    try:
        with pdfplumber.open(pdf_path) as pdf:
            in_credit_card_section = False

            for page_num, page in enumerate(pdf.pages):
                text = page.extract_text() or ""

                if "tarjeta de cr" in text.lower():
                    in_credit_card_section = True

                if not in_credit_card_section:
                    continue

                # Intentar extraer tablas con pdfplumber
                tables = page.extract_tables()
                for table in tables:
                    for row in table:
                        if not row:
                            continue

                        cells = [
                            (c or "").replace("\n", " ").strip()
                            for c in row
                        ]

                        if len(cells) < 3:
                            continue

                        product_name = cells[0].lower()
                        if not product_name or "producto" in product_name:
                            continue

                        # Buscar tasa EA en la última columna con %
                        ea_value = None
                        for cell in reversed(cells[1:]):
                            m = re.search(r"(\d{1,3}[.,]\d{2,4})\s*%", cell)
                            if m:
                                ea_value = float(m.group(1).replace(",", "."))
                                break

                        if ea_value is not None:
                            key = normalize_product_name(product_name)
                            rates[key] = ea_value
                            print(f"[TASAS] '{key}' → {ea_value}% EA")

                # Si no hay tablas estructuradas, parsear texto plano
                if not tables and in_credit_card_section:
                    for line in text.split("\n"):
                        percents = re.findall(r"(\d{1,3}[.,]\d{2,4})\s*%", line)
                        if len(percents) >= 2:
                            ea_value = float(percents[-1].replace(",", "."))
                            product_raw = re.split(r"\d{1,3}[.,]\d{2,4}", line)[0].strip()
                            if product_raw:
                                key = normalize_product_name(product_raw)
                                rates[key] = ea_value
                                print(f"[TASAS] (texto) '{key}' → {ea_value}% EA")

    except Exception as e:
        print(f"[TASAS] ⚠️  Error parseando PDF: {e}")

    print(f"[TASAS] Total tasas extraídas: {len(rates)}")
    return rates


def normalize_product_name(name: str) -> str:
    """Normaliza el nombre de producto para hacer match flexible."""
    for a, b in [("á","a"),("é","e"),("í","i"),("ó","o"),("ú","u"),("ñ","n")]:
        name = name.replace(a, b).replace(a.upper(), b)
    name = re.sub(r"[/\-\*]+", " ", name.lower())
    name = re.sub(r"\s+", " ", name).strip()
    return name


def match_card_rate(card_name: str, rates: dict) -> float | None:
    """
    Para tarjetas de crédito, la tasa principal es siempre la fila
    "Compras Nacionales / Avances / Compras Internacionales".
    """
    if not rates:
        return None

    primary_keys = [
        "compras nacionales  avances  compras internacionales",
        "compras nacionales avances compras internacionales",
        "compras nacionales",
    ]
    for key in primary_keys:
        if key in rates:
            return rates[key]

    # Fallback: primera tasa disponible
    for key, val in rates.items():
        if val and val > 0:
            return val

    return None


# ─────────────────────────────────────────────────────
# PASO 1: Página principal → lista de tarjetas con sus links
# ─────────────────────────────────────────────────────
async def get_card_links(page: Page) -> list:
    print(f"\n[PASO 1] Abriendo: {URL_CARDS}")
    await page.goto(URL_CARDS, wait_until="domcontentloaded", timeout=90_000)
    print(f"[PASO 1] Esperando {DELAY_SECONDS}s para que cargue el JS...")
    await asyncio.sleep(DELAY_SECONDS)

    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    await asyncio.sleep(3)
    await page.evaluate("window.scrollTo(0, 0)")
    await asyncio.sleep(2)

    cards = await page.evaluate("""
        () => {
            const results = [];

            const selectors = [
                '.card-product',
                '[class*="tarjeta"]',
                '[class*="card-credit"]',
                '[class*="product-card"]',
                'article[class*="card"]',
                '.l-grid-item',
            ];

            let cards = [];
            for (const sel of selectors) {
                const found = document.querySelectorAll(sel);
                if (found.length > 0) { cards = Array.from(found); break; }
            }

            if (cards.length === 0) {
                document.querySelectorAll('a').forEach(a => {
                    const text = a.innerText?.toLowerCase().trim();
                    if (text === 'conoce más' || text === 'conoce mas' || text.includes('conoce')) {
                        const container = a.closest('article') || a.closest('div[class*="card"]')
                            || a.closest('section') || a.parentElement?.parentElement;
                        if (container && !cards.includes(container)) {
                            cards.push(container);
                        }
                    }
                });
            }

            cards.forEach(card => {
                const name = (
                    card.querySelector('h2, h3, h4, h5, [class*="title"], [class*="name"]')
                    ?.innerText?.replace(/\u200B/g, '').trim()
                ) || '';

                let href = null;
                card.querySelectorAll('a').forEach(a => {
                    const txt = a.innerText?.toLowerCase().trim();
                    if (txt.includes('conoce')) href = a.href;
                });

                if (name || href) results.push({ name, href });
            });

            if (results.length === 0) {
                document.querySelectorAll('a[href*="tarjeta"]').forEach(a => {
                    const name = a.innerText?.replace(/\u200B/g, '').trim();
                    if (name && a.href && !results.find(r => r.href === a.href)) {
                        results.push({ name, href: a.href });
                    }
                });
            }

            return results;
        }
    """)

    cards = [c for c in cards if c.get("name") and c.get("href")]
    seen = set()
    unique = []
    for c in cards:
        if c["href"] not in seen:
            seen.add(c["href"])
            unique.append(c)

    print(f"[PASO 1] Tarjetas encontradas: {len(unique)}")
    for c in unique:
        print(f"         • {c['name']}  →  {c['href']}")

    return unique


# ─────────────────────────────────────────────────────
# PASO 2: Detalle de cada tarjeta
# ─────────────────────────────────────────────────────
async def scrape_card_detail(page: Page, name: str, href: str, rates: dict) -> dict:
    print(f"\n[PASO 2] Navegando a: {href}")
    await page.goto(href, wait_until="domcontentloaded", timeout=90_000)
    print(f"[PASO 2] Esperando {DELAY_SECONDS}s...")
    await asyncio.sleep(DELAY_SECONDS)

    await page.evaluate("window.scrollTo(0, document.body.scrollHeight / 2)")
    await asyncio.sleep(2)

    # ── Cuota de manejo ──────────────────────────────────────────────
    # Lee el slot "elmt-1-description":
    #   "*Los primeros 3 meses, luego $54.990"  → 54990.0
    #   "GRATIS"                                → 0.0
    #   "$45.000"                               → 45000.0
    #   "" / ausente                            → 0.0
    handling_fee_raw = await page.evaluate("""
        () => {
            // Selector principal: slot="elmt-1-description"
            const slotEl = document.querySelector('[slot="elmt-1-description"]');
            if (slotEl) {
                return slotEl.innerText?.replace(/\u200B/g, '').trim() || '';
            }

            // Fallback 1: atributo data-lfr-editable-id
            const desc = document.querySelector(
                '[data-lfr-editable-id="11-feature-description"]'
            );
            if (desc) {
                return desc.innerText?.replace(/\u200B/g, '').trim() || '';
            }

            // Fallback 2: feature-container con texto "cuota de manejo"
            let result = '';
            document.querySelectorAll('.feature-container').forEach(fc => {
                const text = fc.innerText?.replace(/\u200B/g, '').toLowerCase() || '';
                if (text.includes('cuota de manejo') || text.includes('cuota manejo')) {
                    const valueEl = fc.querySelector('.feature-container-value');
                    const descEl  = fc.querySelector('.feature-container-description');
                    result = ((valueEl?.innerText || '') + ' ' + (descEl?.innerText || '')).trim();
                }
            });
            return result;
        }
    """)

    fee_value = parse_handling_fee(handling_fee_raw)
    print(f"[PASO 2] Cuota de manejo raw: '{handling_fee_raw}' → {fee_value}")

    # ── Tasa de interés EA desde el PDF ─────────────────────────────
    interest_rate = match_card_rate(name, rates)
    print(f"[PASO 2] Tasa EA para '{name}': {interest_rate}%")

    # ── Beneficios ───────────────────────────────────────────────────
    benefits_raw = await page.evaluate("""
        () => {
            const items = [];

            const tabSelectors = [
                '[slot*="tab-1-content"]',
                '[slot*="beneficio"]',
                '[data-lfr-editable-id*="tab-description"]:first-of-type',
                '.l-rich-text ul',
            ];

            let found = false;
            for (const sel of tabSelectors) {
                const containers = document.querySelectorAll(sel);
                if (containers.length > 0) {
                    containers.forEach(c => {
                        c.querySelectorAll('li').forEach(li => {
                            const t = li.innerText?.replace(/\u200B/g, '').trim();
                            if (t && t.length > 5) items.push('• ' + t);
                        });
                    });
                    if (items.length > 0) { found = true; break; }
                }
            }

            if (!found) {
                document.querySelectorAll('.l-rich-text').forEach(div => {
                    div.querySelectorAll('li').forEach(li => {
                        const t = li.innerText?.replace(/\u200B/g, '').trim();
                        if (t && t.length > 5 && !items.includes('• ' + t)) {
                            items.push('• ' + t);
                        }
                    });
                });
            }

            return items;
        }
    """)
    benefits_text = "\n".join(benefits_raw)
    print(f"[PASO 2] Beneficios: {len(benefits_raw)}")
    for b in benefits_raw[:5]:
        print(f"         {b[:80]}{'...' if len(b) > 80 else ''}")

    # ── Requisitos ───────────────────────────────────────────────────
    requirements_raw = await page.evaluate("""
        () => {
            const items = [];

            const reqSelectors = [
                '[slot="tab-3-content"]',
                '[slot*="tab-3"]',
                '[slot*="requisito"]',
                '[data-lfr-editable-id*="tab-description"]:nth-of-type(3)',
            ];

            let container = null;
            for (const sel of reqSelectors) {
                container = document.querySelector(sel);
                if (container) break;
            }

            if (!container) {
                document.querySelectorAll('.l-rich-text').forEach(div => {
                    if (div.innerText?.toLowerCase().includes('solicitud digital')
                        || div.innerText?.toLowerCase().includes('asalariados')) {
                        container = div;
                    }
                });
            }

            if (container) {
                container.querySelectorAll('p, li').forEach(el => {
                    const t = el.innerText?.replace(/\u200B/g, '').replace(/&nbsp;/g, ' ').trim();
                    if (t && t.length > 5
                        && !t.startsWith('http')
                        && !t.toLowerCase().includes('formularios')
                        && !t.toLowerCase().includes('pagaré')
                        && !t.toLowerCase().includes('reglamento')
                        && !t.toLowerCase().includes('solicitud de servicio')) {
                        items.push(el.tagName === 'LI' ? '• ' + t : t);
                    }
                });
            }

            return items;
        }
    """)
    requirements_text = "\n".join(requirements_raw)
    print(f"[PASO 2] Requisitos: {len(requirements_raw)}")
    for r in requirements_raw[:4]:
        print(f"         {r[:80]}{'...' if len(r) > 80 else ''}")

    return {
        "name":          name,
        "handling_fee":  fee_value,
        "interest_rate": interest_rate,
        "benefits":      benefits_text,
        "requirements":  requirements_text,
    }


def parse_handling_fee(raw_text: str) -> float:
    """
    Extrae el monto de cuota de manejo del texto del slot.

    Casos manejados:
      "*Los primeros 3 meses, luego $54.990"  → 54990.0
      "GRATIS" / "Gratis"                     → 0.0
      "$45.000"                               → 45000.0
      ""  / None                              → 0.0
    """
    if not raw_text:
        return 0.0

    text_lower = raw_text.lower()

    if "gratis" in text_lower:
        return 0.0

    # Caso "luego $X" → precio real después de la promo
    m = re.search(r"luego\s*\$\s*([\d.,]+)", text_lower)
    if m:
        return _parse_cop(m.group(1))

    # Cualquier "$X"
    m = re.search(r"\$\s*([\d.,]+)", raw_text)
    if m:
        return _parse_cop(m.group(1))

    return 0.0


def _parse_cop(amount_str: str) -> float:
    """
    Convierte string de pesos colombianos a float.
    "54.990" → 54990.0  |  "54,990" → 54990.0  |  "54990" → 54990.0
    Colombia usa punto como separador de miles.
    """
    cleaned = amount_str.replace(".", "").replace(",", "")
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


# ─────────────────────────────────────────────────────
# Orquestación principal
# ─────────────────────────────────────────────────────
async def scrape_all_cards(page: Page) -> list:
    # 1. Obtener tasas del PDF primero
    rates = await get_rates_from_pdf(page)

    # 2. Obtener links de tarjetas
    cards_meta = await get_card_links(page)

    if not cards_meta:
        print("\n[PASO 1] ⚠️  No se encontraron links directos.")
        print("[PASO 1] Intentando método por clic en 'Conoce más'...")
        cards_meta = await get_cards_by_click(page)

    results = []
    for meta in cards_meta:
        href = meta.get("href")
        name = meta.get("name", "Sin nombre")

        if not href:
            print(f"[PASO 2] ⚠️  Sin href para '{name}', saltando.")
            continue

        try:
            detail = await scrape_card_detail(page, name, href, rates)
            results.append(detail)
        except Exception as e:
            print(f"[PASO 2] ⚠️  Error en '{name}': {e}")
            continue

    return results


async def get_cards_by_click(page: Page) -> list:
    """Fallback: recolecta links 'Conoce más' desde la página principal."""
    if URL_CARDS not in page.url:
        await page.goto(URL_CARDS, wait_until="domcontentloaded", timeout=90_000)
        await asyncio.sleep(DELAY_SECONDS)

    links = await page.evaluate("""
        () => {
            const results = [];
            document.querySelectorAll('a').forEach(a => {
                const txt = a.innerText?.toLowerCase().trim();
                if (txt === 'conoce más' || txt === 'conoce mas'
                    || txt === 'ver más' || txt === 'ver mas') {
                    let name = '';
                    let parent = a.parentElement;
                    for (let i = 0; i < 6 && parent; i++) {
                        const heading = parent.querySelector('h2, h3, h4, h5');
                        if (heading) { name = heading.innerText?.replace(/\u200B/g, '').trim(); break; }
                        parent = parent.parentElement;
                    }
                    if (a.href && a.href !== window.location.href) {
                        results.push({ name: name || a.href, href: a.href });
                    }
                }
            });
            return results;
        }
    """)

    seen = set()
    unique = []
    for c in links:
        if c["href"] not in seen:
            seen.add(c["href"])
            unique.append(c)

    print(f"[PASO 1] Links 'Conoce más' encontrados: {len(unique)}")
    for c in unique:
        print(f"         • {c['name']}  →  {c['href']}")

    return unique


# ─────────────────────────────────────────────────────
# Supabase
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
        "interest_rate": card["interest_rate"],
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
    print(f"  Scraper Banco de Bogotá  |  headless={HEADLESS}")
    print("=" * 60)

    sb = get_supabase()

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=HEADLESS)
        context = await browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        )
        page = await context.new_page()

        cards = await scrape_all_cards(page)
        await browser.close()

    print(f"\n[INFO] Total tarjetas procesadas: {len(cards)}")

    print("\n[DB] Guardando en Supabase...")
    bank_id = get_or_create_bank(sb, BANK_NAME)
    for card in cards:
        upsert_credit_card(sb, card, bank_id)

    summary = [
        {
            "banco":                   BANK_NAME,
            "tarjeta":                 c["name"],
            "cuota_manejo_COP":        c["handling_fee"],
            "tasa_efectiva_anual_%":   c["interest_rate"],
            "beneficios_count":        len(c["benefits"].splitlines()) if c["benefits"] else 0,
            "requisitos_count":        len(c["requirements"].splitlines()) if c["requirements"] else 0,
        }
        for c in cards
    ]
    print("\n── Resumen final ──")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("\n✅ Proceso completado.")


if __name__ == "__main__":
    asyncio.run(main())