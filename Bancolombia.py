import os
import re

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright
from supabase import create_client

load_dotenv()

# ===============================
# CONEXION SUPABASE
# ===============================
def get_env(name, default=None, required=False):
    value = os.getenv(name, default)
    if required and (value is None or str(value).strip() == ""):
        raise RuntimeError(f"Falta la variable de entorno requerida: {name}")
    return value

SUPABASE_URL = get_env("SUPABASE_URL", os.getenv("VITE_SUPABASE_URL"), required=True)
SUPABASE_KEY = get_env(
    "SUPABASE_KEY",
    os.getenv("SUPABASE_ANON_KEY") or os.getenv("VITE_SUPABASE_ANON_KEY"),
    required=True,
)

supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

# ===============================
# CONFIG
# ===============================
URL = get_env(
    "SCRAPE_URL",
    "https://www.bancolombia.com/personas/productos/inversiones/inversion-virtual",
)

BANK_NAME = get_env("BANK_NAME", "")
CDT_NAME  = get_env("CDT_NAME", "")
HEADLESS  = get_env("HEADLESS", "true").lower() == "true"
CDT_TYPE  = get_env("CDT_TYPE", "fisico")

# ===============================
# RESOLVER ENTIDADES
# ===============================
def resolver_bank_id():
    if not BANK_NAME:
        raise RuntimeError("Configura BANK_NAME para crear/buscar el banco.")

    print("Buscando banco en Supabase...")
    response = supabase.table("banks").select("id").eq("name", BANK_NAME).limit(1).execute()
    if response.data:
        return response.data[0]["id"]

    print("Banco no encontrado, creando...")
    created = supabase.table("banks").insert({"name": BANK_NAME}).execute()
    if created.data:
        return created.data[0]["id"]
    raise RuntimeError("No se pudo crear el banco en Supabase. Revisa RLS y la clave.")


def resolver_cdt_id(bank_id, min_amount, max_amount):
    if not CDT_NAME:
        raise RuntimeError("Configura CDT_NAME para crear/buscar el CDT.")

    print(f"Buscando CDT {CDT_NAME} con rango {min_amount}-{max_amount}...")
    response = (
        supabase.table("cdts")
        .select("id")
        .eq("bank_id", bank_id)
        .eq("name", CDT_NAME)
        .eq("min_amount", min_amount)
        .eq("max_amount", max_amount)
        .limit(1)
        .execute()
    )
    if response.data:
        return response.data[0]["id"]

    print("CDT no encontrado, creando...")
    created = (
        supabase.table("cdts")
        .insert(
            {
                "bank_id": bank_id,
                "name": CDT_NAME,
                "min_amount": min_amount,
                "max_amount": max_amount,
                "type": CDT_TYPE,
            }
        )
        .execute()
    )
    if created.data:
        return created.data[0]["id"]
    raise RuntimeError("No se pudo crear el CDT en Supabase. Revisa RLS y la clave.")


def upsert_cdt_rate(row):
    lookup = (
        supabase.table("cdt_rates")
        .select("id")
        .eq("cdt_id", row["cdt_id"])
        .eq("min_days", row["min_days"])
        .eq("max_days", row["max_days"])
        .limit(1)
        .execute()
    )

    if lookup.data:
        rate_id = lookup.data[0]["id"]
        response = (
            supabase.table("cdt_rates")
            .update({"interest_rate": row["interest_rate"]})
            .eq("id", rate_id)
            .execute()
        )
    else:
        response = supabase.table("cdt_rates").insert(row).execute()

    if response.data is None:
        raise RuntimeError("No se pudo insertar/actualizar en Supabase. Revisa RLS y la clave.")


# ===============================
# FUNCIONES AUXILIARES
# ===============================

def limpiar_porcentaje(txt):
    txt = txt.replace("%", "").replace(",", ".").strip()
    return float(txt)


def extraer_rango_dias(texto):
    nums = re.findall(r"\d+", texto)
    if len(nums) < 2:
        return None
    return int(nums[0]), int(nums[1])


