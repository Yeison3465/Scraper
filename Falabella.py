import os
import random
import re
import requests
import shutil

import pandas as pd
import pdfplumber
from dotenv import load_dotenv
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from playwright.sync_api import sync_playwright
from supabase import create_client

PAGE_URL = "https://www.bancofalabella.com.co/cdt"
PDF_PATH = os.path.join("data", "falabella_tasas.pdf")
XLSX_PATH = os.path.join("data", "falabella_tasas.xlsx")
HEADLESS = False
DELAY_MS = 8000

# Rango maximo para "en adelante" — debe caber en numeric(13,2)
MAX_AMOUNT_ABIERTO = 99_999_999_999

load_dotenv()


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

BANK_NAME = get_env("BANK_NAME_FALLA", "Banco Falabella")
CDT_NAME  = get_env("CDT_NAME_FALLA", "CDT")
CDT_TYPE  = get_env("CDT_TYPE", "digital")

supabase = create_client(SUPABASE_URL, SUPABASE_KEY)


# ── descarga PDF ───────────────────────────────────────────────────────────

def download_pdf(url, output_path):
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    response = requests.get(url, timeout=30)
    response.raise_for_status()
    with open(output_path, "wb") as f:
        f.write(response.content)
    print(f"PDF guardado: {output_path} ({len(response.content)} bytes)")


def mover_mouse_random(page):
    x = random.randint(200, 1200)
    y = random.randint(200, 700)
    page.mouse.move(x, y)
    page.wait_for_timeout(DELAY_MS)


def scroll_humano(page):
    for _ in range(random.randint(2, 4)):
        page.mouse.wheel(0, random.randint(200, 500))
        page.wait_for_timeout(DELAY_MS)


def cerrar_modal(page):
    overlay = page.locator(
        ".ModalAdvertising_overlay__WYun9, [class*='overlay']"
    ).first
    if overlay.count() == 0:
        return

    close_btn = page.locator(
        ".ModalAdvertising_close__W21M8, .ModalAdvertising_closeButton__fFryb, "
        "button[aria-label*='cerrar' i], button[aria-label*='close' i], "
        "[data-testid*='close' i], [class*='close' i], "
        ".ModalAdvertising_close__z0tPR, .ModalAdvertising_close__z0tPR span"
    ).first
    if close_btn.count():
        handle = close_btn.element_handle()
        if handle:
            handle.scroll_into_view_if_needed()
            box = handle.bounding_box()
            if box:
                page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            else:
                handle.click()
        else:
            page.keyboard.press("Escape")
            page.wait_for_timeout(DELAY_MS)
            overlay.click()
    else:
        page.keyboard.press("Escape")
        page.wait_for_timeout(DELAY_MS)
        overlay.click()

    page.wait_for_timeout(DELAY_MS)


