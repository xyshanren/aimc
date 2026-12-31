"""Dashboard API 路由聚合 (C1 2027-01-01 拆分自 dashboard/routes.py)

子模块: common(helpers) / pages / channels / usage / accounts / suggestions / intel /
keys / settings / eval; 聚合 router 前缀 /dashboard (与拆分前路由表完全一致)。
"""

from fastapi import APIRouter

from dashboard.api import (
    accounts,
    channels,
    eval as eval_api,
    intel,
    keys,
    pages,
    settings as settings_api,
    suggestions,
    usage,
)

router = APIRouter(tags=["dashboard"])
for _mod in (pages, channels, usage, accounts, suggestions, intel, keys,
             settings_api, eval_api):
    # prefix 放在 include_router 上: pages 的 "" 路由 → "/dashboard" (与拆分前一致)
    router.include_router(_mod.router, prefix="/dashboard")
