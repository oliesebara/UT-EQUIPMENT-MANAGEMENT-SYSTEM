
"""
Scraper katalog publik KlikUT untuk UT Equipment Monitor.
Jalankan dari root project:
python scraper/scrape_catalog.py

Hanya membaca katalog publik tanpa login dan tanpa melewati
CAPTCHA, autentikasi, atau proteksi akses.
"""

import re
import sqlite3
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "ut_equipment_monitor.db"

BASE_URL = (
    "https://utconnect.unitedtractors.com/"
    "part-online-transaction/catalog"
)

# Slug brand mengikuti pola URL katalog yang terlihat.
BRANDS = {
    "KOMATSU": "komatsu",
    "SCANIA": "scania",
    "TADANO": "tadano",
    "BOMAG": "bomag",
    "UD TRUCKS": "ud-trucks",
}

WAIT_AFTER_LOAD = 3500
MAX_SCROLLS = 12


def rupiah_values(text):
    values = re.findall(r"Rp\s*([\d.]+)", text, re.I)
    return [int(value.replace(".", "")) for value in values]


def parse_card(text, image_url, href, brand):
    clean = " ".join(text.split())

    part_match = re.search(
        r"Part\s*Number\s*:\s*([A-Za-z0-9./_*+-]+)",
        clean,
        re.I,
    )

    sold_match = re.search(
        r"Terjual\s*:?\s*\(?\s*([\d.]+)\s*\)?",
        clean,
        re.I,
    )

    discount_match = re.search(r"(\d{1,2})\s*%\s*OFF", clean, re.I)
    prices = rupiah_values(clean)

    # Bersihkan bagian informasi tambahan dari nama produk.
    name = re.split(
        r"Part\s*Number\s*:|Terjual\s*:|Rp\s*[\d.]",
        clean,
        maxsplit=1,
        flags=re.I,
    )[0].strip()

    if not name:
        return None

    # Hilangkan brand di awal nama jika tampil terpisah.
    name = re.sub(
        r"^(KOMATSU|SCANIA|TADANO|BOMAG|UD\s*TRUCKS)\s*",
        "",
        name,
        flags=re.I,
    ).strip()

    if not name:
        return None

    if not part_match and not prices:
        return None

    original_price = prices[0] if prices else None
    promo_price = prices[-1] if prices else None

    return {
        "product_name": name,
        "part_number": part_match.group(1) if part_match else "",
        "brand": brand,
        "image_url": image_url or "",
        "original_price": original_price,
        "discount": (
            float(discount_match.group(1))
            if discount_match else None
        ),
        "promo_price": promo_price,
        "sold_count": (
            int(sold_match.group(1).replace(".", ""))
            if sold_match else None
        ),
        "source_url": href or BASE_URL,
    }


def setup_database():
    with sqlite3.connect(DB_PATH) as conn:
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

        cur = conn.execute(
            """
            INSERT INTO sync_logs (started_at, status, message)
            VALUES (?, ?, ?)
            """,
            (
                datetime.now().isoformat(timespec="seconds"),
                "running",
                "Memulai sinkronisasi katalog seluruh brand KlikUT",
            ),
        )

        return cur.lastrowid


def get_product_card(element):
    """
    Cari elemen induk yang paling dekat dan memuat
    informasi produk serta gambar.
    """
    return element.evaluate("""
        el => {
            let node = el;

            for (let i = 0; i < 9 && node; i++) {
                const text = (node.innerText || '').trim();
                const images = [...node.querySelectorAll('img')];

                const hasProductInfo =
                    /Part\\s*Number\\s*:/i.test(text) ||
                    /Terjual/i.test(text);

                if (
                    hasProductInfo &&
                    text.length > 15 &&
                    text.length < 1800 &&
                    images.length > 0
                ) {
                    const img = images.find(
                        item => item.currentSrc || item.src
                    );

                    const link = node.querySelector('a[href]');

                    return {
                        text: text,
                        image: img
                            ? (img.currentSrc || img.src || '')
                            : '',
                        href: link ? link.href : ''
                    };
                }

                node = node.parentElement;
            }

            return null;
        }
    """)


def collect_brand(page, brand, slug):
    url = f"{BASE_URL}?{urlencode({'brand': slug})}"

    print(f"\nMengambil katalog {brand}")
    print(f"URL: {url}")

    page.goto(
        url,
        wait_until="domcontentloaded",
        timeout=60000,
    )

    page.wait_for_timeout(WAIT_AFTER_LOAD)

    # Gulir bertahap untuk memuat produk lazy-loading.
    previous_height = 0

    for _ in range(MAX_SCROLLS):
        height = page.evaluate(
            "document.body.scrollHeight"
        )

        page.evaluate(
            "window.scrollTo(0, document.body.scrollHeight)"
        )

        page.wait_for_timeout(1200)

        new_height = page.evaluate(
            "document.body.scrollHeight"
        )

        if new_height == previous_height == height:
            break

        previous_height = new_height

    # Cari elemen yang memiliki informasi part number.
    candidates = page.locator(
        "text=/Part\\s*Number\\s*:/i"
    )

    if candidates.count() == 0:
        candidates = page.locator(
            "text=/Terjual/i"
        )

    found = {}

    for index in range(min(candidates.count(), 2000)):
        try:
            element = candidates.nth(index)
            card = get_product_card(element)

            if not card:
                continue

            product = parse_card(
                card.get("text", ""),
                card.get("image", ""),
                card.get("href", ""),
                brand,
            )

            if not product:
                continue

            # Gunakan part number sebagai identitas utama.
            # Jika tidak tersedia, gunakan nama produk.
            identity = (
                product["part_number"]
                or product["product_name"]
            ).strip().lower()

            found[identity] = product

        except Exception as exc:
            print(
                f"  Elemen {index} dilewati: "
                f"{str(exc)[:120]}"
            )

    print(f"  Produk ditemukan: {len(found)}")
    return list(found.values())



