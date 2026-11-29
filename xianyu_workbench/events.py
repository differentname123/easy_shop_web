# -*- coding: utf-8 -*-
"""轻量内存事件总线：用于各业务域模块间极简、低耦合的异步解耦通信。"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Dict, List

logger = logging.getLogger("xianyu_workbench.events")

EVENT_IM_CONVERSATIONS_SYNCED = "im.conversations_synced"
EVENT_SHELF_POST_SOLD = "shelf.post_sold"
EVENT_ORDER_PAID = "order.paid"


class EventBus:
    """进程内线程安全发布/订阅总线：单订阅者异常仅记录日志，绝不连坐其他模块。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._handlers: Dict[str, List[Callable[[Dict[str, Any]], None]]] = {}

    def subscribe(self, event_name: str, handler: Callable[[Dict[str, Any]], None]) -> None:
        clean_name = str(event_name or "").strip()
        if not clean_name or not callable(handler):
            return
        with self._lock:
            lst = self._handlers.setdefault(clean_name, [])
            if handler not in lst:
                lst.append(handler)

    def publish(self, event_name: str, payload: Dict[str, Any]) -> None:
        clean_name = str(event_name or "").strip()
        with self._lock:
            handlers = list(self._handlers.get(clean_name) or ())
        data = dict(payload or {})
        for handler in handlers:
            try:
                handler(data)
            except Exception as exc:
                logger.warning("[事件处理异常] event=%s handler=%s err=%s", clean_name, handler, exc)
