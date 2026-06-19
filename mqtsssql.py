"""
LIR425 — Suscriptor MQTT + Base de Datos SQLite
Sensor TCS230 | ESP32 | Detección de caras de Cubo Rubik (6 colores)
Amiel — Universidad La Salle Bajío

PALETA SOPORTADA (debe coincidir con firmware y dashboard):
  BLANCO, ROJO, NARANJA, AMARILLO, VERDE, AZUL

INSTRUCCIONES:
  1. Instala dependencias: pip install paho-mqtt
  2. Asegúrate de que Mosquitto esté corriendo en tu PC
  3. Ejecuta: python mqtt_sql.py
  4. Para detener: Ctrl+C  (se muestran estadísticas al salir con Timestamp)
"""

import json
import sqlite3
import datetime
import signal
import sys
import os
from statistics import mean, stdev, median

import paho.mqtt.client as mqtt

# ── Configuración ─────────────────────────────────────────────────
MQTT_BROKER = "172.20.10.3"
MQTT_PORT   = 1883
MQTT_TOPIC  = "lab/lir425/color"
TOPIC_CMD   = "lab/lir425/color/cmd"

# Paleta de referencia — usada solo para mostrar conteo de los 6
# colores aunque alguno no haya sido detectado todavía en la sesión.
PALETTE_LABELS = ["BLANCO", "ROJO", "NARANJA", "AMARILLO", "VERDE", "AZUL"]

# Caras opuestas del cubo físico (referencia, no se usa en cálculos
# pero documenta la disposición esperada para quien lea el código):
#   BLANCO  <-> AMARILLO
#   ROJO    <-> NARANJA
#   VERDE   <-> AZUL

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if os.path.basename(BASE_DIR) == "test":
    DB_NAME  = os.path.join(BASE_DIR, "..", "sensor_datos.db")
    TXT_NAME = os.path.join(BASE_DIR, "..", "registros.txt")
else:
    DB_NAME  = os.path.join(BASE_DIR, "sensor_datos.db")
    TXT_NAME = os.path.join(BASE_DIR, "registros.txt")
# ─────────────────────────────────────────────────────────────────

sample_count = 0
db_conn  = None
txt_file = None   # archivo de log .txt


# ═══════════════════════════════════════════════════════════════
#  LOG TXT — escritura continua en registros.txt
# ═══════════════════════════════════════════════════════════════

def abrir_log_txt(path: str):
    """Abre registros.txt en modo append y escribe encabezado de sesión."""
    f = open(path, "a", encoding="utf-8")
    sep  = "=" * 70
    now  = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    f.write(f"\n{sep}\n")
    f.write(f"  SESIÓN INICIADA: {now}\n")
    f.write(f"{sep}\n")
    f.write(f"{'#':>6}  {'FECHA Y HORA':<22}  {'COLOR':<10}  {'RGB':^20}  HEX\n")
    f.write("─" * 70 + "\n")
    f.flush()
    return f


def log_txt(f, line: str):
    """Escribe una línea en el .txt y hace flush inmediato."""
    f.write(line + "\n")
    f.flush()


def cerrar_log_txt(f, stats_lines: list):
    """Escribe el resumen estadístico al final de la sesión y cierra."""
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    f.write(f"\n{'─'*70}\n")
    f.write(f"  SESIÓN FINALIZADA: {now}\n")
    for line in stats_lines:
        f.write(line + "\n")
    f.write("=" * 70 + "\n\n")
    f.flush()
    f.close()


# ═══════════════════════════════════════════════════════════════
#  BASE DE DATOS
# ═══════════════════════════════════════════════════════════════

