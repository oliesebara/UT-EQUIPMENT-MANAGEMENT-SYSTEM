from flask import Flask, render_template, jsonify, request, redirect, url_for, flash, session, g
from datetime import datetime
import csv
import io
import sqlite3
import shutil
import os
import secrets
import hmac
from functools import wraps
from pathlib import Path

from dotenv import load_dotenv
from authlib.integrations.flask_client import OAuth

app = Flask(__name__)
load_dotenv()

app.secret_key = os.getenv("SECRET_KEY", "DEV-ONLY-CHANGE-ME-BEFORE-HOSTING")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE", "false").lower() == "true",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 8,
)

oauth = OAuth(app)
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
if GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET:
    oauth.register(
        name="google",
        client_id=GOOGLE_CLIENT_ID,
        client_secret=GOOGLE_CLIENT_SECRET,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )

def get_admin_emails():
    return {
        item.strip().lower()
        for item in os.getenv("ADMIN_EMAILS", "").split(",")
        if item.strip()
    }

def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = getattr(g, "current_user", None)
        if not user or user["role"] != "Admin" or user["status"] != "Approved":
            flash("Halaman ini hanya dapat diakses Admin.", "error")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)
    return wrapped


BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "ut_equipment_monitor.db"


# ==========================================
# DATABASE
# ==========================================

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_name TEXT NOT NULL,
                part_number TEXT,
                brand TEXT,
                image_url TEXT,
                original_price INTEGER,
                discount REAL,
                promo_price INTEGER,
                sold_count INTEGER,
                source_url TEXT,
                last_synced TEXT,
                UNIQUE(part_number, brand)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT,
                finished_at TEXT,
                status TEXT,
                products_found INTEGER DEFAULT 0,
                message TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                category TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'info',
                target_url TEXT,
                is_read INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_notifications_active_read
            ON notifications(is_active, is_read, created_at)
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_number TEXT NOT NULL UNIQUE,
                customer_name TEXT NOT NULL,
                part_number TEXT,
                part_name TEXT NOT NULL,
                quantity INTEGER NOT NULL DEFAULT 1 CHECK(quantity > 0),
                order_date TEXT NOT NULL,
                expected_date TEXT,
                status TEXT NOT NULL DEFAULT 'Pending'
                    CHECK(status IN ('Pending','Processed','Shipped','Completed','Cancelled')),
                notes TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_status_date ON orders(status, order_date)")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS promotions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                program_code TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                description TEXT,
                discount_label TEXT,
                target_part_number TEXT,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Draft'
                    CHECK(status IN ('Draft','Aktif','Selesai')),
                terms TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_promotions_dates
            ON promotions(start_date, end_date, status)
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_number TEXT NOT NULL UNIQUE,
                ticket_type TEXT NOT NULL CHECK(ticket_type IN ('Internal / IT Support','Equipment Support')),
                title TEXT NOT NULL, category TEXT NOT NULL,
                priority TEXT NOT NULL DEFAULT 'Medium' CHECK(priority IN ('Low','Medium','High','Critical')),
                description TEXT NOT NULL, reporter_name TEXT NOT NULL, reporter_contact TEXT,
                equipment_id INTEGER, assigned_to TEXT,
                status TEXT NOT NULL DEFAULT 'Open' CHECK(status IN ('Open','In Progress','Resolved','Closed')),
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL, resolved_at TEXT,
                FOREIGN KEY(equipment_id) REFERENCES equipment(id) ON DELETE SET NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ticket_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id INTEGER NOT NULL,
                author_name TEXT NOT NULL, comment TEXT NOT NULL, created_at TEXT NOT NULL,
                FOREIGN KEY(ticket_id) REFERENCES tickets(id) ON DELETE CASCADE
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ticket_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id INTEGER NOT NULL,
                action TEXT NOT NULL, old_value TEXT, new_value TEXT,
                changed_by TEXT NOT NULL, created_at TEXT NOT NULL,
                FOREIGN KEY(ticket_id) REFERENCES tickets(id) ON DELETE CASCADE
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tickets_status_created ON tickets(status, created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tickets_type_created ON tickets(ticket_type, created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ticket_comments_ticket ON ticket_comments(ticket_id, created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ticket_history_ticket ON ticket_history(ticket_id, created_at)")


        # MONTHLY KOMTRAX: laporan bulanan manual/simulasi per unit.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS monthly_komtrax (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                equipment_id INTEGER NOT NULL,
                report_month TEXT NOT NULL,
                operating_hours REAL NOT NULL DEFAULT 0 CHECK(operating_hours >= 0),
                idle_hours REAL NOT NULL DEFAULT 0 CHECK(idle_hours >= 0),
                fuel_consumption REAL NOT NULL DEFAULT 0 CHECK(fuel_consumption >= 0),
                notes TEXT,
                data_source TEXT NOT NULL DEFAULT 'Manual / Simulasi',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(equipment_id, report_month),
                FOREIGN KEY(equipment_id) REFERENCES equipment(id) ON DELETE CASCADE
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_monthly_komtrax_month ON monthly_komtrax(report_month)")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                google_sub TEXT UNIQUE,
                email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                full_name TEXT NOT NULL,
                profile_picture TEXT,
                role TEXT NOT NULL DEFAULT 'Viewer' CHECK(role IN ('Admin','Viewer')),
                status TEXT NOT NULL DEFAULT 'Pending' CHECK(status IN ('Pending','Approved','Rejected')),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_login_at TEXT
            )
        """)
        # Migrasi aman untuk tabel users versi lama (username/password_hash/is_active).
        user_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(users)").fetchall()
        }
        user_migrations = {
            "google_sub": "TEXT",
            "email": "TEXT",
            "profile_picture": "TEXT",
            "status": "TEXT NOT NULL DEFAULT 'Pending'",
            "updated_at": "TEXT",
            "last_login_at": "TEXT",
        }
        for column_name, column_type in user_migrations.items():
            if column_name not in user_columns:
                conn.execute(f'ALTER TABLE users ADD COLUMN "{column_name}" {column_type}')
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_unique
            ON users(email) WHERE email IS NOT NULL
        """)
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_users_google_sub_unique
            ON users(google_sub) WHERE google_sub IS NOT NULL
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_users_status_role ON users(status, role)")



# ==========================================
# DASHBOARD SUMMARY
# ==========================================

def get_dashboard_summary():
    with get_db() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM equipment"
        ).fetchone()[0]

        operating = conn.execute(
            "SELECT COUNT(*) FROM equipment WHERE status = 'Operational'"
        ).fetchone()[0]

        maintenance = conn.execute(
            "SELECT COUNT(*) FROM equipment WHERE status = 'Maintenance'"
        ).fetchone()[0]

        inactive = conn.execute(
            "SELECT COUNT(*) FROM equipment WHERE status = 'Inactive'"
        ).fetchone()[0]

    return {
        "total_units": total,
        "operating": operating,
        "maintenance": maintenance,
        "inactive": inactive
    }


ACTIVITIES = [
    {
        "icon": "wrench",
        "title": "Jadwal servis unit UT-EX-102",
        "detail": "Perawatan berkala (500 jam)",
        "time": "10 menit yang lalu"
    },
    {
        "icon": "package",
        "title": "Pesanan suku cadang #PO-7845",
        "detail": "Status: Dalam proses",
        "time": "32 menit yang lalu"
    },
    {
        "icon": "headset",
        "title": "Tiket layanan #TCK-1923",
        "detail": "Permintaan mekanik di site Cakung",
        "time": "1 jam yang lalu"
    },
]


# ==========================================
# EQUIPMENT HELPER
# ==========================================

VALID_STATUSES = [
    "Operational",
    "Maintenance",
    "Inactive"
]


def validate_equipment_form():
    unit_code = request.form.get("unit_code", "").strip()
    unit_name = request.form.get("unit_name", "").strip()
    brand = request.form.get("brand", "").strip()
    model = request.form.get("model", "").strip()
    serial_number = request.form.get("serial_number", "").strip()
    location = request.form.get("location", "").strip()
    status = request.form.get("status", "Operational").strip()
    condition_notes = request.form.get("condition_notes", "").strip()

    if not unit_code or not unit_name:
        return None, "Kode unit dan nama unit wajib diisi."

    if status not in VALID_STATUSES:
        return None, "Status unit tidak valid."

    try:
        operating_hours = float(
            request.form.get("operating_hours", "0").strip() or 0
        )

        if operating_hours < 0:
            return None, "Operating hours tidak boleh negatif."

    except ValueError:
        return None, "Operating hours harus berupa angka."

    data = {
        "unit_code": unit_code,
        "unit_name": unit_name,
        "brand": brand,
        "model": model,
        "serial_number": serial_number,
        "location": location,
        "operating_hours": operating_hours,
        "status": status,
        "condition_notes": condition_notes
    }

    return data, None


# ==========================================
# DASHBOARD
# ==========================================


# ==========================================
# GOOGLE LOGIN / REGISTRATION & USER APPROVAL
# ==========================================
PUBLIC_ENDPOINTS = {
    "login", "register", "google_login", "google_callback",
    "auth_pending", "auth_rejected", "logout", "static"
}

@app.before_request
def enforce_login_and_load_user():
    g.current_user = None
    if request.endpoint in PUBLIC_ENDPOINTS or request.endpoint is None:
        return
    user_id = session.get("user_id")
    if not user_id:
        return redirect(url_for("login", next=request.path))
    with get_db() as conn:
        user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not user:
        session.clear()
        return redirect(url_for("login"))
    g.current_user = user
    if user["status"] == "Pending" and request.endpoint != "auth_pending":
        return redirect(url_for("auth_pending"))
    if user["status"] == "Rejected" and request.endpoint != "auth_rejected":
        return redirect(url_for("auth_rejected"))


@app.context_processor
def inject_logged_in_user():
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_urlsafe(32)
    return {
        "current_user": getattr(g, "current_user", None),
        "csrf_token": session["_csrf_token"]
    }

def valid_admin_csrf():
    supplied = request.form.get("csrf_token", "")
    expected = session.get("_csrf_token", "")
    return bool(expected and supplied and hmac.compare_digest(supplied, expected))


@app.route("/login")
def login():
    if session.get("user_id"):
        return redirect(url_for("dashboard"))
    return render_template(
        "auth_login.html",
        google_ready=bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)
    )


@app.route("/register")
def register():
    return render_template(
        "auth_register.html",
        google_ready=bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)
    )


@app.route("/auth/google")
def google_login():
    if not (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET):
        flash("Google OAuth belum dikonfigurasi. Isi GOOGLE_CLIENT_ID dan GOOGLE_CLIENT_SECRET di file .env.", "error")
        return redirect(url_for("login"))
    session["auth_flow"] = request.args.get("flow", "login")
    redirect_uri = url_for("google_callback", _external=True)
    return oauth.google.authorize_redirect(redirect_uri)


@app.route("/auth/google/callback")
def google_callback():
    if not (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET):
        return redirect(url_for("login"))
    try:
        token = oauth.google.authorize_access_token()
        user_info = token.get("userinfo")
        if not user_info:
            user_info = oauth.google.get("userinfo").json()

        email = (user_info.get("email") or "").strip().lower()
        google_sub = user_info.get("sub")
        email_verified = user_info.get("email_verified") is True
        full_name = (user_info.get("name") or email.split("@")[0]).strip()
        picture = user_info.get("picture")

        if not email or not google_sub or not email_verified:
            flash("Google tidak memberikan email terverifikasi. Login dibatalkan.", "error")
            return redirect(url_for("login"))

        now = datetime.now().isoformat(timespec="seconds")
        admin_email = email in get_admin_emails()
        with get_db() as conn:
            existing = conn.execute(
                "SELECT * FROM users WHERE email=? COLLATE NOCASE", (email,)
            ).fetchone()

            table_columns = {
                row["name"]: row
                for row in conn.execute("PRAGMA table_info(users)").fetchall()
            }
            if existing:
                role = "Admin" if admin_email else existing["role"]
                status = "Approved" if admin_email else existing["status"]
                updates = {
                    "google_sub": google_sub, "full_name": full_name,
                    "profile_picture": picture, "role": role, "status": status,
                    "updated_at": now, "last_login_at": now,
                    "is_active": 1 if status == "Approved" else 0,
                }
                set_parts, values = [], []
                for column, value in updates.items():
                    if column in table_columns:
                        set_parts.append(f'"{column}"=?')
                        values.append(value)
                values.append(existing["id"])
                conn.execute(
                    f'UPDATE users SET {", ".join(set_parts)} WHERE id=?', values
                )
                user_id = existing["id"]
            else:
                role = "Admin" if admin_email else "Viewer"
                status = "Approved" if admin_email else "Pending"
                insert_values = {
                    "google_sub": google_sub, "email": email, "full_name": full_name,
                    "profile_picture": picture, "role": role, "status": status,
                    "created_at": now, "updated_at": now, "last_login_at": now,
                    # Kolom ini diperlukan hanya oleh skema users versi lama.
                    "username": email, "password_hash": "GOOGLE_OAUTH_ONLY",
                    "is_active": 1 if status == "Approved" else 0,
                }
                insert_columns = [c for c in insert_values if c in table_columns]
                placeholders = ",".join("?" for _ in insert_columns)
                columns_sql = ",".join(f'"{c}"' for c in insert_columns)
                values = [insert_values[c] for c in insert_columns]
                cur = conn.execute(
                    f"INSERT INTO users ({columns_sql}) VALUES ({placeholders})", values
                )
                user_id = cur.lastrowid

            user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()

        session.clear()
        session["user_id"] = user_id
        session.permanent = True

        if user["status"] == "Pending":
            return redirect(url_for("auth_pending"))
        if user["status"] == "Rejected":
            return redirect(url_for("auth_rejected"))
        return redirect(url_for("dashboard"))

    except Exception:
        app.logger.exception("Google OAuth callback failed")
        flash("Login Google gagal. Periksa konfigurasi OAuth dan coba kembali.", "error")
        return redirect(url_for("login"))


