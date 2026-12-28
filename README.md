# A B Traders backend

FastAPI app behind thermalpaperlabels.com: the product list (`GET /products`) and enquiries (`POST /inquiries`),
stored in Supabase Postgres (`DATABASE_URL`), with an email to the owner for each enquiry.

## Settings (environment variables)

| Variable | What it does | Default |
|---|---|---|
| `DATABASE_URL` | The database | local SQLite `test.db` |
| `ADMIN_API_KEY` | Key for changing products (header `X-Admin-Key`). Unset: product changes are off. | unset |
| `ALLOWED_ORIGINS` | Sites a browser may call the API from, comma separated | thermalpaperlabels.com, www., localhost |
| `ALLOWED_ORIGIN_REGEX` | Pattern for preview sites | `https://roll-ready-custom*.vercel.app` |
| `INQUIRY_RATE_LIMIT`, `INQUIRY_RATE_WINDOW` | Enquiries allowed per visitor, per seconds | 5 per 600 |
| `STAFF_API_KEY` | The staff password for the staff quote (header `X-Staff-Key`). Unset: the staff quote is off. | unset |
| `GMAIL_SENDER`, `GMAIL_APP_PASSWORD`, `NOTIFY_EMAIL` | Enquiry email | unset: no email |
| `FIRM_ADDRESS`, `FIRM_PHONE` | The address and phone printed on quotations and proforma invoices | those on the website |
| `BANK_ACCOUNT_NAME`, `BANK_NAME`, `BANK_ACCOUNT_NO`, `BANK_IFSC`, `BANK_UPI` | The account customers pay to, printed on proforma invoices. The number and IFSC go together, or a UPI ID alone. Never put these in the code or the database. | unset: no "Pay to" |
| `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY` | The key pair for phone notifications (make one: `python -m backend.scripts.make_vapid_keys`). The private one is a secret. | unset: the bell works, phones get nothing |
| `CRON_SECRET` | Lets a scheduler call `/crm/notify/run` every few minutes (header `Authorization: Bearer <it>`), so timed notifications go out when nobody has the CRM open. | unset: that address is off |
| `SQL_ECHO` | `1` logs every SQL query (local debugging only; it logs customer details) | off |

## Endpoints

- `GET /products`, `GET /products/{id or slug}`: public.
- `POST /products`, `PATCH /products/{id or slug}`, `DELETE /products/{id or slug}`: need `X-Admin-Key`.
- `POST /inquiries`: public, rate limited, field lengths checked.
- `GET /staff/quote/options`, `POST /staff/quote`: need `X-Staff-Key`. The staff quote: prices with 18% GST and freight
  as their own lines, worked out from the `pricing_settings` and `pricing_items` tables. The rates stay in the database
  (this repository is public, so they are never in the code); the endpoints return worked-out prices only.
- `GET /stats`, `GET /health`.

## CRM backups

Once a week the CRM keeps a copy of its data (the last 8); an admin can make or download one in the CRM. To put one
into an empty database: `DATABASE_URL=... python -m backend.scripts.restore_backup <file.zip>`.

## Local run and tests

```bash
pip install -r requirements.txt -r requirements-dev.txt
uvicorn backend.main:app --reload --port 8000
python -m pytest -q tests
python -m backend.scripts.seed_products   # local SQLite only; refuses a real database without --force-production
```
