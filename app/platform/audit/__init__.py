"""Admin audit log: every admin/content-editor write records who changed what, before and
after, in the same transaction as the change (plan §9)."""

from app.platform.audit.models import AdminAuditLog
from app.platform.audit.service import record_admin_action

__all__ = ["AdminAuditLog", "record_admin_action"]
