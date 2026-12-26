from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Database
    database_url: str
    database_url_sync: str

    # Redis / Celery
    redis_url: str
    celery_broker_url: str
    celery_result_backend: str

    # Security
    secret_key: str
    # 2026-12-24 — dual-secret rotation support. Set SECRET_KEY_OLD to
    # the previous value when flipping SECRET_KEY to a new one; the
    # decoder will try the new secret first and fall back to the old,
    # so tokens issued before the rotation stay valid until their
    # natural expiry (access_token_expire_minutes). After the token
    # TTL has fully elapsed (30 days at current settings), clear this
    # env var — the fallback is a no-op by then.
    secret_key_old: str = ""
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 43200  # 30 days — reduces re-login friction for farmers
    refresh_token_expire_days: int = 7

    # Cosh sync
    cosh_sync_api_key: str = ""

    # AWS S3
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    aws_s3_bucket_name: str = ""
    aws_s3_region: str = "ap-south-1"
    aws_cloudfront_url: str = ""

    # Anthropic (Claude) — image analysis + problem descriptions
    anthropic_api_key: str = ""
    # 2026-12-26 — Kill switch for the Paragraph-to-Practice AI drafter
    # on the SA Portal Global Package Library practices page. Default
    # ON. Flip to false via env on either staging or prod to instantly
    # hide the "Draft it" button if Claude misbehaves. No code redeploy
    # needed; just restart the api container after flipping the env.
    # Frontend reads this via GET /platform/public-settings.
    ai_practice_draft_enabled: bool = True

    # Google APIs (translate still used; Vision AI replaced by Claude)
    google_translate_api_key: str = ""
    google_vision_api_key: str = ""

    # RazorPay (live + test)
    razorpay_key_id: str = ""
    razorpay_key_secret: str = ""
    razorpay_key_id_test: str = ""
    razorpay_key_secret_test: str = ""
    # V1.1 share-payment-link: Razorpay sends a webhook signed with
    # this secret. Set in the Razorpay dashboard → Webhooks → Secret.
    razorpay_webhook_secret: str = ""
    razorpay_webhook_secret_test: str = ""
    # 2026-06-24 — Independent Razorpay-mode toggle. Production picks
    # live keys automatically (environment == "production"). Setting
    # RAZORPAY_LIVE_MODE=true on staging/dev forces live keys without
    # turning the whole environment into "production" (so dev_otp,
    # CORS, frontend_base_url defaults, etc. stay staging-flavoured).
    # Use case: testing demos that need a real Razorpay sheet (no
    # "Test Mode" banner) while keeping every other staging affordance.
    razorpay_live_mode: bool = False

    @property
    def _razorpay_use_live(self) -> bool:
        return self.environment == "production" or self.razorpay_live_mode

    @property
    def razorpay_active_key_id(self) -> str:
        return self.razorpay_key_id if self._razorpay_use_live else self.razorpay_key_id_test

    @property
    def razorpay_active_key_secret(self) -> str:
        return self.razorpay_key_secret if self._razorpay_use_live else self.razorpay_key_secret_test

    @property
    def razorpay_active_webhook_secret(self) -> str:
        return (
            self.razorpay_webhook_secret if self._razorpay_use_live
            else self.razorpay_webhook_secret_test
        )

    # FCM
    fcm_server_key: str = ""
    # 2026-07-16 — Path to the Firebase service-account JSON. Declared
    # here (not just left as a raw .env line) so pydantic-settings
    # actually reads it — undeclared .env keys are silently dropped
    # and never reach os.environ, which is what firebase_admin needs
    # to auto-discover the credential.
    google_application_credentials: str = ""

    # SMS (Draft4SMS — phone OTP for PWA)
    draft_sms_key: str = ""
    draft_sms_sender_id: str = "EYFARM"
    draft_sms_base_url: str = "https://text.draft4sms.com/vb/apikey.php?"

    # ── Pricing (paise, integer) — env-driven 2026-06-24 ──
    # Defaults match production spec: ₹199 / subscription, ₹20 / expert query.
    # Testing overrides via .env so demos can transact for ₹1. All three live
    # in one place so a single config edit moves all surfaces (Razorpay order
    # amount, pool-formula per-unit, /assignment subscription_price echo).
    subscription_amount_paise: int = 199_00
    query_amount_paise: int = 20_00

    # Email (for portal user credentials)
    email_smtp_host: str = "smtp.gmail.com"
    email_smtp_port: int = 587
    email_smtp_user: str = ""
    email_smtp_pass: str = ""
    email_from: str = ""

    # Super Admin
    sa_email: str
    sa_password: str

    # 2026-12-19 — Extra recipients CC'd on the "CA acknowledged a
    # settlement" email, comma-separated. sa_email is always included
    # — this is for additional eywafarm ops addresses (muniraj,
    # accounting, etc.). Falls back to 'muniraj@tene-ag.com' when
    # unset so the SA co-admin stays informed by default.
    settlement_ack_notify_emails: str = ""

    # Account deletion grace window (days). Production defaults to 30
    # — the farmer has that long to change their mind and get their
    # account restored by signing back in with the same phone number.
    # Staging sets this to 0 via ACCOUNT_DELETION_GRACE_DAYS=0 so a
    # tester can walk through the full "deleted then start fresh"
    # flow in one session instead of waiting a month. With grace=0,
    # the delete endpoint anonymises synchronously and the farmer's
    # phone is immediately available for a new registration.
    account_deletion_grace_days: int = 30

    # CORS
    allowed_origins: str = "http://localhost:3000"

    # Frontend base URL — used to build CA-facing email links (onboarding
    # magic link, portal login). Same Next.js app serves the SA portal at
    # `/` and per-client portals at `/{short_name}` (path-based routing).
    # In development this defaults to localhost:3004; in non-dev envs it
    # MUST be set explicitly (e.g. https://rstalk.eywa.farm for testing,
    # https://rootstalk.in for production) — startup logs a warning if
    # unset, and `_base_url()` falls back to the production value.
    frontend_base_url: str = ""

    # PWA base URL — used to compose the QR-encoded crop-record URL
    # (`{base}/crop-record/{reference_number}`) printed on share +
    # save buttons in the History page. Defaults to the production
    # host `https://rootstalk.in`; testing MUST set this to
    # `https://rstalk-pwa.eywa.farm` so QR scans don't land on prod.
    # Dev falls back to `http://localhost:3003` (the PWA dev port —
    # see project_rootstalk_ports.md).
    pwa_base_url: str = ""

    # SA portal base URL — used by the Neytiri (SA / CM / RM)
    # welcome email. Production tops both portals on the same host
    # (`rootstalk.eywa.farm` serves SA at `/` and CA at `/{short_name}`),
    # so this can be left empty in production and the welcome
    # email falls back to `frontend_base_url`. Testing topology
    # splits them by subdomain (SA at `rstalk.eywa.farm`, CA at
    # `rstalk-ca.eywa.farm`) — set `SA_PORTAL_URL` explicitly there.
    sa_portal_url: str = ""

    # Environment
    environment: str = "development"

    # 2026-06-24 — Opt-out for the staging dev_otp leak. Default True
    # preserves legacy staging behaviour (dev_otp in response). Setting
    # SURFACE_DEV_OTP=false on the testing .env makes staging behave
    # like production for OTP only — SMS-only, no dev_otp in response —
    # so demos read realistically. Production NEVER surfaces dev_otp
    # regardless of this flag (see _surface_dev_otp).
    surface_dev_otp: bool = True

    # 2026-11-24 — Per-phone OTP whitelist that bypasses the production
    # surface-OTP guard. Comma-separated phones in the
    # OTP_WHITELIST_PHONES env var (e.g. "+919000000001,+919000000002")
    # get the raw dev_otp in the /auth/request-otp response EVEN on
    # production, so external testers (Razorpay KYC, QA vendors) can
    # exercise the login + payment flow without SMS access to the
    # test number. Keep the list tight — every phone here has its
    # OTP leaked over an unauthenticated endpoint.
    otp_whitelist_phones: str = ""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