def descargar_pdf_desde_pagina(pdf_path):
    os.makedirs(os.path.dirname(pdf_path), exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS)
        context = browser.new_context(accept_downloads=True)
        page = context.new_page()

        print("Abriendo pagina...")
        page.goto(PAGE_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(DELAY_MS)

        print("Simulando comportamiento humano...")
        mover_mouse_random(page)
        scroll_humano(page)
        mover_mouse_random(page)
        cerrar_modal(page)

        print("Buscando boton de descarga...")
        boton = page.locator("a", has_text="Conoce mas tasas aqui").first
        if boton.count() == 0:
            boton = page.locator("a", has_text="Conoce más tasas aquí").first

        if boton.count() == 0:
            raise RuntimeError("No se encontro el boton de descarga en la pagina.")

        pdf_url = boton.get_attribute("href")
        if pdf_url:
            print(f"PDF URL detectada: {pdf_url}")
            download_pdf(pdf_url, pdf_path)
        else:
            with context.expect_page() as new_page_info:
                boton.click()
            pdf_page = new_page_info.value
            pdf_page.wait_for_load_state("domcontentloaded")
            pdf_page.wait_for_timeout(DELAY_MS)
            pdf_url = pdf_page.url
            pdf_page.close()
            print(f"PDF URL detectada: {pdf_url}")
            download_pdf(pdf_url, pdf_path)

        context.close()
        browser.close()


# ── parseo PDF ─────────────────────────────────────────────────────────────

def pdf_a_texto(pdf_path):
    print("Leyendo PDF con pdfplumber...")
    chunks = []
    with pdfplumber.open(pdf_path) as pdf:
        print(f"  {len(pdf.pages)} pagina(s) encontrada(s)")
        for i, page in enumerate(pdf.pages):
            print(f"  Leyendo pagina {i + 1}...")
            chunks.append(page.extract_text() or "")
    return "\n".join(chunks)


def limpiar_porcentaje(txt):
    txt = txt.replace("%", "").replace(",", ".").strip()
    try:
        return float(txt)
    except ValueError:
        return None


def normalizar_monto(txt):
    return int(re.sub(r"\D", "", txt))


def extraer_columnas_monto(texto):
    """
    Extrae los rangos de monto del PDF.
    - 'Menos de $X'       → min=0, max=X-1
    - 'De $X a $Y'        → min=X, max=Y
    - 'De $X en adelante' → min=X, max=MAX_AMOUNT_ABIERTO
    """
    texto_plano = re.sub(r"\s+", " ", texto)
    inicio = texto_plano.lower().find("tasas de interés efectiva anual")
    fin = texto_plano.lower().find("plazo en días")
    if inicio != -1 and fin != -1 and fin > inicio:
        texto_plano = texto_plano[inicio:fin]

    columnas = []

    for match in re.finditer(r"Menos de\s*\$?([\d\.]+)", texto_plano, re.IGNORECASE):
        limite = normalizar_monto(match.group(1))
        columnas.append((0, limite - 1))  # min=0 para "Menos de"

    for match in re.finditer(
        r"De\s*\$?([\d\.]+)\s*a\s*\$?([\d\.]+)",
        texto_plano,
        re.IGNORECASE,
    ):
        min_amount = normalizar_monto(match.group(1))
        max_amount = normalizar_monto(match.group(2))
        columnas.append((min_amount, max_amount))

    for match in re.finditer(
        r"De\s*\$?([\d\.]+)\s*en adelante",
        texto_plano,
        re.IGNORECASE,
    ):
        min_amount = normalizar_monto(match.group(1))
        columnas.append((min_amount, MAX_AMOUNT_ABIERTO))  # max definido en lugar de None

    for match in re.finditer(
        r"De\s*\$?([\d\.]+)\s*a(?!\s*\$)",
        texto_plano,
        re.IGNORECASE,
    ):
        min_amount = normalizar_monto(match.group(1))
        subtexto = texto_plano[match.end():]
        for cand in re.finditer(r"\$\s*([\d\.]+)", subtexto):
            cand_val = normalizar_monto(cand.group(1))
            if cand_val > min_amount:
                columnas.append((min_amount, cand_val))
                break

    if not columnas:
        raise RuntimeError("No se pudieron extraer los rangos de monto del PDF.")

    columnas = sorted(set(columnas), key=lambda x: x[0])
    return [
        {"min_amount": min_amount, "max_amount": max_amount}
        for min_amount, max_amount in columnas
    ]


def parsear_tasas(texto):
    resultados = []

    patron_rango   = re.compile(r"De\s*(\d[\d\.]*)\s*a\s*(\d[\d\.]*)\s+([\d,\.%\s]+)", re.IGNORECASE)
    patron_abierto = re.compile(r"De\s*(\d[\d\.]*)\s*en adelante\s+([\d,\.%\s]+)", re.IGNORECASE)
    patron_pct     = re.compile(r"\d+[,\.]\d+\s*%?")

    for linea in texto.splitlines():
        linea = linea.strip()
        if not linea:
            continue

        match = patron_rango.search(linea)
        if match:
            days_min = int(match.group(1).replace(".", ""))
            days_max = int(match.group(2).replace(".", ""))
            resto = match.group(3)
        else:
            match = patron_abierto.search(linea)
            if not match:
                continue
            days_min = int(match.group(1).replace(".", ""))
            days_max = None
            resto = match.group(2)

        tasas_raw = patron_pct.findall(resto)
        tasas = [limpiar_porcentaje(t) for t in tasas_raw]
        tasas = [t for t in tasas if t is not None]

        print(f"[{days_min}-{days_max or 'mas'} dias] tasas: {tasas}")
        resultados.append({"min_days": days_min, "max_days": days_max, "tasas": tasas})

    return resultados


# ── generación Excel ───────────────────────────────────────────────────────

def _fmt_monto(min_amt, max_amt):
    """Etiqueta legible para el rango de monto."""
    def pesos(n):
        return f"${n:,.0f}".replace(",", ".")

    if min_amt == 0:
        return f"Menos de {pesos(max_amt + 1)}"
    if max_amt == MAX_AMOUNT_ABIERTO:
        return f"De {pesos(min_amt)} en adelante"
    return f"De {pesos(min_amt)} a {pesos(max_amt)}"


def _fmt_plazo(min_d, max_d):
    if max_d is None:
        return f"De {min_d} en adelante"
    return f"De {min_d} a {max_d}"


def guardar_xlsx(columnas, tasas, xlsx_path):
    """
    Genera un Excel con formato similar al PDF:
      - Filas: plazos en días
      - Columnas: rangos de monto
      - Valores: tasa EA %
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "Tasas Falabella"

    # ── estilos ──
    verde      = "FF2E7D32"
    gris       = "FFB0BEC5"
    blanco     = "FFFFFFFF"
    negro      = "FF000000"
    verde_claro = "FFE8F5E9"

    bold_white  = Font(name="Arial", bold=True, color=blanco, size=10)
    bold_black  = Font(name="Arial", bold=True, color=negro,  size=10)
    normal      = Font(name="Arial", color=negro, size=10)
    center      = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left        = Alignment(horizontal="left",   vertical="center", wrap_text=True)

    thin = Side(style="thin", color="FF9E9E9E")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    def cell(row, col, value, font=None, fill_color=None, align=None, border_=True):
        c = ws.cell(row=row, column=col, value=value)
        if font:       c.font       = font
        if fill_color: c.fill       = PatternFill("solid", start_color=fill_color)
        if align:      c.alignment  = align
        if border_:    c.border     = border
        return c

    # ── fila 1: título principal ──
    n_cols = len(columnas)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=n_cols + 1)
    cell(1, 1, "Tasas de Interés Efectiva Anual – Banco Falabella",
         font=bold_white, fill_color=verde, align=center)
    ws.row_dimensions[1].height = 22

    # ── fila 2: encabezados de monto ──
    cell(2, 1, "Plazo en días", font=bold_black, fill_color=gris, align=center)
    for j, col in enumerate(columnas, start=2):
        cell(2, j, _fmt_monto(col["min_amount"], col["max_amount"]),
             font=bold_black, fill_color=gris, align=center)
    ws.row_dimensions[2].height = 30

    # ── filas de datos ──
    for i, fila in enumerate(tasas, start=3):
        fill = verde_claro if i % 2 == 0 else blanco
        cell(i, 1, _fmt_plazo(fila["min_days"], fila["max_days"]),
             font=normal, fill_color=fill, align=left)
        for j, col in enumerate(columnas, start=2):
            col_idx = j - 2
            tasa = fila["tasas"][col_idx] if col_idx < len(fila["tasas"]) else None
            valor = f"{tasa:.2f}%".replace(".", ",") if tasa is not None else "—"
            cell(i, j, valor, font=normal, fill_color=fill, align=center)
        ws.row_dimensions[i].height = 18

    # ── anchos de columna ──
    ws.column_dimensions["A"].width = 22
    for j in range(2, n_cols + 2):
        from openpyxl.utils import get_column_letter
        ws.column_dimensions[get_column_letter(j)].width = 28

    wb.save(xlsx_path)
    print(f"✅ Excel guardado: {xlsx_path}")


# ── Supabase ───────────────────────────────────────────────────────────────

def resolver_bank_id():
    print("Buscando banco en Supabase...")
    res = supabase.table("banks").select("id").eq("name", BANK_NAME).limit(1).execute()
    if res.data:
        return res.data[0]["id"]
    print("Banco no encontrado, creando...")
    created = supabase.table("banks").insert({"name": BANK_NAME}).execute()
    if created.data:
        return created.data[0]["id"]
    raise RuntimeError("No se pudo crear el banco en Supabase.")


def resolver_cdt_id(bank_id, min_amount, max_amount, cdt_type):
    print(f"Buscando CDT {CDT_NAME} rango {min_amount}-{max_amount}...")
    query = (
        supabase.table("cdts")
        .select("id")
        .eq("bank_id", bank_id)
        .eq("name", BANK_NAME)
        .eq("min_amount", min_amount)
        .eq("type", cdt_type)
    )
    query = query.eq("max_amount", max_amount)  # siempre tiene valor ahora
    res = query.limit(1).execute()
    if res.data:
        return res.data[0]["id"]

    print("CDT no encontrado, creando...")
    created = supabase.table("cdts").insert({
        "bank_id":    bank_id,
        "name":       BANK_NAME,
        "min_amount": min_amount,
        "max_amount": max_amount,
        "type":       cdt_type,
    }).execute()
    if created.data:
        return created.data[0]["id"]
    raise RuntimeError("No se pudo crear el CDT en Supabase.")


def upsert_cdt_rate(row):
    query = (
        supabase.table("cdt_rates")
        .select("id")
        .eq("cdt_id", row["cdt_id"])
        .eq("min_days", row["min_days"])
    )
    if row["max_days"] is None:
        query = query.is_("max_days", None)
    else:
        query = query.eq("max_days", row["max_days"])

    lookup = query.limit(1).execute()
    if lookup.data:
        supabase.table("cdt_rates").update(
            {"interest_rate": row["interest_rate"]}
        ).eq("id", lookup.data[0]["id"]).execute()
    else:
        res = supabase.table("cdt_rates").insert(row).execute()
        if res.data is None:
            raise RuntimeError("No se pudo insertar en Supabase.")


# ── main ───────────────────────────────────────────────────────────────────

def main():
    if os.path.isdir("data"):
        shutil.rmtree("data")
    os.makedirs("data", exist_ok=True)

    print("Descargando PDF...")
    descargar_pdf_desde_pagina(PDF_PATH)

    texto = pdf_a_texto(PDF_PATH)
    with open("data/falabella_texto.txt", "w", encoding="utf-8") as f:
        f.write(texto)
    print("Texto guardado en data/falabella_texto.txt")

    print("Parseando tasas...")
    tasas = parsear_tasas(texto)
    print(f"Total filas de plazo encontradas: {len(tasas)}")

    print("Extrayendo rangos de monto...")
    columnas = extraer_columnas_monto(texto)
    print(f"Columnas detectadas: {columnas}")

    print("Generando Excel...")
    guardar_xlsx(columnas, tasas, XLSX_PATH)

    print("Guardando en Supabase...")
    bank_id = resolver_bank_id()
    rows = []
    for col_idx, columna in enumerate(columnas):
        cdt_id = resolver_cdt_id(
            bank_id,
            columna["min_amount"],
            columna["max_amount"],
            CDT_TYPE,
        )
        for fila in tasas:
            if col_idx >= len(fila["tasas"]):
                continue
            rows.append({
                "cdt_id":        cdt_id,
                "min_days":      fila["min_days"],
                "max_days":      fila["max_days"],
                "interest_rate": fila["tasas"][col_idx],
            })

    for row in rows:
        upsert_cdt_rate(row)

    print(f"✅ {len(rows)} tasas guardadas en Supabase")
    print(f"📊 Excel → {XLSX_PATH}")
    print(f"📄 PDF   → {PDF_PATH}")


if __name__ == "__main__":
    main()