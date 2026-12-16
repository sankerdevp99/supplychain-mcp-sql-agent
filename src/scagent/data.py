"""Seeded generator for a realistic supply-chain database (SQLite).

    python -m scagent.data            # writes data/supplychain.db

The data is synthetic but shaped like a real ERP extract: money stored as integer paise, status codes,
NULLs for in-transit deliveries, Diwali-season demand, chronically late suppliers, and a little dirty data
(inconsistent carrier spellings), because handling those is what makes text-to-SQL hard in practice.
"""
from __future__ import annotations

import argparse
import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path

DEFAULT_DB = Path("data") / "supplychain.db"

SCHEMA = """
CREATE TABLE suppliers (
  supplier_id TEXT PRIMARY KEY,            -- e.g. 'SUP-001'
  name TEXT NOT NULL,
  country TEXT NOT NULL,
  quoted_lead_time_days INTEGER NOT NULL,  -- lead time promised in the supply contract
  rating REAL                              -- buyer rating 1.0-5.0; NULL if not yet rated
);
CREATE TABLE warehouses (
  warehouse_id TEXT PRIMARY KEY,           -- e.g. 'WH-CHN'
  city TEXT NOT NULL,
  region TEXT NOT NULL,                    -- 'North', 'South', 'East', 'West'
  capacity_units INTEGER NOT NULL
);
CREATE TABLE products (
  sku TEXT PRIMARY KEY,                    -- e.g. 'SKU-0001'
  name TEXT NOT NULL,
  category TEXT NOT NULL,
  unit_cost_paise INTEGER NOT NULL,        -- standard purchase cost in paise (100 paise = 1 INR)
  list_price_paise INTEGER NOT NULL,       -- standard selling price in paise
  primary_supplier_id TEXT REFERENCES suppliers(supplier_id),
  is_active INTEGER NOT NULL DEFAULT 1     -- 1 = active, 0 = discontinued
);
CREATE TABLE inventory (
  warehouse_id TEXT NOT NULL REFERENCES warehouses(warehouse_id),
  sku TEXT NOT NULL REFERENCES products(sku),
  on_hand INTEGER NOT NULL,                -- physical units in the warehouse
  reserved INTEGER NOT NULL,               -- units allocated to open sales orders
  reorder_point INTEGER NOT NULL,
  last_counted TEXT,                       -- ISO date of the last cycle count
  PRIMARY KEY (warehouse_id, sku)
);
CREATE TABLE purchase_orders (
  po_id INTEGER PRIMARY KEY,
  supplier_id TEXT NOT NULL REFERENCES suppliers(supplier_id),
  warehouse_id TEXT NOT NULL REFERENCES warehouses(warehouse_id),
  order_date TEXT NOT NULL,                -- ISO date
  promised_date TEXT NOT NULL,             -- delivery date promised by the supplier
  status TEXT NOT NULL                     -- 'OP' open, 'PR' partially received, 'RC' received, 'CX' cancelled
);
CREATE TABLE po_lines (
  po_id INTEGER NOT NULL REFERENCES purchase_orders(po_id),
  line_no INTEGER NOT NULL,
  sku TEXT NOT NULL REFERENCES products(sku),
  qty_ordered INTEGER NOT NULL,
  qty_received INTEGER NOT NULL DEFAULT 0,
  unit_cost_paise INTEGER NOT NULL,        -- negotiated cost on this line, in paise
  PRIMARY KEY (po_id, line_no)
);
CREATE TABLE shipments (
  shipment_id INTEGER PRIMARY KEY,
  po_id INTEGER NOT NULL REFERENCES purchase_orders(po_id),
  carrier TEXT NOT NULL,
  shipped_date TEXT,                       -- ISO date
  delivered_date TEXT,                     -- ISO date; NULL while in transit or if lost
  status TEXT NOT NULL                     -- 'IN_TRANSIT', 'DELIVERED', 'LOST'
);
CREATE TABLE customers (
  customer_id TEXT PRIMARY KEY,            -- e.g. 'C-0001'
  name TEXT NOT NULL,
  city TEXT NOT NULL,
  segment TEXT NOT NULL                    -- 'RETAIL', 'B2B', 'ECOM'
);
CREATE TABLE sales_orders (
  order_id INTEGER PRIMARY KEY,
  customer_id TEXT NOT NULL REFERENCES customers(customer_id),
  warehouse_id TEXT NOT NULL REFERENCES warehouses(warehouse_id),
  order_date TEXT NOT NULL,                -- ISO date
  status TEXT NOT NULL                     -- 'PENDING', 'SHIPPED', 'CANCELLED', 'RETURNED'
);
CREATE TABLE sales_order_lines (
  order_id INTEGER NOT NULL REFERENCES sales_orders(order_id),
  line_no INTEGER NOT NULL,
  sku TEXT NOT NULL REFERENCES products(sku),
  qty INTEGER NOT NULL,
  unit_price_paise INTEGER NOT NULL,       -- price before discount, in paise
  discount_pct REAL NOT NULL DEFAULT 0,    -- percentage, 0-30
  PRIMARY KEY (order_id, line_no)
);
"""

