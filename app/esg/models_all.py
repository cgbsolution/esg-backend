"""Every ESG table in one import, for metadata, migrations and seeds."""

from app.models import benefit, module_toggle, plant, safety, user  # noqa: F401

from . import models as _core
from . import models_platform as _platform

ALL_TABLES = [*_core.ESG_TABLES, *_platform.PLATFORM_TABLES]
