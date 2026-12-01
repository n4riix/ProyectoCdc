import os
import glob
import shutil
import logging
from logging.handlers import RotatingFileHandler
from datetime import datetime

from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, send_file
from werkzeug.utils import secure_filename
import csv
import io
from flask_wtf.csrf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

# --- IMPORTACIONES DE TU NÚCLEO (CORE) ---
from core.db_models import (
    inicializar_base_datos, verificar_usuario, set_estado, get_estado,
    listar_usuarios, crear_usuario, eliminar_usuario, cambiar_clave_usuario,
    cambiar_rol_usuario, eliminar_lote_auditoria, cancelar_lote_auditoria,
    listar_lotes_auditoria
)
from core.inventory import (
    obtener_inventario_tipos_documentales, obtener_modelos_conocidos, extension_permitida,
    borrar_todo_el_conocimiento, borrar_conocimiento_proceso, borrar_conocimiento_clase,
    descartar_subida_clase, borrar_conocimiento_clase_global, descartar_subida_clase_global,
    obtener_todos_los_procesos_disponibles
)

# ==========================================
# 1. CONFIGURACIÓN DE CARPETAS Y LOGS
# ==========================================
base_dir = os.path.dirname(os.path.abspath(__file__))
log_dir = os.path.join(base_dir, '..', 'volumen_compartido', 'logs')
os.makedirs(log_dir, exist_ok=True) # Crea la carpeta si no existe

log_file = os.path.join(log_dir, 'intexus_auditor.log')

# Definimos cómo se verá cada línea (Fecha, Hora, Nivel de Alerta, Mensaje)
formato_log = logging.Formatter('[%(asctime)s] [%(levelname)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S')

# Manejador 1: Escribe en el archivo de texto (Máximo 5MB por archivo, guarda 3 históricos)
file_handler = RotatingFileHandler(log_file, maxBytes=5*1024*1024, backupCount=3, encoding='utf-8')
file_handler.setFormatter(formato_log)

# Manejador 2: Imprime en la consola de Docker (para que sigamos viéndolo en vivo)
console_handler = logging.StreamHandler()
console_handler.setFormatter(formato_log)

# Configuramos el registrador principal
logger = logging.getLogger()
logger.setLevel(logging.INFO)
logger.addHandler(file_handler)
logger.addHandler(console_handler)

# Silenciamos un poco el ruido de Flask para que no ensucie nuestra bitácora
logging.getLogger('werkzeug').setLevel(logging.WARNING)
# --- FIN CONFIGURACIÓN DE LOGS ---

app = Flask(__name__)
csrf = CSRFProtect(app)

# ==========================================
# 2. INICIALIZACIÓN DE FLASK Y SEGURIDAD
# ==========================================

# Configurar Rate Limiter para prevenir ataques de fuerza bruta
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["200 per day", "50 per hour"],
    storage_uri=os.environ.get('CELERY_BROKER_URL', 'redis://localhost:6379/0')
)

# Obtenemos la llave inyectada por Docker (.env)
app.secret_key = os.environ.get('SECRET_KEY')

# Blindaje: Si no hay llave, detenemos el sistema por seguridad
if not app.secret_key:
    raise ValueError("🚨 ¡ALERTA DE SEGURIDAD! Falta la variable SECRET_KEY en el entorno.")

# Evitar que el token CSRF expire mientras la sesión del usuario esté activa
app.config['WTF_CSRF_TIME_LIMIT'] = None

with app.app_context():
    inicializar_base_datos()

# ==========================================
# 3. MIDDLEWARE DE SEGURIDAD (Rutas Protegidas)
# ==========================================
def login_requerido(f):
    def wrap(*args, **kwargs):
        if 'usuario' not in session:
            flash("Por favor, inicia sesión primero.", "danger")
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    wrap.__name__ = f.__name__
    return wrap

# ==========================================
# 4. RUTAS PRINCIPALES Y DE AUDITORÍA
# ==========================================
@app.route('/', methods=['GET', 'POST'])
@limiter.limit("5 per minute")
def login():
    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']
        
        rol = verificar_usuario(username, password)
        if rol:
            session['usuario'] = username
            session['rol'] = rol
            return redirect(url_for('dashboard'))
        else:
            flash("Usuario o contraseña incorrectos.", "danger")
            
    return render_template('login.html')

@app.route('/dashboard')
@login_requerido
def dashboard():
    modelos_conocidos = obtener_modelos_conocidos()
    return render_template('dashboard.html', usuario=session['usuario'], rol=session['rol'], modelos_conocidos=modelos_conocidos)

@app.route('/conocimiento')
@login_requerido
def conocimiento():
    modelos_conocidos = obtener_modelos_conocidos()
    todos_los_procesos = obtener_todos_los_procesos_disponibles()
    return render_template(
        'conocimiento.html',
        usuario=session['usuario'],
        rol=session['rol'],
        modelos_conocidos=modelos_conocidos,
        todos_los_procesos=todos_los_procesos
    )

@app.route('/conocimiento/agregar_proceso', methods=['POST'])
@login_requerido
def agregar_proceso_clase():
    if session.get('rol') not in ['admin', 'superadmin']:
        flash("Acceso denegado.", "danger")
        return redirect(url_for('conocimiento'))
    clase = request.form.get('clase', '').strip()
    procesos_raw = request.form.get('procesos_nuevos', '').strip()
    if not clase or not procesos_raw:
        flash("⚠️ Debes indicar la clase y al menos un proceso.", "warning")
        return redirect(url_for('conocimiento'))
    import re
    from core.inventory import guardar_mapa_procesos_clase, obtener_procesos_de_clase
    tokens = re.split(r'[,;\s]+', procesos_raw)
    nuevos = []
    for t in tokens:
        c = t.strip().upper()
        # Permitir únicamente códigos alfanuméricos bancarios estándar (ej: CCD, CNE, PPC, BT-01)
        if c and re.match(r'^[A-Z0-9_-]{2,12}$', c):
            nuevos.append(c)

    if not nuevos:
        flash("⚠️ Ninguno de los procesos ingresados tiene un formato válido (use códigos alfanuméricos de 2 a 12 caracteres, ej: CCD, CAH).", "warning")
        return redirect(url_for('conocimiento'))

    # Fusionar con los procesos ya existentes
    actuales = obtener_procesos_de_clase(clase)
    combinados = list(dict.fromkeys(actuales + nuevos))  # elimina duplicados y preserva orden
    guardar_mapa_procesos_clase(clase, combinados)
    flash(f"✅ Proceso(s) [{', '.join(nuevos)}] asignado(s) exitosamente a '{clase}'.", "success")
    return redirect(url_for('conocimiento'))

@app.route('/conocimiento/eliminar_proceso', methods=['POST'])
@login_requerido
def eliminar_proceso_clase():
    if session.get('rol') not in ['admin', 'superadmin']:
        flash("Acceso denegado.", "danger")
        return redirect(url_for('conocimiento'))
    clase = request.form.get('clase', '').strip()
    proceso = request.form.get('proceso', '').strip().upper()
    if not clase or not proceso:
        return redirect(url_for('conocimiento'))
    
    from core.inventory import guardar_mapa_procesos_clase, obtener_procesos_de_clase
    actuales = obtener_procesos_de_clase(clase)
    nuevos = [p for p in actuales if p != proceso]
    guardar_mapa_procesos_clase(clase, nuevos, sobrescribir=True)
    flash(f"🗑️ Proceso '{proceso}' desvinculado de '{clase}'.", "info")
    return redirect(url_for('conocimiento'))

from core.auditor import procesar_lote_kofax_task
from core.db_models import obtener_estado_lote, obtener_resultados_lote, listar_lotes_auditoria, obtener_ultimo_archivo_auditado
import uuid

