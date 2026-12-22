"""Call queue, call outcome, and calling settings routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query

from ...models.call_eligibility import CallOutcomeError
from ...schemas.call import (
    CallOutcomeCreateRequest,
    CallQueueResponse,
    CallingSettingsResponse,
    CallingSettingsUpdateRequest,
    call_queue_item_to_response,
    calling_settings_to_response,
)
from ...schemas.lead import LeadResponse, business_to_response
from ...services.call_eligibility_service import CallEligibilityService
from ..deps import get_call_eligibility_service

router = APIRouter(tags=["Call Queue"])


@router.get("/call-queue", response_model=CallQueueResponse)
def list_call_queue(
    service: Annotated[CallEligibilityService, Depends(get_call_eligibility_service)],
    category: str = Query(default="Ready to Call"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    override_early: bool = Query(default=False),
) -> CallQueueResponse:
    try:
        result = service.list_call_queue(
            category=category,
            page=page,
            page_size=page_size,
            override_early=override_early,
        )
    except CallOutcomeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return CallQueueResponse(
        items=[call_queue_item_to_response(item) for item in result.items],
        total=result.total,
        page=result.page,
        page_size=result.page_size,
        has_next_page=(result.page * result.page_size) < result.total,
        category=result.category,
        override_early=result.override_early,
    )


@router.get("/call-settings", response_model=CallingSettingsResponse)
def get_call_settings(
    service: Annotated[CallEligibilityService, Depends(get_call_eligibility_service)],
) -> CallingSettingsResponse:
    return calling_settings_to_response(service.get_settings())


@router.patch("/call-settings", response_model=CallingSettingsResponse)
def update_call_settings(
    payload: CallingSettingsUpdateRequest,
    service: Annotated[CallEligibilityService, Depends(get_call_eligibility_service)],
) -> CallingSettingsResponse:
    if not payload.model_fields_set:
        raise HTTPException(status_code=400, detail="No fields provided for update")
    try:
        settings = service.update_settings(payload.model_dump(exclude_unset=True))
    except CallOutcomeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return calling_settings_to_response(settings)


@router.post("/leads/{lead_id}/call-outcomes", response_model=LeadResponse)
def record_call_outcome(
    lead_id: str,
    payload: CallOutcomeCreateRequest,
    service: Annotated[CallEligibilityService, Depends(get_call_eligibility_service)],
) -> LeadResponse:
    try:
        lead = service.record_call_outcome(
            lead_id,
            outcome=payload.outcome,
            notes=payload.notes,
            occurred_at=payload.occurred_at,
            outcome_id=payload.outcome_id,
            email=payload.email,
            contact_name=payload.contact_name,
            callback_at=payload.callback_at,
            cooldown_hours=payload.cooldown_hours,
        )
    except CallOutcomeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    return business_to_response(lead, service.get_settings())


@router.post("/leads/{lead_id}/reactivate", response_model=LeadResponse)
def reactivate_lead(
    lead_id: str,
    service: Annotated[CallEligibilityService, Depends(get_call_eligibility_service)],
) -> LeadResponse:
    lead = service.reactivate_lead(lead_id)
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    return business_to_response(lead, service.get_settings())
