"""员工管理与权限 API (section 4.17).

提供：
- 角色/权限定义查询
- 员工 CRUD
- require_permission 依赖：路由级权限执行
"""

import hmac
import re
import uuid

import bcrypt
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.error_codes import BizHTTPException, ErrorCode
from app.core.rate_limiter import (
    check_rate_limit,
    clear_attempts,
    record_failed_attempt,
)
from app.core.sanitize import sanitize_display_name as _sanitize_display_name
from app.core.security import create_access_token, get_current_merchant
from app.database import get_db
from app.models.merchant import Merchant
from app.models.staff import ROLE_PERMISSIONS, StaffMember
from app.schemas.common import AnyResponse


router = APIRouter(prefix="/api/v1/staff", tags=["staff"])

# P1-4：PIN 格式约束（服务端强制；前端原有 4-6 位只是客户端校验）
_PIN_PATTERN = re.compile(r"^\d{4,6}$")


def _hash_pin(pin: str) -> str:
    """PIN → bcrypt 哈希。"""
    return bcrypt.hashpw(pin.encode("utf-8"), bcrypt.gensalt()).decode("ascii")


def _is_hashed(stored: str | None) -> bool:
    return stored is not None and stored.startswith("$2")  # bcrypt 前缀


def _normalize_and_validate_pin(pin: str | None) -> str | None:
    """入参校验：None/'' → None（清空）；否则必须 4-6 位数字，返回哈希。"""
    if pin is None or pin == "":
        return None
    pin = str(pin).strip()
    if not _PIN_PATTERN.fullmatch(pin):
        raise HTTPException(status_code=422, detail="PIN 必须是 4-6 位数字")
    return _hash_pin(pin)


# BUG-25：手机号格式约束（列 String(20)；此前 30 位任意串 SQLite 落库成功、
# PG 上超列宽 DataError→500）。
_PHONE_PATTERN = re.compile(r"^\+?[\d\s-]{3,20}$")


def _normalize_and_validate_phone(phone: object | None) -> str | None:
    """入参校验：None/'' → None；否则仅数字/空格/连字符（可选前导 +），≤20 位。"""
    if phone is None or phone == "":
        return None
    phone = str(phone).strip()
    if not phone:
        return None
    if not _PHONE_PATTERN.fullmatch(phone):
        raise HTTPException(
            status_code=422,
            detail="手机号格式不正确（仅数字/空格/连字符，最长 20 位）",
        )
    return phone


# ═══════════════════════════════════════════════════════════════
# 权限依赖（供其他路由使用）
# ═══════════════════════════════════════════════════════════════


class PermissionContext:
    """权限上下文 — 记录当前操作者身份和权限检查结果."""

    def __init__(
        self, merchant_id: uuid.UUID, staff_id: uuid.UUID | None, role: str, permissions: set[str]
    ):
        self.merchant_id = merchant_id
        self.staff_id = staff_id
        self.role = role
        self.permissions = permissions


# 高风险权限：即使 owner 默认全权，这些操作仍建议显式记录审计日志
# 修复（审计 P1-7）：原实现 role 硬编码 "owner"，员工通过省略 X-Staff-Id 头即可冒充 owner。
HIGH_RISK_PERMISSIONS: set[str] = {
    "order_refund",
    "daily_settle",
    "void_record",
    "record_waste",
}


