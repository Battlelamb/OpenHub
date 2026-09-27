"""
Task service for OpenHub - clean business logic
"""
import json as _json
import uuid
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Dict, Any

from ..logging import get_logger
from ..config import get_settings
from ..database.connection import Database
from ..database.repositories.tasks import TaskRepository
from ..database.repositories.agents import AgentRepository
from ..models.tasks import (
    Task, TaskCreate, TaskUpdate, TaskClaim, TaskComplete, TaskFail,
    TaskStatus, TaskPriority, TaskType, TaskProgress
)
from ..models.agents import AgentStatus
from ..services.capability_matcher import CapabilityMatcher

logger = get_logger(__name__)
settings = get_settings()


class TaskService:
    """Clean task management service"""
    
    def __init__(self, database: Database, *, pi_authorized=False):
        self.db = database
        self.task_repo = TaskRepository(database, pi_authorized=pi_authorized)
        self.agent_repo = AgentRepository(database)
        self.capability_matcher = CapabilityMatcher(database)
    
    def create_task(self, task_data: TaskCreate, created_by: Optional[str] = None) -> Task:
        """
        Create a new task with automatic agent matching
        """
        logger.info("task_creation_started", 
                   title=task_data.title, 
                   task_type=task_data.task_type,
                   required_capabilities=task_data.required_capabilities)
        
        try:
            # Generate task ID
            task_id = str(uuid.uuid4())
            
            # Create task model
            from ..models.tasks import Task
            task_type_val = task_data.task_type if isinstance(task_data.task_type, str) else task_data.task_type.value
            new_task_model = Task(
                id=task_id,
                title=task_data.title,
                description=task_data.description or "",
                task_type=task_type_val,
                priority=task_data.priority,
                status=TaskStatus.QUEUED,
                required_capabilities=task_data.required_capabilities,
                payload=task_data.payload or {},
                deadline_at=task_data.deadline_at,
                max_retries=task_data.max_retries,
                idempotency_key=task_data.idempotency_key,
                labels=task_data.labels or {},
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
            new_task = self.task_repo.create(new_task_model)
            
            if not new_task:
                raise Exception("Failed to create task in database")
            
            logger.info("task_created_successfully", 
                       task_id=task_id,
                       title=task_data.title)
            
            self._attempt_auto_assignment(new_task)
            
            return new_task
        
        except Exception as e:
            logger.error("task_creation_failed", 
                        title=task_data.title,
                        error=str(e))
            raise
    
    def get_task(self, task_id: str) -> Optional[Task]:
        """Get task by ID"""
        return self.task_repo.get_by_id(task_id)
    
    def update_task(self, task_id: str, updates: TaskUpdate) -> Optional[Task]:
        """Update task details"""
        logger.info("task_update_started", task_id=task_id)
        
        try:
            # Get current task
            current_task = self.task_repo.get_by_id(task_id)
            if not current_task:
                logger.warning("task_update_not_found", task_id=task_id)
                return None
            
            # Prepare update data
            update_data = {}
            if updates.title is not None:
                update_data["title"] = updates.title
            if updates.description is not None:
                update_data["description"] = updates.description
            if updates.priority is not None:
                update_data["priority"] = updates.priority
            if updates.deadline_at is not None:
                update_data["deadline_at"] = updates.deadline_at
            if updates.labels is not None:
                update_data["labels"] = updates.labels
            
            if not update_data:
                return current_task  # No updates provided
            
            # Update task
            updated_task = self.task_repo.update(task_id, update_data)
            
            if updated_task:
                logger.info("task_updated_successfully", 
                           task_id=task_id,
                           updates=list(update_data.keys()))
            
            return updated_task
        
        except Exception as e:
            logger.error("task_update_failed", 
                        task_id=task_id,
                        error=str(e))
            raise
    
    def claim_task(self, task_id: str, claim_data: TaskClaim) -> bool:
        """Claim task for an agent"""
        logger.info("task_claim_started", 
                   task_id=task_id,
                   agent_id=claim_data.agent_id)
        
        try:
            # Check if task exists and is available
            task = self.task_repo.get_by_id(task_id)
            if not task:
                logger.warning("task_claim_not_found", task_id=task_id)
                return False
            
            if (task.status if isinstance(task.status, str) else task.status.value) != TaskStatus.QUEUED.value:
                logger.warning("task_claim_invalid_status", 
                              task_id=task_id,
                              current_status=task.status)
                return False
            
            # Check if agent exists and is available
            agent = self.agent_repo.get_by_id(claim_data.agent_id)
            if not agent:
                logger.warning("task_claim_agent_not_found", agent_id=claim_data.agent_id)
                return False
            
            # A legacy credential naming a paired agent is not Pi execution consent.
            if self.agent_repo.is_pi_device(agent.id) and not (
                self.task_repo.pi_authorized and (task.payload or {}).get("pi_hub") == 2
            ):
                return False

            agent_status_val = agent.status if isinstance(agent.status, str) else agent.status.value
            if agent_status_val not in [AgentStatus.ONLINE.value, AgentStatus.IDLE.value]:
                logger.warning("task_claim_agent_not_available",
                              agent_id=claim_data.agent_id,
                              agent_status=agent_status_val)
                return False
            
            # Calculate lease expiration
            lease_duration = settings.task_lease_ttl_sec
            lease_until = datetime.now(timezone.utc) + timedelta(seconds=lease_duration)
            
            # Update task status
            update_data = {
                "status": TaskStatus.CLAIMED.value,
                "owner_agent_id": claim_data.agent_id,
                "claimed_at": datetime.now(timezone.utc),
                "lease_until": lease_until
            }
            
            updated_task = self.task_repo.update(task_id, update_data)
            if not updated_task:
                return False
            
            # Update agent status
            self.agent_repo.update(claim_data.agent_id, {
                "status": AgentStatus.BUSY.value,
                "current_task": task_id
            })
            
            logger.info("task_claimed_successfully", 
                       task_id=task_id,
                       agent_id=claim_data.agent_id,
                       lease_until=lease_until)
            
            return True
        
        except Exception as e:
            logger.error("task_claim_failed", 
                        task_id=task_id,
                        agent_id=claim_data.agent_id,
                        error=str(e))
            return False
    
    def start_task(self, task_id: str, agent_id: str) -> bool:
        """Start task execution"""
        logger.info("task_start_requested", task_id=task_id, agent_id=agent_id)
        
        try:
            # Verify task is claimed by this agent
            task = self.task_repo.get_by_id(task_id)
            if not task or task.owner_agent_id != agent_id:
                logger.warning("task_start_unauthorized", 
                              task_id=task_id, 
                              agent_id=agent_id)
                return False
            
            if (task.status if isinstance(task.status, str) else task.status.value) != TaskStatus.CLAIMED.value:
                logger.warning("task_start_invalid_status", 
                              task_id=task_id,
                              current_status=task.status)
                return False
            
            # Update task to running
            updated_task = self.task_repo.update(task_id, {
                "status": TaskStatus.RUNNING.value,
                "started_at": datetime.now(timezone.utc)
            })
            
            if updated_task:
                logger.info("task_started_successfully", 
                           task_id=task_id,
                           agent_id=agent_id)
                return True
            
            return False
        
        except Exception as e:
            logger.error("task_start_failed", 
                        task_id=task_id,
                        agent_id=agent_id,
                        error=str(e))
            return False
    
    def update_progress(self, task_id: str, agent_id: str, progress: TaskProgress) -> bool:
        """Update task progress"""
        logger.debug("task_progress_update", 
                    task_id=task_id,
                    agent_id=agent_id,
                    progress_percent=progress.progress_percent)
        
        try:
            # Verify agent owns the task
            task = self.task_repo.get_by_id(task_id)
            if not task or task.owner_agent_id != agent_id:
                return False
            
            if (task.status if isinstance(task.status, str) else task.status.value) != TaskStatus.RUNNING.value:
                return False
            
            # Update progress (stored in payload for now)
            current_payload = task.payload or {}
            current_payload["progress"] = {
                "percent": progress.progress_percent,
                "note": progress.note,
                "metrics": progress.metrics,
                "updated_at": datetime.now(timezone.utc).isoformat()
            }
            
            updated_task = self.task_repo.update(task_id, {
                "payload": _json.dumps(current_payload)
            })
            
            return updated_task is not None
        
        except Exception as e:
            logger.error("task_progress_update_failed", 
                        task_id=task_id,
                        error=str(e))
            return False
    
    def complete_task(self, task_id: str, agent_id: str, completion: TaskComplete) -> bool:
        """Record an agent completion claim and move the task to verification."""
        logger.info("task_completion_started",
                   task_id=task_id,
                   agent_id=agent_id)

        try:
            # Verify agent owns the task
            task = self.task_repo.get_by_id(task_id)
            if not task or task.owner_agent_id != agent_id:
                logger.warning("task_completion_unauthorized",
                              task_id=task_id,
                              agent_id=agent_id)
                return False

            task_status = task.status if isinstance(task.status, str) else task.status.value
            if task_status not in [TaskStatus.RUNNING.value, TaskStatus.WAITING_APPROVAL.value]:
                logger.warning("task_completion_invalid_status",
                              task_id=task_id,
                              current_status=task_status)
                return False

            # Calculate duration for the agent execution claim.
            duration = None
            if task.started_at:
                duration = (datetime.now(timezone.utc) - task.started_at).total_seconds()

            now = datetime.now(timezone.utc)
            current_payload = task.payload or {}
            current_payload["completion_claim"] = {
                "claimed_by": agent_id,
                "claimed_at": now.isoformat(),
                "result_summary": completion.result_summary,
                "requires_verification": True,
            }
            if completion.metrics:
                current_payload["completion_metrics"] = completion.metrics

            # Agents do not self-close canonical task status. Their /complete call
            # records output/artifacts and moves the task into an approval/quality-
            # gate state for admin/human verification.
            update_data = {
                "status": TaskStatus.WAITING_APPROVAL.value,
                "result_summary": completion.result_summary,
                "output": _json.dumps(completion.output or {}),
                "artifact_ids": _json.dumps(completion.artifact_ids or []),
                "duration_seconds": duration,
                "payload": _json.dumps(current_payload),
            }

            updated_task = self.task_repo.update(task_id, update_data)
            if not updated_task:
                return False

            # Free up the agent once its completion claim is recorded.
            self.agent_repo.update(agent_id, {
                "status": AgentStatus.IDLE.value,
                "current_task": None
            })

            logger.info("task_completion_claim_recorded",
                       task_id=task_id,
                       agent_id=agent_id,
                       duration_seconds=duration)

            return True
        except Exception as e:
            logger.error("task_completion_failed",
                        task_id=task_id,
                        agent_id=agent_id,
                        error=str(e))
            return False
    
    def fail_task(self, task_id: str, agent_id: str, failure: TaskFail) -> bool:
        """Fail a task with optional retry"""
        logger.info("task_failure_started", 
                   task_id=task_id,
                   agent_id=agent_id,
                   retryable=failure.retryable)
        
        try:
            # Verify agent owns the task
            task = self.task_repo.get_by_id(task_id)
            if not task or task.owner_agent_id != agent_id:
                return False
            
            # Check if task can be retried
            can_retry = (failure.retryable and 
                        task.retry_count < task.max_retries)
            
            if can_retry:
                # Retry the task
                update_data = {
                    "status": TaskStatus.QUEUED.value,
                    "owner_agent_id": None,
                    "claimed_at": None,
                    "started_at": None,
                    "lease_until": None,
                    "retry_count": task.retry_count + 1,
                    "last_error": failure.error_message
                }
                
                logger.info("task_queued_for_retry", 
                           task_id=task_id,
                           retry_count=task.retry_count + 1)
                
                # Try auto-assignment for retry
                updated_task = self.task_repo.update(task_id, update_data)
                if updated_task:
                    self._attempt_auto_assignment(updated_task)
            else:
                # Permanently fail the task
                update_data = {
                    "status": TaskStatus.FAILED.value,
                    "completed_at": datetime.now(timezone.utc),
                    "last_error": failure.error_message
                }

                # Store error details in payload
                current_payload = task.payload or {}
                current_payload["error_details"] = {
                    "error_code": failure.error_code,
                    "error_message": failure.error_message,
                    "error_details": failure.error_details,
                    "failed_at": datetime.now(timezone.utc).isoformat()
                }
                update_data["payload"] = _json.dumps(current_payload)

                self.task_repo.update(task_id, update_data)
                
                logger.warning("task_failed_permanently", 
                              task_id=task_id,
                              retry_count=task.retry_count,
                              max_retries=task.max_retries)
            
            # Free up the agent
            self.agent_repo.update(agent_id, {
                "status": AgentStatus.IDLE.value,
                "current_task": None
            })
            
            return True
        
        except Exception as e:
            logger.error("task_failure_processing_failed", 
                        task_id=task_id,
                        error=str(e))
            return False
    
    def cancel_task(self, task_id: str, reason: Optional[str] = None) -> bool:
        """Cancel a pending or running task"""
        logger.info("task_cancellation_started", task_id=task_id)
        
        try:
            task = self.task_repo.get_by_id(task_id)
            if not task:
                return False
            
            cancel_status = task.status if isinstance(task.status, str) else task.status.value
            if cancel_status in [TaskStatus.COMPLETED.value, TaskStatus.FAILED.value, TaskStatus.CANCELLED.value]:
                logger.warning("task_already_finished", 
                              task_id=task_id,
                              current_status=task.status)
                return False
            
            # Update task status
            update_data = {
                "status": TaskStatus.CANCELLED.value,
                "completed_at": datetime.now(timezone.utc)
            }
            
            if reason:
                current_payload = task.payload or {}
                current_payload["cancellation_reason"] = reason
                update_data["payload"] = _json.dumps(current_payload)
            
            updated_task = self.task_repo.update(task_id, update_data)
            
            # Free up agent if assigned
            if task.owner_agent_id:
                self.agent_repo.update(task.owner_agent_id, {
                    "status": AgentStatus.IDLE.value,
                    "current_task": None
                })
            
            if updated_task:
                logger.info("task_cancelled_successfully", 
                           task_id=task_id,
                           reason=reason)
                return True
            
            return False
        
        except Exception as e:
            logger.error("task_cancellation_failed", 
                        task_id=task_id,
                        error=str(e))
            return False
    
    def _attempt_auto_assignment(self, task: Task) -> None:
        """Attempt automatic task assignment to best available agent"""
        # Covers creation and every retry/assignment caller, not only the route.
        if (task.payload or {}).get("pi_hub") == 2:
            return
        try:
            # Find best agent for this task
            best_match = self.capability_matcher.find_best_agent(
                required_capabilities=task.required_capabilities,
                min_score=0.5  # Minimum 50% capability match
            )
            
            best_status = (best_match.agent.status if isinstance(best_match.agent.status, str) else best_match.agent.status.value) if best_match else None
            if best_match and best_status in [AgentStatus.ONLINE.value, AgentStatus.IDLE.value]:
                # Auto-assign task
                claim_data = TaskClaim(agent_id=best_match.agent.id)
                success = self.claim_task(task.id, claim_data)
                
                if success:
                    logger.info("task_auto_assigned",
                               task_id=task.id,
                               agent_id=best_match.agent.id,
                               match_score=best_match.match_score)
                    # Notify agent via callback URL
                    self._notify_agent_task_assigned(best_match.agent, task)
                else:
                    logger.warning("task_auto_assignment_failed", 
                                  task_id=task.id,
                                  agent_id=best_match.agent.id)
            else:
                logger.info("no_suitable_agent_found", 
                           task_id=task.id,
                           required_capabilities=task.required_capabilities)
        
        except Exception as e:
            logger.error("auto_assignment_error",
                        task_id=task.id,
                        error=str(e))

    def _notify_agent_task_assigned(self, agent, task) -> None:
        """Send webhook notification to agent when task is assigned"""
        try:
            # Get callback URL from agent metadata
            callback_url = None
            if hasattr(agent, 'metadata') and agent.metadata:
                callback_url = agent.metadata.get("callback_url")

            if not callback_url:
                # Try from remote_agent_mappings
                row = self.db.fetch_one(
                    "SELECT callback_url FROM remote_agent_mappings WHERE local_agent_id = :id",
                    {"id": agent.id}
                )
                if row:
                    callback_url = row["callback_url"] if isinstance(row, dict) else row[0]

            if not callback_url:
                logger.debug("no_callback_url_for_notification", agent_id=agent.id)
                return

            import httpx
            payload = {
                "event": "task_assigned",
                "task_id": task.id,
                "title": task.title,
                "description": task.description,
                "task_type": task.task_type if isinstance(task.task_type, str) else task.task_type.value,
                "priority": task.priority,
                "required_capabilities": task.required_capabilities,
            }

            # Fire and forget (sync for simplicity)
            try:
                resp = httpx.post(callback_url, json=payload, timeout=10.0)
                logger.info("agent_notified_task_assigned",
                           agent_id=agent.id, agent_name=agent.agent_name,
                           callback_url=callback_url[:50], status_code=resp.status_code)
            except Exception as e:
                logger.warning("agent_notification_failed",
                              agent_id=agent.id, callback_url=callback_url[:50], error=str(e))

        except Exception as e:
            logger.error("notify_agent_error", agent_id=agent.id, error=str(e))

    def get_agent_tasks(self, agent_id: str, status_filter: Optional[List[TaskStatus]] = None) -> List[Task]:
        """Get tasks assigned to specific agent"""
        try:
            filter_conditions = {"owner_agent_id": agent_id}
            
            if status_filter:
                filter_conditions["status__in"] = [s.value for s in status_filter]
            
            return self.task_repo.find_by(filter_conditions)
        
        except Exception as e:
            logger.error("get_agent_tasks_failed", 
                        agent_id=agent_id,
                        error=str(e))
            return []
    
    def get_available_tasks(self, agent_id: str, limit: int = 10) -> List[Task]:
        """Get tasks available for claiming by an agent"""
        try:
            # Get agent to check capabilities
            agent = self.agent_repo.get_by_id(agent_id)
            if not agent:
                return []
            
            # Find queued tasks that match agent capabilities
            queued_tasks = self.task_repo.find_by({
                "status": TaskStatus.QUEUED.value
            })
            
            suitable_tasks = []
            for task in queued_tasks:
                if (task.payload or {}).get("pi_hub") == 2:
                    continue
                # Check capability match
                match = self.capability_matcher._score_agent(agent, task.required_capabilities)
                if match and match.match_score >= 0.3:  # 30% minimum match
                    suitable_tasks.append(task)
            
            # Sort by priority and creation time
            suitable_tasks.sort(key=lambda t: (t.priority, t.created_at))
            
            return suitable_tasks[:limit]
        
        except Exception as e:
            logger.error("get_available_tasks_failed",
                        agent_id=agent_id,
                        error=str(e))
            return []

    def find_stale_tasks(self) -> List[Task]:
        """Find every task stuck with an expired lease.

        Scans CLAIMED and RUNNING tasks and returns those whose lease has
        already expired (see ``Task.is_stale``). This is detection only --
        no task state is mutated here; recovery is a separate concern.

        Returns:
            A list of stale tasks (empty if none, or on error).
        """
        try:
            active_tasks = (
                self.task_repo.find_by_status(TaskStatus.CLAIMED.value)
                + self.task_repo.find_by_status(TaskStatus.RUNNING.value)
            )

            stale_tasks = [task for task in active_tasks if task.is_stale()]

            if stale_tasks:
                logger.warning(
                    "stale_tasks_detected",
                    count=len(stale_tasks),
                    task_ids=[t.id for t in stale_tasks],
                )

            return stale_tasks

        except Exception as e:
            logger.error("find_stale_tasks_failed", error=str(e))
            return []

    def recover_task(
        self,
        task_id: str,
        recovered_by: str,
        reason: Optional[str] = None,
    ) -> Optional[Task]:
        """Reset a stale task back to QUEUED so it can be re-claimed.

        A *stale* task (see ``Task.is_stale``) is one an agent claimed or
        started but never released -- its lease expired, so the work is
        silently stuck. Recovery hands it back to the queue for a healthy
        agent to pick up.

        Args:
            task_id: ID of the task to recover.
            recovered_by: ID of the admin performing the recovery (audit).
            reason: Optional operator note explaining the recovery (audit).

        Returns:
            The updated ``Task``, or ``None`` if no task has that ID.

        Raises:
            ValueError: If the task exists but is not stale. Recovering a
                live or already-finished task would corrupt its state, so
                the caller must surface this as a 400.
        """
        task = self.task_repo.get_by_id(task_id)
        if not task:
            logger.warning("task_recovery_not_found", task_id=task_id)
            return None

        if not task.is_stale():
            current_status = (
                task.status if isinstance(task.status, str) else task.status.value
            )
            logger.warning(
                "task_recovery_rejected_not_stale",
                task_id=task_id,
                current_status=current_status,
            )
            raise ValueError(
                f"Task '{task_id}' is not stale (status={current_status}); "
                "only stale tasks can be recovered"
            )

        now = datetime.now(timezone.utc)

        recovery_payload = {
            **(task.payload or {}),
            "recovery": {
                "recovered_by": recovered_by,
                "reason": reason,
                "recovered_at": now.isoformat(),
            },
        }

        update_data = {
            "status": TaskStatus.QUEUED.value,
            "owner_agent_id": None,
            "lease_until": None,
            "claimed_at": None,
            "started_at": None,
            "payload": _json.dumps(recovery_payload),
        }

        updated = self.task_repo.update(task_id, update_data)
        logger.info(
            "task_recovered",
            task_id=task_id,
            recovered_by=recovered_by,
            reason=reason,
        )
        return updated

    def drain_tasks(self) -> int:
        """Reset all claimed/running tasks back to QUEUED for graceful shutdown.

        Called during server shutdown to ensure no tasks are silently dropped.
        Every in-flight task is returned to the queue so a future restart can
        pick it up.

        Returns:
            Number of tasks drained.
        """
        try:
            active_tasks = (
                self.task_repo.find_by_status(TaskStatus.CLAIMED.value)
                + self.task_repo.find_by_status(TaskStatus.RUNNING.value)
            )

            drained = 0
            for task in active_tasks:
                # A server restart cannot grant consent for a second execution.
                if (task.payload or {}).get("pi_hub") == 2:
                    continue
                drain_payload = {
                    **(task.payload or {}),
                    "drain": {
                        "reason": "server_shutdown",
                        "drained_at": datetime.now(timezone.utc).isoformat(),
                    },
                }
                update_data = {
                    "status": TaskStatus.QUEUED.value,
                    "owner_agent_id": None,
                    "lease_until": None,
                    "claimed_at": None,
                    "started_at": None,
                    "payload": _json.dumps(drain_payload),
                }
                self.task_repo.update(task.id, update_data)
                drained += 1

            if drained:
                logger.info("tasks_drained", count=drained)
            else:
                logger.info("tasks_drained_none")

            return drained

        except Exception as e:
            logger.error("drain_tasks_failed", error=str(e))
            return 0

    # ── Admin status transition ──────────────────────────────────────────

    # Valid transitions the admin Kanban board can trigger.
    # Keys = source status, values = set of allowed target statuses.
    _ADMIN_TRANSITIONS: dict[str, set[str]] = {
        "queued":    {"claimed", "running", "cancelled"},
        "claimed":   {"queued", "running", "cancelled"},
        "running":   {"queued", "waiting_approval", "completed", "failed", "cancelled"},
        "waiting_approval": {"queued", "running", "completed", "failed", "cancelled"},
        "completed": {"queued"},
        "failed":    {"queued"},
        "cancelled": {"queued"},
    }

    def admin_transition_status(
        self,
        task_id: str,
        new_status: str,
        admin_id: str,
    ) -> Optional[Task]:
        """Transition a task to *new_status* from the admin Kanban board.

        Validates that the transition is allowed, updates the DB row and
        returns the refreshed ``Task`` model.  Returns ``None`` when the
        task doesn't exist, and raises ``ValueError`` when the transition
        is illegal.
        """
        task = self.task_repo.get_by_id(task_id)
        if not task:
            logger.warning("admin_transition_not_found", task_id=task_id)
            return None

        current = task.status if isinstance(task.status, str) else task.status.value
        if (getattr(task, "payload", None) or {}).get("pi_hub") == 2:
            with self.db.transaction():
                # Generic admin cancellation remains safe; approval requires the
                # dedicated Pi review proof checked under this same writer lock.
                task = self.task_repo.get_by_id(task_id)
                cancellation = task and new_status == "cancelled" and task.status in {"queued", "claimed", "running", "waiting_approval"}
                if not cancellation:
                    raise ValueError("Pi task transition is not allowed; use dedicated Pi review")
                updated = self.task_repo.update(task_id, {
                    "status": new_status, "completed_at": datetime.now(timezone.utc),
                }, pi_authorized=True)
                logger.info("pi_task_admin_cancelled", task_id=task_id,
                            admin_id=admin_id, new_status=new_status)
                return updated
        allowed = self._ADMIN_TRANSITIONS.get(current, set())
        if new_status not in allowed:
            raise ValueError(
                f"Transition {current!r} → {new_status!r} is not allowed. "
                f"Valid targets: {sorted(allowed)}"
            )

        now = datetime.now(timezone.utc).isoformat()
        updates: Dict[str, Any] = {"status": new_status, "updated_at": now}

        # Set contextual timestamps based on the target status.
        if new_status == "claimed":
            updates["claimed_at"] = now
        elif new_status == "running":
            updates["started_at"] = now
        elif new_status == "completed":
            updates["completed_at"] = now
        elif new_status == "queued":
            # Reset assignment when going back to queue.
            updates["owner_agent_id"] = None
            updates["claimed_at"] = None
            updates["started_at"] = None
            updates["lease_until"] = None

        updated = self.task_repo.update(task_id, updates)
        if updated:
            logger.info(
                "admin_task_transition",
                task_id=task_id,
                from_status=current,
                to_status=new_status,
                admin_id=admin_id,
            )
        return updated