@app.route("/auth/pending")
def auth_pending():
    user_id = session.get("user_id")
    if not user_id:
        return redirect(url_for("login"))
    with get_db() as conn:
        user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not user:
        session.clear()
        return redirect(url_for("login"))
    if user["status"] == "Approved":
        return redirect(url_for("dashboard"))
    if user["status"] == "Rejected":
        return redirect(url_for("auth_rejected"))
    return render_template("auth_pending.html", user=user)


@app.route("/auth/rejected")
def auth_rejected():
    user_id = session.get("user_id")
    if not user_id:
        return redirect(url_for("login"))
    with get_db() as conn:
        user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    return render_template("auth_rejected.html", user=user)


@app.route("/logout")
def logout():
    session.clear()
    flash("Kamu berhasil keluar dari BARA INDUSTRIES.", "success")
    return redirect(url_for("login"))


@app.route("/admin/users")
@admin_required
def admin_users():
    with get_db() as conn:
        pending_users = conn.execute(
            "SELECT * FROM users WHERE status='Pending' ORDER BY created_at"
        ).fetchall()
        approved_users = conn.execute(
            "SELECT * FROM users WHERE status='Approved' ORDER BY role DESC, full_name"
        ).fetchall()
        rejected_users = conn.execute(
            "SELECT * FROM users WHERE status='Rejected' ORDER BY updated_at DESC"
        ).fetchall()
    return render_template(
        "admin_users.html",
        pending_users=pending_users,
        approved_users=approved_users,
        rejected_users=rejected_users
    )


@app.route("/admin/users/<int:user_id>/decision", methods=["POST"])
@admin_required
def admin_user_decision(user_id):
    if not valid_admin_csrf():
        flash("Permintaan tidak valid atau sesi formulir kedaluwarsa. Muat ulang halaman.", "error")
        return redirect(url_for("admin_users"))
    action = request.form.get("action", "")
    if action not in {"approve", "reject"}:
        flash("Tindakan tidak valid.", "error")
        return redirect(url_for("admin_users"))
    with get_db() as conn:
        target = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not target:
            flash("Akun tidak ditemukan.", "error")
            return redirect(url_for("admin_users"))
        if target["id"] == g.current_user["id"] and action == "reject":
            flash("Admin tidak dapat menolak akunnya sendiri.", "error")
            return redirect(url_for("admin_users"))
        status = "Approved" if action == "approve" else "Rejected"
        role = "Viewer" if action == "approve" else target["role"]
        user_columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "is_active" in user_columns:
            conn.execute(
                "UPDATE users SET status=?,role=?,updated_at=?,is_active=? WHERE id=?",
                (status,role,datetime.now().isoformat(timespec="seconds"),
                 1 if status == "Approved" else 0,user_id)
            )
        else:
            conn.execute(
                "UPDATE users SET status=?,role=?,updated_at=? WHERE id=?",
                (status,role,datetime.now().isoformat(timespec="seconds"),user_id)
            )
    flash("Akun berhasil disetujui." if action == "approve" else "Pendaftaran akun ditolak.", "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<int:user_id>/role", methods=["POST"])
@admin_required
def admin_user_role(user_id):
    if not valid_admin_csrf():
        flash("Permintaan tidak valid atau sesi formulir kedaluwarsa. Muat ulang halaman.", "error")
        return redirect(url_for("admin_users"))
    role = request.form.get("role", "")
    if role not in {"Admin", "Viewer"}:
        flash("Role tidak valid.", "error")
        return redirect(url_for("admin_users"))
    with get_db() as conn:
        target = conn.execute("SELECT id FROM users WHERE id=? AND status='Approved'", (user_id,)).fetchone()
        if not target:
            flash("Akun aktif tidak ditemukan.", "error")
            return redirect(url_for("admin_users"))
        conn.execute(
            "UPDATE users SET role=?,updated_at=? WHERE id=?",
            (role,datetime.now().isoformat(timespec="seconds"),user_id)
        )
    flash("Role pengguna berhasil diperbarui.", "success")
    return redirect(url_for("admin_users"))


# ==========================================
# DELETE VIEWER ACCOUNT
# ==========================================

@app.route("/admin/users/<int:user_id>/delete", methods=["POST"])
@admin_required
def admin_user_delete(user_id):
    if not valid_admin_csrf():
        flash("Permintaan tidak valid atau sesi formulir kedaluwarsa. Muat ulang halaman.", "error")
        return redirect(url_for("admin_users"))

    with get_db() as conn:
        target = conn.execute(
            "SELECT * FROM users WHERE id = ?", (user_id,)
        ).fetchone()

        if not target:
            flash("Akun pengguna tidak ditemukan.", "error")
            return redirect(url_for("admin_users"))

        if target["role"] != "Viewer":
            flash("Hanya akun Viewer yang dapat dihapus melalui fitur ini.", "error")
            return redirect(url_for("admin_users"))

        if target["id"] == g.current_user["id"]:
            flash("Kamu tidak dapat menghapus akun sendiri.", "error")
            return redirect(url_for("admin_users"))

        deleted_name = target["full_name"]
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))

    flash(f"Akun Viewer {deleted_name} berhasil dihapus.", "success")
    return redirect(url_for("admin_users"))


def get_dashboard_analytics():
    today = datetime.now().date()
    with get_db() as conn:
        spare = {
            "total": conn.execute("SELECT COUNT(*) FROM spare_parts").fetchone()[0],
            "low": conn.execute("SELECT COUNT(*) FROM spare_parts WHERE stock_quantity>0 AND stock_quantity<=minimum_stock").fetchone()[0],
            "out": conn.execute("SELECT COUNT(*) FROM spare_parts WHERE stock_quantity<=0").fetchone()[0],
        }
        tickets = {
            "total": conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0],
            "open": conn.execute("SELECT COUNT(*) FROM tickets WHERE status='Open'").fetchone()[0],
            "progress": conn.execute("SELECT COUNT(*) FROM tickets WHERE status='In Progress'").fetchone()[0],
        }
        orders = {
            "total": conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
            "pending": conn.execute("SELECT COUNT(*) FROM orders WHERE status='Pending'").fetchone()[0],
            "processing": conn.execute("SELECT COUNT(*) FROM orders WHERE status IN ('Processed','Shipped')").fetchone()[0],
        }
        promotions = {
            "total": conn.execute("SELECT COUNT(*) FROM promotions").fetchone()[0],
            "active": conn.execute("SELECT COUNT(*) FROM promotions WHERE status='Aktif' AND start_date<=? AND end_date>=?",
                                  (today.isoformat(), today.isoformat())).fetchone()[0],
        }
        reminder_rows = conn.execute("""
            SELECT scheduled_date FROM maintenance_schedules
            WHERE status IN ('Scheduled','In Progress')
        """).fetchall()
        monthly_rows = conn.execute("""
            SELECT report_month, ROUND(SUM(operating_hours),1) AS operating,
                   ROUND(SUM(idle_hours),1) AS idle
            FROM monthly_komtrax
            GROUP BY report_month ORDER BY report_month DESC LIMIT 6
        """).fetchall()

    reminders = {"overdue": 0, "today": 0, "soon": 0}
    for row in reminder_rows:
        try:
            due = datetime.strptime(row["scheduled_date"], "%Y-%m-%d").date()
        except (TypeError, ValueError):
            continue
        days = (due - today).days
        if days < 0: reminders["overdue"] += 1
        elif days == 0: reminders["today"] += 1
        elif days <= 7: reminders["soon"] += 1

    monthly_rows = list(reversed(monthly_rows))
    return {
        "spare": spare, "tickets": tickets, "orders": orders,
        "promotions": promotions, "reminders": reminders,
        "monthly": {
            "labels": [r["report_month"] for r in monthly_rows],
            "operating": [float(r["operating"] or 0) for r in monthly_rows],
            "idle": [float(r["idle"] or 0) for r in monthly_rows],
        }
    }


@app.route("/")
def dashboard():
    today = datetime.now().strftime("%A, %d %B %Y")
    summary = get_dashboard_summary()
    analytics = get_dashboard_analytics()

    activities = []
    with get_db() as conn:
        for row in conn.execute("""
            SELECT ticket_number AS code, title AS detail, status, created_at AS stamp,
                   'headset' AS icon FROM tickets ORDER BY id DESC LIMIT 3
        """).fetchall():
            activities.append({"icon": row["icon"], "title": f"Tiket {row['code']}",
                               "detail": f"{row['detail']} · {row['status']}", "time": row["stamp"] or ""})
        for row in conn.execute("""
            SELECT order_number AS code, part_name AS detail, status, created_at AS stamp
            FROM orders ORDER BY id DESC LIMIT 3
        """).fetchall():
            activities.append({"icon": "package", "title": f"Order {row['code']}",
                               "detail": f"{row['detail']} · {row['status']}", "time": row["stamp"] or ""})
        for row in conn.execute("""
            SELECT ms.maintenance_type AS detail, e.unit_code AS code,
                   ms.status, ms.scheduled_date AS stamp
            FROM maintenance_schedules ms JOIN equipment e ON e.id=ms.equipment_id
            ORDER BY ms.id DESC LIMIT 3
        """).fetchall():
            activities.append({"icon": "wrench", "title": f"{row['detail']} · {row['code']}",
                               "detail": f"Jadwal {row['stamp']} · {row['status']}", "time": row["stamp"] or ""})
    activities.sort(key=lambda x: x["time"], reverse=True)

    return render_template("dashboard.html", summary=summary,
                           analytics=analytics, activities=activities[:6], today=today)


# ==========================================
# EQUIPMENT MONITORING
# ==========================================

@app.route("/equipment")
def equipment():
    q = request.args.get("q", "").strip()
    status = request.args.get("status", "").strip()

    sql = "SELECT * FROM equipment WHERE 1=1"
    params = []

    if q:
        sql += """
            AND (
                unit_code LIKE ?
                OR unit_name LIKE ?
                OR brand LIKE ?
                OR model LIKE ?
                OR serial_number LIKE ?
            )
        """

        search = f"%{q}%"
        params.extend([search, search, search, search, search])

    if status in VALID_STATUSES:
        sql += " AND status = ?"
        params.append(status)
    elif status:
        status = ""

    sql += " ORDER BY updated_at DESC, unit_code ASC"

    with get_db() as conn:
        equipment_list = conn.execute(
            sql, params
        ).fetchall()

    summary = get_dashboard_summary()

    return render_template(
        "equipment.html",
        equipment_list=equipment_list,
        summary=summary,
        q=q,
        status=status
    )


# ==========================================
# IMPORT EQUIPMENT CSV (ADMIN ONLY)
# ==========================================

