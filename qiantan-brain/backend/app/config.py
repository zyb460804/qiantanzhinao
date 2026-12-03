"""Application configuration via environment variables."""

import os
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


# 仓库内置默认 JWT 密钥（源码公开 = 零鉴权）。任何环境沿用它都是致命误配：
# dev/test+DEBUG 的豁免也不覆盖此项（审计 M-6 fail-closed）。
_DEFAULT_JWT_SECRET = "dev-secret-please-override-with-env-in-prod"


def _safe_int(name: str, default: int) -> int:
    """读取环境变量并转为 int，失败时报出具体变量名与原值，避免堆栈指向类定义。

    裸 int(os.getenv(...)) 若 env 配了非数字值（如 "7d"）会抛 ValueError，
    堆栈指向 Settings 类体而非环境变量名，排查困难。
    """
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (ValueError, TypeError):
        raise ValueError(
            f"环境变量 {name}={raw!r} 无法转为 int，请填写合法整数（如 '30'）"
        ) from None


def _safe_float(name: str, default: float) -> float:
    """读取环境变量并转为 float，失败时报出具体变量名与原值。"""
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except (ValueError, TypeError):
        raise ValueError(
            f"环境变量 {name}={raw!r} 无法转为 float，请填写合法浮点数（如 '0.5'）"
        ) from None


