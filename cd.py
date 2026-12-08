import glob
import hashlib
import json
import os
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from urllib.parse import quote_plus

import pandas as pd
import requests
import streamlit as st
import google.generativeai as genai

st.set_page_config(page_title="Gestor Musical Avanzado", page_icon="💿", layout="wide", initial_sidebar_state="collapsed")


# --- CREDENCIALES Y CONFIGURACIÓN ---
def obtener_secreto(nombre):
    try:
        if nombre in st.secrets:
            return st.secrets[nombre]
    except Exception:
        pass
    return os.environ.get(nombre, "")


DISCOGS_TOKEN = obtener_secreto("DISCOGS_TOKEN")
GEMINI_API_KEY = obtener_secreto("GEMINI_API_KEY")
GEMINI_MODELO = obtener_secreto("GEMINI_MODELO") or "gemini-3.8-flash"

if not DISCOGS_TOKEN:
    st.error('Falta DISCOGS_TOKEN. Créalo en `.streamlit/secrets.toml` con la línea '
             '`DISCOGS_TOKEN = "tu_token"` (o como variable de entorno) y reinicia la app.')
    st.stop()

ARCHIVO_COLECCION = "mi_coleccion.csv"
ARCHIVO_WISHLIST = "mi_wishlist.csv"

COLS_COLECCION = ["Artista", "Álbum", "Formato", "Año", "País/Edición", "Portada", "Valor_Est_USD",
                  "Discogs_ID", "Sello", "N_Catalogo", "Codigo_Barras", "Estado_Disco", "Estado_Portada",
                  "Precio_Pagado_USD", "Lugar_Compra", "Fecha_Compra", "Notas", "Mi_Matriz",
                  "Portada_3D_Frente", "Portada_3D_Atras", "Lomo_3D_Activo", "Lomo_3D_Pct",
                  "Vel_3D", "Ang_Y_3D", "Ang_X_3D", "Zoom_3D", "Brillo_3D", "Giro_Ini_3D"]
COLS_WISHLIST = ["Artista", "Álbum", "Formato_Deseado", "Año_Lanzamiento", "Portada", "Notas", "Discogs_ID"]
COLS_NUMERICAS = ["Valor_Est_USD", "Precio_Pagado_USD"]
COLS_ESTADO = ["Estado_Disco", "Estado_Portada"]
ESCALA_GROSOR_LOMO = 3 / 5  # grosor de la caja 3D respecto al original (0.5 = mitad, 0.6 = 3/5, 1 = como antes)
EDICIONES_POR_PAGINA = 12  # ediciones que se dibujan por tanda en los resultados de búsqueda
MAX_COMPARAR_MATRIZ = 20  # máximo de ediciones que se consultan a Discogs al comparar matrices
CARPETA_BACKUPS = "backups"
MAX_BACKUPS = 15  # respaldos que se conservan por archivo
MIN_SEGUNDOS_ENTRE_BACKUPS = 30  # evita llenar la carpeta cuando se guarda varias veces seguidas
ESTADOS = ["", "Mint (M)", "Near Mint (NM)", "Very Good Plus (VG+)", "Very Good (VG)", "Good (G)", "Fair / Poor"]
EDITABLES = ["Artista", "Álbum", "Formato", "Año", "País/Edición", "Portada", "Sello", "N_Catalogo", "Codigo_Barras", "Mi_Matriz",
             "Discogs_ID", "Estado_Disco", "Estado_Portada", "Precio_Pagado_USD", "Valor_Est_USD",
             "Lugar_Compra", "Fecha_Compra", "Notas"]


@st.cache_data(ttl=86400, show_spinner=False)
def buscar_opciones_portada_edicion(consulta, discogs_id=""):
    """Busca carátulas priorizando Deezer primero y completando con iTunes, Cover Art Archive y Discogs."""
    opciones = []
    urls_vistas = set()

    def agregar(etiqueta_img, url):
        if url and url not in urls_vistas:
            urls_vistas.add(url)
            opciones.append({"etiqueta": etiqueta_img, "url": url})

    q = str(consulta or "").strip()
    termino = quote_plus(q) if q else ""

    # 1. Deezer API primero (prioridad máxima: carátulas oficiales limpias en alta resolución)
    if termino:
        try:
            r = requests.get(f"https://api.deezer.com/search/album?q={termino}&limit=8", timeout=6)
            if r.status_code == 200:
                for item in r.json().get("data") or []:
                    url = item.get("cover_xl") or item.get("cover_big") or ""
                    if url:
                        artista_dz = (item.get("artist") or {}).get("name", "")
                        titulo_dz = item.get("title", "")
                        nombre = f"{artista_dz} - {titulo_dz}".strip(" -")
                        agregar(f"🎧 Deezer: {nombre[:42]}", url)
        except requests.RequestException:
            pass

    # 2. iTunes Search API (álbumes completos sobre singles/remixes)
    if termino:
        try:
            r = requests.get(
                f"https://itunes.apple.com/search?term={termino}&entity=album&limit=10",
                timeout=6,
            )
            if r.status_code == 200:
                items = r.json().get("results") or []
                items.sort(key=lambda x: (
                    "single" in x.get("collectionName", "").lower() or "mix" in x.get("collectionName", "").lower(),
                    -(x.get("trackCount") or 0),
                ))
                for item in items[:5]:
                    url = item.get("artworkUrl100", "")
                    if url:
                        url_hd = url.replace("100x100bb", "1000x1000bb")
                        nombre = f"{item.get('artistName', '')} - {item.get('collectionName', '')}".strip(" -")
                        agregar(f"🎨 iTunes: {nombre[:42]}", url_hd)
        except requests.RequestException:
            pass

    # 3. MusicBrainz + Cover Art Archive
    if termino:
        try:
            headers_mb = {"User-Agent": "GestorColeccion/5.0 (personal-music-catalog)"}
            r = requests.get(
                f"https://musicbrainz.org/ws/2/release-group/?query={termino}&fmt=json&limit=4",
                headers=headers_mb,
                timeout=6,
            )
            if r.status_code == 200:
                for rg in r.json().get("release-groups") or []:
                    mbid = rg.get("id")
                    if mbid:
                        titulo_mb = rg.get("title", "Álbum")
                        agregar(
                            f"🏛️ Cover Art Archive: {titulo_mb[:34]}",
                            f"https://coverartarchive.org/release-group/{mbid}/front-500",
                        )
        except requests.RequestException:
            pass

    # 4. Discogs: portada primaria del release y masters
    if str(discogs_id or "").strip():
        try:
            rel = obtener_release(str(discogs_id).strip())
            for img in rel.get("images") or []:
                if img.get("type") == "primary":
                    uri = img.get("uri") or ""
                    if uri:
                        agregar("💿 Discogs (Portada principal de tu edición)", uri)
                        break
        except DiscogsError:
            pass

    if q:
        try:
            masters = discogs_get("/database/search", {"type": "master", "q": q, "per_page": 6}).get("results", [])
            for m in masters:
                uri = m.get("cover_image") or ""
                if uri and "spacer.gif" not in uri:
                    agregar(f"📀 Discogs Master: {m.get('title', '')[:34]} ({m.get('year', 's/a')})", uri)
        except DiscogsError:
            pass

    return opciones[:12]


# --- DATOS LOCALES ---
def _respaldar_archivo(archivo):
    """Copia el CSV actual a backups/ antes de sobrescribirlo. Rotativo: conserva los últimos MAX_BACKUPS."""
    try:
        if not os.path.exists(archivo) or os.path.getsize(archivo) == 0:
            return
        os.makedirs(CARPETA_BACKUPS, exist_ok=True)
        base = os.path.splitext(os.path.basename(archivo))[0]
        previos = sorted(glob.glob(os.path.join(CARPETA_BACKUPS, f"{base}_*.csv")))
        if previos and time.time() - os.path.getmtime(previos[-1]) < MIN_SEGUNDOS_ENTRE_BACKUPS:
            return
        shutil.copy(archivo, os.path.join(CARPETA_BACKUPS, f"{base}_{time.strftime('%Y%m%d_%H%M%S')}.csv"))
        for viejo in previos[:max(0, len(previos) + 1 - MAX_BACKUPS)]:
            os.remove(viejo)
    except OSError:
        pass  # un fallo al respaldar nunca debe impedir guardar tus datos


def guardar_csv(df, archivo, sincronizar_sheets=True):
    _respaldar_archivo(archivo)
    df.to_csv(archivo, index=False, sep=";", encoding="utf-8-sig")
    if not sincronizar_sheets:
        return
    try:
        sheet_id, tab_col, tab_wish = _obtener_config_sheets()
        if not sheet_id:
            return
        if archivo == ARCHIVO_WISHLIST:
            escribir_pestana_sheets(df, tab_wish, COLS_WISHLIST)
            _marcar_sync(tab_wish)
        elif archivo == ARCHIVO_COLECCION:
            escribir_pestana_sheets(df, tab_col, COLS_COLECCION)
            _marcar_sync(tab_col)
    except GoogleSheetsError as e:
        st.session_state["aviso_error"] = f"Guardado en local, pero falló Google Sheets: {e}"
    except Exception as e:
        st.session_state["aviso_error"] = f"Guardado en local, pero falló Google Sheets: {e}"


def cargar_datos(archivo, columnas):
    if os.path.exists(archivo):
        with open(archivo, "r", encoding="utf-8-sig", errors="replace") as f:
            primera = f.readline()
        sep = ";" if primera.count(";") >= primera.count(",") else ","
        df = pd.read_csv(archivo, sep=sep, dtype=str, keep_default_na=False)
    else:
        df = pd.DataFrame(columns=columnas)
    for col in columnas:
        if col not in df.columns:
            df[col] = ""
    for col in ("Año", "Año_Lanzamiento", "Discogs_ID"):
        if col in df.columns:
            df[col] = df[col].astype(str).str.replace(r"\.0$", "", regex=True)
    for col in COLS_NUMERICAS:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    if "Lomo_3D_Activo" in df.columns:
        df["Lomo_3D_Activo"] = df["Lomo_3D_Activo"].apply(
            lambda v: "0" if str(v).strip().lower() in ("0", "false", "no") else "1"
        )
    if "Lomo_3D_Pct" in df.columns:
        def _norm_lomo_pct(v):
            s = str(v).strip().replace(",", ".")
            if not s or s.lower() == "nan":
                return "4.2"
            try:
                val = float(s)
                if abs(val - 6.5) < 1e-6:
                    return "4.2"
                return str(min(10.0, max(0.0, val)))
            except ValueError:
                return "4.2"
        df["Lomo_3D_Pct"] = df["Lomo_3D_Pct"].apply(_norm_lomo_pct)
    defaults_3d = {
        "Vel_3D": "1.0",
        "Ang_Y_3D": "-20.0",
        "Ang_X_3D": "5.0",
        "Zoom_3D": "4.05",
        "Brillo_3D": "1.15",
        "Giro_Ini_3D": "1",
    }
    for c_3d, d_val in defaults_3d.items():
        if c_3d in df.columns:
            df[c_3d] = df[c_3d].apply(lambda v, dv=d_val: str(v).strip() if str(v).strip() else dv)
    return df[columnas]


def a_numero(valor):
    try:
        return float(str(valor).replace(",", "."))
    except (TypeError, ValueError):
        return float("nan")


def agregar_fila(df, archivo, fila):
    guardar_csv(pd.concat([df, pd.DataFrame([fila])], ignore_index=True), archivo)


# --- INTEGRACIÓN CON GOOGLE SHEETS ---
# Este bloque va ANTES de cargar los datos: Streamlit ejecuta el script de arriba abajo y guardar_csv() ya lo usa
# al arrancar (carga inicial y guardado 3D desde la URL).
ARCHIVO_META_SYNC = ".gsheet_sync_meta.json"


def _leer_meta_sync(titulo):
    """Momento (timestamp) de la última sincronización correcta de una pestaña. Se guarda en disco para que
    sobreviva entre sesiones (antes se perdía al recargar la página y siempre ganaba el CSV local)."""
    try:
        with open(ARCHIVO_META_SYNC, "r", encoding="utf-8") as f:
            return float((json.load(f) or {}).get(titulo, 0.0) or 0.0)
    except (OSError, ValueError, TypeError):
        return 0.0


def _marcar_sync(titulo):
    try:
        try:
            with open(ARCHIVO_META_SYNC, "r", encoding="utf-8") as f:
                datos = json.load(f) or {}
        except (OSError, ValueError):
            datos = {}
        datos[titulo] = time.time()
        with open(ARCHIVO_META_SYNC, "w", encoding="utf-8") as f:
            json.dump(datos, f)
    except OSError:
        pass


class GoogleSheetsError(Exception):
    pass


def _extraer_sheet_id(raw_val):
    s = str(raw_val or "").strip()
    if not s:
        return ""
    if "/d/" in s:
        parte = s.split("/d/", 1)[1]
        return parte.split("/", 1)[0].split("?", 1)[0].strip()
    return s


def _cargar_credenciales_service_account():
    raw_json = obtener_secreto("GCP_SERVICE_ACCOUNT_JSON") or obtener_secreto("GOOGLE_SHEETS_CREDENTIALS_JSON")
    if isinstance(raw_json, dict):
        return dict(raw_json)
    if isinstance(raw_json, str) and raw_json.strip():
        s = raw_json.strip()
        if os.path.isfile(s):
            with open(s, "r", encoding="utf-8") as f:
                return json.load(f)
        return json.loads(s)
    try:
        if "gcp_service_account" in st.secrets:
            return dict(st.secrets["gcp_service_account"])
    except Exception:
        pass
    raise GoogleSheetsError(
        "Faltan credenciales de Google Service Account. Configura `GCP_SERVICE_ACCOUNT_JSON` "
        "(o `[gcp_service_account]` en `.streamlit/secrets.toml`)."
    )


def _obtener_config_sheets():
    sheet_id = _extraer_sheet_id(
        obtener_secreto("GOOGLE_SHEET_ID")
        or obtener_secreto("GSHEET_ID")
        or obtener_secreto("SPREADSHEET_ID")
    )
    tab_col = str(obtener_secreto("GOOGLE_SHEET_TAB_COLECCION") or "Coleccion").strip() or "Coleccion"
    tab_wish = str(obtener_secreto("GOOGLE_SHEET_TAB_WISHLIST") or "Wishlist").strip() or "Wishlist"
    return sheet_id, tab_col, tab_wish


@st.cache_resource(show_spinner=False)
def _cliente_gspread_cacheado(creds_json_str):
    try:
        import gspread
        from google.oauth2.service_account import Credentials
    except ImportError as e:
        raise GoogleSheetsError(
            "Faltan librerías para Google Sheets. Instala: `pip install gspread google-auth`"
        ) from e

    info = json.loads(creds_json_str)
    alcances = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_info(info, scopes=alcances)
    gc = gspread.authorize(creds)
    if hasattr(gc, "set_timeout"):
        gc.set_timeout(20)
    return gc


def obtener_cliente_sheets():
    info = _cargar_credenciales_service_account()
    creds_str = json.dumps(info, sort_keys=True)
    try:
        return _cliente_gspread_cacheado(creds_str)
    except GoogleSheetsError:
        raise
    except Exception as e:
        raise GoogleSheetsError(f"Error al autenticar con Google Sheets: {e}") from e


def _obtener_o_crear_worksheet(spreadsheet, titulo_pestana, columnas):
    from gspread.exceptions import WorksheetNotFound
    try:
        return spreadsheet.worksheet(titulo_pestana)
    except WorksheetNotFound:
        pass
    filas_ini = max(len(columnas) + 5, 50)
    cols_ini = max(len(columnas) + 2, 26)
    ws = spreadsheet.add_worksheet(title=titulo_pestana, rows=filas_ini, cols=cols_ini)
    ws.append_row([str(c) for c in columnas], value_input_option="USER_ENTERED")
    return ws


def _normalizar_df_sheets(df, columnas):
    if df is None or df.empty:
        out = pd.DataFrame(columns=columnas)
    else:
        out = df.copy()
        for col in columnas:
            if col not in out.columns:
                out[col] = ""
        out = out[columnas]

    for col in ("Año", "Año_Lanzamiento", "Discogs_ID"):
        if col in out.columns:
            out[col] = out[col].astype(str).str.replace(r"\.0$", "", regex=True).replace("nan", "")

    for col in COLS_NUMERICAS:
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce")

    if "Lomo_3D_Activo" in out.columns:
        out["Lomo_3D_Activo"] = out["Lomo_3D_Activo"].apply(
            lambda v: "0" if str(v).strip().lower() in ("0", "false", "no") else "1"
        )
    if "Lomo_3D_Pct" in out.columns:
        def _norm_lomo_pct_sheets(v):
            s = str(v).strip().replace(",", ".")
            if not s or s.lower() == "nan":
                return "4.2"
            try:
                val = float(s)
                if abs(val - 6.5) < 1e-6:
                    return "4.2"
                return str(min(10.0, max(0.0, val)))
            except ValueError:
                return "4.2"
        out["Lomo_3D_Pct"] = out["Lomo_3D_Pct"].apply(_norm_lomo_pct_sheets)
    defaults_3d = {
        "Vel_3D": "1.0",
        "Ang_Y_3D": "-20.0",
        "Ang_X_3D": "5.0",
        "Zoom_3D": "4.05",
        "Brillo_3D": "1.15",
        "Giro_Ini_3D": "1",
    }
    for c_3d, d_val in defaults_3d.items():
        if c_3d in out.columns:
            out[c_3d] = out[c_3d].apply(
                lambda v, dv=d_val: str(v).strip() if str(v).strip() and str(v).strip().lower() != "nan" else dv
            )
    return out


def leer_pestana_sheets(titulo_pestana, columnas):
    sheet_id, _, _ = _obtener_config_sheets()
    if not sheet_id:
        raise GoogleSheetsError("Falta `GOOGLE_SHEET_ID` en secrets o variables de entorno.")
    gc = obtener_cliente_sheets()
    try:
        sh = gc.open_by_key(sheet_id)
        ws = _obtener_o_crear_worksheet(sh, titulo_pestana, columnas)
        valores = ws.get_all_values()
    except GoogleSheetsError:
        raise
    except Exception as e:
        raise GoogleSheetsError(f"No se pudo leer la pestaña '{titulo_pestana}': {e}") from e

    if not valores:
        return _normalizar_df_sheets(pd.DataFrame(columns=columnas), columnas)

    encabezados = [str(h).strip() for h in valores[0]]
    filas = valores[1:]
    if not encabezados or all(h == "" for h in encabezados):
        return _normalizar_df_sheets(pd.DataFrame(columns=columnas), columnas)

    registros = []
    for fila in filas:
        if not any(str(celda).strip() for celda in fila):
            continue
        reg = {}
        for idx_c, h in enumerate(encabezados):
            if not h:
                continue
            reg[h] = fila[idx_c] if idx_c < len(fila) else ""
        registros.append(reg)

    df_raw = pd.DataFrame(registros, columns=encabezados) if registros else pd.DataFrame(columns=columnas)
    return _normalizar_df_sheets(df_raw, columnas)


def _valor_a_celda_sheets(val):
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    try:
        if pd.isna(val):
            return ""
    except (TypeError, ValueError):
        pass
    if isinstance(val, (int, float)):
        return val
    s = str(val)
    return "" if s.lower() == "nan" else s


@st.cache_resource(show_spinner=False)
def _cache_worksheets():
    """{(sheet_id, pestaña): worksheet}. Evita 2 consultas a la API en cada guardado."""
    return {}


def _a1(fila, col):
    letras = ""
    while col:
        col, resto = divmod(col - 1, 26)
        letras = chr(65 + resto) + letras
    return f"{letras}{fila}"


def escribir_pestana_sheets(df, titulo_pestana, columnas):
    sheet_id, _, _ = _obtener_config_sheets()
    if not sheet_id:
        raise GoogleSheetsError("Falta `GOOGLE_SHEET_ID` en secrets o variables de entorno.")
    gc = obtener_cliente_sheets()
    df_limpio = _normalizar_df_sheets(df, columnas)

    encabezados = [str(c) for c in columnas]
    matriz = [encabezados]
    for _, fila in df_limpio.iterrows():
        matriz.append([_valor_a_celda_sheets(fila[c]) for c in columnas])

    cache = _cache_worksheets()
    clave = (sheet_id, titulo_pestana)
    ultimo_error = None
    for _intento in range(2):  # si la hoja en caché quedó obsoleta, se reintenta una vez con una nueva
        try:
            ws = cache.get(clave)
            if ws is None:
                ws = _obtener_o_crear_worksheet(gc.open_by_key(sheet_id), titulo_pestana, columnas)
                cache[clave] = ws
            req_filas = max(len(matriz) + 10, 50)
            req_cols = max(len(encabezados) + 2, 26)
            if ws.row_count < req_filas:
                ws.add_rows(req_filas - ws.row_count)
            if ws.col_count < req_cols:
                ws.add_cols(req_cols - ws.col_count)
            # Primero se escribe lo nuevo y DESPUÉS se limpia lo que sobra. Antes se hacía clear() primero, y un
            # fallo a mitad de camino dejaba la hoja vacía.
            ws.update(range_name="A1", values=matriz, value_input_option="USER_ENTERED")
            sobrantes = []
            if ws.row_count > len(matriz):
                sobrantes.append(f"A{len(matriz) + 1}:{_a1(ws.row_count, ws.col_count)}")
            if ws.col_count > len(encabezados):
                sobrantes.append(f"{_a1(1, len(encabezados) + 1)}:{_a1(len(matriz), ws.col_count)}")
            if sobrantes:
                ws.batch_clear(sobrantes)
            return
        except GoogleSheetsError:
            raise
        except Exception as e:
            cache.pop(clave, None)
            ultimo_error = e
    raise GoogleSheetsError(f"No se pudo escribir en la pestaña '{titulo_pestana}': {ultimo_error}") from ultimo_error


def sincronizar_bidireccional_sheets(
    archivo_local,
    columnas,
    titulo_pestana,
    respaldar_antes=True,
):
    """Sincroniza CSV local y Google Sheets usando la última modificación como referencia."""
    df_local = cargar_datos(archivo_local, columnas)
    df_remoto = leer_pestana_sheets(titulo_pestana, columnas)

    mtime_local = os.path.getmtime(archivo_local) if os.path.exists(archivo_local) else 0.0
    ultima_sync_ts = _leer_meta_sync(titulo_pestana)

    if df_remoto.empty and not df_local.empty:
        escribir_pestana_sheets(df_local, titulo_pestana, columnas)
        _marcar_sync(titulo_pestana)
        return df_local, "Subido CSV local → Google Sheets (hoja vacía)"

    if df_local.empty and not df_remoto.empty:
        guardar_csv(df_remoto, archivo_local, sincronizar_sheets=False)
        _marcar_sync(titulo_pestana)
        return df_remoto, "Descargado Google Sheets → CSV local"

    if mtime_local > ultima_sync_ts + 1.0:
        escribir_pestana_sheets(df_local, titulo_pestana, columnas)
        _marcar_sync(titulo_pestana)
        return df_local, "Actualizado Google Sheets desde cambios locales"

    if respaldar_antes and not df_local.empty:
        _respaldar_archivo(archivo_local)
    guardar_csv(df_remoto, archivo_local, sincronizar_sheets=False)
    _marcar_sync(titulo_pestana)
    return df_remoto, "Actualizado CSV local desde Google Sheets"


def render_panel_google_sheets(
    df_c=None,
    df_w=None,
    archivo_col=None,
    archivo_wish=None,
    cols_col=None,
    cols_wish=None,
):
    """Panel reutilizable para probar conexión, subir/bajar o sincronizar Colección y Wishlist con Google Sheets."""
    a_col = archivo_col or globals().get("ARCHIVO_COLECCION", "mi_coleccion.csv")
    a_wish = archivo_wish or globals().get("ARCHIVO_WISHLIST", "mi_wishlist.csv")
    c_col = list(cols_col or COLS_COLECCION)
    c_wish = list(cols_wish or COLS_WISHLIST)
    sheet_id, tab_col, tab_wish = _obtener_config_sheets()

    with st.expander("☁️ Google Sheets (sincronización y respaldo)", expanded=False):
        st.caption(
            f"Hoja configurada: `{sheet_id or 'no definida'}` · Pestañas: `{tab_col}` y `{tab_wish}`"
        )
        b1, b2, b3, b4 = st.columns(4)

        if b1.button("🔌 Probar conexión", key="gs_btn_test", use_container_width=True):
            try:
                gc = obtener_cliente_sheets()
                if not sheet_id:
                    st.warning("Credenciales válidas, pero falta `GOOGLE_SHEET_ID`.")
                else:
                    sh = gc.open_by_key(sheet_id)
                    st.success(f"Conectado a: **{sh.title}**")
            except GoogleSheetsError as e:
                st.error(str(e))

        if b2.button("⬆️ Subir CSV → Sheets", key="gs_btn_up", use_container_width=True):
            try:
                d_c = df_c if df_c is not None else cargar_datos(a_col, c_col)
                d_w = df_w if df_w is not None else cargar_datos(a_wish, c_wish)
                escribir_pestana_sheets(d_c, tab_col, c_col)
                _marcar_sync(tab_col)
                escribir_pestana_sheets(d_w, tab_wish, c_wish)
                _marcar_sync(tab_wish)
                st.session_state["aviso"] = "Colección y Wishlist subidas a Google Sheets."
                st.rerun()
            except GoogleSheetsError as e:
                st.error(str(e))

        if b3.button("⬇️ Bajar Sheets → CSV", key="gs_btn_down", use_container_width=True):
            try:
                d_c = leer_pestana_sheets(tab_col, c_col)
                d_w = leer_pestana_sheets(tab_wish, c_wish)
                guardar_csv(d_c, a_col, sincronizar_sheets=False)
                guardar_csv(d_w, a_wish, sincronizar_sheets=False)
                _marcar_sync(tab_col)
                _marcar_sync(tab_wish)
                st.session_state["aviso"] = "Datos descargados desde Google Sheets a los CSV locales."
                st.rerun()
            except GoogleSheetsError as e:
                st.error(str(e))

        if b4.button("🔄 Sincronizar", key="gs_btn_sync", use_container_width=True):
            try:
                _, msg_c = sincronizar_bidireccional_sheets(a_col, c_col, tab_col)
                _, msg_w = sincronizar_bidireccional_sheets(a_wish, c_wish, tab_wish)
                st.session_state["aviso"] = f"Sincronización completada ({msg_c}; {msg_w})."
                st.rerun()
            except GoogleSheetsError as e:
                st.error(str(e))


@st.cache_resource(show_spinner=False)
def _estado_arranque_sheets():
    """{archivo: True} de lo que ya se cargó desde Sheets en este proceso (se hace una sola vez por arranque)."""
    return {}