@app.route("/equipment/import", methods=["POST"])
@admin_required
def equipment_import():
    if not valid_admin_csrf():
        flash("Permintaan tidak valid atau sesi formulir kedaluwarsa. Muat ulang halaman.", "error")
        return redirect(url_for("equipment"))

    uploaded_file = request.files.get("csv_file")
    if not uploaded_file or not uploaded_file.filename:
        flash("Pilih file CSV terlebih dahulu.", "error")
        return redirect(url_for("equipment"))

    if not uploaded_file.filename.lower().endswith(".csv"):
        flash("Format file harus CSV.", "error")
        return redirect(url_for("equipment"))

    raw_content = uploaded_file.read(5 * 1024 * 1024 + 1)
    if len(raw_content) > 5 * 1024 * 1024:
        flash("Ukuran file maksimal 5 MB.", "error")
        return redirect(url_for("equipment"))

    required_columns = [
        "unit_code", "unit_name", "brand", "model", "serial_number",
        "location", "operating_hours", "status", "condition_notes",
        "created_at", "updated_at"
    ]

    try:
        text_content = raw_content.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text_content))
        if not reader.fieldnames or any(col not in reader.fieldnames for col in required_columns):
            flash("Kolom CSV tidak sesuai. Gunakan template CSV Equipment yang disediakan.", "error")
            return redirect(url_for("equipment"))

        rows = []
        seen_codes = set()
        skipped_in_file = 0
        for row_number, row in enumerate(reader, start=2):
            unit_code = (row.get("unit_code") or "").strip()
            unit_name = (row.get("unit_name") or "").strip()
            if not unit_code or not unit_name:
                raise ValueError(f"Baris {row_number}: unit_code dan unit_name wajib diisi.")

            if unit_code in seen_codes:
                skipped_in_file += 1
                continue
            seen_codes.add(unit_code)

            status = (row.get("status") or "Operational").strip()
            if status not in VALID_STATUSES:
                raise ValueError(f"Baris {row_number}: status '{status}' tidak valid.")

            try:
                operating_hours = float((row.get("operating_hours") or "0").strip() or 0)
            except ValueError:
                raise ValueError(f"Baris {row_number}: operating_hours harus berupa angka.")
            if operating_hours < 0:
                raise ValueError(f"Baris {row_number}: operating_hours tidak boleh negatif.")

            now = datetime.now().isoformat(timespec="seconds")
            rows.append((
                unit_code, unit_name,
                (row.get("brand") or "").strip(),
                (row.get("model") or "").strip(),
                (row.get("serial_number") or "").strip(),
                (row.get("location") or "").strip(),
                operating_hours, status,
                (row.get("condition_notes") or "").strip(),
                (row.get("created_at") or "").strip() or now,
                (row.get("updated_at") or "").strip() or now
            ))

        if not rows:
            flash("File CSV tidak berisi data equipment.", "warning")
            return redirect(url_for("equipment"))

        inserted = 0
        skipped_existing = 0
        with get_db() as conn:
            existing_codes = {
                item["unit_code"] for item in conn.execute("SELECT unit_code FROM equipment").fetchall()
            }
            for values in rows:
                if values[0] in existing_codes:
                    skipped_existing += 1
                    continue
                try:
                    conn.execute("""
                        INSERT INTO equipment (
                            unit_code, unit_name, brand, model, serial_number, location,
                            operating_hours, status, condition_notes, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, values)
                    inserted += 1
                    existing_codes.add(values[0])
                except sqlite3.IntegrityError:
                    skipped_existing += 1

        flash(
            f"Import selesai: {inserted} unit berhasil ditambahkan, "
            f"{skipped_existing + skipped_in_file} data duplikat dilewati.",
            "success"
        )
    except (UnicodeDecodeError, csv.Error, ValueError) as exc:
        flash(f"Import dibatalkan: {exc}", "error")
    except sqlite3.Error:
        app.logger.exception("Equipment CSV import failed")
        flash("Import gagal karena terjadi kesalahan database. Tidak ada perubahan yang dapat dipastikan.", "error")

    return redirect(url_for("equipment"))


# ==========================================
# ADD EQUIPMENT
# ==========================================

@app.route("/equipment/create", methods=["GET", "POST"])
@admin_required
def equipment_create():

    if request.method == "POST":
        data, error = validate_equipment_form()

        if error:
            flash(error, "error")

            return render_template(
                "equipment_form.html",
                unit=request.form,
                form_title="Tambah Equipment",
                submit_label="Simpan Unit"
            )

        now = datetime.now().isoformat(timespec="seconds")

        try:
            with get_db() as conn:
                conn.execute("""
                    INSERT INTO equipment (
                        unit_code,
                        unit_name,
                        brand,
                        model,
                        serial_number,
                        location,
                        operating_hours,
                        status,
                        condition_notes,
                        created_at,
                        updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    data["unit_code"],
                    data["unit_name"],
                    data["brand"],
                    data["model"],
                    data["serial_number"],
                    data["location"],
                    data["operating_hours"],
                    data["status"],
                    data["condition_notes"],
                    now,
                    now
                ))

            flash(
                "Equipment berhasil ditambahkan.",
                "success"
            )

            return redirect(url_for("equipment"))

        except sqlite3.IntegrityError:
            flash(
                "Kode unit sudah digunakan. Gunakan kode unit lain.",
                "error"
            )

            return render_template(
                "equipment_form.html",
                unit=request.form,
                form_title="Tambah Equipment",
                submit_label="Simpan Unit"
            )

    return render_template(
        "equipment_form.html",
        unit={},
        form_title="Tambah Equipment",
        submit_label="Simpan Unit"
    )


# ==========================================
# EDIT EQUIPMENT
# ==========================================

@app.route("/equipment/edit/<int:equipment_id>", methods=["GET", "POST"])
@admin_required
def equipment_edit(equipment_id):

    with get_db() as conn:
        unit = conn.execute(
            "SELECT * FROM equipment WHERE id = ?",
            (equipment_id,)
        ).fetchone()

    if not unit:
        flash("Equipment tidak ditemukan.", "error")
        return redirect(url_for("equipment"))

    if request.method == "POST":
        data, error = validate_equipment_form()

        if error:
            flash(error, "error")

            return render_template(
                "equipment_form.html",
                unit=request.form,
                form_title="Edit Equipment",
                submit_label="Simpan Perubahan"
            )

        now = datetime.now().isoformat(timespec="seconds")

        try:
            with get_db() as conn:
                conn.execute("""
                    UPDATE equipment
                    SET
                        unit_code = ?,
                        unit_name = ?,
                        brand = ?,
                        model = ?,
                        serial_number = ?,
                        location = ?,
                        operating_hours = ?,
                        status = ?,
                        condition_notes = ?,
                        updated_at = ?
                    WHERE id = ?
                """, (
                    data["unit_code"],
                    data["unit_name"],
                    data["brand"],
                    data["model"],
                    data["serial_number"],
                    data["location"],
                    data["operating_hours"],
                    data["status"],
                    data["condition_notes"],
                    now,
                    equipment_id
                ))

            flash(
                "Data equipment berhasil diperbarui.",
                "success"
            )

            return redirect(url_for("equipment"))

        except sqlite3.IntegrityError:
            flash(
                "Kode unit sudah digunakan oleh unit lain.",
                "error"
            )

            return render_template(
                "equipment_form.html",
                unit=request.form,
                form_title="Edit Equipment",
                submit_label="Simpan Perubahan"
            )

    return render_template(
        "equipment_form.html",
        unit=dict(unit),
        form_title="Edit Equipment",
        submit_label="Simpan Perubahan"
    )


# ==========================================
# DELETE EQUIPMENT
# ==========================================

@app.route("/equipment/delete/<int:equipment_id>", methods=["POST"])
@admin_required
def equipment_delete(equipment_id):

    with get_db() as conn:
        unit = conn.execute(
            "SELECT * FROM equipment WHERE id = ?",
            (equipment_id,)
        ).fetchone()

        if not unit:
            flash("Equipment tidak ditemukan.", "error")
            return redirect(url_for("equipment"))

        schedule_count = conn.execute("""
            SELECT COUNT(*)
            FROM maintenance_schedules
            WHERE equipment_id = ?
        """, (equipment_id,)).fetchone()[0]

        history_count = conn.execute("""
            SELECT COUNT(*)
            FROM maintenance_history
            WHERE equipment_id = ?
        """, (equipment_id,)).fetchone()[0]

        if schedule_count > 0 or history_count > 0:
            flash(
                "Unit tidak dapat dihapus karena masih memiliki "
                "jadwal atau riwayat maintenance.",
                "error"
            )

            return redirect(url_for("equipment"))

        conn.execute(
            "DELETE FROM equipment WHERE id = ?",
            (equipment_id,)
        )

    flash("Equipment berhasil dihapus.", "success")
    return redirect(url_for("equipment"))


# ==========================================
# EQUIPMENT DETAIL
# ==========================================

@app.route("/equipment/detail/<int:equipment_id>")
def equipment_detail(equipment_id):

    with get_db() as conn:

        unit = conn.execute(
            "SELECT * FROM equipment WHERE id = ?",
            (equipment_id,)
        ).fetchone()

        if not unit:
            flash("Equipment tidak ditemukan.", "error")
            return redirect(url_for("equipment"))

        maintenance_history = conn.execute("""
            SELECT *
            FROM maintenance_history
            WHERE equipment_id = ?
            ORDER BY maintenance_date DESC, id DESC
        """, (equipment_id,)).fetchall()

        maintenance_schedules = conn.execute("""
            SELECT *
            FROM maintenance_schedules
            WHERE equipment_id = ?
            ORDER BY scheduled_date DESC, id DESC
        """, (equipment_id,)).fetchall()

    return render_template(
        "equipment_detail.html",
        unit=dict(unit),
        maintenance_history=maintenance_history,
        maintenance_schedules=maintenance_schedules
    )


# ==========================================
# MAINTENANCE MANAGEMENT
# ==========================================

MAINTENANCE_STATUSES = ["Scheduled", "In Progress", "Completed", "Cancelled"]


def validate_maintenance_form():
    equipment_id = request.form.get("equipment_id", "").strip()
    maintenance_type = request.form.get("maintenance_type", "").strip()
    scheduled_date = request.form.get("scheduled_date", "").strip()
    description = request.form.get("description", "").strip()
    status = request.form.get("status", "Scheduled").strip()

    if not equipment_id or not equipment_id.isdigit():
        return None, "Pilih equipment terlebih dahulu."
    if not maintenance_type:
        return None, "Jenis maintenance wajib diisi."
    if not scheduled_date:
        return None, "Tanggal maintenance wajib diisi."
    try:
        datetime.strptime(scheduled_date, "%Y-%m-%d")
    except ValueError:
        return None, "Format tanggal maintenance tidak valid."
    if status not in MAINTENANCE_STATUSES:
        return None, "Status maintenance tidak valid."

    return {
        "equipment_id": int(equipment_id),
        "maintenance_type": maintenance_type,
        "scheduled_date": scheduled_date,
        "description": description,
        "status": status,
    }, None


@app.route("/maintenance")
def maintenance():
    q = request.args.get("q", "").strip()
    status = request.args.get("status", "").strip()

    sql = """SELECT ms.*, e.unit_code, e.unit_name, e.brand, e.model
             FROM maintenance_schedules ms
             JOIN equipment e ON e.id = ms.equipment_id
             WHERE 1=1"""
    params = []

    if q:
        like = f"%{q}%"
        sql += """ AND (e.unit_code LIKE ? OR e.unit_name LIKE ?
                    OR ms.maintenance_type LIKE ? OR ms.description LIKE ?)"""
        params.extend([like, like, like, like])

    if status in MAINTENANCE_STATUSES:
        sql += " AND ms.status = ?"
        params.append(status)
    elif status:
        status = ""

    sql += " ORDER BY ms.scheduled_date DESC, ms.id DESC"

    with get_db() as conn:
        schedules = conn.execute(sql, params).fetchall()
        equipment_options = conn.execute(
            "SELECT id, unit_code, unit_name FROM equipment ORDER BY unit_code"
        ).fetchall()
        summary = {
            "total": conn.execute("SELECT COUNT(*) FROM maintenance_schedules").fetchone()[0],
            "scheduled": conn.execute("SELECT COUNT(*) FROM maintenance_schedules WHERE status = 'Scheduled'").fetchone()[0],
            "in_progress": conn.execute("SELECT COUNT(*) FROM maintenance_schedules WHERE status = 'In Progress'").fetchone()[0],
            "completed": conn.execute("SELECT COUNT(*) FROM maintenance_schedules WHERE status = 'Completed'").fetchone()[0],
        }

    return render_template(
        "maintenance.html", schedules=schedules, equipment_options=equipment_options,
        summary=summary, q=q, status=status, statuses=MAINTENANCE_STATUSES
    )


