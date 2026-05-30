import os
import re
import time
import random
from urllib.parse import urlparse

import pandas as pd
import pdfplumber
from playwright.sync_api import sync_playwright
from supabase import create_client
from dotenv import load_dotenv

load_dotenv()

START_URL = "https://www.bancodebogota.com/tasas-y-tarifas"
PDF_DIR    = "data/pdf"
XLSX_TRAD  = "data/bogota_cdt_tradicional.xlsx"
XLSX_DIG   = "data/bogota_cdt_digital.xlsx"

SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
BANK_NAME    = "Banco de Bogotá"


# ── helpers de navegación ──────────────────────────────────────────────────

def pausa(min_s=3, max_s=4):
    time.sleep(random.uniform(min_s, max_s))

def mover_mouse(page):
    page.mouse.move(random.randint(100, 1200), random.randint(100, 700),
                    steps=random.randint(15, 30))
    pausa()

def scroll_humano(page):
    for _ in range(random.randint(2, 4)):
        page.mouse.wheel(0, random.randint(200, 600))
        pausa()

def click_humano(locator):
    box = locator.bounding_box()
    if box:
        locator.page.mouse.move(
            box["x"] + box["width"] / 2,
            box["y"] + box["height"] / 2,
            steps=25,
        )
        pausa()
        locator.click()
        pausa()


# ── descarga del PDF ───────────────────────────────────────────────────────

def _nombre_pdf_desde_url(url: str) -> str:
    nombre = os.path.basename(urlparse(url).path)
    if not nombre:
        return "tasas_bogota.pdf"
    return nombre if nombre.lower().endswith(".pdf") else f"{nombre}.pdf"


def descargar_pdf_desde_url(context, url: str, timeout_ms: int = 20_000) -> str | None:
    if not url:
        return None
    os.makedirs(PDF_DIR, exist_ok=True)
    try:
        resp = context.request.get(url, timeout=timeout_ms)
    except Exception:
        return None
    if not resp.ok:
        return None
    ct = resp.headers.get("content-type", "")
    if "application/pdf" not in ct and not url.lower().endswith(".pdf"):
        return None
    ruta = os.path.join(PDF_DIR, _nombre_pdf_desde_url(url))
    with open(ruta, "wb") as f:
        f.write(resp.body())
    print(f"✅ PDF descargado: {ruta}")
    return ruta


def descargar_pdf_por_respuesta(page, timeout_s: int = 20) -> str:
    os.makedirs(PDF_DIR, exist_ok=True)
    capturado = {"resp": None}

    def on_response(resp):
        if capturado["resp"] is None and "application/pdf" in resp.headers.get("content-type", ""):
            capturado["resp"] = resp

    page.on("response", on_response)
    for _ in range(int(timeout_s / 0.5)):
        if capturado["resp"]:
            break
        time.sleep(0.5)

    resp = capturado["resp"]
    if resp is None:
        raise RuntimeError("No se detectó respuesta PDF.")
    ruta = os.path.join(PDF_DIR, _nombre_pdf_desde_url(resp.url))
    with open(ruta, "wb") as f:
        f.write(resp.body())
    print(f"✅ PDF descargado: {ruta}")
    return ruta


def descargar_pdf_por_boton(page) -> str:
    os.makedirs(PDF_DIR, exist_ok=True)
    selectores = [
        "cr-icon-button#download",
        "button[aria-label='Download']",
        "button[aria-label='Descargar']",
        "button[title='Download']",
        "button[title='Descargar']",
    ]
    for sel in selectores:
        try:
            with page.expect_download(timeout=12_000) as dl_info:
                page.locator(sel).first.click()
            dl = dl_info.value
            ruta = os.path.join(PDF_DIR, dl.suggested_filename or "tasas_bogota.pdf")
            dl.save_as(ruta)
            print(f"✅ PDF descargado: {ruta}")
            return ruta
        except Exception:
            continue
    raise RuntimeError("No se pudo descargar el PDF desde el visor.")


