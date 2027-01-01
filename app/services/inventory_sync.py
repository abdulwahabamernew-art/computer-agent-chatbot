"""Validated, transactional product imports from administrator-provided files."""

import csv
import io
import json
import logging
import math
import zipfile
from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath
from typing import Any

from openpyxl import load_workbook

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 2000
REQUIRED_FIELDS = ("sku", "name", "brand", "category", "price_usd", "stock_qty")
TEMPLATE_COLUMNS = (
    "sku",
    "name",
    "brand",
    "category",
    "price_usd",
    "stock_qty",
    "subcategory",
    "warranty_months",
    "description",
    "specs_json",
    "is_active",
)
OPTIONAL_FIELDS = set(TEMPLATE_COLUMNS) - set(REQUIRED_FIELDS)
FIELD_LIMITS = {
    "sku": 50,
    "name": 200,
    "brand": 100,
    "category": 80,
    "subcategory": 80,
}

_HEADER_ALIASES = {
    "sku": {"sku", "product_code", "item_code", "كود المنتج", "رمز المنتج", "رقم الصنف", "كود الصنف"},
    "name": {"name", "product_name", "item", "اسم المنتج", "اسم الصنف", "اسم", "الصنف"},
    "brand": {"brand", "الماركة", "العلامة التجارية"},
    "category": {"category", "الفئة", "القسم", "التصنيف"},
    "price_usd": {"price_usd", "usd_price", "السعر بالدولار", "السعر usd"},
    "stock_qty": {"stock_qty", "quantity", "qty", "stock", "الكمية", "المخزون", "الرصيد"},
    "subcategory": {"subcategory", "الفئة الفرعية", "التصنيف الفرعي"},
    "warranty_months": {"warranty_months", "warranty", "الضمان بالأشهر", "مدة الضمان"},
    "description": {"description", "الوصف", "التفاصيل"},
    "specs_json": {"specs_json", "specifications_json", "المواصفات json"},
    "is_active": {"is_active", "active", "نشط", "فعال"},
}


class InventoryImportError(ValueError):
    """An actionable validation error in an inventory file."""


def _header_key(value: Any) -> str:
    text = str(value or "").strip().casefold()
    return " ".join(text.split())


def _canonical_headers(raw_headers: list[Any]) -> dict[str, int]:
    aliases = {alias: field for field, names in _HEADER_ALIASES.items() for alias in names}
    aliases.update({field: field for field in TEMPLATE_COLUMNS})
    mapped: dict[str, int] = {}
    for index, header in enumerate(raw_headers):
        key = _header_key(header)
        if not key:
            continue
        field = aliases.get(key)
        if field:
            if field in mapped:
                raise InventoryImportError(f"يوجد أكثر من عمود يمثّل الحقل {field}.")
            mapped[field] = index
    missing = [field for field in REQUIRED_FIELDS if field not in mapped]
    if missing:
        raise InventoryImportError(
            "الأعمدة المطلوبة غير موجودة: " + ", ".join(missing)
            + ". استخدم الأمر /template للحصول على ملف نموذجي."
        )
    return mapped


def _read_rows(filename: str, content: bytes) -> list[list[Any]]:
    suffix = PurePosixPath(filename or "").suffix.lower()
    if suffix == ".xlsx":
        if not zipfile.is_zipfile(io.BytesIO(content)):
            raise InventoryImportError("الملف لا يبدو ملف Excel صالحًا بصيغة .xlsx.")
        try:
            workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            worksheet = workbook.active
            rows: list[list[Any]] = []
            for row in worksheet.iter_rows(values_only=True):
                rows.append(list(row))
                if len(rows) > MAX_ROWS + 1:
                    raise InventoryImportError(f"الحد الأقصى هو {MAX_ROWS} صف بيانات.")
            workbook.close()
            return rows
        except InventoryImportError:
            raise
        except Exception as exc:
            raise InventoryImportError("تعذرت قراءة ملف Excel؛ احفظه بصيغة .xlsx ثم أعد المحاولة.") from exc

    if suffix == ".csv":
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = content.decode("cp1256")
            except UnicodeDecodeError as exc:
                raise InventoryImportError("ترميز ملف CSV غير مدعوم؛ احفظه بترميز UTF-8.") from exc
        sample = text[:4096]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        rows = list(csv.reader(io.StringIO(text), dialect))
        if len(rows) > MAX_ROWS + 1:
            raise InventoryImportError(f"الحد الأقصى هو {MAX_ROWS} صف بيانات.")
        return rows

    raise InventoryImportError("أرسل ملفًا بصيغة .xlsx أو .csv فقط.")


def _cell(row: list[Any], column: int | None) -> Any:
    if column is None or column >= len(row):
        return None
    return row[column]


def _text(value: Any, field: str, row_number: int, required: bool = False) -> str | None:
    if value is None or str(value).strip() == "":
        if required:
            raise ValueError(f"العمود {field} مطلوب")
        return None
    result = str(value).strip()
    limit = FIELD_LIMITS.get(field)
    if limit and len(result) > limit:
        raise ValueError(f"{field} يتجاوز الحد الأقصى {limit} حرفًا")
    return result


