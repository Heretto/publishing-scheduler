"""Who may change things.

Reading schedules, jobs and the dashboard is open to every member of the organization.
Changing a schedule, its delivery target or the status exclusions, and running a schedule,
needs an organization admin, because those act with the organization's shared Heretto
account and can send publish bundles to a server of the editor's choosing. Set
``MEMBERS_CAN_EDIT=true`` to let every member do these things.
"""

from typing import Annotated

from fastapi import Depends, HTTPException, status

from hop_core.api.dependencies import CurrentUserContext, get_current_active_user_with_org
from hop_core.models.enums import OrganizationRole

from settings import get_settings


def can_edit(context: CurrentUserContext) -> bool:
    """Whether *context*'s user may change schedules, delivery targets and exclusions."""
    return bool(get_settings().members_can_edit) or context.organization_role == OrganizationRole.ADMIN


async def require_editor(
    context: Annotated[CurrentUserContext, Depends(get_current_active_user_with_org)],
) -> CurrentUserContext:
    if not can_edit(context):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only an organization admin can change schedules, delivery targets and exclusions, or run a schedule.",
        )
    return context


OrgCtx = Annotated[CurrentUserContext, Depends(get_current_active_user_with_org)]
EditorCtx = Annotated[CurrentUserContext, Depends(require_editor)]
