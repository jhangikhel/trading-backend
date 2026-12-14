"""
Iron condor management endpoints (condor_manager.py): open condors with their
live value and the pending adjustment suggestions; apply / dismiss one, or
close the whole condor. Applying re-checks the suggestion at live prices.

  GET  /options/condors                               open + recently closed condors
  POST /options/condors/{id}/apply/{event_id}         do the suggested adjustment
  POST /options/condors/{id}/dismiss/{event_id}       ignore it
  POST /options/condors/{id}/close                    close all remaining legs now
"""
from fastapi import APIRouter, HTTPException, Request

import condor_manager as cm
import options_market as om
import options_trading as ot

router = APIRouter(prefix="/options/condors", tags=["options"])


def _wrap(fn, *a, **k):
    try:
        return fn(*a, **k)
    except (ot.OptionsError, om.OptionsDataError) as e:
        raise HTTPException(400, str(e)) from e
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


def _user(request):
    return (getattr(request.state, "user", None) or {}).get("username")


@router.get("", summary="Iron condors with live value and pending adjustment suggestions")
def condors():
    return _wrap(cm.list_condors)


@router.post("/{condor_id}/apply/{event_id}", summary="Apply a suggested condor adjustment (re-checked live first)")
def apply(condor_id: int, event_id: int, request: Request):
    return _wrap(cm.apply, condor_id, event_id, _user(request))


@router.post("/{condor_id}/dismiss/{event_id}", summary="Dismiss a suggested condor adjustment")
def dismiss(condor_id: int, event_id: int, request: Request):
    return _wrap(cm.dismiss, condor_id, event_id, _user(request))


@router.post("/{condor_id}/close", summary="Close every remaining leg of the condor now")
def close(condor_id: int, request: Request):
    return _wrap(cm.close_all, condor_id, _user(request))
