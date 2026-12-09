
import sqlite3
import shutil
from pathlib import Path
from datetime import datetime

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "ut_equipment_monitor.db"

# Pastikan database lama tersedia
if not DB_PATH.exists():
    raise FileNotFoundError("Database ut_equipment_monitor.db tidak ditemukan.")

# Backup otomatis sebelum perubahan
timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
BACKUP_PATH = BASE_DIR / f"ut_equipment_monitor_backup_{timestamp}.db"

shutil.copy2(DB_PATH, BACKUP_PATH)
print(f"Backup berhasil: {BACKUP_PATH.name}")

conn = sqlite3.connect(DB_PATH)
conn.execute("PRAGMA foreign_keys = ON")

try:
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS equipment (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        unit_code TEXT NOT NULL UNIQUE,
        unit_name TEXT NOT NULL,
        brand TEXT,
        model TEXT,
        serial_number TEXT,
        location TEXT,
        operating_hours REAL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'Operational'
            CHECK(status IN ('Operational', 'Maintenance', 'Inactive')),
        condition_notes TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS spare_parts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        product_id INTEGER,
        part_number TEXT NOT NULL,
        part_name TEXT NOT NULL,
        brand TEXT,
        stock_quantity INTEGER NOT NULL DEFAULT 0,
        minimum_stock INTEGER NOT NULL DEFAULT 0,
        storage_location TEXT,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (product_id) REFERENCES products(id),
        CHECK(stock_quantity >= 0),
        CHECK(minimum_stock >= 0)
    );

    CREATE TABLE IF NOT EXISTS maintenance_schedules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        equipment_id INTEGER NOT NULL,
        maintenance_type TEXT NOT NULL,
        scheduled_date TEXT NOT NULL,
        description TEXT,
        status TEXT NOT NULL DEFAULT 'Scheduled'
            CHECK(status IN ('Scheduled', 'In Progress', 'Completed', 'Cancelled')),
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (equipment_id) REFERENCES equipment(id)
    );

    CREATE TABLE IF NOT EXISTS maintenance_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        equipment_id INTEGER NOT NULL,
        schedule_id INTEGER,
        maintenance_date TEXT NOT NULL,
        maintenance_type TEXT NOT NULL,
        description TEXT,
        technician TEXT,
        cost REAL DEFAULT 0,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (equipment_id) REFERENCES equipment(id),
        FOREIGN KEY (schedule_id) REFERENCES maintenance_schedules(id)
    );

    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        full_name TEXT NOT NULL,
        username TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'Viewer'
            CHECK(role IN ('Admin', 'Viewer')),
        is_active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );

    CREATE INDEX IF NOT EXISTS idx_equipment_status
        ON equipment(status);

    CREATE INDEX IF NOT EXISTS idx_spare_parts_number
        ON spare_parts(part_number);

    CREATE INDEX IF NOT EXISTS idx_maintenance_date
        ON maintenance_schedules(scheduled_date);

    CREATE INDEX IF NOT EXISTS idx_maintenance_equipment
        ON maintenance_history(equipment_id);
    """)

    conn.commit()
    print("\nDatabase berhasil diperbarui!")

    print("\nDaftar tabel:")
    tables = conn.execute("""
        SELECT name
        FROM sqlite_master
        WHERE type = 'table'
        ORDER BY name
    """).fetchall()

    for table in tables:
        print("-", table[0])

    total = conn.execute(
        "SELECT COUNT(*) FROM products"
    ).fetchone()[0]

    print(f"\nTotal produk KlikUT tetap: {total}")

except Exception:
    conn.rollback()
    raise

finally:
    conn.close()