def save_products(products):
    now = datetime.now().isoformat(timespec="seconds")

    with sqlite3.connect(DB_PATH) as conn:
        for product in products:
            part_number = (
                product.get("part_number") or ""
            ).strip()

            brand = product["brand"]

            if part_number:
                # Produk dengan part number:
                # gunakan kombinasi part_number + brand
                # sebagai identitas unik.
                conn.execute(
                    """
                    INSERT INTO products (
                        product_name, part_number, brand,
                        image_url, original_price, discount,
                        promo_price, sold_count, source_url,
                        last_synced
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(part_number, brand) DO UPDATE SET
                        product_name = excluded.product_name,
                        image_url = excluded.image_url,
                        original_price = excluded.original_price,
                        discount = excluded.discount,
                        promo_price = excluded.promo_price,
                        sold_count = excluded.sold_count,
                        source_url = excluded.source_url,
                        last_synced = excluded.last_synced
                    """,
                    (
                        product["product_name"],
                        part_number,
                        brand,
                        product.get("image_url", ""),
                        product.get("original_price"),
                        product.get("discount"),
                        product.get("promo_price"),
                        product.get("sold_count"),
                        product.get("source_url", ""),
                        now,
                    ),
                )

            else:
                # Produk tanpa part number:
                # cari berdasarkan nama dan brand.
                existing = conn.execute(
                    """
                    SELECT id FROM products
                    WHERE product_name = ?
                    AND brand = ?
                    AND (part_number = '' OR part_number IS NULL)
                    LIMIT 1
                    """,
                    (
                        product["product_name"],
                        brand,
                    ),
                ).fetchone()

                if existing:
                    conn.execute(
                        """
                        UPDATE products SET
                            image_url = ?,
                            original_price = ?,
                            discount = ?,
                            promo_price = ?,
                            sold_count = ?,
                            source_url = ?,
                            last_synced = ?
                        WHERE id = ?
                        """,
                        (
                            product.get("image_url", ""),
                            product.get("original_price"),
                            product.get("discount"),
                            product.get("promo_price"),
                            product.get("sold_count"),
                            product.get("source_url", ""),
                            now,
                            existing[0],
                        ),
                    )

                else:
                    # NULL diperbolehkan berulang oleh UNIQUE
                    # SQLite, tidak seperti string kosong.
                    conn.execute(
                        """
                        INSERT INTO products (
                            product_name, part_number, brand,
                            image_url, original_price, discount,
                            promo_price, sold_count, source_url,
                            last_synced
                        )
                        VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            product["product_name"],
                            brand,
                            product.get("image_url", ""),
                            product.get("original_price"),
                            product.get("discount"),
                            product.get("promo_price"),
                            product.get("sold_count"),
                            product.get("source_url", ""),
                            now,
                        ),
                    )


def main():
    DB_PATH.parent.mkdir(exist_ok=True)
    log_id = setup_database()

    all_products = []
    errors = []

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True
            )

            page = browser.new_page(
                viewport={
                    "width": 1440,
                    "height": 1000,
                }
            )

            for brand, slug in BRANDS.items():
                try:
                    products = collect_brand(
                        page,
                        brand,
                        slug,
                    )
                    all_products.extend(products)

                except Exception as exc:
                    message = f"{brand}: {str(exc)[:200]}"
                    errors.append(message)
                    print(f"  GAGAL: {message}")

            browser.close()

        # Hilangkan duplikasi antar hasil pengambilan.
        unique_products = {}

        for product in all_products:
            key = (
                product["brand"],
                product["part_number"]
                or product["product_name"],
            )
            unique_products[key] = product

        final_products = list(unique_products.values())

        save_products(final_products)

        now = datetime.now().isoformat(timespec="seconds")

        status = (
            "success"
            if final_products and not errors
            else "partial"
            if final_products
            else "needs_review"
        )

        message = (
            "Sinkronisasi katalog seluruh brand selesai."
        )

        if errors:
            message += " Brand dengan kendala: " + "; ".join(errors)

        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """
                UPDATE sync_logs
                SET finished_at = ?,
                    status = ?,
                    products_found = ?,
                    message = ?
                WHERE id = ?
                """,
                (
                    now,
                    status,
                    len(final_products),
                    message,
                    log_id,
                ),
            )

            total = conn.execute(
                "SELECT COUNT(*) FROM products"
            ).fetchone()[0]

        print("\n================================")
        print("SINKRONISASI KATALOG SELESAI")
        print("================================")
        print(f"Produk ditemukan: {len(final_products)}")
        print(f"Total produk di database: {total}")
        print(f"Status: {status}")
        print(message)

    except Exception as exc:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """
                UPDATE sync_logs
                SET finished_at = ?,
                    status = ?,
                    message = ?
                WHERE id = ?
                """,
                (
                    datetime.now().isoformat(timespec="seconds"),
                    "error",
                    str(exc),
                    log_id,
                ),
            )

        raise


if __name__ == "__main__":
    main()
