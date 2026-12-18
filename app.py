import io
import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import streamlit as st

# ---------------------------------------------------------------------------
# Configuración general del plan
# ---------------------------------------------------------------------------
DB_PATH = Path(__file__).parent / "mis_3_frentes.db"
LIMA_TZ = timezone(timedelta(hours=-5))  # Perú no usa horario de verano

PLAN_START = date(2026, 12, 18)
PLAN_END = date(2027, 2, 18)
MONDAY_W1 = PLAN_START - timedelta(days=PLAN_START.weekday())  # 14 dic 2026
TOTAL_WEEKS = ((PLAN_END - MONDAY_W1).days // 7) + 1

FRONTS = ["Inglés", "Trabajo · SIEVERT", "Tesis"]
SKILLS = [
    "Elocuencia",
    "Creatividad",
    "Inteligencia",
    "Aprendizaje rápido",
    "Memoria mejorada",
]

DEFAULT_TARGETS = {
    "Inglés": {"base": 25, "min": 5},
    "Trabajo · SIEVERT": {"base": 20, "min": 5},
    "Tesis": {"base": 40, "min": 15},
}

DEFAULT_SKILL_BASELINES = {
    "Elocuencia": 10.0,
    "Creatividad": 8.0,
    "Inteligencia": 15.0,
    "Aprendizaje rápido": 10.0,
    "Memoria mejorada": 8.0,
}

# Peso con el que cada frente alimenta tus 5 habilidades (suma = 1.0 por frente)
SKILL_WEIGHTS = {
    "Inglés": {
        "Elocuencia": 0.45,
        "Aprendizaje rápido": 0.35,
        "Memoria mejorada": 0.20,
    },
    "Trabajo · SIEVERT": {
        "Memoria mejorada": 0.40,
        "Inteligencia": 0.25,
        "Aprendizaje rápido": 0.20,
        "Creatividad": 0.15,
    },
    "Tesis": {
        "Inteligencia": 0.35,
        "Creatividad": 0.30,
        "Elocuencia": 0.20,
        "Memoria mejorada": 0.15,
    },
}

DEFAULT_SKILL_RATE = 0.03  # Puntos de habilidad repartidos por minuto real registrado

MISSED_REASONS = [
    "Sin especificar",
    "Cansancio",
    "Horario / trabajo",
    "Distracción / series",
    "Bloqueo técnico",
    "Emergencia / otro",
]

STATUS_LABELS = {
    "pendiente": "Pendiente",
    "minimo": "Mínimo ✓",
    "base": "Base ✓",
    "falto": "Faltó",
    "cerrado": "Cerrado",
}

DIAS_CORTOS = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
DIAS_LARGOS = [
    "Lunes",
    "Martes",
    "Miércoles",
    "Jueves",
    "Viernes",
    "Sábado",
    "Domingo",
]
MESES_CORTOS = [
    "ene", "feb", "mar", "abr", "may", "jun",
    "jul", "ago", "sep", "oct", "nov", "dic",
]


def today_lima() -> date:
    return datetime.now(LIMA_TZ).date()


def fmt_date(d: date) -> str:
    return f"{DIAS_CORTOS[d.weekday()]} {d.day} {MESES_CORTOS[d.month - 1]}"


def week_num_for(d: date) -> int:
    return ((d - MONDAY_W1).days // 7) + 1


def week_bounds(w: int) -> tuple[date, date]:
    start = MONDAY_W1 + timedelta(days=(w - 1) * 7)
    end = start + timedelta(days=6)
    return start, end


def fmt_mmss(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


# ---------------------------------------------------------------------------
# Capa de base de datos SQLite
# ---------------------------------------------------------------------------
@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS daily_logs (
                log_date TEXT NOT NULL,
                front TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pendiente',
                reason TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (log_date, front)
            );

            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                log_date TEXT NOT NULL,
                front TEXT NOT NULL,
                minutes REAL NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                week_num INTEGER NOT NULL,
                front TEXT NOT NULL,
                title TEXT NOT NULL,
                due_date TEXT NOT NULL,
                est_min INTEGER NOT NULL DEFAULT 20,
                done INTEGER NOT NULL DEFAULT 0,
                note TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS improvements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                log_date TEXT NOT NULL,
                front TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS timer_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                front TEXT NOT NULL,
                mode TEXT NOT NULL,
                target_sec INTEGER NOT NULL,
                running INTEGER NOT NULL,
                start_epoch REAL NOT NULL,
                accumulated_sec REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )

        # Estado inicial del cronómetro
        cur = conn.execute("SELECT COUNT(*) FROM timer_state WHERE id = 1")
        if cur.fetchone()[0] == 0:
            conn.execute(
                """
                INSERT INTO timer_state (id, front, mode, target_sec, running, start_epoch, accumulated_sec)
                VALUES (1, ?, 'countdown', ?, 0, 0.0, 0.0)
                """,
                ("Inglés", 25 * 60),
            )

        # Configuración por defecto
        default_cfg = {
            "targets": json.dumps(DEFAULT_TARGETS),
            "skill_baselines": json.dumps(DEFAULT_SKILL_BASELINES),
            "skill_rate": json.dumps(DEFAULT_SKILL_RATE),
        }
        for k, v in default_cfg.items():
            conn.execute(
                "INSERT OR IGNORE INTO config (key, value) VALUES (?, ?)",
                (k, v),
            )

        # Semilla inicial de pendientes (solo una vez)
        seeded = conn.execute(
            "SELECT value FROM config WHERE key = 'seeded_v1'"
        ).fetchone()
        if not seeded:
            starter_tasks = [
                (1, "Inglés", "Audio de 2 min sin guion sobre un tema de tu día", "2026-12-18", 10),
                (1, "Trabajo · SIEVERT", "Elegir el primer manual/equipo prioritario a memorizar", "2026-12-18", 15),
                (1, "Tesis", "Listar errores o dudas urgentes del exoesqueleto por impacto", "2026-12-19", 30),
                (1, "Inglés", "Sesión de Tandem o práctica oral usando frases del audio", "2026-12-19", 15),
                (2, "Trabajo · SIEVERT", "Esquema en papel de 1 sección del manual y marcar omisiones", "2026-12-21", 20),
                (2, "Tesis", "Corregir error prioritario #1 (yo primero, contraste después)", "2026-12-22", 40),
                (2, "Trabajo · SIEVERT", "Codificar parámetros o códigos clave con Sistema Mayor", "2026-12-23", 15),
                (2, "Tesis", "Defensa oral de 2 min sin leer explicando la mejora hecha", "2026-12-24", 10),
                (2, "Inglés", "3 audios sin guion y repaso de 5 frases útiles completas", "2026-12-26", 25),
            ]
            conn.executemany(
                """
                INSERT INTO tasks (week_num, front, title, due_date, est_min, done)
                VALUES (?, ?, ?, ?, ?, 0)
                """,
                starter_tasks,
            )
            conn.execute(
                "INSERT OR REPLACE INTO config (key, value) VALUES ('seeded_v1', '1')"
            )


def get_config(key: str, default):
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM config WHERE key = ?", (key,)).fetchone()
    if not row:
        return default
    return json.loads(row["value"])


def set_config(key: str, value) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)",
            (key, json.dumps(value)),
        )


