"""Registry of all remote Control-Plane-backed Aurora repositories."""

from __future__ import annotations

from ._admissions import AuroraAdmissions
from ._completions import AuroraCompletions
from ._lineage import AuroraLineage
from ._maintenance import AuroraMaintenance
from ._messages import AuroraMessages
from ._runtime import AuroraRuntime
from ._search import AuroraSearch
from ._sessions import AuroraSessions
from ._usage import AuroraUsage, AuroraUsageAnalytics

__all__ = ["REMOTE_SERVED"]

REMOTE_SERVED: dict[str, type] = {
    "completions": AuroraCompletions,
    "sessions": AuroraSessions,
    "messages": AuroraMessages,
    "runtime": AuroraRuntime,
    "admissions": AuroraAdmissions,
    "lineage": AuroraLineage,
    "usage": AuroraUsage,
    "usage_analytics": AuroraUsageAnalytics,
    "search": AuroraSearch,
    "maintenance": AuroraMaintenance,
}