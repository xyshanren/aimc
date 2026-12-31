"""Dashboard 路由入口 (C1 2027-01-01 拆分后保留为聚合入口)

原 4863 行单文件已按域拆到 `dashboard/api/`:
  common / pages / channels / usage / accounts / suggestions / intel / keys / settings / eval
本模块保留 `router` (聚合) + 旧导入名 re-export (测试 / onboarding 兼容)。
新代码请直接 import `dashboard.api.<domain>`。
"""

from dashboard.api import router  # noqa: F401

# 旧导入名 re-export (tests / onboarding 通过 dashboard.routes 引用)
from dashboard.api.common import (  # noqa: F401
    _account_to_dict,
    _LOGIN_FAILS,
    _mask_key_display,
    _parse_iso_datetime,
    _TRANSCRIPT_CLIP,
    get_session,
)
from dashboard.api.intel import (  # noqa: F401
    list_sources,
    resolve_cross_source_discrepancy,
    run_source_now,
    toggle_source,
)
from dashboard.api.settings import api_jobs_health  # noqa: F401
from dashboard.api.suggestions import (  # noqa: F401
    approve_price_suggestion,
    get_price_suggestions,
    reject_price_suggestion,
)
from dashboard.api.usage import get_data_freshness  # noqa: F401