@app.route('/api/estado_auditoria/<task_id>', methods=['GET'])
@limiter.exempt
@login_requerido
def api_estado_auditoria(task_id):
    estado = obtener_estado_lote(task_id)
    if not estado:
        return jsonify({"archivo": "Iniciando...", "procesados": 0, "meta": 0, "estado": "procesando"})
    
    procesados_actual = estado['documentos_procesados'] or 0
    if estado['estado'] == 'completado':
        archivo_actual = "Completado"
    else:
        ultimo = obtener_ultimo_archivo_auditado(task_id)
        archivo_actual = ultimo if ultimo else ("Procesando..." if procesados_actual > 0 else "Iniciando...")
    
    return jsonify({
        "archivo": archivo_actual,
        "procesados": procesados_actual,
        "meta": estado['total_documentos'],
        "estado": estado['estado']
    })

@app.route('/api/auditar_lote', methods=['POST'])
@login_requerido
def api_auditar_lote():
    # Salvaguarda: Evitar múltiples auditorías simultáneas
    # Primero forzar actualización del estado (el watchdog de listar_lotes_auditoria limpiará huérfanos)
    lotes = listar_lotes_auditoria()
    for lote in lotes:
        if lote['estado'] == 'procesando':
            return jsonify({"error": "Ya hay una auditoría en curso. Por favor espera a que termine o cancélala desde el panel de Super Admin."}), 400

    task_id = str(uuid.uuid4())
    data = request.get_json(silent=True) or {}
    clases_filtro = data.get('clases', None)
    if clases_filtro and not isinstance(clases_filtro, list):
        clases_filtro = None

    procesar_lote_kofax_task.apply_async(args=[task_id, clases_filtro], task_id=task_id)
    return jsonify({"status": "Lote enviado a procesamiento en segundo plano", "task_id": task_id})

@app.route('/api/auditoria_resultados/<task_id>', methods=['GET'])
@login_requerido
def api_auditoria_resultados(task_id):
    resultados = obtener_resultados_lote(task_id)
    estado = obtener_estado_lote(task_id)
    return jsonify({"resultados": resultados, "lote": estado})

@app.route('/api/historial_lotes', methods=['GET'])
@login_requerido
def api_historial_lotes():
    lotes = listar_lotes_auditoria()
    return jsonify(lotes)

@app.route('/api/descargar_reporte/<task_id>', methods=['GET'])
@login_requerido
def api_descargar_reporte(task_id):
    """Genera y descarga el reporte Excel (.xlsx) con el diseño original institucional."""
    import openpyxl
    from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    resultados = obtener_resultados_lote(task_id)
    estado = obtener_estado_lote(task_id)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Reporte_Auditoria"

    # Encabezados exactos del formato original
    headers = ["Archivo TIF", "Proceso", "Clasificación Humana", "Clasificación IA", "Veredicto Final"]
    ws.append(headers)

    # Palette de estilos
    header_fill = PatternFill(start_color="C5E0B4", end_color="C5E0B4", fill_type="solid")  # Verde Lima institucional
    header_font = Font(name="Calibri", size=11, bold=True, color="000000")
    header_alignment = Alignment(horizontal="left", vertical="center")

    thin_border = Border(
        left=Side(style='thin', color='D9D9D9'),
        right=Side(style='thin', color='D9D9D9'),
        top=Side(style='thin', color='D9D9D9'),
        bottom=Side(style='thin', color='D9D9D9')
    )

    # Estilar fila de encabezado
    ws.row_dimensions[1].height = 26
    for col_num in range(1, 6):
        cell = ws.cell(row=1, column=col_num)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = header_alignment
        cell.border = thin_border

    row_alt_fill = PatternFill(start_color="F2F5F8", end_color="F2F5F8", fill_type="solid")
    row_white_fill = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
    font_data = Font(name="Calibri", size=11)

    for i, r in enumerate(resultados, start=2):
        est = r.get('estado', 'danger')
        pred = r.get('prediccion', '')
        
        if est == 'success':
            veredicto = "MATCH PERFECTO  ✅ MATCH PERFECTO"
        elif est == 'warning':
            veredicto = "ALERTA - NO ENTRENADO  ⚠️ NO ENTRENADO"
        else:
            veredicto = f"ALERTA - IA DETECTÓ: {pred}  🚨 ALERTA - IA DETECTÓ: {pred}"

        archivo = r.get('archivo', '')
        proceso = r.get('subproceso', '')
        humano = r.get('esperado', '')
        ia = pred

        ws.append([archivo, proceso, humano, ia, veredicto])
        ws.row_dimensions[i].height = 22
        
        fill_actual = row_alt_fill if i % 2 == 0 else row_white_fill
        for col_num in range(1, 6):
            cell = ws.cell(row=i, column=col_num)
            cell.fill = fill_actual
            cell.font = font_data
            cell.border = thin_border
            cell.alignment = Alignment(vertical="center", horizontal="center" if col_num == 2 else "left")

    # Ajustar ancho de columnas automáticamente
    for col in ws.columns:
        max_len = max(len(str(cell.value or '')) for cell in col)
        col_letter = get_column_letter(col[0].column)
        ws.column_dimensions[col_letter].width = max(max_len + 5, 16)


    # =========================================================
    # HOJA 2: Resumen de omitidos y procesados
    # =========================================================
    ws2 = wb.create_sheet(title="Resumen_Omitidos")

    # Clasificar resultados
    docs_ok = []
    docs_discrepancia = []
    docs_duda = []
    docs_omitidos = []

    motivos_omision = {
        "DOCUMENTO NO ENTRENADO",
        "ARCHIVO FÍSICO NO ENCONTRADO",
        "DOCUMENTO EN BLANCO / ILEGIBLE",
        "MODELO_NO_ENTRENADO",
    }

    for r in resultados:
        pred = str(r.get("prediccion") or "").strip()
        estado_r = str(r.get("estado") or "").strip().lower()
        if pred in motivos_omision:
            docs_omitidos.append(r)
        elif pred.startswith("DUDA IA"):
            docs_duda.append(r)
        elif estado_r == "danger":
            docs_discrepancia.append(r)
        else:
            docs_ok.append(r)

    total = len(resultados)
    analizados = len(docs_ok) + len(docs_discrepancia) + len(docs_duda)
    omitidos = len(docs_omitidos)

    # --- Estilos para Hoja 2
    fill_titulo = PatternFill("solid", fgColor="1F4E79")
    fill_ok = PatternFill("solid", fgColor="C6EFCE")
    fill_warn = PatternFill("solid", fgColor="FFEB9C")
    fill_disc = PatternFill("solid", fgColor="FFC7CE")
    fill_omit = PatternFill("solid", fgColor="D9D9D9")
    font_blanco = Font(bold=True, color="FFFFFF", size=11)
    font_bold = Font(bold=True)
    alin_centro = Alignment(horizontal="center", vertical="center")
    thin = Side(style="thin")
    borde = Border(left=thin, right=thin, top=thin, bottom=thin)

    # --- Bloque de resumen (tabla de métricas)
    ws2.append([])
    ws2.append(["", "RESUMEN DE AUDITORÍA"])
    ws2.append([])
    metricas = [
        ("Total documentos en lote",        total,      ""),
        ("Documentos analizados",           analizados, ""),
        ("  ✔ Conformes (match exacto)",    len(docs_ok), ""),
        ("  ⚠ Con discrepancia",           len(docs_discrepancia), ""),
        ("  ～ Duda IA (baja confianza)",    len(docs_duda), ""),
        ("Documentos omitidos",             omitidos,   ""),
    ]
    for etiqueta, valor, _ in metricas:
        ws2.append(["", etiqueta, valor])

    ws2.append([])
    ws2.append([])

    # --- Tabla detalle de omitidos
    ws2.append(["", "DETALLE DE DOCUMENTOS OMITIDOS"])
    ws2.append([])

    if docs_omitidos:
        encab = ["N°", "Archivo TIF", "Proceso", "Clasificación Humana", "Motivo Omisión"]
        ws2.append(encab)
        for idx, r in enumerate(docs_omitidos, 1):
            ws2.append([
                idx,
                r.get("archivo", ""),
                f"{r.get('matriz', '')} - {r.get('subproceso', '')}",
                r.get("esperado", ""),
                r.get("prediccion", ""),
            ])
    else:
        ws2.append(["", "✔ No hubo documentos omitidos en este lote."])

    # --- Tabla detalle de documentos con duda IA
    ws2.append([])
    ws2.append([])
    ws2.append(["", "DETALLE DE DOCUMENTOS CON DUDA IA"])
    ws2.append([])

    if docs_duda:
        encab2 = ["N°", "Archivo TIF", "Proceso", "Clasificación Humana", "Predicción IA (con confianza)"]
        ws2.append(encab2)
        for idx, r in enumerate(docs_duda, 1):
            ws2.append([
                idx,
                r.get("archivo", ""),
                f"{r.get('matriz', '')} - {r.get('subproceso', '')}",
                r.get("esperado", ""),
                r.get("prediccion", ""),
            ])
    else:
        ws2.append(["", "✔ No hubo documentos con duda de clasificación."])

    # --- Aplicar estilos a la hoja 2
    # Títulos de sección
    for fila_titulo in [2, 11, 14 + len(docs_omitidos) + (2 if docs_omitidos else 1) + 3]:
        cell = ws2.cell(row=fila_titulo, column=2)
        cell.fill = fill_titulo
        cell.font = font_blanco
        cell.alignment = alin_centro

    # Filas de métricas con relleno por tipo
    fills_metricas = [fill_ok, fill_ok, fill_ok, fill_disc, fill_warn, fill_omit]
    for i, fill in enumerate(fills_metricas):
        fila_m = 4 + i
        for col in [2, 3]:
            c = ws2.cell(row=fila_m, column=col)
            c.fill = fill
            c.border = borde
            if col == 3:
                c.alignment = alin_centro
                c.font = font_bold

    # Ajustar anchos columna 2 y 3
    ws2.column_dimensions["B"].width = 42
    ws2.column_dimensions["C"].width = 12
    ws2.column_dimensions["D"].width = 20
    ws2.column_dimensions["E"].width = 30
    ws2.column_dimensions["F"].width = 40

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    # Postgres devuelve datetime.datetime, SQLite devuelve string — manejamos ambos casos
    fecha_inicio_raw = estado.get('fecha_inicio') if estado else None
    if fecha_inicio_raw is None:
        fecha = 'sin_fecha'
    elif hasattr(fecha_inicio_raw, 'strftime'):
        fecha = fecha_inicio_raw.strftime('%Y-%m-%d')
    else:
        fecha = str(fecha_inicio_raw)[:10]
    nombre_archivo = f'Reporte_Auditoria_{fecha}_{task_id[:8]}.xlsx'

    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=nombre_archivo
    )