def ajustar_monto_maximo(valor, texto_origen):
    max_permitido = 10**10 - 1
    if valor >= 10**10:
        print(
            "Monto fuera de rango para numeric(13,2), "
            f"ajustando {valor} a {max_permitido}. Texto: {texto_origen}"
        )
        return max_permitido
    return valor


def extraer_rango_monto(texto):
    nums = re.findall(r"\d+", texto.replace(".", "").replace(",", ""))
    if len(nums) == 1:
        valor = int(nums[0])
        valor = ajustar_monto_maximo(valor, texto)
        return valor, valor
    if len(nums) >= 2:
        min_val = int(nums[0])
        max_val = int(nums[1])
        min_val = ajustar_monto_maximo(min_val, texto)
        max_val = ajustar_monto_maximo(max_val, texto)
        return min_val, max_val
    return None


# ===============================
# SCRAPING DE UNA TAB
# ===============================
def scrape_tab(page, bank_id):
    """Extrae todas las filas de la tabla visible actualmente."""
    rows = []

    page.wait_for_timeout(2000)
    page.wait_for_selector("table", timeout=60000)

    # Headers de días (columnas)
    headers = page.locator("thead th p").all_inner_texts()
    rangos = []
    for h in headers:
        if "-" in h:
            rango = extraer_rango_dias(h)
            if rango:
                rangos.append(rango)

    print("  Rangos de días:", rangos)

    # Filas de montos
    filas = page.locator("tbody tr").all()
    for fila in filas:
        celdas = fila.locator("td p").all_inner_texts()
        if len(celdas) < 2:
            continue

        monto = celdas[0]
        print(f"  RAW monto: {repr(monto)}")
        rango_monto = extraer_rango_monto(monto)
        if not rango_monto:
            continue

        amount_min, amount_max = rango_monto
        cdt_id = resolver_cdt_id(bank_id, amount_min, amount_max)
        page.wait_for_timeout(1000)

        tasas = celdas[1:]
        print(f"  Monto: {monto} → [{amount_min} - {amount_max}]")

        for i, tasa in enumerate(tasas):
            if i >= len(rangos):
                break
            days_min, days_max = rangos[i]
            annual_rate = limpiar_porcentaje(tasa)
            print(f"    {days_min}-{days_max} días: {annual_rate}%")

            rows.append({
                "cdt_id": cdt_id,
                "min_days": days_min,
                "max_days": days_max,
                "interest_rate": annual_rate,
            })

    return rows


# ===============================
# SCRAPING PRINCIPAL
# ===============================
all_rows = []
bank_id  = resolver_bank_id()

with sync_playwright() as p:
    browser = p.chromium.launch(headless=HEADLESS)

    # Contexto con user-agent real y timeouts extendidos
    context = browser.new_context(
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    )
    context.set_default_timeout(60000)  # 60 s para todos los selectores

    page = context.new_page()
    print("Abriendo página...")

    # ✅ FIX: usar domcontentloaded en lugar de networkidle
    #    networkidle nunca se alcanza en páginas con analytics/chat/polling continuos.
    page.goto(URL, wait_until="domcontentloaded", timeout=60000)

    # Espera extra para que el JS renderice las tabs y las tablas
    page.wait_for_timeout(5000)

    # Buscar todos los tabs disponibles
    tabs = page.locator("ul.bc-tabs li[role='tab']").all()
    print(f"\nTabs encontradas: {len(tabs)}")

    for i, tab in enumerate(tabs):
        tab_name = tab.inner_text().strip()
        print(f"\n{'='*40}")
        print(f"Procesando tab {i+1}: {tab_name}")
        print(f"{'='*40}")

        # Click en la tab
        tab.click()
        page.wait_for_timeout(2000)

        # Scrape de la tabla visible
        rows = scrape_tab(page, bank_id)
        all_rows.extend(rows)
        print(f"  → {len(rows)} registros extraídos")

    browser.close()

# ===============================
# GUARDAR EN SUPABASE
# ===============================
print(f"\nGuardando {len(all_rows)} registros en Supabase...")
for row in all_rows:
    upsert_cdt_rate(row)

print("\n✅ Datos guardados correctamente")