async def _resolve_operator_role(
    db: AsyncSession, merchant: Merchant, request: Request | None = None
) -> tuple[str, uuid.UUID | None]:
    """解析当前操作者角色（QA2-10 抽取，require_permission 与 check 共用）。

    解析次序与原 require_permission 完全一致：
      1. token role claim（get_current_merchant 写入 merchant._token_role），
         缺省回退 "owner"；
      2. token 携带 staff_id claim → 校验员工存在/归属/在职后取员工角色
         （停用/不存在/跨商户 → 403，与路由拦截口径一致）；
      3. 兼容 X-Staff-Id 请求头（过渡方案，优先级低于 token claim）。

    返回 (role, staff_id)。
    """
    role = getattr(merchant, "_token_role", None) or "owner"
    staff_id: uuid.UUID | None = None

    # 优先从 token 的 staff_id claim 取员工身份（fail-closed：畸形/停用/不存在一律拒绝，
    # 绝不退回 X-Staff-Id）
    token_staff_id = getattr(merchant, "_token_staff_id", None)
    if token_staff_id is not None:
        if token_staff_id == "":
            raise BizHTTPException(
                status_code=401,
                biz_code=ErrorCode.CREDENTIAL_INVALID,
                detail="员工令牌身份标识无效",
            )
        try:
            sid = uuid.UUID(str(token_staff_id))
        except (ValueError, TypeError) as err:
            raise BizHTTPException(
                status_code=401,
                biz_code=ErrorCode.CREDENTIAL_INVALID,
                detail="员工令牌身份标识无效",
            ) from err
        staff = await db.get(StaffMember, sid)
        if staff and staff.merchant_id == merchant.id and staff.is_active:
            role = staff.role
            staff_id = sid
        else:
            # 修复（F1）：token 携带 staff_id 但员工已停用/不存在/不属于此商户 → 拒绝。
            # 原实现仅不进入 if 分支，role 仍保持 token 中的角色，权限残留。
            raise BizHTTPException(
                status_code=403,
                biz_code=ErrorCode.PERMISSION_DENIED,
                detail="员工账号已停用或不存在",
            )
    elif role == "owner" and request is not None:
        # 兼容：仅当 token 无 staff_id 且本身为 owner 令牌时允许 X-Staff-Id 降权模拟普通员工，
        # 禁止低权限 token 借助 X-Staff-Id 提权，亦禁止通过该头提权为管理员角色。
        staff_header = request.headers.get("X-Staff-Id")
        if staff_header:
            try:
                sid = uuid.UUID(staff_header)
                staff = await db.get(StaffMember, sid)
                if (
                    staff
                    and staff.merchant_id == merchant.id
                    and staff.is_active
                    and staff.role not in ("market_admin", "tenant_admin", "platform_admin")
                ):
                    role = staff.role
                    staff_id = sid
            except ValueError:
                pass

    return role, staff_id


def require_permission(permission: str):
    """路由级权限依赖工厂。用法: Depends(require_permission("void_record")).

    在路由层直接拦截无权限用户, 返回 403。

    修复（审计 P1-7）：role 从 token 注入（get_current_merchant 已将 token 的
    role/staff_id 写到 merchant._token_role / _token_staff_id），不再硬编码 "owner"。
    兼容保留 X-Staff-Id 头作为补充来源，但优先取 token claim。
    未来员工有自己的 JWT 时，token role 即员工角色，此检查自动生效。

    QA2-10：角色解析抽取为 _resolve_operator_role，与 /permissions/check
    信息端点共用同一实现，杜绝两处口径漂移。
    """

    async def _check(
        request: Request,
        merchant: Merchant = Depends(get_current_merchant),
        db: AsyncSession = Depends(get_db),
    ) -> PermissionContext:
        role, staff_id = await _resolve_operator_role(db, merchant, request)

        perms = ROLE_PERMISSIONS.get(role, set())
        # 租户/平台管理员虽然不在 staff 的 ROLE_PERMISSIONS 中，但按安全要求
        # 可以管理员工（尤其是授予 market_admin 角色）。
        if role in ("tenant_admin", "platform_admin") and permission == "manage_staff":
            perms = {permission}
        if permission not in perms:
            raise BizHTTPException(
                status_code=403,
                biz_code=ErrorCode.PERMISSION_DENIED,
                detail=f"角色 {role} 无权限执行 {permission}",
            )
        return PermissionContext(
            merchant_id=merchant.id,
            staff_id=staff_id,
            role=role,
            permissions=perms,
        )

    return _check


def require_role(*roles: str):
    """仅允许指定操作角色（owner/manager 等）。

    用于「商户级设置」写接口：摊位名称、经营偏好、推送开关等应由老板/店长管理，
    收银员/采购员/理货员不应改动全摊配置。
    """

    async def _check(
        request: Request,
        merchant: Merchant = Depends(get_current_merchant),
        db: AsyncSession = Depends(get_db),
    ) -> str:
        role, _ = await _resolve_operator_role(db, merchant, request)
        if role not in roles:
            raise BizHTTPException(
                status_code=403,
                biz_code=ErrorCode.PERMISSION_DENIED,
                detail="当前角色无权限修改摊位设置",
            )
        return role

    return _check


# ═══════════════════════════════════════════════════════════════
# 角色与员工 CRUD
# ═══════════════════════════════════════════════════════════════


