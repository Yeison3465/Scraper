"""
Scraper: Tarjetas de Crédito - Bancolombia
===========================================

Flujo:
  1. Abre bancolombia.com/personas/productos/tarjetas-credito
     → Extrae todas las tarjetas del grid [data-testid="ml-comparative-card"]
     → Por cada tarjeta hace clic en el botón de detalle (arrow-right)

  2. En la página de detalle de cada tarjeta extrae:
     - Beneficios   → .cbc-flip-card__front-title + .cbc-lip-card__back-description
     - Requisitos   → sección "Lo que necesitas para pedirla" → cbc-contextual-item__vertical h6
     - Cuota manejo → cbc-contextual-item con ícono "redo-money" → párrafo de valor
     - Tasa mensual → párrafo con porcentaje cerca de "mensual" o "tasa"
                      (ya viene como efectiva mensual, no se convierte)

  3. Guarda banco + tarjetas en Supabase (upsert)

.env:
    SUPABASE_URL=...
    SUPABASE_KEY=...
    BANK_NAME=bancolombia          ← nombre en DB
    HEADLESS=false
"""

import asyncio
import os
import re
import json

from dotenv import load_dotenv
from supabase import create_client, Client
from playwright.async_api import async_playwright, Page

load_dotenv()

# ─────────────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────────────
SUPABASE_URL  = os.getenv("SUPABASE_URL")
SUPABASE_KEY  = os.getenv("SUPABASE_KEY")
BANK_NAME     = os.getenv("BANK_NAME", "Bancolombia")
HEADLESS      = os.getenv("HEADLESS", "true").lower() != "false"
DELAY_SECONDS = 6

URL_CARDS = (
    "https://www.bancolombia.com/personas/productos/tarjetas-credito"
    "?utm_medium=organic&utm_source=redirect&utm_campaign=tarjetas-credito"
)


# ─────────────────────────────────────────────────────
# Supabase
# ─────────────────────────────────────────────────────
def get_supabase() -> Client:
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise EnvironmentError("Faltan SUPABASE_URL o SUPABASE_KEY en .env")
    return create_client(SUPABASE_URL, SUPABASE_KEY)


# ─────────────────────────────────────────────────────
# PASO 1: Página principal → lista de tarjetas
# ─────────────────────────────────────────────────────
async def get_card_links(page: Page) -> list[dict]:
    """
    Abre la página principal y extrae nombre + href de cada tarjeta.
    Selector: [data-testid="ml-comparative-card"] → h4 (nombre)
              botón arrow-right → href de la página de detalle
    """
    print(f"\n[PASO 1] Abriendo: {URL_CARDS}")
    await page.goto(URL_CARDS, wait_until="networkidle", timeout=60_000)
    print(f"[PASO 1] Esperando {DELAY_SECONDS}s...")
    await asyncio.sleep(DELAY_SECONDS)

    # Esperar que cargue el grid de tarjetas
    await page.wait_for_selector('[data-testid="ml-comparative-card"]', timeout=20_000)

    cards = await page.evaluate("""
        () => {
            const results = [];
            document.querySelectorAll('[data-testid="ml-comparative-card"]').forEach(card => {
                // Nombre: h4 dentro de la tarjeta
                const name = card.querySelector('h4')?.innerText
                    ?.replace(/\\u200B/g, '').trim() || '';

                // Descripción corta: párrafo en ml-card-main-rich-text
                const desc = card.querySelector('[data-testid="ml-card-main-rich-text"] p')
                    ?.innerText?.replace(/\\u200B/g, '').trim() || '';

                // Beneficios rápidos: los 2 contextual-items de la tarjeta
                const benefits = [];
                card.querySelectorAll('[data-testid="contextual-item-description"] p').forEach(p => {
                    const t = p.innerText?.replace(/\\u200B/g, '').trim();
                    if (t) benefits.push(t);
                });

                // Tag promo si existe (ej: "Cuota $0 por 5 meses")
                const tag = card.querySelector('[data-testid="ml-tag-label"]')
                    ?.innerText?.trim() || null;

                // Href del botón de detalle (arrow-right button)
                // En Bancolombia el botón navega a la página de detalle
                // buscamos el link <a> dentro del footer del card
                const linkEl = card.querySelector('.cbc-footer-button a');
                const href   = linkEl ? linkEl.href : null;

                if (name) results.push({ name, desc, benefits, tag, href });
            });
            return results;
        }
    """)

    print(f"[PASO 1] Tarjetas detectadas en listado: {len(cards)}")
    for c in cards:
        print(f"         • {c['name']}  →  {c['href'] or 'sin link directo'}")

    return cards