def _obtener_lote_dir_activo():
    """Detecta la ruta del lote activo actualmente (configurable desde panel superadmin)."""
    ruta_configurada = get_estado('ruta_lote_auditor')
    base_lotes = ruta_configurada if (ruta_configurada and os.path.isdir(ruta_configurada)) else '/mnt/lote_nuevo'
    
    if os.path.isdir(base_lotes):
        # 1. Si la raíz contiene directamente un archivo de índice
        indices_raiz = [f for f in glob.glob(os.path.join(base_lotes, '*.[tT][xX][tT]')) if os.path.basename(f).lower().startswith('indice_')]
        if indices_raiz:
            return base_lotes

        # 2. Si contiene subcarpetas con lotes
        subdirs = [
            os.path.join(base_lotes, d) for d in os.listdir(base_lotes)
            if os.path.isdir(os.path.join(base_lotes, d))
        ]
        subdirs.sort(key=lambda d: os.path.getmtime(d), reverse=True)
        for d in subdirs:
            if any(f.lower().startswith('indice_') for f in os.listdir(d)):
                return d
        if subdirs:
            return subdirs[0]
        return base_lotes

    return '/volumen_compartido/lote_kofax'

@app.route('/api/imagen_info/<path:nombre_archivo>', methods=['GET'])
@limiter.exempt
@login_requerido
def api_imagen_info(nombre_archivo):
    """Devuelve metadatos de la imagen, como la cantidad de páginas."""
    lote_dir = _obtener_lote_dir_activo()
    ruta = os.path.join(lote_dir, nombre_archivo)
    
    real_lote_dir = os.path.realpath(lote_dir)
    real_ruta = os.path.realpath(ruta)
    if not real_ruta.startswith(real_lote_dir):
        return jsonify({"error": "Acceso denegado. Ruta inválida."}), 403

    if not os.path.exists(real_ruta):
        return jsonify({"error": "Archivo no encontrado"}), 404
        
    try:
        from PIL import Image
        with Image.open(real_ruta) as img:
            total_paginas = getattr(img, 'n_frames', 1)
        return jsonify({"total_paginas": max(1, total_paginas)})
    except Exception as e:
        logging.error(f"Error obteniendo info de imagen {ruta}: {e}")
        return jsonify({"total_paginas": 1, "error": str(e)}), 200

@app.route('/api/imagen/<path:nombre_archivo>', methods=['GET'])
@limiter.exempt
@login_requerido
def api_previsualizar_imagen(nombre_archivo):
    """Sirve una imagen del lote para previsualización en el navegador (convirtiendo TIF a JPEG si es necesario, soportando páginas)."""
    lote_dir = _obtener_lote_dir_activo()
    ruta = os.path.join(lote_dir, nombre_archivo)
    
    # Prevenir Path Traversal
    real_lote_dir = os.path.realpath(lote_dir)
    real_ruta = os.path.realpath(ruta)
    if not real_ruta.startswith(real_lote_dir):
        return jsonify({"error": "Acceso denegado. Ruta inválida."}), 403

    if not os.path.exists(real_ruta):
        return jsonify({"error": "Archivo no encontrado"}), 404
        
    try:
        # Página solicitada (1-indexed)
        pag = request.args.get('pag', 1, type=int)
        pag = max(1, pag)
        
        from PIL import Image
        img = Image.open(real_ruta)
        
        # Si tiene múltiples páginas, posicionarse en la indicada
        total_paginas = getattr(img, 'n_frames', 1)
        if total_paginas > 1:
            frame_idx = min(pag - 1, total_paginas - 1)
            img.seek(frame_idx)
            
        # Convert to RGB (to handle CMYK, palettes, or TIFF specifics)
        if img.mode != 'RGB':
            img = img.convert('RGB')
            
        img_io = io.BytesIO()
        img.save(img_io, 'JPEG', quality=85)
        img_io.seek(0)
        return send_file(img_io, mimetype='image/jpeg')
    except Exception as e:
        logging.error(f"Error convirtiendo imagen {ruta}: {e}")
        return jsonify({"error": "No se pudo procesar la imagen"}), 500

@app.route('/api/discrepancias/<task_id>', methods=['GET'])
@login_requerido
def api_discrepancias(task_id):
    """Devuelve solo las filas con discrepancias para revisión manual."""
    resultados = obtener_resultados_lote(task_id)
    discrepancias = [r for r in resultados if r['estado'] == 'danger']
    return jsonify({"discrepancias": discrepancias})