def _cargar_con_respaldo_sheets(archivo, columnas, idx_tab):
    """Google Sheets es la fuente de verdad: en Streamlit Cloud el CSV local es efímero (o viene del repositorio y
    puede estar desactualizado). La primera vez que arranca el proceso se descarga la pestaña y sustituye al CSV
    local. Antes solo se leía Sheets si el CSV no existía, así que un CSV viejo ganaba siempre y pisaba la hoja."""
    df = cargar_datos(archivo, columnas)
    try:
        cfg = _obtener_config_sheets()
    except Exception:
        return df
    if not cfg[0]:
        return df
    estado = _estado_arranque_sheets()
    if estado.get(archivo):
        return df
    estado[archivo] = True  # se marca antes de consultar: si falla, no se reintenta en cada rerun
    try:
        df_rem = leer_pestana_sheets(cfg[idx_tab], columnas)
    except Exception as e:
        st.session_state["aviso_error"] = f"No se pudo leer Google Sheets al arrancar; se usa el CSV local: {e}"
        return df
    if df_rem.empty:
        return df
    filas_locales = len(df)
    if filas_locales and filas_locales != len(df_rem):
        st.session_state["aviso"] = (
            f"Se cargó Google Sheets ({len(df_rem)} filas); el CSV local tenía {filas_locales}. "
            f"La copia del CSV anterior quedó en `{CARPETA_BACKUPS}/`."
        )
    _respaldar_archivo(archivo)
    guardar_csv(df_rem, archivo, sincronizar_sheets=False)
    _marcar_sync(cfg[idx_tab])
    return cargar_datos(archivo, columnas)


df_col = _cargar_con_respaldo_sheets(ARCHIVO_COLECCION, COLS_COLECCION, 1)
df_wish = _cargar_con_respaldo_sheets(ARCHIVO_WISHLIST, COLS_WISHLIST, 2)


def _aplicar_nav_ficha_desde_url():
    """Permite cambiar al álbum anterior/siguiente desde teclas ← / → dentro de la ficha."""
    raw_nav = st.query_params.get("nav_ficha")
    if not raw_nav:
        return
    try:
        payload = json.loads(raw_nav)
        idx_actual = int(payload.get("idx", -1))
        delta = int(payload.get("delta", 0))
        orden_vis = st.session_state.get("orden_coleccion_visible") or list(df_col.index)
        orden_vis = [int(i) for i in orden_vis if int(i) in df_col.index]
        if orden_vis and idx_actual in orden_vis and delta in (-1, 1):
            pos = orden_vis.index(idx_actual)
            nuevo_pos = (pos + delta) % len(orden_vis)
            st.session_state["reabrir_ficha_idx"] = orden_vis[nuevo_pos]
        elif idx_actual in df_col.index:
            st.session_state["reabrir_ficha_idx"] = idx_actual
    except Exception:
        pass
    finally:
        try:
            del st.query_params["nav_ficha"]
        except Exception:
            pass


_aplicar_nav_ficha_desde_url()


def _aplicar_payload_3d(payload, mantener_fs=False):
    """Guarda en df_col, session_state y CSV/Sheets los ajustes recibidos desde el visor 3D."""
    idx_p = int(payload.get("idx", -1))
    if idx_p not in df_col.index:
        return False
    frente_u = str(payload.get("frente_url", "") or "").strip()
    atras_u = str(payload.get("atras_url", "") or "").strip()
    lomo_on = bool(payload.get("lomo_on", True))
    lomo_pct = min(10.0, max(0.0, float(payload.get("lomo_pct", 4.2))))
    vel = float(payload.get("vel", 1.0))
    ang_y = float(payload.get("ang_y", -20.0))
    ang_x = float(payload.get("ang_x", 5.0))
    zoom = float(payload.get("zoom", 4.05))
    brillo = float(payload.get("brillo", 1.15))
    giro_ini = bool(payload.get("giro_ini", True))

    if frente_u:
        df_col.loc[idx_p, "Portada_3D_Frente"] = frente_u
        st.session_state[f"3d_frente_url_{idx_p}"] = frente_u
        st.session_state[f"_last_csv_frente_{idx_p}"] = frente_u
    atras_norm = atras_u if atras_u else "__NONE__"
    df_col.loc[idx_p, "Portada_3D_Atras"] = atras_norm
    st.session_state[f"3d_atras_url_{idx_p}"] = atras_u
    st.session_state[f"_last_csv_atras_{idx_p}"] = atras_norm
    df_col.loc[idx_p, "Lomo_3D_Activo"] = "1" if lomo_on else "0"
    st.session_state[f"3d_lomo_on_{idx_p}"] = lomo_on
    df_col.loc[idx_p, "Lomo_3D_Pct"] = str(lomo_pct)
    st.session_state[f"3d_lomo_pct_{idx_p}"] = lomo_pct
    df_col.loc[idx_p, "Vel_3D"] = str(vel)
    st.session_state[f"3d_vel_{idx_p}"] = vel
    df_col.loc[idx_p, "Ang_Y_3D"] = str(ang_y)
    st.session_state[f"3d_ang_y_{idx_p}"] = ang_y
    df_col.loc[idx_p, "Ang_X_3D"] = str(ang_x)
    st.session_state[f"3d_ang_x_{idx_p}"] = ang_x
    df_col.loc[idx_p, "Zoom_3D"] = str(zoom)
    st.session_state[f"3d_zoom_{idx_p}"] = zoom
    df_col.loc[idx_p, "Brillo_3D"] = str(brillo)
    st.session_state[f"3d_brillo_{idx_p}"] = brillo
    df_col.loc[idx_p, "Giro_Ini_3D"] = "1" if giro_ini else "0"
    st.session_state[f"3d_giro_ini_{idx_p}"] = giro_ini

    guardar_csv(df_col, ARCHIVO_COLECCION)
    st.session_state[f"3d_guardado_msg_{idx_p}"] = "Ajustes 3D guardados en la ficha."
    st.session_state["reabrir_ficha_idx"] = idx_p
    if mantener_fs:
        st.session_state["mantener_fs_idx"] = idx_p
        st.session_state["mantener_drawer_idx"] = bool(payload.get("drawer_abierto", True))
    return True


def _aplicar_guardado_3d_desde_url():
    """Aplica cambios del editor 3D en pantalla completa enviados vía query_params (respaldo)."""
    raw = st.query_params.get("save_3d")
    if not raw:
        return
    try:
        payload = json.loads(raw)
        _aplicar_payload_3d(payload, mantener_fs=True)
    except Exception as e:
        st.session_state["aviso_error"] = f"No se pudieron guardar los ajustes 3D: {e}"
    finally:
        try:
            del st.query_params["save_3d"]
        except Exception:
            pass


_aplicar_guardado_3d_desde_url()


# --- DISCOGS E IMÁGENES DIGITALES ---
class DiscogsError(Exception):
    pass


def discogs_get(ruta, params=None):
    headers = {"User-Agent": "GestorColeccion/5.0", "Authorization": f"Discogs token={DISCOGS_TOKEN}"}
    try:
        r = requests.get(f"https://api.discogs.com{ruta}", params=params, headers=headers, timeout=15)
    except requests.RequestException as e:
        raise DiscogsError(f"No se pudo conectar con Discogs: {e}")
    if r.status_code == 401:
        raise DiscogsError("Discogs rechazó el token. Revisa DISCOGS_TOKEN.")
    if r.status_code == 429:
        raise DiscogsError("Demasiadas consultas seguidas a Discogs. Espera un minuto.")
    if r.status_code != 200:
        raise DiscogsError(f"Discogs respondió con el error {r.status_code}.")
    return r.json()


@st.cache_data(ttl=21600, persist="disk", show_spinner=False)  # 6 h; el botón «Actualizar precios» sigue consultando en vivo
def obtener_release(release_id):
    return discogs_get(f"/releases/{release_id}")


@st.cache_resource
def _cache_portadas():
    """Diccionario compartido {(artista, álbum): (timestamp, url_base)}. Solo guarda respuestas válidas."""
    return {}


def _clave_portada(artista, album):
    return (str(artista or "").strip().lower(), str(album or "").strip().lower())


def _portada_en_cache(clave, cache):
    dato = cache.get(clave)
    return dato is not None and time.time() - dato[0] < 86400


def _portada_base(artista, album, cache):
    """Consulta iTunes (sin llamadas a streamlit, apta para hilos).
    Los fallos de red o de límite de consultas lanzan excepción y NO se cachean.
    'No hay carátula' (lista vacía) sí es una respuesta válida y se cachea."""
    clave = _clave_portada(artista, album)
    if _portada_en_cache(clave, cache):
        return cache[clave][1]
    termino = quote_plus(f"{artista} {album}".strip())
    r = requests.get(f"https://itunes.apple.com/search?term={termino}&entity=album&limit=3", timeout=6)
    if r.status_code != 200:
        raise ValueError(f"iTunes respondió {r.status_code}")
    resultados = r.json().get("results") or []
    url = resultados[0].get("artworkUrl100", "") if resultados else ""
    cache[clave] = (time.time(), url)
    return url


def buscar_portada_digital(artista, album, tamano=1000):
    """Carátula digital limpia desde iTunes en el tamaño pedido (sin comprobaciones HEAD)."""
    if not artista and not album:
        return ""
    try:
        base = _portada_base(artista, album, _cache_portadas())
    except (requests.RequestException, ValueError):
        return ""
    return base.replace("100x100bb", f"{tamano}x{tamano}bb") if base else ""


def precargar_portadas(pares, max_workers=6):
    """Consulta en paralelo los pares (artista, álbum) únicos que aún no están en caché."""
    cache = _cache_portadas()
    pendientes = [p for p in dict.fromkeys(pares)
                  if (p[0] or p[1]) and not _portada_en_cache(_clave_portada(*p), cache)]
    if not pendientes:
        return

    def _tarea(par):
        try:
            _portada_base(par[0], par[1], cache)
        except (requests.RequestException, ValueError):
            pass

    with ThreadPoolExecutor(max_workers=min(max_workers, len(pendientes))) as pool:
        list(pool.map(_tarea, pendientes))


def obtener_opciones_portada(elegido, release_detalle=None):
    """Devuelve diccionario {etiqueta: url} con la portada digital limpia y las fotos del release en Discogs."""
    opciones = {}
    artista, album = separar_titulo(elegido.get("title", ""))
    digital = buscar_portada_digital(artista, album, tamano=1000)
    if digital:
        opciones["🎨 Carátula digital limpia (recomendada)"] = digital

    portada_busqueda = elegido.get("cover_image") or elegido.get("thumb", "")
    if portada_busqueda and "spacer.gif" not in portada_busqueda:
        opciones["📸 Foto principal de esta edición (Discogs)"] = portada_busqueda

    if release_detalle:
        imagenes = release_detalle.get("images") or []
        for idx_img, img in enumerate(imagenes[:6], start=1):
            uri = img.get("uri") or img.get("uri150")
            if uri and uri not in opciones.values():
                tipo = "Primaria" if img.get("type") == "primary" else "Secundaria"
                opciones[f"💿 Discogs galería #{idx_img} ({tipo})"] = uri
    return opciones


def buscar_discogs(params):
    base = {"type": "release", "per_page": 50}
    return discogs_get("/database/search", {**base, **params}).get("results", [])


def datos_release(rel):
    """Resume la ficha completa de una edición en campos simples."""
    sellos = rel.get("labels") or []
    ids = rel.get("identifiers") or []
    formatos = [", ".join([f.get("name", "")] + (f.get("descriptions") or [])) for f in rel.get("formats") or []]
    precio = rel.get("lowest_price")
    if isinstance(precio, dict):
        precio = precio.get("value")
    return {
        "sello": ", ".join(sorted({s["name"] for s in sellos if s.get("name")})),
        "catalogo": ", ".join(sorted({s["catno"] for s in sellos if s.get("catno")})),
        "barras": ", ".join(i["value"] for i in ids if i.get("type") == "Barcode" and i.get("value")),
        "codigos": [f"{i.get('type')}: {i['value']}" for i in ids if i.get("type") != "Barcode" and i.get("value")],
        "formato": " | ".join(formatos),
        "pais": rel.get("country", ""),
        "año": rel.get("year", ""),
        "notas": rel.get("notes", ""),
        "canciones": rel.get("tracklist") or [],
        "precio": precio,
        "en_venta": rel.get("num_for_sale"),
        "imagenes": rel.get("images") or [],
    }


def texto_precio(precio):
    return "sin copias en venta" if precio is None else f"${float(precio):.2f} USD"


def separar_titulo(titulo):
    partes = titulo.split(" - ", 1)
    artista = re.sub(r"\s\(\d+\)$", "", partes[0]).strip()
    album = partes[1].strip() if len(partes) > 1 else "Desconocido"
    return artista, album


def etiqueta(r):
    sello = ", ".join(r.get("label", [])[:1])
    return (f"{r.get('title', '?')} | {', '.join(r.get('format', []))} | {r.get('year', 's/a')} | "
            f"{r.get('country', '?')} | {sello} {r.get('catno', '')}")


# --- EXPORTACIÓN A EXCEL Y PDF ---
@st.cache_data(show_spinner=False)
def generar_excel_coleccion(df_col, df_wish):
    """Genera un archivo Excel (.xlsx) estilizado con fórmulas, enlaces y pestaña de resumen."""
    try:
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        return None

    wb = openpyxl.Workbook()
    ws_col = wb.active
    ws_col.title = "Colección"

    fill_header = PatternFill("solid", fgColor="1F2937")
    font_header = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    fill_zebra = PatternFill("solid", fgColor="F3F4F6")
    fill_total = PatternFill("solid", fgColor="E5E7EB")
    font_total = Font(name="Calibri", size=11, bold=True)
    font_link = Font(name="Calibri", size=10, color="1D4ED8", underline="single")
    borde_suave = Border(
        left=Side(style="thin", color="D1D5DB"),
        right=Side(style="thin", color="D1D5DB"),
        top=Side(style="thin", color="D1D5DB"),
        bottom=Side(style="thin", color="D1D5DB"),
    )

    cols_3d_ocultas = {
        "Portada", "Portada_3D_Frente", "Portada_3D_Atras", "Lomo_3D_Activo", "Lomo_3D_Pct",
        "Vel_3D", "Ang_Y_3D", "Ang_X_3D", "Zoom_3D", "Brillo_3D", "Giro_Ini_3D"
    }
    cols_export = [c for c in df_col.columns if c not in cols_3d_ocultas]
    df_exp = df_col[cols_export].copy()

    headers = cols_export + ["Diferencia_USD"]
    ws_col.append(headers)

    for col_idx in range(1, len(headers) + 1):
        celda = ws_col.cell(row=1, column=col_idx)
        celda.fill = fill_header
        celda.font = font_header
        celda.alignment = Alignment(horizontal="center", vertical="center")
        celda.border = borde_suave
    ws_col.row_dimensions[1].height = 24

    idx_pagado = headers.index("Precio_Pagado_USD") + 1
    idx_valor = headers.index("Valor_Est_USD") + 1
    idx_id = headers.index("Discogs_ID") + 1
    idx_dif = len(headers)

    letra_pagado = get_column_letter(idx_pagado)
    letra_valor = get_column_letter(idx_valor)

    for row_num, (_, fila) in enumerate(df_exp.iterrows(), start=2):
        valores = []
        for col in cols_export:
            val = fila[col]
            valores.append(None if pd.isna(val) or val == "" else val)
        valores.append(
            f"=IF(AND(ISNUMBER({letra_valor}{row_num}),ISNUMBER({letra_pagado}{row_num})),"
            f"{letra_valor}{row_num}-{letra_pagado}{row_num},0)"
        )
        ws_col.append(valores)

        for col_idx in range(1, len(headers) + 1):
            c = ws_col.cell(row=row_num, column=col_idx)
            c.border = borde_suave
            if row_num % 2 == 1:
                c.fill = fill_zebra
            if col_idx in (idx_pagado, idx_valor, idx_dif):
                c.number_format = "$#,##0.00"
                c.alignment = Alignment(horizontal="right")

        id_val = ws_col.cell(row=row_num, column=idx_id).value
        if id_val:
            c_id = ws_col.cell(row=row_num, column=idx_id)
            c_id.hyperlink = f"https://www.discogs.com/release/{id_val}"
            c_id.font = font_link

    if not df_exp.empty:
        fila_tot = len(df_exp) + 2
        ws_col.cell(row=fila_tot, column=1, value="TOTAL").font = font_total
        for col_idx in (idx_pagado, idx_valor, idx_dif):
            letra = get_column_letter(col_idx)
            c = ws_col.cell(row=fila_tot, column=col_idx, value=f"=SUM({letra}2:{letra}{fila_tot - 1})")
            c.font = font_total
            c.number_format = "$#,##0.00"
        for col_idx in range(1, len(headers) + 1):
            ws_col.cell(row=fila_tot, column=col_idx).fill = fill_total
            ws_col.cell(row=fila_tot, column=col_idx).border = borde_suave

    ws_col.freeze_panes = "A2"
    ws_col.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(len(df_exp) + 1, 1)}"

    for col_idx in range(1, len(headers) + 1):
        letra = get_column_letter(col_idx)
        max_len = max(
            (len(str(ws_col.cell(row=r, column=col_idx).value or "")) for r in range(1, len(df_exp) + 2)),
            default=10,
        )
        ws_col.column_dimensions[letra].width = min(max(max_len + 3, 12), 36)

    # Hoja 2: Wishlist
    ws_wish = wb.create_sheet("Wishlist")
    ws_wish.append(list(df_wish.columns))
    for col_idx in range(1, len(df_wish.columns) + 1):
        c = ws_wish.cell(row=1, column=col_idx)
        c.fill = fill_header
        c.font = font_header
        c.border = borde_suave
    for row_num, (_, fila) in enumerate(df_wish.iterrows(), start=2):
        ws_wish.append([None if pd.isna(fila[col]) or fila[col] == "" else fila[col] for col in df_wish.columns])
        for col_idx in range(1, len(df_wish.columns) + 1):
            c = ws_wish.cell(row=row_num, column=col_idx)
            c.border = borde_suave
            if row_num % 2 == 1:
                c.fill = fill_zebra
    ws_wish.freeze_panes = "A2"
    for col_idx in range(1, len(df_wish.columns) + 1):
        letra = get_column_letter(col_idx)
        max_len = max(
            (len(str(ws_wish.cell(row=r, column=col_idx).value or "")) for r in range(1, len(df_wish) + 2)),
            default=12,
        )
        ws_wish.column_dimensions[letra].width = min(max(max_len + 3, 14), 40)

    # Hoja 3: Resumen ejecutivo
    ws_res = wb.create_sheet("Resumen")
    ws_res.append(["Indicador", "Valor"])
    ws_res.cell(1, 1).fill = fill_header
    ws_res.cell(1, 1).font = font_header
    ws_res.cell(1, 2).fill = fill_header
    ws_res.cell(1, 2).font = font_header

    total_discos = len(df_exp)
    enlazados = int((df_col["Discogs_ID"] != "").sum())
    ws_res.append(["Total de discos en colección", total_discos])
    ws_res.append(["Discos enlazados a Discogs", enlazados])
    ws_res.append(["Total en Wishlist", len(df_wish)])
    if total_discos > 0:
        fila_tot = total_discos + 2
        ws_res.append(["Total pagado (USD)", f"=Colección!{letra_pagado}{fila_tot}"])
        ws_res.append(["Valor estimado Discogs (USD)", f"=Colección!{letra_valor}{fila_tot}"])
        ws_res.append(["Diferencia estimada (USD)", f"=Colección!{get_column_letter(idx_dif)}{fila_tot}"])
        for r_idx in (5, 6, 7):
            ws_res.cell(r_idx, 2).number_format = "$#,##0.00"

    ws_res.column_dimensions["A"].width = 32
    ws_res.column_dimensions["B"].width = 20

    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


@st.cache_data(show_spinner=False)
def generar_pdf_coleccion(df):
    """Genera un inventario PDF limpio con fpdf2."""
    try:
        from fpdf import FPDF
    except ImportError:
        return None

    def limpiar_txt(t):
        return str(t or "").encode("latin-1", "replace").decode("latin-1")

    pdf = FPDF(orientation="L", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=12)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 15)
    pdf.cell(0, 9, limpiar_txt("Inventario de Coleccion Musical"), ln=True)

    con_id = df[df["Discogs_ID"] != ""]
    val_est = con_id["Valor_Est_USD"].sum() if not con_id.empty else 0.0
    val_pag = df["Precio_Pagado_USD"].sum() if not df.empty else 0.0
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(
        0,
        7,
        limpiar_txt(f"Total discos: {len(df)} | Valor estimado Discogs: ${val_est:,.2f} USD | Total pagado: ${val_pag:,.2f} USD"),
        ln=True,
    )
    pdf.ln(3)

    anchos = [52, 62, 34, 14, 28, 34, 26, 23]
    encabezados = ["Artista", "Album", "Formato", "Ano", "Pais", "Sello / Cat.", "Estado", "Valor USD"]
    pdf.set_font("Helvetica", "B", 8)
    pdf.set_fill_color(230, 234, 240)
    for w, h in zip(anchos, encabezados):
        pdf.cell(w, 7, limpiar_txt(h), border=1, fill=True)
    pdf.ln()

    pdf.set_font("Helvetica", "", 8)
    for _, r in df.iterrows():
        sello_cat = f"{r['Sello']} {r['N_Catalogo']}".strip()
        val_txt = f"${r['Valor_Est_USD']:.2f}" if pd.notna(r["Valor_Est_USD"]) else "-"
        fila = [
            str(r["Artista"])[:28],
            str(r["Álbum"])[:34],
            str(r["Formato"])[:18],
            str(r["Año"])[:6],
            str(r["País/Edición"])[:15],
            sello_cat[:18],
            str(r["Estado_Disco"])[:14],
            val_txt,
        ]
        for w, dato in zip(anchos, fila):
            pdf.cell(w, 6, limpiar_txt(dato), border=1)
        pdf.ln()

    salida = pdf.output()
    return bytes(salida) if isinstance(salida, (bytes, bytearray)) else salida.encode("latin-1")


# --- FICHA Y COMPARACIÓN ---
def mostrar_ficha(release_id, basica=True, mi_matriz=""):
    try:
        d = datos_release(obtener_release(release_id))
    except DiscogsError as e:
        st.error(str(e))
        return
    if basica:
        st.write(f"**Sello:** {d['sello'] or '—'}  |  **N° catálogo:** {d['catalogo'] or '—'}")
        st.write(f"**País:** {d['pais'] or '—'}  |  **Año:** {d['año'] or '—'}  |  **Formato:** {d['formato'] or '—'}")
        st.write(f"**Código(s) de barras:** {d['barras'] or '—'}")
    extra = f" ({d['en_venta']} copias en venta)" if d["en_venta"] else ""
    st.write(f"**Precio más bajo en Discogs:** {texto_precio(d['precio'])}{extra}")
    if d["codigos"]:
        with st.expander("Códigos de matriz / SID / IFPI (grabados en el disco)",
                         expanded=False):
            st.code("\n".join(d["codigos"]))
    if str(mi_matriz).strip():
        hits, miss = coincidencias_matriz(mi_matriz, d["codigos"])
        if not d["codigos"]:
            st.info("Esta edición no tiene códigos de matriz cargados en Discogs, así que no se puede comparar con la tuya.")
        elif hits and not miss:
            st.success(f"✅ Tu matriz coincide con esta edición: {', '.join(hits)}")
        elif hits:
            st.warning(f"⚠️ Coincide en parte. Coinciden: {', '.join(hits)}. Sin coincidencia: {', '.join(miss)}")
        else:
            st.warning("⚠️ Ninguno de los códigos de tu disco aparece en esta edición; podría ser otra prensa.")
    if d["notas"]:
        with st.expander("Notas de la edición"):
            st.write(d["notas"])
    if d["canciones"]:
        with st.expander(f"Lista de canciones ({len(d['canciones'])})"):
            st.dataframe(pd.DataFrame([{"#": t.get("position", ""), "Canción": t.get("title", ""),
                                        "Duración": t.get("duration", "")} for t in d["canciones"]]),
                         use_container_width=True, hide_index=True)


def comparar_ediciones(pares):
    try:
        f = [datos_release(obtener_release(r["id"])) for r in pares]
    except DiscogsError as e:
        st.error(str(e))
        return
    campos = [("Sello", "sello"), ("N° catálogo", "catalogo"), ("País", "pais"), ("Año", "año"),
              ("Formato", "formato"), ("Código de barras", "barras")]
    filas = [{"Campo": n, "Edición A": str(f[0][k] or "—"), "Edición B": str(f[1][k] or "—")} for n, k in campos]
    filas.append({"Campo": "Matriz / SID", "Edición A": "; ".join(f[0]["codigos"]) or "—",
                  "Edición B": "; ".join(f[1]["codigos"]) or "—"})
    filas.append({"Campo": "Precio más bajo", "Edición A": texto_precio(f[0]["precio"]),
                  "Edición B": texto_precio(f[1]["precio"])})
    st.dataframe(pd.DataFrame(filas), use_container_width=True, hide_index=True)


# --- IDENTIFICAR LA EDICIÓN POR MATRIZ / SID / IFPI ---
def _norm_codigo(texto):
    return re.sub(r"[^A-Z0-9]", "", str(texto or "").upper())


def _fragmentos_matriz(texto):
    """Separa lo que escribió el usuario (por línea, coma, ';' o '|'); ignora fragmentos de menos de 4 caracteres."""
    return [f.strip() for f in re.split(r"[\n;|,]+", str(texto or "")) if len(_norm_codigo(f)) >= 4]


def coincidencias_matriz(mi_matriz, codigos):
    """Compara cada fragmento de 'Mi matriz' con los códigos de una edición. Devuelve (coinciden, sin_coincidencia)."""
    valores = [_norm_codigo(c.split(": ", 1)[-1]) for c in codigos]
    hits, miss = [], []
    for frag in _fragmentos_matriz(mi_matriz):
        n = _norm_codigo(frag)
        coincide = any(n in v or (len(v) >= 6 and v in n) for v in valores)
        (hits if coincide else miss).append(frag)
    return hits, miss