# ─────────────────────────────────────────────────────
# PASO 2: Detalle de cada tarjeta
# ─────────────────────────────────────────────────────
async def scrape_card_detail(page: Page, name: str, href: str) -> dict:
    """
    Navega a la página de detalle y extrae:
      - handling_fee  → artículo con ícono "redo-money"
      - interest_rate → párrafo con % mensual (ya es TEM, no se convierte)
      - benefits      → flip-cards (título + descripción)
      - requirements  → sección "Lo que necesitas" → items verticales h6
    """
    print(f"\n[PASO 2] Navegando a: {href}")
    await page.goto(href, wait_until="networkidle", timeout=60_000)
    print(f"[PASO 2] Esperando {DELAY_SECONDS}s...")
    await asyncio.sleep(DELAY_SECONDS)

    # ── Cuota de manejo ─────────────────────────────────────────────
    # Artículo con ícono "redo-money" → párrafo con el valor
    handling_fee_raw = await page.evaluate("""
        () => {
            // Buscar el artículo que contiene el ícono redo-money
            let fee = null;
            document.querySelectorAll('[data-testid="contextual-item"]').forEach(item => {
                const icon = item.querySelector('em[aria-label]');
                const label = icon ? icon.getAttribute('aria-label') : '';
                if (label.toLowerCase().includes('redo') || label.toLowerCase().includes('peso')) {
                    const p = item.querySelector('[data-testid="contextual-item-description"] p');
                    if (p) fee = p.innerText?.replace(/\\u200B/g, '').trim();
                }
            });
            // Fallback: buscar h6 "Cuota de manejo" y tomar el p siguiente
            if (!fee) {
                document.querySelectorAll('[data-testid="contextual-item-title"]').forEach(h6 => {
                    if (h6.innerText?.toLowerCase().includes('cuota de manejo')) {
                        const p = h6.closest('[data-testid="contextual-item"]')
                                   ?.querySelector('[data-testid="contextual-item-description"] p');
                        if (p) fee = p.innerText?.replace(/\\u200B/g, '').trim();
                    }
                });
            }
            return fee;
        }
    """)

    # Extraer número de la cuota (ej: "$9.900 mensuales" → 9900.0)
    handling_fee = None
    if handling_fee_raw:
        fee_match = re.search(r"\$([\d.,]+)", handling_fee_raw)
        if fee_match:
            handling_fee = float(fee_match.group(1).replace(".", "").replace(",", ""))
    print(f"[PASO 2] Cuota raw: '{handling_fee_raw}' → ${handling_fee:,.0f}" if handling_fee else f"[PASO 2] Cuota: no encontrada (raw: {handling_fee_raw})")

    # ── Tasa efectiva mensual ─────────────────────────────────────────
    # Ya viene como TEM (ej: "2,0849%"), solo extraer el número
    interest_rate_raw = await page.evaluate("""
        () => {
            let rate = null;
            // Buscar artículo/sección con texto "tasa" o "interés"
            document.querySelectorAll('[data-testid="contextual-item"]').forEach(item => {
                const title = item.querySelector('[data-testid="contextual-item-title"]')?.innerText?.toLowerCase() || '';
                const desc  = item.querySelector('[data-testid="contextual-item-description"]')?.innerText?.toLowerCase() || '';
                if (title.includes('tasa') || title.includes('inter') || desc.includes('mensual') && desc.includes('%')) {
                    const p = item.querySelector('[data-testid="contextual-item-description"] p');
                    if (p) rate = p.innerText?.replace(/\\u200B/g, '').trim();
                }
            });
            // Fallback: buscar cualquier párrafo con formato "X,XXXX%"
            if (!rate) {
                document.querySelectorAll('p').forEach(p => {
                    const t = p.innerText?.trim();
                    if (/^\\d{1,2}[,.]\\d{2,4}%$/.test(t)) rate = t;
                });
            }
            return rate;
        }
    """)

    interest_rate = None
    if interest_rate_raw:
        rate_match = re.search(r"(\d{1,2}[.,]\d{2,4})", interest_rate_raw)
        if rate_match:
            interest_rate = float(rate_match.group(1).replace(",", "."))
    print(f"[PASO 2] Tasa raw: '{interest_rate_raw}' → {interest_rate}%" if interest_rate else f"[PASO 2] Tasa: no encontrada (raw: {interest_rate_raw})")

    # ── Beneficios (flip cards) ───────────────────────────────────────
    # .cbc-flip-card__front-title + .cbc-lip-card__back-description
    benefits_raw = await page.evaluate("""
        () => {
            const items = [];
            document.querySelectorAll('[data-testid="ml-flip-card"]').forEach(card => {
                const title = card.querySelector('.cbc-flip-card__front-title')
                    ?.innerText?.replace(/\\u200B/g, '').trim();
                const desc  = card.querySelector('.cbc-lip-card__back-description')
                    ?.innerText?.replace(/\\u200B/g, '').trim();
                if (title) items.push(desc ? `${title}: ${desc}` : title);
            });
            return items;
        }
    """)
    benefits_text = "\n".join(benefits_raw)
    print(f"[PASO 2] Beneficios (flip-cards): {len(benefits_raw)}")
    for b in benefits_raw:
        print(f"         • {b[:80]}{'...' if len(b) > 80 else ''}")

    # ── Requisitos ───────────────────────────────────────────────────
    # Sección "Lo que necesitas para pedirla"
    # Selector: h2 con ese texto → items cbc-contextual-item__vertical → h6
    requirements_raw = await page.evaluate("""
        () => {
            const items = [];

            // Buscar la sección por su heading
            let section = null;
            document.querySelectorAll('h2').forEach(h2 => {
                if (h2.innerText?.toLowerCase().includes('necesitas')) {
                    section = h2.closest('section') || h2.closest('[class*="bc-flex"]');
                }
            });

            const scope = section || document;
            scope.querySelectorAll('[data-testid="contextual-item"]').forEach(item => {
                // Solo items verticales (requisitos) — tienen justify-content-center
                const isVertical = item.classList.contains('cbc-contextual-item__vertical')
                    || item.className.includes('vertical');
                if (!isVertical) return;

                const title = item.querySelector('[data-testid="contextual-item-title"]')
                    ?.innerText?.replace(/\\u200B/g, '').trim();
                const desc  = item.querySelector('[data-testid="contextual-item-description"] p')
                    ?.innerText?.replace(/\\u200B/g, '').trim();

                if (title) items.push('• ' + title + (desc ? ': ' + desc : ''));
            });

            return items;
        }
    """)
    requirements_text = "\n".join(requirements_raw)
    print(f"[PASO 2] Requisitos: {len(requirements_raw)}")
    for r in requirements_raw:
        print(f"         {r[:80]}")

    return {
        "name":          name,
        "handling_fee":  handling_fee,
        "interest_rate": interest_rate,
        "benefits":      benefits_text,
        "requirements":  requirements_text,
    }