def _nonnegative_int(value: Any, field: str, row_number: int) -> int:
    try:
        number = Decimal(str(value).strip())
        if not number.is_finite() or number != number.to_integral_value() or number < 0:
            raise ValueError
        return int(number)
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"{field} يجب أن يكون عددًا صحيحًا غير سالب") from None


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().casefold()
    if text in {"1", "true", "yes", "y", "active", "نعم", "نشيط", "فعال"}:
        return True
    if text in {"0", "false", "no", "n", "inactive", "لا", "غير فعال", "غير نشط"}:
        return False
    raise ValueError("is_active يجب أن يكون true/false أو نعم/لا")


def parse_inventory_file(filename: str, content: bytes) -> list[dict[str, Any]]:
    if not content:
        raise InventoryImportError("الملف فارغ.")
    if len(content) > MAX_FILE_BYTES:
        raise InventoryImportError("حجم الملف أكبر من الحد المسموح (5 MB).")

    raw_rows = _read_rows(filename, content)
    if not raw_rows:
        raise InventoryImportError("الملف لا يحتوي على صف عناوين.")
    columns = _canonical_headers(raw_rows[0])
    parsed: list[dict[str, Any]] = []
    seen_skus: set[str] = set()
    errors: list[str] = []

    for row_number, raw_row in enumerate(raw_rows[1:], start=2):
        if not any(value is not None and str(value).strip() for value in raw_row):
            continue
        row: dict[str, Any] = {}
        try:
            row["sku"] = _text(_cell(raw_row, columns.get("sku")), "sku", row_number, True)
            row["name"] = _text(_cell(raw_row, columns.get("name")), "name", row_number, True)
            row["brand"] = _text(_cell(raw_row, columns.get("brand")), "brand", row_number, True)
            row["category"] = _text(_cell(raw_row, columns.get("category")), "category", row_number, True)
            row["price_usd"] = float(Decimal(str(_cell(raw_row, columns.get("price_usd"))).strip()))
            if not math.isfinite(row["price_usd"]) or row["price_usd"] < 0:
                raise ValueError("price_usd يجب أن يكون رقمًا غير سالب")
            row["stock_qty"] = _nonnegative_int(_cell(raw_row, columns.get("stock_qty")), "stock_qty", row_number)

            for field in ("subcategory", "description"):
                value = _text(_cell(raw_row, columns.get(field)), field, row_number)
                if value is not None:
                    row[field] = value
            warranty = _cell(raw_row, columns.get("warranty_months"))
            if warranty is not None and str(warranty).strip() != "":
                row["warranty_months"] = _nonnegative_int(warranty, "warranty_months", row_number)
            specs = _cell(raw_row, columns.get("specs_json"))
            if specs is not None and str(specs).strip():
                row["specs_json"] = json.loads(str(specs)) if isinstance(specs, str) else specs
                if not isinstance(row["specs_json"], dict):
                    raise ValueError("specs_json يجب أن يكون كائن JSON")
            active = _cell(raw_row, columns.get("is_active"))
            if active is not None and str(active).strip():
                row["is_active"] = _parse_bool(active)

            sku = row["sku"]
            if sku in seen_skus:
                raise ValueError(f"SKU مكرر داخل الملف: {sku}")
            seen_skus.add(sku)
            parsed.append(row)
        except (ValueError, InvalidOperation, TypeError, json.JSONDecodeError) as exc:
            errors.append(f"صف {row_number}: {exc}")
            if len(errors) >= 20:
                break

    if errors:
        suffix = "\n(تم إيقاف عرض الأخطاء بعد 20 صفًا.)" if len(errors) >= 20 else ""
        raise InventoryImportError("تعذر قبول الملف:\n" + "\n".join(errors) + suffix)
    if not parsed:
        raise InventoryImportError("لم يتم العثور على صفوف منتجات صالحة.")
    return parsed


def preview_inventory_import(rows: list[dict[str, Any]]) -> tuple[int, int]:
    from sqlalchemy import select

    from app.db.database import SessionLocal
    from app.db.models import Product

    skus = [row["sku"] for row in rows]
    with SessionLocal() as db:
        existing = set(db.scalars(select(Product.sku).where(Product.sku.in_(skus))).all())
    updates = sum(1 for sku in skus if sku in existing)
    return len(rows) - updates, updates


def import_products(rows: list[dict[str, Any]]) -> tuple[int, int]:
    """Apply a previously validated batch in one database transaction."""
    from sqlalchemy import select

    from app.db.database import SessionLocal
    from app.db.models import Product

    added = updated = 0
    skus = [row["sku"] for row in rows]
    try:
        with SessionLocal() as db:
            with db.begin():
                products = {
                    product.sku: product
                    for product in db.scalars(select(Product).where(Product.sku.in_(skus))).all()
                }
                for row in rows:
                    product = products.get(row["sku"])
                    if product is None:
                        product = Product(**row)
                        db.add(product)
                        products[row["sku"]] = product
                        added += 1
                    else:
                        for field, value in row.items():
                            setattr(product, field, value)
                        updated += 1
        return added, updated
    except Exception:
        logger.exception("Inventory import transaction failed; no batch changes were committed.")
        raise