def obtener_pdf() -> str:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False, slow_mo=100)
        context = browser.new_context(viewport={"width": 1366, "height": 900})
        page = context.new_page()

        print("1. Abriendo página…")
        page.goto(START_URL, wait_until="domcontentloaded")
        pausa()
        mover_mouse(page)
        scroll_humano(page)

        print("2. Click en Tasas 2026…")
        tasas_2026 = page.locator("a:has-text('Tasas 2026')").first
        tasas_2026.wait_for()
        click_humano(tasas_2026)
        pausa()
        mover_mouse(page)
        scroll_humano(page)

        print("3. Descargando PDF…")
        pdf_link = page.locator("a[target='_blank']").first
        pdf_link.wait_for()
        pdf_url = pdf_link.get_attribute("href")

        ruta_pdf = descargar_pdf_desde_url(context, pdf_url)

        if ruta_pdf is None:
            with context.expect_page() as nueva_pagina_info:
                click_humano(pdf_link)
            nueva_pagina = nueva_pagina_info.value
            nueva_pagina.wait_for_load_state("networkidle")
            pausa(4, 6)
            try:
                ruta_pdf = descargar_pdf_por_respuesta(nueva_pagina)
            except Exception:
                ruta_pdf = descargar_pdf_por_boton(nueva_pagina)

        browser.close()
    return ruta_pdf


# ── utilidades de parsing ──────────────────────────────────────────────────

def limpiar_tasa(t: str) -> str:
    t = t.strip()
    t = re.sub(r'[*xX×\?@#º°oO](?=\s|$)', '%', t)
    t = re.sub(r'(?<=[0-9])[Ss](?=[0-9%]|$)', '5', t)
    t = re.sub(r'(?<=[0-9])[lI](?=[0-9])', '1', t)
    t = re.sub(r',(?=[0-9])', '.', t)
    t = re.sub(r'[_~`\'"^!]', '', t)
    t = re.sub(r'\.{2,}', '.', t)
    if re.match(r'^\d{1,2}\.\d{1,2}$', t):
        t += '%'
    return t.strip()


def es_tasa(t: str) -> bool:
    return bool(re.match(r'^\d{1,2}[.,]\d{1,2}%?$', limpiar_tasa(str(t or ""))))


def es_plazo(t: str) -> bool:
    return bool(re.search(r'\d{2,3}\s*[-–]\s*\d{2,3}', str(t or "")))


def detectar_tipo_cdt(texto: str) -> str | None:
    t = str(texto or "").strip()
    if re.search(r'CDT.*Digital', t, re.IGNORECASE):
        return "CDT Digital"
    if re.search(r'CDT.*(Tradicional|Fácil|Físico|Desmaterializado)', t, re.IGNORECASE):
        return "CDT Tradicional"
    if re.search(r'CDT', t, re.IGNORECASE) and len(t) < 120:
        return "CDT"
    return None


def _plazo_inicio(label: str) -> int:
    m = re.search(r'(\d+)', str(label))
    return int(m.group(1)) if m else 0


def _normalizar_plazo(texto: str) -> str:
    t = re.sub(r'\s*(dias?|Tasa\s*EA|EA)\s*', ' ', texto, flags=re.IGNORECASE)
    t = re.sub(r'\s*[-–]\s*', '-', t)
    return t.strip()


def _normalizar_rango_inversion(rango: str) -> str:
    t = re.sub(r'\s+', ' ', str(rango or '').strip())
    t = re.sub(r'^de\s+', 'De ', t, flags=re.IGNORECASE)
    t = re.sub(r'\s+a\s+', ' a ', t, flags=re.IGNORECASE)
    t = re.sub(r'\s+o\s+igual\s+a\s+', ' o igual a ', t, flags=re.IGNORECASE)
    return t.strip()


# ── extracción de datos del PDF ────────────────────────────────────────────