@app.route('/api/dudas/<task_id>', methods=['GET'])
@login_requerido
def api_dudas(task_id):
    """Devuelve solo las filas con dudas de la IA (baja confianza < 60%) para validación manual."""
    resultados = obtener_resultados_lote(task_id)
    # Una duda está marcada como estado 'warning' y con prefijo 'DUDA IA'
    dudas = [
        r for r in resultados 
        if r.get('estado') == 'warning' and str(r.get('prediccion', '')).startswith('DUDA IA')
    ]
    return jsonify({"dudas": dudas})

import threading
_CORRECCION_LOCKS = {}
_CORRECCION_LOCKS_MUTEX = threading.Lock()

def _get_task_lock(task_id):
    with _CORRECCION_LOCKS_MUTEX:
        if task_id not in _CORRECCION_LOCKS:
            _CORRECCION_LOCKS[task_id] = threading.Lock()
        return _CORRECCION_LOCKS[task_id]

def _clase_carpeta_segura(nombre_clase):
    # Mantiene espacios y tildes tal como dataset_global/dataset_pendientes, evitando traversal
    limpio = str(nombre_clase).replace("/", " ").replace("..", "").strip()
    return limpio

def _copiar_imagen_pendientes(lote_dir, partes, nuevo_valor):
    import shutil, time
    archivo_imagen = partes[15].strip()
    if not (archivo_imagen.lower().endswith('.tif') or archivo_imagen.lower().endswith('.pdf') or archivo_imagen.lower().endswith('.jpg')):
        archivo_imagen += '.TIF'
    ruta_origen = os.path.join(lote_dir, archivo_imagen)
    if not os.path.exists(ruta_origen):
        return False
    clase_dir = _clase_carpeta_segura(nuevo_valor)
    ruta_destino_dir = os.path.join('/volumen_compartido/dataset_pendientes', clase_dir)
    os.makedirs(ruta_destino_dir, exist_ok=True)
    # Evitar duplicar el mismo archivo si ya existe para esa clase
    ya_existe = any(f.endswith(f"_{archivo_imagen}") or f == archivo_imagen for f in os.listdir(ruta_destino_dir))
    if not ya_existe:
        ruta_destino = os.path.join(ruta_destino_dir, f"{int(time.time())}_{archivo_imagen}")
        shutil.copy2(ruta_origen, ruta_destino)
        return True
    return False

def _verificar_umbral_pendientes():
    dataset_pend = '/volumen_compartido/dataset_pendientes'
    if not os.path.isdir(dataset_pend):
        return
    UMBRAL = 5
    clases_listas = []
    for clase in os.listdir(dataset_pend):
        ruta_c = os.path.join(dataset_pend, clase)
        if os.path.isdir(ruta_c):
            archivos = [f for f in os.listdir(ruta_c) if not f.endswith('.txt')]
            if len(archivos) >= UMBRAL:
                clases_listas.append(clase)
    if clases_listas:
        set_estado('progreso_entrenamiento', '0')
        set_estado('entrenamiento', 'PROCESANDO')
        logging.info(f"🚀 ¡Umbral alcanzado en dataset_pendientes! Clases listas: {clases_listas}")

@app.route('/api/aplicar_correccion_unitaria/<task_id>', methods=['POST'])
@login_requerido
def api_aplicar_correccion_unitaria(task_id):
    """Guarda en caliente una corrección individual: actualiza modificado_<indice> sin tocar el original y copia la imagen a dataset_pendientes."""
    import glob, shutil
    data = request.get_json() or {}
    if 'linea_indice' not in data or 'nuevo_valor' not in data:
        return jsonify({"error": "Faltan parámetros linea_indice o nuevo_valor."}), 400

    num_linea = int(data['linea_indice'])
    nuevo_valor = str(data['nuevo_valor']).strip()

    lote_dir = _obtener_lote_dir_activo()
    archivos_indice = [
        f for f in glob.glob(os.path.join(lote_dir, '*.[tT][xX][tT]'))
        if os.path.basename(f).lower().startswith('indice_')
    ]
    if not archivos_indice:
        return jsonify({"error": "No se encontró el archivo índice en el lote activo."}), 404

    indice_origen = archivos_indice[0]
    indice_nombre_base = os.path.basename(indice_origen)
    auditoria_dir = os.path.join('/volumen_compartido/auditoria_indices', str(task_id))
    os.makedirs(auditoria_dir, exist_ok=True)
    indice_original_copia = os.path.join(auditoria_dir, f"original_{indice_nombre_base}")
    indice_modificado_path = os.path.join(auditoria_dir, f"modificado_{indice_nombre_base}")

    lock = _get_task_lock(str(task_id))
    with lock:
        if not os.path.exists(indice_original_copia):
            shutil.copy2(indice_origen, indice_original_copia)
        if not os.path.exists(indice_modificado_path):
            shutil.copy2(indice_origen, indice_modificado_path)

        with open(indice_modificado_path, 'r', encoding='utf-8', errors='ignore') as f:
            lineas = f.readlines()

        if not (1 <= num_linea <= len(lineas)):
            return jsonify({"error": f"Línea {num_linea} fuera de rango."}), 400

        linea_actual = lineas[num_linea - 1]
        reader = csv.reader(io.StringIO(linea_actual))
        actualizado = False
        copiado = False
        for partes in reader:
            if len(partes) >= 16:
                copiado = _copiar_imagen_pendientes(lote_dir, partes, nuevo_valor)
                partes[14] = nuevo_valor
                out_line = io.StringIO()
                csv.writer(out_line).writerow(partes)
                lineas[num_linea - 1] = out_line.getvalue()
                actualizado = True

        if actualizado:
            with open(indice_modificado_path, 'w', encoding='utf-8', newline='') as f:
                f.writelines(lineas)
            if copiado:
                try:
                    _verificar_umbral_pendientes()
                except Exception as e:
                    logging.error(f"Error comprobando umbral: {e}")

    logging.info(f"[AUDITOR-HOT] {session.get('usuario')} guardó línea {num_linea} -> {nuevo_valor} (copiado={copiado})")
    return jsonify({"ok": True, "linea_indice": num_linea, "nuevo_valor": nuevo_valor, "copiado": copiado})