@router.get("/roles", response_model=AnyResponse)
async def list_roles():
    """Return available roles and their permissions."""
    return {
        "code": 0,
        "data": [
            {"role": name, "permissions": sorted(perms)} for name, perms in ROLE_PERMISSIONS.items()
        ],
    }


@router.post("/login", response_model=AnyResponse)
async def staff_login(
    body: dict,
    request: Request,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """员工 PIN 登录：验证员工身份后签发带 staff_id claim 的 JWT。

    商户（owner）已登录状态下，员工输入 PIN 切换身份。前端拿到 staff token
    后替换 owner token，后续请求的 require_permission 会从 token 读
    role/staff_id 执行权限拦截。

    修复（审计 C-6/H2）：
      - 接入登录限流（staff_id 作为 key，5 次失败锁 15 分钟），防止 PIN 暴力破解。
      - PIN 比较改为 hmac.compare_digest 常量时间比较，杜绝时序侧信道。

    修复（F2 限流投毒 DoS）：
      - 限流 key 改为 f"{merchant.id}:{staff_id}"。原 key 仅用 staff_id（全局），
        恶意 owner 可对任意员工 UUID 发 10 次错 PIN 把该员工在所有商户下锁定 1 小时。
        加 merchant_id 前缀后，限流维度与归属校验保持一致。
      - 顺序调整：先做 staff 存在性 + 归属校验（404），通过后才进入限流/PIN 校验。
        避免攻击者用 404 探测的方式把不存在的 staff_id 计入失败次数。
    """
    staff_id = body.get("staff_id")
    pin_code = body.get("pin_code")
    if not staff_id or not pin_code:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="需要 staff_id 和 pin_code",
        )
    try:
        sid = uuid.UUID(str(staff_id))
    except (ValueError, TypeError) as err:
        raise HTTPException(status_code=400, detail="staff_id 格式无效") from err
    # 限流 key 加 merchant_id 前缀，防止跨商户投毒锁定他人员工
    rl_key = f"{merchant.id}:{sid}"
    # 先做归属校验：员工不存在/不属于此商户 → 404，不计入限流（避免 404 探测投毒）
    staff = await db.get(StaffMember, sid)
    if not staff or staff.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="员工不存在")
    # 通过归属校验后再检查限流（C-6）：超限抛 429
    await check_rate_limit(request, rl_key)
    if not staff.is_active:
        await record_failed_attempt(request, rl_key)
        raise BizHTTPException(
            status_code=403,
            biz_code=ErrorCode.PERMISSION_DENIED,
            detail="员工已停用",
        )
    # 应用层断言（V3-H1）：owner 只能由商户本人（merchants）承载，员工表
    # 不允许 owner 行 —— create/update 已禁、迁移 n6d7e8f9a0b1 清理存量、
    # seed 不再生成。此处兜底：未来任何写入路径复活 role='owner' 员工行，
    # 也绝不为其签发带 owner 全权限的员工 token。
    if staff.role == "owner":
        raise BizHTTPException(
            status_code=403,
            biz_code=ErrorCode.PERMISSION_DENIED,
            detail="owner 角色不允许员工登录",
        )
    # 常量时间比较（H2）：避免时序侧信道泄露正确 PIN 的前缀
    # P1-4：存量兼容 —— 哈希行走 bcrypt 校验；旧明文行走 compare_digest，
    # 命中后即时透明升级为 bcrypt 哈希落库（无需管理员介入迁移）。
    submitted = str(pin_code)
    pin_ok = False
    if staff.pin_code:
        if _is_hashed(staff.pin_code):
            try:
                pin_ok = bcrypt.checkpw(submitted.encode("utf-8"), staff.pin_code.encode("ascii"))
            except ValueError:
                pin_ok = False
        else:
            pin_ok = hmac.compare_digest(staff.pin_code, submitted)
            if pin_ok:
                staff.pin_code = _hash_pin(submitted)
                await db.commit()
    if not pin_ok:
        await record_failed_attempt(request, rl_key)
        raise BizHTTPException(
            status_code=401,
            biz_code=ErrorCode.CREDENTIAL_INVALID,
            detail="PIN 码错误",
        )
    # 登录成功，清除该限流 key 的失败记录
    await clear_attempts(request, rl_key)
    token = create_access_token(merchant.id, role=staff.role, staff_id=staff.id)
    return {
        "code": 0,
        "data": {
            "token": token,
            "staff_id": str(staff.id),
            "name": staff.name,
            "role": staff.role,
            "permissions": sorted(ROLE_PERMISSIONS.get(staff.role, set())),
        },
    }