# ─────────────────────────────────────────────────────
# PASO 1+2 combinado: clic en botón de cada tarjeta
# ─────────────────────────────────────────────────────
async def scrape_all_cards(page: Page) -> list[dict]:
    """
    Estrategia:
      A) Si la tarjeta tiene href directo → navega directamente
      B) Si no → hace clic en el botón arrow-right y espera navegación
    """
    cards_meta = await get_card_links(page)
    results    = []

    for meta in cards_meta:
        href = meta.get("href")
        name = meta["name"]

        if not href:
            # Intentar clic en el botón de detalle
            print(f"\n[PASO 2] Sin href directo para '{name}', buscando botón...")
            try:
                # Volver a la página principal si no estamos en ella
                if URL_CARDS not in page.url:
                    await page.goto(URL_CARDS, wait_until="networkidle", timeout=60_000)
                    await asyncio.sleep(DELAY_SECONDS)

                # Buscar la tarjeta por nombre y hacer clic en su botón
                clicked = await page.evaluate(f"""
                    () => {{
                        const cards = document.querySelectorAll('[data-testid="ml-comparative-card"]');
                        for (const card of cards) {{
                            const h4 = card.querySelector('h4');
                            if (h4 && h4.innerText.replace(/\\u200B/g, '').trim() === {json.dumps(name)}) {{
                                const btn = card.querySelector('button[data-testid=""]');
                                if (btn) {{ btn.click(); return true; }}
                                const link = card.querySelector('a');
                                if (link) {{ link.click(); return true; }}
                            }}
                        }}
                        return false;
                    }}
                """)

                if clicked:
                    await page.wait_for_load_state("networkidle", timeout=30_000)
                    await asyncio.sleep(DELAY_SECONDS)
                    href = page.url
                else:
                    print(f"[PASO 2] ⚠️  No se pudo navegar a '{name}', saltando.")
                    continue
            except Exception as e:
                print(f"[PASO 2] ⚠️  Error al hacer clic: {e}")
                continue

        detail = await scrape_card_detail(page, name, href)
        results.append(detail)

    return results


# ─────────────────────────────────────────────────────
# Supabase: banco y tarjetas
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
        "interest_rate": card["interest_rate"],  # TEM (ya viene mensual)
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
    print(f"  Scraper Bancolombia Tarjetas  |  headless={HEADLESS}")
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

        # ── Scraping completo ────────────────────────────────────
        cards = await scrape_all_cards(page)

        await browser.close()

    print(f"\n[INFO] Total tarjetas procesadas: {len(cards)}")

    # ── Guardar en Supabase ──────────────────────────────────────
    print("\n[DB] Guardando en Supabase...")
    bank_id = get_or_create_bank(sb, BANK_NAME)
    for card in cards:
        upsert_credit_card(sb, card, bank_id)

    # ── Resumen ──────────────────────────────────────────────────
    summary = [
        {
            "banco":                   BANK_NAME,
            "tarjeta":                 c["name"],
            "cuota_manejo_COP":        c["handling_fee"],
            "tasa_efectiva_mensual_%": c["interest_rate"],
        }
        for c in cards
    ]
    print("\n── Resumen final ──")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("\n✅ Proceso completado.")


if __name__ == "__main__":
    asyncio.run(main())