import os
import time
import random
import re
import pandas as pd
from datetime import datetime
from flask import Flask, render_template, request, send_file, jsonify, redirect, url_for
from playwright.sync_api import sync_playwright

app = Flask(__name__)

# ============================================================
# CONFIGURACIÓN GENERAL
# ============================================================
UPLOAD_FOLDER = "uploads"
OUTPUT_FOLDER = "outputs"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(OUTPUT_FOLDER, exist_ok=True)

progreso = {"procesados": 0, "total": 0}

# ============================================================
# CONFIG: RENIEC caído (solo buscar, sin reescribir)
# ============================================================
RENIEC_INTENTOS_SOLO_BUSCAR = 25
RENIEC_BACKOFF_BASE_S = 1.2
RENIEC_BACKOFF_JITTER_S = 1.0
RENIEC_BACKOFF_MAX_S = 8.0

# ============================================================
# CONFIG: SOLO PARA FLUJO CON FECHA (según tu regla exacta)
# ============================================================
# Post-fecha: si sale "Estimado ciudadano..." => reintentar (fecha+buscar) 3 veces
FECHA_REINTENTOS_FECHA_BUSCAR = 3

# Si tras esos 3 sigue "Estimado ciudadano..." => RECARGAR RENIEC y rehacer todo hasta 3 veces
FECHA_REINTENTOS_REABRIR_RENIEC = 3

# Dentro de cada recarga, si antes de pedir fecha sale RENIEC => solo buscar hasta que cambie (sin reescribir)
FECHA_INTENTOS_RENIEC_PRE_FECHA = 25

# ============================================================
# SELECTORES REALES
# ============================================================
SEL_IFRAME_URL_KEY = "actascertificadas"
SEL_MENU_CONSULTAS = "#consultas"
SEL_TILE_DEFUNCION = "div.grid-menu:has(input#tipoActa03)"

SEL_ANIO = "#anyoDefuncion"
SEL_AP_PAT = "#primerApellido"
SEL_AP_MAT = "#segundoApellido"
SEL_NOMBRES = "#preNombres"

SEL_FECHA = "#fechaEventoDefuncion"
SEL_BTN_BUSCAR = "#consulta-buscar"
SEL_MSGALERTA = "#msgAlerta"
SEL_MSG_TEXTO = "#msgAlerta .col.s10.m11"

# ============================================================
# MENSAJES CLAVE
# ============================================================
MSG_ACTA_UBICADA = "ACTA UBICADA EN RENIEC"

MSG_NO_UBICADA_SERVICIO = "POR ESTE SERVICIO NO ES POSIBLE OBTENER EL ACTA"
MSG_NO_UBICADA_OFICINA = "NO SE UBICA EL ACTA"

MSG_RENIEC_CAIDO_1 = "ESTIMADO CIUDADANO"
MSG_RENIEC_CAIDO_2 = "SERVICIO NO SE ENCUENTRA DISPONIBLE"
MSG_RENIEC_CAIDO_3 = "INTENTE MAS TARDE"

MSG_PIDE_FECHA_1 = "EXISTE MAS DE UN CIUDADANO"
MSG_PIDE_FECHA_2 = "PRECISAR LA FECHA DEL EVENTO"

MSG_DATOS_NO_VALIDOS = "DATOS NO VÁLIDOS"
MSG_DATOS_NO_VALIDOS_SIN = "DATOS NO VALIDOS"

# ============================================================
# UTILIDADES (TRIM FUERTE)
# ============================================================
def now_stamp():
    return datetime.now().strftime("%Y%m%d_%H%M%S")

