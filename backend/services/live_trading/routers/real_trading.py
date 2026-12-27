import logging

from fastapi import APIRouter

from .real_trading_preflight import router as preflight_router
from .real_trading_ledger import router as ledger_router
from .manual_executions import router as manual_executions_router
from .decision_journal import router as decision_journal_router
from .smart_decision import router as smart_decision_router
from .real_trading_lifecycle import router as lifecycle_router

router = APIRouter()
logger = logging.getLogger(__name__)

router.include_router(preflight_router)
router.include_router(ledger_router)
router.include_router(manual_executions_router)
router.include_router(decision_journal_router)
router.include_router(smart_decision_router)
router.include_router(lifecycle_router)
