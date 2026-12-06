"""
GenericTaskAgent — fallback for any unhandled task type/action.
Set as registry._fallback. Always returns a valid ExecutionResult.
"""

import logging
from services.storage.models.task  import TaskModel
from services.execution.executor   import ExecutionResult
from agents.base.base_agent        import BaseAgent

log = logging.getLogger(__name__)


class GenericTaskAgent(BaseAgent):
    agent_id   = "builtin_generic_agent_v1"
    name       = "Generic Task Agent"
    department = "operations"
    version    = 1

    def can_handle(self, task_type: str, action: str) -> bool:
        return True  # used as fallback only — always matches

    def execute(self, task: TaskModel) -> ExecutionResult:
        try:
            return self._run(task)
        except Exception as exc:
            log.warning("[GenericAgent] unavailable task=%s reason=%s",
                        task.id, type(exc).__name__)
            return ExecutionResult(
                success=False, message="הפעולה לא בוצעה: שגיאה פנימית.",
                output={"error_code": "generic_agent_error",
                        "external_execution": False},
            )

    def _run(self, task: TaskModel) -> ExecutionResult:
        action    = task.action
        task_type = task.type
        log.info(f"[GenericAgent] (%s,%s) task=%s", task_type, action, task.id)

        if action == "read_data":
            return self._handle_read(task_type)

        # A fallback router is NOT an implementation. Never record phantom work.
        return ExecutionResult(
            success=False,
            message="אין מנגנון מחובר לפעולה המבוקשת. לא בוצעה פעולה.",
            output={"task_type": task_type, "action": action,
                    "error_code": "handler_not_implemented",
                    "external_execution": False},
        )

    def _handle_read(self, task_type: str) -> ExecutionResult:
        if task_type == "crm":
            from services.storage.repositories.lead_repo  import LeadRepository
            from services.storage.repositories.agent_repo import AgentRepository
            leads  = LeadRepository().list_all()
            agents = AgentRepository().get_active()
            return ExecutionResult(
                success=True,
                message=f"מאגר מקומי בלבד: {len(leads)} לידים ו־{len(agents)} סוכנים. לא אומת מול CRM Google Sheets.",
                output={
                    "source": "local_database_cache_not_authoritative",
                    "external_execution": False,
                    "leads":  [{"id": l.id, "name": l.name,
                                "status": l.status, "score": l.score}
                               for l in leads],
                    "agents": [{"id": a.id, "name": a.name,
                                "department": a.department}
                               for a in agents],
                },
            )
        return ExecutionResult(
            success=False,
            message="מקור הנתונים המבוקש אינו מחובר למסלול הזה. לא בוצעה קריאה.",
            output={"task_type": task_type,
                    "error_code": "data_source_not_implemented",
                    "external_execution": False},
        )
