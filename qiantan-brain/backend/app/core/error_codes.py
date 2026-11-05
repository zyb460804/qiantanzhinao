"""统一业务错误码体系（架构审计 P1-4）。

背景
----
响应契约此前三制并存：
- 商户侧成功：``{code: 0, message, data}``（schemas/common.py）；
- 错误侧：FastAPI 裸 ``{"detail": "..."}``；
- admin 侧：裸资源。
且成功信封的 ``code`` 字段从未出现过非 0 值——没有业务错误码体系，
小程序端只能靠 HTTP 状态码 + detail 文案区分错误。

本模块定义错误码分段与 HTTP 状态码的默认映射，供 main.py 的全局
HTTPException 处理器生成统一错误信封::

    {"code": <业务码>, "message": <detail 字符串>, "detail": <detail 原样>}

兼容性铁律（加法不改写）
------------------------
小程序端（miniprogram/app.js、pages/voice/voice.js）的 catch 读
``err.body.detail || err.body.message``，因此错误响应在新增
``code``/``message`` 的同时必须保留 ``detail`` 字段原样——只能加字段，
不能改形状。

分段规则（五位数：前三位 = HTTP 状态码，后两位预留段内细分）
-------------------------------------------------------------
=========  ===========================  ===============================
业务码      语义                          对应 HTTP 状态码
=========  ===========================  ===============================
40000      参数类（BAD_REQUEST）          400
40100      未认证 / 凭证失效              401
40300      越权类（FORBIDDEN）            403
40400      资源不存在（NOT_FOUND）        404
40900      状态冲突类（CONFLICT）         409
42200      校验失败（VALIDATION_FAILED）  422
42900      配额 / 频控类（RATE_LIMITED）  429
50000      服务端类（INTERNAL_ERROR）     500 及其余 5xx
=========  ===========================  ===============================

其中 40900 覆盖高频场景：日结锁定后冲正（P1-3）、「只能修改已确认的
记录」、重复确认等状态机冲突。

默认映射规则（code_for_status）
--------------------------------
``code = HTTP 状态码 × 100``：
400→40000、404→40400、409→40900、422→42200、429→42900、500→50000；
未显式列出的 4xx/5xx 同理外推（401→40100、403→40300、408→40800、
502→50200、503→50300 …）。非 4xx/5xx 的入参（0、302 等）一律兜底
50000——``0`` 是成功信封的保留值，错误响应出现 code=0 会让小程序把
失败误判为成功，绝不允许。

精确接入方式（第二批已落地：高频 raise 换用 BizHTTPException）
--------------------------------------------------------------
方式 B（已落地）：本模块提供 :class:`BizHTTPException`（HTTPException
子类，带 ``biz_code`` 属性），高频错误点把 ``raise HTTPException(...)``
换成 ``raise BizHTTPException(..., biz_code=ErrorCode.XXX)`` 即可携带
精确段内码（40901 日结锁定、40902 库存不足、40903 状态冲突、40904 幂等
冲突、40001 缺字段、40002 金额、40003 数量、40101 凭证、40301 越权、
42901 配额、50001 外部依赖——完整语义表见 ErrorCode docstring）。

main.py 的全局处理器取码逻辑为
``getattr(exc, "biz_code", None) or code_for_status(exc.status_code)``，
未铺码的 ``raise HTTPException(status_code=..., detail=...)`` 签名不动，
继续走默认映射兜底。

方式 A（headers 透传，未采用）::

    raise HTTPException(
        status_code=409,
        detail="日结已锁定，不能修改",
        headers={"X-Error-Code": "40901"},
    )

headers 会随响应下发且需确认网关透传，且码不经 handler 校验口径，弃用。
"""

from __future__ import annotations

import enum
from typing import Any

from fastapi import HTTPException