def get_daily_log(d: date, front: str) -> dict:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM daily_logs WHERE log_date = ? AND front = ?",
            (d.isoformat(), front),
        ).fetchone()
    if row:
        return dict(row)
    return {
        "log_date": d.isoformat(),
        "front": front,
        "status": "pendiente",
        "reason": "",
        "note": "",
    }


def upsert_daily_log(d: date, front: str, status: str, reason: str = "", note: str = "") -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO daily_logs (log_date, front, status, reason, note)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(log_date, front) DO UPDATE SET
                status = excluded.status,
                reason = excluded.reason,
                note = excluded.note
            """,
            (d.isoformat(), front, status, reason, note),
        )


def minutes_by_date_front(d: date, front: str) -> float:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(minutes), 0) AS total FROM sessions WHERE log_date = ? AND front = ?",
            (d.isoformat(), front),
        ).fetchone()
    return float(row["total"])


def add_session(d: date, front: str, minutes: float, note: str, targets: dict) -> str:
    now_str = datetime.now(LIMA_TZ).strftime("%Y-%m-%d %H:%M")
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO sessions (log_date, front, minutes, note, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (d.isoformat(), front, round(minutes, 1), note.strip(), now_str),
        )

    total_today = minutes_by_date_front(d, front)
    current = get_daily_log(d, front)
    base_m = targets[front]["base"]
    min_m = targets[front]["min"]

    new_status = current["status"]
    if total_today >= base_m:
        new_status = "base"
    elif total_today >= min_m and new_status in ("pendiente", "falto", "cerrado"):
        new_status = "minimo"

    if new_status != current["status"]:
        merged_note = note.strip() or current["note"]
        upsert_daily_log(d, front, new_status, "", merged_note)
    return new_status


def fetch_all_logs() -> pd.DataFrame:
    with get_conn() as conn:
        return pd.read_sql_query("SELECT * FROM daily_logs", conn)


def fetch_all_sessions() -> pd.DataFrame:
    with get_conn() as conn:
        return pd.read_sql_query(
            "SELECT * FROM sessions ORDER BY log_date DESC, id DESC", conn
        )


def fetch_tasks(week_num: int | None = None) -> pd.DataFrame:
    with get_conn() as conn:
        if week_num is None:
            return pd.read_sql_query(
                "SELECT * FROM tasks ORDER BY done ASC, due_date ASC, id ASC", conn
            )
        return pd.read_sql_query(
            "SELECT * FROM tasks WHERE week_num = ? ORDER BY done ASC, due_date ASC, id ASC",
            conn,
            params=(week_num,),
        )


def fetch_improvements() -> pd.DataFrame:
    with get_conn() as conn:
        return pd.read_sql_query(
            "SELECT * FROM improvements ORDER BY log_date DESC, id DESC", conn
        )


def get_timer_state() -> dict:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM timer_state WHERE id = 1").fetchone()
    return dict(row)


def save_timer_state(
    front: str,
    mode: str,
    target_sec: int,
    running: int,
    start_epoch: float,
    accumulated_sec: float,
) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE timer_state
            SET front = ?, mode = ?, target_sec = ?, running = ?, start_epoch = ?, accumulated_sec = ?
            WHERE id = 1
            """,
            (front, mode, int(target_sec), int(running), float(start_epoch), float(accumulated_sec)),
        )


