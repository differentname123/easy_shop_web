# -*- coding: utf-8 -*-
"""
移动端服务全局配置模块
"""
from infrastructure.logging_utils import logger
from infrastructure.settings import get_settings

settings = get_settings()

# 拼多多、仓储与启动入口消费同一份配置，不回溯仓库父级。
PDD_CLIENT_ID = settings.pdd_client_id
MONGO_DB_NAME = settings.mongo_db_name
AUTH_SECRET = settings.auth_secret

# 业务安全与防刷约束常量
ORDER_SYNC_INTERVAL = 180       # 增量订单拉取全局最小冷却间隔 (秒)
ORDER_SYNC_MAX_PAGES = 5        # 单次增量拉单最大翻页数
AUTH_NEGATIVE_STATUS_TTL = 300  # 我的页普通查询复用明确未授权状态；主动核验可绕过
PRODUCT_DETAIL_TTL = 600        # 官方详情有效期，摘要更新不能延长它
PROMOTION_LINK_TTL = 3 * 86400   # 站长推广链接的来源有效期，不由内存回填续期
TB_PROMOTION_LINK_TTL = 6 * 3600    # 淘宝通用推广链受活动/领券窗口影响大，最长保鲜 6 小时
OFF_PROMOTION_RECHECK_TTL = 12 * 3600  # 已标记下架/停推商品允许自动复核的最短冷却时间 (秒)
CACHE_MAX_RECOMMEND = 256       # 首页推荐流缓存最大条目
CACHE_MAX_DETAIL = 2048         # 商品详情缓存最大条目
CACHE_MAX_SEARCH = 1024         # 搜索缓存最大条目
CACHE_MAX_PROMOTION = 4096      # 推手专属转链缓存最大条目


def promotion_link_ttl_for_platform(platform: str) -> int:
    """按平台返回站长通用推广链接缓存的最大有效窗口（秒）。"""
    if str(platform or "").strip().lower() == "taobao":
        return TB_PROMOTION_LINK_TTL
    return PROMOTION_LINK_TTL