def iniciar_base_datos(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS lecturas_color (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT    NOT NULL,
            sensor    TEXT    NOT NULL DEFAULT 'TCS230',
            r         INTEGER NOT NULL,
            g         INTEGER NOT NULL,
            b         INTEGER NOT NULL,
            freq_r    INTEGER,
            freq_g    INTEGER,
            freq_b    INTEGER,
            label     TEXT    NOT NULL DEFAULT 'DESCONOCIDO',
            hex_color TEXT
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS calibraciones (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT    NOT NULL,
            tipo      TEXT    NOT NULL,
            notas     TEXT
        )
    """)

    conn.commit()
    print(f"[DB] Base de datos física en: '{os.path.abspath(path)}' lista.")
    return conn


def insertar_lectura(conn: sqlite3.Connection, datos: dict) -> bool:
    try:
        r = datos.get("R") or datos.get("r") or 0
        g = datos.get("G") or datos.get("g") or 0
        b = datos.get("B") or datos.get("b") or 0

        freq_r = datos.get("freqR") or datos.get("freq_r")
        freq_g = datos.get("freqG") or datos.get("freq_g")
        freq_b = datos.get("freqB") or datos.get("freq_b")

        label  = datos.get("label", "DESCONOCIDO")
        sensor = datos.get("sensor", "TCS230")
        ts     = datos.get("ts", datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%SZ"))

        hex_color = f"#{int(r):02X}{int(g):02X}{int(b):02X}"

        conn.execute("""
            INSERT INTO lecturas_color
                (timestamp, sensor, r, g, b, freq_r, freq_g, freq_b, label, hex_color)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (ts, sensor, r, g, b, freq_r, freq_g, freq_b, label, hex_color))
        conn.commit()
        return True

    except Exception as e:
        print(f"[DB ERROR] No se pudo insertar: {e}")
        return False


# ═══════════════════════════════════════════════════════════════
#  ESTADÍSTICAS
# ═══════════════════════════════════════════════════════════════

def mostrar_estadisticas(conn: sqlite3.Connection) -> list:
    """Calcula estadísticas, las imprime en CMD y devuelve las líneas para el .txt."""
    lines = []   # acumulamos para devolver al log .txt

    def out(text=""):
        print(text)
        lines.append(text)

    out("\n" + "=" * 60)
    out("   ANÁLISIS ESTADÍSTICO — TCS230 / LIR425 / CUBO RUBIK")
    out("=" * 60)

    cursor = conn.execute("SELECT r, g, b, label, timestamp FROM lecturas_color ORDER BY id ASC")
    filas = cursor.fetchall()

    if not filas:
        out("[!] No hay datos registrados en esta sesión.")
        return lines

    inicio_sesion = filas[0][4]
    fin_sesion    = filas[-1][4]

    out(f"Sesión iniciada el  : {inicio_sesion}")
    out(f"Sesión finalizada el: {fin_sesion}")
    out(f"Total de muestras   : {len(filas)}\n")

    R_vals = [f[0] for f in filas]
    G_vals = [f[1] for f in filas]
    B_vals = [f[2] for f in filas]

    for nombre, vals in [("R (Rojo)", R_vals), ("G (Verde)", G_vals), ("B (Azul)", B_vals)]:
        s = sorted(vals)
        n = len(s)
        q1 = s[int(n * 0.25)]
        q3 = s[int(n * 0.75)]
        iqr = q3 - q1
        lb = q1 - 1.5 * iqr
        ub = q3 + 1.5 * iqr
        outliers = sum(1 for v in vals if v < lb or v > ub)
        desv = stdev(vals) if n > 1 else 0.0

        out(f"── Canal {nombre} ──────────────────────────")
        out(f"  Media          : {mean(vals):.2f}")
        out(f"  Desv. estándar : {desv:.2f}")
        out(f"  Mín / Máx      : {min(vals)} / {max(vals)}")
        out(f"  P25 / P50 / P75: {q1} / {median(vals):.1f} / {q3}")
        out(f"  IQR            : {iqr}")
        out(f"  Outliers (IQR) : {outliers}")
        out()

    # ── Distribución de colores — siempre muestra las 6 caras ────
    # incluso si alguna no fue detectada en la sesión (conteo 0),
    # para que sea fácil ver qué cara del cubo se repite más/menos.
    out("── Distribución de colores detectados (6 caras) ──")
    cursor2 = conn.execute("""
        SELECT label, COUNT(*) as cnt
        FROM lecturas_color
        GROUP BY label
    """)
    conteos = {row[0]: row[1] for row in cursor2.fetchall()}

    for label in PALETTE_LABELS:
        cnt = conteos.get(label, 0)
        barra = "█" * min(cnt, 40)
        out(f"  {label:12s} | {barra} ({cnt})")

    # Colores detectados que no están en la paleta esperada (ruido/errores)
    extras = {k: v for k, v in conteos.items() if k not in PALETTE_LABELS}
    for label, cnt in extras.items():
        barra = "█" * min(cnt, 40)
        out(f"  {label:12s} | {barra} ({cnt})  [fuera de paleta]")

    if conteos:
        mas_comun  = max(conteos, key=conteos.get)
        menos_comun = min(conteos, key=conteos.get)
        out(f"\n  Color más detectado : {mas_comun} ({conteos[mas_comun]})")
        out(f"  Color menos detectado: {menos_comun} ({conteos[menos_comun]})")

    out("\n" + "=" * 60)

    try:
        cursor3 = conn.execute("""
            SELECT timestamp, sensor, r, g, b, freq_r, freq_g, freq_b, label, hex_color
            FROM lecturas_color ORDER BY id ASC
        """)
        import csv
        with open("sensor_log_tcs230_clean.csv", "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["timestamp", "sensor", "r", "g", "b",
                             "freq_r", "freq_g", "freq_b", "label", "hex_color"])
            writer.writerows(cursor3.fetchall())
        print("[OK] CSV exportado: sensor_log_tcs230_clean.csv")
    except Exception as e:
        print(f"[!] No se pudo exportar CSV: {e}")

    return lines