@app.route("/maintenance/create", methods=["GET", "POST"])
def maintenance_create():
    with get_db() as conn:
        equipment_options = conn.execute(
            "SELECT id, unit_code, unit_name FROM equipment ORDER BY unit_code"
        ).fetchall()

    if request.method == "POST":
        data, error = validate_maintenance_form()
        if not error:
            with get_db() as conn:
                exists = conn.execute(
                    "SELECT id FROM equipment WHERE id = ?", (data["equipment_id"],)
                ).fetchone()
                if not exists:
                    error = "Equipment yang dipilih tidak ditemukan."
                else:
                    conn.execute("""INSERT INTO maintenance_schedules
                        (equipment_id, maintenance_type, scheduled_date, description, status, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)""", (
                        data["equipment_id"], data["maintenance_type"], data["scheduled_date"],
                        data["description"], data["status"], datetime.now().isoformat(timespec="seconds")
                    ))
            if not error:
                flash("Jadwal maintenance berhasil ditambahkan.", "success")
                return redirect(url_for("maintenance"))

        flash(error, "error")
        return render_template("maintenance_form.html", schedule=request.form,
                               equipment_options=equipment_options, statuses=MAINTENANCE_STATUSES,
                               form_title="Tambah Jadwal Maintenance", submit_label="Simpan Jadwal")

    return render_template("maintenance_form.html", schedule={}, equipment_options=equipment_options,
                           statuses=MAINTENANCE_STATUSES, form_title="Tambah Jadwal Maintenance",
                           submit_label="Simpan Jadwal")


@app.route("/maintenance/edit/<int:schedule_id>", methods=["GET", "POST"])
def maintenance_edit(schedule_id):
    with get_db() as conn:
        schedule = conn.execute(
            "SELECT * FROM maintenance_schedules WHERE id = ?", (schedule_id,)
        ).fetchone()
        equipment_options = conn.execute(
            "SELECT id, unit_code, unit_name FROM equipment ORDER BY unit_code"
        ).fetchall()

    if not schedule:
        flash("Jadwal maintenance tidak ditemukan.", "error")
        return redirect(url_for("maintenance"))
    if schedule["status"] == "Completed":
        flash("Jadwal yang sudah selesai tidak dapat diedit.", "error")
        return redirect(url_for("maintenance"))

    if request.method == "POST":
        data, error = validate_maintenance_form()
        if not error and data["status"] == "Completed":
            error = "Gunakan tombol Selesaikan untuk menutup maintenance dan mencatat riwayatnya."
        if not error:
            with get_db() as conn:
                exists = conn.execute(
                    "SELECT id FROM equipment WHERE id = ?", (data["equipment_id"],)
                ).fetchone()
                if not exists:
                    error = "Equipment yang dipilih tidak ditemukan."
                else:
                    conn.execute("""UPDATE maintenance_schedules
                        SET equipment_id = ?, maintenance_type = ?, scheduled_date = ?,
                            description = ?, status = ? WHERE id = ?""", (
                        data["equipment_id"], data["maintenance_type"], data["scheduled_date"],
                        data["description"], data["status"], schedule_id
                    ))
            if not error:
                flash("Jadwal maintenance berhasil diperbarui.", "success")
                return redirect(url_for("maintenance"))

        flash(error, "error")
        return render_template("maintenance_form.html", schedule=request.form,
                               equipment_options=equipment_options, statuses=MAINTENANCE_STATUSES,
                               form_title="Edit Jadwal Maintenance", submit_label="Simpan Perubahan")

    return render_template("maintenance_form.html", schedule=dict(schedule),
                           equipment_options=equipment_options, statuses=MAINTENANCE_STATUSES,
                           form_title="Edit Jadwal Maintenance", submit_label="Simpan Perubahan")


@app.route("/maintenance/delete/<int:schedule_id>", methods=["POST"])
def maintenance_delete(schedule_id):
    with get_db() as conn:
        schedule = conn.execute(
            "SELECT status FROM maintenance_schedules WHERE id = ?", (schedule_id,)
        ).fetchone()
        if not schedule:
            flash("Jadwal maintenance tidak ditemukan.", "error")
        elif schedule["status"] == "Completed":
            flash("Jadwal yang sudah selesai tidak dapat dihapus agar riwayat tetap terjaga.", "error")
        else:
            conn.execute("DELETE FROM maintenance_schedules WHERE id = ?", (schedule_id,))
            flash("Jadwal maintenance berhasil dihapus.", "success")
    return redirect(url_for("maintenance"))