SUPPLIERS = [  # name, country, quoted lead time, rating, lateness bias in days (hidden "truth")
    ("Shakti Components", "India", 5, 4.6, 0), ("Coromandel Packaging", "India", 4, 4.1, 1),
    ("Deccan Tools", "India", 6, 3.9, 2), ("Ganga Safety Works", "India", 7, None, 0),
    ("Shenzhen Brightway", "China", 21, 3.4, 6), ("Ningbo Precision", "China", 25, 3.8, 3),
    ("Saigon Polymer", "Vietnam", 18, 4.0, 1), ("Hanoi Electro", "Vietnam", 20, 3.2, 8),
    ("Rhein Industrietechnik", "Germany", 30, 4.8, -1), ("Bavaria Safety GmbH", "Germany", 28, None, 0),
    ("Great Lakes Supply", "USA", 26, 4.3, 2), ("Pacific Spares Inc", "USA", 24, 3.6, 5),
]
WAREHOUSES = [("WH-CHN", "Chennai", "South", 60000), ("WH-BLR", "Bengaluru", "South", 45000),
              ("WH-MUM", "Mumbai", "West", 70000), ("WH-DEL", "Delhi", "North", 65000),
              ("WH-KOL", "Kolkata", "East", 35000)]
CATEGORIES = {  # category: (cost range in INR, preferred supplier indexes)
    "Electronics": ((400, 18000), [0, 4, 7, 10]), "Packaging": ((20, 600), [1, 6]),
    "Spare Parts": ((150, 9000), [2, 5, 8, 11]), "Safety Gear": ((90, 4000), [3, 9]),
    "Tools": ((250, 12000), [2, 5, 8]), "Consumables": ((15, 900), [1, 6, 11]),
}
NOUNS = {
    "Electronics": ["Barcode Scanner", "RFID Reader", "Label Printer", "Handheld Terminal", "Sensor Module",
                    "PLC Board", "Power Adapter", "Wireless AP"],
    "Packaging": ["Carton 5-ply", "Stretch Film", "Bubble Wrap Roll", "Packing Tape", "Pallet Wrap", "Void Fill"],
    "Spare Parts": ["Conveyor Belt", "Roller Bearing", "Drive Motor", "Gearbox", "Forklift Tyre", "Hydraulic Seal"],
    "Safety Gear": ["Safety Helmet", "Hi-Vis Vest", "Safety Shoes", "Cut Gloves", "Ear Defender", "Harness"],
    "Tools": ["Torque Wrench", "Pallet Jack", "Drill Driver", "Tool Trolley", "Strapping Tool"],
    "Consumables": ["Cable Ties", "Cleaning Wipes", "Marker Pens", "Lubricant Can", "Battery AA Pack"],
}
CARRIERS = {"BlueDart": ["BlueDart", "BLUEDART", "Bluedart "], "Delhivery": ["Delhivery", "DELHIVERY", "delhivery"],
            "DTDC": ["DTDC", "dtdc", "DTDC "], "Gati": ["Gati", "GATI"], "Maersk": ["Maersk", "MAERSK"]}