def panel_identificar_matriz(ediciones, clave):
    """Compara los códigos grabados en tu disco con los de cada edición candidata para identificar tu prensa."""
    key_txt, key_res = f"mimat_{clave}", f"matriz_res_{clave}"
    candidatas = ediciones[:MAX_COMPARAR_MATRIZ]
    ids_actuales = [r["id"] for r in candidatas]
    with st.expander("🔬 Identificar mi edición por matriz / SID / IFPI"):
        st.caption("Escribe los códigos grabados en el anillo interior de tu disco (uno por línea o separados por "
                   "coma). Se compararán con los códigos de las primeras ediciones mostradas. Lo que escribas aquí "
                   "también se guarda en tu ficha al agregar el disco a la colección.")
        mi_matriz = st.text_area("Mi matriz / SID / IFPI", key=key_txt, height=80,
                                 placeholder="Ej: IFPI L034\nDIDP-10256 A1")
        if st.button(f"🔎 Comparar con {len(candidatas)} ediciones", key=f"btn_mat_{clave}",
                     disabled=not mi_matriz.strip()):
            if not _fragmentos_matriz(mi_matriz):
                st.warning("Escribe códigos de al menos 4 caracteres.")
            else:
                filas, error = [], ""
                barra = st.progress(0.0)
                for n, r in enumerate(candidatas, start=1):
                    try:
                        d = datos_release(obtener_release(r["id"]))
                    except DiscogsError as e:
                        error = str(e)
                        break
                    hits, miss = coincidencias_matriz(mi_matriz, d["codigos"])
                    filas.append({"_h": len(hits), "Edición": etiqueta(r),
                                  "Coincidencia": f"{len(hits)}/{len(hits) + len(miss)}",
                                  "Códigos en Discogs": "; ".join(d["codigos"]) or "—"})
                    barra.progress(n / len(candidatas))
                barra.empty()
                st.session_state[key_res] = {"ids": ids_actuales, "filas": filas, "error": error}

        res = st.session_state.get(key_res)
        if res and res["ids"] != ids_actuales:
            st.caption("Los resultados cambiaron desde la última comparación; vuelve a comparar.")
        elif res:
            if res["error"]:
                st.warning(f"Se detuvo la comparación: {res['error']}")
            filas = sorted(res["filas"], key=lambda f: -f["_h"])
            if not any(f["Códigos en Discogs"] != "—" for f in filas):
                st.info("Ninguna de las ediciones revisadas tiene códigos de matriz cargados en Discogs.")
            elif any(f["_h"] > 0 for f in filas):
                n_ok = sum(1 for f in filas if f["_h"] > 0)
                st.success(f"{n_ok} edición(es) comparten al menos un código con tu disco. "
                           "Las primeras de la tabla son las más probables.")
            else:
                st.warning("Ninguna edición revisada comparte códigos con tu disco. Prueba con «Ver más ediciones» "
                           "o revisa cómo copiaste los códigos.")
            if filas:
                st.dataframe(pd.DataFrame(filas).drop(columns=["_h"]), use_container_width=True, hide_index=True)
                st.caption(f"Revisadas {len(filas)} de {len(candidatas)} ediciones.")


# --- DUPLICADOS Y WISHLIST ---
def _barcodes_normalizados(valores):
    if isinstance(valores, str):
        valores = re.split(r"[,;|]", valores)
    return {d for d in (re.sub(r"\D", "", str(v)) for v in (valores or [])) if len(d) >= 8}


def _barcode_repetido(elegido):
    """True si otra edición de tu colección comparte código de barras (puede ser otra prensa de la misma edición)."""
    nuevos = _barcodes_normalizados(elegido.get("barcode"))
    if not nuevos:
        return False
    for _, fila in df_col.iterrows():
        if str(fila["Discogs_ID"]) == str(elegido["id"]):
            continue
        if nuevos & _barcodes_normalizados(fila["Codigo_Barras"]):
            return True
    return False


def _norm_texto(s):
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def _quitar_wish_por_origen(origen):
    """Quita de la wishlist el disco desde el que se pulsó «Ya lo tengo». Devuelve True si lo quitó."""
    if not origen:
        return False
    coincide = ((df_wish["Artista"].map(_norm_texto) == _norm_texto(origen["artista"]))
                & (df_wish["Álbum"].map(_norm_texto) == _norm_texto(origen["album"])))
    if not coincide.any():
        return False
    guardar_csv(df_wish.drop(df_wish[coincide].index[0]).reset_index(drop=True), ARCHIVO_WISHLIST)
    return True


def panel_resultados(resultados, clave, nota_wishlist):
    """Muestra resultados de Discogs en cuadrícula tipo colección, con selección de portada digital o foto real."""
    if not resultados:
        return
    st.divider()
    st.subheader(f"{len(resultados)} ediciones encontradas")

    with st.container(border=True):
        c_filt, c_ord_res, c_img_modo = st.columns([1.8, 1.3, 1.1], vertical_alignment="bottom")
        with c_filt:
            paises = sorted({r["country"] for r in resultados if r.get("country")})
            f_pais = st.multiselect("Filtrar por país / región", paises, key=f"fpais_{clave}")
        with c_ord_res:
            orden_res = st.selectbox(
                "Ordenar ediciones",
                [
                    "Relevancia Discogs",
                    "Año (más nuevo → antiguo)",
                    "Año (más antiguo → nuevo)",
                    "Álbum (A → Z)",
                    "Artista (A → Z)",
                    "País (A → Z)",
                ],
                key=f"ord_res_{clave}",
            )
        with c_img_modo:
            preferir_digital = st.toggle(
                "Carátula digital limpia",
                value=True,
                key=f"dig_{clave}",
                help="Reemplaza fotos caseras del CD/vinilo de Discogs por la carátula digital oficial cuando está disponible.",
            )

    vis = [r for r in resultados if not f_pais or r.get("country") in f_pais]
    if not vis:
        st.info("Ninguna edición coincide con ese filtro.")
        return
    if orden_res == "Año (más nuevo → antiguo)":
        vis = sorted(vis, key=lambda r: (_extraer_anio_num(r.get("year")) is None, -(_extraer_anio_num(r.get("year")) or 0)))
    elif orden_res == "Año (más antiguo → nuevo)":
        vis = sorted(vis, key=lambda r: (_extraer_anio_num(r.get("year")) is None, _extraer_anio_num(r.get("year")) or 9999))
    elif orden_res == "Álbum (A → Z)":
        vis = sorted(vis, key=lambda r: separar_titulo(r.get("title", ""))[1].lower())
    elif orden_res == "Artista (A → Z)":
        vis = sorted(vis, key=lambda r: separar_titulo(r.get("title", ""))[0].lower())
    elif orden_res == "País (A → Z)":
        vis = sorted(vis, key=lambda r: (not str(r.get("country") or "").strip(), str(r.get("country") or "").lower()))

    key_elegido = f"idx_elegido_{clave}"
    if key_elegido not in st.session_state or st.session_state[key_elegido] >= len(vis):
        st.session_state[key_elegido] = 0

    # Paginación: solo se dibujan las primeras N ediciones (menos imágenes y menos consultas de portada)
    firma = (len(vis), vis[0].get("id"), tuple(f_pais))
    key_n, key_firma = f"n_vis_{clave}", f"firma_vis_{clave}"
    if st.session_state.get(key_firma) != firma:
        st.session_state[key_firma] = firma
        st.session_state[key_n] = EDICIONES_POR_PAGINA
    n_mostrar = min(max(st.session_state[key_n], st.session_state[key_elegido] + 1), len(vis))
    vis_pagina = vis[:n_mostrar]
    st.caption(f"Mostrando {n_mostrar} de {len(vis)} ediciones")
    if preferir_digital:
        precargar_portadas([separar_titulo(r.get("title", "")) for r in vis_pagina])

    cols_por_fila = 4
    for inicio in range(0, len(vis_pagina), cols_por_fila):
        fila_items = vis_pagina[inicio:inicio + cols_por_fila]
        cols = st.columns(cols_por_fila)
        for offset, r in enumerate(fila_items):
            pos = inicio + offset
            artista, album = separar_titulo(r.get("title", ""))
            formato = ", ".join(r.get("format", [])) or "Sin formato"
            anio = r.get("year") or "s/a"
            pais = r.get("country") or "?"
            sello = ", ".join(r.get("label", [])[:1])
            portada_discogs = r.get("cover_image") or r.get("thumb") or ""
            portada = buscar_portada_digital(artista, album) if preferir_digital else ""
            if not portada:
                portada = portada_discogs
            seleccionada = st.session_state[key_elegido] == pos

            with cols[offset]:
                if portada:
                    st.image(portada, use_container_width=True)
                else:
                    st.info("💿 Sin portada")
                st.markdown(f"**{album}**")
                st.caption(f"{artista} | {formato}")
                detalle_extra = f"{anio} ({pais})" + (f" · {sello}" if sello else "")
                st.caption(detalle_extra)
                etiqueta_btn = "✅ Seleccionada" if seleccionada else "Seleccionar"
                if st.button(etiqueta_btn, key=f"pick_{clave}_{len(vis)}_{pos}", use_container_width=True):
                    st.session_state[key_elegido] = pos
                    st.rerun()

    if n_mostrar < len(vis):
        if st.button(f"➕ Ver más ediciones ({len(vis) - n_mostrar} restantes)", key=f"mas_{clave}"):
            st.session_state[key_n] = n_mostrar + EDICIONES_POR_PAGINA
            st.rerun()

    panel_identificar_matriz(vis_pagina, clave)

    elegido = vis[st.session_state[key_elegido]]
    artista, album = separar_titulo(elegido.get("title", ""))
    formato = ", ".join(elegido.get("format", []))

    try:
        rel_completo = obtener_release(elegido["id"])
    except DiscogsError:
        rel_completo = None

    opciones_img = obtener_opciones_portada(elegido, rel_completo)
    url_custom = st.text_input(
        "O pega una URL de imagen propia (opcional)",
        key=f"url_img_{clave}_{elegido['id']}",
        placeholder="https://...",
    ).strip()

    if url_custom:
        portada_final = url_custom
    elif opciones_img:
        etiquetas_img = list(opciones_img.keys())
        idx_defecto = 0 if preferir_digital else (1 if len(etiquetas_img) > 1 else 0)
        sel_img = st.selectbox(
            "Imagen a mostrar y guardar",
            etiquetas_img,
            index=idx_defecto,
            key=f"sel_img_{clave}_{elegido['id']}",
        )
        portada_final = opciones_img[sel_img]
    else:
        portada_final = ""

    st.divider()
    st.markdown(f"### Edición seleccionada: {artista} — *{album}*")

    c_img, c_info = st.columns([1, 3])
    with c_img:
        if portada_final:
            st.image(portada_final, use_container_width=True)
    with c_info:
        if st.toggle("Ver ficha completa (sello, matriz, canciones y precio)", key=f"ficha_{clave}"):
            mostrar_ficha(elegido["id"])

    comparar = st.multiselect(
        "Comparar dos ediciones",
        range(len(vis)),
        format_func=lambda k: etiqueta(vis[k]),
        max_selections=2,
        key=f"cmp_{clave}_{len(vis)}",
    )
    if len(comparar) == 2:
        comparar_ediciones([vis[k] for k in comparar])

    if str(elegido["id"]) in set(df_col["Discogs_ID"]):
        st.warning("⚠️ Ya tienes exactamente esta edición en tu colección.")
    elif _barcode_repetido(elegido):
        st.info("ℹ️ Ya tienes un disco con el mismo código de barras. Puede ser otra prensa de la misma edición base: "
                "compara las matrices antes de agregarlo.")

    with st.expander("Datos de tu copia (opcional)"):
        c1, c2, c3 = st.columns(3)
        estado = c1.selectbox("Estado del disco", ESTADOS, key=f"est_{clave}")
        estado_p = c2.selectbox("Estado de la portada", ESTADOS, key=f"estp_{clave}")
        pagado = c3.text_input("Precio pagado (USD)", key=f"pag_{clave}")
        c4, c5 = st.columns(2)
        lugar = c4.text_input("Dónde lo compraste", key=f"lug_{clave}")
        fecha = c5.text_input("Fecha de compra", placeholder="AAAA-MM-DD", key=f"fec_{clave}")

    b1, b2 = st.columns(2)
    if b1.button("📥 Guardar en mi Colección", key=f"gcol_{clave}"):
        d = datos_release(rel_completo) if rel_completo else {}
        agregar_fila(df_col, ARCHIVO_COLECCION, {
            "Artista": artista, "Álbum": album, "Formato": formato, "Año": str(elegido.get("year", "")),
            "País/Edición": elegido.get("country", ""), "Portada": portada_final,
            "Valor_Est_USD": a_numero(d.get("precio")), "Discogs_ID": str(elegido["id"]),
            "Sello": d.get("sello", ""), "N_Catalogo": d.get("catalogo", ""), "Codigo_Barras": d.get("barras", ""),
            "Estado_Disco": estado, "Estado_Portada": estado_p, "Precio_Pagado_USD": a_numero(pagado),
            "Lugar_Compra": lugar, "Fecha_Compra": fecha, "Notas": "",
            "Mi_Matriz": str(st.session_state.get(f"mimat_{clave}", "") or "").strip(),
        })
        movido = _quitar_wish_por_origen(st.session_state.pop("wish_origen", None))
        st.session_state["aviso"] = f"¡{album} agregado a la Colección!" + (" Lo quité de tu Wishlist." if movido else "")
        for k_limpiar in (f"mimat_{clave}", f"matriz_res_{clave}"):
            try:
                st.session_state.pop(k_limpiar, None)
            except Exception:
                pass
        st.session_state.pop(f"res_{clave}", None)
        st.session_state.pop(key_elegido, None)
        st.rerun()

    if b2.button("✨ Guardar en Wishlist", key=f"gwish_{clave}"):
        agregar_fila(df_wish, ARCHIVO_WISHLIST, {
            "Artista": artista, "Álbum": album, "Formato_Deseado": formato,
            "Año_Lanzamiento": str(elegido.get("year", "")),
            "Portada": portada_final,
            "Notas": f"{nota_wishlist}. {elegido.get('country', '')} {elegido.get('catno', '')}".strip(),
            "Discogs_ID": str(elegido["id"]),
        })
        st.session_state["aviso"] = f"¡{album} agregado a la Wishlist!"
        st.session_state.pop(f"res_{clave}", None)
        st.session_state.pop(key_elegido, None)
        st.rerun()


def aplicar_filtros_y_orden(
    df,
    columnas,
    clave,
    incluir_canciones=False,
    incluir_valor=False,
    incluir_artista=True,
    incluir_album=True,
):
    if df is None or df.empty:
        return df

    opciones_orden = ["Predeterminado", "Agregado reciente → antiguo", "Agregado antiguo → reciente"]
    if incluir_artista and "Artista" in df.columns:
        opciones_orden.extend(["Artista (A → Z)", "Artista (Z → A)"])
    if incluir_album and "Álbum" in df.columns:
        opciones_orden.extend(["Álbum (A → Z)", "Álbum (Z → A)"])
    anio_col = "Año" if "Año" in df.columns else ("Año_Lanzamiento" if "Año_Lanzamiento" in df.columns else "")
    if anio_col:
        opciones_orden.extend(["Año (más nuevo → antiguo)", "Año (más antiguo → nuevo)"])
    if "Formato" in df.columns or "Formato_Deseado" in df.columns:
        opciones_orden.append("Formato (A → Z)")
    if "País/Edición" in df.columns:
        opciones_orden.append("País / Edición (A → Z)")
    if "Sello" in df.columns:
        opciones_orden.append("Sello (A → Z)")
    if incluir_canciones and "Discogs_ID" in df.columns:
        opciones_orden.extend(["N° de canciones (mayor → menor)", "N° de canciones (menor → mayor)"])
    if incluir_valor and "Valor_Est_USD" in df.columns:
        opciones_orden.extend(["Valor Discogs (mayor → menor)", "Valor Discogs (menor → mayor)"])
    if "Precio_Pagado_USD" in df.columns:
        opciones_orden.extend(["Precio pagado (mayor → menor)", "Precio pagado (menor → mayor)"])
    if "Fecha_Compra" in df.columns:
        opciones_orden.append("Fecha de compra (reciente → antigua)")

    n_filtros_activos = sum(
        1 for _, col in columnas.items() if st.session_state.get(f"f_{clave}_{col}")
    )
    key_panel_filtros = f"panel_filtros_abierto_{clave}"
    if key_panel_filtros not in st.session_state:
        st.session_state[key_panel_filtros] = False

    etiqueta_btn_f = "🎛️ Filtros" + (f" · {n_filtros_activos}" if n_filtros_activos else "")

    c_ord, c_btn_f, c_limpiar = st.columns([2.1, 0.95, 0.65], vertical_alignment="bottom")
    with c_ord:
        sel_orden = st.selectbox(
            "Ordenar por",
            opciones_orden,
            key=f"ord_sel_{clave}",
        )
    with c_btn_f:
        if st.button(etiqueta_btn_f, key=f"btn_toggle_f_{clave}", use_container_width=True):
            st.session_state[key_panel_filtros] = not st.session_state[key_panel_filtros]
            st.rerun()
    with c_limpiar:
        if n_filtros_activos > 0:
            if st.button("Limpiar", key=f"btn_clear_f_{clave}", use_container_width=True):
                for _, col in columnas.items():
                    st.session_state[f"f_{clave}_{col}"] = []
                st.rerun()

    if st.session_state[key_panel_filtros] or n_filtros_activos > 0:
        with st.container(border=True):
            f_cols = st.columns(len(columnas))
            for c, (nombre, col) in zip(f_cols, columnas.items()):
                opciones_f = sorted({str(x) for x in df[col] if str(x).strip()})
                c.multiselect(nombre, opciones_f, key=f"f_{clave}_{col}")

    filtrado = df
    for _, col in columnas.items():
        elegidas = st.session_state.get(f"f_{clave}_{col}") or []
        if elegidas:
            filtrado = filtrado[filtrado[col].astype(str).isin(elegidas)]

    if filtrado.empty or sel_orden == "Predeterminado":
        return filtrado

    work = filtrado.copy()
    if sel_orden == "Agregado reciente → antiguo":
        return work.iloc[::-1]
    if sel_orden == "Agregado antiguo → reciente":
        return work
    if sel_orden == "Formato (A → Z)":
        col_fmt = "Formato" if "Formato" in work.columns else "Formato_Deseado"
        work["_k"] = work[col_fmt].astype(str).str.strip().str.lower()
        return work.sort_values("_k", ascending=True, na_position="last", kind="mergesort").drop(columns=["_k"])
    if sel_orden == "País / Edición (A → Z)":
        work["_k"] = work["País/Edición"].astype(str).str.strip().str.lower()
        return work.sort_values("_k", ascending=True, na_position="last", kind="mergesort").drop(columns=["_k"])
    if sel_orden == "Sello (A → Z)":
        work["_k"] = work["Sello"].astype(str).str.strip().str.lower()
        return work.sort_values("_k", ascending=True, na_position="last", kind="mergesort").drop(columns=["_k"])
    if sel_orden.startswith("Precio pagado"):
        asc = "menor → mayor" in sel_orden
        work["_k"] = pd.to_numeric(work["Precio_Pagado_USD"], errors="coerce")
        return work.sort_values("_k", ascending=asc, na_position="last", kind="mergesort").drop(columns=["_k"])
    if sel_orden == "Fecha de compra (reciente → antigua)":
        work["_k"] = work["Fecha_Compra"].astype(str).str.strip()
        return work.sort_values("_k", ascending=False, na_position="last", kind="mergesort").drop(columns=["_k"])
    if sel_orden.startswith("Artista"):
        asc = "A → Z" in sel_orden
        work["_k"] = work["Artista"].astype(str).str.strip().str.lower()
        return work.sort_values("_k", ascending=asc, na_position="last", kind="mergesort").drop(columns=["_k"])

    if sel_orden.startswith("Álbum"):
        asc = "A → Z" in sel_orden
        work["_k"] = work["Álbum"].astype(str).str.strip().str.lower()
        return work.sort_values("_k", ascending=asc, na_position="last", kind="mergesort").drop(columns=["_k"])

    if sel_orden.startswith("Año"):
        asc = "antiguo → nuevo" in sel_orden
        work["_k"] = work[anio_col].apply(_extraer_anio_num)
        return work.sort_values("_k", ascending=asc, na_position="last", kind="mergesort").drop(columns=["_k"])

    if sel_orden.startswith("N° de canciones"):
        asc = "menor → mayor" in sel_orden
        ids_unicos = tuple(sorted({str(x).strip() for x in work["Discogs_ID"] if str(x).strip()}))
        mapa_tracks = {}
        if ids_unicos:
            with ThreadPoolExecutor(max_workers=min(6, len(ids_unicos))) as pool:
                for rid, cnt in zip(ids_unicos, pool.map(_contar_canciones_discogs, ids_unicos)):
                    if cnt is not None:
                        mapa_tracks[rid] = cnt
        work["_k"] = work["Discogs_ID"].apply(lambda x: mapa_tracks.get(str(x).strip()))
        return work.sort_values("_k", ascending=asc, na_position="last", kind="mergesort").drop(columns=["_k"])

    if sel_orden.startswith("Valor Discogs"):
        asc = "menor → mayor" in sel_orden
        work["_k"] = pd.to_numeric(work["Valor_Est_USD"], errors="coerce")
        return work.sort_values("_k", ascending=asc, na_position="last", kind="mergesort").drop(columns=["_k"])

    return filtrado


def _extraer_anio_num(val):
    m = re.search(r"(\d{4})", str(val or ""))
    return int(m.group(1)) if m else None


@st.cache_data(ttl=86400, show_spinner=False)
def _contar_canciones_discogs(release_id):
    rid = str(release_id or "").strip()
    if not rid:
        return None
    try:
        rel = obtener_release(rid)
    except DiscogsError:
        return None
    tracks = rel.get("tracklist") or []
    cnt = sum(1 for t in tracks if str(t.get("type_", "track")).lower() != "heading")
    return cnt if cnt > 0 else (len(tracks) or None)


def _reducir_imagen(contenido, max_lado=4096):
    """Solo toca imágenes gigantes (más de max_lado px, que WebGL reduciría igual). Todo lo demás se envía tal cual,
    sin recomprimir ni redimensionar: calidad original. Devuelve None cuando no hace falta o no puede."""
    try:
        from PIL import Image
        img = Image.open(BytesIO(contenido))
        if max(img.size) <= max_lado:
            return None
        img.thumbnail((max_lado, max_lado), getattr(Image, "Resampling", Image).LANCZOS)
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            img = img.convert("RGBA")
            fondo = Image.new("RGB", img.size, (255, 255, 255))
            fondo.paste(img, mask=img.split()[-1])
            img = fondo
        else:
            img = img.convert("RGB")
        salida = BytesIO()
        img.save(salida, "JPEG", quality=95, subsampling=0, optimize=True)
        return salida.getvalue()
    except Exception:
        return None


@st.cache_resource
def _cache_imagenes_b64():
    """{url: data URI}. Solo guarda descargas correctas: antes un fallo puntual quedaba cacheado 24 horas."""
    return {}


CARPETA_IMAGENES = "cache_imagenes"
MAX_BYTES_CACHE_IMAGENES = 600 * 1024 * 1024  # tope del caché en disco (se borra lo más antiguo)


def _ruta_img_cache(url):
    return os.path.join(CARPETA_IMAGENES, hashlib.sha1(url.encode("utf-8")).hexdigest())


def _leer_img_disco(url):
    """(bytes originales, content-type) si la imagen ya está guardada en disco; si no, None."""
    ruta = _ruta_img_cache(url)
    try:
        with open(ruta, "rb") as f:
            contenido = f.read()
        with open(ruta + ".ct", "r", encoding="utf-8") as f:
            ctype = f.read().strip()
        if contenido and ctype.startswith("image/"):
            return contenido, ctype
    except OSError:
        pass
    return None


def _guardar_img_disco(url, contenido, ctype):
    """Guarda la imagen ORIGINAL (sin recomprimir) para no volver a descargarla. Un fallo aquí nunca rompe nada."""
    try:
        os.makedirs(CARPETA_IMAGENES, exist_ok=True)
        ruta = _ruta_img_cache(url)
        with open(ruta + ".tmp", "wb") as f:
            f.write(contenido)
        os.replace(ruta + ".tmp", ruta)
        with open(ruta + ".ct", "w", encoding="utf-8") as f:
            f.write(ctype)
        archivos = [e for e in os.scandir(CARPETA_IMAGENES) if not e.name.endswith((".ct", ".tmp"))]
        total = sum(e.stat().st_size for e in archivos)
        if total > MAX_BYTES_CACHE_IMAGENES:
            for e in sorted(archivos, key=lambda e: e.stat().st_mtime):
                for sufijo in ("", ".ct"):
                    try:
                        os.remove(e.path + sufijo)
                    except OSError:
                        pass
                total -= e.stat().st_size
                if total <= MAX_BYTES_CACHE_IMAGENES * 0.8:
                    break
    except OSError:
        pass


def _descargar_data_uri(url, cache):
    """Descarga la imagen ORIGINAL y la devuelve como data URI (evita bloqueos CORS en WebGL). Apta para hilos."""
    import base64
    if url in cache:
        return cache[url]
    guardada = _leer_img_disco(url)
    if guardada:
        contenido, ctype = guardada
    else:
        headers = {"User-Agent": "GestorColeccion/5.0", "Referer": "https://www.discogs.com/"}
        try:
            r = requests.get(url, headers=headers, timeout=10)
        except requests.RequestException:
            return ""
        if r.status_code != 200 or not r.content:
            return ""
        contenido = r.content
        ctype = r.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
        if not ctype.startswith("image/"):
            ctype = "image/jpeg"
        _guardar_img_disco(url, contenido, ctype)
    reducida = _reducir_imagen(contenido)
    if reducida:
        contenido, ctype = reducida, "image/jpeg"
    uri = f"data:{ctype};base64,{base64.b64encode(contenido).decode('ascii')}"
    if sum(len(v) for v in cache.values()) > 150_000_000:  # tope de memoria (~150 MB)
        cache.clear()
    cache[url] = uri
    return uri


def descargar_imagen_data_uri(url):
    u = str(url or "").strip()
    if not u:
        return ""
    if u.startswith("data:image/"):
        return u
    return _descargar_data_uri(u, _cache_imagenes_b64()) or u


def precargar_imagenes(urls, max_workers=6):
    """Descarga en paralelo las imágenes que aún no están en memoria."""
    cache = _cache_imagenes_b64()
    unicas = dict.fromkeys(str(x or "").strip() for x in urls)
    pendientes = [u for u in unicas if u and not u.startswith("data:") and u not in cache]
    if len(pendientes) < 2:
        return
    with ThreadPoolExecutor(max_workers=min(max_workers, len(pendientes))) as pool:
        list(pool.map(lambda u: _descargar_data_uri(u, cache), pendientes))