def compute_streak(today: date) -> int:
    """Racha de días activos (lun–sáb) con al menos 1 frente en mínimo o base."""
    logs_df = fetch_all_logs()
    active_ok = set()
    if not logs_df.empty:
        ok_df = logs_df[logs_df["status"].isin(["minimo", "base"])]
        active_ok = set(ok_df["log_date"].tolist())

    cursor = today
    # Si hoy todavía está en cero, no rompe la racha que traías hasta ayer
    if cursor.isoformat() not in active_ok:
        cursor = cursor - timedelta(days=1)

    streak = 0
    while cursor >= PLAN_START:
        if cursor.weekday() == 6:  # Domingo es descanso
            cursor -= timedelta(days=1)
            continue
        if cursor.isoformat() in active_ok:
            streak += 1
            cursor -= timedelta(days=1)
        else:
            break
    return streak


def compute_skill_scores(baselines: dict, rate: float) -> pd.DataFrame:
    sessions_df = fetch_all_sessions()
    gained = {s: 0.0 for s in SKILLS}

    if not sessions_df.empty:
        by_front = sessions_df.groupby("front")["minutes"].sum().to_dict()
        for front, mins in by_front.items():
            pts = float(mins) * float(rate)
            for skill, weight in SKILL_WEIGHTS.get(front, {}).items():
                gained[skill] += pts * weight

    rows = []
    for s in SKILLS:
        base = float(baselines.get(s, 0.0))
        inc = round(gained[s], 2)
        actual = min(100.0, round(base + inc, 2))
        rows.append(
            {
                "Habilidad": s,
                "Inicial (%)": round(base, 1),
                "Ganado (%)": inc,
                "Actual (%)": actual,
            }
        )
    return pd.DataFrame(rows)


def find_missed_items(today: date) -> list[dict]:
    """Días activos pasados (desde PLAN_START hasta ayer) que quedaron pendientes o en 'falto'."""
    end_check = min(today - timedelta(days=1), PLAN_END)
    if end_check < PLAN_START:
        return []

    logs_df = fetch_all_logs()
    status_map = {}
    if not logs_df.empty:
        for _, r in logs_df.iterrows():
            status_map[(r["log_date"], r["front"])] = (r["status"], r["reason"])

    missed = []
    cursor = end_check
    while cursor >= PLAN_START:
        if cursor.weekday() != 6:  # Saltar domingo
            iso = cursor.isoformat()
            for front in FRONTS:
                st_val, reason = status_map.get((iso, front), ("pendiente", ""))
                if st_val in ("pendiente", "falto"):
                    missed.append(
                        {
                            "date": cursor,
                            "iso": iso,
                            "front": front,
                            "status": st_val,
                            "reason": reason,
                        }
                    )
        cursor -= timedelta(days=1)
    return missed


def export_backup_json() -> str:
    with get_conn() as conn:
        data = {
            "exported_at": datetime.now(LIMA_TZ).isoformat(),
            "daily_logs": [dict(r) for r in conn.execute("SELECT * FROM daily_logs")],
            "sessions": [dict(r) for r in conn.execute("SELECT * FROM sessions")],
            "tasks": [dict(r) for r in conn.execute("SELECT * FROM tasks")],
            "improvements": [dict(r) for r in conn.execute("SELECT * FROM improvements")],
            "config": [dict(r) for r in conn.execute("SELECT * FROM config")],
        }
    return json.dumps(data, ensure_ascii=False, indent=2)


