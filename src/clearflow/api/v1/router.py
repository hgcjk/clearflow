from __future__ import annotations

from fastapi import APIRouter

from clearflow.api.v1 import accounts, aml, audit, auth, copilot, reconciliation, transfers

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(accounts.router)
api_router.include_router(accounts.fx_router)
api_router.include_router(transfers.router)
api_router.include_router(transfers.ledger_router)
api_router.include_router(reconciliation.router)
api_router.include_router(aml.router)
api_router.include_router(audit.router)
api_router.include_router(copilot.router)
