"""Every module that registers a job. Importing this fills ``jobs.JOBS``."""
from .. import notify  # noqa: F401
from ..quality import service as _quality  # noqa: F401
from ..intake import service as _intake  # noqa: F401
from ..connectors import service as _connectors  # noqa: F401
from ..suppliers import service as _suppliers  # noqa: F401
from ..suppliers import translate as _translate  # noqa: F401
from ..safeops360 import sync as _safeops360  # noqa: F401