@app.route('/api/aplicar_correcciones/<task_id>', methods=['POST'])
@login_requerido
def api_aplicar_correcciones(task_id):
    """Aplica solo las correcciones aprobadas por el usuario al archivo Indice_*.txt."""
    import glob
    data = request.get_json()
    correcciones_aprobadas = data.get('correcciones', [])  # Lista de {linea_indice, nuevo_valor}
    
    if not correcciones_aprobadas:
        return jsonify({"error": "No se recibieron correcciones para aplicar."}), 400
    
    lote_dir = _obtener_lote_dir_activo()
    archivos_indice = [
        f for f in glob.glob(os.path.join(lote_dir, '*.[tT][xX][tT]'))
        if os.path.basename(f).lower().startswith('indice_')
    ]
    if not archivos_indice:
        return jsonify({"error": "No se encontró ningún archivo de índice ('Indice_*.txt' o 'indice_*.txt')."}), 404
    
    indice_path = archivos_indice[0]
    
    # Crear backup del índice original antes de aplicar las correcciones finales
    import shutil
    import time
    from datetime import datetime
    from werkzeug.utils import secure_filename
    
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    indice_nombre_base = os.path.basename(indice_path)
    auditoria_dir = os.path.join('/volumen_compartido/auditoria_indices', f"{timestamp}_{task_id[:8]}")
    os.makedirs(auditoria_dir, exist_ok=True)
    indice_backup_path = os.path.join(auditoria_dir, f"original_{indice_nombre_base}")
    indice_modificado_path = os.path.join(auditoria_dir, f"modificado_{indice_nombre_base}")
    shutil.copy2(indice_path, indice_backup_path)
    logging.info(f"Respaldo del índice original guardado en: {indice_backup_path}")
    
    # Leer todas las líneas del archivo original
    with open(indice_path, 'r', encoding='utf-8', errors='ignore') as f:
        lineas = f.readlines()
    
    import shutil
    import time
    from werkzeug.utils import secure_filename
    
    # Crear un diccionario de correcciones aprobadas {linea: nuevo_valor}
    mapa_correcciones = {int(c['linea_indice']): c['nuevo_valor'] for c in correcciones_aprobadas}
    
    # Aplicar los cambios
    cambios_aplicados = 0
    imagenes_copiadas = 0
    dataset_base = '/volumen_compartido/dataset_entrenamiento'
    
    for num_linea, nuevo_valor in mapa_correcciones.items():
        if 1 <= num_linea <= len(lineas):
            linea_original = lineas[num_linea - 1]
            # Parseamos la línea como CSV para modificar solo el campo 14 (Tipo Documental)
            reader = csv.reader(io.StringIO(linea_original))
            for partes in reader:
                if len(partes) >= 16:
                    # Copiar la imagen al dataset de entrenamiento para aprendizaje continuo
                    archivo_imagen = partes[15].strip()
                    matriz = partes[13].strip().upper()[:2]
                    subproceso = partes[8].strip().upper()
                    nuevo_valor_seguro = secure_filename(nuevo_valor).replace("_", " ")
                    
                    if not (archivo_imagen.lower().endswith('.tif') or archivo_imagen.lower().endswith('.pdf') or archivo_imagen.lower().endswith('.jpg')):
                        archivo_imagen += '.TIF'
                        
                    ruta_origen = os.path.join(lote_dir, archivo_imagen)
                        
                    if os.path.exists(ruta_origen):
                        ruta_destino_dir = os.path.join(dataset_base, matriz, subproceso, nuevo_valor_seguro)
                        os.makedirs(ruta_destino_dir, exist_ok=True)
                        ruta_destino = os.path.join(ruta_destino_dir, f"{int(time.time())}_{archivo_imagen}")
                        try:
                            if not os.path.exists(ruta_destino):
                                shutil.copy2(ruta_origen, ruta_destino)
                                imagenes_copiadas += 1
                        except Exception as e:
                            logging.error(f"Error copiando {ruta_origen} a {ruta_destino}: {e}")
                            
                    partes[14] = nuevo_valor
                    # Reconstruimos la línea
                    output_line = io.StringIO()
                    writer = csv.writer(output_line)
                    writer.writerow(partes)
                    lineas[num_linea - 1] = output_line.getvalue()
                    cambios_aplicados += 1
    
    # Escribir el índice modificado en la carpeta de auditoría (el índice origen permanece intacto)
    with open(indice_modificado_path, 'w', encoding='utf-8', newline='') as f:
        f.writelines(lineas)
        
    # Verificar umbral de reentrenamiento POR CLASE específica
    try:
        if imagenes_copiadas > 0:
            UMBRAL = 5
            clases_listas = []
            # Recorrer el dataset pendiente y contar por clase (Matriz/Subproceso/TipoDocumental)
            for root, dirs, files in os.walk(dataset_base):
                if 'processed' in root.split(os.sep):
                    continue
                archivos_clase = [f for f in files if not f.endswith('.txt')]
                if len(archivos_clase) >= UMBRAL:
                    clases_listas.append(root)
            
            if clases_listas:
                set_estado('progreso_entrenamiento', '0')
                set_estado('entrenamiento', 'PROCESANDO')
                logging.info(f"🚀 ¡Umbral alcanzado! Clases listas para aprender: {clases_listas}. Disparando reentrenamiento.")
    except Exception as e:
        logging.error(f"Error comprobando umbral: {e}")
    
    logging.info(f"[AUDITOR] {session['usuario']} aplicó {cambios_aplicados} correcciones. Original intacto; auditado en {auditoria_dir}")
    return jsonify({
        "mensaje": f"Se registraron {cambios_aplicados} correcciones (autoaprendizaje activo). El índice original no fue modificado; copia y versión modificada guardadas en {auditoria_dir}.",
        "cambios": cambios_aplicados,
        "auditoria_dir": auditoria_dir
    })

# ==========================================
# 5. RUTAS DE ADMINISTRACIÓN Y ENTRENAMIENTO
# ==========================================
@app.route('/admin')
@login_requerido
def admin():
    if session['rol'] not in ('admin', 'superadmin'):
        flash("Acceso denegado. Módulo exclusivo para Administradores.", "danger")
        return redirect(url_for('dashboard'))

    inventario = obtener_inventario_tipos_documentales()
    modelos_conocidos = obtener_modelos_conocidos()
    todos_los_procesos = obtener_todos_los_procesos_disponibles()

    todos_usuarios = listar_usuarios()
    usuarios_visibles = todos_usuarios if session['rol'] == 'superadmin' else [
        u for u in todos_usuarios if u.get('rol') != 'superadmin'
    ]

    return render_template(
        'admin.html',
        usuario=session['usuario'],
        rol=session['rol'],
        inventario=inventario,
        modelos_conocidos=modelos_conocidos,
        todos_los_procesos=todos_los_procesos
    )

@app.route('/usuarios')
@login_requerido
def usuarios_view():
    if session['rol'] not in ('admin', 'superadmin'):
        flash("Acceso denegado.", "danger")
        return redirect(url_for('dashboard'))
    todos_usuarios = listar_usuarios()
    usuarios_visibles = todos_usuarios if session['rol'] == 'superadmin' else [
        u for u in todos_usuarios if u.get('rol') != 'superadmin'
    ]
    return render_template('usuarios.html', usuario=session['usuario'], rol=session['rol'], usuarios=usuarios_visibles)

@app.route('/admin/crear_usuario', methods=['POST'])
@login_requerido
def admin_crear_usuario_route():
    if session['rol'] not in ('admin', 'superadmin'):
        flash("Acceso denegado.", "danger")
        return redirect(url_for('dashboard'))

    username = request.form.get('username', '').strip()
    password = request.form.get('password', '').strip()
    rol_nuevo = request.form.get('rol', 'analista').strip()

    if session['rol'] != 'superadmin' and rol_nuevo not in ('analista', 'admin'):
        flash("Rol no permitido.", "danger")
        return redirect(url_for('usuarios_view'))

    exito, mensaje = crear_usuario(username, password, rol_nuevo)
    flash(mensaje, "success" if exito else "danger")
    return redirect(url_for('usuarios_view'))

@app.route('/admin/cambiar_clave', methods=['POST'])
@login_requerido
def admin_cambiar_clave_route():
    if session['rol'] not in ('admin', 'superadmin'):
        flash("Acceso denegado.", "danger")
        return redirect(url_for('dashboard'))

    user_id = request.form.get('user_id')
    nueva_clave = request.form.get('nueva_clave', '').strip()
    if not user_id or not nueva_clave:
        flash("Faltan datos para cambiar la contraseña.", "danger")
        return redirect(url_for('usuarios_view'))

    if session['rol'] != 'superadmin':
        objetivo = next((u for u in listar_usuarios() if str(u.get('id')) == str(user_id)), None)
        if not objetivo or objetivo.get('rol') == 'superadmin':
            flash("Acceso denegado.", "danger")
            return redirect(url_for('usuarios_view'))

    exito, mensaje = cambiar_clave_usuario(int(user_id), nueva_clave, session['usuario'], session['rol'])
    flash(mensaje, "success" if exito else "danger")
    return redirect(url_for('usuarios_view'))