def extraer_datos_pdf(ruta_pdf: str) -> list[dict]:
    registros = []

    with pdfplumber.open(ruta_pdf) as pdf:
        for num_pag, pagina in enumerate(pdf.pages, start=1):
            print(f"\n📄 Página {num_pag}…")

            palabras   = pagina.extract_words(use_text_flow=True, keep_blank_chars=False)
            lineas     = _agrupar_palabras_en_lineas(palabras)
            tablas_raw = pagina.find_tables()

            if not tablas_raw:
                print("  ⚠️  Sin tablas en esta página.")
                _guardar_texto_debug(pagina, num_pag)
                continue

            print(f"  📋 {len(tablas_raw)} tabla(s) detectada(s)")

            for tabla_obj in tablas_raw:
                tabla_top = tabla_obj.bbox[1]
                tipo_cdt  = _titulo_cdt_sobre_tabla(lineas, tabla_top)
                print(f"  → Tabla bajo sección: '{tipo_cdt}'")

                datos = tabla_obj.extract()
                if not datos:
                    continue

                filas_reg = _parsear_tabla(datos, tipo_cdt)
                registros.extend(filas_reg)
                print(f"     {len(filas_reg)} registros extraídos")

    return registros


def _agrupar_palabras_en_lineas(palabras: list[dict], gap_y: float = 5.0) -> list[dict]:
    if not palabras:
        return []
    ordenadas = sorted(palabras, key=lambda w: (w["top"] + w["bottom"]) / 2)
    lineas = []
    linea_actual = [ordenadas[0]]
    y_ref = (ordenadas[0]["top"] + ordenadas[0]["bottom"]) / 2

    for w in ordenadas[1:]:
        y = (w["top"] + w["bottom"]) / 2
        if abs(y - y_ref) <= gap_y:
            linea_actual.append(w)
        else:
            lineas.append({"y_centro": y_ref,
                           "texto": " ".join(p["text"] for p in linea_actual)})
            linea_actual = [w]
            y_ref = y

    if linea_actual:
        lineas.append({"y_centro": y_ref,
                       "texto": " ".join(p["text"] for p in linea_actual)})
    return lineas


def _titulo_cdt_sobre_tabla(lineas: list[dict], tabla_top: float) -> str:
    tipo_encontrado = "CDT"
    for linea in lineas:
        if linea["y_centro"] < tabla_top:
            tipo = detectar_tipo_cdt(linea["texto"])
            if tipo:
                tipo_encontrado = tipo
    return tipo_encontrado


def _parsear_tabla(datos: list[list], tipo_cdt: str) -> list[dict]:
    registros = []

    idx_header = None
    for i, fila in enumerate(datos):
        celdas = [str(c or "").strip() for c in fila]
        if sum(1 for c in celdas if es_plazo(c)) >= 2:
            idx_header = i
            break

    if idx_header is None:
        return registros

    encabezado = [str(c or "").strip() for c in datos[idx_header]]
    col_plazos = {
        i: _normalizar_plazo(c)
        for i, c in enumerate(encabezado)
        if es_plazo(c)
    }

    rango_actual = "—"
    for fila in datos[idx_header + 1:]:
        if not fila:
            continue
        celdas = [str(c or "").strip() for c in fila]

        primera = celdas[0] if celdas else ""
        if primera and not es_tasa(primera):
            rango_actual = primera

        for idx, plazo_label in col_plazos.items():
            if idx < len(celdas):
                valor = celdas[idx]
                if valor and es_tasa(valor):
                    tasa = limpiar_tasa(valor)
                    if not tasa.endswith('%'):
                        tasa += '%'
                    registros.append({
                        "Tipo CDT":           tipo_cdt,
                        "Rango de Inversion": rango_actual,
                        "Plazo (dias)":       plazo_label,
                        "Tasa EA":            tasa,
                    })

    return registros


def _guardar_texto_debug(pagina, num_pag: int):
    os.makedirs("data", exist_ok=True)
    texto = pagina.extract_text() or ""
    with open(f"data/pagina{num_pag}_texto.txt", "w", encoding="utf-8") as f:
        f.write(texto)


# ── guardado en Excel ──────────────────────────────────────────────────────

