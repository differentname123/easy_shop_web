#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# 便易屋主域名独立导航门户一键安装/更新脚本 (easyeverything.cn / www.easyeverything.cn)
# 用法：
#   首次部署并自动申请 HTTPS 证书：
#     bash /root/easy_shop_web/site_portal/install_portal.sh --email 你的邮箱
#   后续仅更新静态页面（保留已有 HTTPS 配置）：
#     bash /root/easy_shop_web/site_portal/install_portal.sh
# ==============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PORTAL_DIR="/var/www/easyeverything_portal"
NGINX_SRC="${SCRIPT_DIR}/easyeverything.cn.conf"
NGINX_AVAIL="/etc/nginx/sites-available/easyeverything.cn.conf"
NGINX_ENABLED="/etc/nginx/sites-enabled/easyeverything.cn.conf"
CERTBOT_EMAIL=""
FORCE_NGINX=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --email)
      CERTBOT_EMAIL="${2:-}"
      shift 2
      ;;
    --force-nginx)
      FORCE_NGINX=1
      shift
      ;;
    *)
      echo "未知参数: $1" >&2
      exit 2
      ;;
  esac
done

echo "▶ 1. 同步主域名导航页静态资源 -> ${PORTAL_DIR}"
mkdir -p "${PORTAL_DIR}" /var/www/html
cp -f "${SCRIPT_DIR}/index.html" "${PORTAL_DIR}/index.html"
if [[ -f "${REPO_ROOT}/mobile_web/static/icons/mps-beian.png" ]]; then
  cp -f "${REPO_ROOT}/mobile_web/static/icons/mps-beian.png" "${PORTAL_DIR}/mps-beian.png"
fi
chmod 755 "${PORTAL_DIR}"
chmod -R a+rX "${PORTAL_DIR}"

echo "▶ 2. 部署独立 Nginx 配置 -> ${NGINX_AVAIL}"
HAD_SSL=0
if grep -qs "ssl_certificate" "${NGINX_AVAIL}" 2>/dev/null; then
  HAD_SSL=1
fi
if [[ ! -f "${NGINX_AVAIL}" || "${FORCE_NGINX}" -eq 1 ]]; then
  if [[ -f "${NGINX_AVAIL}" ]]; then
    cp "${NGINX_AVAIL}" "${NGINX_AVAIL}.bak.$(date +%Y%m%d%H%M%S)"
  fi
  cp -f "${NGINX_SRC}" "${NGINX_AVAIL}"
  ln -sf "${NGINX_AVAIL}" "${NGINX_ENABLED}"
  echo "ℹ️ 已写入 ${NGINX_AVAIL}"
else
  echo "ℹ️ 已存在 ${NGINX_AVAIL}，保留现有配置与证书（如需覆盖请加 --force-nginx）"
fi

nginx -t
systemctl reload nginx

if ! grep -qs "ssl_certificate" "${NGINX_AVAIL}" 2>/dev/null; then
  if [[ -n "${CERTBOT_EMAIL}" ]]; then
    echo "▶ 3. 自动为 easyeverything.cn 与 www.easyeverything.cn 申请 HTTPS 证书..."
    certbot --nginx --non-interactive --agree-tos --redirect -m "${CERTBOT_EMAIL}" \
      -d easyeverything.cn -d www.easyeverything.cn
  elif [[ -d /etc/letsencrypt/live/easyeverything.cn ]] && command -v certbot >/dev/null 2>&1; then
    certbot install --nginx --non-interactive --cert-name easyeverything.cn --redirect || true
  else
    echo "ℹ️ 暂未配置 HTTPS，如需一键开启 HTTPS 请加参数: --email 你的邮箱"
  fi
fi

nginx -t
systemctl reload nginx
echo "✅ 主域名导航页部署完成：https://www.easyeverything.cn/ & https://easyeverything.cn/"