class ErrorCode(enum.IntEnum):
    """业务错误码常量 — 分段规则见模块 docstring。

    IntEnum 使其可直接与 int 比较 / JSON 序列化为数字，
    与成功信封 ``code: 0`` 的类型口径一致。

    段内细分码（P1-4 第二批：精确业务码铺开）启用后两位，
    规则：**同语义同码**——同一类业务错误无论出现在哪个路由，code 一致；
    未列细分码的场景仍走 ``code_for_status`` 默认映射（40000/40400/…）。

    段内码与状态码的对齐纪律：
    - 细分码前三位与 ``status_code`` 一致（4090x 只配 409、4030x 只配 403）；
    - 唯一例外：参数语义段 ``4000x``（缺字段/金额/数量）允许同时挂在
      400 与 422 两种状态上——两者只是「手工校验」与「框架校验」的差异，
      语义同为参数非法，客户端按同码处理；
    - 状态码为 400 的「状态类」提示（如盘点已结束、已采购项目不能修改）
      不跨段铺 4090x，保持默认 40000。
    """

    # 40000 参数类
    BAD_REQUEST = 40000
    # 40100 未认证 / 凭证失效
    UNAUTHORIZED = 40100
    # 40300 越权类
    FORBIDDEN = 40300
    # 40400 资源不存在
    NOT_FOUND = 40400
    # 40401 点单码无效/已停用（顾客扫码入口定位失败）
    STALL_CODE_INVALID = 40401
    # 40900 状态冲突类（日结锁定、状态机冲突、重复确认）
    CONFLICT = 40900
    # 42200 校验失败
    VALIDATION_FAILED = 42200
    # 42900 配额 / 频控类
    RATE_LIMITED = 42900
    # 50000 服务端类（含其余 5xx 的兜底映射）
    INTERNAL_ERROR = 50000

    # ---- 段内细分（40000 参数类）----
    # 40001 参数缺字段 / 空值（客户名缺失、金额缺失、名称为空等）
    PARAM_MISSING = 40001
    # 40002 金额越界 / 格式非法（售价区间、支付金额、优惠金额、回款超欠款等）
    AMOUNT_INVALID = 40002
    # 40003 数量 / 数值越界（数量上限、报损必须大于0、退款超可退、负数字段等）
    QUANTITY_INVALID = 40003

    # ---- 段内细分（40100 未认证）----
    # 40101 token 失效 / 凭证错误（PIN 码错误等）
    CREDENTIAL_INVALID = 40101

    # ---- 段内细分（40300 越权）----
    # 40301 无权限 / 越权（角色权限不足、跨商户/跨租户操作）
    PERMISSION_DENIED = 40301

    # ---- 段内细分（40900 状态冲突）----
    # 40901 日结锁定（日结已关闭域：不可重复关闭等）
    SETTLEMENT_LOCKED = 40901
    # 40902 库存不足（FIFO 可售不足、单位换算缺导致的可售不足）
    INSUFFICIENT_STOCK = 40902
    # 40903 状态冲突（已撤销、重复确认、状态机不允许、唯一键已存在）
    STATE_CONFLICT = 40903
    # 40904 幂等 / 版本冲突（idempotency_key 被其他流水占用）
    IDEMPOTENCY_CONFLICT = 40904

    # ---- 段内细分（42900 配额）----
    # 42901 配额 / 频控超限（登录限流、推送配额；当前 raise 点在
    # app/core/rate_limiter.py 等本批未铺文件，保留给后续批次）
    QUOTA_EXCEEDED = 42901

    # ---- 段内细分（50000 服务端）----
    # 50001 外部依赖失败（视觉模型未就绪、渠道账单拉取失败等；
    # 允许配在 503 上——语义优先于状态前缀）
    EXTERNAL_DEPENDENCY_FAILED = 50001


class BizHTTPException(HTTPException):
    """携带精确业务码的 ``HTTPException`` — 高频错误点铺码用（方式 B 落地）。

    用法（与 ``HTTPException`` 完全同参，仅多一个必填关键字 ``biz_code``）::

        from app.core.error_codes import BizHTTPException, ErrorCode

        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.INSUFFICIENT_STOCK,
            detail="库存不足，需要10斤，可用5斤",
        )

    - 是 ``HTTPException`` 的子类：既有 ``except HTTPException`` /
      ``pytest.raises(HTTPException)`` / status_code / detail 全部兼容；
    - main.py 全局处理器经 ``getattr(exc, "biz_code", None)`` 优先取精确码，
      未铺码的 ``raise HTTPException(...)`` 仍走 ``code_for_status`` 默认映射
      ——铺码是纯加法，不影响任何既有响应形状；
    - 铁律：**不改既有 raise 的 status_code 与 detail 字符串**，
      只追加 biz_code（数十个测试锁定 detail 文案）。
    """

    def __init__(
        self,
        status_code: int,
        detail: Any = None,
        *,
        biz_code: int | ErrorCode,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.biz_code = int(biz_code)


def code_for_status(status_code: int) -> int:
    """HTTP 状态码 → 默认业务码（规则：状态码 × 100，见模块 docstring）。

    Examples:
        >>> code_for_status(400)
        40000
        >>> code_for_status(409)
        40900
        >>> code_for_status(503)
        50300
        >>> code_for_status(0)  # 非法入参兜底，绝不落到成功保留值 0
        50000

    """
    if 400 <= status_code < 600:
        return status_code * 100
    return int(ErrorCode.INTERNAL_ERROR)


def error_envelope(status_code: int, detail: Any, code: int | None = None) -> dict[str, Any]:
    """构造统一错误信封 ``{"code", "message", "detail"}``。

    - ``code``：显式传入的精确业务码，缺省按 ``code_for_status`` 映射；
    - ``message``：detail 的字符串形态（供只读 message 的新客户端）；
    - ``detail``：**原样保留**（小程序 catch 读 ``err.body.detail``，
      兼容铁律：加法不改写）。
    """
    if code is None:
        code = code_for_status(status_code)
    if isinstance(detail, str):
        message = detail
    elif detail is None:
        message = ""
    else:
        message = str(detail)
    return {"code": int(code), "message": message, "detail": detail}