def _orden_rango_inversion(rango: str) -> int:
    numeros = re.findall(r'[\d\.]+', str(rango).replace(".", ""))
    for n in numeros:
        try:
            return int(n)
        except ValueError:
            continue
    return 0


def _escribir_hoja_pivot(writer, df: pd.DataFrame, nombre_hoja: str):
    plazos_ordenados = sorted(
        df["Plazo (dias)"].dropna().unique().tolist(),
        key=_plazo_inicio,
        reverse=True,
    )
    rangos_ordenados = sorted(
        df["Rango de Inversion"].dropna().unique().tolist(),
        key=_orden_rango_inversion,
    )
    try:
        pivot = df.pivot_table(
            index="Rango de Inversion",
            columns="Plazo (dias)",
            values="Tasa EA",
            aggfunc="first",
        )
        pivot = pivot.reindex(columns=plazos_ordenados)
        pivot = pivot.reindex(rangos_ordenados)
        pivot.index.name = "Rango de Inversión"
        pivot.columns.name = None
        pivot.to_excel(writer, sheet_name=nombre_hoja)
        print(f"  📊 Hoja '{nombre_hoja}': {len(df)} registros")
    except Exception as e:
        print(f"  ⚠️  Pivot falló para '{nombre_hoja}': {e}")
        df.to_excel(writer, sheet_name=nombre_hoja, index=False)


def _ajustar_anchos(writer):
    for sheet in writer.sheets.values():
        for col in sheet.columns:
            ancho = max((len(str(c.value or "")) for c in col), default=10) + 4
            sheet.column_dimensions[col[0].column_letter].width = min(ancho, 50)


def guardar_excels(registros: list[dict]):
    if not registros:
        print("  ⚠️  Sin registros para guardar.")
        return

    df = pd.DataFrame(registros)
    df = df[df["Plazo (dias)"] != "?"]
    df["Rango de Inversion"] = df["Rango de Inversion"].map(_normalizar_rango_inversion)
    df = df.drop_duplicates(subset=["Tipo CDT", "Rango de Inversion", "Plazo (dias)", "Tasa EA"])

    os.makedirs("data", exist_ok=True)

    for tipo, ruta_xlsx in [("CDT Tradicional", XLSX_TRAD), ("CDT Digital", XLSX_DIG)]:
        sub_tipo = df[df["Tipo CDT"] == tipo].copy()
        if sub_tipo.empty:
            sub_tipo = df[df["Tipo CDT"].str.contains(
                "Digital" if "Digital" in tipo else "Tradicional|CDT", regex=True, na=False
            )].copy()

        if sub_tipo.empty:
            print(f"  ⚠️  Sin datos para '{tipo}', se omite {ruta_xlsx}")
            continue

        with pd.ExcelWriter(ruta_xlsx, engine="openpyxl") as writer:
            _escribir_hoja_pivot(writer, sub_tipo, "Tasas")
            sub_tipo.to_excel(writer, sheet_name="Datos Raw", index=False)
            _ajustar_anchos(writer)

        print(f"✅ Guardado → {ruta_xlsx}")


# ── Supabase ───────────────────────────────────────────────────────────────

def get_or_create_bank(sb, name: str) -> str:
    res = sb.table("banks").select("id").eq("name", name).execute()
    if res.data:
        bank_id = res.data[0]["id"]
        print(f"  Banco existente: {name} ({bank_id})")
        return bank_id
    bank_id = sb.table("banks").insert({"name": name}).execute().data[0]["id"]
    print(f"  Banco creado: {name} ({bank_id})")
    return bank_id


def _parse_amount(texto: str) -> float | None:
    nums = re.findall(r"\d+", str(texto or "").replace(".", "").replace(",", ""))
    return float(nums[0]) if nums else None


def _parse_amount_max(texto: str) -> float | None:
    nums = re.findall(r"\d+", str(texto or "").replace(".", "").replace(",", ""))
    return float(nums[1]) if len(nums) >= 2 else None


def _parse_days(label: str) -> tuple[int | None, int | None]:
    m = re.search(r"(\d+)\s*[-–]\s*(\d+)", str(label or ""))
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"(\d+)", str(label or ""))
    if m:
        d = int(m.group(1))
        return d, d
    return None, None


