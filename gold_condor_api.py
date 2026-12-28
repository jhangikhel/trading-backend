"""
Gold condor endpoints (/gold-condor/...): the Iron condor API (iron_condor_api.build_router)
for the Gold-only section gold_condor_paper.SECTION. Paper or live (Strategy control).
"""
from datetime import date

import gold_condor_paper as gc
from iron_condor_api import build_router

router = build_router(gc.SECTION, "/gold-condor", "gold condor", date(2026, 7, 24), "XAUT")