class Settings(BaseSettings):
    app_name: str = "千摊智脑 API"
    app_version: str = "0.1.0"
    app_env: str = os.getenv("APP_ENV", "development")
    # BUG-001：SaaS 门禁（租户状态 + 订阅状态）总开关。生产默认开启；
    # development/test 默认关闭——本地库与测试 fixture 均不建订阅记录，
    # 若默认开启会让全站业务端点 402。可用环境变量 SAAS_GATE_ENABLED
    # =true/false 在任意环境显式覆盖做联调与回归验证。
    saas_gate_enabled: bool = os.getenv("APP_ENV", "development") == "production"
    # BUG-001 收尾：套餐功能门禁的「端点 → 功能」映射，格式
    #   PLAN_FEATURE_ENDPOINT_MAP="/api/v1/insights=ai_advisor,/api/v1/advice=ai_advisor"
    # 默认空 = 门禁链已接线但不拦截任何端点，避免未经产品口径擅自把端点打成 403。
    plan_feature_endpoint_map: str = os.getenv("PLAN_FEATURE_ENDPOINT_MAP", "")
    # MOD-101：追溯二维码的备案 H5 基础域名（微信「普通链接二维码」规则）。
    # 未配置时 QR 图片端点拒绝生成占位域名二维码（印出去消费者会落到无效页）。
    trace_qr_base_url: str = os.getenv("TRACE_QR_BASE_URL", "")
    # 顾客点单二维码的「普通链接二维码」规则前缀（映射到小程序
    # pkg-customer/pages/menu/menu 顾客页）。未配置时点单码 QR 端点拒绝生成，
    # 与 trace_qr_base_url 同款 fail-closed 口径。
    customer_qr_base_url: str = os.getenv("CUSTOMER_QR_BASE_URL", "")
    # 修复（审计 P1-4）：debug 默认 False，避免裸 uvicorn/systemd/k8s 部署时
    # validate_security 被 fail-open 短路。本地开发通过 .env 显式打开 DEBUG=true。
    debug: bool = False

    # PostgreSQL (production/Docker) or SQLite (dev fallback)
    database_url: str = os.getenv(
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{os.path.dirname(os.path.dirname(os.path.abspath(__file__)))}/qiantan_dev.db",
    )
    # 启动时是否自动跑 Alembic 迁移（生产/部署=true；纯测试或特殊场景可关）。
    # 为 False 时回退到 Base.metadata.create_all（仅 dev/test 便利，生产勿用）。
    run_migrations_on_startup: bool = (
        os.getenv("RUN_MIGRATIONS_ON_STARTUP", "true").lower() == "true"
    )

    # iFlytek ASR (full credentials needed for real recognition)
    asr_api_key: str = ""
    asr_api_url: str = "https://iat-api.xfyun.cn/v2/iat"
    asr_app_id: str = ""
    asr_api_secret: str = ""

    # Weather (QWeather)
    weather_api_key: str = ""
    weather_api_url: str = "https://devapi.qweather.com/v7/weather"
    weather_city_id: str = "101020100"  # 上海 location ID

    # File storage
    upload_dir: str = "./uploads"
    audio_dir: str = "./uploads/audio"

    # ------------------------------------------------------------------
    # 微信登录（P0-1 鉴权）
    # ------------------------------------------------------------------
    wechat_appid: str = os.getenv("WECHAT_APPID", "")
    wechat_secret: str = os.getenv("WECHAT_SECRET", "")

    # 微信支付 API v3 交易账单下载。私钥只保存文件路径，不进入数据库或日志。
    wechat_pay_mch_id: str = os.getenv("WECHAT_PAY_MCH_ID", "")
    wechat_pay_serial_no: str = os.getenv("WECHAT_PAY_SERIAL_NO", "")
    wechat_pay_private_key_path: str = os.getenv("WECHAT_PAY_PRIVATE_KEY_PATH", "")
    wechat_pay_api_base: str = os.getenv("WECHAT_PAY_API_BASE", "https://api.mch.weixin.qq.com")

    # ------------------------------------------------------------------
    # 微信小程序订阅消息（经营日报主动触达，PRD R2）
    # ------------------------------------------------------------------
    # 三项任一为空即视为未配置：不下发任何网络请求，评估链路返回模拟成功
    # （dev/测试零外呼），notification_logs 照常落流水。
    wechat_mini_appid: str = os.getenv("WECHAT_MINI_APPID", "")
    wechat_mini_secret: str = os.getenv("WECHAT_MINI_SECRET", "")
    push_template_id: str = os.getenv("PUSH_TEMPLATE_ID", "")

    # 支付宝开放平台账单下载。
    alipay_app_id: str = os.getenv("ALIPAY_APP_ID", "")
    alipay_private_key_path: str = os.getenv("ALIPAY_PRIVATE_KEY_PATH", "")
    alipay_gateway: str = os.getenv("ALIPAY_GATEWAY", "https://openapi.alipay.com/gateway.do")

    # ------------------------------------------------------------------
    # JWT（P0-1 鉴权）：身份只来自 token，绝不来自请求体
    # ------------------------------------------------------------------
    # 默认 dev 密钥（仅源码占位，任何环境都不允许实际使用 —— 见 validate_security）；
    # 生产务必通过环境变量 JWT_SECRET 注入 ≥32 字节的强密钥。
    jwt_secret: str = os.getenv("JWT_SECRET", _DEFAULT_JWT_SECRET)
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = _safe_int("JWT_EXPIRE_MINUTES", 10080)  # 默认 7 天

    # 管理后台使用独立短会话，并通过 HttpOnly Cookie 交付给浏览器。
    admin_jwt_expire_minutes: int = _safe_int("ADMIN_JWT_EXPIRE_MINUTES", 30)
    admin_cookie_name: str = os.getenv("ADMIN_COOKIE_NAME", "admin_session")

    # 演示账号密码登录（POST /auth/password-login，仅 dev/test + debug 生效，
    # 生产 403 fail-closed）。DEMO_MERCHANT_ID 指向固定演示商户——确定性映射，
    # 小程序清缓存/重登后仍回到同一摊位数据（治理「一刷新数据就没了」）。
    demo_login_username: str = os.getenv("DEMO_LOGIN_USERNAME", "admin")
    demo_login_password: str = os.getenv("DEMO_LOGIN_PASSWORD", "admin123")
    demo_merchant_id: str = os.getenv("DEMO_MERCHANT_ID", "8a70b78b-8bc1-496b-8cd3-7dbada9173e4")

    # 鉴权回退开关（仅 dev/测试用）。
    # 为 True 时 get_current_merchant 允许从 query/header 取 merchant_id（过渡兼容）。
    # 生产环境必须为 False —— 身份只能来自 token，否则多租户隔离形同虚设。
    auth_allow_fallback: bool = False

    # CORS：逗号分隔的白名单；"*" 仅允许本地 dev，生产必须收紧
    cors_origins: str = os.getenv("CORS_ORIGINS", "*")

    # ------------------------------------------------------------------
    # 视觉识别模型（ONNX 推理）
    # ------------------------------------------------------------------
    vision_model_path: str = os.getenv("VISION_MODEL_PATH", "")
    vision_model_device: str = os.getenv("VISION_MODEL_DEVICE", "cpu")
    vision_confidence_threshold: float = _safe_float("VISION_CONFIDENCE_THRESHOLD", 0.5)
    vision_strict_mode: bool = os.getenv("VISION_STRICT_MODE", "false").lower() == "true"

    # ------------------------------------------------------------------
    # 大模型兜底解析（语音/文字记账）：仅在规则引擎拿不准时调用
    # ------------------------------------------------------------------
    # 默认关闭 —— 未配密钥时行为与纯规则解析完全一致，不产生任何外部调用。
    llm_enabled: bool = os.getenv("LLM_ENABLED", "false").lower() == "true"
    # OpenAI 兼容接口（DeepSeek / 通义 / GLM 均可）。密钥只留在服务端，
    # 绝不下发小程序 —— 客户端持有密钥等于给任何人刷账单的口子。
    llm_base_url: str = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1")
    llm_api_key: str = os.getenv("LLM_API_KEY", "")
    llm_model: str = os.getenv("LLM_MODEL", "deepseek-chat")
    llm_timeout_seconds: float = _safe_float("LLM_TIMEOUT_SECONDS", 4.0)
    # 兜底触发门槛：规则解析存在缺失字段或最高置信度低于此值才调模型
    llm_fallback_confidence: float = _safe_float("LLM_FALLBACK_CONFIDENCE", 0.8)
    # 模型结果置信度上限 —— 刻意低于小程序的「直接确认」门槛（0.8），
    # 保证模型解析出来的账一定要摊主点一次确认才入账。
    llm_max_confidence: float = _safe_float("LLM_MAX_CONFIDENCE", 0.75)
    llm_max_events: int = _safe_int("LLM_MAX_EVENTS", 8)
    # 成本型 DoS 防护（审计 P2-2）：每商户每分钟的模型调用滑动窗口上限，
    # 0 = 关闭频控。超限后直接保留规则解析结果，静默跳过不报错。
    llm_rate_limit_per_minute: int = _safe_int("LLM_RATE_LIMIT_PER_MINUTE", 10)
    # 连续失败达到该阈值后熔断打开：窗口期内该商户的所有模型调用直接跳过，
    # 避免上游持续故障时仍按超时逐次烧钱。成功一次即清零连续失败计数。
    llm_breaker_fail_threshold: int = _safe_int("LLM_BREAKER_FAIL_THRESHOLD", 5)
    # 熔断打开时长（秒），到期自动关闭恢复尝试。
    llm_breaker_open_seconds: int = _safe_int("LLM_BREAKER_OPEN_SECONDS", 60)

    # ------------------------------------------------------------------
    # Sentry error tracking
    # ------------------------------------------------------------------
    sentry_dsn: str = os.getenv("SENTRY_DSN", "")
    sentry_environment: str = os.getenv("SENTRY_ENVIRONMENT", "")
    sentry_traces_sample_rate: float = _safe_float("SENTRY_TRACES_SAMPLE_RATE", 0.1)

    # ------------------------------------------------------------------
    # Audit log archiving
    # ------------------------------------------------------------------
    audit_archive_days: int = _safe_int("AUDIT_ARCHIVE_DAYS", 90)
    audit_archive_enabled: bool = os.getenv("AUDIT_ARCHIVE_ENABLED", "true").lower() == "true"
    audit_archive_dir: str = os.getenv("AUDIT_ARCHIVE_DIR", "./archives/audit")
    audit_archive_batch_size: int = _safe_int("AUDIT_ARCHIVE_BATCH_SIZE", 1000)
    audit_archive_max_rows: int = _safe_int("AUDIT_ARCHIVE_MAX_ROWS", 100000)

    # .env 锚定到 backend 根（app/ 的上一级），不再随启动目录（CWD）漂移：
    # 此前相对路径 ".env" 使从仓库根目录运行的 pytest/uvicorn 静默丢失本地
    # 配置（debug=False → dev 门控 403 等问题仅在某些目录可复现）。
    # 真实环境变量优先级仍高于 .env，部署侧不受影响。
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parent.parent / ".env",
        env_file_encoding="utf-8",
        # 死键清理兼容：本地/部署侧 .env 可能还残留已从 Settings 删除的键
        # （如 DB_BACKEND），容忍而非启动即崩 —— 否则每次删键都要求全体
        # 环境同步清理 .env。
        extra="ignore",
    )

    # ------------------------------------------------------------------
    # 生产环境安全自检（fail-closed）：启动即拦截致命误配，避免"零鉴权"上线
    # ------------------------------------------------------------------
    def validate_security(self) -> None:
        """非 debug（生产）环境下，发现致命安全误配直接拒绝启动。

        覆盖三类会直接击穿 G1 多租户鉴权的配置：
          1. JWT_SECRET 沿用默认/弱密钥 —— 源码公开即等于零鉴权，可被任意伪造 token。
          2. auth_allow_fallback=True —— 允许从 query/header 取 merchant_id，越权黑洞重现。
          3. CORS_ORIGINS='*' —— 即便已自动关闭 credentials，仍应明确前端白名单。
        dev/test 环境（app_env in development/test 且 debug=True）跳过其余检查以保本地便利，
        但默认 JWT_SECRET 不在豁免之列（审计 M-6）：dev+debug 组合最容易被带上真实
        微信凭证/公网暴露，源码公开的密钥等于把 token 签发权交给所有人。
        """
        # 修复（审计 P1-4）：原实现 `if self.debug: return` + debug 默认 True = 永远跳过。
        # 现按 app_env 判定，且仅当显式 dev/test 环境且 debug=True 时才跳过。
        if self.app_env in ("development", "test") and self.debug:
            # 修复（审计 M-6）：dev+debug 豁免不覆盖默认密钥 —— 一律拒绝启动。
            if self.jwt_secret == _DEFAULT_JWT_SECRET:
                raise RuntimeError(
                    "JWT_SECRET 仍为仓库内置默认值，development/test+DEBUG 下同样禁止启动。"
                    "请在 .env 或环境变量中设置 JWT_SECRET（≥32 字节强密钥），"
                    '例如执行 python -c "import secrets; print(secrets.token_hex(32))" '
                    "并把输出写入 JWT_SECRET"
                )
            return

        # 致命组合：debug=True 且生产环境 —— 直接拒绝启动
        if self.debug and self.app_env in ("production", "staging"):
            raise RuntimeError(f"APP_ENV={self.app_env} 下禁止 DEBUG=true，请设置 DEBUG=false")

        import logging

        # 1) JWT 密钥：默认密钥（源码公开）或长度 <32 字节都视为不安全
        if self.jwt_secret == _DEFAULT_JWT_SECRET:
            raise RuntimeError(
                "生产环境禁止使用默认 JWT_SECRET，请通过环境变量 JWT_SECRET 注入 ≥32 字节强密钥"
            )
        if len(self.jwt_secret.encode()) < 32:
            raise RuntimeError("JWT_SECRET 长度不足 32 字节，存在被暴力破解风险，请更换为强密钥")

        # 2) 鉴权回退：生产必须关闭，否则多租户隔离形同虚设
        if self.auth_allow_fallback:
            raise RuntimeError(
                "生产环境 auth_allow_fallback 必须为 False，否则商户身份可被客户端伪造"
            )

        # 3) CORS 通配符：仅告警（不直接拒绝，因已自动关闭 credentials），提示配置白名单
        # 修复（审计 MEDIUM）：CORS_ORIGINS 含 "*" 且与其他域名混用时强制拒绝
        _origins = [o.strip() for o in self.cors_origins.split(",") if o.strip()]
        if "*" in _origins and len(_origins) > 1:
            raise RuntimeError(
                "CORS_ORIGINS 不允许 '*' 与其他域名混用（会导致 credentials+通配符同时生效），"
                "请改为纯白名单"
            )
        if _origins == ["*"]:
            logging.getLogger("uvicorn.error").critical(
                "生产环境 CORS_ORIGINS 为 '*'，建议配置具体前端域名白名单（如 "
                "https://mp.weixin.qq.com,https://your-domain.com）"
            )


settings = Settings()