@st.cache_data(ttl=86400, persist="disk", show_spinner=False)
def buscar_versiones_cd_discogs(artista, album, discogs_id=""):
    """Devuelve lista de versiones en CD de Discogs (Master + ediciones CD) con id y etiqueta."""
    versiones = []
    vistos = set()

    def _add_ver(rid, etiqueta_ver):
        rid_str = str(rid or "").strip()
        if rid_str and rid_str not in vistos:
            vistos.add(rid_str)
            versiones.append({"id": rid_str, "etiqueta": etiqueta_ver})

    d_id = str(discogs_id or "").strip()
    if d_id:
        try:
            rel_guardado = obtener_release(d_id)
            pais = rel_guardado.get("country", "?")
            anio = rel_guardado.get("year", "s/a")
            sellos = ", ".join(sorted({s["name"] for s in (rel_guardado.get("labels") or []) if s.get("name")}))
            catno = ", ".join(sorted({s["catno"] for s in (rel_guardado.get("labels") or []) if s.get("catno")}))
            _add_ver(d_id, f"⭐ Tu edición guardada ({anio} · {pais} · {sellos} {catno})".strip())
        except DiscogsError:
            _add_ver(d_id, f"⭐ Tu edición guardada (ID {d_id})")

    q = " ".join([x for x in [str(artista or "").strip(), str(album or "").strip()] if x]).strip()
    if q:
        try:
            masters = discogs_get("/database/search", {"type": "master", "q": q, "per_page": 3}).get("results", [])
            for m in masters:
                main_rel = m.get("main_release")
                if main_rel:
                    _add_ver(
                        main_rel,
                        f"💿 Master principal: {m.get('title', q)} ({m.get('year', 's/a')} · {m.get('country', '?')})",
                    )
        except DiscogsError:
            pass

        try:
            res_cd = discogs_get(
                "/database/search",
                {"type": "release", "format": "CD", "q": q, "per_page": 15},
            ).get("results", [])
            for r in res_cd:
                rid = r.get("id")
                sello = ", ".join((r.get("label") or [])[:1])
                fmt = ", ".join((r.get("format") or [])[:2])
                _add_ver(
                    rid,
                    f"{r.get('year', 's/a')} · {r.get('country', '?')} · {fmt} · {sello} {r.get('catno', '')}".strip(" ·"),
                )
        except DiscogsError:
            pass

    return versiones


@st.cache_data(ttl=86400, persist="disk", show_spinner=False)
def obtener_imagenes_release_discogs(release_id):
    """Obtiene todas las imágenes de una edición específica de Discogs con su índice y dimensiones."""
    rid = str(release_id or "").strip()
    if not rid:
        return []
    try:
        rel = obtener_release(rid)
    except DiscogsError:
        return []
    salida = []
    for idx_i, img in enumerate(rel.get("images") or [], start=1):
        uri = img.get("uri") or img.get("uri150") or ""
        if uri and "spacer.gif" not in uri:
            tipo = "Primaria" if img.get("type") == "primary" else "Secundaria"
            w = img.get("width", "")
            h = img.get("height", "")
            dim = f" ({w}x{h})" if w and h else ""
            salida.append({
                "etiqueta": f"Imagen #{idx_i} — {tipo}{dim}",
                "url": uri,
            })
    return salida


def construir_ediciones_galeria_3d(
    disco,
    portada_guardada,
    solo_guardada=False,
    frente_actual="",
    reverso_actual="",
):
    """Construye las ediciones disponibles (con sus imágenes convertidas a data_uri) para el selector en pantalla completa 3D."""
    ediciones = []
    d_id_guardado = str(disco.get("Discogs_ID", "") or "").strip()
    frente_act = str(frente_actual or "").strip()
    reverso_act = str(reverso_actual or "").strip()
    if reverso_act == "__NONE__":
        reverso_act = ""

    if solo_guardada:
        # Rápido: solo tu edición guardada (1 consulta). No se buscan las demás versiones en Discogs.
        versiones = [{"id": d_id_guardado, "etiqueta": "⭐ Tu edición guardada"}] if d_id_guardado else []
    else:
        versiones = buscar_versiones_cd_discogs(
            artista=disco.get("Artista", ""),
            album=disco.get("Álbum", ""),
            discogs_id=d_id_guardado,
        )
        if len(versiones) > 1:  # las fichas de cada edición se consultan en paralelo
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda v: obtener_imagenes_release_discogs(v["id"]), versiones))

    # Todas las imágenes se descargan en paralelo antes de armar la galería
    urls_previas = [u for u in (frente_act, reverso_act, portada_guardada) if u]
    for ver in versiones:
        urls_previas += [im.get("url", "") for im in obtener_imagenes_release_discogs(ver["id"])]
    precargar_imagenes(urls_previas)

    def _agregar_imagenes_activas(imgs_lista, vistas_set):
        for etq_act, u_act in (
            ("🖼️ Frente actual", frente_act),
            ("🔙 Reverso actual", reverso_act),
            ("📌 Portada guardada", portada_guardada),
        ):
            if u_act and u_act not in vistas_set:
                vistas_set.add(u_act)
                imgs_lista.append({
                    "etiqueta": etq_act,
                    "url": u_act,
                    "data_uri": descargar_imagen_data_uri(u_act),
                })

    if not versiones:
        imgs_base = []
        vistas_base = set()
        _agregar_imagenes_activas(imgs_base, vistas_base)
        if imgs_base:
            ediciones.append({
                "id": "guardada",
                "etiqueta": "📌 Imágenes guardadas",
                "imagenes": imgs_base,
            })
        return ediciones

    for idx_v, ver in enumerate(versiones):
        imgs_ed = []
        urls_vistas = set()
        if idx_v == 0:
            _agregar_imagenes_activas(imgs_ed, urls_vistas)
        for im in obtener_imagenes_release_discogs(ver["id"]):
            u_raw = str(im.get("url", "") or "").strip()
            if u_raw and u_raw not in urls_vistas:
                urls_vistas.add(u_raw)
                imgs_ed.append({
                    "etiqueta": str(im.get("etiqueta", "") or "Imagen"),
                    "url": u_raw,
                    "data_uri": descargar_imagen_data_uri(u_raw),
                })
        if imgs_ed:
            ediciones.append({
                "id": str(ver["id"]),
                "etiqueta": str(ver["etiqueta"]),
                "imagenes": imgs_ed,
            })

    return ediciones


