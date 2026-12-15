"""Every module that registers a job. Importing this fills ``jobs.JOBS``."""
from .. import notify  # noqa: F401
from ..quality import service as _quality  # noqa: F401