@app.route("/maintenance/complete/<int:schedule_id>", methods=["GET", "POST"])
def maintenance_complete(schedule_id):
    with get_db() as conn:
        schedule = conn.execute("""SELECT ms.*, e.unit_code, e.unit_name
            FROM maintenance_schedules ms JOIN equipment e ON e.id = ms.equipment_id
            WHERE ms.id = ?""", (schedule_id,)).fetchone()

    if not schedule:
        flash("Jadwal maintenance tidak ditemukan.", "error")
        return redirect(url_for("maintenance"))
    if schedule["status"] == "Completed":
        flash("Maintenance ini sudah pernah diselesaikan.", "info")
        return redirect(url_for("maintenance"))
    if schedule["status"] == "Cancelled":
        flash("Jadwal yang dibatalkan tidak dapat diselesaikan.", "error")
        return redirect(url_for("maintenance"))

    if request.method == "POST":
        maintenance_date = request.form.get("maintenance_date", "").strip()
        technician = request.form.get("technician", "").strip()
        description = request.form.get("description", "").strip() or schedule["description"] or ""
        cost_raw = request.form.get("cost", "").strip()
        try:
            datetime.strptime(maintenance_date, "%Y-%m-%d")
            cost = float(cost_raw) if cost_raw else 0
            if cost < 0:
                raise ValueError
            if not technician:
                raise ValueError
        except ValueError:
            flash("Tanggal harus valid, teknisi wajib diisi, dan biaya tidak boleh negatif.", "error")
            return render_template("maintenance_complete.html", schedule=schedule,
                                   form_data=request.form, today=datetime.now().strftime("%Y-%m-%d"))

        try:
            with get_db() as conn:
                current = conn.execute(
                    "SELECT status FROM maintenance_schedules WHERE id = ?", (schedule_id,)
                ).fetchone()
                if not current or current["status"] == "Completed":
                    flash("Jadwal sudah tidak tersedia atau telah diselesaikan.", "error")
                    return redirect(url_for("maintenance"))
                conn.execute("""INSERT INTO maintenance_history
                    (equipment_id, schedule_id, maintenance_date, maintenance_type,
                     description, technician, cost, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", (
                    schedule["equipment_id"], schedule_id, maintenance_date,
                    schedule["maintenance_type"], description, technician, cost,
                    datetime.now().isoformat(timespec="seconds")
                ))
                conn.execute(
                    "UPDATE maintenance_schedules SET status = 'Completed' WHERE id = ?",
                    (schedule_id,)
                )
            flash("Maintenance berhasil diselesaikan dan riwayat berhasil dicatat.", "success")
            return redirect(url_for("maintenance"))
        except sqlite3.Error as exc:
            flash(f"Gagal menyimpan riwayat maintenance: {exc}", "error")

    return render_template("maintenance_complete.html", schedule=schedule,
                           form_data={}, today=datetime.now().strftime("%Y-%m-%d"))


# ==========================================
# KLIKUT CATALOG
# ==========================================

@app.route("/catalog")
def catalog():
    q = request.args.get("q", "").strip()
    brand = request.args.get("brand", "").strip()
    sort = request.args.get("sort", "newest")
    page = max(1, request.args.get("page", 1, type=int))
    per_page = 24

    sql = "SELECT * FROM products WHERE 1=1"
    params = []

    if q:
        sql += """
            AND (
                product_name LIKE ?
                OR part_number LIKE ?
                OR brand LIKE ?
            )
        """

        params += [
            f"%{q}%",
            f"%{q}%",
            f"%{q}%"
        ]

    if brand:
        sql += " AND brand = ?"
        params.append(brand)

    order = (
        "promo_price ASC"
        if sort == "price_asc"
        else "promo_price DESC"
        if sort == "price_desc"
        else "last_synced DESC, product_name COLLATE NOCASE ASC"
    )

    with get_db() as conn:

        total = conn.execute(
            """
            SELECT COUNT(*)
            FROM products
            WHERE 1=1
            """
            + (
                """
                AND (
                    product_name LIKE ?
                    OR part_number LIKE ?
                    OR brand LIKE ?
                )
                """
                if q else ""
            )
            + (" AND brand = ?" if brand else ""),
            params
        ).fetchone()[0]

        brands = [
            r[0] for r in conn.execute("""
                SELECT DISTINCT brand
                FROM products
                WHERE brand IS NOT NULL
                AND brand != ''
                ORDER BY brand
            """)
        ]

        products = conn.execute(
            f"{sql} ORDER BY {order} LIMIT ? OFFSET ?",
            params + [per_page, (page - 1) * per_page]
        ).fetchall()

        last_sync = conn.execute("""
            SELECT finished_at, status, products_found
            FROM sync_logs
            ORDER BY id DESC
            LIMIT 1
        """).fetchone()

    pages = max(1, (total + per_page - 1) // per_page)

    return render_template(
        "catalog.html",
        products=products,
        q=q,
        brand=brand,
        brands=brands,
        sort=sort,
        page=page,
        pages=pages,
        total=total,
        last_sync=last_sync
    )


# ==========================================
# API PRODUCTS
# ==========================================

@app.route("/api/products")
def api_products():
    q = request.args.get("q", "").strip()

    with get_db() as conn:
        rows = conn.execute("""
            SELECT
                product_name,
                part_number,
                brand,
                image_url,
                original_price,
                discount,
                promo_price,
                sold_count
            FROM products
            WHERE product_name LIKE ?
                OR part_number LIKE ?
                OR brand LIKE ?
            ORDER BY product_name
            LIMIT 100
        """, (
            f"%{q}%",
            f"%{q}%",
            f"%{q}%"
        )).fetchall()

    return jsonify([dict(r) for r in rows])


# ==========================================
# CATALOG SYNC
# ==========================================

@app.route("/catalog/sync", methods=["POST"])
def catalog_sync():
    flash(
        "Jalankan python scraper/scrape_catalog.py "
        "dari terminal untuk sinkronisasi katalog.",
        "info"
    )

    return redirect(url_for("catalog"))


# ==========================================
# PRODUCT DETAIL
# ==========================================

@app.route("/catalog/product/<int:product_id>")
def product_detail(product_id):

    with get_db() as conn:
        product = conn.execute(
            "SELECT * FROM products WHERE id = ?",
            (product_id,)
        ).fetchone()

    if not product:
        return "Produk tidak ditemukan", 404

    return render_template(
        "product_detail.html",
        product=product
    )



# ==========================================
# SPARE PARTS INVENTORY
# ==========================================


def get_spare_part_status(stock_quantity, minimum_stock):
    stock_quantity = int(stock_quantity or 0)
    minimum_stock = int(minimum_stock or 0)
    if stock_quantity <= 0:
        return "Habis"
    if stock_quantity <= minimum_stock:
        return "Menipis"
    return "Aman"


def validate_spare_part_form():
    product_id = request.form.get("product_id", "").strip()
    storage_location = request.form.get("storage_location", "").strip()
    try:
        stock_quantity = int(request.form.get("stock_quantity", "0").strip() or 0)
        minimum_stock = int(request.form.get("minimum_stock", "0").strip() or 0)
    except ValueError:
        return None, "Jumlah stok dan minimum stok harus berupa bilangan bulat."
    if not product_id.isdigit():
        return None, "Pilih produk dari katalog KlikUT."
    if stock_quantity < 0 or minimum_stock < 0:
        return None, "Jumlah stok tidak boleh negatif."
    return {
        "product_id": int(product_id),
        "stock_quantity": stock_quantity,
        "minimum_stock": minimum_stock,
        "storage_location": storage_location,
    }, None


@app.route("/spare-parts")
def spare_parts():
    q = request.args.get("q", "").strip()
    brand = request.args.get("brand", "").strip()
    stock_status = request.args.get("stock_status", "").strip()
    sql = """SELECT sp.id, sp.product_id, sp.part_number, sp.part_name, sp.brand,
                    sp.stock_quantity, sp.minimum_stock, sp.storage_location,
                    sp.updated_at, p.image_url,
                    CASE WHEN sp.stock_quantity <= 0 THEN 'Habis'
                         WHEN sp.stock_quantity <= sp.minimum_stock THEN 'Menipis'
                         ELSE 'Aman' END AS stock_status
             FROM spare_parts sp LEFT JOIN products p ON p.id = sp.product_id
             WHERE 1=1"""
    params = []
    if q:
        like = f"%{q}%"
        sql += " AND (sp.part_number LIKE ? OR sp.part_name LIKE ? OR sp.brand LIKE ?)"
        params.extend([like, like, like])
    if brand:
        sql += " AND sp.brand = ?"
        params.append(brand)
    if stock_status in ["Aman", "Menipis", "Habis"]:
        if stock_status == "Habis":
            sql += " AND sp.stock_quantity <= 0"
        elif stock_status == "Menipis":
            sql += " AND sp.stock_quantity > 0 AND sp.stock_quantity <= sp.minimum_stock"
        else:
            sql += " AND sp.stock_quantity > sp.minimum_stock"
    elif stock_status:
        stock_status = ""
    sql += " ORDER BY sp.part_name COLLATE NOCASE ASC"
    with get_db() as conn:
        items = conn.execute(sql, params).fetchall()
        brands = [r[0] for r in conn.execute(
            "SELECT DISTINCT brand FROM spare_parts WHERE brand IS NOT NULL AND brand != '' ORDER BY brand"
        ).fetchall()]
        summary = {
            "total": conn.execute("SELECT COUNT(*) FROM spare_parts").fetchone()[0],
            "low": conn.execute("SELECT COUNT(*) FROM spare_parts WHERE stock_quantity > 0 AND stock_quantity <= minimum_stock").fetchone()[0],
            "out": conn.execute("SELECT COUNT(*) FROM spare_parts WHERE stock_quantity <= 0").fetchone()[0],
        }
    return render_template("spare_parts.html", items=items, q=q, brand=brand,
                           brands=brands, stock_status=stock_status, summary=summary)


@app.route("/spare-parts/create", methods=["GET", "POST"])
def spare_part_create():
    if request.method == "POST":
        data, error = validate_spare_part_form()
        if not error:
            with get_db() as conn:
                product = conn.execute("SELECT * FROM products WHERE id = ?", (data["product_id"],)).fetchone()
                if not product:
                    error = "Produk katalog tidak ditemukan."
                else:
                    exists = conn.execute("SELECT id FROM spare_parts WHERE product_id = ?", (data["product_id"],)).fetchone()
                    if exists:
                        error = "Produk ini sudah terdaftar di Spare Parts Inventory. Gunakan Edit untuk mengubah stok."
                    else:
                        conn.execute("""INSERT INTO spare_parts
                            (product_id, part_number, part_name, brand, stock_quantity, minimum_stock, storage_location, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                            (product["id"], product["part_number"], product["product_name"], product["brand"],
                             data["stock_quantity"], data["minimum_stock"], data["storage_location"],
                             datetime.now().isoformat(timespec="seconds")))
            if not error:
                flash("Spare part berhasil ditambahkan. Jumlah stok merupakan data simulasi jika belum diverifikasi.", "success")
                return redirect(url_for("spare_parts"))
        flash(error, "error")
    with get_db() as conn:
        products = conn.execute("""SELECT p.id, p.product_name, p.part_number, p.brand
            FROM products p LEFT JOIN spare_parts sp ON sp.product_id = p.id
            WHERE sp.id IS NULL ORDER BY p.product_name COLLATE NOCASE""").fetchall()
    return render_template("spare_part_form.html", products=products, item=request.form,
                           form_title="Tambah Spare Part", submit_label="Simpan Spare Part", editing=False)


@app.route("/spare-parts/edit/<int:item_id>", methods=["GET", "POST"])
def spare_part_edit(item_id):
    with get_db() as conn:
        item = conn.execute("SELECT * FROM spare_parts WHERE id = ?", (item_id,)).fetchone()
    if not item:
        flash("Data spare part tidak ditemukan.", "error")
        return redirect(url_for("spare_parts"))
    if request.method == "POST":
        try:
            stock = int(request.form.get("stock_quantity", "0").strip() or 0)
            minimum = int(request.form.get("minimum_stock", "0").strip() or 0)
            location = request.form.get("storage_location", "").strip()
            if stock < 0 or minimum < 0:
                raise ValueError
        except ValueError:
            flash("Jumlah stok dan minimum stok harus berupa bilangan bulat nol atau lebih.", "error")
            return redirect(url_for("spare_part_edit", item_id=item_id))
        with get_db() as conn:
            conn.execute("""UPDATE spare_parts SET stock_quantity = ?, minimum_stock = ?,
                storage_location = ?, updated_at = ? WHERE id = ?""",
                (stock, minimum, location, datetime.now().isoformat(timespec="seconds"), item_id))
        flash("Data stok spare part berhasil diperbarui.", "success")
        return redirect(url_for("spare_parts"))
    return render_template("spare_part_form.html", products=[], item=dict(item),
                           form_title="Edit Stok Spare Part", submit_label="Simpan Perubahan", editing=True)


@app.route("/spare-parts/delete/<int:item_id>", methods=["POST"])
def spare_part_delete(item_id):
    with get_db() as conn:
        conn.execute("DELETE FROM spare_parts WHERE id = ?", (item_id,))
    flash("Data spare part dihapus dari daftar inventaris. Produk katalog tidak ikut terhapus.", "success")
    return redirect(url_for("spare_parts"))





# ==========================================

# ==========================================
# ORDER TRACKING
# ==========================================
ORDER_STATUSES = ["Pending", "Processed", "Shipped", "Completed", "Cancelled"]

def validate_order_form():
    data = {k: request.form.get(k, "").strip() for k in
            ["order_number", "customer_name", "part_number", "part_name",
             "order_date", "expected_date", "status", "notes"]}
    try:
        data["quantity"] = int(request.form.get("quantity", "1").strip() or 1)
        datetime.strptime(data["order_date"], "%Y-%m-%d")
        if data["expected_date"]:
            datetime.strptime(data["expected_date"], "%Y-%m-%d")
        if data["quantity"] < 1:
            raise ValueError
    except ValueError:
        return None, "Jumlah harus minimal 1 dan tanggal harus valid."
    if not data["order_number"] or not data["customer_name"] or not data["part_name"]:
        return None, "Nomor order, pelanggan, dan nama spare part wajib diisi."
    if data["status"] not in ORDER_STATUSES:
        return None, "Status order tidak valid."
    if data["expected_date"] and data["expected_date"] < data["order_date"]:
        return None, "Estimasi selesai tidak boleh sebelum tanggal order."
    return data, None

@app.route("/orders")
def orders():
    q=request.args.get("q","").strip(); status=request.args.get("status","").strip()
    sql="SELECT * FROM orders WHERE 1=1"; params=[]
    if q:
        like=f"%{q}%"
        sql += " AND (order_number LIKE ? OR customer_name LIKE ? OR part_number LIKE ? OR part_name LIKE ?)"
        params += [like]*4
    if status in ORDER_STATUSES:
        sql += " AND status=?"; params.append(status)
    elif status: status=""
    sql += " ORDER BY order_date DESC, id DESC"
    with get_db() as conn:
        items=conn.execute(sql,params).fetchall()
        summary={
            "total":conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
            "pending":conn.execute("SELECT COUNT(*) FROM orders WHERE status='Pending'").fetchone()[0],
            "processed":conn.execute("SELECT COUNT(*) FROM orders WHERE status IN ('Processed','Shipped')").fetchone()[0],
            "completed":conn.execute("SELECT COUNT(*) FROM orders WHERE status='Completed'").fetchone()[0]}
    return render_template("orders.html",orders=items,summary=summary,q=q,status=status,statuses=ORDER_STATUSES)

@app.route("/orders/create",methods=["GET","POST"])
def order_create():
    if request.method=="POST":
        data,error=validate_order_form()
        if not error:
            now=datetime.now().isoformat(timespec="seconds")
            try:
                with get_db() as conn:
                    conn.execute("""INSERT INTO orders
                    (order_number,customer_name,part_number,part_name,quantity,order_date,expected_date,status,notes,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (data["order_number"],data["customer_name"],data["part_number"],data["part_name"],data["quantity"],
                     data["order_date"],data["expected_date"],data["status"],data["notes"],now,now))
                flash("Order berhasil ditambahkan.","success"); return redirect(url_for("orders"))
            except sqlite3.IntegrityError: error="Nomor order sudah digunakan."
        flash(error,"error")
        return render_template("order_form.html",item=request.form,statuses=ORDER_STATUSES,
                               form_title="Tambah Order",submit_label="Simpan Order")
    return render_template("order_form.html",item={"order_date":datetime.now().strftime("%Y-%m-%d"),
                           "quantity":1,"status":"Pending"},statuses=ORDER_STATUSES,
                           form_title="Tambah Order",submit_label="Simpan Order")

@app.route("/orders/<int:order_id>")
def order_detail(order_id):
    with get_db() as conn: item=conn.execute("SELECT * FROM orders WHERE id=?",(order_id,)).fetchone()
    if not item:
        flash("Order tidak ditemukan.","error"); return redirect(url_for("orders"))
    return render_template("order_detail.html",item=item)

@app.route("/orders/edit/<int:order_id>",methods=["GET","POST"])
def order_edit(order_id):
    with get_db() as conn: item=conn.execute("SELECT * FROM orders WHERE id=?",(order_id,)).fetchone()
    if not item:
        flash("Order tidak ditemukan.","error"); return redirect(url_for("orders"))
    if request.method=="POST":
        data,error=validate_order_form()
        if not error:
            try:
                with get_db() as conn:
                    conn.execute("""UPDATE orders SET order_number=?,customer_name=?,part_number=?,part_name=?,
                    quantity=?,order_date=?,expected_date=?,status=?,notes=?,updated_at=? WHERE id=?""",
                    (data["order_number"],data["customer_name"],data["part_number"],data["part_name"],data["quantity"],
                     data["order_date"],data["expected_date"],data["status"],data["notes"],
                     datetime.now().isoformat(timespec="seconds"),order_id))
                flash("Order berhasil diperbarui.","success")
                return redirect(url_for("order_detail",order_id=order_id))
            except sqlite3.IntegrityError: error="Nomor order sudah digunakan oleh order lain."
        flash(error,"error")
        return render_template("order_form.html",item=request.form,statuses=ORDER_STATUSES,
                               form_title="Edit Order",submit_label="Simpan Perubahan")
    return render_template("order_form.html",item=dict(item),statuses=ORDER_STATUSES,
                           form_title="Edit Order",submit_label="Simpan Perubahan")

@app.route("/orders/delete/<int:order_id>",methods=["POST"])
def order_delete(order_id):
    with get_db() as conn: conn.execute("DELETE FROM orders WHERE id=?",(order_id,))
    flash("Order berhasil dihapus.","success"); return redirect(url_for("orders"))



# ==========================================
# PROMOTION PROGRAM
# ==========================================

PROMOTION_STATUSES = ["Draft", "Aktif", "Selesai"]


def get_promotion_display_status(item):
    """Status tampilan mengikuti status manual dan rentang tanggal program."""
    status = item["status"]
    today = datetime.now().date()
    try:
        start = datetime.strptime(item["start_date"], "%Y-%m-%d").date()
        end = datetime.strptime(item["end_date"], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return status

    if status == "Draft":
        return "Draft"
    if status == "Selesai" or end < today:
        return "Selesai"
    if start > today:
        return "Terjadwal"
    return "Aktif"


def validate_promotion_form():
    data = {
        key: request.form.get(key, "").strip()
        for key in (
            "title", "description", "discount_label", "target_part_number",
            "start_date", "end_date", "status", "terms"
        )
    }
    if not data["title"]:
        return None, "Nama program wajib diisi."
    try:
        start = datetime.strptime(data["start_date"], "%Y-%m-%d").date()
        end = datetime.strptime(data["end_date"], "%Y-%m-%d").date()
    except ValueError:
        return None, "Tanggal mulai dan tanggal selesai wajib diisi dengan benar."
    if end < start:
        return None, "Tanggal selesai tidak boleh sebelum tanggal mulai."
    if data["status"] not in PROMOTION_STATUSES:
        return None, "Status program tidak valid."
    return data, None


def promotion_rows_with_display_status(rows):
    result = []
    for row in rows:
        item = dict(row)
        item["display_status"] = get_promotion_display_status(item)
        result.append(item)
    return result


@app.route("/promotions")
def promotions():
    q = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "").strip()
    sql = "SELECT * FROM promotions WHERE 1=1"
    params = []
    if q:
        like = f"%{q}%"
        sql += """ AND (program_code LIKE ? OR title LIKE ?
                    OR target_part_number LIKE ? OR discount_label LIKE ?)"""
        params.extend([like, like, like, like])
    sql += " ORDER BY start_date DESC, id DESC"

    with get_db() as conn:
        rows = conn.execute(sql, params).fetchall()

    items = promotion_rows_with_display_status(rows)
    if status_filter in ("Draft", "Terjadwal", "Aktif", "Selesai"):
        items = [item for item in items if item["display_status"] == status_filter]
    else:
        status_filter = ""

    summary = {
        "total": len(rows),
        "active": sum(1 for item in promotion_rows_with_display_status(rows)
                      if item["display_status"] == "Aktif"),
        "scheduled": sum(1 for item in promotion_rows_with_display_status(rows)
                         if item["display_status"] == "Terjadwal"),
        "finished": sum(1 for item in promotion_rows_with_display_status(rows)
                        if item["display_status"] == "Selesai"),
    }
    return render_template(
        "promotions.html", items=items, q=q, status=status_filter, summary=summary
    )


@app.route("/promotions/create", methods=["GET", "POST"])
def promotion_create():
    if request.method == "POST":
        data, error = validate_promotion_form()
        if not error:
            now = datetime.now().isoformat(timespec="seconds")
            with get_db() as conn:
                # Generate nomor program yang unik tanpa bergantung pada data katalog.
                last_id = conn.execute(
                    "SELECT COALESCE(MAX(id), 0) + 1 FROM promotions"
                ).fetchone()[0]
                program_code = f"PROMO-{datetime.now():%Y%m}-{last_id:04d}"
                conn.execute("""
                    INSERT INTO promotions (
                        program_code, title, description, discount_label,
                        target_part_number, start_date, end_date, status, terms,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    program_code, data["title"], data["description"],
                    data["discount_label"], data["target_part_number"],
                    data["start_date"], data["end_date"], data["status"],
                    data["terms"], now, now
                ))
            flash("Promotion Program berhasil ditambahkan.", "success")
            return redirect(url_for("promotions"))
        flash(error, "error")
        return render_template(
            "promotion_form.html", item=request.form,
            statuses=PROMOTION_STATUSES, form_title="Tambah Promotion Program",
            submit_label="Simpan Program"
        )
    return render_template(
        "promotion_form.html",
        item={"status": "Draft", "start_date": datetime.now().strftime("%Y-%m-%d"),
              "end_date": datetime.now().strftime("%Y-%m-%d")},
        statuses=PROMOTION_STATUSES, form_title="Tambah Promotion Program",
        submit_label="Simpan Program"
    )


@app.route("/promotions/<int:program_id>")
def promotion_detail(program_id):
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM promotions WHERE id = ?", (program_id,)
        ).fetchone()
    if not row:
        flash("Promotion Program tidak ditemukan.", "error")
        return redirect(url_for("promotions"))
    item = dict(row)
    item["display_status"] = get_promotion_display_status(item)
    return render_template("promotion_detail.html", item=item)


