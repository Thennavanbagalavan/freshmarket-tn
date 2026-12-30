"""FreshMarket TN - Full-Stack Web Server & REST API.

Serves:
- Static React + Tailwind CSS SPA from ./static/
- Uploaded product images from ./uploads/
- Public Market Rates, District Comparison, Price History, CSV Export APIs
- Secure Admin Authentication (PBKDF2 + HttpOnly HMAC cookies) & Admin CRUD APIs
- Scheduled AGMARKNET / e-NAM / TNAMB live market sync service
"""

import csv
import io
import json
import mimetypes
import os
import re
import sqlite3
import urllib.parse
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple

from db.generate_svgs import ensure_product_svgs
from db.seed import init_and_seed
from services.auth import (
    SESSION_COOKIE_NAME,
    create_session_token,
    parse_cookies,
    verify_password,
    verify_session_token,
)
from services.market_sync import MarketSyncService, now_ist_iso, today_ist_date

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(BASE_DIR, ".env")
DB_PATH = os.path.join(BASE_DIR, "db", "freshmarket.db")


def load_dotenv_file() -> None:
    if not os.path.isfile(ENV_PATH):
        return
    with open(ENV_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


def save_env_key(key: str, value: str) -> None:
    lines = []
    found = False
    if os.path.isfile(ENV_PATH):
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip().startswith(f"{key}="):
                    lines.append(f"{key}={value}\n")
                    found = True
                else:
                    lines.append(line)
    if not found:
        lines.append(f"{key}={value}\n")
    with open(ENV_PATH, "w", encoding="utf-8") as f:
        f.writelines(lines)
    os.environ[key] = value


load_dotenv_file()
SCHEMA_PATH = os.path.join(BASE_DIR, "db", "schema_sqlite.sql")
STATIC_DIR = os.path.join(BASE_DIR, "static")
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
IST = timezone(timedelta(hours=5, minutes=30))

SYNC_SERVICE: Optional[MarketSyncService] = None


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def slugify(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")
    return s or f"product-{int(datetime.now().timestamp())}"


class FreshMarketHandler(BaseHTTPRequestHandler):
    server_version = "FreshMarketTN/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        # Concise server logging
        print(f"[{now_ist_iso()}] {self.address_string()} - {format % args}")

    def _send_json(self, data: Any, status: int = 200, extra_headers: Optional[Dict[str, str]] = None) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> Optional[dict]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 5 * 1024 * 1024:
                return None
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return None

    def _get_session_user(self) -> Optional[dict]:
        cookies = parse_cookies(self.headers.get("Cookie"))
        token = cookies.get(SESSION_COOKIE_NAME)
        return verify_session_token(token) if token else None

    def _require_admin(self) -> Optional[dict]:
        user = self._get_session_user()
        if not user:
            self._send_json({"error": "Authentication required"}, status=401)
            return None
        return user

    # ------------------------------------------------------------------
    # HTTP Method Routers
    # ------------------------------------------------------------------
    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path.startswith("/api/"):
            self._handle_api_get(path, qs)
            return

        if path.startswith("/uploads/"):
            self._serve_file(UPLOAD_DIR, path[len("/uploads/"):])
            return

        # Serve static assets or SPA fallback
        rel = path.lstrip("/") or "index.html"
        full_path = os.path.normpath(os.path.join(STATIC_DIR, rel))
        if not full_path.startswith(os.path.normpath(STATIC_DIR)) or not os.path.isfile(full_path):
            rel = "index.html"
        self._serve_file(STATIC_DIR, rel)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        self._handle_api_post(path)

    def do_PUT(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        self._handle_api_put(path)

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        self._handle_api_delete(path)

    def _serve_file(self, root_dir: str, rel_path: str) -> None:
        safe_path = os.path.normpath(os.path.join(root_dir, rel_path))
        if not safe_path.startswith(os.path.normpath(root_dir)) or not os.path.isfile(safe_path):
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        ctype, _ = mimetypes.guess_type(safe_path)
        if safe_path.endswith(".svg"):
            ctype = "image/svg+xml"
        elif safe_path.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif safe_path.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif not ctype:
            ctype = "application/octet-stream"

        with open(safe_path, "rb") as f:
            data = f.read()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # ------------------------------------------------------------------
    # GET API Handlers
    # ------------------------------------------------------------------
    def _handle_api_get(self, path: str, qs: Dict[str, list]) -> None:
        if path == "/api/health":
            self._send_json({"status": "ok", "server_time": now_ist_iso(), "timezone": "IST"})
            return

        if path == "/api/auth/me":
            user = self._get_session_user()
            if not user:
                self._send_json({"authenticated": False}, status=401)
                return
            self._send_json({"authenticated": True, "user": {"username": user["usr"], "role": user["role"]}})
            return

        if path == "/api/meta":
            self._api_meta()
            return

        if path == "/api/products":
            self._api_products()
            return

        if path == "/api/prices":
            self._api_prices(qs)
            return

        if path == "/api/compare":
            self._api_compare(qs)
            return

        if path == "/api/history":
            self._api_history(qs)
            return

        if path == "/api/export/csv":
            self._api_export_csv(qs)
            return

        if path == "/api/admin/sources":
            if not self._require_admin():
                return
            conn = get_db()
            rows = [dict(r) for r in conn.execute("SELECT * FROM data_sources ORDER BY id")]
            conn.close()
            self._send_json(
                {
                    "sources": rows,
                    "key_configured": bool(os.environ.get("DATA_GOV_API_KEY", "").strip()),
                    "sync_interval_seconds": SYNC_SERVICE.sync_interval_seconds if SYNC_SERVICE else 3600,
                }
            )
            return

        if path == "/api/admin/history":
            if not self._require_admin():
                return
            conn = get_db()
            rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT ph.*, p.name_en AS product_en, p.name_ta AS product_ta, p.category,
                           d.name_en AS district_en, m.name_en AS market_en
                    FROM price_history ph
                    JOIN products p ON p.id = ph.product_id
                    JOIN districts d ON d.id = ph.district_id
                    JOIN markets m ON m.id = ph.market_id
                    ORDER BY ph.id DESC
                    LIMIT 120
                    """
                )
            ]
            conn.close()
            self._send_json({"history": rows})
            return

        self._send_json({"error": "Not found"}, status=404)

    def _api_meta(self) -> None:
        conn = get_db()
        districts = [dict(r) for r in conn.execute("SELECT * FROM districts ORDER BY name_en")]
        markets = [dict(r) for r in conn.execute("SELECT * FROM markets WHERE is_active = 1 ORDER BY name_en")]
        sources = [dict(r) for r in conn.execute("SELECT * FROM data_sources ORDER BY id")]

        fruit_count = conn.execute("SELECT COUNT(*) FROM products WHERE category='fruit' AND is_active=1").fetchone()[0]
        veg_count = conn.execute("SELECT COUNT(*) FROM products WHERE category='vegetable' AND is_active=1").fetchone()[0]
        total_prices = conn.execute("SELECT COUNT(*) FROM market_prices WHERE is_available=1").fetchone()[0]
        live_count = conn.execute("SELECT COUNT(*) FROM market_prices WHERE source_mode='live_api' AND is_available=1").fetchone()[0]
        admin_count = conn.execute("SELECT COUNT(*) FROM market_prices WHERE source_mode='admin_manual' AND is_available=1").fetchone()[0]
        demo_count = conn.execute("SELECT COUNT(*) FROM market_prices WHERE source_mode='demo_preview' AND is_available=1").fetchone()[0]
        last_upd = conn.execute("SELECT MAX(updated_at) FROM market_prices").fetchone()[0]
        conn.execute("CREATE TABLE IF NOT EXISTS site_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        settings_rows = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM site_settings")}
        conn.close()

        self._send_json(
            {
                "server_time": now_ist_iso(),
                "districts": districts,
                "markets": markets,
                "data_sources": sources,
                "site_settings": {
                    "site_logo_url": settings_rows.get("site_logo_url", ""),
                    "site_favicon_url": settings_rows.get("site_favicon_url", "/favicon.svg"),
                    "icon_search": settings_rows.get("icon_search", "🔍"),
                    "icon_admin": settings_rows.get("icon_admin", "🔐"),
                    "icon_fruits": settings_rows.get("icon_fruits", "🍎"),
                    "icon_vegetables": settings_rows.get("icon_vegetables", "🍅"),
                    "icon_district": settings_rows.get("icon_district", "📍"),
                    "icon_clock": settings_rows.get("icon_clock", "🕒"),
                    "icon_edit": settings_rows.get("icon_edit", "✏️"),
                    "icon_delete": settings_rows.get("icon_delete", "🗑️"),
                    "icon_photo": settings_rows.get("icon_photo", "📷"),
                    "icon_whatsapp": settings_rows.get("icon_whatsapp", "💬"),
                    "icon_print": settings_rows.get("icon_print", "🖨️"),
                    "icon_download": settings_rows.get("icon_download", "⬇️"),
                    "icon_refresh": settings_rows.get("icon_refresh", "🔄"),
                    "icon_history": settings_rows.get("icon_history", "📈"),
                    "icon_compare": settings_rows.get("icon_compare", "📊"),
                },
                "stats": {
                    "total_districts": len(districts),
                    "total_fruits": fruit_count,
                    "total_vegetables": veg_count,
                    "total_price_entries": total_prices,
                    "live_api_entries": live_count,
                    "admin_verified_entries": admin_count,
                    "demo_preview_entries": demo_count,
                    "last_updated": last_upd or now_ist_iso(),
                    "auto_sync_enabled": bool(os.environ.get("DATA_GOV_API_KEY", "").strip()),
                    "next_sync_at": SYNC_SERVICE.next_sync_at if SYNC_SERVICE else None,
                    "sync_interval_seconds": SYNC_SERVICE.sync_interval_seconds if SYNC_SERVICE else 3600,
                },
            }
        )

    def _api_products(self) -> None:
        conn = get_db()
        rows = [dict(r) for r in conn.execute("SELECT * FROM products WHERE is_active = 1 ORDER BY category, name_en")]
        conn.close()
        self._send_json({"products": rows})

    def _query_prices(self, qs: Dict[str, list]) -> list:
        district_id = qs.get("district_id", [None])[0]
        market_id = qs.get("market_id", [None])[0]
        category = qs.get("category", [None])[0]
        search = (qs.get("search", [""])[0] or "").strip().lower()
        sort = qs.get("sort", ["popular"])[0]
        popular_only = qs.get("popular_only", ["0"])[0] == "1"

        sql = """
            SELECT
                mp.id AS price_id,
                mp.wholesale_price,
                mp.previous_price,
                mp.min_price,
                mp.max_price,
                mp.unit,
                mp.data_source,
                mp.source_mode,
                mp.is_available,
                mp.updated_at,
                p.id AS product_id,
                p.slug,
                p.name_en AS product_en,
                p.name_ta AS product_ta,
                p.category,
                p.image_url,
                p.is_popular,
                d.id AS district_id,
                d.name_en AS district_en,
                d.name_ta AS district_ta,
                m.id AS market_id,
                m.name_en AS market_en,
                m.name_ta AS market_ta
            FROM market_prices mp
            JOIN products p ON p.id = mp.product_id
            JOIN districts d ON d.id = mp.district_id
            JOIN markets m ON m.id = mp.market_id
            WHERE p.is_active = 1
        """
        params = []
        if district_id and district_id != "all":
            sql += " AND d.id = ?"
            params.append(int(district_id))
        if market_id and market_id != "all":
            sql += " AND m.id = ?"
            params.append(int(market_id))
        if category and category in ("fruit", "vegetable"):
            sql += " AND p.category = ?"
            params.append(category)
        if popular_only:
            sql += " AND p.is_popular = 1"
        if search:
            sql += " AND (LOWER(p.name_en) LIKE ? OR p.name_ta LIKE ? OR LOWER(d.name_en) LIKE ?)"
            like = f"%{search}%"
            params.extend([like, like, like])

        conn = get_db()
        rows = [dict(r) for r in conn.execute(sql, params)]
        conn.close()

        for r in rows:
            if r["is_available"] and r["wholesale_price"] is not None and r["previous_price"] is not None:
                diff = round(r["wholesale_price"] - r["previous_price"], 2)
                pct = round((diff / r["previous_price"]) * 100, 1) if r["previous_price"] > 0 else 0.0
                r["price_diff"] = diff
                r["price_diff_pct"] = pct
            else:
                r["price_diff"] = None
                r["price_diff_pct"] = None

        if sort == "lowest":
            rows.sort(key=lambda x: (0 if x["is_available"] else 1, x["wholesale_price"] or 999999))
        elif sort == "highest":
            rows.sort(key=lambda x: (0 if x["is_available"] else 1, -(x["wholesale_price"] or 0)))
        elif sort == "increase":
            rows.sort(key=lambda x: (0 if x["price_diff"] is not None else 1, -(x["price_diff"] or -999999)))
        elif sort == "decrease":
            rows.sort(key=lambda x: (0 if x["price_diff"] is not None else 1, (x["price_diff"] or 999999)))
        else:
            rows.sort(key=lambda x: (-x["is_popular"], x["product_en"]))

        return rows

    def _api_prices(self, qs: Dict[str, list]) -> None:
        rows = self._query_prices(qs)
        self._send_json({"prices": rows, "count": len(rows), "fetched_at": now_ist_iso()})

    def _api_compare(self, qs: Dict[str, list]) -> None:
        product_id = qs.get("product_id", [None])[0]
        conn = get_db()
        if not product_id:
            first = conn.execute("SELECT id FROM products WHERE is_active=1 ORDER BY is_popular DESC, id LIMIT 1").fetchone()
            product_id = first["id"] if first else 1
        else:
            product_id = int(product_id)

        product = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT mp.wholesale_price, mp.previous_price, mp.unit, mp.data_source, mp.source_mode,
                       mp.is_available, mp.updated_at,
                       d.id AS district_id, d.name_en AS district_en, d.name_ta AS district_ta,
                       m.name_en AS market_en, m.name_ta AS market_ta
                FROM market_prices mp
                JOIN districts d ON d.id = mp.district_id
                JOIN markets m ON m.id = mp.market_id
                WHERE mp.product_id = ?
                ORDER BY d.name_en
                """,
                (product_id,),
            )
        ]
        conn.close()

        valid_prices = [r["wholesale_price"] for r in rows if r["is_available"] and r["wholesale_price"] is not None]
        summary = {
            "min_price": min(valid_prices) if valid_prices else None,
            "max_price": max(valid_prices) if valid_prices else None,
            "avg_price": round(sum(valid_prices) / len(valid_prices), 2) if valid_prices else None,
            "available_districts": len(valid_prices),
        }
        self._send_json(
            {
                "product": dict(product) if product else None,
                "comparison": rows,
                "summary": summary,
            }
        )

    def _api_history(self, qs: Dict[str, list]) -> None:
        product_id = int(qs.get("product_id", ["1"])[0])
        district_id = int(qs.get("district_id", ["3"])[0])  # Default Chennai (id=3)
        range_type = qs.get("range", ["weekly"])[0]
        days = 7 if range_type == "daily" else (14 if range_type == "weekly" else 30)

        since_date = (datetime.now(IST) - timedelta(days=days)).strftime("%Y-%m-%d")
        conn = get_db()
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT recorded_date, AVG(wholesale_price) AS price, MAX(data_source) AS data_source, MAX(source_mode) AS source_mode
                FROM price_history
                WHERE product_id = ? AND district_id = ? AND recorded_date >= ?
                GROUP BY recorded_date
                ORDER BY recorded_date ASC
                """,
                (product_id, district_id, since_date),
            )
        ]
        product = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        district = conn.execute("SELECT * FROM districts WHERE id = ?", (district_id,)).fetchone()
        conn.close()

        for r in rows:
            r["price"] = round(r["price"], 2)

        self._send_json(
            {
                "product": dict(product) if product else None,
                "district": dict(district) if district else None,
                "range": range_type,
                "series": rows,
            }
        )

    def _api_export_csv(self, qs: Dict[str, list]) -> None:
        rows = self._query_prices(qs)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "Product (EN)",
                "Product (TA)",
                "Category",
                "District",
                "Market",
                "Today Price (INR)",
                "Previous Price (INR)",
                "Change (INR)",
                "Unit",
                "Data Source",
                "Updated At",
            ]
        )
        for r in rows:
            writer.writerow(
                [
                    r["product_en"],
                    r["product_ta"],
                    r["category"],
                    r["district_en"],
                    r["market_en"],
                    r["wholesale_price"] if r["is_available"] else "Unavailable",
                    r["previous_price"] if r["is_available"] else "Unavailable",
                    r["price_diff"] if r["price_diff"] is not None else "-",
                    r["unit"],
                    r["data_source"],
                    r["updated_at"],
                ]
            )
        # UTF-8 BOM for Excel compatibility with Tamil script
        csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="freshmarket-tn-{today_ist_date()}.csv"')
        self.send_header("Content-Length", str(len(csv_bytes)))
        self.end_headers()
        self.wfile.write(csv_bytes)

    # ------------------------------------------------------------------
    # POST / PUT / DELETE API Handlers
    # ------------------------------------------------------------------
    def _handle_api_post(self, path: str) -> None:
        if path == "/api/auth/login":
            body = self._read_json_body() or {}
            username = (body.get("username") or "").strip()
            password = body.get("password") or ""
            conn = get_db()
            user = conn.execute(
                "SELECT * FROM admin_users WHERE username = ? AND is_active = 1",
                (username,),
            ).fetchone()
            if not user or not verify_password(password, user["password_hash"]):
                conn.close()
                self._send_json({"error": "Invalid username or password"}, status=401)
                return
            conn.execute("UPDATE admin_users SET last_login_at = ? WHERE id = ?", (now_ist_iso(), user["id"]))
            conn.commit()
            conn.close()

            token = create_session_token(user["id"], user["username"], user["role"])
            cookie = f"{SESSION_COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=43200"
            self._send_json(
                {"ok": True, "user": {"username": user["username"], "role": user["role"], "full_name": user["full_name"]}},
                extra_headers={"Set-Cookie": cookie},
            )
            return

        if path == "/api/auth/logout":
            cookie = f"{SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            self._send_json({"ok": True}, extra_headers={"Set-Cookie": cookie})
            return

        if path == "/api/contact":
            body = self._read_json_body() or {}
            if not body.get("name") or not body.get("message"):
                self._send_json({"error": "Name and message are required"}, status=400)
                return
            self._send_json({"ok": True, "message": "Thank you! Your inquiry has been received by FreshMarket TN."})
            return

        # All routes below require admin authentication
        if not self._require_admin():
            return

        if path == "/api/admin/products":
            body = self._read_json_body() or {}
            name_en = (body.get("name_en") or "").strip()
            name_ta = (body.get("name_ta") or name_en).strip()
            category = body.get("category", "vegetable")
            unit = body.get("unit", "kg")
            image_url = (body.get("image_url") or "/images/products/tomato.svg").strip()
            is_popular = 1 if body.get("is_popular") else 0

            if not name_en or category not in ("fruit", "vegetable"):
                self._send_json({"error": "Valid name_en and category (fruit/vegetable) required"}, status=400)
                return

            slug = slugify(name_en)
            conn = get_db()
            try:
                cur = conn.execute(
                    """
                    INSERT INTO products (slug, name_en, name_ta, category, unit, image_url, is_popular, is_active)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    (slug, name_en, name_ta, category, unit, image_url, is_popular),
                )
                pid = cur.lastrowid
                conn.commit()
                prod = dict(conn.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone())
                self._send_json({"ok": True, "product": prod}, status=201)
            except sqlite3.IntegrityError:
                self._send_json({"error": "Product with this name already exists"}, status=409)
            finally:
                conn.close()
            return

        if path == "/api/admin/upload":
            body = self._read_json_body() or {}
            filename = os.path.basename(body.get("filename") or "upload.png")
            data_url = body.get("data_url") or ""
            if "," not in data_url:
                self._send_json({"error": "Invalid image data_url"}, status=400)
                return
            import base64
            _, b64 = data_url.split(",", 1)
            ext = os.path.splitext(filename)[1].lower()
            if ext not in (".png", ".jpg", ".jpeg", ".webp", ".svg"):
                ext = ".png"
            safe_name = f"prod_{int(datetime.now().timestamp())}{ext}"
            os.makedirs(UPLOAD_DIR, exist_ok=True)
            with open(os.path.join(UPLOAD_DIR, safe_name), "wb") as f:
                f.write(base64.b64decode(b64))
            self._send_json({"ok": True, "image_url": f"/uploads/{safe_name}"})
            return

        if path == "/api/admin/prices":
            body = self._read_json_body() or {}
            try:
                product_id = int(body["product_id"])
                district_id = int(body["district_id"])
                market_id = int(body["market_id"])
                wholesale_price = float(body["wholesale_price"])
                previous_price = float(body.get("previous_price") or wholesale_price)
                unit = (body.get("unit") or "kg").strip()
            except (KeyError, TypeError, ValueError):
                self._send_json({"error": "Invalid price submission fields"}, status=400)
                return

            ts = now_ist_iso()
            today_str = today_ist_date()
            conn = get_db()
            conn.execute(
                """
                INSERT INTO market_prices (
                    product_id, district_id, market_id, wholesale_price, previous_price,
                    min_price, max_price, unit, data_source, source_mode, is_available, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Admin Verified Entry', 'admin_manual', 1, ?)
                ON CONFLICT(product_id, market_id) DO UPDATE SET
                    wholesale_price = excluded.wholesale_price,
                    previous_price = excluded.previous_price,
                    unit = excluded.unit,
                    data_source = 'Admin Verified Entry',
                    source_mode = 'admin_manual',
                    is_available = 1,
                    updated_at = excluded.updated_at
                """,
                (product_id, district_id, market_id, wholesale_price, previous_price, wholesale_price, wholesale_price, unit, ts),
            )
            conn.execute(
                """
                INSERT INTO price_history (
                    product_id, district_id, market_id, wholesale_price, previous_price,
                    unit, data_source, source_mode, recorded_date, recorded_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'Admin Verified Entry', 'admin_manual', ?, ?)
                """,
                (product_id, district_id, market_id, wholesale_price, previous_price, unit, today_str, ts),
            )
            conn.commit()
            conn.close()
            self._send_json({"ok": True, "updated_at": ts})
            return

        if path == "/api/admin/sources/sync":
            if SYNC_SERVICE:
                res = SYNC_SERVICE.sync_all_sources()
                self._send_json({"ok": True, "sync": res})
            else:
                self._send_json({"error": "Sync service not initialized"}, status=500)
            return

        if path == "/api/admin/sources/config":
            body = self._read_json_body() or {}
            api_key = (body.get("api_key") or "").strip()
            try:
                interval = max(300, int(body.get("sync_interval_seconds") or 3600))
            except (TypeError, ValueError):
                interval = 3600

            if api_key:
                save_env_key("DATA_GOV_API_KEY", api_key)
            save_env_key("SYNC_INTERVAL_SECONDS", str(interval))
            if SYNC_SERVICE:
                SYNC_SERVICE.sync_interval_seconds = interval
                sync_res = SYNC_SERVICE.sync_all_sources()
            else:
                sync_res = {}
            self._send_json({"ok": True, "sync": sync_res})
            return

        if path == "/api/admin/import-csv":
            body = self._read_json_body() or {}
            csv_text = body.get("csv_text") or ""
            if not csv_text.strip():
                self._send_json({"error": "Empty CSV content"}, status=400)
                return
            reader = csv.DictReader(io.StringIO(csv_text.strip()))
            conn = get_db()
            products = {r["name_en"].lower(): r["id"] for r in conn.execute("SELECT id, name_en FROM products")}
            districts = {r["name_en"].lower(): r["id"] for r in conn.execute("SELECT id, name_en FROM districts")}
            ts = now_ist_iso()
            today_str = today_ist_date()
            imported = 0

            for row in reader:
                pname = (row.get("product") or row.get("Product (EN)") or "").strip().lower()
                dname = (row.get("district") or row.get("District") or "").strip().lower()
                if pname not in products or dname not in districts:
                    continue
                try:
                    price = float(row.get("price") or row.get("Today Price (INR)") or 0)
                    prev = float(row.get("previous_price") or row.get("Previous Price (INR)") or price)
                except ValueError:
                    continue
                if price <= 0:
                    continue
                pid = products[pname]
                did = districts[dname]
                mkt = conn.execute("SELECT id FROM markets WHERE district_id = ? LIMIT 1", (did,)).fetchone()
                if not mkt:
                    continue
                mid = mkt["id"]
                conn.execute(
                    """
                    INSERT INTO market_prices (
                        product_id, district_id, market_id, wholesale_price, previous_price,
                        unit, data_source, source_mode, is_available, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, 'kg', 'Admin CSV Import', 'admin_manual', 1, ?)
                    ON CONFLICT(product_id, market_id) DO UPDATE SET
                        wholesale_price = excluded.wholesale_price,
                        previous_price = excluded.previous_price,
                        data_source = 'Admin CSV Import',
                        source_mode = 'admin_manual',
                        is_available = 1,
                        updated_at = excluded.updated_at
                    """,
                    (pid, did, mid, price, prev, ts),
                )
                conn.execute(
                    """
                    INSERT INTO price_history (
                        product_id, district_id, market_id, wholesale_price, previous_price,
                        unit, data_source, source_mode, recorded_date, recorded_at
                    )
                    VALUES (?, ?, ?, ?, ?, 'kg', 'Admin CSV Import', 'admin_manual', ?, ?)
                    """,
                    (pid, did, mid, price, prev, today_str, ts),
                )
                imported += 1
            conn.commit()
            conn.close()
            self._send_json({"ok": True, "imported": imported})
            return

        if path == "/api/admin/site-settings":
            body = self._read_json_body() or {}
            allowed_keys = (
                "site_logo_url",
                "site_favicon_url",
                "icon_search",
                "icon_admin",
                "icon_fruits",
                "icon_vegetables",
                "icon_district",
                "icon_clock",
                "icon_edit",
                "icon_delete",
                "icon_photo",
                "icon_whatsapp",
                "icon_print",
                "icon_download",
                "icon_refresh",
                "icon_history",
                "icon_compare",
            )
            conn = get_db()
            conn.execute("CREATE TABLE IF NOT EXISTS site_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            saved = {}
            for k in allowed_keys:
                if k in body:
                    val = (body.get(k) or "").strip()
                    conn.execute(
                        "INSERT INTO site_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (k, val),
                    )
                    saved[k] = val
            conn.commit()
            conn.close()
            self._send_json({"ok": True, "saved": saved})
            return

        self._send_json({"error": "Not found"}, status=404)

    def _handle_api_put(self, path: str) -> None:
        if not self._require_admin():
            return
        m = re.match(r"^/api/admin/products/(\d+)$", path)
        if not m:
            self._send_json({"error": "Not found"}, status=404)
            return
        pid = int(m.group(1))
        body = self._read_json_body() or {}
        conn = get_db()
        existing = conn.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
        if not existing:
            conn.close()
            self._send_json({"error": "Product not found"}, status=404)
            return
        name_en = (body.get("name_en") or existing["name_en"]).strip()
        name_ta = (body.get("name_ta") or existing["name_ta"]).strip()
        category = body.get("category") or existing["category"]
        unit = body.get("unit") or existing["unit"]
        image_url = (body.get("image_url") or existing["image_url"]).strip()
        is_popular = 1 if body.get("is_popular", existing["is_popular"]) else 0

        conn.execute(
            """
            UPDATE products
            SET name_en = ?, name_ta = ?, category = ?, unit = ?, image_url = ?, is_popular = ?
            WHERE id = ?
            """,
            (name_en, name_ta, category, unit, image_url, is_popular, pid),
        )
        conn.commit()
        updated = dict(conn.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone())
        conn.close()
        self._send_json({"ok": True, "product": updated})

    def _handle_api_delete(self, path: str) -> None:
        if not self._require_admin():
            return
        m = re.match(r"^/api/admin/products/(\d+)$", path)
        if not m:
            self._send_json({"error": "Not found"}, status=404)
            return
        pid = int(m.group(1))
        conn = get_db()
        conn.execute("DELETE FROM products WHERE id = ?", (pid,))
        conn.commit()
        conn.close()
        self._send_json({"ok": True})


def main() -> None:
    global SYNC_SERVICE
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    ensure_product_svgs(BASE_DIR)
    init_and_seed(DB_PATH, SCHEMA_PATH)

    interval = int(os.environ.get("SYNC_INTERVAL_SECONDS", "3600"))
    SYNC_SERVICE = MarketSyncService(DB_PATH, sync_interval_seconds=interval)
    SYNC_SERVICE.start_scheduler()

    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0" if os.environ.get("RENDER") or os.environ.get("RAILWAY_ENVIRONMENT") else "127.0.0.1")
    server = ThreadingHTTPServer((host, port), FreshMarketHandler)
    print(f"FreshMarket TN running at http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down FreshMarket TN...")
        SYNC_SERVICE.stop_scheduler()
        server.server_close()


if __name__ == "__main__":
    main()