def _parse_rate(tasa: str) -> float | None:
    try:
        return float(str(tasa or "").replace("%", "").replace(",", ".").strip())
    except ValueError:
        return None


def subir_a_supabase(registros: list[dict]):
    if not SUPABASE_URL or not SUPABASE_KEY:
        print("⚠️  SUPABASE_URL / SUPABASE_KEY no definidas, se omite la carga.")
        return

    sb = create_client(SUPABASE_URL, SUPABASE_KEY)
    print("✅ Conectado a Supabase")

    bank_id = get_or_create_bank(sb, BANK_NAME)

    TIPO_MAP = {
        "CDT Tradicional": "fisico",
        "CDT Digital":     "digital",
    }

    df = pd.DataFrame(registros)
    df = df[df["Plazo (dias)"] != "?"]
    df["Rango de Inversion"] = df["Rango de Inversion"].map(_normalizar_rango_inversion)
    df = df.drop_duplicates(subset=["Tipo CDT", "Rango de Inversion", "Plazo (dias)", "Tasa EA"])

    for tipo_cdt, tipo_db in TIPO_MAP.items():
        sub_df = df[df["Tipo CDT"] == tipo_cdt].copy()
        if sub_df.empty:
            print(f"  Sin datos para '{tipo_cdt}', se omite.")
            continue

        for rango in sub_df["Rango de Inversion"].dropna().unique():
            # upsert CDT
            res = (
                sb.table("cdts")
                .select("id")
                .eq("bank_id", bank_id)
                .eq("name", BANK_NAME)
                .eq("type", tipo_db)
                .eq("min_amount", _parse_amount(rango))
                .execute()
            )
            if res.data:
                cdt_id = res.data[0]["id"]
                sb.table("cdts").update({
                    "min_amount": _parse_amount(rango),
                    "max_amount": _parse_amount_max(rango),
                }).eq("id", cdt_id).execute()
            else:
                cdt_id = sb.table("cdts").insert({
                    "bank_id":    bank_id,
                    "name":       BANK_NAME,
                    "type":       tipo_db,
                    "min_amount": _parse_amount(rango),
                    "max_amount": _parse_amount_max(rango),
                }).execute().data[0]["id"]

            # borrar tasas anteriores y reinsertar
            sb.table("cdt_rates").delete().eq("cdt_id", cdt_id).execute()

            rates = []
            for _, row in sub_df[sub_df["Rango de Inversion"] == rango].iterrows():
                min_d, max_d = _parse_days(row["Plazo (dias)"])
                rate = _parse_rate(row["Tasa EA"])
                if min_d is not None and rate is not None:
                    rates.append({
                        "cdt_id":        cdt_id,
                        "min_days":      min_d,
                        "max_days":      max_d,
                        "interest_rate": rate,
                    })

            if rates:
                sb.table("cdt_rates").insert(rates).execute()
                print(f"  [{tipo_db}] '{rango}': {len(rates)} tasas cargadas")

    print("🎉 Carga a Supabase completada.")


# ── main ───────────────────────────────────────────────────────────────────

def main():
    os.makedirs("data", exist_ok=True)

    ruta_pdf = obtener_pdf()

    print(f"\n🔍 Extrayendo datos de: {ruta_pdf}")
    registros = extraer_datos_pdf(ruta_pdf)
    print(f"\n  → Total registros: {len(registros)}")

    if registros:
        df_tmp = pd.DataFrame(registros)
        for tipo, grupo in df_tmp.groupby("Tipo CDT"):
            print(f"     {tipo}: {len(grupo)} registros")

    guardar_excels(registros)

    print(f"\n📁 Archivos generados:")
    print(f"   {XLSX_TRAD}  ← CDT Tradicional / Físico")
    print(f"   {XLSX_DIG}   ← CDT Digital")

    print("\n☁️  Subiendo datos a Supabase…")
    subir_a_supabase(registros)


if __name__ == "__main__":
    main()