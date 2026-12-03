"""统一分页参数防护（审计 P1-1）— 收口各列表端点对 page/limit 的下界与上限。

背景与口径（分页三制并存且防护不齐）：
- purchase/history 此前对 page/limit 完全不设防：limit=-1 在 SQLite 等于无
  上限返回全表，page=0 在 PostgreSQL 上 (page-1)*limit 为负 OFFSET 直接 500。
- voice/inventory/pos/catalog-suppliers 只挡 limit≤0（RA-12 语义），但 limit
  无上限（999999 拉全表）、page 无下界（负 OFFSET 同上）。
- catalog/skus 走 FastAPI Query(ge/le) 校验，越界 422，属比 clamp 更强的
  方言，不在本模块收口范围（统一 clamp 行为，不强改方言）。

统一约定：
- sanitize_page(page)：page<1（0/负数）一律归 1，杜绝负 OFFSET。
- sanitize_limit(limit)：limit≤0 返回 0——沿用 RA-12/QA2-13 已被测试锁定的
  「limit≤0 → 空列表」语义，端点拿到 0 后按各自既有信封短路返回空 data，
  或直接交给 SQL LIMIT 0（SQLite/PG 均安全返回零行）；limit>cap 截到 cap，
  防大 limit 拉全表。注意：返回 0 不可流入 ceil(total/limit) 之类的分页元
  数据计算（除零），那类端点（如 purchase/history 的 pages）需先短路。
- cap 统一取 100：现有测试对分页 limit 的最大取值为 50（inventory/history
  limit=50、catalog/suppliers 默认 50），pos/orders 与 operations/waste 已有
  min(limit, 100) 先例；取 100 不破坏任何现有测试。operations 客户流水与
  catalog/suppliers 原先的 min(limit, 200) 上限随之统一收到 100，合法区间
  [1,100] 内行为不变。
- 合法区间（page≥1、1≤limit≤cap）内的请求响应结构一字不改——本模块只做
  参数归一，不加不删响应字段。
"""

from __future__ import annotations


# 每页条数全局上限。各端点无特殊理由一律用默认值，需要放宽时在调用处
# 显式传 cap 并写明依据。
DEFAULT_PAGE_SIZE_CAP = 100


def sanitize_page(page: int | None) -> int:
    """页码下界防护：page<1（0/负数）归 1。

    page<1 时 (page-1)*limit 会得到负 OFFSET：PostgreSQL 直接报错 500，
    SQLite 静默当 0 处理——两侧行为不一致且 PG 侧是硬故障，统一归 1。
    """
    if page is None or page < 1:
        return 1
    return page


def sanitize_limit(limit: int | None, default: int = 20, cap: int = DEFAULT_PAGE_SIZE_CAP) -> int:
    """每页条数防护：≤0 返回 0（RA-12 空列表语义），>cap 截到 cap。

    default 仅在 limit 缺失（None）时兜底；FastAPI 路由参数通常已带声明
    默认值，正常不会走到该分支。
    """
    if limit is None:
        return default
    if limit < 1:
        return 0
    return min(limit, cap)


def paged_envelope(items: list | None, page: int, limit: int, total: int | None) -> dict:
    """构造统一分页元信息 ``{"page", "limit", "total"}``（加法不改写形状）。

    背景（A3-04）：同是「分页列表」，各端点 ``total`` 存在 ``meta.total`` /
    ``data.total`` / 缺失三种形态。本函数与 ``app.schemas.common.PaginatedMeta``
    对齐，供列表端点把返回值合并进既有 ``meta``，只把 ``total`` 补齐、保留
    ``meta`` 其它字段。**禁止把 ``data`` 数组改成对象**——``items`` 仅用于
    ``total`` 缺省时推断与文档语义，端点仍原样返回数组数据。

    ``total`` 为调用方给出的全量总数；未提供（None）时以 ``len(items)`` 兜底
    （只覆盖「当前页即全部」的情形，翻页场景务必显式传精确总数）。
    """
    if total is None:
        total = len(items) if items is not None else 0
    return {"page": page, "limit": limit, "total": total}