# --- VENTANA DE DETALLES (FICHA + EDICIÓN) ---
def render_caja_3d(
    titulo_album="",
    artista="",
    formato="",
    portada_url="",
    reverso_url="",
    spine_frac=0.042,
    usar_lomos_reverso=True,
    vel_giro=1.0,
    ang_y_deg=-20.0,
    ang_x_deg=5.0,
    cam_dist=4.05,
    brillo=1.15,
    giro_inicial=True,
    key_suffix="",
    disco_idx=None,
    portada_orig_url="",
    reverso_orig_url="",
    galeria_imagenes=None,
    ediciones_galeria=None,
    iniciar_fullscreen=False,
    iniciar_drawer=True,
):
    """Muestra un modelo 3D interactivo de la caja (jewel case / digipack / sleeve) giratoria con Three.js,
    con panel lateral derecho colapsable de edición 3D en pantalla completa."""
    import streamlit.components.v1 as components

    titulo_safe = json.dumps(str(titulo_album or "Álbum"))
    artista_safe = json.dumps(str(artista or ""))
    formato_safe = json.dumps(str(formato or ""))
    # Cada imagen viaja UNA sola vez en img_store (url → data URI). La galería, las ediciones y las texturas iniciales
    # solo referencian la URL y el JS la resuelve con imgOf(). Misma calidad, bastante menos peso en el HTML.
    img_store = {}

    def _referencia(url_original, url_mostrada):
        """Expresión JS de una imagen inicial: referencia al almacén cuando es un data URI con origen conocido."""
        u_orig = str(url_original or "").strip()
        u_vista = str(url_mostrada or "")
        if u_orig and not u_orig.startswith("data:") and u_vista.startswith("data:image/"):
            img_store[u_orig] = u_vista
            return f'(imgStore[{json.dumps(u_orig)}] || "")'
        return json.dumps(u_vista)

    portada_safe = _referencia(portada_orig_url, portada_url)
    reverso_safe = _referencia(reverso_orig_url, reverso_url)
    portada_orig_safe = json.dumps(str(portada_orig_url or ""))
    reverso_orig_safe = json.dumps(str(reverso_orig_url or ""))
    disco_idx_val = -1 if disco_idx is None else int(disco_idx)

    galeria_limpia = []
    for item in (galeria_imagenes or []):
        u_raw = str(item.get("url", "") or "").strip()
        if not u_raw:
            continue
        uri = descargar_imagen_data_uri(u_raw)
        if uri.startswith("data:image/") and not u_raw.startswith("data:"):
            img_store[u_raw] = uri
        galeria_limpia.append({"etiqueta": str(item.get("etiqueta", "") or "Imagen"), "url": u_raw})

    ediciones_limpias = []
    for ed in (ediciones_galeria or []):
        imgs_ed = []
        for im in ed.get("imagenes", []):
            u_im = str(im.get("url", "") or "").strip()
            uri_im = str(im.get("data_uri", "") or "")
            if u_im and not u_im.startswith("data:") and uri_im.startswith("data:image/"):
                img_store[u_im] = uri_im
            imgs_ed.append({"etiqueta": str(im.get("etiqueta", "") or "Imagen"), "url": u_im})
        ediciones_limpias.append({**{k: v for k, v in ed.items() if k != "imagenes"}, "imagenes": imgs_ed})

    galeria_safe = json.dumps(galeria_limpia)
    ediciones_safe = json.dumps(ediciones_limpias)
    img_store_safe = json.dumps(img_store)

    spine_frac_val = float(spine_frac)
    escala_lomo_val = float(ESCALA_GROSOR_LOMO)
    usar_lomos_js = "true" if usar_lomos_reverso else "false"
    vel_giro_val = float(vel_giro)
    ang_y_rad = float(ang_y_deg) * 3.141592653589793 / 180.0
    ang_x_rad = float(ang_x_deg) * 3.141592653589793 / 180.0
    cam_dist_val = max(2.2, min(8.0, float(cam_dist)))
    brillo_val = max(0.3, min(2.5, float(brillo)))
    giro_ini_js = "true" if giro_inicial else "false"
    iniciar_fs_js = "true" if iniciar_fullscreen else "false"
    iniciar_drawer_js = "true" if iniciar_drawer else "false"
    key_suffix_safe = json.dumps(str(key_suffix or ""))

    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
      <meta charset="utf-8" />
      <style>
        * {{
          box-sizing: border-box;
        }}
        body {{
          margin: 0;
          background: transparent;
          font-family: system-ui, -apple-system, sans-serif;
          color: #e5e7eb;
          user-select: none;
        }}
        #wrap {{
          position: relative;
          width: 100%;
          height: 270px;
          border-radius: 12px;
          overflow: hidden;
          background: radial-gradient(circle at 50% 35%, #252a38 0%, #10131a78);
          border: 1px solid rgba(255,255,255,0.08);
          touch-action: none;
        }}
        #wrap canvas {{
          display: block;
          touch-action: none;
        }}
        #wrap.pseudo-fs {{
          position: fixed !important;
          inset: 0 !important;
          width: 100vw !important;
          height: 100vh !important;
          z-index: 999999 !important;
          border-radius: 0 !important;
          box-shadow: none;
        }}
        #wrap.native-fs, #wrap:fullscreen, #wrap:-webkit-full-screen {{
          width: 100vw !important;
          height: 100vh !important;
          border-radius: 0 !important;
        }}
        #controls {{
          position: absolute;
          bottom: 8px;
          left: 8px;
          right: 8px;
          display: flex;
          justify-content: space-between;
          align-items: center;
          gap: 5px;
          flex-wrap: wrap;
          pointer-events: none;
          z-index: 15;
          transition: right 0.28s cubic-bezier(0.22, 1, 0.36, 1);
        }}
        @media (max-width: 480px) {{
          #controls {{
            justify-content: center;
          }}
          .btn-group {{
            justify-content: center;
            gap: 4px;
          }}
          .pill {{
            padding: 3px 7px;
            font-size: 10px;
          }}
          .hint {{
            display: none;
          }}
        }}
        #wrap.is-fs.drawer-open #controls {{
          right: 356px;
        }}
        .btn-group {{
          display: flex;
          gap: 5px;
          flex-wrap: wrap;
          pointer-events: auto;
        }}
        .pill {{
          pointer-events: auto;
          background: rgba(17, 19, 26, 0.84);
          border: 1px solid rgba(255,255,255,0.16);
          color: #f3f4f6;
          border-radius: 999px;
          padding: 4px 9px;
          font-size: 11px;
          cursor: pointer;
          backdrop-filter: blur(6px);
          transition: background 0.15s ease, border-color 0.15s ease;
        }}
        .pill:hover {{
          background: rgba(59, 130, 246, 0.42);
        }}
        .hint {{
          font-size: 10px;
          color: #9ca3af;
          background: rgba(17, 19, 26, 0.68);
          padding: 4px 8px;
          border-radius: 999px;
        }}

        /* --- Pestaña colapsable derecha (solo en pantalla completa) --- */
        #fsEditDrawer {{
          position: absolute;
          top: 0;
          right: 0;
          bottom: 0;
          width: 344px;
          max-width: 88vw;
          background: rgba(15, 19, 29, 0.92);
          border-left: 1px solid rgba(255, 255, 255, 0.14);
          backdrop-filter: blur(14px);
          box-shadow: -12px 0 36px rgba(0, 0, 0, 0.55);
          transform: translateX(100%);
          transition: transform 0.28s cubic-bezier(0.22, 1, 0.36, 1);
          z-index: 25;
          display: none;
          flex-direction: column;
        }}
        #wrap.is-fs #fsEditDrawer {{
          display: flex;
        }}
        #wrap.is-fs.drawer-open #fsEditDrawer {{
          transform: translateX(0);
        }}
        #fsDrawerTab {{
          position: absolute;
          left: -40px;
          top: 50%;
          transform: translateY(-50%);
          width: 40px;
          padding: 14px 6px;
          background: rgba(17, 22, 34, 0.94);
          border: 1px solid rgba(255, 255, 255, 0.18);
          border-right: none;
          border-radius: 12px 0 0 12px;
          color: #f8fafc;
          cursor: pointer;
          display: flex;
          flex-direction: column;
          align-items: center;
          gap: 8px;
          box-shadow: -6px 0 18px rgba(0, 0, 0, 0.4);
          transition: background 0.18s ease;
        }}
        #fsDrawerTab:hover {{
          background: rgba(37, 99, 235, 0.55);
        }}
        #fsDrawerTab .tab-arrow {{
          font-size: 13px;
          font-weight: 700;
          line-height: 1;
        }}
        #fsDrawerTab .tab-label {{
          writing-mode: vertical-rl;
          transform: rotate(180deg);
          font-size: 11px;
          font-weight: 600;
          letter-spacing: 0.04em;
        }}
        .drawer-header {{
          padding: 13px 15px 10px;
          border-bottom: 1px solid rgba(255, 255, 255, 0.1);
          display: flex;
          align-items: center;
          justify-content: space-between;
          gap: 8px;
        }}
        .drawer-header h4 {{
          margin: 0;
          font-size: 13.5px;
          font-weight: 700;
          color: #f8fafc;
        }}
        .drawer-body {{
          padding: 12px 14px 16px;
          overflow-y: auto;
          overflow-x: hidden;
          flex: 1;
          display: flex;
          flex-direction: column;
          gap: 12px;
          font-size: 12px;
        }}
        .drawer-body::-webkit-scrollbar {{
          width: 6px;
        }}
        .drawer-body::-webkit-scrollbar-thumb {{
          background: rgba(255, 255, 255, 0.18);
          border-radius: 999px;
        }}
        .sec-box {{
          background: rgba(255, 255, 255, 0.04);
          border: 1px solid rgba(255, 255, 255, 0.08);
          border-radius: 10px;
          padding: 10px 11px;
          display: flex;
          flex-direction: column;
          gap: 8px;
        }}
        .sec-title {{
          font-size: 11px;
          font-weight: 700;
          text-transform: uppercase;
          letter-spacing: 0.05em;
          color: #93c5fd;
        }}
        .ctrl-row {{
          display: flex;
          flex-direction: column;
          gap: 3px;
        }}
        .ctrl-label {{
          display: flex;
          justify-content: space-between;
          font-size: 11.5px;
          color: #d1d5db;
        }}
        .ctrl-label span:last-child {{
          font-variant-numeric: tabular-nums;
          color: #93c5fd;
          font-weight: 600;
        }}
        input[type="range"] {{
          width: 100%;
          accent-color: #3b82f6;
          cursor: pointer;
          height: 4px;
        }}
        .chk-row {{
          display: flex;
          align-items: center;
          gap: 7px;
          font-size: 11.5px;
          color: #e5e7eb;
          cursor: pointer;
        }}
        .chk-row input {{
          accent-color: #3b82f6;
          cursor: pointer;
        }}
        .ed-select {{
          width: 100%;
          background: rgba(15, 23, 42, 0.95);
          border: 1px solid rgba(255, 255, 255, 0.18);
          color: #f8fafc;
          border-radius: 7px;
          padding: 6px 8px;
          font-size: 11.5px;
          cursor: pointer;
          outline: none;
        }}
        .ed-select:focus {{
          border-color: #60a5fa;
        }}
        .gal-grid {{
          display: grid;
          grid-template-columns: repeat(2, minmax(0, 1fr));
          gap: 8px;
          max-height: 260px;
          overflow-y: auto;
          overflow-x: hidden;
          padding-right: 2px;
          width: 100%;
        }}
        .gal-card {{
          background: rgba(15, 23, 42, 0.85);
          border: 1px solid rgba(255, 255, 255, 0.1);
          border-radius: 8px;
          padding: 6px;
          display: flex;
          flex-direction: column;
          gap: 5px;
          min-width: 0;
        }}
        .gal-card img {{
          display: block;
          width: 100%;
          aspect-ratio: 1 / 1;
          object-fit: contain;
          border-radius: 5px;
          background: #0b0f19;
        }}
        .gal-cap {{
          font-size: 10px;
          color: #9ca3af;
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
        }}
        .gal-btns {{
          display: grid;
          grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
          gap: 4px;
          width: 100%;
        }}
        .mini-btn {{
          background: rgba(30, 41, 59, 0.95);
          border: 1px solid rgba(255, 255, 255, 0.14);
          color: #e2e8f0;
          border-radius: 5px;
          padding: 4px 2px;
          font-size: 9.5px;
          line-height: 1.15;
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
          cursor: pointer;
          min-width: 0;
        }}
        .mini-btn:hover {{
          background: rgba(59, 130, 246, 0.45);
        }}
        .mini-btn.active {{
          background: rgba(37, 99, 235, 0.85);
          border-color: #60a5fa;
          color: #fff;
          font-weight: 600;
        }}
        .drawer-footer {{
          padding: 10px 15px 12px;
          border-top: 1px solid rgba(255, 255, 255, 0.1);
          display: flex;
          flex-direction: column;
          gap: 6px;
        }}
        .btn-primary {{
          width: 100%;
          background: #2563eb;
          border: 1px solid #60a5fa;
          color: #fff;
          font-weight: 600;
          font-size: 12px;
          padding: 7px 10px;
          border-radius: 8px;
          cursor: pointer;
        }}
        .btn-primary:hover {{
          background: #1d4ed8;
        }}
        .btn-secondary {{
          width: 100%;
          background: rgba(255, 255, 255, 0.06);
          border: 1px solid rgba(255, 255, 255, 0.14);
          color: #e5e7eb;
          font-size: 11.5px;
          padding: 6px 10px;
          border-radius: 8px;
          cursor: pointer;
        }}
        .btn-secondary:hover {{
          background: rgba(255, 255, 255, 0.12);
        }}
        #fsStatusMsg {{
          font-size: 11px;
          color: #86efac;
          text-align: center;
          min-height: 14px;
        }}
      </style>
      <script src="https://unpkg.com/three@0.160.0/build/three.min.js"></script>
    </head>
    <body>
      <div id="wrap">
        <div id="controls">
          <div class="btn-group">
            <button class="pill" id="btnToggle">⏸ Pausar</button>
            <button class="pill" id="btnFront">Frente</button>
            <button class="pill" id="btnBack">Atrás</button>
            <button class="pill" id="btnSpine">Lomo</button>
            <button class="pill" id="btnFullscreen" title="Pantalla completa">⛶ Pantalla completa</button>
          </div>
          <span class="hint">Arrastra · Zoom · Espacio: pausar</span>
        </div>

        <aside id="fsEditDrawer" aria-label="Panel de edición 3D">
          <button id="fsDrawerTab" type="button" title="Mostrar u ocultar edición 3D">
            <span class="tab-arrow" id="fsTabArrow">◀</span>
            <span class="tab-label">✏️ Editar 3D</span>
          </button>

          <div class="drawer-header">
            <h4>✏️ Editar modelo 3D</h4>
            <button class="pill" id="btnCloseDrawer" type="button" title="Plegar panel">✕</button>
          </div>

          <div class="drawer-body">
            <div class="sec-box" id="secGaleria" style="display:none;">
              <div class="sec-title">🖼️ Portada y cara trasera</div>
              <div class="ctrl-row" id="wrapSelEdicion" style="display:none;">
                <div class="ctrl-label">
                  <span>💿 Edición del álbum (Discogs)</span>
                </div>
                <select id="selEdicionFs" class="ed-select"></select>
              </div>
              <div class="gal-grid" id="galGrid"></div>
              <button class="btn-secondary" id="btnClearBack" type="button">🚫 Quitar imagen trasera</button>
            </div>

            <div class="sec-box">
              <div class="sec-title">📐 Lomos laterales</div>
              <label class="chk-row">
                <input type="checkbox" id="chkLomoOn" />
                <span>Extraer lomos de la trasera</span>
              </label>
              <div class="ctrl-row">
                <div class="ctrl-label">
                  <span>Recorte por lomo</span>
                  <span id="valLomoPct">4.2%</span>
                </div>
                <input type="range" id="rngLomoPct" min="0" max="10" step="0.1" />
              </div>
            </div>

            <div class="sec-box">
              <div class="sec-title">🎬 Movimiento, ángulo y cámara</div>
              <label class="chk-row">
                <input type="checkbox" id="chkGiroIni" />
                <span>Rotación automática activa</span>
              </label>
              <div class="ctrl-row">
                <div class="ctrl-label">
                  <span>Velocidad de giro</span>
                  <span id="valVel">1.0x</span>
                </div>
                <input type="range" id="rngVel" min="0.1" max="3.5" step="0.1" />
              </div>
              <div class="ctrl-row">
                <div class="ctrl-label">
                  <span>Iluminación / brillo</span>
                  <span id="valBrillo">1.15</span>
                </div>
                <input type="range" id="rngBrillo" min="0.5" max="2.0" step="0.05" />
              </div>
              <div class="ctrl-row">
                <div class="ctrl-label">
                  <span>Ángulo horizontal</span>
                  <span id="valAngY">-20°</span>
                </div>
                <input type="range" id="rngAngY" min="-180" max="180" step="5" />
              </div>
              <div class="ctrl-row">
                <div class="ctrl-label">
                  <span>Inclinación vertical</span>
                  <span id="valAngX">5°</span>
                </div>
                <input type="range" id="rngAngX" min="-45" max="45" step="1" />
              </div>
              <div class="ctrl-row">
                <div class="ctrl-label">
                  <span>Distancia de cámara (zoom)</span>
                  <span id="valZoom">4.05</span>
                </div>
                <input type="range" id="rngZoom" min="2.5" max="7.0" step="0.05" />
              </div>
            </div>
          </div>

          <div class="drawer-footer">
            <button class="btn-primary" id="btnSaveFs" type="button">💾 Guardar en la ficha</button>
            <button class="btn-secondary" id="btnResetFs" type="button">↺ Restablecer valores</button>
            <div id="fsStatusMsg"></div>
          </div>
        </aside>
      </div>

      <script>
        (function() {{
          const container = document.getElementById("wrap");
          const btnToggle = document.getElementById("btnToggle");
          const btnFront = document.getElementById("btnFront");
          const btnBack = document.getElementById("btnBack");
          const btnSpine = document.getElementById("btnSpine");
          const btnFullscreen = document.getElementById("btnFullscreen");

          const fsDrawerTab = document.getElementById("fsDrawerTab");
          const fsTabArrow = document.getElementById("fsTabArrow");
          const btnCloseDrawer = document.getElementById("btnCloseDrawer");
          const secGaleria = document.getElementById("secGaleria");
          const wrapSelEdicion = document.getElementById("wrapSelEdicion");
          const selEdicionFs = document.getElementById("selEdicionFs");
          const galGrid = document.getElementById("galGrid");
          const btnClearBack = document.getElementById("btnClearBack");
          const chkLomoOn = document.getElementById("chkLomoOn");
          const rngLomoPct = document.getElementById("rngLomoPct");
          const valLomoPct = document.getElementById("valLomoPct");
          const chkGiroIni = document.getElementById("chkGiroIni");
          const rngVel = document.getElementById("rngVel");
          const valVel = document.getElementById("valVel");
          const rngBrillo = document.getElementById("rngBrillo");
          const valBrillo = document.getElementById("valBrillo");
          const rngAngY = document.getElementById("rngAngY");
          const valAngY = document.getElementById("valAngY");
          const rngAngX = document.getElementById("rngAngX");
          const valAngX = document.getElementById("valAngX");
          const rngZoom = document.getElementById("rngZoom");
          const valZoom = document.getElementById("valZoom");
          const btnSaveFs = document.getElementById("btnSaveFs");
          const btnResetFs = document.getElementById("btnResetFs");
          const fsStatusMsg = document.getElementById("fsStatusMsg");

          const imgStore = {img_store_safe};
          const imgOf = (it) => (imgStore[it.url] || it.url);
          const albumTitle = {titulo_safe};
          const artistName = {artista_safe};
          const fmtText = {formato_safe}.toLowerCase();
          const coverUrl = {portada_safe};
          const backUrl = {reverso_safe};
          const discoIdx = {disco_idx_val};
          const galleryItems = {galeria_safe};
          const galleryEditions = {ediciones_safe};
          let selectedEditionIdx = 0;

          let currentFrontRawUrl = {portada_orig_safe};
          let currentBackRawUrl = {reverso_orig_safe};
          let currentBackTex = null;

          let spineFracCfg = {spine_frac_val};
          let useSpineFromBack = {usar_lomos_js};
          let spinSpeedMult = {vel_giro_val};
          let initYaw = {ang_y_rad};
          let initPitch = {ang_x_rad};
          let currentDist = {cam_dist_val};
          let brightnessMult = {brillo_val};
          let initSpin = {giro_ini_js};

          if (!window.THREE) {{
            container.innerHTML = '<div style="padding:16px;font-size:12px;color:#9ca3af;">Vista 3D no disponible sin conexión a Three.js.</div>';
            return;
          }}

          const scene = new THREE.Scene();
          const camera = new THREE.PerspectiveCamera(36, Math.max(container.clientWidth, 1) / Math.max(container.clientHeight, 1), 0.1, 100);
          camera.position.set(0, 0.25, currentDist);
          camera.lookAt(0, 0, 0);

          const renderer = new THREE.WebGLRenderer({{ antialias: true, alpha: true }});
          renderer.setSize(Math.max(container.clientWidth, 1), Math.max(container.clientHeight, 1));
          renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
          container.insertBefore(renderer.domElement, container.firstChild);

          const ambient = new THREE.AmbientLight(0xffffff, 1.18 * brightnessMult);
          scene.add(ambient);

          const dirLight1 = new THREE.DirectionalLight(0xffffff, 1.75 * brightnessMult);
          dirLight1.position.set(3, 4, 3);
          scene.add(dirLight1);

          const dirLight2 = new THREE.DirectionalLight(0x93c5fd, 1.1 * brightnessMult);
          dirLight2.position.set(-3, 2, -2);
          scene.add(dirLight2);

          function applyBrightness(b) {{
            brightnessMult = b;
            ambient.intensity = 1.18 * b;
            dirLight1.intensity = 1.75 * b;
            dirLight2.intensity = 1.1 * b;
          }}

          const caseGroup = new THREE.Group();
          scene.add(caseGroup);

          const isVinyl = fmtText.includes("lp") || fmtText.includes("vinyl") || fmtText.includes("vinilo");
          // Cartón mate (sin carcasa acrílica): vinilo/LP, digipak, slipcase, gatefold, funda de papel
          const isCardboard = isVinyl || ["digipak", "digipack", "slipcase", "gatefold", "cardboard", "paper sleeve", "papersleeve"]
            .some((k) => fmtText.includes(k));
          // Dimensiones reales en mm: CD jewel case estándar = 142 (ancho) x 125 (alto) x 10 (grosor) mm
          // Vinilo LP estándar = 315 x 315 x 5 mm
          const wMm = isVinyl ? 315.0 : 142.0;
          const hMm = isVinyl ? 315.0 : 125.0;
          const dMm = (isVinyl ? 5.0 : 10.0) * {escala_lomo_val};
          const baseWidth = 2.35;
          const w = baseWidth;
          const h = baseWidth * (hMm / wMm);
          const d = baseWidth * (dMm / wMm);

          function makeCoverCanvas(labelText, subText, bg1, bg2) {{
            const c = document.createElement("canvas");
            const cw = Math.round(1024 * (wMm / hMm));
            const ch = 1024;
            c.width = cw;
            c.height = ch;
            const ctx = c.getContext("2d");
            const grad = ctx.createLinearGradient(0, 0, cw, ch);
            grad.addColorStop(0, bg1);
            grad.addColorStop(1, bg2);
            ctx.fillStyle = grad;
            ctx.fillRect(0, 0, cw, ch);
            ctx.strokeStyle = "rgba(255,255,255,0.18)";
            ctx.lineWidth = 16;
            ctx.strokeRect(36, 36, cw - 72, ch - 72);
            ctx.fillStyle = "#f8fafc";
            ctx.font = "bold 60px sans-serif";
            ctx.textAlign = "center";
            ctx.fillText(labelText.slice(0, 24), cw / 2, 460);
            ctx.fillStyle = "#cbd5e1";
            ctx.font = "40px sans-serif";
            ctx.fillText(subText.slice(0, 28), cw / 2, 544);
            const tex = new THREE.CanvasTexture(c);
            tex.colorSpace = THREE.SRGBColorSpace;
            return tex;
          }}

          function makeSpineCanvas(title, artist) {{
            const c = document.createElement("canvas");
            c.width = 256;
            c.height = 1024;
            const ctx = c.getContext("2d");
            ctx.fillStyle = "#1e293b";
            ctx.fillRect(0, 0, 256, 1024);
            ctx.save();
            ctx.translate(128, 512);
            ctx.rotate(-Math.PI / 2);
            ctx.fillStyle = "#f8fafc";
            ctx.font = "bold 44px sans-serif";
            ctx.textAlign = "center";
            ctx.fillText(`${{artist}} - ${{title}}`.slice(0, 38), 0, 16);
            ctx.restore();
            const tex = new THREE.CanvasTexture(c);
            tex.colorSpace = THREE.SRGBColorSpace;
            return tex;
          }}

          const defaultFrontTex = makeCoverCanvas(albumTitle, artistName, "#1e293b", "#0f172a");
          const defaultBackTex = makeCoverCanvas(albumTitle, "Back / Tracklist", "#111827", "#1f2937");
          const defaultSpineTex = makeSpineCanvas(albumTitle, artistName);
          const edgeMat = new THREE.MeshStandardMaterial({{
            color: isCardboard ? 0xd6c9b0 : 0xe2e8f0,
            metalness: isCardboard ? 0.0 : 0.45,
            roughness: isCardboard ? 0.92 : 0.25,
          }});

          const frontMat = new THREE.MeshStandardMaterial({{ map: defaultFrontTex, roughness: isCardboard ? 0.85 : 0.35, metalness: isCardboard ? 0.0 : 0.1 }});
          const backMat = new THREE.MeshStandardMaterial({{ map: defaultBackTex, roughness: isCardboard ? 0.88 : 0.48, metalness: isCardboard ? 0.0 : 0.1 }});
          const spineRightMat = new THREE.MeshStandardMaterial({{ map: defaultSpineTex, roughness: isCardboard ? 0.88 : 0.38, metalness: isCardboard ? 0.0 : 0.15 }});
          const spineLeftMat = new THREE.MeshStandardMaterial({{ map: defaultSpineTex, roughness: isCardboard ? 0.88 : 0.38, metalness: isCardboard ? 0.0 : 0.15 }});

          const boxGeom = new THREE.BoxGeometry(w, h, d);
          const materials = [spineRightMat, spineLeftMat, edgeMat, edgeMat, frontMat, backMat];
          const boxMesh = new THREE.Mesh(boxGeom, materials);
          caseGroup.add(boxMesh);

          if (!isCardboard) {{
            const shellGeom = new THREE.BoxGeometry(w + 0.03, h + 0.03, d + 0.02);
            const shellMat = new THREE.MeshPhysicalMaterial({{
              color: 0xffffff,
              transparent: true,
              opacity: 0.08,
              roughness: 0.08,
              metalness: 0.05,
              clearcoat: 1.0,
              clearcoatRoughness: 0.06,
            }});
            const shellMesh = new THREE.Mesh(shellGeom, shellMat);
            caseGroup.add(shellMesh);
          }}

          const maxAniso = renderer.capabilities.getMaxAnisotropy();
          const texLoader = new THREE.TextureLoader();
          texLoader.setCrossOrigin("anonymous");

          function applyBackAndSpineMapping() {{
            if (!currentBackTex) {{
              backMat.map = defaultBackTex;
              backMat.needsUpdate = true;
              spineRightMat.map = defaultSpineTex;
              spineRightMat.needsUpdate = true;
              spineLeftMat.map = defaultSpineTex;
              spineLeftMat.needsUpdate = true;
              return;
            }}
            if (useSpineFromBack && spineFracCfg > 0.0) {{
              const f = Math.max(0.0, Math.min(0.22, spineFracCfg));
              const backTexCenter = currentBackTex.clone();
              backTexCenter.anisotropy = maxAniso;
              backTexCenter.needsUpdate = true;
              backTexCenter.repeat.set(1 - 2 * f, 1);
              backTexCenter.offset.set(f, 0);
              backMat.map = backTexCenter;
              backMat.needsUpdate = true;

              const leftEdgeTex = currentBackTex.clone();
              leftEdgeTex.anisotropy = maxAniso;
              leftEdgeTex.needsUpdate = true;
              leftEdgeTex.repeat.set(f, 1);
              leftEdgeTex.offset.set(0, 0);
              spineRightMat.map = leftEdgeTex;
              spineRightMat.needsUpdate = true;

              const rightEdgeTex = currentBackTex.clone();
              rightEdgeTex.anisotropy = maxAniso;
              rightEdgeTex.needsUpdate = true;
              rightEdgeTex.repeat.set(f, 1);
              rightEdgeTex.offset.set(1 - f, 0);
              spineLeftMat.map = rightEdgeTex;
              spineLeftMat.needsUpdate = true;
            }} else {{
              const fullBack = currentBackTex.clone();
              fullBack.anisotropy = maxAniso;
              fullBack.needsUpdate = true;
              fullBack.repeat.set(1, 1);
              fullBack.offset.set(0, 0);
              backMat.map = fullBack;
              backMat.needsUpdate = true;

              spineRightMat.map = defaultSpineTex;
              spineRightMat.needsUpdate = true;
              spineLeftMat.map = defaultSpineTex;
              spineLeftMat.needsUpdate = true;
            }}
          }}

          function loadFrontTexture(srcUrl) {{
            if (!srcUrl) {{
              frontMat.map = defaultFrontTex;
              frontMat.needsUpdate = true;
              return;
            }}
            texLoader.load(
              srcUrl,
              (tex) => {{
                tex.anisotropy = maxAniso;
                tex.colorSpace = THREE.SRGBColorSpace;
                tex.needsUpdate = true;
                frontMat.map = tex;
                frontMat.needsUpdate = true;
              }},
              undefined,
              () => {{
                const imgEl = new Image();
                imgEl.onload = () => {{
                  const tex2 = new THREE.Texture(imgEl);
                  tex2.anisotropy = maxAniso;
                  tex2.colorSpace = THREE.SRGBColorSpace;
                  tex2.needsUpdate = true;
                  frontMat.map = tex2;
                  frontMat.needsUpdate = true;
                }};
                imgEl.src = srcUrl;
              }}
            );
          }}

          function loadBackTexture(srcUrl) {{
            if (!srcUrl) {{
              currentBackTex = null;
              applyBackAndSpineMapping();
              return;
            }}
            texLoader.load(
              srcUrl,
              (tex) => {{
                tex.anisotropy = maxAniso;
                tex.colorSpace = THREE.SRGBColorSpace;
                tex.needsUpdate = true;
                currentBackTex = tex;
                applyBackAndSpineMapping();
              }},
              undefined,
              () => {{
                const imgEl = new Image();
                imgEl.onload = () => {{
                  const tex2 = new THREE.Texture(imgEl);
                  tex2.anisotropy = maxAniso;
                  tex2.colorSpace = THREE.SRGBColorSpace;
                  tex2.needsUpdate = true;
                  currentBackTex = tex2;
                  applyBackAndSpineMapping();
                }};
                imgEl.src = srcUrl;
              }}
            );
          }}

          loadFrontTexture(coverUrl);
          loadBackTexture(backUrl);

          caseGroup.rotation.y = initYaw;
          caseGroup.rotation.x = Math.max(-0.85, Math.min(0.85, initPitch));

          let spinning = initSpin;
          function updateToggleLabel() {{
            btnToggle.textContent = spinning ? "⏸ Pausar" : "▶ Girar";
          }}
          updateToggleLabel();

          function setSpin(val) {{
            spinning = val;
            chkGiroIni.checked = val;
            updateToggleLabel();
          }}

          btnToggle.addEventListener("click", () => setSpin(!spinning));
          btnFront.addEventListener("click", () => {{
            setSpin(false);
            caseGroup.rotation.set(initPitch, 0, 0);
          }});
          btnBack.addEventListener("click", () => {{
            setSpin(false);
            caseGroup.rotation.set(initPitch, Math.PI, 0);
          }});
          btnSpine.addEventListener("click", () => {{
            setSpin(false);
            caseGroup.rotation.set(initPitch, -Math.PI / 2, 0);
          }});

          function syncDrawerControlsFromState() {{
            chkLomoOn.checked = useSpineFromBack;
            const pctVal = Math.round(spineFracCfg * 1000) / 10;
            rngLomoPct.value = pctVal;
            rngLomoPct.disabled = !useSpineFromBack;
            valLomoPct.textContent = `${{pctVal.toFixed(1)}}%`;

            chkGiroIni.checked = spinning;
            rngVel.value = spinSpeedMult;
            valVel.textContent = `${{spinSpeedMult.toFixed(1)}}x`;

            rngBrillo.value = brightnessMult;
            valBrillo.textContent = brightnessMult.toFixed(2);

            const degY = Math.round((initYaw * 180) / Math.PI);
            rngAngY.value = degY;
            valAngY.textContent = `${{degY}}°`;

            const degX = Math.round((initPitch * 180) / Math.PI);
            rngAngX.value = degX;
            valAngX.textContent = `${{degX}}°`;

            rngZoom.value = currentDist;
            valZoom.textContent = currentDist.toFixed(2);
          }}

          function initEditionSelector() {{
            if (!Array.isArray(galleryEditions) || galleryEditions.length === 0) {{
              wrapSelEdicion.style.display = "none";
              return;
            }}
            wrapSelEdicion.style.display = "flex";
            selEdicionFs.innerHTML = "";
            galleryEditions.forEach((ed, idxEd) => {{
              const opt = document.createElement("option");
              opt.value = String(idxEd);
              opt.textContent = ed.etiqueta || `Edición #${{idxEd + 1}}`;
              selEdicionFs.appendChild(opt);
            }});
            selEdicionFs.value = String(selectedEditionIdx);
          }}

          selEdicionFs.addEventListener("change", () => {{
            selectedEditionIdx = parseInt(selEdicionFs.value || "0", 10) || 0;
            renderGalleryCards();
          }});

          function renderGalleryCards() {{
            const activeItems = (Array.isArray(galleryEditions) && galleryEditions.length > 0)
              ? ((galleryEditions[selectedEditionIdx] && galleryEditions[selectedEditionIdx].imagenes) || [])
              : galleryItems;

            if (!Array.isArray(activeItems) || activeItems.length === 0) {{
              secGaleria.style.display = "none";
              return;
            }}
            secGaleria.style.display = "flex";
            galGrid.innerHTML = "";
            activeItems.forEach((item) => {{
              const card = document.createElement("div");
              card.className = "gal-card";

              const img = document.createElement("img");
              img.src = imgOf(item);
              img.alt = item.etiqueta || "Carátula";
              card.appendChild(img);

              const cap = document.createElement("div");
              cap.className = "gal-cap";
              cap.textContent = item.etiqueta || "Imagen";
              cap.title = item.etiqueta || "";
              card.appendChild(cap);

              const btns = document.createElement("div");
              btns.className = "gal-btns";

              const bF = document.createElement("button");
              bF.type = "button";
              bF.className = "mini-btn" + (currentFrontRawUrl === item.url ? " active" : "");
              bF.textContent = currentFrontRawUrl === item.url ? "✓ Frente" : "Frente";
              bF.addEventListener("click", () => {{
                currentFrontRawUrl = item.url;
                loadFrontTexture(imgOf(item));
                renderGalleryCards();
              }});

              const bB = document.createElement("button");
              bB.type = "button";
              bB.className = "mini-btn" + (currentBackRawUrl === item.url ? " active" : "");
              bB.textContent = currentBackRawUrl === item.url ? "✓ Atrás" : "Atrás";
              bB.addEventListener("click", () => {{
                currentBackRawUrl = item.url;
                loadBackTexture(imgOf(item));
                renderGalleryCards();
              }});

              btns.appendChild(bF);
              btns.appendChild(bB);
              card.appendChild(btns);
              galGrid.appendChild(card);
            }});
          }}

          syncDrawerControlsFromState();
          initEditionSelector();
          renderGalleryCards();

          btnClearBack.addEventListener("click", () => {{
            currentBackRawUrl = "";
            loadBackTexture("");
            renderGalleryCards();
          }});

          chkLomoOn.addEventListener("change", () => {{
            useSpineFromBack = chkLomoOn.checked;
            rngLomoPct.disabled = !useSpineFromBack;
            applyBackAndSpineMapping();
          }});

          rngLomoPct.addEventListener("input", () => {{
            const pct = parseFloat(rngLomoPct.value);
            spineFracCfg = pct / 100.0;
            valLomoPct.textContent = `${{pct.toFixed(1)}}%`;
            applyBackAndSpineMapping();
          }});

          chkGiroIni.addEventListener("change", () => {{
            setSpin(chkGiroIni.checked);
          }});

          rngVel.addEventListener("input", () => {{
            spinSpeedMult = parseFloat(rngVel.value);
            valVel.textContent = `${{spinSpeedMult.toFixed(1)}}x`;
          }});

          rngBrillo.addEventListener("input", () => {{
            const b = parseFloat(rngBrillo.value);
            valBrillo.textContent = b.toFixed(2);
            applyBrightness(b);
          }});

          rngAngY.addEventListener("input", () => {{
            const deg = parseFloat(rngAngY.value);
            valAngY.textContent = `${{Math.round(deg)}}°`;
            initYaw = (deg * Math.PI) / 180.0;
            caseGroup.rotation.y = initYaw;
          }});

          rngAngX.addEventListener("input", () => {{
            const deg = parseFloat(rngAngX.value);
            valAngX.textContent = `${{Math.round(deg)}}°`;
            initPitch = Math.max(-0.85, Math.min(0.85, (deg * Math.PI) / 180.0));
            caseGroup.rotation.x = initPitch;
          }});

          btnResetFs.addEventListener("click", () => {{
            useSpineFromBack = true;
            spineFracCfg = 0.042;
            spinSpeedMult = 1.0;
            applyBrightness(1.15);
            initYaw = (-20 * Math.PI) / 180.0;
            initPitch = (5 * Math.PI) / 180.0;
            currentDist = 4.05;
            syncCameraDistance();
            caseGroup.rotation.set(initPitch, initYaw, 0);
            setSpin(true);
            applyBackAndSpineMapping();
            syncDrawerControlsFromState();
            fsStatusMsg.textContent = "Valores restablecidos.";
            setTimeout(() => {{ fsStatusMsg.textContent = ""; }}, 2200);
          }});

          function enviarGuardadoAStreamlit(serializedPayload, mantenerFs) {{
            try {{
              const pWin = window.parent;
              const pDoc = pWin && pWin.document;
              if (pDoc) {{
                const targetInput = pDoc.querySelector(`input[aria-label="save_3d_bridge_${{discoIdx}}"]`);
                const btns = Array.from(pDoc.querySelectorAll('button'));
                const targetBtn = btns.find((b) => (b.innerText || b.textContent || "").trim() === `apply_save_3d_${{discoIdx}}`);
                if (targetInput && targetBtn) {{
                  const boxIn = targetInput.closest('[data-testid="stTextInput"]');
                  if (boxIn && boxIn.style.display === "none") {{
                    boxIn.style.display = "block";
                    boxIn.style.position = "fixed";
                    boxIn.style.left = "-9999px";
                    boxIn.style.top = "0";
                    boxIn.style.width = "1px";
                    boxIn.style.height = "1px";
                    boxIn.style.opacity = "0";
                  }}
                  // Streamlit solo envía el valor de un text_input al servidor al perder el foco o con Enter.
                  // Antes solo se lanzaba "input" y se hacía clic al botón, así que Python recibía el campo vacío.
                  targetInput.focus();
                  const nativeSetter = Object.getOwnPropertyDescriptor(pWin.HTMLInputElement.prototype, "value").set;
                  nativeSetter.call(targetInput, serializedPayload);
                  targetInput.dispatchEvent(new Event("input", {{ bubbles: true }}));
                  setTimeout(() => {{
                    targetInput.dispatchEvent(new KeyboardEvent("keydown", {{ key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true }}));
                    targetInput.blur();
                  }}, 80);
                  return true;
                }}
              }}
            }} catch (_) {{}}
            return false;
          }}

          let isSavingFs = false;
          btnSaveFs.addEventListener("click", async () => {{
            if (isSavingFs) return;
            if (discoIdx < 0) {{
              fsStatusMsg.textContent = "Vista previa actualizada.";
              return;
            }}
            isSavingFs = true;
            btnSaveFs.disabled = true;
            const estabaEnFs = isAnyFullscreen();
            const drawerEstabaAbierto = container.classList.contains("drawer-open");
            const payload = {{
              idx: discoIdx,
              frente_url: currentFrontRawUrl,
              atras_url: currentBackRawUrl,
              lomo_on: useSpineFromBack,
              lomo_pct: Math.round(spineFracCfg * 1000) / 10,
              vel: Math.round(spinSpeedMult * 10) / 10,
              ang_y: Math.round((initYaw * 180) / Math.PI),
              ang_x: Math.round((initPitch * 180) / Math.PI),
              zoom: Math.round(currentDist * 100) / 100,
              brillo: Math.round(brightnessMult * 100) / 100,
              giro_ini: spinning,
              mantener_fs: estabaEnFs,
              drawer_abierto: drawerEstabaAbierto,
            }};
            fsStatusMsg.textContent = "Guardando en la ficha...";
            const serializedPayload = JSON.stringify(payload);

            // 1. Vía nativa sin cerrar pantalla completa ni recargar toda la página
            if (enviarGuardadoAStreamlit(serializedPayload, estabaEnFs)) {{
              setTimeout(() => {{
                isSavingFs = false;
                btnSaveFs.disabled = false;
              }}, 8000);
              return;
            }}

            // 2. Respaldo por query_params si el puente DOM no estuviera disponible
            let navigated = false;
            const candidates = [window.top, window.parent, window];
            for (const wCand of candidates) {{
              if (!wCand) continue;
              try {{
                const hrefCand = wCand.location && wCand.location.href;
                if (!hrefCand || hrefCand === "about:blank" || hrefCand.startsWith("about:")) continue;
                const u = new URL(hrefCand);
                u.searchParams.set("save_3d", serializedPayload);
                wCand.location.assign(u.toString());
                navigated = true;
                break;
              }} catch (_) {{}}
            }}
            if (!navigated) {{
              try {{
                const refUrl = document.referrer;
                if (refUrl) {{
                  const u = new URL(refUrl);
                  u.searchParams.set("save_3d", serializedPayload);
                  window.top.location.href = u.toString();
                  navigated = true;
                }}
              }} catch (_) {{}}
            }}
            if (!navigated) {{
              fsStatusMsg.textContent = "No se pudo sincronizar con la ficha.";
            }}
          }});

          function toggleDrawer(forceState) {{
            const next = typeof forceState === "boolean"
              ? forceState
              : !container.classList.contains("drawer-open");
            container.classList.toggle("drawer-open", next);
            fsTabArrow.textContent = next ? "▶" : "◀";
          }}

          fsDrawerTab.addEventListener("click", () => toggleDrawer());
          btnCloseDrawer.addEventListener("click", () => toggleDrawer(false));

          const startInFullscreen = {iniciar_fs_js};
          const startDrawerOpen = {iniciar_drawer_js};
          const widgetKeySuffix = {key_suffix_safe};
          let pseudoFs = false;
          function getEffectiveCameraZ(baseDist, wPx, hPx) {{
            const aspect = wPx / Math.max(hPx, 1);
            if (aspect < 1.05) {{
              return Math.min(9.5, baseDist / Math.max(aspect * 1.05, 0.50));
            }}
            return baseDist;
          }}

          function syncCameraDistance() {{
            const wPx = Math.max(container.clientWidth || window.innerWidth || 300, 1);
            const hPx = Math.max(container.clientHeight || window.innerHeight || 270, 1);
            camera.position.z = getEffectiveCameraZ(currentDist, wPx, hPx);
          }}

          rngZoom.addEventListener("input", () => {{
            currentDist = parseFloat(rngZoom.value);
            valZoom.textContent = currentDist.toFixed(2);
            syncCameraDistance();
          }});

          function resizeRenderer() {{
            const wPx = Math.max(container.clientWidth || window.innerWidth || 300, 1);
            const hPx = Math.max(container.clientHeight || window.innerHeight || 270, 1);
            camera.aspect = wPx / hPx;
            camera.updateProjectionMatrix();
            renderer.setSize(wPx, hPx);
            syncCameraDistance();
          }}

          function isNativeFullscreen() {{
            try {{
              return Boolean(
                document.fullscreenElement ||
                document.webkitFullscreenElement ||
                (window.parent && window.parent.document && (
                  window.parent.document.fullscreenElement ||
                  window.parent.document.webkitFullscreenElement
                ))
              );
            }} catch (_) {{
              return Boolean(document.fullscreenElement || document.webkitFullscreenElement);
            }}
          }}

          async function requestRealFullscreen() {{
            const targets = [];
            try {{
              if (window.frameElement && typeof window.frameElement.requestFullscreen === "function") {{
                targets.push(window.frameElement);
              }}
            }} catch (_) {{}}
            if (typeof container.requestFullscreen === "function") {{
              targets.push(container);
            }}
            for (const el of targets) {{
              try {{
                const req = el.requestFullscreen || el.webkitRequestFullscreen;
                if (typeof req === "function") {{
                  const res = req.call(el);
                  if (res && typeof res.then === "function") {{
                    await res;
                  }}
                  if (isNativeFullscreen()) return true;
                }}
              }} catch (_) {{}}
            }}
            return isNativeFullscreen();
          }}

          async function exitRealFullscreen() {{
            try {{
              if (document.fullscreenElement && typeof document.exitFullscreen === "function") {{
                await document.exitFullscreen();
              }} else if (document.webkitFullscreenElement && typeof document.webkitExitFullscreen === "function") {{
                await document.webkitExitFullscreen();
              }} else if (window.parent && window.parent.document) {{
                const pDoc = window.parent.document;
                if (pDoc.fullscreenElement && typeof pDoc.exitFullscreen === "function") {{
                  await pDoc.exitFullscreen();
                }} else if (pDoc.webkitFullscreenElement && typeof pDoc.webkitExitFullscreen === "function") {{
                  await pDoc.webkitExitFullscreen();
                }}
              }}
            }} catch (_) {{}}
          }}

          function syncParentIframeFs(active) {{
            try {{
              const frame = window.frameElement;
              if (!frame) return;
              const pDoc = window.parent && window.parent.document;
              const dialogBox = pDoc ? (pDoc.querySelector('[data-testid="stDialog"] [role="dialog"]') || pDoc.querySelector('[role="dialog"]')) : null;
              if (active) {{
                if (frame.dataset.origStyle === undefined) {{
                  frame.dataset.origStyle = frame.getAttribute("style") || "";
                }}
                if (dialogBox && dialogBox.dataset.origFsTransform === undefined) {{
                  dialogBox.dataset.origFsTransform = dialogBox.style.transform || "";
                  dialogBox.style.transform = "none";
                }}
                frame.style.setProperty("position", "fixed", "important");
                frame.style.setProperty("top", "0", "important");
                frame.style.setProperty("left", "0", "important");
                frame.style.setProperty("right", "0", "important");
                frame.style.setProperty("bottom", "0", "important");
                frame.style.setProperty("width", "100vw", "important");
                frame.style.setProperty("height", "100vh", "important");
                frame.style.setProperty("max-width", "100vw", "important");
                frame.style.setProperty("max-height", "100vh", "important");
                frame.style.setProperty("z-index", "2147483647", "important");
                frame.style.setProperty("border", "none", "important");
                frame.style.setProperty("margin", "0", "important");
                frame.style.setProperty("background", "#0e1117", "important");
              }} else {{
                if (dialogBox && dialogBox.dataset.origFsTransform !== undefined) {{
                  dialogBox.style.transform = dialogBox.dataset.origFsTransform;
                  delete dialogBox.dataset.origFsTransform;
                }}
                if (frame.dataset.origStyle !== undefined) {{
                  frame.setAttribute("style", frame.dataset.origStyle);
                  delete frame.dataset.origStyle;
                }} else {{
                  frame.style.position = "";
                  frame.style.top = "";
                  frame.style.left = "";
                  frame.style.right = "";
                  frame.style.bottom = "";
                  frame.style.width = "100%";
                  frame.style.height = "280px";
                  frame.style.zIndex = "";
                }}
              }}
            }} catch (_) {{}}
          }}

          function isAnyFullscreen() {{
            return isNativeFullscreen() || pseudoFs;
          }}

          function updateFsState() {{
            const nativeFs = isNativeFullscreen();
            const fsActive = nativeFs || pseudoFs;
            btnFullscreen.textContent = fsActive ? "✕ Salir completa" : "⛶ Pantalla completa";
            container.classList.toggle("is-fs", fsActive);
            container.classList.toggle("native-fs", nativeFs);
            container.classList.toggle("pseudo-fs", pseudoFs);
            syncParentIframeFs(pseudoFs);
            if (!fsActive) {{
              container.classList.remove("drawer-open");
              fsTabArrow.textContent = "◀";
            }}
            resizeRenderer();
            requestAnimationFrame(resizeRenderer);
          }}

          btnFullscreen.addEventListener("click", async () => {{
            if (isAnyFullscreen()) {{
              pseudoFs = false;
              if (isNativeFullscreen()) {{
                await exitRealFullscreen();
              }}
              updateFsState();
              setTimeout(resizeRenderer, 60);
              setTimeout(resizeRenderer, 250);
              return;
            }}

            const enteredReal = await requestRealFullscreen();
            pseudoFs = !enteredReal;
            updateFsState();
            setTimeout(resizeRenderer, 80);
            setTimeout(resizeRenderer, 250);
          }});

          function onAnyFullscreenChange() {{
            if (isNativeFullscreen()) {{
              pseudoFs = false;
            }}
            updateFsState();
            setTimeout(resizeRenderer, 60);
            setTimeout(resizeRenderer, 250);
          }}

          document.addEventListener("fullscreenchange", onAnyFullscreenChange);
          document.addEventListener("webkitfullscreenchange", onAnyFullscreenChange);
          try {{
            if (window.parent && window.parent.document) {{
              window.parent.document.addEventListener("fullscreenchange", onAnyFullscreenChange);
              window.parent.document.addEventListener("webkitfullscreenchange", onAnyFullscreenChange);
            }}
          }} catch (_) {{}}

          renderer.domElement.addEventListener("wheel", (e) => {{
            e.preventDefault();
            currentDist = Math.max(2.2, Math.min(8.0, currentDist + e.deltaY * 0.0025));
            syncCameraDistance();
            rngZoom.value = currentDist;
            valZoom.textContent = currentDist.toFixed(2);
          }}, {{ passive: false }});

          let isDragging = false;
          let activePointerId = null;
          let prevX = 0;
          let prevY = 0;
          const activeTouches = new Map();
          let initialPinchDist = null;
          let initialPinchCamDist = currentDist;

          function getTouchPairDistance() {{
            const pts = Array.from(activeTouches.values());
            if (pts.length < 2) return null;
            return Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
          }}

          renderer.domElement.addEventListener("pointerdown", (e) => {{
            if (e.button !== undefined && e.button !== 0 && e.pointerType === "mouse") return;
            activeTouches.set(e.pointerId, {{ x: e.clientX, y: e.clientY }});
            try {{
              renderer.domElement.setPointerCapture(e.pointerId);
            }} catch (_) {{}}

            if (activeTouches.size === 2) {{
              isDragging = false;
              activePointerId = null;
              initialPinchDist = getTouchPairDistance();
              initialPinchCamDist = currentDist;
            }} else if (activeTouches.size === 1) {{
              isDragging = true;
              activePointerId = e.pointerId;
              prevX = e.clientX;
              prevY = e.clientY;
            }}
          }});

          renderer.domElement.addEventListener("pointermove", (e) => {{
            if (activeTouches.has(e.pointerId)) {{
              activeTouches.set(e.pointerId, {{ x: e.clientX, y: e.clientY }});
            }}
            if (activeTouches.size === 2 && initialPinchDist) {{
              const distNow = getTouchPairDistance();
              if (distNow && distNow > 0) {{
                const scale = initialPinchDist / distNow;
                currentDist = Math.max(2.2, Math.min(8.0, initialPinchCamDist * scale));
                syncCameraDistance();
                rngZoom.value = currentDist;
                valZoom.textContent = currentDist.toFixed(2);
              }}
              return;
            }}
            if (!isDragging || e.pointerId !== activePointerId) return;
            const dx = e.clientX - prevX;
            const dy = e.clientY - prevY;
            prevX = e.clientX;
            prevY = e.clientY;
            caseGroup.rotation.y += dx * 0.013;
            caseGroup.rotation.x = Math.max(-0.85, Math.min(0.85, caseGroup.rotation.x + dy * 0.009));
          }});

          function endPointer(e) {{
            activeTouches.delete(e.pointerId);
            try {{
              if (renderer.domElement.hasPointerCapture(e.pointerId)) {{
                renderer.domElement.releasePointerCapture(e.pointerId);
              }}
            }} catch (_) {{}}
            if (activeTouches.size < 2) {{
              initialPinchDist = null;
            }}
            if (activeTouches.size === 1) {{
              const [remId, remPt] = activeTouches.entries().next().value;
              isDragging = true;
              activePointerId = remId;
              prevX = remPt.x;
              prevY = remPt.y;
            }} else {{
              isDragging = false;
              activePointerId = null;
            }}
          }}

          renderer.domElement.addEventListener("pointerup", endPointer);
          renderer.domElement.addEventListener("pointercancel", endPointer);

          function handleSpaceToggle(ev) {{
            if (ev.code !== "Space" && ev.key !== " ") return;
            const el = ev.target || document.activeElement;
            if (el) {{
              const tag = (el.tagName || "").toLowerCase();
              if (tag === "input" || tag === "textarea" || tag === "select" || tag === "button" || el.isContentEditable) {{
                return;
              }}
            }}
            ev.preventDefault();
            ev.stopPropagation();
            setSpin(!spinning);
          }}
          function handleIframeNavAndEsc(ev) {{
            if (ev.altKey || ev.ctrlKey || ev.metaKey) return;
            const el = ev.target || document.activeElement;
            if (el) {{
              const tag = (el.tagName || "").toLowerCase();
              if (tag === "input" || tag === "textarea" || tag === "select" || el.isContentEditable) {{
                return;
              }}
            }}
            if (ev.key === "Escape") {{
              if (document.fullscreenElement) {{
                document.exitFullscreen().catch(() => {{}});
                return;
              }}
              if (pseudoFs) {{
                pseudoFs = false;
                container.classList.remove("pseudo-fs");
                updateFsState();
                return;
              }}
              try {{
                if (window.parent && typeof window.parent.__fichaCloseDialog === "function") {{
                  ev.preventDefault();
                  ev.stopPropagation();
                  window.parent.__fichaCloseDialog();
                }}
              }} catch (_) {{}}
              return;
            }}
            if (ev.key === "ArrowLeft" || ev.key === "ArrowRight") {{
              if (isAnyFullscreen()) return;
              try {{
                if (window.parent && typeof window.parent.__fichaTriggerNav === "function") {{
                  ev.preventDefault();
                  ev.stopPropagation();
                  window.parent.__fichaTriggerNav(ev.key === "ArrowLeft" ? -1 : 1);
                }}
              }} catch (_) {{}}
            }}
          }}

          window.addEventListener("keydown", handleSpaceToggle, true);
          window.addEventListener("keydown", handleIframeNavAndEsc, true);
          try {{
            if (window.parent && window.parent !== window) {{
              if (window.parent.__caja3dSpaceHandler) {{
                window.parent.document.removeEventListener("keydown", window.parent.__caja3dSpaceHandler, true);
              }}
              window.parent.__caja3dSpaceHandler = handleSpaceToggle;
              window.parent.document.addEventListener("keydown", handleSpaceToggle, true);
            }}
          }} catch (_) {{}}

          window.addEventListener("resize", resizeRenderer);

          if (startInFullscreen && !widgetKeySuffix.startsWith("ed_")) {{
            pseudoFs = true;
            container.classList.add("pseudo-fs", "is-fs");
            if (startDrawerOpen) {{
              container.classList.add("drawer-open");
              fsTabArrow.textContent = "▶";
            }} else {{
              container.classList.remove("drawer-open");
              fsTabArrow.textContent = "◀";
            }}
            fsStatusMsg.textContent = "✅ Cambios guardados en la ficha.";
            setTimeout(() => {{ fsStatusMsg.textContent = ""; }}, 2800);
            updateFsState();
            requestAnimationFrame(resizeRenderer);
            setTimeout(resizeRenderer, 80);
          }} else {{
            syncParentIframeFs(false);
          }}

          function animate() {{
            requestAnimationFrame(animate);
            if (spinning && !isDragging) {{
              caseGroup.rotation.y += 0.007 * spinSpeedMult;
            }}
            renderer.render(scene, camera);
          }}
          animate();
        }})();
      </script>
    </body>
    </html>
    """
    components.html(html, height=280)


def _refrescar_dialogo(idx):
    """Vuelve a dibujar la ficha abierta. Los botones de foto guardan DESPUÉS de que la vista previa 3D ya se dibujó
    en esa misma ejecución, así que sin esto la vista previa seguía mostrando la foto anterior (parecía que no se
    había guardado) hasta la siguiente interacción."""
    try:
        st.rerun(scope="fragment")
    except TypeError:  # Streamlit < 1.37 no tiene scope: se reabre la ficha tras un rerun completo
        st.session_state["reabrir_ficha_idx"] = idx
        st.rerun()


@st.dialog("Ficha del disco", width="large")
def mostrar_detalles(idx):
    import streamlit.components.v1 as components

    if idx not in df_col.index:
        st.warning("Este disco ya no está disponible en la colección.")
        return

    orden_vis = st.session_state.get("orden_coleccion_visible") or list(df_col.index)
    orden_vis = [int(i) for i in orden_vis if int(i) in df_col.index]
    if idx not in orden_vis:
        orden_vis = list(df_col.index)
    pos_actual = orden_vis.index(idx)
    total_vis = len(orden_vis)
    idx_prev = orden_vis[(pos_actual - 1) % total_vis] if total_vis > 1 else None
    idx_next = orden_vis[(pos_actual + 1) % total_vis] if total_vis > 1 else None

    disco = df_col.loc[idx]

    if total_vis > 1:
        c_prev, c_pos, c_next = st.columns([1.1, 3.8, 1.1], vertical_alignment="center")
        with c_prev:
            if st.button("◀ Anterior", key=f"prev_album_{idx}_{pos_actual}", use_container_width=True, help="Álbum anterior (←)"):
                st.session_state["reabrir_ficha_idx"] = idx_prev
                st.rerun()
        with c_pos:
            st.markdown(
                f"<div class='ficha-nav-counter' style='text-align:center;font-size:0.82rem;color:#9ca3af;line-height:1.25;'>"
                f"Álbum <b>{pos_actual + 1}</b> de <b>{total_vis}</b>"
                f"<span class='hide-mobile-hint'> · Usa <b>←</b> y <b>→</b> para navegar · <b>Esc</b> salir</span></div>",
                unsafe_allow_html=True,
            )
        with c_next:
            if st.button("Siguiente ▶", key=f"next_album_{idx}_{pos_actual}", use_container_width=True, help="Álbum siguiente (→)"):
                st.session_state["reabrir_ficha_idx"] = idx_next
                st.rerun()

    components.html(
        f"""
        <script>
        (function() {{
            const win = window.parent || window;
            const doc = win.document;
            const currentIdx = {int(idx)};
            const canNav = {"true" if total_vis > 1 else "false"};
            let navLock = false;

            function isTypingTarget(el) {{
                if (!el) return false;
                const tag = (el.tagName || "").toLowerCase();
                if (tag === "input" || tag === "textarea" || tag === "select") return true;
                if (el.isContentEditable) return true;
                if (el.closest && el.closest('[data-baseweb="select"], [data-baseweb="popover"], [data-testid="stTextInput"], [data-testid="stTextArea"]')) {{
                    return true;
                }}
                return false;
            }}

            function findDialog() {{
                return doc.querySelector('[data-testid="stDialog"]') || doc.querySelector('[role="dialog"]');
            }}

            function triggerNav(delta) {{
                if (!canNav || navLock) return;
                const dialog = findDialog();
                if (!dialog) return;
                const labelMatch = delta < 0 ? "Anterior" : "Siguiente";
                const btns = Array.from(dialog.querySelectorAll('button'));
                const targetBtn = btns.find(b => (b.innerText || b.textContent || "").includes(labelMatch));
                if (targetBtn && !targetBtn.disabled) {{
                    navLock = true;
                    targetBtn.click();
                    setTimeout(() => {{ navLock = false; }}, 700);
                    return;
                }}
                try {{
                    navLock = true;
                    const u = new URL(win.location.href);
                    u.searchParams.set("nav_ficha", JSON.stringify({{ idx: currentIdx, delta: delta }}));
                    win.location.assign(u.toString());
                }} catch (_) {{
                    navLock = false;
                }}
            }}

            function closeDialog() {{
                const dialog = findDialog();
                if (!dialog) return;
                if (doc.fullscreenElement) {{
                    try {{ doc.exitFullscreen(); }} catch (_) {{}}
                    return;
                }}
                const iframes = Array.from(dialog.querySelectorAll('iframe'));
                for (const ifr of iframes) {{
                    try {{
                        const idoc = ifr.contentDocument || (ifr.contentWindow && ifr.contentWindow.document);
                        if (idoc) {{
                            if (idoc.fullscreenElement) {{
                                idoc.exitFullscreen();
                                return;
                            }}
                            const pseudoWrap = idoc.getElementById("wrap");
                            if (pseudoWrap && pseudoWrap.classList.contains("pseudo-fs")) {{
                                const fsBtn = idoc.getElementById("btnFullscreen");
                                if (fsBtn) fsBtn.click();
                                return;
                            }}
                        }}
                    }} catch (_) {{}}
                }}

                const closeBtn =
                    dialog.querySelector('button[aria-label="Close"]') ||
                    dialog.querySelector('button[aria-label="Cerrar"]') ||
                    dialog.querySelector('[data-testid="stDialogCloseButton"] button') ||
                    dialog.querySelector('[data-testid="stDialogCloseButton"]') ||
                    Array.from(dialog.querySelectorAll('button')).find(b => {{
                        const aria = (b.getAttribute("aria-label") || "").toLowerCase();
                        const title = (b.getAttribute("title") || "").toLowerCase();
                        return aria.includes("close") || aria.includes("cerrar") || title.includes("close") || title.includes("cerrar");
                    }});
                if (closeBtn) {{
                    closeBtn.click();
                }}
            }}

            function handleKeyDown(ev) {{
                if (ev.altKey || ev.ctrlKey || ev.metaKey) return;
                const dialog = findDialog();
                if (!dialog) return;

                if (ev.key === "Escape") {{
                    if (doc.querySelector('[data-baseweb="popover"]')) return;
                    ev.preventDefault();
                    ev.stopPropagation();
                    closeDialog();
                    return;
                }}

                if (isTypingTarget(doc.activeElement) || isTypingTarget(ev.target)) return;
                if (ev.key === "ArrowLeft") {{
                    ev.preventDefault();
                    ev.stopPropagation();
                    triggerNav(-1);
                }} else if (ev.key === "ArrowRight") {{
                    ev.preventDefault();
                    ev.stopPropagation();
                    triggerNav(1);
                }}
            }}

            win.__fichaTriggerNav = triggerNav;
            win.__fichaCloseDialog = closeDialog;

            if (win.__fichaKeyNavHandler) {{
                doc.removeEventListener("keydown", win.__fichaKeyNavHandler, true);
                win.removeEventListener("keydown", win.__fichaKeyNavHandler, true);
            }}
            win.__fichaKeyNavHandler = handleKeyDown;
            doc.addEventListener("keydown", handleKeyDown, true);
            win.addEventListener("keydown", handleKeyDown, true);
        }})();
        </script>
        """,
        height=0,
    )

    tab_ficha, tab_editar = st.tabs(["📄 Ficha", "✏️ Editar / Eliminar"])

    key_3d_frente = f"3d_frente_url_{idx}"
    key_3d_atras = f"3d_atras_url_{idx}"
    key_3d_lomo_on = f"3d_lomo_on_{idx}"
    key_3d_lomo_pct = f"3d_lomo_pct_{idx}"
    key_3d_vel = f"3d_vel_{idx}"
    key_3d_ang_y = f"3d_ang_y_{idx}"
    key_3d_ang_x = f"3d_ang_x_{idx}"
    key_3d_zoom = f"3d_zoom_{idx}"
    key_3d_brillo = f"3d_brillo_{idx}"
    key_3d_giro_ini = f"3d_giro_ini_{idx}"
    key_3d_guardado = f"3d_guardado_msg_{idx}"

    def _leer_float_col(col_name, defecto):
        try:
            return float(str(disco.get(col_name, defecto) or defecto).replace(",", "."))
        except ValueError:
            return float(defecto)

    portada_guardada = str(disco.get("Portada", "") or "").strip()
    frente_csv = str(disco.get("Portada_3D_Frente", "") or "").strip()
    atras_csv = str(disco.get("Portada_3D_Atras", "") or "").strip()
    lomo_on_csv = str(disco.get("Lomo_3D_Activo", "1") or "1").strip().lower() not in ("0", "false", "no")
    lomo_pct_csv = _leer_float_col("Lomo_3D_Pct", 4.2)
    if abs(lomo_pct_csv - 6.5) < 1e-6:
        lomo_pct_csv = 4.2
    lomo_pct_csv = min(10.0, max(0.0, lomo_pct_csv))
    vel_csv = _leer_float_col("Vel_3D", 1.0)
    ang_y_csv = _leer_float_col("Ang_Y_3D", -20.0)
    ang_x_csv = _leer_float_col("Ang_X_3D", 5.0)
    zoom_csv = _leer_float_col("Zoom_3D", 4.05)
    brillo_csv = _leer_float_col("Brillo_3D", 1.15)
    giro_ini_csv = str(disco.get("Giro_Ini_3D", "1") or "1").strip().lower() not in ("0", "false", "no")

    prev_csv_frente = st.session_state.get(f"_last_csv_frente_{idx}")
    if key_3d_frente not in st.session_state:
        st.session_state[key_3d_frente] = frente_csv or portada_guardada
    elif prev_csv_frente is not None and prev_csv_frente != frente_csv:
        st.session_state[key_3d_frente] = frente_csv or portada_guardada
    st.session_state[f"_last_csv_frente_{idx}"] = frente_csv

    prev_csv_atras = st.session_state.get(f"_last_csv_atras_{idx}")
    if key_3d_atras not in st.session_state:
        if atras_csv == "__NONE__":
            atras_ini = ""
        elif atras_csv:
            atras_ini = atras_csv
        else:
            atras_ini = ""
            d_id_ini = str(disco.get("Discogs_ID", "") or "").strip()
            if d_id_ini:
                fotos_primera = obtener_imagenes_release_discogs(d_id_ini)
                if len(fotos_primera) >= 2:
                    atras_ini = fotos_primera[1]["url"]
        st.session_state[key_3d_atras] = atras_ini
    elif prev_csv_atras is not None and prev_csv_atras != atras_csv:
        st.session_state[key_3d_atras] = "" if (not atras_csv or atras_csv == "__NONE__") else atras_csv
    st.session_state[f"_last_csv_atras_{idx}"] = atras_csv
    if key_3d_lomo_on not in st.session_state:
        st.session_state[key_3d_lomo_on] = lomo_on_csv
    if key_3d_lomo_pct not in st.session_state:
        st.session_state[key_3d_lomo_pct] = lomo_pct_csv
    if key_3d_vel not in st.session_state:
        st.session_state[key_3d_vel] = vel_csv
    if key_3d_ang_y not in st.session_state:
        st.session_state[key_3d_ang_y] = ang_y_csv
    if key_3d_ang_x not in st.session_state:
        st.session_state[key_3d_ang_x] = ang_x_csv
    if key_3d_zoom not in st.session_state:
        st.session_state[key_3d_zoom] = zoom_csv
    if key_3d_brillo not in st.session_state:
        st.session_state[key_3d_brillo] = brillo_csv
    if key_3d_giro_ini not in st.session_state:
        st.session_state[key_3d_giro_ini] = giro_ini_csv

    def _guardar_estado_3d():
        val_frente = st.session_state.get(key_3d_frente, "")
        df_col.loc[idx, "Portada_3D_Frente"] = val_frente
        st.session_state[f"_last_csv_frente_{idx}"] = val_frente
        val_atras = st.session_state.get(key_3d_atras, "")
        val_atras_norm = val_atras if val_atras else "__NONE__"
        df_col.loc[idx, "Portada_3D_Atras"] = val_atras_norm
        st.session_state[f"_last_csv_atras_{idx}"] = val_atras_norm
        df_col.loc[idx, "Lomo_3D_Activo"] = "1" if st.session_state.get(key_3d_lomo_on, True) else "0"
        df_col.loc[idx, "Lomo_3D_Pct"] = str(st.session_state.get(key_3d_lomo_pct, 4.2))
        df_col.loc[idx, "Vel_3D"] = str(st.session_state.get(key_3d_vel, 1.0))
        df_col.loc[idx, "Ang_Y_3D"] = str(st.session_state.get(key_3d_ang_y, -20.0))
        df_col.loc[idx, "Ang_X_3D"] = str(st.session_state.get(key_3d_ang_x, 5.0))
        df_col.loc[idx, "Zoom_3D"] = str(st.session_state.get(key_3d_zoom, 4.05))
        df_col.loc[idx, "Brillo_3D"] = str(st.session_state.get(key_3d_brillo, 1.15))
        df_col.loc[idx, "Giro_Ini_3D"] = "1" if st.session_state.get(key_3d_giro_ini, True) else "0"
        guardar_csv(df_col, ARCHIVO_COLECCION)

    # Puente oculto para recibir "Guardar en la ficha" desde pantalla completa 3D sin recargar toda la página
    key_bridge_in = f"bridge_3d_in_{idx}"
    key_bridge_btn = f"bridge_3d_btn_{idx}"
    key_bridge_clear = f"_clear_bridge_3d_{idx}"
    if st.session_state.pop(key_bridge_clear, False):
        st.session_state[key_bridge_in] = ""

    def _procesar_puente_3d(desde_callback=False):
        raw_val = str(st.session_state.get(key_bridge_in, "") or "").strip()
        if not raw_val:
            return False
        try:
            payload_b = json.loads(raw_val)
            mantener = bool(payload_b.get("mantener_fs", True))
            if _aplicar_payload_3d(payload_b, mantener_fs=mantener):
                if st.session_state.get("reabrir_ficha_idx") == idx:
                    st.session_state.pop("reabrir_ficha_idx", None)
                if desde_callback:
                    st.session_state[key_bridge_in] = ""
                else:
                    st.session_state[key_bridge_clear] = True
                return True
        except Exception as e_b:
            st.session_state["aviso_error"] = f"No se pudieron guardar los ajustes 3D: {e_b}"
        return False

    st.markdown(
        f"""
        <style>
        div[data-testid="stTextInput"]:has(input[aria-label="save_3d_bridge_{idx}"]) {{
            position: fixed !important;
            left: -9999px !important;
            top: 0 !important;
            width: 1px !important;
            height: 1px !important;
            overflow: hidden !important;
            opacity: 0 !important;
            pointer-events: none !important;
        }}
        </style>
        """,
        unsafe_allow_html=True,
    )
    with st.container():
        st.text_input(
            f"save_3d_bridge_{idx}",
            key=key_bridge_in,
            label_visibility="collapsed",
            on_change=_procesar_puente_3d,
            kwargs={"desde_callback": True},
        )
        # Botón de respaldo (el visor ya no lo necesita: el guardado se procesa en on_change del campo de arriba)
        if st.button(f"apply_save_3d_{idx}", key=key_bridge_btn):
            if _procesar_puente_3d(desde_callback=False):
                _refrescar_dialogo(idx)

    components.html(
        f"""
        <script>
        (function() {{
            const doc = window.parent.document;
            function hideBridge() {{
                const inp = doc.querySelector('input[aria-label="save_3d_bridge_{idx}"]');
                if (inp) {{
                    const box = inp.closest('[data-testid="stTextInput"]');
                    if (box) {{
                        box.style.position = "fixed";
                        box.style.left = "-9999px";
                        box.style.top = "0";
                        box.style.width = "1px";
                        box.style.height = "1px";
                        box.style.overflow = "hidden";
                        box.style.opacity = "0";
                        box.style.pointerEvents = "none";
                    }}
                }}
                doc.querySelectorAll('button').forEach((b) => {{
                    if ((b.innerText || b.textContent || "").trim() === "apply_save_3d_{idx}") {{
                        const wrapBtn = b.closest('[data-testid="stButton"]');
                        if (wrapBtn) {{
                            wrapBtn.style.position = "fixed";
                            wrapBtn.style.left = "-9999px";
                            wrapBtn.style.top = "0";
                            wrapBtn.style.width = "1px";
                            wrapBtn.style.height = "1px";
                            wrapBtn.style.overflow = "hidden";
                            wrapBtn.style.opacity = "0";
                            wrapBtn.style.pointerEvents = "none";
                        }}
                    }}
                }});
            }}
            hideBridge();
            setTimeout(hideBridge, 100);
        }})();
        </script>
        """,
        height=0,
    )

    mantener_fs_ahora = (st.session_state.pop("mantener_fs_idx", None) == idx)
    mantener_drawer_ahora = bool(st.session_state.pop("mantener_drawer_idx", True))

    with tab_ficha:
        if st.session_state.get("aviso_error"):
            st.error(st.session_state.pop("aviso_error"))
        if st.session_state.get(key_3d_guardado):
            st.success(st.session_state.pop(key_3d_guardado))

        cargar_todas = st.toggle(
            "🌐 Cargar todas las ediciones de Discogs en pantalla completa",
            key=f"todas_ed_{idx}",
            help="Más lento: consulta Discogs y descarga las imágenes de cada edición. "
                 "Apagado, solo se carga tu edición guardada y la ficha abre mucho más rápido.",
        )
        ediciones_fs = construir_ediciones_galeria_3d(
            disco,
            portada_guardada,
            solo_guardada=not cargar_todas,
            frente_actual=st.session_state.get(key_3d_frente, ""),
            reverso_actual=st.session_state.get(key_3d_atras, ""),
        )
        galeria_fs = []
        if ediciones_fs:
            for im_fs in ediciones_fs[0].get("imagenes", []):
                galeria_fs.append({"etiqueta": im_fs["etiqueta"], "url": im_fs["url"]})

        c_img, c_info = st.columns([1.25, 1.75])
        with c_img:
            render_caja_3d(
                titulo_album=disco.get("Álbum", ""),
                artista=disco.get("Artista", ""),
                formato=disco.get("Formato", ""),
                portada_url=descargar_imagen_data_uri(st.session_state[key_3d_frente]),
                reverso_url=descargar_imagen_data_uri(st.session_state[key_3d_atras]),
                spine_frac=float(st.session_state[key_3d_lomo_pct]) / 100.0,
                usar_lomos_reverso=bool(st.session_state[key_3d_lomo_on]),
                vel_giro=float(st.session_state[key_3d_vel]),
                ang_y_deg=float(st.session_state[key_3d_ang_y]),
                ang_x_deg=float(st.session_state[key_3d_ang_x]),
                cam_dist=float(st.session_state[key_3d_zoom]),
                brillo=float(st.session_state[key_3d_brillo]),
                giro_inicial=bool(st.session_state[key_3d_giro_ini]),
                key_suffix=str(idx),
                disco_idx=idx,
                portada_orig_url=st.session_state[key_3d_frente],
                reverso_orig_url=st.session_state[key_3d_atras],
                galeria_imagenes=galeria_fs,
                ediciones_galeria=ediciones_fs,
                iniciar_fullscreen=mantener_fs_ahora,
                iniciar_drawer=mantener_drawer_ahora,
            )
            if st.button("🎨 Cambiar a carátula digital", key=f"dig_fix_{idx}", use_container_width=True):
                nueva_portada = buscar_portada_digital(disco["Artista"], disco["Álbum"], tamano=1000)
                if nueva_portada:
                    df_col.loc[idx, "Portada"] = nueva_portada
                    df_col.loc[idx, "Portada_3D_Frente"] = nueva_portada
                    st.session_state[key_3d_frente] = nueva_portada
                    st.session_state[f"ed_Portada_{idx}"] = nueva_portada
                    guardar_csv(df_col, ARCHIVO_COLECCION)
                    st.session_state[key_3d_guardado] = "Portada actualizada a carátula digital."
                    _refrescar_dialogo(idx)
                else:
                    st.warning("No se encontró carátula digital automática para este título.")

        with c_info:
            st.markdown(f"## {disco['Álbum']}")
            st.markdown(f"### {disco['Artista']}")

            campos_meta = [
                ("Formato", "Formato"),
                ("Año", "Año"),
                ("País / Edición", "País/Edición"),
                ("Sello", "Sello"),
                ("N° catálogo", "N_Catalogo"),
                ("Código de barras", "Codigo_Barras"),
                ("Estado del disco", "Estado_Disco"),
                ("Estado de la portada", "Estado_Portada"),
                ("Comprado en", "Lugar_Compra"),
                ("Fecha de compra", "Fecha_Compra"),
                ("Mi matriz / SID", "Mi_Matriz"),
                ("Notas", "Notas"),
            ]
            visibles = [(nombre, disco[col]) for nombre, col in campos_meta if disco[col]]
            if visibles:
                import html as _html
                items_html = "".join(
                    f"<div style='background:rgba(255,255,255,0.04);border:1px solid rgba(255,255,255,0.08);"
                    f"border-radius:8px;padding:6px 9px;font-size:0.84rem;line-height:1.3;'>"
                    f"<span style='color:#9ca3af;font-size:0.75rem;display:block;'>{_html.escape(nombre)}</span>"
                    f"<strong style='color:#f3f4f6;word-break:break-word;'>{_html.escape(str(val))}</strong></div>"
                    for nombre, val in visibles
                )
                st.markdown(
                    f"<div style='display:grid;grid-template-columns:repeat(auto-fit,minmax(135px,1fr));"
                    f"gap:7px;margin:8px 0 10px;'>{items_html}</div>",
                    unsafe_allow_html=True,
                )

            precios_txt = []
            if pd.notna(disco["Precio_Pagado_USD"]):
                precios_txt.append(f"**Pagaste:** ${disco['Precio_Pagado_USD']:.2f} USD")
            if pd.notna(disco["Valor_Est_USD"]) and disco["Discogs_ID"]:
                precios_txt.append(f"**Guardado Discogs:** ${disco['Valor_Est_USD']:.2f} USD")
            if precios_txt:
                st.write(" · ".join(precios_txt))

            consulta_yt = quote_plus(f"{disco['Artista']} {disco['Álbum']} full album")
            if disco["Discogs_ID"]:
                b_dc, b_yt = st.columns(2)
                with b_dc:
                    st.link_button(
                        "🌐 Ver edición en Discogs",
                        f"https://www.discogs.com/release/{disco['Discogs_ID']}",
                        use_container_width=True,
                    )
                with b_yt:
                    st.link_button(
                        "▶️ Buscar en YouTube",
                        f"https://www.youtube.com/results?search_query={consulta_yt}",
                        use_container_width=True,
                    )
            else:
                st.link_button(
                    "▶️ Buscar en YouTube",
                    f"https://www.youtube.com/results?search_query={consulta_yt}",
                    use_container_width=True,
                )

        if disco["Discogs_ID"]:
            st.divider()
            mostrar_ficha(disco["Discogs_ID"], basica=False, mi_matriz=disco["Mi_Matriz"])
        else:
            st.caption("Este disco no está enlazado a Discogs. Pega su ID en la pestaña Editar para ver "
                       "canciones, códigos de matriz y precio.")

    with tab_editar:
        if not st.toggle(
            "🎛️ Abrir editor (modelo 3D, datos y búsqueda de carátulas)",
            key=f"abrir_editor_{idx}",
            help="Se carga bajo demanda para que la ficha abra más rápido.",
        ):
            st.caption("El editor se carga bajo demanda para que la ficha abra rápido. Actívalo para editar.")
        else:
            st.markdown("#### 🎛️ Modelo 3D: portada, trasera y lomos")
            with st.container(border=True):
                col_3d_prev, col_3d_ctrl = st.columns([1.3, 1.7])

                with col_3d_prev:
                    render_caja_3d(
                        titulo_album=disco.get("Álbum", ""),
                        artista=disco.get("Artista", ""),
                        formato=disco.get("Formato", ""),
                        portada_url=descargar_imagen_data_uri(st.session_state[key_3d_frente]),
                        reverso_url=descargar_imagen_data_uri(st.session_state[key_3d_atras]),
                        spine_frac=float(st.session_state[key_3d_lomo_pct]) / 100.0,
                        usar_lomos_reverso=bool(st.session_state[key_3d_lomo_on]),
                        vel_giro=float(st.session_state[key_3d_vel]),
                        ang_y_deg=float(st.session_state[key_3d_ang_y]),
                        ang_x_deg=float(st.session_state[key_3d_ang_x]),
                        cam_dist=float(st.session_state[key_3d_zoom]),
                        brillo=float(st.session_state[key_3d_brillo]),
                        giro_inicial=bool(st.session_state[key_3d_giro_ini]),
                        key_suffix=f"ed_{idx}",
                        disco_idx=idx,
                        portada_orig_url=st.session_state[key_3d_frente],
                        reverso_orig_url=st.session_state[key_3d_atras],
                        galeria_imagenes=galeria_fs,
                        ediciones_galeria=ediciones_fs,
                    )

                with col_3d_ctrl:
                    versiones_cd = buscar_versiones_cd_discogs(
                        artista=disco.get("Artista", ""),
                        album=disco.get("Álbum", ""),
                        discogs_id=disco.get("Discogs_ID", ""),
                    )
                    imagenes_ver = []
                    if versiones_cd:
                        idx_ver_sel = st.selectbox(
                            "💿 Versión en CD (Discogs)",
                            range(len(versiones_cd)),
                            format_func=lambda k: versiones_cd[k]["etiqueta"],
                            key=f"ver_cd_3d_{idx}",
                        )
                        imagenes_ver = obtener_imagenes_release_discogs(versiones_cd[idx_ver_sel]["id"])

                    opciones_pool = []
                    urls_pool = set()
                    if portada_guardada and portada_guardada not in urls_pool:
                        urls_pool.add(portada_guardada)
                        opciones_pool.append({"etiqueta": "📌 Portada guardada", "url": portada_guardada})
                    for im in imagenes_ver:
                        if im["url"] not in urls_pool:
                            urls_pool.add(im["url"])
                            opciones_pool.append(im)

                    if opciones_pool:
                        st.markdown(
                            "<style>"
                            ".gal-edit-col img { aspect-ratio: 1 / 1; object-fit: contain; background: #0b101b; border-radius: 6px; }"
                            "</style>",
                            unsafe_allow_html=True,
                        )
                        col_frente, col_trasera = st.columns(2)

                        with col_frente:
                            st.markdown("**🖼️ Portada (frente)**")
                            with st.container(height=320, border=True):
                                for p_i, op in enumerate(opciones_pool):
                                    st.markdown("<div class='gal-edit-col'>", unsafe_allow_html=True)
                                    st.image(op["url"], use_container_width=True)
                                    st.markdown("</div>", unsafe_allow_html=True)
                                    st.caption(op["etiqueta"])
                                    es_f = st.session_state[key_3d_frente] == op["url"]
                                    if st.button(
                                        "✅ Frente" if es_f else "Usar frente",
                                        key=f"set_f_3d_{idx}_{p_i}",
                                        use_container_width=True,
                                    ):
                                        st.session_state[key_3d_frente] = op["url"]
                                        _guardar_estado_3d()
                                        _refrescar_dialogo(idx)
                                    if p_i < len(opciones_pool) - 1:
                                        st.divider()

                        with col_trasera:
                            st.markdown("**🔙 Cara trasera / lomos**")
                            with st.container(height=320, border=True):
                                for p_i, op in enumerate(opciones_pool):
                                    st.markdown("<div class='gal-edit-col'>", unsafe_allow_html=True)
                                    st.image(op["url"], use_container_width=True)
                                    st.markdown("</div>", unsafe_allow_html=True)
                                    st.caption(op["etiqueta"])
                                    es_b = st.session_state[key_3d_atras] == op["url"]
                                    if st.button(
                                        "✅ Trasera" if es_b else "Usar trasera",
                                        key=f"set_b_3d_{idx}_{p_i}",
                                        use_container_width=True,
                                    ):
                                        st.session_state[key_3d_atras] = op["url"]
                                        _guardar_estado_3d()
                                        _refrescar_dialogo(idx)
                                    if p_i < len(opciones_pool) - 1:
                                        st.divider()

                        if st.button("🚫 Quitar imagen trasera", key=f"clr_b_3d_{idx}", use_container_width=True):
                            st.session_state[key_3d_atras] = ""
                            _guardar_estado_3d()
                            _refrescar_dialogo(idx)
                    else:
                        st.info("No se encontraron imágenes adicionales en esta versión.")

                    st.markdown("**📐 Ajuste de lomos laterales**")
                    st.checkbox(
                        "Extraer lomos desde los bordes de la imagen trasera",
                        value=st.session_state[key_3d_lomo_on],
                        key=key_3d_lomo_on,
                        on_change=_guardar_estado_3d,
                    )
                    st.slider(
                        "Ancho de recorte por lomo (%)",
                        min_value=0.0,
                        max_value=10.0,
                        value=min(10.0, max(0.0, float(st.session_state[key_3d_lomo_pct]))),
                        step=0.1,
                        key=key_3d_lomo_pct,
                        disabled=not st.session_state[key_3d_lomo_on],
                        on_change=_guardar_estado_3d,
                    )

                    st.markdown("**🎬 Movimiento, ángulo y cámara**")
                    st.checkbox(
                        "Iniciar con rotación automática activa",
                        value=st.session_state[key_3d_giro_ini],
                        key=key_3d_giro_ini,
                        on_change=_guardar_estado_3d,
                    )
                    c_vel, c_bri = st.columns(2)
                    with c_vel:
                        st.slider(
                            "Velocidad de giro",
                            min_value=0.1,
                            max_value=3.5,
                            value=float(st.session_state[key_3d_vel]),
                            step=0.1,
                            key=key_3d_vel,
                            on_change=_guardar_estado_3d,
                        )
                    with c_bri:
                        st.slider(
                            "Iluminación / brillo",
                            min_value=0.5,
                            max_value=2.0,
                            value=float(st.session_state[key_3d_brillo]),
                            step=0.05,
                            key=key_3d_brillo,
                            on_change=_guardar_estado_3d,
                        )
                    c_ay, c_ax = st.columns(2)
                    with c_ay:
                        st.slider(
                            "Ángulo horizontal inicial (°)",
                            min_value=-180.0,
                            max_value=180.0,
                            value=float(st.session_state[key_3d_ang_y]),
                            step=5.0,
                            key=key_3d_ang_y,
                            on_change=_guardar_estado_3d,
                        )
                    with c_ax:
                        st.slider(
                            "Inclinación vertical (°)",
                            min_value=-45.0,
                            max_value=45.0,
                            value=float(st.session_state[key_3d_ang_x]),
                            step=1.0,
                            key=key_3d_ang_x,
                            on_change=_guardar_estado_3d,
                        )
                    st.slider(
                        "Distancia de cámara (zoom)",
                        min_value=2.5,
                        max_value=7.0,
                        value=float(st.session_state[key_3d_zoom]),
                        step=0.05,
                        key=key_3d_zoom,
                        on_change=_guardar_estado_3d,
                    )
                    if st.button("↺ Restablecer ajustes 3D", key=f"rst_3d_{idx}", use_container_width=True):
                        st.session_state[key_3d_vel] = 1.0
                        st.session_state[key_3d_ang_y] = -20.0
                        st.session_state[key_3d_ang_x] = 5.0
                        st.session_state[key_3d_zoom] = 4.05
                        st.session_state[key_3d_brillo] = 1.15
                        st.session_state[key_3d_giro_ini] = True
                        st.session_state[key_3d_lomo_on] = True
                        st.session_state[key_3d_lomo_pct] = 4.2
                        _guardar_estado_3d()
                        st.rerun()

            st.divider()
            st.markdown("#### 🖼️ Buscar y elegir carátula")
            key_q_portada = f"q_portada_{idx}"
            key_res_portada = f"res_portada_{idx}"
            key_ed_portada = f"ed_Portada_{idx}"

            if key_ed_portada not in st.session_state:
                st.session_state[key_ed_portada] = "" if pd.isna(disco["Portada"]) else str(disco["Portada"])

            def _disparar_busqueda_portada(k_q=key_q_portada, k_res=key_res_portada, d_id=disco.get("Discogs_ID", "")):
                q_val = st.session_state.get(k_q, "")
                st.session_state[k_res] = buscar_opciones_portada_edicion(q_val, d_id)

            c_busq_p, c_btn_p = st.columns([3, 1])
            with c_busq_p:
                st.text_input(
                    "Buscar carátula por artista / álbum (presiona Enter para buscar)",
                    value=f"{disco['Artista']} {disco['Álbum']}".strip(),
                    key=key_q_portada,
                    on_change=_disparar_busqueda_portada,
                )
            with c_btn_p:
                st.write("")
                st.write("")
                if st.button("🔍 Buscar imágenes", key=f"btn_busq_portada_{idx}", use_container_width=True):
                    with st.spinner("Buscando carátulas..."):
                        _disparar_busqueda_portada()

            candidatas = st.session_state.get(key_res_portada)
            if candidatas is not None:
                if not candidatas:
                    st.info("No se encontraron imágenes para esa búsqueda. Prueba ajustando el artista o álbum.")
                else:
                    st.caption(f"{len(candidatas)} carátulas encontradas — haz clic en «Elegir» para aplicarla de inmediato:")
                    cols_p = st.columns(4)
                    for i_img, cand in enumerate(candidatas[:12]):
                        with cols_p[i_img % 4]:
                            st.image(cand["url"], use_container_width=True)
                            st.caption(cand["etiqueta"])
                            es_actual = st.session_state.get(key_ed_portada, "") == cand["url"]
                            txt_btn = "✅ Elegida" if es_actual else "Elegir"
                            if st.button(txt_btn, key=f"sel_cand_{idx}_{i_img}", use_container_width=True):
                                df_col.loc[idx, "Portada"] = cand["url"]
                                df_col.loc[idx, "Portada_3D_Frente"] = cand["url"]
                                guardar_csv(df_col, ARCHIVO_COLECCION)
                                st.session_state[key_ed_portada] = cand["url"]
                                st.session_state[key_3d_frente] = cand["url"]
                                st.session_state[key_3d_guardado] = f"Carátula actualizada ({cand['etiqueta']})."
                                _refrescar_dialogo(idx)

            st.divider()
            with st.form(f"form_editar_{idx}"):
                nuevos = {}
                for col in EDITABLES:
                    actual = "" if pd.isna(disco[col]) else str(disco[col])
                    nombre = col.replace("_", " ")
                    if col in COLS_ESTADO:
                        opciones = ESTADOS if actual in ESTADOS else ESTADOS + [actual]
                        nuevos[col] = st.selectbox(nombre, opciones, index=opciones.index(actual), key=f"ed_{col}_{idx}")
                    elif col == "Portada":
                        nuevos[col] = st.text_input(nombre, key=key_ed_portada)
                    elif col == "Mi_Matriz":
                        nuevos[col] = st.text_area(
                            "Mi matriz / SID / IFPI", actual, key=f"ed_{col}_{idx}", height=80,
                            help="Códigos grabados en el anillo interior de tu disco. Se comparan con la edición de Discogs.")
                    else:
                        nuevos[col] = st.text_input(nombre, actual, key=f"ed_{col}_{idx}")
                if st.form_submit_button("💾 Guardar cambios"):
                    for col, valor in nuevos.items():
                        df_col.loc[idx, col] = a_numero(valor) if col in COLS_NUMERICAS else valor
                    if nuevos.get("Portada"):
                        df_col.loc[idx, "Portada_3D_Frente"] = nuevos["Portada"]
                        st.session_state[key_3d_frente] = nuevos["Portada"]
                    guardar_csv(df_col, ARCHIVO_COLECCION)
                    st.session_state.pop(key_res_portada, None)
                    st.session_state.pop(key_ed_portada, None)
                    st.session_state[key_3d_guardado] = "Cambios guardados."
                    _refrescar_dialogo(idx)
            st.markdown("**Zona de peligro**")
            confirmar = st.checkbox("Confirmar eliminación", key=f"conf_{idx}")
            if st.button("🗑️ Eliminar disco", key=f"del_{idx}", disabled=not confirmar):
                guardar_csv(df_col.drop(idx).reset_index(drop=True), ARCHIVO_COLECCION)
                st.session_state["aviso"] = "Disco eliminado."
                st.rerun()


# --- PÁGINAS ---
def pagina_buscar():
    st.header("Buscar una edición")

    origen = st.session_state.get("wish_origen")
    if origen:
        c_ban, c_cancel = st.columns([4, 1], vertical_alignment="center")
        c_ban.info(f"Buscando la edición que conseguiste de **{origen['artista']} — {origen['album']}**. "
                   "Al guardarla en tu colección se quitará de la wishlist.")
        if c_cancel.button("Cancelar", key="cancel_wish_origen", use_container_width=True):
            st.session_state.pop("wish_origen", None)
            st.rerun()

    with st.form("form_busqueda"):
        consulta = st.text_input(
            "Busca por artista, álbum, código de barras, N° de catálogo, año o país",
            placeholder="Ej: 0724353448806, LP 73 55773285, Bad 1987 Japan CD...",
            key="buscar_consulta",
        )
        enviar = st.form_submit_button("🔍 Buscar en Discogs")

    if enviar or (consulta and consulta != st.session_state.get("_last_q_buscar", "")):
        if enviar or consulta.strip():
            st.session_state["_last_q_buscar"] = consulta
        q = re.sub(r"\s+", " ", consulta).strip()
        if not q:
            st.warning("Escribe algo para buscar en Discogs.")
        else:
            try:
                with st.spinner("Buscando en Discogs..."):
                    resultados = buscar_discogs({"q": q})
                st.session_state.pop("idx_elegido_buscar", None)
                if resultados:
                    st.session_state["res_buscar"] = resultados
                else:
                    st.session_state.pop("res_buscar", None)
                    st.error("No se encontraron ediciones. Prueba con menos palabras o un código más corto.")
            except DiscogsError as e:
                st.error(str(e))

    panel_resultados(st.session_state.get("res_buscar"), "buscar", "Buscado vía Discogs")


def _activar_clic_en_portadas():
    """Permite hacer clic directamente sobre las portadas para abrir su ficha en Mi Estantería Virtual."""
    import streamlit.components.v1 as components

    components.html(
        """
        <script>
        (function() {
            const doc = window.parent.document;

            function getButtons() {
                return Array.from(doc.querySelectorAll('[data-testid="stButton"] button')).filter(btn => {
                    const txt = (btn.innerText || btn.textContent || "").trim();
                    return txt.includes("Ver detalles") || txt.includes("detalles");
                });
            }

            function wireImages() {
                const imgs = Array.from(doc.querySelectorAll('[data-testid="stImage"] img'));
                const btns = getButtons();
                if (!imgs.length || !btns.length) return;

                imgs.forEach((img, i) => {
                    let targetBtn = null;
                    const col = img.closest('[data-testid="stColumn"]');
                    if (col) {
                        const colBtns = Array.from(col.querySelectorAll('[data-testid="stButton"] button'));
                        if (colBtns.length === 1) {
                            targetBtn = colBtns[0];
                        } else if (colBtns.length > 1) {
                            const colImgs = Array.from(col.querySelectorAll('[data-testid="stImage"] img'));
                            const posInCol = colImgs.indexOf(img);
                            if (posInCol >= 0 && posInCol < colBtns.length) {
                                targetBtn = colBtns[posInCol];
                            }
                        }
                    }
                    if (!targetBtn && i < btns.length) {
                        targetBtn = btns[i];
                    }
                    if (!targetBtn) return;

                    if (img.dataset.wiredBtn === targetBtn.id || img.dataset.wiredClick === "1") {
                        img.dataset.targetIdx = String(btns.indexOf(targetBtn));
                        return;
                    }
                    img.dataset.wiredClick = "1";
                    img.style.cursor = "pointer";
                    img.title = "Haz clic para abrir la ficha";

                    img.addEventListener("click", (ev) => {
                        ev.preventDefault();
                        ev.stopPropagation();
                        const currentBtns = getButtons();
                        const idx = parseInt(img.dataset.targetIdx || "-1", 10);
                        const btnToClick = (idx >= 0 && currentBtns[idx]) ? currentBtns[idx] : targetBtn;
                        if (btnToClick) {
                            btnToClick.scrollIntoView({ behavior: "instant", block: "nearest" });
                            btnToClick.click();
                        }
                    }, true);
                });
            }

            wireImages();
            setTimeout(wireImages, 150);
            setTimeout(wireImages, 500);
            const observer = new MutationObserver(() => {
                wireImages();
            });
            observer.observe(doc.body, { childList: true, subtree: true });
        })();
        </script>
        """,
        height=0,
    )


def pagina_coleccion():
    col_tit, col_vista = st.columns([3, 1], vertical_alignment="center")
    with col_tit:
        st.header("Mi Estantería Virtual")
    with col_vista:
        modo_tabla = st.toggle("Vista tabla", value=False, key="toggle_vista_col", help="Edición masiva del CSV")

    if df_col.empty:
        st.info("Aún no tienes discos. Búscalos en la pestaña 🔍 Buscar.")
        return
    if modo_tabla:
        st.warning("⚠️ Estás editando el archivo completo; los filtros no aplican en este modo.")
        editado = st.data_editor(df_col, num_rows="dynamic", use_container_width=True)
        if st.button("💾 Guardar cambios de la tabla"):
            guardar_csv(editado, ARCHIVO_COLECCION)
            st.session_state["aviso"] = "Cambios guardados."
            st.rerun()
        return

    filtrado = aplicar_filtros_y_orden(
        df_col,
        {"Artista": "Artista", "Año": "Año", "Formato": "Formato"},
        "col",
        incluir_canciones=True,
        incluir_valor=True,
    )
    st.session_state["orden_coleccion_visible"] = [int(i) for i in filtrado.index]
    st.caption(f"Mostrando {len(filtrado)} de {len(df_col)} discos · Haz clic en la portada o en «Ver detalles»")
    cols_por_fila = 4
    for inicio in range(0, len(filtrado), cols_por_fila):
        columnas = st.columns(cols_por_fila)
        for offset, (idx, row) in enumerate(filtrado.iloc[inicio:inicio + cols_por_fila].iterrows()):
            with columnas[offset]:
                if row["Portada"]:
                    st.image(row["Portada"], use_container_width=True)
                else:
                    st.info("💿 Sin portada")
                st.markdown(f"**{row['Álbum']}**")
                st.caption(f"{row['Artista']} | {row['Formato']}")
                if st.button("🎵 Ver detalles", key=f"det_{idx}", use_container_width=True):
                    mostrar_detalles(idx)
    _activar_clic_en_portadas()
    if "reabrir_ficha_idx" in st.session_state:
        idx_reabrir = st.session_state.pop("reabrir_ficha_idx")
        if idx_reabrir in df_col.index:
            mostrar_detalles(idx_reabrir)


@st.cache_data(ttl=86400, show_spinner=False)
def buscar_albumes_artista_wishlist(artista_query):
    """Busca álbumes de un artista en Deezer (priorizando carátulas limpias) y completa con iTunes."""
    q = str(artista_query or "").strip()
    if not q:
        return []
    termino = quote_plus(q)
    albumes = []
    claves_vistas = set()

    def _add(artista, titulo, anio, portada):
        t_clean = str(titulo or "").strip()
        a_clean = str(artista or "").strip() or q
        if not t_clean:
            return
        k = (a_clean.lower(), t_clean.lower())
        if k in claves_vistas:
            return
        claves_vistas.add(k)
        albumes.append({
            "artista": a_clean,
            "album": t_clean,
            "anio": str(anio or "").strip()[:4],
            "portada": portada or "",
        })

    # 1. Deezer
    try:
        r = requests.get(f"https://api.deezer.com/search/album?q={termino}&limit=16", timeout=6)
        if r.status_code == 200:
            for item in r.json().get("data") or []:
                art = (item.get("artist") or {}).get("name") or q
                tit = item.get("title") or ""
                fecha = str(item.get("release_date") or "")[:4]
                port = item.get("cover_xl") or item.get("cover_big") or ""
                _add(art, tit, fecha, port)
    except requests.RequestException:
        pass

    # 2. iTunes como respaldo/complemento
    try:
        r = requests.get(f"https://itunes.apple.com/search?term={termino}&entity=album&limit=12", timeout=6)
        if r.status_code == 200:
            for item in r.json().get("results") or []:
                art = item.get("artistName") or q
                tit = item.get("collectionName") or ""
                fecha = str(item.get("releaseDate") or "")[:4]
                url_100 = item.get("artworkUrl100") or ""
                port = url_100.replace("100x100bb", "1000x1000bb") if url_100 else ""
                _add(art, tit, fecha, port)
    except requests.RequestException:
        pass

    return albumes[:20]


def _ir_a_buscar_desde_wish(artista, album, formato):
    """Callback: lleva a Buscar con los datos prellenados para elegir la edición exacta que conseguiste."""
    st.session_state["buscar_consulta"] = " ".join(str(x) for x in (artista, album, formato) if str(x).strip())
    st.session_state["_last_q_buscar"] = ""  # fuerza a que la búsqueda se ejecute sola
    st.session_state["nav_pagina"] = "🔍 Buscar"
    st.session_state["wish_origen"] = {"artista": artista, "album": album}
    st.session_state.pop("res_buscar", None)
    st.session_state.pop("idx_elegido_buscar", None)


def _mover_wish_a_coleccion(idx, row):
    """Mueve directo a la colección un deseo que ya está enlazado a una edición concreta de Discogs."""
    d_id = str(row.get("Discogs_ID", "") or "").strip()
    sin_fila = df_wish.drop(idx).reset_index(drop=True)
    if d_id in set(df_col["Discogs_ID"]):
        guardar_csv(sin_fila, ARCHIVO_WISHLIST)
        st.session_state["aviso"] = "Ya tenías esa edición en tu colección; la quité de la wishlist."
        st.rerun()
    d = {}
    try:
        d = datos_release(obtener_release(d_id))
    except DiscogsError:
        pass
    agregar_fila(df_col, ARCHIVO_COLECCION, {
        "Artista": row.get("Artista", ""), "Álbum": row.get("Álbum", ""),
        "Formato": row.get("Formato_Deseado", "") or d.get("formato", ""),
        "Año": row.get("Año_Lanzamiento", "") or str(d.get("año", "") or ""),
        "País/Edición": d.get("pais", ""), "Portada": row.get("Portada", ""),
        "Valor_Est_USD": a_numero(d.get("precio")), "Discogs_ID": d_id,
        "Sello": d.get("sello", ""), "N_Catalogo": d.get("catalogo", ""), "Codigo_Barras": d.get("barras", ""),
        "Estado_Disco": "", "Estado_Portada": "", "Precio_Pagado_USD": float("nan"),
        "Lugar_Compra": "", "Fecha_Compra": "", "Notas": "", "Mi_Matriz": "",
    })
    guardar_csv(sin_fila, ARCHIVO_WISHLIST)
    st.session_state["aviso"] = f"¡{row.get('Álbum', 'Álbum')} movido a tu Colección!" + (
        "" if d else " (No pude leer los datos de Discogs; complétalos desde Editar.)")
    st.rerun()


def pagina_wishlist():
    st.header("Lista de Deseados")
    st.caption("Revisa o filtra tu lista a la izquierda y añade álbumes en el panel derecho.")

    col_list, col_add = st.columns([2.85, 1.15], gap="large")

    with col_list:
        if df_wish.empty:
            st.info("Tu wishlist está vacía. Añade álbumes desde el panel derecho o desde 🔍 Buscar.")
        else:
            filtrado = aplicar_filtros_y_orden(
                df_wish,
                {"Artista": "Artista", "Año": "Año_Lanzamiento", "Formato": "Formato_Deseado"},
                "wish",
                incluir_canciones=True,
            )
            st.caption(f"Mostrando {len(filtrado)} de {len(df_wish)} álbumes deseados")

            precargar_portadas([
                (r.get("Artista", ""), r.get("Álbum", ""))
                for _, r in filtrado.iterrows()
                if not str(r.get("Portada", "") or "").strip()
            ])
            columnas = st.columns(4)
            for i, (idx, row) in enumerate(filtrado.iterrows()):
                with columnas[i % 4]:
                    portada_guardada = str(row.get("Portada", "") or "").strip()
                    portada_w = portada_guardada or buscar_portada_digital(row.get("Artista", ""), row.get("Álbum", ""))
                    if portada_w:
                        st.image(portada_w, use_container_width=True)
                    else:
                        st.info("💿 Sin portada")
                    st.markdown(f"**{row['Álbum']}**")
                    sub_info = " · ".join([x for x in [row.get("Artista", ""), row.get("Año_Lanzamiento", "")] if str(x).strip()])
                    if sub_info:
                        st.caption(sub_info)
                    if str(row.get("Formato_Deseado", "")).strip():
                        st.caption(f"Formato: {row['Formato_Deseado']}")
                    d_id_w = str(row.get("Discogs_ID", "") or "").strip()
                    ayuda_ya = ("Se mueve directo a tu colección con los datos de esa edición." if d_id_w else
                                "Te lleva a Buscar con los datos prellenados para elegir la edición exacta.")
                    if d_id_w:
                        if st.button("✅ Ya lo tengo", key=f"mov_wish_{idx}", use_container_width=True, help=ayuda_ya):
                            _mover_wish_a_coleccion(idx, row)
                    else:
                        st.button("✅ Ya lo tengo", key=f"mov_wish_{idx}", use_container_width=True, help=ayuda_ya,
                                  on_click=_ir_a_buscar_desde_wish,
                                  args=(row.get("Artista", ""), row.get("Álbum", ""), row.get("Formato_Deseado", "")))
                    if st.button("🗑️ Quitar", key=f"del_wish_{idx}", use_container_width=True):
                        guardar_csv(df_wish.drop(idx).reset_index(drop=True), ARCHIVO_WISHLIST)
                        st.session_state["aviso"] = "Álbum eliminado de la Wishlist."
                        st.rerun()
                    st.divider()

    with col_add:
        with st.container(border=True):
            st.markdown("### ➕ Añadir a la Wishlist")
            tab_artista, tab_manual = st.tabs(["🎤 Por artista", "✍️ Manual"])

            def _buscar_art_wish():
                q_art = str(st.session_state.get("wish_q_artista", "") or "").strip()
                if q_art:
                    st.session_state["wish_res_albumes"] = buscar_albumes_artista_wishlist(q_art)
                else:
                    st.session_state.pop("wish_res_albumes", None)

            with tab_artista:
                st.text_input(
                    "Artista (presiona Enter o busca)",
                    placeholder="Ej: Tyler, The Creator, JPEGMAFIA, Joji...",
                    key="wish_q_artista",
                    on_change=_buscar_art_wish,
                )
                formato_rapido = st.text_input("Formato opcional", placeholder="Ej: LP / CD", key="wish_fmt_rapido")
                if st.button("🔍 Buscar álbumes", key="btn_wish_buscar_art", use_container_width=True):
                    with st.spinner("Buscando álbumes..."):
                        _buscar_art_wish()

                candidatos_art = st.session_state.get("wish_res_albumes") or []
                if candidatos_art:
                    st.caption(f"Resultados ({len(candidatos_art)}):")
                    for k, item in enumerate(candidatos_art):
                        with st.container(border=True):
                            c_p, c_d = st.columns([1, 2.2])
                            with c_p:
                                if item.get("portada"):
                                    st.image(item["portada"], use_container_width=True)
                                else:
                                    st.info("💿")
                            with c_d:
                                st.markdown(f"**{item['album']}**")
                                sub = " · ".join([x for x in [item.get("artista", ""), item.get("anio", "")] if x])
                                if sub:
                                    st.caption(sub)
                                if st.button("➕ Añadir", key=f"add_wish_cand_{k}", use_container_width=True):
                                    agregar_fila(
                                        df_wish,
                                        ARCHIVO_WISHLIST,
                                        {
                                            "Artista": item["artista"],
                                            "Álbum": item["album"],
                                            "Formato_Deseado": formato_rapido.strip(),
                                            "Año_Lanzamiento": item["anio"],
                                            "Portada": item.get("portada", ""),
                                            "Notas": "",
                                            "Discogs_ID": "",
                                        },
                                    )
                                    st.session_state["aviso"] = f"¡{item['album']} añadido a la Wishlist!"
                                    st.rerun()

            with tab_manual:
                with st.form("form_wish_rapido", clear_on_submit=True):
                    w_artista = st.text_input("Artista")
                    w_album = st.text_input("Álbum")
                    w_anio = st.text_input("Año", placeholder="Ej: 2017")
                    w_formato = st.text_input("Formato", placeholder="Ej: CD / LP")
                    if st.form_submit_button("✨ Añadir a Wishlist", use_container_width=True):
                        if w_artista.strip() or w_album.strip():
                            agregar_fila(
                                df_wish,
                                ARCHIVO_WISHLIST,
                                {
                                    "Artista": w_artista.strip(),
                                    "Álbum": w_album.strip() or "Álbum",
                                    "Formato_Deseado": w_formato.strip(),
                                    "Año_Lanzamiento": w_anio.strip(),
                                    "Notas": "",
                                    "Discogs_ID": "",
                                },
                            )
                            st.session_state["aviso"] = f"¡{w_album.strip() or 'Álbum'} añadido a la Wishlist!"
                            st.rerun()
                        else:
                            st.warning("Escribe al menos el artista o el álbum.")


def pagina_estadisticas():
    st.header("Análisis de tu Colección")
    if df_col.empty:
        st.info("Aún no tienes suficientes datos.")
        return
    con_id = df_col[df_col["Discogs_ID"] != ""]
    c1, c2, c3 = st.columns(3)
    c1.metric("Discos", len(df_col))
    c2.metric("Valor en Discogs (USD)", f"${con_id['Valor_Est_USD'].sum():,.2f}")
    c3.metric("Total pagado (USD)", f"${df_col['Precio_Pagado_USD'].sum():,.2f}")
    sin_id = len(df_col) - len(con_id)
    if sin_id:
        st.caption(f"{sin_id} discos no están enlazados a Discogs y no cuentan en el valor. "
                   "Pega su ID de Discogs en la tabla de edición para incluirlos.")

    g1, g2 = st.columns(2)
    with g1:
        st.subheader("Discos por formato")
        st.bar_chart(df_col["Formato"].replace("", "Sin formato").value_counts())
    with g2:
        st.subheader("Discos por año")
        anios = df_col[df_col["Año"] != ""]["Año"]
        if not anios.empty:
            st.line_chart(anios.value_counts().sort_index())

    st.divider()
    if st.button("🔄 Actualizar precios desde Discogs", disabled=con_id.empty):
        barra = st.progress(0.0)
        mensaje = "Precios actualizados."
        for n, (idx, fila) in enumerate(con_id.iterrows(), start=1):
            try:
                precio = datos_release(discogs_get(f"/releases/{fila['Discogs_ID']}"))["precio"]
                df_col.loc[idx, "Valor_Est_USD"] = a_numero(precio)
            except DiscogsError as e:
                mensaje = f"Se detuvo la actualización: {e}"
                break
            barra.progress(n / len(con_id))
            time.sleep(1.1)
        guardar_csv(df_col, ARCHIVO_COLECCION)
        st.session_state["aviso"] = mensaje
        st.rerun()


def pagina_exportar():
    st.header("Exportar tu colección")
    st.write("Descarga una copia de tus datos para respaldo, inventario o para abrirlos en Excel / PDF.")
    c1, c2, c3 = st.columns(3)
    c1.download_button("⬇️ Colección (CSV)", df_col.to_csv(index=False, sep=";").encode("utf-8-sig"),
                       "mi_coleccion.csv", "text/csv", use_container_width=True)
    c2.download_button("⬇️ Wishlist (CSV)", df_wish.to_csv(index=False, sep=";").encode("utf-8-sig"),
                       "mi_wishlist.csv", "text/csv", use_container_width=True)

    pdf_bytes = generar_pdf_coleccion(df_col)
    if pdf_bytes:
        c3.download_button("⬇️ Resumen PDF", pdf_bytes, "mi_coleccion.pdf",
                           "application/pdf", use_container_width=True)
    else:
        c3.info("Para PDF instala: `pip install fpdf2`")

    excel_bytes = generar_excel_coleccion(df_col, df_wish)
    if excel_bytes:
        st.download_button(
            "⬇️ Todo en un Excel estilizado (.xlsx)",
            excel_bytes,
            "mi_coleccion.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True,
        )
    else:
        st.info("Para exportar a Excel instala openpyxl: `pip install openpyxl`")

    render_panel_google_sheets(df_col, df_wish, ARCHIVO_COLECCION, ARCHIVO_WISHLIST, COLS_COLECCION, COLS_WISHLIST)

    with st.expander("🗄️ Respaldos automáticos"):
        archivos = sorted(glob.glob(os.path.join(CARPETA_BACKUPS, "*.csv")), reverse=True)
        if not archivos:
            st.caption("Aún no hay respaldos. Se crean solos antes de sobrescribir tus archivos.")
        else:
            st.caption(f"Se guardan en la carpeta `{CARPETA_BACKUPS}/` antes de cada cambio (máximo {MAX_BACKUPS} por "
                       f"archivo, al menos {MIN_SEGUNDOS_ENTRE_BACKUPS} s entre copias).")
            elegido_bk = st.selectbox("Respaldo", archivos, format_func=os.path.basename)
            with open(elegido_bk, "rb") as f_bk:
                st.download_button("⬇️ Descargar este respaldo", f_bk.read(), os.path.basename(elegido_bk), "text/csv")
            st.caption("Para restaurarlo, cierra la app y reemplaza mi_coleccion.csv o mi_wishlist.csv por la copia.")

    st.write("### Vista previa de la colección")
    st.dataframe(df_col, use_container_width=True, hide_index=True)


@st.cache_data(ttl=21600, show_spinner=False)
def consultar_gemini_cached(consulta_normalizada, modelo_nombre, api_key):
    genai.configure(api_key=api_key)
    prompt = f"""Eres un experto en coleccionismo de formatos físicos musicales (CDs, Vinilos).
