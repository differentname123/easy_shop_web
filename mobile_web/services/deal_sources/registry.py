# -*- coding: utf-8 -*-
"""
好价线报数据源插件注册表（唯一真源）。
"""
from __future__ import annotations

from typing import Dict, Iterable, Optional

from .baicaio import BaicaioSource
from .base import BaseDealSource
from .dataoke import DataokeSource
from .empire_deal import KieesSource, NiuzaSource
from .guangdiu import GuangdiuSource
from .guideofshopping import GuideOfShoppingSource
from .haodanku import HaodankuSource
from .ithome_lapin import IthomeLapinSource
from .jingtuitui import JingtuituiSource
from .jingxianbao import JingxianbaoSource
from .lanpixia import LanpixiaSource
from .m_zzzdm import MZzzdmSource
from .manmanbuy import ManmanbuySource
from .pconline import PconlineSource
from .queshu import QueshuSource
from .tehuicaicai import TehuicaicaiSource
from .telegram import TelegramChannelSource
from .tuan0818 import Tuan0818Source
from .xianbaofun import XianbaoFunSource
from .xuandan import XuandanSource
from .zdzdm import ZdzdmSource
from .zhetaoke import ZhetaokeSource

_SOURCE_REGISTRY: Dict[str, BaseDealSource] = {}


def register_source(source: BaseDealSource, *, aliases: Iterable[str] = ()) -> BaseDealSource:
    keys = [source.resolved_source_key, *(aliases or ())]
    for key in keys:
        k = str(key or "").strip()
        if k:
            _SOURCE_REGISTRY[k] = source
    return source


def _init_builtin_sources() -> None:
    if _SOURCE_REGISTRY:
        return
    register_source(TehuicaicaiSource())
    register_source(GuangdiuSource())
    register_source(HaodankuSource())
    register_source(XuandanSource())
    register_source(Tuan0818Source())
    register_source(MZzzdmSource(), aliases=("zzzdm",))
    register_source(TelegramChannelSource())
    register_source(IthomeLapinSource())
    register_source(KieesSource())
    register_source(NiuzaSource())
    register_source(ZdzdmSource())
    register_source(BaicaioSource())
    register_source(LanpixiaSource())
    register_source(DataokeSource())
    register_source(GuideOfShoppingSource())
    register_source(XianbaoFunSource())
    register_source(ZhetaokeSource())
    register_source(ManmanbuySource())
    register_source(JingxianbaoSource())
    register_source(QueshuSource())
    register_source(JingtuituiSource())
    register_source(PconlineSource())


def get_source(source_key: str) -> Optional[BaseDealSource]:
    _init_builtin_sources()
    return _SOURCE_REGISTRY.get(str(source_key or "").strip())


def list_sources() -> Dict[str, BaseDealSource]:
    _init_builtin_sources()
    return dict(_SOURCE_REGISTRY)


def get_source_troubleshooting(site_key: str) -> Dict[str, str]:
    _init_builtin_sources()
    src = _SOURCE_REGISTRY.get(str(site_key or "").strip())
    if src is not None and src.troubleshooting:
        return dict(src.troubleshooting)
    for item in _SOURCE_REGISTRY.values():
        if item.site_key == site_key and item.troubleshooting:
            return dict(item.troubleshooting)
    return {}
