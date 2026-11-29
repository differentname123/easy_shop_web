# -*- coding: utf-8 -*-
"""拼多多网页版买家账号绑定模块（高内聚、可独立插拔）。"""
from __future__ import annotations

from .client import PddBuyerClient
from .contracts import (
    DEFAULT_VIEWPORT_HEIGHT,
    DEFAULT_VIEWPORT_WIDTH,
    PDD_LOGIN_URL,
    PDD_ORDERS_URL,
    PddAccountStatus,
    PddInteractiveLoginSnapshot,
    PddOfflineError,
    PddSessionProvider,
)
from .router import PddBuyerService, create_pdd_buyer_router

__all__ = [
    "DEFAULT_VIEWPORT_HEIGHT",
    "DEFAULT_VIEWPORT_WIDTH",
    "PDD_LOGIN_URL",
    "PDD_ORDERS_URL",
    "PddAccountStatus",
    "PddBuyerClient",
    "PddBuyerService",
    "PddInteractiveLoginSnapshot",
    "PddOfflineError",
    "PddSessionProvider",
    "create_pdd_buyer_router",
]