@app.route("/promotions/edit/<int:program_id>", methods=["GET", "POST"])
def promotion_edit(program_id):
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM promotions WHERE id = ?", (program_id,)
        ).fetchone()
    if not row:
        flash("Promotion Program tidak ditemukan.", "error")
        return redirect(url_for("promotions"))

    if request.method == "POST":
        data, error = validate_promotion_form()
        if not error:
            with get_db() as conn:
                conn.execute("""
                    UPDATE promotions SET title = ?, description = ?,
                        discount_label = ?, target_part_number = ?,
                        start_date = ?, end_date = ?, status = ?, terms = ?,
                        updated_at = ?
                    WHERE id = ?
                """, (
                    data["title"], data["description"], data["discount_label"],
                    data["target_part_number"], data["start_date"],
                    data["end_date"], data["status"], data["terms"],
                    datetime.now().isoformat(timespec="seconds"), program_id
                ))
            flash("Promotion Program berhasil diperbarui.", "success")
            return redirect(url_for("promotion_detail", program_id=program_id))
        flash(error, "error")
        item = request.form
    else:
        item = dict(row)

    return render_template(
        "promotion_form.html", item=item, statuses=PROMOTION_STATUSES,
        form_title="Edit Promotion Program", submit_label="Simpan Perubahan"
    )


@app.route("/promotions/delete/<int:program_id>", methods=["POST"])
def promotion_delete(program_id):
    with get_db() as conn:
        row = conn.execute(
            "SELECT id FROM promotions WHERE id = ?", (program_id,)
        ).fetchone()
        if not row:
            flash("Promotion Program tidak ditemukan.", "error")
        else:
            conn.execute("DELETE FROM promotions WHERE id = ?", (program_id,))
            flash("Promotion Program berhasil dihapus.", "success")
    return redirect(url_for("promotions"))


# SERVICE REMINDER
# ==========================================

@app.route("/service-reminder")
def service_reminder():
    """
    Ringkasan pengingat berdasarkan maintenance_schedules yang sudah ada.
    Tidak membuat tabel baru dan tidak mengubah data equipment/maintenance.
    """
    q = request.args.get("q", "").strip()
    reminder_filter = request.args.get("status", "").strip().lower()
    today = datetime.now().date()

    sql = """
        SELECT
            ms.id,
            ms.equipment_id,
            ms.maintenance_type,
            ms.scheduled_date,
            ms.description,
            ms.status AS schedule_status,
            e.unit_code,
            e.unit_name,
            e.brand,
            e.model,
            e.location,
            e.operating_hours
        FROM maintenance_schedules ms
        JOIN equipment e ON e.id = ms.equipment_id
        WHERE ms.status IN ('Scheduled', 'In Progress')
    """
    params = []

    if q:
        like = f"%{q}%"
        sql += """
            AND (
                e.unit_code LIKE ?
                OR e.unit_name LIKE ?
                OR e.brand LIKE ?
                OR e.model LIKE ?
                OR ms.maintenance_type LIKE ?
                OR ms.description LIKE ?
            )
        """
        params.extend([like, like, like, like, like, like])

    sql += " ORDER BY date(ms.scheduled_date) ASC, ms.id ASC"

    with get_db() as conn:
        rows = conn.execute(sql, params).fetchall()

    reminders = []
    for row in rows:
        try:
            due_date = datetime.strptime(row["scheduled_date"], "%Y-%m-%d").date()
        except (TypeError, ValueError):
            continue

        days_left = (due_date - today).days
        if days_left < 0:
            reminder_status = "Terlambat"
            status_key = "overdue"
            status_note = f"Terlambat {abs(days_left)} hari"
        elif days_left == 0:
            reminder_status = "Hari Ini"
            status_key = "today"
            status_note = "Jadwal hari ini"
        elif days_left <= 7:
            reminder_status = "Segera"
            status_key = "soon"
            status_note = f"{days_left} hari lagi"
        else:
            reminder_status = "Terjadwal"
            status_key = "scheduled"
            status_note = f"{days_left} hari lagi"

        if reminder_filter and reminder_filter != status_key:
            continue

        item = dict(row)
        item.update({
            "days_left": days_left,
            "reminder_status": reminder_status,
            "status_key": status_key,
            "status_note": status_note,
        })
        reminders.append(item)

    summary = {
        "total": len(rows),
        "overdue": sum(
            1 for r in rows
            if r["scheduled_date"] and r["scheduled_date"] < today.isoformat()
        ),
        "today": sum(
            1 for r in rows
            if r["scheduled_date"] == today.isoformat()
        ),
        "soon": sum(
            1 for r in rows
            if today.isoformat() < (r["scheduled_date"] or "") <=
               (today.fromordinal(today.toordinal() + 7)).isoformat()
        ),
    }

    valid_filters = {"overdue", "today", "soon", "scheduled"}
    if reminder_filter not in valid_filters:
        reminder_filter = ""

    return render_template(
        "service_reminder.html",
        reminders=reminders,
        summary=summary,
        q=q,
        reminder_filter=reminder_filter,
        today=today.isoformat(),
    )



# ==========================================
# MY TICKET
# ==========================================
TICKET_TYPES = ["Internal / IT Support", "Equipment Support"]
TICKET_PRIORITIES = ["Low", "Medium", "High", "Critical"]
TICKET_STATUSES = ["Open", "In Progress", "Resolved", "Closed"]
TICKET_CATEGORIES = [
    "Hardware", "Software", "Network", "Account / Access", "Application",
    "Engine", "Hydraulic", "Electrical", "Operational", "Maintenance",
    "Spare Parts", "Other"
]

def get_ticket_equipment_options():
    with get_db() as conn:
        return conn.execute("SELECT id, unit_code, unit_name FROM equipment ORDER BY unit_code").fetchall()

def validate_ticket_form():
    data = {k: request.form.get(k, "").strip() for k in (
        "ticket_type", "title", "category", "priority", "description",
        "reporter_name", "reporter_contact", "equipment_id"
    )}
    if data["ticket_type"] not in TICKET_TYPES:
        return None, "Jenis tiket tidak valid."
    if not data["title"] or not data["description"] or not data["reporter_name"]:
        return None, "Judul, deskripsi, dan nama pelapor wajib diisi."
    if data["priority"] not in TICKET_PRIORITIES or data["category"] not in TICKET_CATEGORIES:
        return None, "Kategori atau prioritas tiket tidak valid."
    if data["equipment_id"]:
        if not data["equipment_id"].isdigit():
            return None, "Pilihan equipment tidak valid."
        data["equipment_id"] = int(data["equipment_id"])
        with get_db() as conn:
            if not conn.execute("SELECT id FROM equipment WHERE id=?", (data["equipment_id"],)).fetchone():
                return None, "Equipment tidak ditemukan."
    else:
        data["equipment_id"] = None
    if data["ticket_type"] == "Internal / IT Support":
        data["equipment_id"] = None
    return data, None

@app.route("/tickets")
def tickets():
    q = request.args.get("q", "").strip()
    ticket_type = request.args.get("type", "").strip()
    status = request.args.get("status", "").strip()
    sql = """SELECT t.*, e.unit_code, e.unit_name FROM tickets t
             LEFT JOIN equipment e ON e.id=t.equipment_id WHERE 1=1"""
    params = []
    if q:
        like = f"%{q}%"
        sql += """ AND (t.ticket_number LIKE ? OR t.title LIKE ? OR t.reporter_name LIKE ?
                    OR t.category LIKE ? OR e.unit_code LIKE ? OR e.unit_name LIKE ?)"""
        params.extend([like] * 6)
    if ticket_type in TICKET_TYPES:
        sql += " AND t.ticket_type=?"; params.append(ticket_type)
    elif ticket_type: ticket_type = ""
    if status in TICKET_STATUSES:
        sql += " AND t.status=?"; params.append(status)
    elif status: status = ""
    sql += " ORDER BY t.created_at DESC, t.id DESC"
    with get_db() as conn:
        items = conn.execute(sql, params).fetchall()
        summary = {
            "total": conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0],
            "open": conn.execute("SELECT COUNT(*) FROM tickets WHERE status='Open'").fetchone()[0],
            "in_progress": conn.execute("SELECT COUNT(*) FROM tickets WHERE status='In Progress'").fetchone()[0],
            "resolved": conn.execute("SELECT COUNT(*) FROM tickets WHERE status IN ('Resolved','Closed')").fetchone()[0]
        }
    return render_template("tickets.html", items=items, summary=summary, q=q,
        ticket_type=ticket_type, status=status, ticket_types=TICKET_TYPES, statuses=TICKET_STATUSES)