@router.get("", response_model=AnyResponse)
async def list_staff(
    include_inactive: bool = False,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """获取员工列表。

    - 默认仅返回 is_active=True 的员工（向后兼容）。
    - include_inactive=true 时返回全部员工（含已停用），用于"已停用员工"恢复入口。
    """
    stmt = select(StaffMember).where(StaffMember.merchant_id == merchant.id)
    if not include_inactive:
        stmt = stmt.where(StaffMember.is_active.is_(True))
    rows = (await db.execute(stmt)).scalars().all()
    return {
        "code": 0,
        "data": [
            {
                "staff_id": str(s.id),
                "name": s.name,
                "phone": s.phone,
                "role": s.role,
                "is_active": s.is_active,
                "permissions": sorted(ROLE_PERMISSIONS.get(s.role, set())),
            }
            for s in rows
        ],
    }


@router.post("", response_model=AnyResponse)
async def create_staff(
    body: dict,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("manage_staff")),
):
    # B-F01（QA 2026-10-10）：姓名净化（此前 <script> 载荷原样落库），与
    # catalog 商品名同款净化链（剥零宽/双向控制符 → NFKC → 剥 <>"'`）。
    name = _sanitize_display_name(body.get("name"))
    role = body.get("role", "cashier")
    if not name:
        raise BizHTTPException(
            status_code=400,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="姓名不能为空",
        )
    # X15（QA 2026-10-04）：员工姓名 ≤50 字，对齐 catalog 商品名口径
    # （此前 300 字姓名 200 落库，撑爆列表/卡片）。
    if len(name) > 50:
        raise HTTPException(status_code=422, detail="员工姓名不能超过 50 个字")
    if role not in ROLE_PERMISSIONS:
        raise HTTPException(status_code=400, detail=f"无效角色: {role}")
    # 安全（垂直提权修复）：owner 只能是商户本人，不允许经员工体系创建
    if role == "owner":
        raise HTTPException(status_code=400, detail="不允许创建 owner 角色的员工")
    # 安全（审计 R1）：market_admin 属于管理员角色，仅租户/平台管理员可授予；
    # owner 等普通商户操作者只能创建 manager/cashier/purchaser/stocker 等普通员工。
    if role == "market_admin" and _perm.role not in ("tenant_admin", "platform_admin"):
        raise BizHTTPException(
            status_code=403,
            biz_code=ErrorCode.PERMISSION_DENIED,
            detail="仅租户/平台管理员可创建市场管理员",
        )

    # QA-21：创建员工时 PIN 必填 —— 此前允许 pin_code 缺失落 NULL，产生一批
    # 无法 PIN 登录却处于 active 状态的员工行。缺失/空 → 422；格式非法仍走
    # _normalize_and_validate_pin 的既有 422 口径（4-6 位数字）。
    pin_hash = _normalize_and_validate_pin(body.get("pin_code"))
    if pin_hash is None:
        raise BizHTTPException(
            status_code=422,
            biz_code=ErrorCode.PARAM_MISSING,
            detail="请设置员工 PIN",
        )

    s = StaffMember(
        merchant_id=merchant.id,
        name=name,
        # BUG-25：手机号走格式/长度校验（422），不再裸取直存
        phone=_normalize_and_validate_phone(body.get("phone")),
        role=role,
        # P1-4：服务端校验 4-6 位数字并 bcrypt 哈希落库（不再明文）
        pin_code=pin_hash,
    )
    db.add(s)
    try:
        await db.commit()
    except IntegrityError:
        # QA-12/MC-01：同商户手机号唯一约束（含并发窗口），转义为 409 而非 500
        await db.rollback()
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail="该手机号已存在员工",
        ) from None
    await db.refresh(s)
    return {"code": 0, "data": {"staff_id": str(s.id), "name": s.name, "role": s.role}}


