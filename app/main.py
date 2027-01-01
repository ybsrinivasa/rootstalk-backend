import logging
import sys

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.config import settings

# Route app.* loggers to stdout at INFO. Uvicorn configures its own
# `uvicorn` / `uvicorn.access` loggers but leaves the root logger
# alone, so `logger.info(...)` calls from any app module silently
# vanish in prod — bit us during the 2026-09-01 OTP delivery
# investigation for +919480396607, where sms_service's
# `Draft4SMS response for X: Y` line never surfaced despite the
# code path clearly running. Scoped to the "app" logger (and all
# submodules by inheritance) so third-party libraries keep their
# own defaults.
_app_logger = logging.getLogger("app")
if not _app_logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"
    ))
    _app_logger.addHandler(_handler)
_app_logger.setLevel(logging.INFO)

logger = logging.getLogger(__name__)

if settings.environment != "development" and (
    not settings.email_smtp_user or not settings.email_smtp_pass
):
    logger.warning(
        "EMAIL_SMTP_USER / EMAIL_SMTP_PASS not configured in '%s' environment — "
        "email OTP login and password resets will fail with 503. Set both env "
        "vars (and EMAIL_FROM if the sender differs from EMAIL_SMTP_USER) to "
        "restore email delivery.",
        settings.environment,
    )

if settings.environment != "development" and not settings.frontend_base_url:
    raise RuntimeError(
        f"FRONTEND_BASE_URL must be set when ENVIRONMENT is {settings.environment!r}. "
        "Onboarding links and portal URLs depend on it; refusing to start "
        "with a silent misconfiguration. Set the env var to the correct "
        "host (e.g. https://rootstalk.eywa.farm for production, "
        "https://rstalk.eywa.farm for testing)."
    )
from app.modules.auth.router import router as auth_router
from app.modules.platform.router import router as platform_router
from app.modules.clients.router import router as clients_router
from app.modules.clients.training_router import router as training_router
from app.modules.sync.router import router as sync_router
from app.modules.advisory.router import router as advisory_router
from app.modules.subscriptions.router import router as subscriptions_router
from app.modules.subscriptions.settlement_router import router as settlement_router
from app.modules.orders.router import router as orders_router
from app.modules.farmpundit.router import router as farmpundit_router
from app.modules.diagnosis.router import router as diagnosis_router
from app.modules.qr.router import router as qr_router
from app.modules.reports.router import router as reports_router
from app.modules.reports.dashboard_router import router as reports_dashboard_router
from app.modules.reports.sa_router import router as sa_reports_router
from app.modules.seed_mgmt.router import router as seed_mgmt_router
from app.modules.media.router import router as media_router
from app.modules.rm.router import router as rm_router
from app.modules.translations.router import router as translations_router
from app.modules.coaching.router import router as coaching_router
from app.modules.coaching.feedback_router import router as coaching_feedback_router
from app.modules.internal_training.router import router as internal_training_router
from app.modules.ledger.router import router as ledger_router
from app.modules.credit.router import router as credit_router
from app.modules.soil_nutrient.router import router as soil_nutrient_router
from app.modules.feature_access.router import router as feature_access_router
from app.modules.security.csp_router import router as security_router
from app.modules.messaging.router import router as messaging_router
from app.modules.messaging.pwa_router import router as messaging_pwa_router
from app.modules.touchpoints.router import router as touchpoints_router
from app.modules.touchpoints.pwa_router import router as touchpoints_pwa_router
from app.modules.upload_docs.router import router as upload_docs_router
from app.modules.package_library.router import router as package_library_router
from app.modules.package_library.cp_router import router as package_library_cp_router
from app.modules.crop_story.router import router as crop_story_router

# 2026-06-28 — Subscription soft-delete read-path filter. Installs a
# session-level SQLAlchemy listener that appends
# `Subscription.deleted_at IS NULL` to every ORM SELECT involving
# Subscription. The admin cleanup endpoint opts out with
# `execution_options(include_deleted=True)`. See
# app/modules/subscriptions/soft_delete.py.
from app.modules.subscriptions.soft_delete import (
    install_subscription_soft_delete_listener,
)
install_subscription_soft_delete_listener()

# Expose OpenAPI schema + Swagger/ReDoc UI only in non-production environments.
# Prevents attackers from enumerating every endpoint + schema on prod.
_docs_enabled = settings.environment != "production"

app = FastAPI(
    title="RootsTalk API",
    version="1.0.0",
    description="Agricultural business infrastructure — RootsTalk backend API",
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)

# 2026-12-24 — IP-based rate limiter wire-up for abuse-prone endpoints.
# The Limiter instance lives in app/rate_limiter.py (separate module
# to avoid circular imports — app/main.py already imports every router,
# so routers can't import back from here). Each decorated route needs
# `request: Request` in its signature (FastAPI auto-resolves).
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from app.rate_limiter import limiter

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins.split(","),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(platform_router)
app.include_router(clients_router)
app.include_router(training_router)
app.include_router(sync_router)
app.include_router(advisory_router)
app.include_router(subscriptions_router)
app.include_router(settlement_router)
app.include_router(orders_router)
app.include_router(farmpundit_router)
app.include_router(diagnosis_router)
app.include_router(qr_router)
app.include_router(reports_router)
app.include_router(reports_dashboard_router)
app.include_router(sa_reports_router)
app.include_router(seed_mgmt_router)
app.include_router(media_router)
app.include_router(rm_router)
app.include_router(translations_router)
app.include_router(coaching_router)
app.include_router(coaching_feedback_router)
app.include_router(internal_training_router)
app.include_router(ledger_router)
app.include_router(credit_router)
app.include_router(soil_nutrient_router)
app.include_router(feature_access_router)
app.include_router(security_router)
app.include_router(messaging_router)
app.include_router(messaging_pwa_router)
app.include_router(touchpoints_router)
app.include_router(touchpoints_pwa_router)
app.include_router(upload_docs_router)
app.include_router(package_library_router)
app.include_router(package_library_cp_router)
app.include_router(crop_story_router)


@app.get("/health")
async def health():
    return {"status": "ok", "service": "rootstalk-api"}
