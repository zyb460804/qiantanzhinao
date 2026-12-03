"""CSV 导出工具 — 通用数据导出（含公式注入防护）。"""

from __future__ import annotations

import csv
import io
import re
from decimal import Decimal
from typing import Any


# 公式注入危险前缀（Excel/WPS 会解释这些开头的单元格为公式）
_DANGEROUS_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


def _sanitize_cell(value: Any) -> str:
    """对单元格值进行公式注入防护。

    以 =, +, -, @, \\t, \\r, \\n 开头（或前导空白后跟公式符号）的单元格
    在 Excel/WPS 中可能被解释为公式。纯数值类型（含负数）豁免，其余
    在前导加单引号阻止公式解释，防止 CSV 注入攻击。
    """
    if value is None:
        return ""
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return str(value)
    s = str(value)
    if s and (s[0] in _DANGEROUS_PREFIXES or s.lstrip()[:1] in ("=", "+", "-", "@")):
        return "'" + s
    return s


def _sanitize_filename(filename: str) -> str:
    """清理导出文件名，防止响应头注入与路径穿越。"""
    cleaned = re.sub(r'[\r\n"\\/]+', "_", str(filename or "")).strip()
    if cleaned.lower().endswith(".csv"):
        cleaned = cleaned[:-4]
    return cleaned or "export"


def export_csv(rows: list[dict[str, Any]], filename: str = "export") -> str:
    """将字典列表导出为 CSV 字符串。

    Args:
        rows: 数据行列表，每行为 dict
        filename: 文件名（不含扩展名），用于提示

    Returns:
        CSV 格式字符串，UTF-8 BOM 确保 Excel 正确识别中文
    """
    if not rows:
        return ""

    output = io.StringIO()
    # UTF-8 BOM for Excel compatibility
    output.write("\ufeff")

    fieldnames = list(rows[0].keys())
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()

    # 逐行写入并对每个单元格做公式注入防护
    for row in rows:
        sanitized = {k: _sanitize_cell(v) for k, v in row.items()}
        writer.writerow(sanitized)

    return output.getvalue()


def export_csv_response(
    rows: list[dict[str, Any]],
    filename: str = "export",
) -> Any:
    """生成 FastAPI 可返回的 CSV StreamingResponse。

    用法:
        from fastapi.responses import StreamingResponse
        return export_csv_response(rows, "tenants")
    """
    from fastapi.responses import StreamingResponse

    safe_filename = _sanitize_filename(filename)
    csv_content = export_csv(rows, safe_filename)
    return StreamingResponse(
        iter([csv_content]),
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_filename}.csv"',
        },
    )