@router.put("/{staff_id}", response_model=AnyResponse)
async def update_staff(
    staff_id: uuid.UUID,
    body: dict,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("manage_staff")),
):
    """更新员工字段。

    支持 name / phone / pin_code / role / is_active 字段更新。
    pin_code 字段：
      - 不传：保持原值（默认）
      - 传 ''（空字符串）：显式清空已有 PIN（区别于"不修改"）
      - 传非空字符串：更新为新 PIN
    """
    s = await db.get(StaffMember, staff_id)
    if not s or s.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="员工不存在")
    # X15（QA 2026-10-04）：更新路径同款姓名长度上限（≤50 字，对齐创建口径）。
    # B-F01：长度校验基于净化后的名字，与创建口径一致。
    if "name" in body and len(_sanitize_display_name(body.get("name"))) > 50:
        raise HTTPException(status_code=422, detail="员工姓名不能超过 50 个字")
    for f in ("name", "phone", "pin_code"):
        if f in body:
            # pin_code 允许显式清空（空字符串）；其余字段空值跳过更新
            value = body[f]
            if value == "" and f != "pin_code":
                continue
            if f == "pin_code":
                # P1-4：更新 PIN 同样走服务端校验 + bcrypt 哈希
                setattr(s, f, _normalize_and_validate_pin(value))
            elif f == "name":
                # B-F01（QA 2026-10-10）：更新路径姓名同样净化；全坏字符清成
                # 空串时视为未修改跳过，避免把名字静默清空。
                value = _sanitize_display_name(value)
                if not value:
                    continue
                setattr(s, f, value)
            elif f == "phone":
                # BUG-25：更新路径手机号同样走格式/长度校验；None 视为未修改。
                value = _normalize_and_validate_phone(value)
                if value is None:
                    continue
                setattr(s, f, value)
            else:
                setattr(s, f, value)
    if "role" in body:
        if body["role"] not in ROLE_PERMISSIONS:
            raise HTTPException(status_code=400, detail="无效角色")
        # 安全（垂直提权修复）：禁止把员工（含自己）提升为 owner —— owner 只能是商户本人
        if body["role"] == "owner":
            raise HTTPException(status_code=400, detail="不允许将员工角色修改为 owner")
        # 安全（审计 R1）：市场管理员角色仅租户/平台管理员可授予，普通操作者不能
        # 把已有员工（或自己）提升为 market_admin。
        if body["role"] == "market_admin" and _perm.role not in ("tenant_admin", "platform_admin"):
            raise BizHTTPException(
                status_code=403,
                biz_code=ErrorCode.PERMISSION_DENIED,
                detail="仅租户/平台管理员可授予市场管理员角色",
            )
        s.role = body["role"]
    if "is_active" in body:
        s.is_active = bool(body["is_active"])
    try:
        await db.commit()
    except IntegrityError:
        # QA-12/MC-01：手机号改成同商户已有号码时的唯一约束兜底
        await db.rollback()
        raise BizHTTPException(
            status_code=409,
            biz_code=ErrorCode.STATE_CONFLICT,
            detail="该手机号已存在员工",
        ) from None
    return {"code": 0, "data": {"staff_id": str(s.id), "name": s.name, "role": s.role}}


@router.delete("/{staff_id}", response_model=AnyResponse)
async def deactivate_staff(
    staff_id: uuid.UUID,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
    _perm=Depends(require_permission("manage_staff")),
):
    s = await db.get(StaffMember, staff_id)
    if not s or s.merchant_id != merchant.id:
        raise HTTPException(status_code=404, detail="员工不存在")
    s.is_active = False
    await db.commit()
    return {"code": 0, "message": f"已停用 {s.name}"}


@router.get("/permissions/check", response_model=AnyResponse)
async def check_permission(
    action: str,
    request: Request,
    merchant: Merchant = Depends(get_current_merchant),
    db: AsyncSession = Depends(get_db),
):
    """Return whether the current user has a given permission.

    QA2-10：按当前 token 实际角色判定（token role claim / 员工 staff_id，
    经 _resolve_operator_role 与 require_permission 完全同源），不再硬编码
    查 owner 权限表 —— 此前 cashier 查 change_price/view_profit 误报
    allowed=true，误导前端按钮控制（路由层实际早已 403 拦截）。
    响应附加 role 字段便于前端定位身份，既有 allowed 字段语义不变。
    """
    role, _staff_id = await _resolve_operator_role(db, merchant, request)
    perms = ROLE_PERMISSIONS.get(role, set())
    # 与 require_permission 口径一致：租户/平台管理员可管理员工
    if role in ("tenant_admin", "platform_admin") and action == "manage_staff":
        perms = {action}
    return {"code": 0, "data": {"action": action, "allowed": action in perms, "role": role}}