@app.route('/admin/subir_documentos', methods=['POST'])
@login_requerido
def subir_documentos():
    if session['rol'] not in ('admin', 'superadmin'):
        return redirect(url_for('dashboard'))

    procesos_raw = request.form.get('procesos', '').strip()
    clase_doc = request.form.get('clase_documento', '').strip()
    archivos = request.files.getlist('archivos')

    if not clase_doc or not archivos:
        flash("Debe indicar el nombre del tipo documental y seleccionar al menos un archivo.", "danger")
        return redirect(url_for('usuarios_view'))

    # Procesar procesos ingresados y forzar mayúsculas
    procesos_lista = []
    if procesos_raw:
        import re
        tokens = re.split(r'[,;\s]+', procesos_raw)
        procesos_lista = [t.strip().upper() for t in tokens if t.strip()]

    clase_doc_segura = secure_filename(clase_doc).replace("_", " ")
    base_dir = os.path.dirname(os.path.abspath(__file__))

    # Registrar el mapa de procesos para la clase en inventory
    if procesos_lista:
        from core.inventory import guardar_mapa_procesos_clase
        guardar_mapa_procesos_clase(clase_doc_segura, procesos_lista)

    ruta_destino = os.path.join(base_dir, '..', 'volumen_compartido', 'dataset_pendientes', clase_doc_segura)
    os.makedirs(ruta_destino, exist_ok=True)

    guardados = 0
    invalidos = 0
    for archivo in archivos:
        if archivo.filename:
            filename = secure_filename(archivo.filename)
            if extension_permitida(filename):
                ruta_archivo = os.path.join(ruta_destino, filename)
                archivo.save(ruta_archivo)
                guardados += 1
            else:
                invalidos += 1

    str_proc = f" (Procesos: {', '.join(procesos_lista)})" if procesos_lista else ""
    mensaje = f"✅ Éxito: Se subieron {guardados} archivo(s) para la clase '{clase_doc_segura}'{str_proc}."
    if invalidos:
        mensaje += f" ({invalidos} archivo(s) con formato no válido omitido(s))."

    flash(mensaje, "success")
    return redirect(url_for('usuarios_view'))

@app.route('/admin/entrenar', methods=['POST'])
@login_requerido
def entrenar_modelos():
    if session['rol'] not in ('admin', 'superadmin'):
        return jsonify({"error": "No autorizado"}), 403
    
    set_estado('progreso_entrenamiento', '0')
    set_estado('entrenamiento', 'PROCESANDO')

    return jsonify({"mensaje": "Orden enviada correctamente"})

@app.route('/admin/estado_entrenamiento')
@limiter.exempt
@login_requerido
def estado_entrenamiento():
    estado = get_estado('entrenamiento', 'listo').lower()
    progreso = get_estado('progreso_entrenamiento', '0')
    try:
        progreso = int(progreso)
    except:
        progreso = 0
    return jsonify({"estado": estado, "progreso": progreso})

@app.route('/admin/refresh_inventario')
@login_requerido
def refresh_inventario():
    """Retorna el inventario y los modelos conocidos en JSON para actualización parcial del UI."""
    inventario = obtener_inventario_tipos_documentales()
    modelos = obtener_modelos_conocidos()
    return jsonify({
        'inventario': inventario,
        'modelos': modelos
    })

# ==========================================
# 6. RUTAS DE SUPERADMINISTRADOR
# ==========================================
@app.route('/superadmin')
@login_requerido
def superadmin():
    if session['rol'] != 'superadmin':
        flash("Acceso denegado. Módulo exclusivo para Superadministradores.", "danger")
        return redirect(url_for('dashboard'))
    modelos_conocidos = obtener_modelos_conocidos()
    usuarios = listar_usuarios()
    
    # Configuraciones dinámicas del sistema
    config_sistema = {
        'ruta_lote_auditor': get_estado('ruta_lote_auditor', '/mnt/lote_nuevo'),
        'limite_historial_lotes': get_estado('limite_historial_lotes', '20'),
        'umbral_confianza_duda': get_estado('umbral_confianza_duda', '60.0')
    }
    auditorias = listar_lotes_auditoria()
    
    return render_template(
        'superadmin.html',
        usuario=session['usuario'],
        rol=session['rol'],
        modelos_conocidos=modelos_conocidos,
        usuarios=usuarios,
        config=config_sistema,
        auditorias=auditorias
    )

@app.route('/superadmin/exportar_ia', methods=['GET'])
@login_requerido
def exportar_ia():
    if session['rol'] != 'superadmin':
        flash("Acceso denegado.", "danger")
        return redirect(url_for('dashboard'))

    import shutil
    import time
    import tempfile

    base_dir = os.path.dirname(os.path.abspath(__file__))
    ruta_cerebros = os.path.join(base_dir, '..', 'volumen_compartido', 'cerebros_ia')
    ruta_dataset_global = os.path.join(base_dir, '..', 'volumen_compartido', 'dataset_global')

    try:
        tmp_export_dir = os.path.join(tempfile.gettempdir(), f'ia_export_{int(time.time())}')
        os.makedirs(tmp_export_dir, exist_ok=True)

        # 1. Exportar el cerebro universal (modelo_cdc_global.pkl y vectorizador_cdc_global.pkl)
        if os.path.isdir(ruta_cerebros):
            dst_cerebros = os.path.join(tmp_export_dir, 'cerebros_ia')
            os.makedirs(dst_cerebros, exist_ok=True)
            for f in ["modelo_cdc_global.pkl", "vectorizador_cdc_global.pkl"]:
                p_f = os.path.join(ruta_cerebros, f)
                if os.path.exists(p_f):
                    shutil.copy2(p_f, dst_cerebros)

        # 2. Exportar el dataset global unificado
        if os.path.isdir(ruta_dataset_global):
            shutil.copytree(ruta_dataset_global, os.path.join(tmp_export_dir, 'dataset_global'))

        # 3. Exportar el mapa dinámico de procesos (procesos_map.json)
        ruta_mapa = os.path.join(base_dir, '..', 'volumen_compartido', 'procesos_map.json')
        if os.path.exists(ruta_mapa):
            shutil.copy2(ruta_mapa, tmp_export_dir)

        ruta_zip_salida = os.path.join(tempfile.gettempdir(), f'cerebro_universal_export_{int(time.time())}')
        shutil.make_archive(ruta_zip_salida, 'zip', tmp_export_dir)
        archivo_final = ruta_zip_salida + '.zip'

        shutil.rmtree(tmp_export_dir, ignore_errors=True)

        logging.info(f"[SUPERADMIN] {session['usuario']} exportó el Cerebro Universal y su Dataset Global.")
        return send_file(archivo_final, as_attachment=True, download_name='Cerebro_Universal_CDC.zip')
    except Exception as e:
        flash(f"Error al generar exportación: {e}", "danger")
        return redirect(url_for('superadmin'))