def import_backup_json(raw_text: str) -> tuple[bool, str]:
    try:
        payload = json.loads(raw_text)
        required = {"daily_logs", "sessions", "tasks", "improvements", "config"}
        if not required.issubset(payload.keys()):
            return False, "El archivo no tiene todas las secciones esperadas."

        with get_conn() as conn:
            conn.execute("DELETE FROM daily_logs")
            conn.execute("DELETE FROM sessions")
            conn.execute("DELETE FROM tasks")
            conn.execute("DELETE FROM improvements")
            conn.execute("DELETE FROM config")

            for r in payload["daily_logs"]:
                conn.execute(
                    "INSERT INTO daily_logs (log_date, front, status, reason, note) VALUES (?, ?, ?, ?, ?)",
                    (r["log_date"], r["front"], r["status"], r.get("reason", ""), r.get("note", "")),
                )
            for r in payload["sessions"]:
                conn.execute(
                    "INSERT INTO sessions (log_date, front, minutes, note, created_at) VALUES (?, ?, ?, ?, ?)",
                    (r["log_date"], r["front"], r["minutes"], r.get("note", ""), r.get("created_at", "")),
                )
            for r in payload["tasks"]:
                conn.execute(
                    "INSERT INTO tasks (week_num, front, title, due_date, est_min, done, note) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        r["week_num"],
                        r["front"],
                        r["title"],
                        r["due_date"],
                        r.get("est_min", 20),
                        r.get("done", 0),
                        r.get("note", ""),
                    ),
                )
            for r in payload["improvements"]:
                conn.execute(
                    "INSERT INTO improvements (log_date, front, text, created_at) VALUES (?, ?, ?, ?)",
                    (r["log_date"], r["front"], r["text"], r.get("created_at", "")),
                )
            for r in payload["config"]:
                conn.execute(
                    "INSERT INTO config (key, value) VALUES (?, ?)",
                    (r["key"], r["value"]),
                )
        return True, "Respaldo restaurado correctamente."
    except Exception as exc:
        return False, f"Error al importar respaldo: {exc}"


# ---------------------------------------------------------------------------
# Inicialización y cabecera móvil
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title="Mis 3 Frentes",
    page_icon="🎯",
    layout="centered",
)

init_db()
targets = get_config("targets", DEFAULT_TARGETS)
skill_baselines = get_config("skill_baselines", DEFAULT_SKILL_BASELINES)
skill_rate = float(get_config("skill_rate", DEFAULT_SKILL_RATE))
today = today_lima()
current_week = max(1, min(TOTAL_WEEKS, week_num_for(today)))