@app.route("/tickets/create", methods=["GET", "POST"])
def ticket_create():
    equipment_options = get_ticket_equipment_options()
    if request.method == "POST":
        data, error = validate_ticket_form()
        if not error:
            now = datetime.now().isoformat(timespec="seconds")
            try:
                with get_db() as conn:
                    next_id = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM tickets").fetchone()[0]
                    number = f"TKT-{datetime.now():%Y%m}-{next_id:04d}"
                    cur = conn.execute("""INSERT INTO tickets
                        (ticket_number,ticket_type,title,category,priority,description,reporter_name,
                         reporter_contact,equipment_id,status,created_at,updated_at)
                        VALUES (?,?,?,?,?,?,?,?,?,'Open',?,?)""",
                        (number,data["ticket_type"],data["title"],data["category"],data["priority"],
                         data["description"],data["reporter_name"],data["reporter_contact"],
                         data["equipment_id"],now,now))
                    tid = cur.lastrowid
                    conn.execute("""INSERT INTO ticket_history
                        (ticket_id,action,old_value,new_value,changed_by,created_at)
                        VALUES (?,'Ticket dibuat',NULL,'Open',?,?)""", (tid,data["reporter_name"],now))
                    conn.execute("""INSERT OR IGNORE INTO notifications
                        (fingerprint,title,message,category,severity,target_url,is_read,is_active,created_at,updated_at)
                        VALUES (?,?,?,'ticket',?,?,0,1,?,?)""",
                        (f"ticket:new:{tid}","Tiket Baru Dibuat",f"{number} — {data['title']}",
                         "warning" if data["priority"] in ("High","Critical") else "info",
                         url_for("ticket_detail",ticket_id=tid),now,now))
                flash(f"Tiket {number} berhasil dibuat.", "success")
                return redirect(url_for("ticket_detail", ticket_id=tid))
            except sqlite3.Error as exc:
                error = f"Gagal menyimpan tiket: {exc}"
        flash(error, "error")
    return render_template("ticket_form.html", item=request.form, equipment_options=equipment_options,
        ticket_types=TICKET_TYPES, priorities=TICKET_PRIORITIES, categories=TICKET_CATEGORIES,
        form_title="Buat Tiket Baru", submit_label="Kirim Tiket")

@app.route("/tickets/<int:ticket_id>")
def ticket_detail(ticket_id):
    with get_db() as conn:
        item = conn.execute("""SELECT t.*,e.unit_code,e.unit_name,e.brand,e.model
            FROM tickets t LEFT JOIN equipment e ON e.id=t.equipment_id WHERE t.id=?""",
            (ticket_id,)).fetchone()
        comments = conn.execute("SELECT * FROM ticket_comments WHERE ticket_id=? ORDER BY created_at,id",
            (ticket_id,)).fetchall()
        history = conn.execute("SELECT * FROM ticket_history WHERE ticket_id=? ORDER BY created_at DESC,id DESC",
            (ticket_id,)).fetchall()
    if not item:
        flash("Tiket tidak ditemukan.", "error")
        return redirect(url_for("tickets"))
    return render_template("ticket_detail.html", item=item, comments=comments,
        history=history, statuses=TICKET_STATUSES)

@app.route("/tickets/<int:ticket_id>/update", methods=["POST"])
def ticket_update(ticket_id):
    status = request.form.get("status", "").strip()
    assigned = request.form.get("assigned_to", "").strip()
    actor = request.form.get("changed_by", "").strip() or "Admin UT"
    if status not in TICKET_STATUSES:
        flash("Status tiket tidak valid.", "error")
        return redirect(url_for("ticket_detail", ticket_id=ticket_id))
    now = datetime.now().isoformat(timespec="seconds")
    with get_db() as conn:
        old = conn.execute("SELECT status,assigned_to FROM tickets WHERE id=?", (ticket_id,)).fetchone()
        if not old:
            flash("Tiket tidak ditemukan.", "error")
            return redirect(url_for("tickets"))
        if old["status"] != status:
            conn.execute("""INSERT INTO ticket_history
                (ticket_id,action,old_value,new_value,changed_by,created_at)
                VALUES (?,'Perubahan status',?,?,?,?)""",
                (ticket_id,old["status"],status,actor,now))
        if (old["assigned_to"] or "") != assigned:
            conn.execute("""INSERT INTO ticket_history
                (ticket_id,action,old_value,new_value,changed_by,created_at)
                VALUES (?,'Perubahan penanggung jawab',?,?,?,?)""",
                (ticket_id,old["assigned_to"] or "-",assigned or "-",actor,now))
        resolved_at = now if status in ("Resolved","Closed") else None
        conn.execute("""UPDATE tickets SET status=?,assigned_to=?,updated_at=?,resolved_at=? WHERE id=?""",
            (status,assigned or None,now,resolved_at,ticket_id))
    flash("Tiket berhasil diperbarui.", "success")
    return redirect(url_for("ticket_detail", ticket_id=ticket_id))

@app.route("/tickets/<int:ticket_id>/comment", methods=["POST"])
def ticket_add_comment(ticket_id):
    author = request.form.get("author_name", "").strip() or "Admin UT"
    comment = request.form.get("comment", "").strip()
    if not comment:
        flash("Komentar tidak boleh kosong.", "error")
        return redirect(url_for("ticket_detail", ticket_id=ticket_id))
    now = datetime.now().isoformat(timespec="seconds")
    with get_db() as conn:
        if not conn.execute("SELECT id FROM tickets WHERE id=?", (ticket_id,)).fetchone():
            flash("Tiket tidak ditemukan.", "error")
            return redirect(url_for("tickets"))
        conn.execute("INSERT INTO ticket_comments(ticket_id,author_name,comment,created_at) VALUES(?,?,?,?)",
            (ticket_id,author,comment,now))
        conn.execute("""INSERT INTO ticket_history
            (ticket_id,action,old_value,new_value,changed_by,created_at)
            VALUES (?,'Komentar ditambahkan',NULL,?,?,?)""",
            (ticket_id,comment[:250],author,now))
    flash("Komentar berhasil ditambahkan.", "success")
    return redirect(url_for("ticket_detail", ticket_id=ticket_id))



# ==========================================
# MONTHLY KOMTRAX
# ==========================================
def validate_komtrax_form():
    data = {
        "equipment_id": request.form.get("equipment_id", "").strip(),
        "report_month": request.form.get("report_month", "").strip(),
        "operating_hours": request.form.get("operating_hours", "").strip(),
        "idle_hours": request.form.get("idle_hours", "").strip(),
        "fuel_consumption": request.form.get("fuel_consumption", "").strip(),
        "notes": request.form.get("notes", "").strip(),
    }
    try:
        if not data["equipment_id"].isdigit():
            raise ValueError
        data["equipment_id"] = int(data["equipment_id"])
        datetime.strptime(data["report_month"], "%Y-%m")
        for key in ("operating_hours", "idle_hours", "fuel_consumption"):
            data[key] = float(data[key] or 0)
            if data[key] < 0:
                raise ValueError
    except ValueError:
        return None, "Unit, periode, dan angka jam kerja/konsumsi harus valid dan tidak boleh negatif."
    with get_db() as conn:
        if not conn.execute("SELECT id FROM equipment WHERE id=?", (data["equipment_id"],)).fetchone():
            return None, "Unit alat berat tidak ditemukan."
    return data, None


def komtrax_equipment_options():
    with get_db() as conn:
        return conn.execute(
            "SELECT id, unit_code, unit_name, brand, model FROM equipment ORDER BY unit_code"
        ).fetchall()


@app.route("/monthly-komtrax")
def monthly_komtrax():
    month = request.args.get("month", "").strip()
    unit_id = request.args.get("equipment_id", "").strip()
    sql = """SELECT m.*, e.unit_code, e.unit_name, e.brand, e.model,
                    CASE WHEN (m.operating_hours + m.idle_hours) > 0
                    THEN ROUND(m.operating_hours * 100.0 /
                         (m.operating_hours + m.idle_hours), 1) ELSE 0 END AS utilization
             FROM monthly_komtrax m
             JOIN equipment e ON e.id=m.equipment_id WHERE 1=1"""
    params = []
    if month:
        try:
            datetime.strptime(month, "%Y-%m")
            sql += " AND m.report_month=?"; params.append(month)
        except ValueError:
            month = ""
    if unit_id:
        if unit_id.isdigit():
            sql += " AND m.equipment_id=?"; params.append(int(unit_id))
        else:
            unit_id = ""
    sql += " ORDER BY m.report_month DESC, e.unit_code"
    with get_db() as conn:
        rows = conn.execute(sql, params).fetchall()
        summary = {
            "units": conn.execute(
                "SELECT COUNT(DISTINCT equipment_id) FROM monthly_komtrax WHERE " +
                ("report_month=?" if month else "1=1"),
                (month,) if month else ()
            ).fetchone()[0],
            "operating": conn.execute(
                "SELECT COALESCE(SUM(operating_hours),0) FROM monthly_komtrax WHERE " +
                ("report_month=?" if month else "1=1"),
                (month,) if month else ()
            ).fetchone()[0],
            "idle": conn.execute(
                "SELECT COALESCE(SUM(idle_hours),0) FROM monthly_komtrax WHERE " +
                ("report_month=?" if month else "1=1"),
                (month,) if month else ()
            ).fetchone()[0],
            "fuel": conn.execute(
                "SELECT COALESCE(SUM(fuel_consumption),0) FROM monthly_komtrax WHERE " +
                ("report_month=?" if month else "1=1"),
                (month,) if month else ()
            ).fetchone()[0],
        }
    total_time = summary["operating"] + summary["idle"]
    summary["utilization"] = round(summary["operating"] * 100 / total_time, 1) if total_time else 0
    return render_template("monthly_komtrax.html", items=rows, summary=summary,
        month=month, unit_id=unit_id, equipment_options=komtrax_equipment_options())


@app.route("/monthly-komtrax/create", methods=["GET", "POST"])
def monthly_komtrax_create():
    equipment_options = komtrax_equipment_options()
    if not equipment_options:
        flash("Tambahkan data unit terlebih dahulu di Equipment Monitoring.", "error")
        return redirect(url_for("equipment"))
    if request.method == "POST":
        data, error = validate_komtrax_form()
        if not error:
            now = datetime.now().isoformat(timespec="seconds")
            try:
                with get_db() as conn:
                    conn.execute("""INSERT INTO monthly_komtrax
                        (equipment_id,report_month,operating_hours,idle_hours,fuel_consumption,
                         notes,data_source,created_at,updated_at)
                        VALUES (?,?,?,?,?,?,'Manual / Simulasi',?,?)""",
                        (data["equipment_id"],data["report_month"],data["operating_hours"],
                         data["idle_hours"],data["fuel_consumption"],data["notes"],now,now))
                flash("Laporan bulanan berhasil ditambahkan. Data ditandai sebagai Manual / Simulasi.", "success")
                return redirect(url_for("monthly_komtrax", month=data["report_month"]))
            except sqlite3.IntegrityError:
                error = "Laporan untuk unit dan bulan tersebut sudah ada. Gunakan Edit untuk memperbaruinya."
        flash(error, "error")
    return render_template("monthly_komtrax_form.html", item=request.form,
        equipment_options=equipment_options, form_title="Tambah Laporan Bulanan",
        submit_label="Simpan Laporan", current_month=datetime.now().strftime("%Y-%m"))


@app.route("/monthly-komtrax/edit/<int:report_id>", methods=["GET", "POST"])
def monthly_komtrax_edit(report_id):
    with get_db() as conn:
        item = conn.execute("SELECT * FROM monthly_komtrax WHERE id=?", (report_id,)).fetchone()
    if not item:
        flash("Laporan KOMTRAX tidak ditemukan.", "error")
        return redirect(url_for("monthly_komtrax"))
    if request.method == "POST":
        data, error = validate_komtrax_form()
        if not error:
            try:
                with get_db() as conn:
                    conn.execute("""UPDATE monthly_komtrax SET equipment_id=?,report_month=?,
                        operating_hours=?,idle_hours=?,fuel_consumption=?,notes=?,
                        updated_at=? WHERE id=?""",
                        (data["equipment_id"],data["report_month"],data["operating_hours"],
                         data["idle_hours"],data["fuel_consumption"],data["notes"],
                         datetime.now().isoformat(timespec="seconds"),report_id))
                flash("Laporan bulanan berhasil diperbarui.", "success")
                return redirect(url_for("monthly_komtrax", month=data["report_month"]))
            except sqlite3.IntegrityError:
                error = "Laporan untuk unit dan bulan tersebut sudah ada."
        flash(error, "error")
        item = request.form
    return render_template("monthly_komtrax_form.html", item=item,
        equipment_options=komtrax_equipment_options(), form_title="Edit Laporan Bulanan",
        submit_label="Simpan Perubahan", current_month=datetime.now().strftime("%Y-%m"))


@app.route("/monthly-komtrax/delete/<int:report_id>", methods=["POST"])
def monthly_komtrax_delete(report_id):
    with get_db() as conn:
        conn.execute("DELETE FROM monthly_komtrax WHERE id=?", (report_id,))
    flash("Laporan bulanan berhasil dihapus.", "success")
    return redirect(url_for("monthly_komtrax"))




# ==========================================
# RESET DATA OPERASIONAL
# ==========================================

