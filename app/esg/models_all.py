"""Every ESG table in one import, for metadata, migrations and seeds."""

from app.models import benefit, module_toggle, plant, safety, user  # noqa: F401

from . import models as _core
from . import models_platform as _platform
from . import models_connectors as _connectors
from . import models_intake as _intake
from . import models_quality as _quality
from . import models_scope3 as _scope3
from . import models_analytics as _analytics
from . import models_board as _board
from . import models_supplier as _supplier
from . import models_social as _social
from . import models_apparel as _apparel

ALL_TABLES = [*_core.ESG_TABLES, *_platform.PLATFORM_TABLES, *_quality.QUALITY_TABLES, *_intake.INTAKE_TABLES, *_connectors.CONNECTOR_TABLES,
              *_scope3.SCOPE3_TABLES, *_supplier.SUPPLIER_TABLES, *_social.SOCIAL_TABLES,
              *_analytics.ANALYTICS_TABLES, *_board.BOARD_TABLES, *_apparel.APPAREL_TABLES]
