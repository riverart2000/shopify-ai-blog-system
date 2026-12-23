"""Registry of task types. Each one sees only its own tools (guardrail #1)."""

from __future__ import annotations

from task_agent.tasks.affiliate import PROMOTE_LINK, PROMOTE_LINK_POST
from task_agent.tasks.base import Finish, JobDeps, TaskSpec
from task_agent.tasks.mentions import FIND_MENTIONS
from task_agent.tasks.promote import PROMOTE_EVENT, PROMOTE_POST
from task_agent.tasks.replies import ANSWER_EMAIL
from task_agent.tasks.research import RESEARCH
from task_agent.tasks.sync import SYNC_EVENTS

TASKS: dict[str, TaskSpec] = {
    spec.type: spec
    for spec in (
        RESEARCH, PROMOTE_EVENT, PROMOTE_POST, PROMOTE_LINK, PROMOTE_LINK_POST, FIND_MENTIONS, ANSWER_EMAIL,
        SYNC_EVENTS,
    )  # fmt: skip
}

# Task types Joe can pick for a template (promote_post and promote_link_post jobs are only made by their planner;
# find_mentions and answer_email only by the worker's schedule).
TEMPLATE_TYPES = ("research", "promote_event", "promote_link", "sync_events")

__all__ = ["TASKS", "TEMPLATE_TYPES", "Finish", "JobDeps", "TaskSpec"]