st.markdown(
    """
    <style>
    .block-container {
        padding-top: 1.1rem;
        padding-bottom: 3rem;
        max-width: 720px;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

st.title("Mis 3 Frentes")
st.caption(
    f"{DIAS_LARGOS[today.weekday()]}, {today.day} {MESES_CORTOS[today.month - 1]} {today.year} "
    f"· Semana {current_week} de {TOTAL_WEEKS} · Plan 18 dic – 18 feb"
)

tab_hoy, tab_semana, tab_timer, tab_progreso, tab_ajustes = st.tabs(
    ["Hoy", "Semana", "Cronómetro", "Progreso", "Ajustes"]
)

# ---------------------------------------------------------------------------
# TAB 1: HOY
# ---------------------------------------------------------------------------
with tab_hoy:
    if today.weekday() == 6:
        st.info("Domingo de descanso. No cuenta para racha ni para faltas, pero puedes registrar avance opcional si te provoca.")

    heavy_mode = st.toggle(
        "Modo día pesado (regla mínima)",
        value=False,
        help="Ajusta la meta de minutos de hoy a tu mínimo sostenible para no romper constancia.",
    )

    done_count = 0
    total_target_min = 0
    total_done_min = 0.0
    front_snapshots = []

    for f in FRONTS:
        log = get_daily_log(today, f)
        mins_done = minutes_by_date_front(today, f)
        goal = targets[f]["min"] if heavy_mode else targets[f]["base"]
        total_target_min += goal
        total_done_min += mins_done
        if log["status"] in ("minimo", "base"):
            done_count += 1
        front_snapshots.append((f, log, mins_done, goal))

    remaining_fronts = 3 - done_count
    remaining_min = max(0, int(round(total_target_min - total_done_min)))
    streak = compute_streak(today)

    c1, c2, c3 = st.columns(3)
    c1.metric("Frentes que faltan", f"{remaining_fronts}/3")
    c2.metric("Minutos por cumplir", f"{remaining_min} min")
    c3.metric("Racha (lun–sáb)", f"{streak} d")

    st.progress(done_count / 3.0, text=f"Cumplimiento de hoy: {done_count} de 3 frentes")

    for f, log, mins_done, goal in front_snapshots:
        badge = STATUS_LABELS.get(log["status"], "Pendiente")
        with st.container(border=True):
            top_l, top_r = st.columns([3, 1.4])
            top_l.subheader(f)
            top_r.markdown(f"**{badge}**\n\n{mins_done:.0f} / {goal} min")

            if mins_done > 0 or goal > 0:
                st.progress(min(1.0, mins_done / max(1, goal)))

            b1, b2, b3, b4 = st.columns(4)
            if b1.button("Mínimo ✓", key=f"hoy_min_{f}"):
                upsert_daily_log(today, f, "minimo", "", log["note"])
                st.rerun()
            if b2.button("Base ✓", key=f"hoy_base_{f}"):
                upsert_daily_log(today, f, "base", "", log["note"])
                st.rerun()
            if b3.button("Pendiente", key=f"hoy_pen_{f}"):
                upsert_daily_log(today, f, "pendiente", "", log["note"])
                st.rerun()
            if b4.button("Faltó", key=f"hoy_fal_{f}"):
                upsert_daily_log(
                    today,
                    f,
                    "falto",
                    log["reason"] or "Sin especificar",
                    log["note"],
                )
                st.rerun()

            if log["status"] == "falto":
                idx = (
                    MISSED_REASONS.index(log["reason"])
                    if log["reason"] in MISSED_REASONS
                    else 0
                )
                reason = st.selectbox(
                    "Motivo (para detectar patrones sin culpa)",
                    MISSED_REASONS,
                    index=idx,
                    key=f"reason_{f}",
                )
                if reason != log["reason"]:
                    upsert_daily_log(today, f, "falto", reason, log["note"])

            with st.expander("Sumar minutos manuales o anotar avance"):
                with st.form(key=f"quick_log_{f}"):
                    add_min = st.number_input(
                        "Minutos realizados",
                        min_value=1,
                        max_value=240,
                        value=int(goal),
                        step=5,
                    )
                    note = st.text_input("Nota breve (opcional)", value=log["note"])
                    submitted = st.form_submit_button("Registrar sesión")
                    if submitted:
                        new_st = add_session(today, f, float(add_min), note, targets)
                        st.success(f"Guardado: +{add_min} min en {f} ({STATUS_LABELS[new_st]}).")
                        st.rerun()

# ---------------------------------------------------------------------------
# TAB 2: SEMANA
# ---------------------------------------------------------------------------
with tab_semana:
    w_selected = st.selectbox(
        "Semana del plan",
        list(range(1, TOTAL_WEEKS + 1)),
        index=current_week - 1,
        format_func=lambda w: f"Semana {w} ({fmt_date(week_bounds(w)[0])} – {fmt_date(week_bounds(w)[1])})",
    )

    # Panel de pendientes / faltas anteriores
    missed_days = find_missed_items(today)
    all_tasks = fetch_tasks()
    overdue_tasks = (
        all_tasks[(all_tasks["done"] == 0) & (all_tasks["due_date"] < today.isoformat())]
        if not all_tasks.empty
        else pd.DataFrame()
    )

    total_alerts = len(missed_days) + len(overdue_tasks)
    if total_alerts > 0:
        with st.expander(f"Algo faltó cumplir ({total_alerts} aviso/s)", expanded=True):
            if missed_days:
                st.caption("Días anteriores pendientes o marcados como faltó (puedes recuperarlos con mínimo o cerrarlos):")
                for item in missed_days[:12]:
                    mc1, mc2, mc3 = st.columns([2.8, 1.1, 1.0])
                    extra = f" · {item['reason']}" if item["reason"] else ""
                    mc1.write(
                        f"**{fmt_date(item['date'])}** — {item['front']} "
                        f"({STATUS_LABELS[item['status']]}{extra})"
                    )
                    if mc2.button("Mínimo ✓", key=f"rec_{item['iso']}_{item['front']}"):
                        upsert_daily_log(item["date"], item["front"], "minimo", "", "Recuperado")
                        st.rerun()
                    if mc3.button("Cerrar", key=f"cls_{item['iso']}_{item['front']}"):
                        upsert_daily_log(
                            item["date"],
                            item["front"],
                            "cerrado",
                            item["reason"],
                            "Cerrado sin recuperar",
                        )
                        st.rerun()

            if not overdue_tasks.empty:
                st.caption("Tareas semanales vencidas:")
                for _, row in overdue_tasks.iterrows():
                    tc1, tc2, tc3 = st.columns([2.8, 1.1, 1.0])
                    tc1.write(f"**{row['title']}** ({row['front']} · {row['due_date']})")
                    if tc2.button("Hecho ✓", key=f"ov_done_{row['id']}"):
                        with get_conn() as conn:
                            conn.execute("UPDATE tasks SET done = 1 WHERE id = ?", (int(row["id"]),))
                        st.rerun()
                    if tc3.button("Hoy", key=f"ov_mov_{row['id']}"):
                        with get_conn() as conn:
                            conn.execute(
                                "UPDATE tasks SET due_date = ?, week_num = ? WHERE id = ?",
                                (today.isoformat(), current_week, int(row["id"])),
                            )
                        st.rerun()
    else:
        st.success("Sin faltas ni tareas vencidas abiertas.")

    # Agregar nuevo pendiente
    with st.expander("Agregar pendiente a esta semana"):
        w_start, w_end = week_bounds(w_selected)
        default_due = today if w_start <= today <= w_end else w_start
        with st.form("add_task_form", clear_on_submit=True):
            t_front = st.selectbox("Frente", FRONTS)
            t_title = st.text_input("Pendiente concreto")
            t_c1, t_c2 = st.columns(2)
            t_due = t_c1.date_input("Fecha límite", value=default_due)
            t_est = t_c2.number_input("Tiempo estimado (min)", min_value=5, max_value=240, value=25, step=5)
            t_submit = st.form_submit_button("Guardar pendiente")
            if t_submit:
                if t_title.strip():
                    with get_conn() as conn:
                        conn.execute(
                            """
                            INSERT INTO tasks (week_num, front, title, due_date, est_min, done)
                            VALUES (?, ?, ?, ?, ?, 0)
                            """,
                            (w_selected, t_front, t_title.strip(), t_due.isoformat(), int(t_est)),
                        )
                    st.rerun()
                else:
                    st.warning("Escribe el título del pendiente.")

    # Filtros y lista semanal
    f_col1, f_col2 = st.columns(2)
    filter_front = f_col1.selectbox("Filtrar por frente", ["Todos"] + FRONTS)
    filter_status = f_col2.selectbox("Estado", ["Todos", "Pendientes", "Completados"])

    week_df = fetch_tasks(w_selected)
    if filter_front != "Todos" and not week_df.empty:
        week_df = week_df[week_df["front"] == filter_front]
    if filter_status == "Pendientes" and not week_df.empty:
        week_df = week_df[week_df["done"] == 0]
    elif filter_status == "Completados" and not week_df.empty:
        week_df = week_df[week_df["done"] == 1]

    if week_df.empty:
        st.info("No hay pendientes con ese filtro en esta semana.")
    else:
        for _, row in week_df.iterrows():
            tid = int(row["id"])
            is_done = bool(row["done"])
            due_d = date.fromisoformat(row["due_date"])
            overdue_tag = " · vencido" if (not is_done and due_d < today) else ""
            with st.container(border=True):
                lcol, mcol, rcol = st.columns([0.55, 3.6, 0.7])
                checked = lcol.checkbox(
                    "hecho",
                    value=is_done,
                    key=f"chk_task_{tid}",
                    label_visibility="collapsed",
                )
                if checked != is_done:
                    with get_conn() as conn:
                        conn.execute(
                            "UPDATE tasks SET done = ? WHERE id = ?",
                            (1 if checked else 0, tid),
                        )
                    st.rerun()

                title_md = f"~~{row['title']}~~" if is_done else f"**{row['title']}**"
                mcol.markdown(
                    f"{title_md}\n\n{row['front']} · {fmt_date(due_d)} · {row['est_min']} min{overdue_tag}"
                )
                if rcol.button("🗑️", key=f"del_task_{tid}"):
                    with get_conn() as conn:
                        conn.execute("DELETE FROM tasks WHERE id = ?", (tid,))
                    st.rerun()

# ---------------------------------------------------------------------------
# TAB 3: CRONÓMETRO
# ---------------------------------------------------------------------------
with tab_timer:
    ts = get_timer_state()
    running = bool(ts["running"])
    elapsed = float(ts["accumulated_sec"]) + (time.time() - float(ts["start_epoch"]) if running else 0.0)

    sel_front = st.selectbox(
        "Frente activo",
        FRONTS,
        index=FRONTS.index(ts["front"]) if ts["front"] in FRONTS else 0,
        disabled=running,
    )
    sel_mode_label = st.radio(
        "Modo",
        ["Cuenta regresiva", "Cronómetro libre"],
        index=0 if ts["mode"] == "countdown" else 1,
        horizontal=True,
        disabled=running,
    )
    sel_mode = "countdown" if sel_mode_label == "Cuenta regresiva" else "stopwatch"

    presets = [5, 10, 15, 20, 25, 40, 45]
    default_preset = int(ts["target_sec"] // 60) if int(ts["target_sec"] // 60) in presets else targets[sel_front]["base"]
    if sel_mode == "countdown":
        target_min = st.selectbox(
            "Duración objetivo (min)",
            sorted(set(presets + [targets[sel_front]["base"], targets[sel_front]["min"]])),
            index=sorted(set(presets + [targets[sel_front]["base"], targets[sel_front]["min"]])).index(default_preset)
            if default_preset in sorted(set(presets + [targets[sel_front]["base"], targets[sel_front]["min"]]))
            else 0,
            disabled=running,
        )
        target_sec = int(target_min * 60)
        display_sec = max(0.0, target_sec - elapsed)
        pct = min(1.0, elapsed / max(1, target_sec))
        label_clock = "Tiempo restante"
    else:
        target_sec = int(ts["target_sec"])
        display_sec = elapsed
        pct = min(1.0, elapsed / max(1, targets[sel_front]["base"] * 60))
        label_clock = "Tiempo transcurrido"

    with st.container(border=True):
        st.metric(label_clock, fmt_mmss(display_sec))
        st.progress(pct)
        if running:
            st.caption(
                f"En marcha ({ts['front']}). Puedes bloquear la pantalla del celular; "
                "al volver toca **Actualizar reloj** y el tiempo real seguirá exacto."
            )
            if sel_mode == "countdown" and elapsed >= target_sec:
                st.success("Completaste el tiempo objetivo. Toca **Finalizar y guardar**.")
        else:
            st.caption(f"Acumulado actual: {fmt_mmss(elapsed)}")

    tb1, tb2, tb3, tb4 = st.columns(4)
    if not running:
        start_lbl = "Reanudar" if elapsed > 0 else "Iniciar"
        if tb1.button(start_lbl):
            save_timer_state(sel_front, sel_mode, target_sec, 1, time.time(), elapsed)
            st.rerun()
    else:
        if tb1.button("Pausar"):
            save_timer_state(ts["front"], ts["mode"], ts["target_sec"], 0, 0.0, elapsed)
            st.rerun()

    if tb2.button("Actualizar"):
        st.rerun()

    if tb3.button("Reiniciar"):
        save_timer_state(sel_front, sel_mode, target_sec, 0, 0.0, 0.0)
        st.rerun()

    session_note = st.text_input("Nota de la sesión (opcional)", key="timer_note_input")
    if tb4.button("Guardar"):
        if elapsed < 30:
            st.warning("Registra al menos 30 segundos para guardar la sesión.")
        else:
            mins_real = max(1.0, round(elapsed / 60.0, 1))
            active_f = ts["front"] if running or ts["accumulated_sec"] > 0 else sel_front
            new_st = add_session(today, active_f, mins_real, session_note, targets)
            save_timer_state(active_f, sel_mode, target_sec, 0, 0.0, 0.0)
            st.success(f"Sesión guardada: {mins_real:.1f} min en {active_f} ({STATUS_LABELS[new_st]}).")
            st.rerun()

    st.subheader("Últimas sesiones registradas")
    sess_df = fetch_all_sessions()
    if sess_df.empty:
        st.info("Aún no hay sesiones cronometradas.")
    else:
        show_df = sess_df[["log_date", "front", "minutes", "note"]].head(12).rename(
            columns={"log_date": "Fecha", "front": "Frente", "minutes": "Min", "note": "Nota"}
        )
        st.dataframe(show_df, hide_index=True)

# ---------------------------------------------------------------------------
# TAB 4: PROGRESO
# ---------------------------------------------------------------------------
with tab_progreso:
    st.subheader("Evolución de tus 5 habilidades")
    skills_df = compute_skill_scores(skill_baselines, skill_rate)
    st.caption(
        f"Cada minuto registrado en sesiones suma {skill_rate:.3f} puntos repartidos entre las habilidades "
        "ligadas a ese frente (lento y realista, sin saltos ficticios)."
    )
    st.dataframe(skills_df, hide_index=True)
    chart_skills = skills_df.set_index("Habilidad")[["Inicial (%)", "Actual (%)"]]
    st.bar_chart(chart_skills)

    st.subheader("Minutos invertidos por frente (últimos 14 días)")
    sess_all = fetch_all_sessions()
    if sess_all.empty:
        st.info("Registra sesiones para ver tu gráfico de tiempo ejecutado.")
    else:
        cutoff = (today - timedelta(days=13)).isoformat()
        recent = sess_all[sess_all["log_date"] >= cutoff]
        if recent.empty:
            st.info("No hay sesiones en los últimos 14 días.")
        else:
            piv = recent.pivot_table(
                index="log_date", columns="front", values="minutes", aggfunc="sum", fill_value=0
            )
            st.bar_chart(piv)

    st.subheader("Matriz de cumplimiento semanal (Lun–Sáb)")
    mat_week = st.selectbox(
        "Ver semana",
        list(range(1, TOTAL_WEEKS + 1)),
        index=current_week - 1,
        key="prog_week_sel",
    )
    ws, _ = week_bounds(mat_week)
    logs_all = fetch_all_logs()
    status_lookup = {}
    if not logs_all.empty:
        for _, r in logs_all.iterrows():
            status_lookup[(r["log_date"], r["front"])] = r["status"]

    short_map = {
        "pendiente": "—",
        "minimo": "Min",
        "base": "Base",
        "falto": "Faltó",
        "cerrado": "Cerr.",
    }
    rows_mat = []
    for f in FRONTS:
        row_d = {"Frente": f}
        for i in range(6):  # Lunes a Sábado
            d = ws + timedelta(days=i)
            col_name = f"{DIAS_CORTOS[i]} {d.day}"
            if d < PLAN_START or d > PLAN_END:
                row_d[col_name] = "·"
            else:
                row_d[col_name] = short_map.get(status_lookup.get((d.isoformat(), f), "pendiente"), "—")
        rows_mat.append(row_d)
    st.dataframe(pd.DataFrame(rows_mat), hide_index=True)

    st.subheader("Motivos cuando algo faltó")
    if logs_all.empty or logs_all[logs_all["status"] == "falto"].empty:
        st.info("Sin faltas registradas por ahora.")
    else:
        falto_df = logs_all[logs_all["status"] == "falto"].copy()
        falto_df["reason"] = falto_df["reason"].replace("", "Sin especificar")
        rcount = falto_df.groupby("reason").size().reset_index(name="Veces")
        rcount = rcount.sort_values("Veces", ascending=False)
        st.dataframe(rcount.rename(columns={"reason": "Motivo"}), hide_index=True)

    st.subheader("Bitácora de mejoras")
    with st.form("add_imp_form", clear_on_submit=True):
        imp_front = st.selectbox("Frente de la mejora", FRONTS, key="imp_front")
        imp_text = st.text_input("¿Qué hiciste mejor o qué notaste hoy?")
        if st.form_submit_button("Guardar mejora"):
            if imp_text.strip():
                with get_conn() as conn:
                    conn.execute(
                        "INSERT INTO improvements (log_date, front, text, created_at) VALUES (?, ?, ?, ?)",
                        (
                            today.isoformat(),
                            imp_front,
                            imp_text.strip(),
                            datetime.now(LIMA_TZ).strftime("%Y-%m-%d %H:%M"),
                        ),
                    )
                st.rerun()

    imp_df = fetch_improvements()
    if imp_df.empty:
        st.info("Todavía no hay mejoras anotadas.")
    else:
        for _, r in imp_df.head(15).iterrows():
            st.markdown(f"- **{r['log_date']} · {r['front']}:** {r['text']}")

# ---------------------------------------------------------------------------
# TAB 5: AJUSTES Y RESPALDOS
# ---------------------------------------------------------------------------
with tab_ajustes:
    st.subheader("Metas diarias (minutos)")
    with st.form("targets_form"):
        new_targets = {}
        for f in FRONTS:
            tc1, tc2 = st.columns(2)
            base_v = tc1.number_input(
                f"{f} — Base",
                min_value=5,
                max_value=240,
                value=int(targets[f]["base"]),
                step=5,
            )
            min_v = tc2.number_input(
                f"{f} — Mínimo",
                min_value=1,
                max_value=120,
                value=int(targets[f]["min"]),
                step=5,
            )
            new_targets[f] = {"base": int(base_v), "min": int(min_v)}
        if st.form_submit_button("Guardar metas"):
            set_config("targets", new_targets)
            st.success("Metas actualizadas.")
            st.rerun()

    st.subheader("Nivel base de tus 5 habilidades")
    with st.form("skills_cfg_form"):
        new_baselines = {}
        for s in SKILLS:
            new_baselines[s] = st.number_input(
                f"{s} (%)",
                min_value=0.0,
                max_value=100.0,
                value=float(skill_baselines.get(s, 0.0)),
                step=1.0,
            )
        new_rate = st.number_input(
            "Puntos totales por minuto registrado",
            min_value=0.005,
            max_value=0.200,
            value=float(skill_rate),
            step=0.005,
            format="%.3f",
        )
        if st.form_submit_button("Guardar habilidades"):
            set_config("skill_baselines", new_baselines)
            set_config("skill_rate", float(new_rate))
            st.success("Habilidades actualizadas.")
            st.rerun()

    st.subheader("Respaldo y exportación")
    st.download_button(
        "Descargar respaldo JSON",
        data=export_backup_json().encode("utf-8"),
        file_name=f"mis_3_frentes_backup_{today.isoformat()}.json",
        mime="application/json",
    )

    sess_export = fetch_all_sessions()
    if not sess_export.empty:
        csv_bytes = sess_export.to_csv(index=False).encode("utf-8-sig")
        st.download_button(
            "Exportar sesiones CSV (Excel)",
            data=csv_bytes,
            file_name=f"sesiones_3_frentes_{today.isoformat()}.csv",
            mime="text/csv",
        )

    uploaded = st.file_uploader("Restaurar desde JSON", type=["json"])
    if uploaded is not None:
        if st.button("Aplicar respaldo"):
            ok, msg = import_backup_json(uploaded.read().decode("utf-8"))
            if ok:
                st.success(msg)
                st.rerun()
            else:
                st.error(msg)

    st.subheader("Reinicio completo")
    confirm_reset = st.checkbox("Confirmo que quiero borrar todos los registros y empezar de cero")
    if st.button("Borrar datos y reiniciar", disabled=not confirm_reset):
        if DB_PATH.exists():
            DB_PATH.unlink()
        init_db()
        st.success("Base de datos reiniciada.")
        st.rerun()
