import logging
import os
import uuid

from fastapi import Depends, FastAPI, Request

from .database import async_session_factory, engine, Base
from .products import router as products_router
from .inquiries import router as inquiries_router
from .stats import router as stats_router
from .quotes import router as quotes_router
from .crm import activities as crm_activities, bank as crm_bank, entries as crm_entries, importer as crm_importer, leads as crm_leads
from .crm import documents as crm_documents, options as crm_options, router_auth as crm_auth_router, sales as crm_sales
from .crm import backup as crm_backup, limits as crm_limits, notify as crm_notify, orders as crm_orders, samples as crm_samples, team as crm_team
from .crm.migrate import add_columns, backfill_sheets
from .crm.models import CRM_TABLES
from .middlewares.sqlalchemy import SQLAlchemyMiddleware

app = FastAPI(title="Thermal Paper Backend")

# Setup Logger
logger = logging.getLogger("uvicorn")

from fastapi.middleware.cors import CORSMiddleware

# Middleware
# Browsers may call the API only from the website (and its Vercel previews and local development).
# ALLOWED_ORIGINS (comma separated) and ALLOWED_ORIGIN_REGEX override the defaults.
DEFAULT_ORIGINS = "https://thermalpaperlabels.com,https://www.thermalpaperlabels.com,http://localhost:5173,http://localhost:8080,http://localhost:4300"
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in os.getenv("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",") if o.strip()],
    allow_origin_regex=os.getenv("ALLOWED_ORIGIN_REGEX", r"https://roll-ready-custom[a-z0-9-]*\.vercel\.app"),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Admin-Key", "X-Staff-Key"],
)
app.add_middleware(SQLAlchemyMiddleware)

# Database Initialization
@app.on_event("startup")
async def init_tables():
    async with engine.begin() as conn:
        postgres = conn.dialect.name == "postgresql"
        if postgres:   # several servers can start at once: one at a time here, or they trip over a new table
            await conn.exec_driver_sql("SELECT pg_advisory_xact_lock(727001)")
        await conn.run_sync(Base.metadata.create_all)
        added = await add_columns(conn)
        if postgres:
            # Supabase's public REST API can read any table without row-level security; with it on and no policies,
            # that API sees nothing. This backend logs in as the table owner, which RLS does not restrict.
            # Only where it is still off: switching it on locks the table, which can clash with people using the CRM.
            off = (await conn.exec_driver_sql("SELECT relname FROM pg_class WHERE relkind = 'r' AND NOT relrowsecurity "
                                              "AND relnamespace = current_schema()::regnamespace")).scalars().all()
            for table in set(CRM_TABLES) & set(off):
                await conn.exec_driver_sql(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
    async with async_session_factory() as db:
        await crm_options.seed_defaults(db)   # the lead sheet's lists, the first time only
        if ("crm_leads", "sheet") in added:
            logger.info("Sheet names filled in on %s imported leads.", await backfill_sheets(db))
    logger.info("Tables created.")

# Include Routers
app.include_router(inquiries_router.router, dependencies=[Depends(crm_notify.after)])
app.include_router(products_router.router)
app.include_router(stats_router.router)
app.include_router(quotes_router.router)
for part in (crm_auth_router, crm_options, crm_leads, crm_activities, crm_sales, crm_orders, crm_samples, crm_documents, crm_importer,
             crm_entries, crm_bank, crm_limits, crm_notify, crm_team, crm_backup):
    app.include_router(part.router, dependencies=[Depends(crm_notify.after)])

@app.get("/health")
async def health_check():
    return {"status": "ok"}