FIRST = ["Sri", "Vel", "Anand", "Kaveri", "Lakshmi", "Metro", "Prime", "Apex", "Sun", "Royal", "City", "Om",
         "Star", "Global", "Green", "Bharat", "Indus", "Nova", "Zenith", "Aero"]
LAST = ["Traders", "Retail", "Mart", "Logistics", "Stores", "Enterprises", "Distributors", "Online",
        "Industries", "Hypermart"]
CITIES = ["Chennai", "Bengaluru", "Mumbai", "Delhi", "Kolkata", "Hyderabad", "Pune", "Coimbatore", "Kochi",
          "Ahmedabad", "Jaipur", "Lucknow"]
START, END = date(2025, 1, 1), date(2025, 12, 31)


def _d(x: date) -> str:
    return x.isoformat()


def generate(path: Path | str = DEFAULT_DB, seed: int = 7) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    rng = random.Random(seed)
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)

    # suppliers / warehouses
    sup_ids = []
    for i, (name, country, lt, rating, _) in enumerate(SUPPLIERS, 1):
        sid = f"SUP-{i:03d}"
        sup_ids.append(sid)
        con.execute("INSERT INTO suppliers VALUES (?,?,?,?,?)", (sid, name, country, lt, rating))
    con.executemany("INSERT INTO warehouses VALUES (?,?,?,?)", WAREHOUSES)

    # products
    products = []  # (sku, category, cost_paise, price_paise, supplier_index)
    n = 0
    for cat, ((lo, hi), sups) in CATEGORIES.items():
        for noun in NOUNS[cat]:
            for variant in ("Std", "Pro", "XL")[: rng.choice([2, 3])]:
                n += 1
                sku = f"SKU-{n:04d}"
                cost = int(rng.uniform(lo, hi) * 100)
                price = int(cost * rng.uniform(1.25, 1.8))
                si = rng.choice(sups)
                active = 0 if rng.random() < 0.08 else 1
                products.append((sku, cat, cost, price, si))
                con.execute("INSERT INTO products VALUES (?,?,?,?,?,?,?)",
                            (sku, f"{noun} {variant}", cat, cost, price, sup_ids[si], active))

    # inventory snapshot (as of 2025-12-31)
    for wh, *_ in WAREHOUSES:
        for sku, cat, cost, *_ in products:
            if rng.random() < 0.82:
                rop = rng.randint(20, 150)
                on_hand = max(0, int(rng.gauss(rop * 1.6, rop)))
                reserved = min(on_hand, rng.randint(0, max(1, rop // 2))) if rng.random() < 0.7 else 0
                counted = END - timedelta(days=rng.randint(0, 200))
                con.execute("INSERT INTO inventory VALUES (?,?,?,?,?,?)",
                            (wh, sku, on_hand, reserved, rop, _d(counted)))

    # purchase orders, lines, shipments
    by_sup: dict[int, list] = {}
    for p in products:
        by_sup.setdefault(p[4], []).append(p)
    ship_id = 0
    for po_id in range(1, 721):
        si = rng.randrange(len(SUPPLIERS))
        _, _, lt, _, bias = SUPPLIERS[si]
        od = START + timedelta(days=rng.randint(0, 350))
        promised = od + timedelta(days=lt + rng.randint(-1, 2))
        recent = od > date(2025, 12, 5)
        r = rng.random()
        if recent:
            status = "OP" if r < 0.85 else "CX"
        else:
            status = "RC" if r < 0.78 else "PR" if r < 0.88 else "CX" if r < 0.95 else "OP"
        wh = rng.choice(WAREHOUSES)[0]
        con.execute("INSERT INTO purchase_orders VALUES (?,?,?,?,?,?)",
                    (po_id, sup_ids[si], wh, _d(od), _d(promised), status))
        pool = by_sup.get(si) or products
        for line_no, p in enumerate(rng.sample(pool, k=min(len(pool), rng.randint(1, 4))), 1):
            q = rng.choice([10, 20, 25, 50, 100, 150, 200, 300, 500])
            rec = q if status == "RC" else int(q * rng.uniform(0.3, 0.9)) if status == "PR" else 0
            con.execute("INSERT INTO po_lines VALUES (?,?,?,?,?,?)",
                        (po_id, line_no, p[0], q, rec, int(p[2] * rng.uniform(0.93, 1.05))))
        if status == "CX":
            continue
        ship_id += 1
        shipped = od + timedelta(days=rng.randint(1, 3))
        transit = max(1, int(lt * rng.uniform(0.75, 1.15)) + bias + rng.randint(-1, 3))
        delivered = od + timedelta(days=transit)
        if status == "OP" or delivered > END:
            st, dd = "IN_TRANSIT", None
        else:
            st, dd = "DELIVERED", _d(delivered)
            if rng.random() < 0.015:
                st, dd = "LOST", None
        carrier = rng.choice(CARRIERS["Maersk"] if SUPPLIERS[si][1] != "India" and rng.random() < 0.6
                             else CARRIERS[rng.choice(["BlueDart", "Delhivery", "DTDC", "Gati"])])
        con.execute("INSERT INTO shipments VALUES (?,?,?,?,?,?)",
                    (ship_id, po_id, carrier, _d(shipped), dd, st))

    # customers
    cust = []
    for i in range(1, 161):
        cid = f"C-{i:04d}"
        seg = rng.choices(["RETAIL", "B2B", "ECOM"], weights=[5, 3, 2])[0]
        cust.append((cid, seg))
        con.execute("INSERT INTO customers VALUES (?,?,?,?)",
                    (cid, f"{rng.choice(FIRST)} {rng.choice(LAST)} {i}", rng.choice(CITIES), seg))

    # sales orders (Diwali season Oct-Nov is busier)
    days = [(START + timedelta(days=k)) for k in range((END - START).days + 1)]
    weights = [2.2 if d.month in (10, 11) else 1.0 for d in days]
    active_products = [p for p in products]
    for oid in range(1, 4201):
        od = rng.choices(days, weights=weights)[0]
        cid, seg = rng.choice(cust)
        r = rng.random()
        if od > date(2025, 12, 24):
            status = "PENDING" if r < 0.8 else "CANCELLED"
        else:
            status = "SHIPPED" if r < 0.86 else "CANCELLED" if r < 0.93 else "RETURNED" if r < 0.98 else "PENDING"
        con.execute("INSERT INTO sales_orders VALUES (?,?,?,?,?)",
                    (oid, cid, rng.choice(WAREHOUSES)[0], _d(od), status))
        for line_no, p in enumerate(rng.sample(active_products, k=rng.randint(1, 5)), 1):
            q = rng.randint(1, 40) * (3 if seg == "B2B" else 1)
            disc = rng.choice([0, 0, 0, 5, 10, 15, 20]) if seg != "ECOM" else rng.choice([0, 5, 10])
            con.execute("INSERT INTO sales_order_lines VALUES (?,?,?,?,?,?)",
                        (oid, line_no, p[0], q, p[3], float(disc)))
    con.commit()
    con.close()
    return path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(DEFAULT_DB))
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    p = generate(a.out, a.seed)
    con = sqlite3.connect(p)
    for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
        print(f"{t:20s} {con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]:>6} rows")
    print(f"wrote {p}")


if __name__ == "__main__":
    main()