El usuario busca información sobre esta rareza o pista: "{consulta_normalizada}".

REGLAS:
1. NO muestres razonamientos internos ni pensamientos en voz alta.
2. Si el usuario menciona un disco o canción sin artista, deduce el artista correcto.
3. Responde ÚNICAMENTE con un objeto JSON válido (sin bloques markdown ```json) con estas claves exactas:
{{
  "explicacion": "Breve explicación de 2 o 3 líneas indicando lanzamiento oficial, país y año.",
  "artist": "Nombre del artista (o vacío si es compilado varios artistas)",
  "release_title": "Título exacto del álbum o single",
  "year": "Año de lanzamiento (4 dígitos o vacío)",
  "country": "País en inglés formato Discogs (ej: US, UK, Japan, Europe, Chile, o vacío)",
  "label": "Sello discográfico principal (o vacío)"
}}"""
    modelo = genai.GenerativeModel(modelo_nombre)
    respuesta = modelo.generate_content(prompt, request_options={"timeout": 25}).text.strip()
    respuesta_limpia = re.sub(r"^```(?:json)?|```$", "", respuesta, flags=re.MULTILINE).strip()
    return json.loads(respuesta_limpia)


def _escalones_busqueda(params):
    """[(parámetros, filtros_quitados)] de más específico a más general. Los filtros que inventa la IA
    (sello, país, año) son los que más suelen dejar la búsqueda en cero, así que se relajan de a uno."""
    actual, quitados = dict(params), []
    escalones = [(dict(actual), [])]
    for campo in ("label", "country", "year", "format"):
        if campo in actual and ("artist" in actual or "release_title" in actual):
            actual.pop(campo)
            quitados = quitados + [campo]
            escalones.append((dict(actual), list(quitados)))
    return escalones


def pagina_detective():
    st.header("🕵️ Detective Musical impulsado por Gemini")
    st.info(
        "💡 **Nota:** La respuesta de Gemini es solo una pista inicial para orientar tu búsqueda y puede "
        "contener errores o imprecisiones. Lo definitivo siempre será la edición confirmada en Discogs."
    )
    consulta = st.text_area(
        "Describe la rareza o pista (ej. ¿En qué CD de Michael Jackson viene la mezcla original "
        "de 'Bad' con los cuernos antes de que la alteraran?)",
        height=100,
    )
    formato_sel = st.radio(
        "Formato a buscar", ["Cualquiera", "CD", "Vinilo", "Cassette"], horizontal=True, key="det_formato",
        help="Se envía como filtro de formato a Discogs. Es más fiable que dejar que la IA lo adivine.",
    )
    formato_api = {"CD": "CD", "Vinilo": "Vinyl", "Cassette": "Cassette"}.get(formato_sel, "")

    if st.button("🔍 Investigar y Buscar en Discogs"):
        if not GEMINI_API_KEY:
            st.warning("⚠️ Falta GEMINI_API_KEY en tus secretos.")
        elif consulta.strip():
            with st.spinner(f"Consultando a {GEMINI_MODELO}..."):
                try:
                    datos_ia = consultar_gemini_cached(consulta.strip(), GEMINI_MODELO, GEMINI_API_KEY)

                    explicacion = datos_ia.get("explicacion", "")
                    params_discogs = {}
                    for campo in ("artist", "release_title", "year", "country", "label"):
                        val = str(datos_ia.get(campo, "")).strip()
                        if val:
                            params_discogs[campo] = val

                    st.session_state["texto_ia"] = f"_Modelo: `{GEMINI_MODELO}`_\n\n{explicacion}"
                    st.session_state["params_ia"] = params_discogs
                    st.session_state.pop("res_ia", None)
                    st.session_state.pop("idx_elegido_ia", None)

                    if formato_api:
                        params_discogs["format"] = formato_api
                    resultados, usados, quitados = [], dict(params_discogs), []
                    for escalon, quitados_esc in _escalones_busqueda(params_discogs):
                        resultados = buscar_discogs(escalon) if escalon else []
                        if resultados:
                            usados, quitados = escalon, quitados_esc
                            break
                    st.session_state["params_ia"] = usados
                    st.session_state["params_ia_quitados"] = quitados

                    if resultados:
                        st.session_state["res_ia"] = resultados
                    else:
                        st.error("La pista de la IA no arrojó resultados en Discogs. Prueba una búsqueda manual.")
                except json.JSONDecodeError:
                    st.error("La IA devolvió un formato inesperado. Intenta reformular la consulta.")
                except DiscogsError as e:
                    st.error(str(e))
                except Exception as e:
                    st.error(f"Error al conectar con la API de Google: {e}")

    if "texto_ia" in st.session_state:
        st.write(st.session_state["texto_ia"])
        if st.session_state.get("params_ia"):
            st.caption(f"Búsqueda estructurada enviada a Discogs: `{st.session_state['params_ia']}`")
            if st.session_state.get("params_ia_quitados"):
                st.caption("Para obtener resultados se relajaron estos filtros de la IA: "
                           + ", ".join(st.session_state["params_ia_quitados"]))
    panel_resultados(st.session_state.get("res_ia"), "ia", "Encontrado gracias a Gemini IA")


# --- MENÚ Y ARRANQUE ---
PAGINAS = {
    "💿 Mi Colección": pagina_coleccion,
    "🔍 Buscar": pagina_buscar,
    "✨ Wishlist": pagina_wishlist,
    "🕵️ Detective IA": pagina_detective,
    "📊 Estadísticas": pagina_estadisticas,
    "📤 Exportar": pagina_exportar,
}

st.markdown(
    """
    <style>
      /* --- Vista móvil y responsiva --- */
      @media (max-width: 768px) {
        [data-testid="stSidebar"] {
          max-width: 245px !important;
          min-width: 220px !important;
        }
        [data-testid="stSidebar"] h2 {
          font-size: 1.1rem !important;
        }
        [data-testid="stSidebar"] [data-testid="stRadio"] label {
          padding: 0.2rem 0.4rem !important;
        }
        [data-testid="stSidebar"] [data-testid="stRadio"] p {
          font-size: 0.84rem !important;
        }
        [data-testid="stSidebar"] [data-testid="stMetricValue"] {
          font-size: 1.05rem !important;
        }
        /* En estantería y resultados: 2 álbumes por fila en teléfono en lugar de 1 gigante */
        [data-testid="stMain"] [data-testid="stHorizontalBlock"]:has([data-testid="stImage"]) {
          display: grid !important;
          grid-template-columns: repeat(2, minmax(0, 1fr)) !important;
          gap: 0.65rem !important;
        }
        [data-testid="stMain"] [data-testid="stHorizontalBlock"]:has([data-testid="stImage"]) > [data-testid="stColumn"] {
          width: 100% !important;
          min-width: 0 !important;
          flex: unset !important;
        }
        /* En la ficha modal: apilar visor 3D arriba y datos abajo a ancho completo, pero dejar los botones de navegación en fila compacta */
        [data-testid="stDialog"] [role="dialog"] {
          width: 96vw !important;
          max-width: 96vw !important;
          padding: 0.85rem 0.75rem !important;
        }
        [data-testid="stDialog"] [data-testid="stHorizontalBlock"]:has([data-testid="stIframe"]) {
          display: flex !important;
          flex-direction: column !important;
          gap: 0.75rem !important;
        }
        [data-testid="stDialog"] [data-testid="stHorizontalBlock"]:has([data-testid="stIframe"]) > [data-testid="stColumn"] {
          width: 100% !important;
          max-width: 100% !important;
          flex: 1 1 100% !important;
        }
        /* Barra de navegación Anterior / Álbum X de Y / Siguiente en una sola línea */
        [data-testid="stDialog"] [data-testid="stHorizontalBlock"]:has(.ficha-nav-counter) {
          display: grid !important;
          grid-template-columns: auto 1fr auto !important;
          gap: 0.4rem !important;
          align-items: center !important;
        }
        [data-testid="stDialog"] [data-testid="stHorizontalBlock"]:has(.ficha-nav-counter) > [data-testid="stColumn"] {
          width: auto !important;
          min-width: 0 !important;
        }
        [data-testid="stDialog"] [data-testid="stHorizontalBlock"]:has(.ficha-nav-counter) button {
          padding: 0.25rem 0.55rem !important;
          font-size: 0.78rem !important;
          min-height: 2rem !important;
          white-space: nowrap !important;
        }
        /* Enlaces Discogs / YouTube lado a lado en móvil */
        [data-testid="stDialog"] [data-testid="stHorizontalBlock"]:has([data-testid="stLinkButton"]) {
          display: grid !important;
          grid-template-columns: 1fr 1fr !important;
          gap: 0.45rem !important;
        }
        [data-testid="stDialog"] [data-testid="stHorizontalBlock"]:has([data-testid="stLinkButton"]) > [data-testid="stColumn"] {
          width: 100% !important;
          min-width: 0 !important;
        }
        [data-testid="stDialog"] h2 {
          font-size: 1.35rem !important;
          margin-bottom: 0.1rem !important;
        }
        [data-testid="stDialog"] h3 {
          font-size: 1.02rem !important;
          margin-top: 0 !important;
        }
        .hide-mobile-hint {
          display: none !important;
        }
      }

      [data-testid="stSidebar"] [data-testid="stSidebarHeader"] {
        padding-top: 0.55rem;
        padding-bottom: 0.25rem;
        min-height: unset;
      }
      [data-testid="stSidebar"] [data-testid="stSidebarCollapseButton"] {
        margin-top: 0;
      }
      [data-testid="stSidebar"] [data-testid="stSidebarUserContent"] {
        padding-top: 0.25rem;
      }
      [data-testid="stSidebar"] hr {
        margin: 0.45rem 0;
      }
      [data-testid="stSidebar"] h2 {
        font-size: 1.35rem;
        margin-bottom: 0.1rem;
      }
      [data-testid="stSidebar"] [data-testid="stRadio"] > div {
        gap: 0.18rem;
      }
      [data-testid="stSidebar"] [data-testid="stRadio"] label {
        padding: 0.28rem 0.55rem;
        border-radius: 0.45rem;
        margin: 0;
      }
      [data-testid="stSidebar"] [data-testid="stRadio"] label:hover {
        background: rgba(255, 255, 255, 0.06);
      }
      [data-testid="stSidebar"] [data-testid="stRadio"] p {
        font-size: 0.93rem;
      }
      [data-testid="stSidebar"] [data-testid="stMetric"] {
        padding: 0.15rem 0;
      }
      [data-testid="stSidebar"] [data-testid="stMetricValue"] {
        font-size: 1.25rem;
      }
    </style>
    """,
    unsafe_allow_html=True,
)

total_col = len(df_col)
total_wish = len(df_wish)

with st.sidebar:
    st.markdown("## 🎵 Gestor Musical")
    st.caption("Colección física · CD & Vinilo")
    st.divider()
    st.caption("SECCIONES")
    pagina = st.radio("Navegación", list(PAGINAS), label_visibility="collapsed", key="nav_pagina")
    st.divider()
    m1, m2 = st.columns(2)
    m1.metric("Colección", total_col)
    m2.metric("Wishlist", total_wish)

if pagina != "🔍 Buscar":
    st.session_state.pop("wish_origen", None)  # «Ya lo tengo» solo vale mientras sigues en Buscar
if "aviso_error" in st.session_state:
    st.error(st.session_state.pop("aviso_error"))
if "aviso" in st.session_state:
    st.success(st.session_state.pop("aviso"))

import streamlit.components.v1 as _comp_ui
_comp_ui.html(
    """
    <script>
    (function() {
        const doc = window.parent.document;
        function disableTouchKeyboardOnSelects() {
            const isTouch = ('ontouchstart' in window.parent) || (navigator.maxTouchPoints > 0);
            if (!isTouch) return;
            doc.querySelectorAll('[data-baseweb="select"] input').forEach(inp => {
                if (!inp.hasAttribute('readonly')) {
                    inp.setAttribute('readonly', 'readonly');
                    inp.setAttribute('inputmode', 'none');
                }
            });
        }
        disableTouchKeyboardOnSelects();
        const obs = new MutationObserver(disableTouchKeyboardOnSelects);
        obs.observe(doc.body, { childList: true, subtree: true });
    })();
    </script>
    """,
    height=0,
)

PAGINAS[pagina]()
