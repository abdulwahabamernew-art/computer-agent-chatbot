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
    "image_url",
    "is_active",
)
OPTIONAL_FIELDS = set(TEMPLATE_COLUMNS) - set(REQUIRED_FIELDS)
FIELD_LIMITS = {
    "sku": 50,
    "name": 200,
    "brand": 100,
    "category": 80,
    "subcategory": 80,
    "image_url": 500,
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
    "image_url": {"image_url", "image", "photo_url", "رابط الصورة", "صورة المنتج", "صورة"},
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
    if "sku" not in mapped:
        raise InventoryImportError(
            "العمود المطلوب sku غير موجود. استخدم الأمر /template للحصول على ملف نموذجي."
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

            # Support partial updates for existing SKUs: any field present and
            # non-empty is validated and added; missing fields are enforced for
            # brand-new SKUs during preview/import.
            for field in ("name", "brand", "category", "subcategory", "description"):
                value = _text(_cell(raw_row, columns.get(field)), field, row_number, required=False)
                if value is not None:
                    row[field] = value

            img_val = _text(_cell(raw_row, columns.get("image_url")), "image_url", row_number, required=False)
            if img_val is not None:
                if not img_val.startswith(("https://", "http://")):
                    raise ValueError("image_url يجب أن يبدأ بـ https:// أو http://")
                row["image_url"] = img_val

            raw_price = _cell(raw_row, columns.get("price_usd"))
            if raw_price is not None and str(raw_price).strip() != "":
                row["price_usd"] = float(Decimal(str(raw_price).strip()))
                if not math.isfinite(row["price_usd"]) or row["price_usd"] < 0:
                    raise ValueError("price_usd يجب أن يكون رقمًا غير سالب")

            raw_stock = _cell(raw_row, columns.get("stock_qty"))
            if raw_stock is not None and str(raw_stock).strip() != "":
                row["stock_qty"] = _nonnegative_int(raw_stock, "stock_qty", row_number)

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

            if len(row) == 1:
                raise ValueError("الصف يحتوي على SKU فقط دون أي بيانات لتحديثها")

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


_DIFF_LABELS = {
    "name": "الاسم",
    "brand": "الماركة",
    "category": "القسم",
    "subcategory": "الفئة الفرعية",
    "price_usd": "السعر",
    "stock_qty": "الكمية",
    "warranty_months": "الضمان",
    "is_active": "الحالة",
    "image_url": "رابط الصورة",
}


def _fmt_diff_val(field: str, value: Any) -> str:
    if field == "price_usd":
        return f"${float(value):g}"
    if field == "is_active":
        return "نشط" if value else "معطّل"
    return str(value)[:35]


def preview_inventory_details(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate new-product required fields and compute real field-level diffs."""
    from sqlalchemy import select

    from app.db.database import SessionLocal
    from app.db.models import Product

    skus = [row["sku"] for row in rows]
    with SessionLocal() as db:
        existing = {
            p.sku: p
            for p in db.scalars(select(Product).where(Product.sku.in_(skus))).all()
        }

    added = 0
    updated = 0
    unchanged = 0
    diffs: list[str] = []
    warnings: list[str] = []
    new_samples: list[str] = []
    missing_errors: list[str] = []

    for row in rows:
        sku = row["sku"]
        product = existing.get(sku)
        if product is None:
            missing = [f for f in REQUIRED_FIELDS if f not in row]
            if missing:
                missing_errors.append(f"{sku} (منتج جديد ينقصه: {', '.join(missing)})")
                if len(missing_errors) >= 15:
                    break
                continue
            added += 1
            if row["price_usd"] == 0:
                warnings.append(f"🔴 {sku}: منتج جديد بسعر $0")
            if len(new_samples) < 5:
                new_samples.append(f"+ {sku} — {row['name'][:38]} | ${row['price_usd']:g} | كمية: {row['stock_qty']}")
        else:
            changed_parts: list[str] = []
            for field, new_val in row.items():
                if field == "sku":
                    continue
                old_val = getattr(product, field)
                if field == "price_usd":
                    if abs(float(old_val) - float(new_val)) > 1e-6:
                        changed_parts.append(f"السعر {_fmt_diff_val(field, old_val)} ← {_fmt_diff_val(field, new_val)}")
                        if float(new_val) == 0:
                            warnings.append(f"🔴 {sku}: السعر سيصبح $0 (كان ${float(old_val):g})")
                        elif float(old_val) > 0:
                            pct = abs(float(new_val) - float(old_val)) / float(old_val) * 100
                            if pct >= 40:
                                warnings.append(
                                    f"⚠️ {sku}: تغير السعر بنسبة {pct:.0f}% (${float(old_val):g} ← ${float(new_val):g})"
                                )
                elif old_val != new_val:
                    label = _DIFF_LABELS.get(field, field)
                    if field in ("description", "specs_json", "image_url"):
                        changed_parts.append(f"تحديث {label}")
                    else:
                        changed_parts.append(f"{label} {_fmt_diff_val(field, old_val)} ← {_fmt_diff_val(field, new_val)}")
            if changed_parts:
                updated += 1
                if len(diffs) < 8:
                    diffs.append(f"• {sku}: " + " | ".join(changed_parts))
            else:
                unchanged += 1

    if missing_errors:
        raise InventoryImportError(
            "تعذر قبول الملف — منتجات جديدة ينقصها أعمدة مطلوبة:\n"
            + "\n".join(missing_errors)
            + "\n(المنتجات الموجودة مسبقًا فقط تدعم التحديث الجزئي.)"
        )

    return {
        "added": added,
        "updated": updated,
        "unchanged": unchanged,
        "diffs": diffs,
        "warnings": warnings[:5],
        "total_warnings": len(warnings),
        "new_samples": new_samples,
    }


def preview_inventory_import(rows: list[dict[str, Any]]) -> tuple[int, int]:
    details = preview_inventory_details(rows)
    return details["added"], details["updated"]


def import_products_with_batch(rows: list[dict[str, Any]], filename: str = "") -> dict[str, Any]:
    """Apply a validated batch in one transaction and record an Undo snapshot."""
    from sqlalchemy import select

    from app.db.database import SessionLocal
    from app.db.models import ImportBatch, Product

    added = updated = 0
    created_skus: list[str] = []
    previous: dict[str, dict[str, Any]] = {}
    skus = [row["sku"] for row in rows]
    try:
        with SessionLocal() as db:
            with db.begin():
                products = {
                    product.sku: product
                    for product in db.scalars(select(Product).where(Product.sku.in_(skus))).all()
                }
                for row in rows:
                    sku = row["sku"]
                    product = products.get(sku)
                    if product is None:
                        missing = [f for f in REQUIRED_FIELDS if f not in row]
                        if missing:
                            raise InventoryImportError(f"منتج جديد {sku} ينقصه: {', '.join(missing)}")
                        product = Product(**row)
                        db.add(product)
                        products[sku] = product
                        created_skus.append(sku)
                        added += 1
                    else:
                        prev_fields: dict[str, Any] = {}
                        changed = False
                        for field, value in row.items():
                            if field == "sku":
                                continue
                            old_val = getattr(product, field)
                            if old_val != value:
                                prev_fields[field] = old_val
                                setattr(product, field, value)
                                changed = True
                        if changed:
                            previous[sku] = prev_fields
                            updated += 1
                batch = ImportBatch(
                    filename=(filename or "")[:200],
                    added_count=added,
                    updated_count=updated,
                    snapshot_json={"created_skus": created_skus, "previous": previous},
                    reverted=False,
                )
                db.add(batch)
                db.flush()
                batch_id = batch.id
        return {"added": added, "updated": updated, "batch_id": batch_id}
    except Exception:
        logger.exception("Inventory import transaction failed; no batch changes were committed.")
        raise


def import_products(rows: list[dict[str, Any]]) -> tuple[int, int]:
    """Apply a previously validated batch in one database transaction."""
    res = import_products_with_batch(rows)
    return res["added"], res["updated"]


def undo_import_batch(batch_id: int | None = None) -> dict[str, Any]:
    """Revert an ImportBatch snapshot atomically (restores old values, deletes/hides new SKUs)."""
    from sqlalchemy import select

    from app.db.database import SessionLocal
    from app.db.models import ImportBatch, OrderItem, Product

    with SessionLocal() as db:
        with db.begin():
            if batch_id is not None:
                batch = db.get(ImportBatch, batch_id)
            else:
                batch = db.scalars(
                    select(ImportBatch)
                    .where(ImportBatch.reverted.is_(False))
                    .order_by(ImportBatch.id.desc())
                    .limit(1)
                ).first()
            if batch is None:
                return {"ok": False, "error": "لا توجد دفعة استيراد متاحة للتراجع عنها."}
            if batch.reverted:
                return {"ok": False, "error": f"تم التراجع عن الدفعة #{batch.id} مسبقاً."}

            snap = batch.snapshot_json or {}
            created_skus: list[str] = snap.get("created_skus") or []
            previous: dict[str, dict[str, Any]] = snap.get("previous") or {}

            restored = 0
            for sku, fields in previous.items():
                product = db.scalars(select(Product).where(Product.sku == sku)).first()
                if product is None:
                    continue
                for field, old_val in fields.items():
                    setattr(product, field, old_val)
                restored += 1

            removed = 0
            deactivated = 0
            for sku in created_skus:
                product = db.scalars(select(Product).where(Product.sku == sku)).first()
                if product is None:
                    continue
                has_order = db.scalars(
                    select(OrderItem.id).where(OrderItem.sku == product.sku).limit(1)
                ).first()
                if has_order is not None:
                    product.is_active = False
                    deactivated += 1
                else:
                    db.delete(product)
                    removed += 1

            batch.reverted = True
            return {
                "ok": True,
                "batch_id": batch.id,
                "filename": batch.filename,
                "restored": restored,
                "removed": removed,
                "deactivated": deactivated,
            }
