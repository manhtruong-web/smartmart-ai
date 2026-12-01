"""Quick verification script for all SmartMart AI advisory fixes."""
import sys, os
sys.path.insert(0, 'backend')
os.environ['SMARTMART_TEST'] = '1'
os.environ['FAISS_DISABLE'] = '1'

from app.assistant import (
    _normalized, _has_specific_product_identity,
    _extract_product_from_attribute_query, detect_intent,
    _is_broad_product_request, _select_recent_products,
)

passes = 0
fails = 0

def check(label, actual, expected):
    global passes, fails
    if actual == expected:
        print(f"  [PASS] {label}: {actual!r}")
        passes += 1
    else:
        print(f"  [FAIL] {label}: got {actual!r}, want {expected!r}")
        fails += 1

print("=== FIX 1: Product Recognition (Chinsu + volume pattern) ===")
check("Chinsu 500ml is specific", _has_specific_product_identity(_normalized("Thanh phan cua Nuoc mam Chinsu 500ml?")), True)
check("'chinsu' in markers", "chinsu" in __import__('app.assistant', fromlist=['SPECIFIC_PRODUCT_MARKERS']).SPECIFIC_PRODUCT_MARKERS, True)
check("'nam ngu' in markers", "nam ngu" in __import__('app.assistant', fromlist=['SPECIFIC_PRODUCT_MARKERS']).SPECIFIC_PRODUCT_MARKERS, True)
check("Volume pattern specific", _has_specific_product_identity(_normalized("thanh phan san pham sua vinamilk 1 lit")), True)
check("Demo-only NOT specific", _has_specific_product_identity(_normalized("sua nay co duong khong")), False)
check("General 'la gi' NOT specific", _has_specific_product_identity(_normalized("Python la gi")), False)
check("General 'thu do' NOT specific", _has_specific_product_identity(_normalized("Thu do Viet Nam la gi")), False)

print()
print("=== FIX 2: Intent for 'thanh phan cua X' pattern ===")
intent1 = detect_intent("Thanh phan cua Nuoc mam Chinsu 500ml?")
check("Chinsu query kind", intent1.kind, "product_information")
check("Chinsu query has keyword", bool(intent1.keyword), True)
check("Chinsu keyword content", "chinsu" in (intent1.keyword or ""), True)

intent2 = detect_intent("Nuoc mam Chinsu 500ml")
check("Bare Chinsu kind", intent2.kind, "search")

check("'Sua nay co duong?' kind", detect_intent("Sua nay co duong khong?").kind, "product_information")
check("'Sua nay' keyword is None", detect_intent("Sua nay co duong khong?").keyword, None)

print()
print("=== FIX 3: Keyword Extraction from Attribute Query ===")
check("'thanh phan cua X'", _extract_product_from_attribute_query("Thanh phan cua Nuoc mam Chinsu 500ml?"), "nuoc mam chinsu 500ml")
check("Demo 'sua nay co X' rejected", _extract_product_from_attribute_query("Sua nay co duong khong?"), None)

print()
print("=== FIX 4: Category Browse (nuoc mam, dau an) ===")
intent_nm = detect_intent("cac loai nuoc mam trong sieu thi")
check("Nuoc mam category", intent_nm.category, "condiment")

intent_da = detect_intent("tim tat ca san pham dau an")
check("Dau an category", intent_da.category, "condiment")

intent_milk = detect_intent("Tim sua Vinamilk")
check("Sua Vinamilk category", intent_milk.category, "milk")

print()
print("=== FIX 5: Ordinal Follow-up ===")
prods = [{'TenSP': 'SP1'}, {'TenSP': 'SP2'}, {'TenSP': 'SP3'}, {'TenSP': 'SP4'}]
check("thu nhat -> SP1", _select_recent_products("loai thu nhat", prods), [prods[0]])
check("thu ba -> SP3", _select_recent_products("san pham thu ba", prods), [prods[2]])
check("so 2 -> SP2", _select_recent_products("cai so 2", prods), [prods[1]])
check("loai 4 -> SP4", _select_recent_products("loai 4", prods), [prods[3]])

print()
print(f"=== RESULTS: {passes} PASS, {fails} FAIL ===")
sys.exit(0 if fails == 0 else 1)
