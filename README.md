# FreshMarket TN – Live Fruits & Vegetables Wholesale Market Price Website

A bilingual (**Tamil primary / English secondary**), full-stack wholesale market price dashboard covering **all 38 districts of Tamil Nadu**, **14 fruits**, and **20 vegetables** in Indian Rupees (₹).

## Quick Start (Local)

```powershell
cd C:\Users\Admin\.gemini\antigravity\scratch\freshmarket-tn
python server.py
```

Open **http://127.0.0.1:8000** in your browser.

## Default Admin Credentials (Local Dev)
Set via environment variables `ADMIN_USERNAME` and `ADMIN_PASSWORD` (see `.env.example`):
- **Username**: `admin`
- **Password**: `FreshMarket@TN2026`

Authentication uses salted **PBKDF2-HMAC-SHA256** password hashing and **HMAC-SHA256 signed `HttpOnly` session cookies**. Passwords and API keys are never exposed in frontend JavaScript.

## Connecting Live AGMARKNET Data
Set your official `data.gov.in` API key in the environment before starting `server.py`:
```powershell
$env:DATA_GOV_API_KEY="your-official-api-key"
python server.py
```
- When `DATA_GOV_API_KEY` is configured, the background scheduler and the Admin **"Trigger Live Sync Now"** button fetch Tamil Nadu daily wholesale mandi rates from AGMARKNET, convert Quintal prices to per-kg, and mark those records as **`LIVE AGMARKNET`**.
- Without an API key, preview prices are clearly badged **`DEMO PREVIEW`**, and unavailable entries display **"Data currently unavailable"**.

## Database Tables (7 Tables)
Implemented in SQLite (`db/schema_sqlite.sql`) and ready for PostgreSQL / Supabase (`db/schema_postgres.sql`):
1. `products`
2. `districts`
3. `markets`
4. `market_prices`
5. `price_history`
6. `admin_users`
7. `data_sources`