@app.route('/superadmin/importar_ia', methods=['POST'])
@login_requerido
def importar_ia():
    if session['rol'] != 'superadmin':
        flash("Acceso denegado.", "danger")
        return redirect(url_for('dashboard'))

    archivo_zip = request.files.get('archivo_zip')
    if not archivo_zip or not archivo_zip.filename.endswith('.zip'):
        flash("Por favor sube un archivo .zip válido.", "danger")
        return redirect(url_for('superadmin'))

    import shutil
    import tempfile
    import zipfile

    base_dir = os.path.dirname(os.path.abspath(__file__))
    ruta_cerebros = os.path.join(base_dir, '..', 'volumen_compartido', 'cerebros_ia')
    ruta_dataset_global = os.path.join(base_dir, '..', 'volumen_compartido', 'dataset_global')
    os.makedirs(ruta_cerebros, exist_ok=True)
    os.makedirs(ruta_dataset_global, exist_ok=True)

    try:
        tmp_path = os.path.join(tempfile.gettempdir(), secure_filename(archivo_zip.filename))
        archivo_zip.save(tmp_path)

        with zipfile.ZipFile(tmp_path, 'r') as zip_ref:
            for member in zip_ref.namelist():
                if member.startswith('/') or '..' in member:
                    raise ValueError(f"Archivo sospechoso en el ZIP: {member}")

            tmp_extract = os.path.join(tempfile.gettempdir(), f'ia_import_{os.getpid()}')
            zip_ref.extractall(tmp_extract)

        os.remove(tmp_path)

        def _copia_segura(origen, destino):
            """Copia el contenido del archivo sin intentar duplicar metadatos/timestamps (evita [Errno 1] Operation not permitted)."""
            shutil.copyfile(origen, destino)

        # Restaurar cerebros universales
        ruta_cerebros_zip = os.path.join(tmp_extract, 'cerebros_ia')
        if os.path.isdir(ruta_cerebros_zip):
            for item in os.listdir(ruta_cerebros_zip):
                src = os.path.join(ruta_cerebros_zip, item)
                dst = os.path.join(ruta_cerebros, item)
                if os.path.isfile(src):
                    _copia_segura(src, dst)

        # Restaurar dataset_global
        ruta_global_zip = os.path.join(tmp_extract, 'dataset_global')
        if os.path.isdir(ruta_global_zip):
            for clase in os.listdir(ruta_global_zip):
                src_clase = os.path.join(ruta_global_zip, clase)
                dst_clase = os.path.join(ruta_dataset_global, clase)
                if os.path.isdir(src_clase):
                    os.makedirs(dst_clase, exist_ok=True)
                    for f in os.listdir(src_clase):
                        _copia_segura(os.path.join(src_clase, f), os.path.join(dst_clase, f))

        # Restaurar mapa de procesos si existe en el ZIP
        src_mapa = os.path.join(tmp_extract, 'procesos_map.json')
        dst_mapa = os.path.join(base_dir, '..', 'volumen_compartido', 'procesos_map.json')
        if os.path.isfile(src_mapa):
            _copia_segura(src_mapa, dst_mapa)
            try:
                os.chmod(dst_mapa, 0o777)
            except Exception:
                pass

        shutil.rmtree(tmp_extract, ignore_errors=True)

        from core.routing_ia import limpiar_cache
        limpiar_cache()

        flash("✅ Cerebro Universal e inventario global importados correctamente.", "success")
        logging.info(f"[SUPERADMIN] {session['usuario']} importó el Cerebro Universal.")
    except Exception as e:
        flash(f"❌ Error al importar Cerebro Universal: {e}", "danger")
        logging.error(f"Error importando IA: {e}")

    return redirect(url_for('superadmin'))

@app.route('/superadmin/borrar_todo', methods=['POST'])
@login_requerido
def borrar_todo():
    if session['rol'] != 'superadmin':
        flash("Acceso denegado.", "danger")
        return redirect(url_for('dashboard'))
    errores = borrar_todo_el_conocimiento()
    try:
        from core.routing_ia import limpiar_cache
        limpiar_cache()
    except Exception:
        pass
    if errores:
        flash(f"⚠️ Borrado completado con advertencias: {'; '.join(errores)}", "warning")
    else:
        flash("✅ Todos los conocimientos de la IA han sido eliminados exitosamente.", "success")
    logging.info(f"[SUPERADMIN] {session['usuario']} ejecutó BORRADO TOTAL de conocimientos.")
    return redirect(url_for('superadmin'))

@app.route('/superadmin/borrar_proceso', methods=['POST'])
@login_requerido
def borrar_proceso():
    if session['rol'] != 'superadmin':
        flash("Acceso denegado.", "danger")
        return redirect(url_for('dashboard'))
    matriz = secure_filename(request.form.get('matriz', '').strip())
    proceso = secure_filename(request.form.get('proceso', '').strip())
    if not matriz or not proceso:
        flash("Parámetros inválidos.", "danger")
        return redirect(url_for('superadmin'))
    errores = borrar_conocimiento_proceso(matriz, proceso)
    nombre_matriz = 'Natural' if matriz == 'BT' else ('Jurídico' if matriz == 'BR' else matriz)
    if errores:
        flash(f"⚠️ Proceso {proceso} ({nombre_matriz}) borrado con advertencias: {'; '.join(errores)}", "warning")
    else:
        flash(f"✅ Proceso {proceso} ({nombre_matriz}) eliminado exitosamente.", "success")
    logging.info(f"[SUPERADMIN] {session['usuario']} borró proceso {matriz}/{proceso}.")
    return redirect(url_for('superadmin'))

@app.route('/superadmin/borrar_clase', methods=['POST'])
@login_requerido
def borrar_clase():
    if session['rol'] != 'superadmin':
        flash("Acceso denegado.", "danger")
        return redirect(url_for('dashboard'))
    clase = request.form.get('clase', '').strip().replace('/', '').replace('\\', '').replace('..', '')
    if not clase:
        flash("Parámetros inválidos.", "danger")
        return redirect(request.referrer or url_for('superadmin'))
    errores = borrar_conocimiento_clase_global(clase)

    # Disparar reentrenamiento automático para regenerar el cerebro universal sin esa clase
    try:
        from core.routing_ia import limpiar_cache
        limpiar_cache()  # Limpiar caché del modelo universal en RAM
        set_estado('progreso_entrenamiento', '0')
        set_estado('entrenamiento', 'PROCESANDO')
        logging.info(f"🔄 Reentrenamiento automático disparado tras borrar clase '{clase}' del cerebro universal.")
    except Exception as e:
        logging.error(f"Error disparando reentrenamiento tras borrar clase: {e}")

    if errores:
        flash(f"⚠️ Clase '{clase}' borrada con advertencias: {'; '.join(errores)}", "warning")
    else:
        flash(f"✅ Clase '{clase}' eliminada del cerebro universal. La IA se está reentrenando automáticamente.", "success")
    logging.info(f"[SUPERADMIN] {session['usuario']} borró clase global '{clase}'.")
    return redirect(request.referrer or url_for('superadmin'))

@app.route('/admin/descartar_clase', methods=['POST'])
@login_requerido
def descartar_clase():
    if session['rol'] not in ['admin', 'superadmin']:
        flash("Acceso denegado.", "danger")
        return redirect(url_for('dashboard'))

    clase = request.form.get('clase', '').strip().replace('/', '').replace('\\', '').replace('..', '')

    if not clase:
        flash("Parámetros inválidos.", "danger")
        return redirect(request.referrer or url_for('admin'))

    errores = descartar_subida_clase_global(clase)

    if errores:
        flash(f"⚠️ Hubo problemas al descartar la clase '{clase}': {'; '.join(errores)}", "warning")
    else:
        flash(f"✅ Subida de la clase '{clase}' cancelada y removida del inventario.", "success")

    logging.info(f"[{session['rol'].upper()}] {session['usuario']} descartó subida de la clase global '{clase}'.")
    return redirect(request.referrer or url_for('admin'))

@app.route('/superadmin/crear_usuario', methods=['POST'])
@login_requerido
def crear_usuario_route():
    if session['rol'] != 'superadmin':
        flash("Acceso denegado.", "danger")
        return redirect(url_for('dashboard'))
    username = request.form.get('nuevo_username', '').strip()
    password = request.form.get('nuevo_password', '').strip()
    rol = request.form.get('nuevo_rol', '').strip()
    exito, mensaje = crear_usuario(username, password, rol)
    if exito:
        flash(f"✅ {mensaje}", "success")
        logging.info(f"[SUPERADMIN] {session['usuario']} creó usuario '{username}' con rol '{rol}'.")
    else:
        flash(f"❌ {mensaje}", "danger")
    return redirect(url_for('superadmin'))

