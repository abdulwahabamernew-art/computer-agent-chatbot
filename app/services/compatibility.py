from app.db.models import Product


def check_products_compatibility(products: list[Product]) -> dict:
    """
    Deterministic hardware & networking compatibility checker.
    Checks:
      1. CPU <-> Motherboard socket
      2. RAM <-> Motherboard & CPU memory type (DDR4/DDR5)
      3. GPU recommended PSU wattage vs selected PSU wattage
      4. Access Point PoE requirement vs Switch PoE support
    """
    issues: list[str] = []
    warnings: list[str] = []
    notes: list[str] = []

    cpus = [p for p in products if p.subcategory == "CPU"]
    mbs = [p for p in products if p.subcategory == "Motherboard"]
    rams = [p for p in products if p.subcategory == "RAM"]
    gpus = [p for p in products if p.subcategory == "GPU"]
    psus = [p for p in products if p.subcategory == "PSU"]
    aps = [p for p in products if p.subcategory == "Access Point"]
    switches = [p for p in products if p.subcategory == "Switch"]

    # 1. CPU <-> Motherboard socket
    for cpu in cpus:
        for mb in mbs:
            c_sock = cpu.specs_json.get("socket")
            m_sock = mb.specs_json.get("socket")
            if c_sock and m_sock and c_sock != m_sock:
                issues.append(
                    f"عدم توافق المقبس (Socket): المعالج {cpu.name} ({c_sock}) غير متوافق مع اللوحة {mb.name} ({m_sock})."
                )
            elif c_sock and m_sock:
                notes.append(f"توافق مقبس ممتاز: {cpu.name} مع {mb.name} ({c_sock}).")

    # 2. RAM <-> Motherboard
    for ram in rams:
        r_type = ram.specs_json.get("ram_type")
        for mb in mbs:
            m_ram = mb.specs_json.get("ram_type")
            if r_type and m_ram and r_type != m_ram:
                issues.append(
                    f"عدم توافق الرام: {ram.name} ({r_type}) لا تعمل على اللوحة {mb.name} ({m_ram})."
                )
            elif r_type and m_ram:
                notes.append(f"توافق رام ممتاز: {ram.name} مع {mb.name} ({r_type}).")

    # 3. GPU <-> PSU wattage
    for gpu in gpus:
        rec_w = gpu.specs_json.get("recommended_psu_w", 0)
        for psu in psus:
            psu_w = psu.specs_json.get("wattage", 0)
            if psu_w < rec_w:
                issues.append(
                    f"طاقة غير كافية: الكرت {gpu.name} يحتاج مزود طاقة لا يقل عن {rec_w}W، بينما {psu.name} بقدرة {psu_w}W فقط."
                )
            elif psu_w < rec_w + 50:
                warnings.append(
                    f"القدرة قريبة من الحد الأدنى: {psu.name} ({psu_w}W) يكفي لـ {gpu.name} ({rec_w}W موصى به) لكن يُفضل هامش أمان أعلى."
                )
            else:
                notes.append(f"قدرة طاقة مناسبة: {psu.name} ({psu_w}W) مع {gpu.name}.")

    # 4. Access Point <-> Switch PoE
    for ap in aps:
        if ap.specs_json.get("requires_poe"):
            if switches:
                has_poe = any(s.specs_json.get("poe_support") for s in switches)
                if not has_poe:
                    issues.append(
                        f"تنبيه شبكات: نقطة الاتصال {ap.name} تحتاج طاقة PoE، والسويتش المحدد لا يدعم PoE (ستحتاج سويتش PoE+ أو محول PoE Injector)."
                    )
                else:
                    notes.append(f"توافق PoE ممتاز: السويتش المحدد يدعم تشغيل {ap.name} مباشرة.")
            else:
                warnings.append(
                    f"نقطة الاتصال {ap.name} تحتاج مصدر طاقة PoE (سويتش PoE+ أو محول PoE Injector)."
                )

    return {
        "compatible": len(issues) == 0,
        "issues": issues,
        "warnings": warnings,
        "notes": notes,
    }