def formatear_tiempo(segundos):
    m, s = divmod(segundos, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{int(h)}h {int(m)}m {int(s)}s"
    elif m > 0:
        return f"{int(m)}m {int(s)}s"
    return f"{int(s)}s"

def normalizar_txt(s):
    if s is None:
        return ""
    s = str(s).replace("\xa0", " ")
    s = " ".join(s.split())
    return s.strip()

def limpiar_dato(valor):
    if pd.isna(valor):
        return ""
    t = normalizar_txt(valor)
    if t == "" or t.upper() == "NAN":
        return ""
    return t.upper()

def limpiar_fecha_del_hecho(valor):
    if pd.isna(valor):
        return ""
    if isinstance(valor, (datetime, pd.Timestamp)):
        return valor.strftime("%d/%m/%Y")
    s = normalizar_txt(valor)
    if not s or s.upper() == "NAN":
        return ""
    s = s.replace("-", "/").replace(".", "/")
    try:
        dt = datetime.strptime(s, "%d/%m/%Y")
        return dt.strftime("%d/%m/%Y")
    except Exception:
        return ""

# ============================================================
# CARACTERES RAROS (Ü considerado raro)
# ============================================================
def detectar_caracteres_raros(texto):
    if texto is None:
        return ""
    t = str(texto)
    raros = []
    permitidos = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ ÑÁÉÍÓÚ-'")  # Ü NO permitido
    for ch in t.upper():
        if ch not in permitidos:
            if ch not in raros:
                raros.append(ch)
    return "".join(raros)

# ============================================================
# VALIDACIÓN NOMBRES
# ============================================================
_RE_1_2_LETRAS = re.compile(r"^[A-ZÁÉÍÓÚÑÜ]{1,2}$", flags=re.UNICODE)

def es_cadena_corta_sospechosa(s):
    x = normalizar_txt(s).upper()
    if not x:
        return True
    toks = x.split()
    if len(toks) == 1 and _RE_1_2_LETRAS.match(toks[0] or ""):
        return True
    return False

def revision_nombre_correcto(ap_pat, ap_mat, nombres):
    raros_total = "".join([
        detectar_caracteres_raros(ap_pat),
        detectar_caracteres_raros(ap_mat),
        detectar_caracteres_raros(nombres),
    ])

    if raros_total:
        return (False, "CARACTERES_RAROS", raros_total)

    if not ap_pat:
        return (False, "AP_PATERNO_INCOMPLETO", raros_total)
    if not ap_mat:
        return (False, "AP_MATERNO_INCOMPLETO", raros_total)
    if not nombres:
        return (False, "NOMBRES_INCOMPLETOS", raros_total)

    if es_cadena_corta_sospechosa(ap_pat) or es_cadena_corta_sospechosa(ap_mat) or es_cadena_corta_sospechosa(nombres):
        return (False, "NOMBRES_RAROS", raros_total)

    return (True, "", raros_total)

# ============================================================
# RENIEC: NAVEGACIÓN / FRAME
# ============================================================
def obtener_frame_reniec(page):
    for frame in page.frames:
        if SEL_IFRAME_URL_KEY in frame.url:
            return frame
    raise Exception("No se encontró el iframe de RENIEC (posible error de carga).")

def navegar_a_defuncion(page):
    page.goto("https://apps.reniec.gob.pe/actascertificadas", timeout=60000)
    page.wait_for_selector(SEL_MENU_CONSULTAS, timeout=30000)
    page.click(SEL_MENU_CONSULTAS)
    page.wait_for_selector(SEL_TILE_DEFUNCION, timeout=20000)
    page.locator(SEL_TILE_DEFUNCION).click()

    frame = obtener_frame_reniec(page)
    frame.wait_for_selector(SEL_ANIO, timeout=25000)
    frame.wait_for_selector(SEL_BTN_BUSCAR, timeout=25000)
    return frame

# ============================================================
# FORMULARIO: INPUTS / MENSAJES
# ============================================================
def limpiar_inputs(frame):
    frame.fill(SEL_ANIO, "")
    frame.fill(SEL_AP_PAT, "")
    frame.fill(SEL_AP_MAT, "")
    frame.fill(SEL_NOMBRES, "")

def escribir_planchado(frame, selector, valor):
    texto = normalizar_txt(valor)
    if texto == "":
        frame.fill(selector, "")
        return True
    for _ in range(2):
        try:
            frame.fill(selector, "")
            frame.fill(selector, texto)
            time.sleep(0.05)
            try:
                if frame.input_value(selector) == texto:
                    return True
            except Exception:
                return True
        except Exception:
            time.sleep(0.12)
    try:
        frame.fill(selector, texto)
        return True
    except Exception:
        return False

def escribir_inputs(frame, anio, ap_pat, ap_mat, nombres):
    ok1 = escribir_planchado(frame, SEL_ANIO, anio)
    ok2 = escribir_planchado(frame, SEL_AP_PAT, ap_pat)
    ok3 = escribir_planchado(frame, SEL_AP_MAT, ap_mat)
    ok4 = escribir_planchado(frame, SEL_NOMBRES, nombres)
    return ok1 and ok2 and ok3 and ok4

def limpiar_mensaje_alerta(frame):
    try:
        frame.evaluate(
            """
            () => {
                const txt = document.querySelector('#msgAlerta .col.s10.m11');
                if (txt) { txt.textContent = ''; }
            }
            """
        )
    except Exception:
        pass

def click_buscar(frame):
    frame.locator(SEL_BTN_BUSCAR).click()

def leer_mensaje(frame):
    try:
        loc = frame.locator(SEL_MSG_TEXTO)
        if loc.count() > 0:
            return normalizar_txt(loc.first.inner_text(timeout=1200))
    except Exception:
        pass

    try:
        loc2 = frame.locator(SEL_MSGALERTA)
        if loc2.count() > 0:
            txt = normalizar_txt(loc2.first.inner_text(timeout=1200))
            txt = re.sub(r"^(check|warning|error|info|success|cancel)\s+", "", txt, flags=re.I)
            return normalizar_txt(txt)
    except Exception:
        pass

    return ""

def estado_key(msg):
    m = normalizar_txt(msg).upper()
    return "VACIO" if m == "" else ("MSG:" + m[:240])

def esperar_mensaje_nuevo(frame, prev_key, timeout_ms=20000, stable_ms=1200, poll_ms=200):
    t0 = time.time()
    ultimo_key = None
    t_key = None
    ultimo_msg = ""

    while (time.time() - t0) * 1000 < timeout_ms:
        msg = leer_mensaje(frame)
        k = estado_key(msg)

        if k == prev_key:
            time.sleep(poll_ms / 1000)
            continue

        if k != ultimo_key:
            ultimo_key = k
            ultimo_msg = msg
            t_key = time.time()
        else:
            if t_key is not None and (time.time() - t_key) * 1000 >= stable_ms:
                return {"ok": True, "mensaje": ultimo_msg}

        time.sleep(poll_ms / 1000)

    return {"ok": False, "mensaje": leer_mensaje(frame)}

def buscar_y_capturar(frame, reintentos=1):
    prev = leer_mensaje(frame)
    prev_k = estado_key(prev)

    limpiar_mensaje_alerta(frame)
    click_buscar(frame)

    r1 = esperar_mensaje_nuevo(frame, prev_k, timeout_ms=20000, stable_ms=1200, poll_ms=200)
    if r1["ok"]:
        return {"ok": True, "mensaje": r1["mensaje"], "timeout": False}

    for _ in range(reintentos):
        time.sleep(0.70)
        limpiar_mensaje_alerta(frame)
        click_buscar(frame)
        r2 = esperar_mensaje_nuevo(frame, prev_k, timeout_ms=20000, stable_ms=1200, poll_ms=200)
        if r2["ok"]:
            return {"ok": True, "mensaje": r2["mensaje"], "timeout": False}

    return {"ok": False, "mensaje": leer_mensaje(frame), "timeout": True}

# ============================================================
# FECHA: llenado robusto (SIN tab, porque tú me confirmaste que solo cambia con Buscar)
# ============================================================
def llenar_fecha_robusta(frame, fecha_ddmmyyyy):
    fecha = normalizar_txt(fecha_ddmmyyyy)
    if not fecha:
        return False
    try:
        frame.wait_for_selector(SEL_FECHA, timeout=7000)
    except Exception:
        return False

    box = frame.locator(SEL_FECHA).first
    for _ in range(3):
        try:
            box.click(timeout=1500)
            box.fill("")
            time.sleep(0.10)
            # usar type para que inputmask procese
            box.type(fecha, delay=45)
            time.sleep(0.15)

            # verificación (si el mask lo recorta, no seguimos)
            v = ""
            try:
                v = normalizar_txt(box.input_value(timeout=1500))
            except Exception:
                v = ""

            if v == fecha:
                return True

        except Exception:
            time.sleep(0.35)

    return False

# ============================================================
# CLASIFICACIÓN (4 categorías)
# ============================================================
def es_falla_reniec(up):
    return (MSG_RENIEC_CAIDO_1 in up) and (MSG_RENIEC_CAIDO_2 in up) and (MSG_RENIEC_CAIDO_3 in up)

def es_pide_fecha(up):
    return (MSG_PIDE_FECHA_1 in up) or (MSG_PIDE_FECHA_2 in up)

def clasificar(msg, timeout=False):
    m = normalizar_txt(msg)
    up = m.upper()

    if timeout:
        return ("REVISAR", "TIMEOUT_SIN_RESPUESTA")

    if es_falla_reniec(up):
        return ("RENIEC", "Falla del sistema propio de RENIEC")

    if MSG_ACTA_UBICADA in up:
        return ("ACTA UBICADA", "")

    if (MSG_NO_UBICADA_SERVICIO in up) or (MSG_NO_UBICADA_OFICINA in up):
        return ("ACTA NO UBICADA", "")

    if m == "":
        return ("REVISAR", "SIN_MENSAJE")

    if (MSG_DATOS_NO_VALIDOS in up) or (MSG_DATOS_NO_VALIDOS_SIN in up):
        return ("REVISAR", "DATOS_NO_VALIDOS")

    if es_pide_fecha(up):
        return ("REVISAR", "REQUIERE_FECHA_DEL_HECHO")

    return ("REVISAR", "MENSAJE_NO_MAPEADO")

# ============================================================
# RENIEC caído -> SOLO Buscar repetido (sin reescribir datos)
# ============================================================
def resolver_reniec_solo_buscar(frame, mensaje_actual, intentos=RENIEC_INTENTOS_SOLO_BUSCAR):
    msg = normalizar_txt(mensaje_actual)
    res, mot = clasificar(msg, timeout=False)
    if res != "RENIEC":
        return (msg, res, mot)

    for intento in range(1, intentos + 1):
        espera = min(RENIEC_BACKOFF_MAX_S, RENIEC_BACKOFF_BASE_S * intento + random.random() * RENIEC_BACKOFF_JITTER_S)
        time.sleep(espera)

        resp = buscar_y_capturar(frame, reintentos=1)
        if resp["timeout"]:
            msg_now = leer_mensaje(frame)
            return (msg_now, "REVISAR", "TIMEOUT_SIN_RESPUESTA")

        msg_nuevo = normalizar_txt(resp["mensaje"])
        res2, mot2 = clasificar(msg_nuevo, timeout=False)
        if res2 != "RENIEC":
            return (msg_nuevo, res2, mot2)

    return (msg, "RENIEC", "Falla del sistema propio de RENIEC")

# ============================================================
# ✅ FLUJO FECHA CORREGIDO (exacto a tu regla)
# ============================================================
def resolver_flujo_fecha_exacto(page, frame, anio, ap_pat, ap_mat, nombres, fecha_del_hecho):
    """
    REGLA EXACTA (confirmada por ti):
      - Mensajes SOLO cambian con BOTÓN BUSCAR.
      - Antes de pedir fecha: si sale RENIEC caído => SOLO buscar (no reescribir) hasta que salga "precise fecha".
      - Ya pidiendo fecha:
          * llenar fecha
          * Buscar
          * si sale RENIEC caído => repetir (llenar fecha + Buscar) hasta 3 veces
      - si sigue RENIEC caído => CERRAR/RECARGAR RENIEC (goto) y rehacer consulta completa hasta 3 veces.
    Devuelve: (frame_actual, mensaje_final, resultado_final, motivo_final)
    """

    # 1) Asegurar que salgamos de RENIEC caído (si aparece) sin reescribir datos
    msg0 = leer_mensaje(frame)
    if msg0 == "":
        msg0 = " "
    msg0, res0, mot0 = resolver_reniec_solo_buscar(frame, msg0, intentos=FECHA_INTENTOS_RENIEC_PRE_FECHA)
    if res0 == "REVISAR" and mot0 == "TIMEOUT_SIN_RESPUESTA":
        return (frame, normalizar_txt(msg0), res0, mot0)

    # Debe estar pidiendo fecha; si no, devolvemos lo que haya
    if not es_pide_fecha(normalizar_txt(msg0).upper()):
        r, m = clasificar(msg0, timeout=False)
        return (frame, normalizar_txt(msg0), r, m)

    # 2) Ya pide fecha: (fecha + buscar) hasta 3 veces si cae RENIEC
    for intento in range(1, FECHA_REINTENTOS_FECHA_BUSCAR + 1):
        okf = llenar_fecha_robusta(frame, fecha_del_hecho)
        if not okf:
            return (frame, leer_mensaje(frame), "REVISAR", "NO_SE_PUDO_ESCRIBIR_FECHA_DEL_HECHO")

        time.sleep(0.25 + random.random() * 0.25)

        resp = buscar_y_capturar(frame, reintentos=1)
        if resp["timeout"]:
            return (frame, leer_mensaje(frame), "REVISAR", "TIMEOUT_SIN_RESPUESTA_POST_FECHA")

        msg2 = normalizar_txt(resp["mensaje"])
        res2, mot2 = clasificar(msg2, timeout=False)

        if res2 != "RENIEC":
            return (frame, msg2, res2, mot2)

        # si es RENIEC, según tu regla: volver a buscar y volver a ingresar fecha
        time.sleep(min(4.0, 0.8 * intento + random.random() * 0.8))

    # 3) Si persiste RENIEC tras 3 intentos: recargar RENIEC completo y rehacer consulta (hasta 3 veces)
    for intento_recarga in range(1, FECHA_REINTENTOS_REABRIR_RENIEC + 1):
        frame = navegar_a_defuncion(page)

        # reescribir anio/nombres (ahora sí)
        limpiar_inputs(frame)
        limpiar_mensaje_alerta(frame)
        ok_write = escribir_inputs(frame, anio, ap_pat, ap_mat, nombres)
        if not ok_write:
            return (frame, leer_mensaje(frame), "REVISAR", "ERROR_ESCRITURA_INPUTS")

        time.sleep(0.25 + random.random() * 0.35)

        # buscar para llegar a "pide fecha" o resolver
        r = buscar_y_capturar(frame, reintentos=1)
        if r["timeout"]:
            continue

        msg = normalizar_txt(r["mensaje"])
        # si cae RENIEC aquí, solo buscar hasta cambiar (sin reescribir)
        rr, mm = clasificar(msg, timeout=False)
        if rr == "RENIEC":
            msg, rr, mm = resolver_reniec_solo_buscar(frame, msg, intentos=FECHA_INTENTOS_RENIEC_PRE_FECHA)
            if rr == "REVISAR" and mm == "TIMEOUT_SIN_RESPUESTA":
                continue

        # si ya no pide fecha, devolvemos lo que sea
        if not es_pide_fecha(msg.upper()):
            rr, mm = clasificar(msg, timeout=False)
            return (frame, msg, rr, mm)

        # ahora sí: repetir (fecha + buscar) hasta 3
        for intento in range(1, FECHA_REINTENTOS_FECHA_BUSCAR + 1):
            okf = llenar_fecha_robusta(frame, fecha_del_hecho)
            if not okf:
                return (frame, leer_mensaje(frame), "REVISAR", "NO_SE_PUDO_ESCRIBIR_FECHA_DEL_HECHO")

            time.sleep(0.25 + random.random() * 0.25)

            resp2 = buscar_y_capturar(frame, reintentos=1)
            if resp2["timeout"]:
                break

            msg2 = normalizar_txt(resp2["mensaje"])
            res2, mot2 = clasificar(msg2, timeout=False)

            if res2 != "RENIEC":
                return (frame, msg2, res2, mot2)

            time.sleep(min(4.0, 0.8 * intento + random.random() * 0.8))

        # si no se logró, pasa a la siguiente recarga (hasta 3)

    # extremo: se queda RENIEC
    return (
        frame,
        "Estimado ciudadano, por el momento el servicio no se encuentra disponible. Por favor, intente mas tarde.",
        "RENIEC",
        "Falla del sistema propio de RENIEC"
    )

# ============================================================
# LIMPIEZA DE COLUMNAS UNNAMED
# ============================================================
def eliminar_columnas_unnamed_vacias(df):
    drop_cols = []
    for c in df.columns:
        if str(c).startswith("Unnamed:"):
            serie = df[c]
            all_empty = True
            for v in serie.tolist():
                if pd.isna(v):
                    continue
                if normalizar_txt(v) != "":
                    all_empty = False
                    break
            if all_empty:
                drop_cols.append(c)
    if drop_cols:
        df = df.drop(columns=drop_cols)
    return df

# ============================================================
# FLASK
# ============================================================
@app.route("/", methods=["GET", "POST"])
def index():
    global progreso
    tabla_html = None
    archivo_salida = None
    tiempo_texto = None
    error_msg = None
    exito_msg = None

    if request.method == "POST":
        try:
            if "archivo" not in request.files:
                raise Exception("No se subió archivo.")
            archivo = request.files["archivo"]
            if archivo.filename == "":
                raise Exception("Nombre de archivo vacío.")

            path_excel = os.path.join(UPLOAD_FOLDER, archivo.filename)
            archivo.save(path_excel)

            try:
                df = pd.read_excel(path_excel)
            except:
                raise Exception("El archivo no es un Excel válido (.xlsx).")

            df = eliminar_columnas_unnamed_vacias(df)

            cols_req = ["anio", "ap_paterno", "ap_materno", "nombres"]
            if not all(col in df.columns for col in cols_req):
                raise Exception(f"Faltan columnas obligatorias: {', '.join(cols_req)}")

            if "fecha_del_hecho" not in df.columns:
                df["fecha_del_hecho"] = ""

            df["anio"] = pd.to_numeric(df["anio"], errors="coerce").fillna(0).astype(int).astype(str)
            df["anio"] = df["anio"].replace("0", "")

            df["resultado_reniec"] = ""     # ACTA UBICADA / ACTA NO UBICADA / REVISAR / RENIEC
            df["motivo_revisar"] = ""
            df["mensaje_reniec"] = ""
            df["caracteres_raros"] = ""
            df["uso_fecha"] = "NO"

            progreso["total"] = len(df)
            progreso["procesados"] = 0

            inicio = time.time()

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=False)
                context = browser.new_context()
                page = context.new_page()

                try:
                    frame = navegar_a_defuncion(page)

                    for i, row in df.iterrows():
                        anio = limpiar_dato(row.get("anio"))
                        ap_pat = limpiar_dato(row.get("ap_paterno"))
                        ap_mat = limpiar_dato(row.get("ap_materno"))
                        nombres = limpiar_dato(row.get("nombres"))
                        fecha_del_hecho = limpiar_fecha_del_hecho(row.get("fecha_del_hecho", ""))

                        # validar año
                        if not anio:
                            df.loc[i, "resultado_reniec"] = "REVISAR"
                            df.loc[i, "motivo_revisar"] = "AÑO_INCOMPLETO"
                            df.loc[i, "mensaje_reniec"] = ""
                            df.loc[i, "caracteres_raros"] = ""
                            df.loc[i, "uso_fecha"] = "NO"
                            progreso["procesados"] += 1
                            continue

                        if (not anio.isdigit()) or len(anio) != 4:
                            df.loc[i, "resultado_reniec"] = "REVISAR"
                            df.loc[i, "motivo_revisar"] = "AÑO_INVALIDO"
                            df.loc[i, "mensaje_reniec"] = ""
                            df.loc[i, "caracteres_raros"] = ""
                            df.loc[i, "uso_fecha"] = "NO"
                            progreso["procesados"] += 1
                            continue

                        # revisión nombres
                        ok_buscar, motivo_pre, raros_total = revision_nombre_correcto(ap_pat, ap_mat, nombres)
                        if not ok_buscar:
                            df.loc[i, "resultado_reniec"] = "REVISAR"
                            df.loc[i, "motivo_revisar"] = motivo_pre
                            df.loc[i, "mensaje_reniec"] = ""
                            df.loc[i, "caracteres_raros"] = raros_total
                            df.loc[i, "uso_fecha"] = "NO"
                            progreso["procesados"] += 1
                            continue

                        # escribir
                        limpiar_inputs(frame)
                        limpiar_mensaje_alerta(frame)

                        ok_write = escribir_inputs(frame, anio, ap_pat, ap_mat, nombres)
                        if not ok_write:
                            df.loc[i, "resultado_reniec"] = "REVISAR"
                            df.loc[i, "motivo_revisar"] = "ERROR_ESCRITURA_INPUTS"
                            df.loc[i, "mensaje_reniec"] = leer_mensaje(frame)
                            df.loc[i, "caracteres_raros"] = raros_total
                            df.loc[i, "uso_fecha"] = "NO"
                            progreso["procesados"] += 1
                            continue

                        time.sleep(0.25 + random.random() * 0.35)

                        # buscar paso 1
                        resp = buscar_y_capturar(frame, reintentos=1)
                        if resp["timeout"]:
                            df.loc[i, "resultado_reniec"] = "REVISAR"
                            df.loc[i, "motivo_revisar"] = "TIMEOUT_SIN_RESPUESTA"
                            df.loc[i, "mensaje_reniec"] = leer_mensaje(frame)
                            df.loc[i, "caracteres_raros"] = raros_total
                            df.loc[i, "uso_fecha"] = "NO"
                            progreso["procesados"] += 1
                            continue

                        mensaje = normalizar_txt(resp["mensaje"])
                        uso_fecha = "NO"

                        # si RENIEC caído en paso 1: SOLO buscar repetido (sin reescribir)
                        res_tmp, mot_tmp = clasificar(mensaje, timeout=False)
                        if res_tmp == "RENIEC":
                            mensaje, res_tmp, mot_tmp = resolver_reniec_solo_buscar(frame, mensaje)

                        # si pide fecha: aplicar flujo FECHA corregido
                        if es_pide_fecha(mensaje.upper()):
                            uso_fecha = "SI"
                            if not fecha_del_hecho:
                                df.loc[i, "resultado_reniec"] = "REVISAR"
                                df.loc[i, "motivo_revisar"] = "FALTA_FECHA_DEL_HECHO_EN_EXCEL"
                                df.loc[i, "mensaje_reniec"] = mensaje
                                df.loc[i, "caracteres_raros"] = raros_total
                                df.loc[i, "uso_fecha"] = "SI"
                                progreso["procesados"] += 1
                                continue

                            frame, msg_fin, res_fin, mot_fin = resolver_flujo_fecha_exacto(
                                page=page, frame=frame,
                                anio=anio, ap_pat=ap_pat, ap_mat=ap_mat, nombres=nombres,
                                fecha_del_hecho=fecha_del_hecho
                            )
                            mensaje, res_tmp, mot_tmp = msg_fin, res_fin, mot_fin
                        else:
                            res_tmp, mot_tmp = clasificar(mensaje, timeout=False)

                        df.loc[i, "resultado_reniec"] = res_tmp
                        df.loc[i, "motivo_revisar"] = mot_tmp
                        df.loc[i, "mensaje_reniec"] = mensaje
                        df.loc[i, "caracteres_raros"] = raros_total
                        df.loc[i, "uso_fecha"] = uso_fecha

                        progreso["procesados"] += 1
                        time.sleep(0.45 + random.random() * 0.35)

                except Exception as e:
                    raise Exception(f"Error crítico en el navegador: {str(e)}")
                finally:
                    browser.close()

            tiempo_total_seg = time.time() - inicio
            tiempo_texto = formatear_tiempo(tiempo_total_seg)

            archivo_salida = f"resultado_reniec_{now_stamp()}.xlsx"
            ruta_salida = os.path.join(OUTPUT_FOLDER, archivo_salida)
            df.to_excel(ruta_salida, index=False)

            tabla_html = df.to_html(
                classes="table table-hover align-middle datacrim-table",
                index=False,
                table_id="tablaResultados",
                border=0
            )
            exito_msg = f"Proceso finalizado. Total registros procesados: {len(df)}"

        except Exception as e:
            error_msg = str(e)
            progreso = {"procesados": 0, "total": 0}

    return render_template(
        "index.html",
        tabla=tabla_html,
        archivo=archivo_salida,
        tiempo=tiempo_texto,
        error=error_msg,
        exito=exito_msg
    )

@app.route("/progreso")
def obtener_progreso():
    return jsonify(progreso)

@app.route("/download/<nombre>")
def download(nombre):
    try:
        return send_file(os.path.join(OUTPUT_FOLDER, nombre), as_attachment=True)
    except:
        return "Archivo no encontrado", 404

@app.route("/export_filtrado", methods=["POST"])
def export_filtrado():
    try:
        data = request.json
        if not data:
            return "No hay datos para exportar", 400
        df2 = pd.DataFrame(data)
        nombre = f"filtrado_{now_stamp()}.xlsx"
        ruta = os.path.join(OUTPUT_FOLDER, nombre)
        df2.to_excel(ruta, index=False)
        return send_file(ruta, as_attachment=True)
    except Exception as e:
        return str(e), 500

@app.route("/reiniciar")
def reiniciar():
    global progreso
    progreso = {"procesados": 0, "total": 0}
    return redirect(url_for("index"))

if __name__ == "__main__":
    app.run(debug=True, port=5000)