@app.route('/superadmin/eliminar_usuario', methods=['POST'])
@login_requerido
def eliminar_usuario_route():
    if session['rol'] != 'superadmin':
        flash("Acceso denegado.", "danger")
        return redirect(url_for('dashboard'))
    user_id = request.form.get('user_id', '').strip()
    if not user_id:
        flash("ID de usuario inválido.", "danger")
        return redirect(url_for('superadmin'))
    exito, mensaje = eliminar_usuario(int(user_id), session['usuario'])
    if exito:
        flash(f"✅ {mensaje}", "success")
        logging.info(f"[SUPERADMIN] {session['usuario']} eliminó usuario ID {user_id}.")
    else:
        flash(f"❌ {mensaje}", "danger")
    return redirect(url_for('superadmin'))

@app.route('/superadmin/cambiar_clave', methods=['POST'])
@login_requerido
def cambiar_clave_route():
    if session['rol'] != 'superadmin':
        flash("Acceso denegado.", "danger")
        return redirect(url_for('dashboard'))
    user_id = request.form.get('user_id', '').strip()
    nueva_clave = request.form.get('nueva_clave', '').strip()
    if not user_id or not nueva_clave:
        flash("Datos incompletos.", "danger")
        return redirect(url_for('superadmin'))
    exito, mensaje = cambiar_clave_usuario(int(user_id), nueva_clave, session['usuario'], session['rol'])
    if exito:
        flash(f"✅ {mensaje}", "success")
        logging.info(f"[SUPERADMIN] {session['usuario']} cambió la clave del usuario ID {user_id}.")
    else:
        flash(f"❌ {mensaje}", "danger")
    return redirect(url_for('superadmin'))

@app.route('/superadmin/cambiar_rol', methods=['POST'])
@login_requerido
def cambiar_rol_route():
    if session['rol'] != 'superadmin':
        flash("Acceso denegado.", "danger")
        return redirect(url_for('dashboard'))
    user_id = request.form.get('user_id', '').strip()
    nuevo_rol = request.form.get('nuevo_rol', '').strip()
    if not user_id or not nuevo_rol:
        flash("Datos incompletos.", "danger")
        return redirect(url_for('superadmin'))
    exito, mensaje = cambiar_rol_usuario(int(user_id), nuevo_rol, session['usuario'], session['rol'])
    if exito:
        flash(f"✅ {mensaje}", "success")
        logging.info(f"[SUPERADMIN] {session['usuario']} cambió el rol de usuario {user_id} a {nuevo_rol}.")
    else:
        flash(f"❌ {mensaje}", "danger")
    return redirect(url_for('superadmin'))

@app.route('/superadmin/guardar_config', methods=['POST'])
@login_requerido
def guardar_config_route():
    if session['rol'] != 'superadmin':
        flash("Acceso denegado.", "danger")
        return redirect(url_for('dashboard'))
    
    ruta_lote = request.form.get('ruta_lote_auditor', '').strip()
    limite_historial = request.form.get('limite_historial_lotes', '').strip()
    umbral_duda = request.form.get('umbral_confianza_duda', '').strip()
    
    # Validar ruta si fue provista
    if ruta_lote:
        if not os.path.isdir(ruta_lote):
            flash(f"⚠️ Advertencia: La ruta '{ruta_lote}' no existe o no es accesible actualmente en el servidor.", "warning")
        set_estado('ruta_lote_auditor', ruta_lote)
        
    if limite_historial.isdigit():
        set_estado('limite_historial_lotes', str(max(0, int(limite_historial))))
        
    try:
        if umbral_duda:
            val_u = float(umbral_duda)
            set_estado('umbral_confianza_duda', str(round(val_u, 1)))
    except ValueError:
        pass
        
    flash("✅ Parámetros de configuración del sistema actualizados.", "success")
    logging.info(f"[SUPERADMIN] {session['usuario']} actualizó configuraciones: ruta='{ruta_lote}', limite='{limite_historial}', umbral='{umbral_duda}'")
    return redirect(url_for('superadmin') + '#tab-configuracion')

@app.route('/superadmin/eliminar_auditoria', methods=['POST'])
@login_requerido
def eliminar_auditoria_route():
    if session['rol'] != 'superadmin':
        flash("Acceso denegado.", "danger")
        return redirect(url_for('dashboard'))
    task_id = request.form.get('task_id', '').strip()
    if not task_id:
        flash("ID de auditoría no válido.", "danger")
        return redirect(url_for('superadmin') + '#tab-auditorias')
    exito, mensaje = eliminar_lote_auditoria(task_id)
    if exito:
        flash(f"✅ {mensaje}", "success")
        logging.info(f"[SUPERADMIN] {session['usuario']} eliminó auditoría {task_id}.")
    else:
        flash(f"❌ {mensaje}", "danger")
    return redirect(url_for('superadmin') + '#tab-auditorias')

@app.route('/superadmin/cancelar_auditoria', methods=['POST'])
@login_requerido
def cancelar_auditoria_route():
    if session['rol'] != 'superadmin':
        flash("Acceso denegado.", "danger")
        return redirect(url_for('dashboard'))
    task_id = request.form.get('task_id', '').strip()
    if not task_id:
        flash("ID de auditoría no válido.", "danger")
        return redirect(url_for('superadmin') + '#tab-auditorias')
    
    # Intentar revocar en Celery (tanto orquestador como tareas hijas activas)
    try:
        from celery_app import celery
        celery.control.revoke(task_id, terminate=True, signal='SIGTERM')
        # Inspeccionar tareas activas y revocar las que pertenezcan a este lote
        inspect = celery.control.inspect()
        active_tasks = inspect.active() or {}
        for worker, tasks in active_tasks.items():
            for t in tasks:
                t_args = t.get('args', [])
                if t_args and len(t_args) > 0 and str(t_args[0]) == task_id:
                    sub_id = t.get('id')
                    if sub_id:
                        celery.control.revoke(sub_id, terminate=True, signal='SIGTERM')
    except Exception as e:
        logging.warning(f"No se pudo revocar tareas Celery de {task_id}: {e}")
        
    exito, mensaje = cancelar_lote_auditoria(task_id)
    # Limpiar flag de auditoría en curso
    set_estado('tarea_auditoria_activa', '')
    flash(f"🛑 {mensaje}", "info")
    logging.info(f"[SUPERADMIN] {session['usuario']} canceló auditoría {task_id}.")
    return redirect(url_for('superadmin') + '#auditorias')

@app.route('/superadmin/logs_recientes', methods=['GET'])
@login_requerido
def superadmin_logs_recientes():
    if session['rol'] != 'superadmin':
        return jsonify({"error": "No autorizado"}), 403
    
    # Buscar intexus_auditor.log o app.log
    candidatos = [
        os.path.join(log_dir, 'intexus_auditor.log'),
        os.path.join(log_dir, 'app.log')
    ]
    log_encontrado = None
    for c in candidatos:
        if os.path.exists(c) and os.path.getsize(c) > 0:
            log_encontrado = c
            break

    if log_encontrado:
        try:
            with open(log_encontrado, 'r', encoding='utf-8', errors='ignore') as f:
                todas = f.readlines()
                lineas = todas[-100:]
        except Exception as e:
            lineas = [f"Error leyendo archivo de logs: {e}"]
    else:
        lineas = ["No hay registros de logs acumulados en el sistema."]
        
    return jsonify({"logs": "".join(lineas)})

@app.route('/api/reanudar_lote/<task_id>', methods=['POST'])
@login_requerido
def api_reanudar_lote(task_id):
    from core.auditor import procesar_lote_kofax_task
    # Volver a lanzar la misma tarea en Celery usando el ID existente
    data = request.get_json(silent=True) or {}
    clases_filtro = data.get('clases', None)
    if clases_filtro and not isinstance(clases_filtro, list):
        clases_filtro = None
    procesar_lote_kofax_task.apply_async(args=[task_id, clases_filtro], task_id=task_id)
    logging.info(f"Reanudando auditoría lote: {task_id}")
    return jsonify({"mensaje": "Auditoría reanudada en segundo plano", "task_id": task_id})

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)