# Hanya tabel operasional yang boleh dikosongkan.
# products, sync_logs, dan users sengaja TIDAK dimasukkan.
RESETTABLE_TABLES = [
    "ticket_comments",
    "ticket_history",
    "tickets",
    "maintenance_history",
    "maintenance_schedules",
    "spare_parts",
    "equipment",
    "orders",
    "notifications",
    # Disiapkan untuk modul tambahan jika tabelnya memang ada di database.
    "promotions",
    "promotion_programs",
    "promotion_program",
    "tickets",
    "my_tickets",
    "monthly_komtrax",
    "komtrax_monthly",
    "komtrax_reports",
]

PRESERVED_TABLES = ["products", "sync_logs", "users"]
RESET_CONFIRMATION_TEXT = "HAPUS DATA OPERASIONAL"


def get_existing_table_names(conn):
    rows = conn.execute("""
        SELECT name FROM sqlite_master
        WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
    """).fetchall()
    return {row["name"] for row in rows}


@app.route("/reset-data", methods=["GET", "POST"])
def reset_data():
    if request.method == "POST":
        confirmation = request.form.get("confirmation", "").strip()
        acknowledged = request.form.get("acknowledged") == "yes"

        if confirmation != RESET_CONFIRMATION_TEXT or not acknowledged:
            flash("Konfirmasi belum benar. Tidak ada data yang dihapus.", "error")
            return redirect(url_for("reset_data"))

        # Buat backup database aktif sebelum melakukan penghapusan.
        if not DB_PATH.exists():
            flash("File database tidak ditemukan. Tidak ada data yang dihapus.", "error")
            return redirect(url_for("reset_data"))

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = DB_PATH.with_name(
            f"{DB_PATH.stem}_before_reset_{timestamp}{DB_PATH.suffix}"
        )

        try:
            shutil.copy2(DB_PATH, backup_path)

            with get_db() as conn:
                conn.execute("PRAGMA foreign_keys = ON")
                existing = get_existing_table_names(conn)
                targets = [name for name in RESETTABLE_TABLES if name in existing]

                # Hapus tabel anak lebih dahulu agar relasi foreign key aman.
                for table_name in targets:
                    conn.execute(f'DELETE FROM "{table_name}"')

                # Reset nomor ID untuk tabel operasional yang dikosongkan.
                if "sqlite_sequence" in get_existing_table_names(conn):
                    for table_name in targets:
                        conn.execute(
                            "DELETE FROM sqlite_sequence WHERE name = ?",
                            (table_name,)
                        )

                deleted_counts = {}
                for table_name in targets:
                    deleted_counts[table_name] = 0

                # Hitung data yang tersisa pada tabel yang dipertahankan.
                preserved_counts = {}
                for table_name in PRESERVED_TABLES:
                    if table_name in existing:
                        preserved_counts[table_name] = conn.execute(
                            f'SELECT COUNT(*) FROM "{table_name}"'
                        ).fetchone()[0]

            flash(
                "Reset data berhasil. Data operasional sudah dikosongkan. "
                f"Backup database dibuat: {backup_path.name}. "
                "Katalog KlikUT, riwayat sinkronisasi, dan akun pengguna tetap dipertahankan.",
                "success"
            )
            return redirect(url_for("reset_data"))

        except Exception as exc:
            flash(
                "Reset data gagal. Database backup tetap tersedia jika sudah berhasil dibuat. "
                f"Detail: {exc}",
                "error"
            )
            return redirect(url_for("reset_data"))

    with get_db() as conn:
        existing = get_existing_table_names(conn)
        table_counts = {}
        for table_name in RESETTABLE_TABLES:
            if table_name in existing:
                table_counts[table_name] = conn.execute(
                    f'SELECT COUNT(*) FROM "{table_name}"'
                ).fetchone()[0]

        preserved_counts = {}
        for table_name in PRESERVED_TABLES:
            if table_name in existing:
                preserved_counts[table_name] = conn.execute(
                    f'SELECT COUNT(*) FROM "{table_name}"'
                ).fetchone()[0]

    return render_template(
        "reset_data.html",
        table_counts=table_counts,
        preserved_counts=preserved_counts,
        confirmation_text=RESET_CONFIRMATION_TEXT
    )


# ==========================================
# NOTIFICATION CENTER
# ==========================================

def sync_notification_alerts():
    """
    Membuat dan memperbarui notifikasi otomatis dari data inventaris
    dan jadwal maintenance. Data stok tetap mengikuti data di database
    dan tidak dianggap sebagai stok aktual perusahaan.
    """
    now = datetime.now().isoformat(timespec="seconds")
    active_alerts = {}

    with get_db() as conn:
        # Peringatan stok habis / menipis.
        spare_parts = conn.execute("""
            SELECT id, part_number, part_name, brand,
                   stock_quantity, minimum_stock
            FROM spare_parts
        """).fetchall()

        for item in spare_parts:
            stock = int(item["stock_quantity"] or 0)
            minimum = int(item["minimum_stock"] or 0)

            if stock <= 0:
                state = "out"
                title = "Stok Spare Part Habis"
                severity = "critical"
                message = (
                    f'{item["part_name"]} ({item["part_number"] or "-"}) '
                    f'dari brand {item["brand"] or "-"} memiliki stok 0.'
                )
            elif stock <= minimum:
                state = "low"
                title = "Stok Spare Part Menipis"
                severity = "warning"
                message = (
                    f'{item["part_name"]} ({item["part_number"] or "-"}) '
                    f'memiliki stok {stock}, batas minimum {minimum}.'
                )
            else:
                continue

            fingerprint = f"spare-part:{item['id']}:{state}"
            active_alerts[fingerprint] = {
                "title": title,
                "message": message,
                "category": "inventory",
                "severity": severity,
                "target_url": url_for("spare_parts"),
            }

        # Pengingat jadwal maintenance yang lewat atau dalam 7 hari.
        schedules = conn.execute("""
            SELECT ms.id, ms.maintenance_type, ms.scheduled_date,
                   e.unit_code, e.unit_name
            FROM maintenance_schedules ms
            JOIN equipment e ON e.id = ms.equipment_id
            WHERE ms.status IN ('Scheduled', 'In Progress')
              AND date(ms.scheduled_date) <= date('now', 'localtime', '+7 days')
        """).fetchall()

        today = datetime.now().date()
        for schedule in schedules:
            try:
                due_date = datetime.strptime(
                    schedule["scheduled_date"], "%Y-%m-%d"
                ).date()
            except (TypeError, ValueError):
                continue

            days_left = (due_date - today).days
            if days_left < 0:
                title = "Jadwal Maintenance Terlewat"
                severity = "critical"
                timing = f"terlewat {abs(days_left)} hari"
            elif days_left == 0:
                title = "Maintenance Dijadwalkan Hari Ini"
                severity = "warning"
                timing = "dijadwalkan hari ini"
            else:
                title = "Jadwal Maintenance Mendekat"
                severity = "info"
                timing = f"dijadwalkan {days_left} hari lagi"

            fingerprint = f"maintenance:{schedule['id']}:{schedule['scheduled_date']}"
            active_alerts[fingerprint] = {
                "title": title,
                "message": (
                    f"{schedule['unit_code']} — {schedule['unit_name']}: "
                    f"{schedule['maintenance_type']} {timing} "
                    f"({schedule['scheduled_date']})."
                ),
                "category": "maintenance",
                "severity": severity,
                "target_url": url_for("maintenance"),
            }

        # Tandai alert lama sebagai tidak aktif jika kondisinya sudah selesai.
        existing = conn.execute(
            "SELECT id, fingerprint FROM notifications WHERE is_active = 1"
        ).fetchall()
        for row in existing:
            if row["fingerprint"] not in active_alerts:
                conn.execute(
                    "UPDATE notifications SET is_active = 0, updated_at = ? WHERE id = ?",
                    (now, row["id"])
                )

        # Masukkan alert baru atau aktifkan kembali alert yang sama.
        for fingerprint, alert in active_alerts.items():
            current = conn.execute(
                "SELECT id FROM notifications WHERE fingerprint = ?",
                (fingerprint,)
            ).fetchone()

            if current:
                conn.execute("""
                    UPDATE notifications
                    SET title = ?, message = ?, category = ?, severity = ?,
                        target_url = ?, is_active = 1, updated_at = ?
                    WHERE id = ?
                """, (
                    alert["title"], alert["message"], alert["category"],
                    alert["severity"], alert["target_url"], now, current["id"]
                ))
            else:
                conn.execute("""
                    INSERT INTO notifications (
                        fingerprint, title, message, category, severity,
                        target_url, is_read, is_active, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, 1, ?, ?)
                """, (
                    fingerprint, alert["title"], alert["message"],
                    alert["category"], alert["severity"], alert["target_url"],
                    now, now
                ))


@app.context_processor
def inject_notification_data():
    try:
        with get_db() as conn:
            unread_count = conn.execute("""
                SELECT COUNT(*) FROM notifications
                WHERE is_active = 1 AND is_read = 0
            """).fetchone()[0]
            recent_notifications = conn.execute("""
                SELECT * FROM notifications
                WHERE is_active = 1
                ORDER BY is_read ASC, created_at DESC, id DESC
                LIMIT 6
            """).fetchall()
        return {
            "unread_notification_count": unread_count,
            "recent_notifications": recent_notifications
        }
    except sqlite3.Error:
        return {
            "unread_notification_count": 0,
            "recent_notifications": []
        }


@app.route("/notifications")
def notifications():
    category = request.args.get("category", "all").strip().lower()
    status = request.args.get("status", "all").strip().lower()

    sql = "SELECT * FROM notifications WHERE 1=1"
    params = []

    if category in ("inventory", "maintenance"):
        sql += " AND category = ?"
        params.append(category)
    else:
        category = "all"

    if status == "unread":
        sql += " AND is_read = 0"
    elif status == "read":
        sql += " AND is_read = 1"
    else:
        status = "all"

    sql += " ORDER BY is_active DESC, created_at DESC, id DESC"

    with get_db() as conn:
        items = conn.execute(sql, params).fetchall()
        summary = {
            "total": conn.execute(
                "SELECT COUNT(*) FROM notifications WHERE is_active = 1"
            ).fetchone()[0],
            "unread": conn.execute(
                "SELECT COUNT(*) FROM notifications WHERE is_active = 1 AND is_read = 0"
            ).fetchone()[0],
            "critical": conn.execute(
                "SELECT COUNT(*) FROM notifications WHERE is_active = 1 AND severity = 'critical'"
            ).fetchone()[0],
        }

    return render_template(
        "notifications.html",
        notifications=items,
        category=category,
        status=status,
        summary=summary
    )


@app.route("/notifications/read/<int:notification_id>", methods=["POST"])
def notification_mark_read(notification_id):
    with get_db() as conn:
        conn.execute(
            "UPDATE notifications SET is_read = 1, updated_at = ? WHERE id = ?",
            (datetime.now().isoformat(timespec="seconds"), notification_id)
        )
        item = conn.execute(
            "SELECT target_url FROM notifications WHERE id = ?",
            (notification_id,)
        ).fetchone()

    if not item:
        flash("Notifikasi tidak ditemukan.", "error")
        return redirect(url_for("notifications"))
    flash("Notifikasi ditandai sudah dibaca.", "success")
    destination = item["target_url"] or url_for("notifications")
    if not destination.startswith("/"):
        destination = url_for("notifications")
    return redirect(destination)


@app.route("/notifications/read-all", methods=["POST"])
def notification_mark_all_read():
    with get_db() as conn:
        conn.execute("""
            UPDATE notifications
            SET is_read = 1, updated_at = ?
            WHERE is_active = 1 AND is_read = 0
        """, (datetime.now().isoformat(timespec="seconds"),))

    flash("Semua notifikasi aktif ditandai sudah dibaca.", "success")
    return redirect(url_for("notifications"))


@app.route("/api/notifications/unread-count")
def api_notification_unread_count():
    with get_db() as conn:
        count = conn.execute("""
            SELECT COUNT(*) FROM notifications
            WHERE is_active = 1 AND is_read = 0
        """).fetchone()[0]
    return jsonify({"unread_count": count})




@app.before_request
def refresh_notification_alerts():
    try:
        sync_notification_alerts()
    except sqlite3.Error:
        # Do not make the rest of the application unavailable if an alert
        # source table is temporarily unavailable.
        pass

# ==========================================
# RUN APPLICATION
# ==========================================

if __name__ == "__main__":
    init_db()
    app.run(debug=True)