# ═══════════════════════════════════════════════════════════════
#  MQTT CALLBACKS
# ═══════════════════════════════════════════════════════════════

def on_connect(client, userdata, flags, rc, properties=None):
    global txt_file
    if rc == 0:
        client.subscribe(MQTT_TOPIC)
        print(f"[MQTT] Conectado al broker. Escuchando '{MQTT_TOPIC}'")
        print(f"[INFO] Ctrl+C para detener y ver estadísticas.")
        print(f"[LOG ] Guardando registros en: {TXT_NAME}\n")
        # ── Cabecera de columnas en CMD ───────────────────────────
        print(f"{'#':>6}  {'FECHA Y HORA':<22}  {'COLOR':<10}  {'RGB':^20}  HEX")
        print("─" * 75)
        # ── Abrir / crear registros.txt ───────────────────────────
        txt_file = abrir_log_txt(TXT_NAME)
    else:
        print(f"[MQTT ERROR] Código de error: {rc}")


def on_message(client, userdata, msg, properties=None):
    global sample_count, db_conn

    try:
        payload_str = msg.payload.decode("utf-8")
        datos = json.loads(payload_str)

        exito = insertar_lectura(db_conn, datos)

        if exito:
            sample_count += 1
            r     = datos.get("R") or datos.get("r") or 0
            g     = datos.get("G") or datos.get("g") or 0
            b     = datos.get("B") or datos.get("b") or 0
            label = datos.get("label", "???")
            hex_c = f"#{int(r):02X}{int(g):02X}{int(b):02X}"

            # ── FIX: leer ts del payload y formatearlo legible ────
            ts_raw = datos.get("ts", "")
            try:
                # Convierte "2025-01-15T14:32:10Z" → "2025-01-15 14:32:10"
                dt = datetime.datetime.strptime(ts_raw, "%Y-%m-%dT%H:%M:%SZ")
                ts_display = dt.strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                # Si falla, usa la hora local de la PC como respaldo
                ts_display = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            # ──────────────────────────────────────────────────────

            line = f"[{sample_count:04d}]  {ts_display}  {label:<10}  RGB({r:3},{g:3},{b:3})  {hex_c}"
            print(line)
            # ── Escribir la misma línea en registros.txt ──────────
            if txt_file:
                log_txt(txt_file, line)

    except json.JSONDecodeError:
        print(f"[!] JSON inválido recibido: {msg.payload[:60]}")
    except Exception as e:
        print(f"[!] Error en on_message: {e}")


def on_disconnect(client, userdata, rc, properties=None, reasonCode=None):
    if rc != 0:
        print(f"\n[MQTT] Desconexión inesperada (rc={rc}). Reintentando...")


# ═══════════════════════════════════════════════════════════════
#  SEÑAL Ctrl+C — cierre limpio
# ═══════════════════════════════════════════════════════════════

def handle_exit(sig, frame):
    global db_conn, txt_file
    print("\n\n[INFO] Captura detenida por el usuario.")
    if db_conn:
        stats_lines = mostrar_estadisticas(db_conn)
        # ── Guardar resumen estadístico en registros.txt ──────────
        if txt_file:
            cerrar_log_txt(txt_file, stats_lines)
            print(f"[LOG ] Sesión guardada en: {TXT_NAME}")
        db_conn.close()
    sys.exit(0)


# ═══════════════════════════════════════════════════════════════
#  MAIN
# ═══════════════════════════════════════════════════════════════

if __name__ == "__main__":
    signal.signal(signal.SIGINT, handle_exit)

    db_conn = iniciar_base_datos(DB_NAME)

    cliente = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    cliente.on_connect    = on_connect
    cliente.on_message    = on_message
    cliente.on_disconnect = on_disconnect

    print(f"[MQTT] Conectando a {MQTT_BROKER}:{MQTT_PORT}...")
    try:
        cliente.connect(MQTT_BROKER, MQTT_PORT, keepalive=60)
        cliente.loop_forever()
    except ConnectionRefusedError:
        print(f"[ERROR] No se pudo conectar a {MQTT_BROKER}:{MQTT_PORT}")
        print("        ¿Está Mosquitto corriendo? Verifica con: mosquitto -v")
        sys.exit(1)