from pathlib import Path
from datetime import datetime
import json, re, shutil, sqlite3

BASE_DIR = Path(__file__).resolve().parent
JSON_PATH = BASE_DIR / "products_chrome_loop_20261208_211956.json"
DB_PATH = BASE_DIR / "ut_equipment_monitor.db"

def as_int(value):
    if value is None or value == "":
        return None
    try:
        return int(round(float(str(value).replace(",", "").strip())))
    except (TypeError, ValueError):
        return None

def as_float(value):
    if value is None or value == "":
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", str(value).replace(",", ""))
    return float(match.group()) if match else None

def main():
    if not JSON_PATH.exists():
        raise FileNotFoundError(f"File JSON tidak ditemukan: {JSON_PATH}")
    if not DB_PATH.exists():
        raise FileNotFoundError(f"Database tidak ditemukan: {DB_PATH}")

    payload = json.loads(JSON_PATH.read_text(encoding="utf-8"))
    products = payload.get("products", [])
    if not products:
        raise ValueError("JSON tidak berisi daftar products.")

    backup = DB_PATH.with_name(
        f"{DB_PATH.stem}_backup_{datetime.now():%Y%m%d_%H%M%S}{DB_PATH.suffix}"
    )
    shutil.copy2(DB_PATH, backup)
    now = datetime.now().isoformat(timespec="seconds")
    conn = sqlite3.connect(DB_PATH)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(products)")}
        if "category" not in columns:
            conn.execute("ALTER TABLE products ADD COLUMN category TEXT")

        inserted = updated = skipped = 0
        for p in products:
            part = str(p.get("material_number") or "").strip()
            name = str(p.get("product_name") or "").strip()
            brand = str(p.get("brand") or "").strip()
            if not part or not name:
                skipped += 1
                continue
            old = conn.execute(
                "SELECT id FROM products WHERE part_number=? AND COALESCE(brand,'')=?",
                (part, brand)
            ).fetchone()
            values = (
                name, part, brand, p.get("image_url"), as_int(p.get("base_price")),
                as_float(p.get("discount_percent")), as_int(p.get("promotion_price")),
                as_int(p.get("product_sold")),
                "https://utconnect.unitedtractors.com/part-online-transaction/catalog",
                payload.get("created_at", now), p.get("category")
            )
            if old:
                conn.execute("""
                    UPDATE products SET product_name=?, part_number=?, brand=?, image_url=?,
                    original_price=?, discount=?, promo_price=?, sold_count=?, source_url=?,
                    last_synced=?, category=? WHERE id=?
                """, values + (old[0],))
                updated += 1
            else:
                conn.execute("""
                    INSERT INTO products
                    (product_name, part_number, brand, image_url, original_price, discount,
                     promo_price, sold_count, source_url, last_synced, category)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, values)
                inserted += 1

        conn.execute("""
            INSERT INTO sync_logs (started_at, finished_at, status, products_found, message)
            VALUES (?, ?, 'success', ?, ?)
        """, (
            now, now, inserted + updated,
            f"Import KlikUT: {inserted} baru, {updated} diperbarui, {skipped} dilewati."
        ))
        conn.commit()
        total = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        print(f"Import selesai. Baru: {inserted}; diperbarui: {updated}; dilewati: {skipped}")
        print(f"Total produk di database: {total}")
        print(f"Backup database: {backup}")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

if __name__ == "__main__":
    main()
