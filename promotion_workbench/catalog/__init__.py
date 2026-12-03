# -*- coding: utf-8 -*-
"""左侧可插拔：候选推广标的供给插件包。"""

from .base import CatalogProvider, CatalogTarget
from .custom_json import JsonCatalogProvider
from .mobile_web import MobileWebCatalogProvider

__all__ = [
    "CatalogProvider",
    "CatalogTarget",
    "JsonCatalogProvider",
    "MobileWebCatalogProvider",
]
