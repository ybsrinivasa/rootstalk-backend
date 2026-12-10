from logging.config import fileConfig
from sqlalchemy import engine_from_config, pool
from alembic import context
import os, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from app.config import settings
from app.database import Base

# Import all models so Alembic detects them
from app.modules.platform.models import User, UserRole, Session, EnabledLanguage
from app.modules.auth.models import PhoneOTP
from app.modules.clients.models import (
    Client, ClientOrganisationType, ClientUser, ClientLocation,
    ClientCrop, CropExpertAssignment, CMClientAssignment, CMPrivilegeModel
)
from app.modules.sync.models import CoshSyncLog, CoshCoreItem, CoshConnectRow, VolumeFormula, CropHealthCrop, CropMeasure
from app.modules.orders.models import (
    Order, OrderItem, SeedOrder, PackingList, MissingBrandReport,
    BrandLookupCache,
)
from app.modules.subscriptions.models import (
    Subscription, SubscriptionWaitlist, SubscriptionPool,
    AlertRecipient, Alert, PromoterAssignment,
    FarmerSubscriptionHistory, SubscriptionPaymentRequest,
)
from app.modules.subscriptions.snapshot_models import LockedTimelineSnapshot
from app.modules.subscriptions.config_error_models import DataConfigError
from app.modules.subscriptions.promoter_allocation_models import PromoterAllocation
from app.modules.advisory.models import (
    Package, PackageLocation, PackageAuthor, Parameter, ParameterTranslation,
    Variable, VariableTranslation, PackageVariable, Timeline, Practice, Element,
    Relation, ConditionalQuestion, ConditionalQuestionTranslation, PracticeConditional,
    PGRecommendation, SPRecommendation,
)
from app.modules.qr.models import ManufacturerBrandPortfolio, ProductQRCode, QRScan
from app.modules.farmpundit.models import (
    FarmPunditProfile, FarmPunditExpertise, FarmPunditSupportArea,
    ClientFarmPundit, PunditInvitation, Query, QueryMedia,
    QueryRemark, QueryResponse, StandardResponse,
)
from app.modules.diagnosis.models import DiagnosisSession  # noqa: F401
from app.modules.translations.models import ContentTranslation  # noqa: F401
from app.modules.ledger.models import DealerManualSale, DealerFarmerNote  # noqa: F401
from app.modules.soil_nutrient.models import (  # noqa: F401
    PlatformSoilParameter,
    PresetSoilProfile, FallbackProduct, FallbackProductCropAssignment,
    ClientProduct, ClientProductCropAssignment,
    SoilRangeTemplate, SoilRangeTemplateRow, PackageNormalRangeOverride,
)
from app.modules.reports.models import ReportCsvDownload  # noqa: F401
from app.modules.feature_access.models import ClientFeatureAccess  # noqa: F401
from app.modules.package_library.models import (  # noqa: F401
    PackageCategory, PackageCropPractice,
)
from app.modules.messaging.models import (  # noqa: F401
    Campaign, CampaignAttachment, CampaignQuestion, CampaignRecipient,
    CampaignResponse, CampaignResponseAnswer, CampaignSendAudit,
)
from app.modules.touchpoints.models import (  # noqa: F401
    Touchpoint, TouchpointAssignment, TouchpointAttachment,
    TouchpointQuestion, TouchpointRecipient, TouchpointResponse,
    TouchpointResponseAnswer,
)
from app.modules.upload_docs.models import (  # noqa: F401
    UploadedDocument, SpecificProblemPractice,
)

config = context.config
config.set_main_option("sqlalchemy.url", settings.database_url_sync)

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline():
    url = config.get_main_option("sqlalchemy.url")
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True,
                      dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
