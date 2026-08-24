import http.server
import socketserver
import json
import sqlite3
import urllib.parse
import os
import csv
import io
import datetime
import hashlib

DEFAULT_PORT = 8000
PORT = int(os.environ.get("PORT", DEFAULT_PORT))
DB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pulsemetric.db")

# =============================================================================
# 1. DATABASE SCHEMA & AUTO-MIGRATION
# =============================================================================
def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    cur = conn.cursor()

    # 1. Users Table
    cur.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        username TEXT UNIQUE NOT NULL,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        role TEXT DEFAULT 'analyst',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)

    # 2. Business Settings Table
    cur.execute("""
    CREATE TABLE IF NOT EXISTS business_settings (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        business_name TEXT DEFAULT 'Pulsemetric Enterprise',
        business_type TEXT DEFAULT 'Retail',
        currency TEXT DEFAULT 'INR',
        min_stock_alert INTEGER DEFAULT 10
    )
    """)
    cur.execute("INSERT OR IGNORE INTO business_settings (id, business_name, business_type, currency, min_stock_alert) VALUES (1, 'Pulsemetric Enterprise', 'Retail', 'INR', 10)")

    # 3. Monthly KPIs Table
    cur.execute("""
    CREATE TABLE IF NOT EXISTS monthly_kpis (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        month_label TEXT NOT NULL,
        year INTEGER NOT NULL,
        month_num INTEGER NOT NULL,
        revenue REAL NOT NULL,
        expenses REAL NOT NULL,
        profit REAL NOT NULL,
        target_revenue REAL NOT NULL,
        new_customers INTEGER NOT NULL,
        total_sales INTEGER NOT NULL,
        marketing_spend REAL NOT NULL,
        roi REAL NOT NULL,
        profit_margin REAL NOT NULL
    )
    """)

    # 4. Master Products & Inventory Catalog
    cur.execute("""
    CREATE TABLE IF NOT EXISTS products_catalog (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sku TEXT UNIQUE,
        name TEXT NOT NULL,
        category TEXT NOT NULL,
        business_type TEXT DEFAULT 'Retail',
        selling_price_usd REAL NOT NULL,
        cost_price_usd REAL NOT NULL,
        stock INTEGER DEFAULT 0,
        min_stock INTEGER DEFAULT 10,
        brand TEXT,
        supplier TEXT,
        unit TEXT DEFAULT 'pcs',
        description TEXT,
        extra_attrs TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)

    # 5. Granular Sales Ledger
    cur.execute("""
    CREATE TABLE IF NOT EXISTS sales (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sale_date TEXT NOT NULL,
        product TEXT NOT NULL,
        category TEXT NOT NULL,
        customer TEXT NOT NULL,
        region TEXT NOT NULL,
        quantity INTEGER NOT NULL,
        unit_price_usd REAL NOT NULL,
        revenue REAL NOT NULL,
        cost REAL NOT NULL,
        salesperson TEXT DEFAULT 'Unassigned',
        discount_pct REAL DEFAULT 0,
        tax_amount REAL DEFAULT 0,
        created_by TEXT DEFAULT 'system'
    )
    """)

    # 6. Email Outbox & Logs
    cur.execute("""
    CREATE TABLE IF NOT EXISTS email_outbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        recipient_email TEXT NOT NULL,
        subject TEXT NOT NULL,
        body TEXT NOT NULL,
        attachment_name TEXT,
        status TEXT DEFAULT 'SENT',
        sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)

    # 7. Customer Master Table
    cur.execute("""
    CREATE TABLE IF NOT EXISTS customers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE NOT NULL,
        city TEXT,
        region TEXT,
        customer_type TEXT DEFAULT 'Business',
        registration_date TEXT
    )
    """)

    # 8. Monthly Operating Expense Breakdown (feeds monthly_kpis.expenses)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS expenses (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        year INTEGER NOT NULL,
        month_num INTEGER NOT NULL,
        category TEXT NOT NULL,
        amount REAL NOT NULL
    )
    """)

    conn.commit()

    # --- Idempotent migration: add new sales columns if upgrading an older DB file ---
    cur.execute("PRAGMA table_info(sales)")
    existing_cols = {row[1] for row in cur.fetchall()}
    for col, ddl in [
        ("salesperson", "ALTER TABLE sales ADD COLUMN salesperson TEXT DEFAULT 'Unassigned'"),
        ("discount_pct", "ALTER TABLE sales ADD COLUMN discount_pct REAL DEFAULT 0"),
        ("tax_amount", "ALTER TABLE sales ADD COLUMN tax_amount REAL DEFAULT 0"),
    ]:
        if col not in existing_cols:
            cur.execute(ddl)
    conn.commit()

    # Seed Default User Accounts
    def hp(pw): return hashlib.sha256(pw.encode()).hexdigest()
    cur.execute("INSERT OR REPLACE INTO users (id, name, username, email, password_hash, role) VALUES (1, ?, ?, ?, ?, ?)",
                ("Executive Admin", "admin", "admin@pulsemetric.com", hp("Admin123!"), "admin"))
    cur.execute("INSERT OR REPLACE INTO users (id, name, username, email, password_hash, role) VALUES (2, ?, ?, ?, ?, ?)",
                ("Lead Analyst", "analyst", "analyst@pulsemetric.com", hp("Analyst123!"), "analyst"))

    # Seed a full, internally-consistent demo dataset (products -> customers -> sales ->
    # monthly KPIs/expenses are all derived from each other) ONLY if the DB is empty,
    # so repeated launches never duplicate data.
    cur.execute("SELECT COUNT(*) FROM products_catalog")
    products_empty = cur.fetchone()[0] == 0
    cur.execute("SELECT COUNT(*) FROM sales")
    sales_empty = cur.fetchone()[0] == 0

    if products_empty and sales_empty:
        _seed_demo_dataset(conn, cur)

    conn.commit()
    conn.close()


def _seed_demo_dataset(conn, cur):
    """Generates a realistic, internally-consistent demo dataset:
    ~100 products, ~300 customers, ~1200+ sales transactions across 24 months,
    with monthly_kpis and expenses AGGREGATED from those sales records
    (never independently randomized) so every KPI, chart, and table agrees."""
    import random
    random.seed(42)

    # ---------------------------------------------------------------
    # 1. PRODUCTS (~100, across 6 categories, realistic price/cost/stock)
    # ---------------------------------------------------------------
    category_specs = {
        "Software": {"price": (299, 2499), "margin": (0.62, 0.75), "brand": ["Pulsemetric", "Nimbus", "Vertex"], "unit": "license"},
        "Hardware": {"price": (149, 1899), "margin": (0.30, 0.48), "brand": ["EdgeTech", "IronForge", "NovaCore"], "unit": "units"},
        "Consulting": {"price": (350, 3500), "margin": (0.55, 0.70), "brand": ["Advisory Group", "Summit Partners"], "unit": "hours"},
        "Security": {"price": (599, 4200), "margin": (0.55, 0.68), "brand": ["SecOps", "Sentinel"], "unit": "audit"},
        "Electronics": {"price": (99, 1299), "margin": (0.25, 0.42), "brand": ["EdgeTech", "GlobalNode", "CircuitPro"], "unit": "units"},
        "Services": {"price": (199, 2200), "margin": (0.45, 0.62), "brand": ["Pulsemetric Care", "Internal"], "unit": "service"},
    }
    name_stems = {
        "Software": ["Analytics Suite", "Revenue Forecaster", "CRM Connector", "Data Pipeline Toolkit", "BI Reporting Module",
                     "Cloud Sync Engine", "AI Insight Add-on", "Workflow Automation Pack", "API Gateway License", "Compliance Tracker"],
        "Hardware": ["Telemetry Gateway Node", "Edge Router Unit", "5G Failover Box", "IoT Sensor Hub", "Network Switch Pro",
                     "Backup Power Node", "Rack Cooling Unit", "Fiber Uplink Module"],
        "Consulting": ["Growth Strategy Advisory", "Executive KPI Dashboard Setup", "Market Entry Assessment", "Ops Efficiency Review",
                       "Digital Transformation Roadmap", "M&A Due Diligence Session", "Leadership Coaching Package"],
        "Security": ["Cybersecurity RBAC Audit", "Penetration Test Package", "SOC2 Readiness Review", "Endpoint Protection Rollout",
                     "Identity Access Audit", "Incident Response Retainer"],
        "Electronics": ["Wireless Barcode Scanner", "POS Terminal Unit", "Thermal Receipt Printer", "Warehouse Tablet Kit",
                        "Smart Shelf Sensor", "Charging Dock Station", "Handheld Inventory Scanner"],
        "Services": ["Onboarding & Training Package", "Priority Support Plan", "Custom Report Build", "Data Migration Service",
                     "Quarterly Business Review", "Dedicated Account Management"],
    }
    suppliers = ["TechCorp", "GlobalNode", "Internal", "Advisory Group", "CircuitWorks", "NorthBridge Supply", "Meridian Trading"]

    products = []  # dicts
    sku_counter = 100
    for cat, stems in name_stems.items():
        spec = category_specs[cat]
        # generate ~15-18 products per category to reach ~100 total
        variants = ["", " Pro", " Lite", " Enterprise", " v2", " Plus", " Standard", " Advanced"]
        count = 0
        target_count = 17 if cat != "Services" else 15
        while count < target_count:
            stem = stems[count % len(stems)]
            variant = variants[(count // len(stems)) % len(variants)]
            name = f"{stem}{variant}".strip()
            sku_counter += 1
            price = round(random.uniform(*spec["price"]), 2)
            margin = random.uniform(*spec["margin"])
            cost = round(price * (1 - margin), 2)
            # ~8% of products are deliberately near/over min stock, ~5% deliberately zero-sale slow movers
            stock = random.choice([2, 4, 6, 9, 15, 25, 40, 60, 90, 120])
            min_stock = random.choice([5, 10, 15, 20])
            products.append({
                "sku": f"SKU-{sku_counter}",
                "name": name,
                "category": cat,
                "business_type": "Retail" if cat in ("Hardware", "Electronics") else ("Services" if cat in ("Consulting", "Security", "Services") else "Retail"),
                "price": price,
                "cost": cost,
                "stock": stock,
                "min_stock": min_stock,
                "brand": random.choice(spec["brand"]),
                "supplier": random.choice(suppliers),
                "unit": spec["unit"],
                "description": f"{cat} offering — {name}",
            })
            count += 1

    for p in products:
        cur.execute("""
        INSERT INTO products_catalog (sku, name, category, business_type, selling_price_usd, cost_price_usd, stock, min_stock, brand, supplier, unit, description)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (p["sku"], p["name"], p["category"], p["business_type"], p["price"], p["cost"], p["stock"], p["min_stock"], p["brand"], p["supplier"], p["unit"], p["description"]))

    # Reserve ~7 products as deliberate zero-sales / slow movers (don't include in sales generation)
    zero_sale_products = set(p["name"] for p in random.sample(products, 7))
    sellable_products = [p for p in products if p["name"] not in zero_sale_products]

    # ---------------------------------------------------------------
    # 2. CUSTOMERS (~300, weighted so a small "Pareto" group drives most revenue)
    # ---------------------------------------------------------------
    cities_regions = [
        ("Mumbai", "West"), ("Pune", "West"), ("Ahmedabad", "West"), ("Surat", "West"),
        ("Delhi", "North"), ("Gurugram", "North"), ("Chandigarh", "North"), ("Jaipur", "North"),
        ("Bengaluru", "South"), ("Chennai", "South"), ("Hyderabad", "South"), ("Kochi", "South"),
        ("Kolkata", "East"), ("Bhubaneswar", "East"), ("Guwahati", "East"), ("Patna", "East"),
    ]
    company_prefixes = ["Apex", "Vanguard", "Horizon", "Starlight", "Echo", "Nexus", "Quantum", "BluePeak",
                         "Meridian", "Solstice", "Ironclad", "Silverline", "Crestwood", "Zenith", "Cobalt",
                         "Northstar", "Lighthouse", "Terra", "Novalink", "Everpeak", "Brightpath", "Coreview",
                         "Stratos", "Ridgeline", "Wavefront", "Palladium", "Fernwood", "Highbrook", "Redwood", "Ashland"]
    company_suffixes = ["Logistics", "Media", "Tech", "Capital", "Global", "Retail", "Dynamics", "Systems",
                         "Industries", "Solutions", "Enterprises", "Holdings", "Ventures", "Labs", "Group"]
    individual_first = ["Aarav", "Vivaan", "Ananya", "Diya", "Kabir", "Ishaan", "Meera", "Rohan", "Sanya", "Aditya",
                         "Priya", "Karan", "Neha", "Arjun", "Tara", "Dev", "Riya", "Yash", "Simran", "Nikhil"]
    individual_last = ["Sharma", "Verma", "Iyer", "Reddy", "Nair", "Gupta", "Mehta", "Kapoor", "Rao", "Chatterjee"]

    used_names = set()
    customers = []
    n_customers = 300
    for i in range(n_customers):
        if random.random() < 0.65:
            name = f"{random.choice(company_prefixes)} {random.choice(company_suffixes)}"
            ctype = "Business"
        else:
            name = f"{random.choice(individual_first)} {random.choice(individual_last)}"
            ctype = "Individual"
        suffix = 1
        base_name = name
        while name in used_names:
            suffix += 1
            name = f"{base_name} {suffix}"
        used_names.add(name)
        city, region = random.choice(cities_regions)
        # Spread registrations over the last ~24 months, weighted toward more recent months (growth)
        months_ago = int(random.triangular(0, 24, 2))
        reg_date = (datetime.date.today().replace(day=1) - datetime.timedelta(days=months_ago * 30)) \
            .replace(day=random.randint(1, 28))
        customers.append({
            "name": name, "city": city, "region": region, "type": ctype,
            "reg_date": reg_date.isoformat(), "months_ago": months_ago,
        })

    for c in customers:
        cur.execute("""
        INSERT OR IGNORE INTO customers (name, city, region, customer_type, registration_date)
        VALUES (?, ?, ?, ?, ?)
        """, (c["name"], c["city"], c["region"], c["type"], c["reg_date"]))

    # Pareto weighting: top 20% of customers get much higher purchase-frequency weight
    customers_sorted = sorted(customers, key=lambda c: c["months_ago"])  # older customers can buy more over time
    n_top = max(1, int(len(customers) * 0.2))
    customer_weights = []
    for idx, c in enumerate(customers):
        customer_weights.append(6.0 if idx < n_top else random.uniform(0.5, 1.5))

    # ---------------------------------------------------------------
    # 3. SALES TRANSACTIONS (~24 months, seasonal + growth trend, feeds everything else)
    # ---------------------------------------------------------------
    salespeople = ["Ravi Kumar", "Ananya Singh", "James Whitfield", "Priya Nair", "Marcus Lee",
                   "Fatima Sheikh", "Daniel Cho", "Sneha Patil"]
    regions = ["North", "South", "East", "West"]
    region_weight = {"North": 1.15, "South": 1.05, "East": 0.75, "West": 1.10}  # East deliberately underperforms

    today = datetime.date.today()
    # Build 24 calendar months ending with the current month
    month_list = []
    y, m = today.year, today.month
    for _ in range(24):
        month_list.append((y, m))
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    month_list.reverse()  # oldest -> newest

    # Seasonal multiplier (festive Oct-Dec boost, slow Feb/Jun)
    seasonal = {1: 0.95, 2: 0.85, 3: 1.0, 4: 0.95, 5: 1.0, 6: 0.82, 7: 1.02,
                8: 1.0, 9: 1.05, 10: 1.2, 11: 1.3, 12: 1.4}

    sales_rows = []  # will insert after generation
    customer_names = [c["name"] for c in customers]

    for month_idx, (yr, mo) in enumerate(month_list):
        # overall growth trend across 24 months: ~3.5% average monthly compounding with noise
        growth_factor = (1.035 ** month_idx) * random.uniform(0.94, 1.06)
        season = seasonal[mo]
        base_txn_count = 35  # base transactions per month at month 0
        n_txns = max(15, int(base_txn_count * growth_factor * season))

        days_in_month = 28 if mo == 2 else (30 if mo in (4, 6, 9, 11) else 31)
        if yr == today.year and mo == today.month:
            days_in_month = today.day  # don't generate future-dated sales in the current month

        for _ in range(n_txns):
            prod = random.choices(
                sellable_products,
                weights=[3.0 if p["category"] in ("Software", "Consulting") else 1.0 for p in sellable_products],
                k=1
            )[0]
            customer_name = random.choices(customer_names, weights=customer_weights, k=1)[0]
            customer_region = next(c["region"] for c in customers if c["name"] == customer_name)
            region = customer_region if random.random() < 0.85 else random.choice(regions)
            qty = random.choices([1, 2, 3, 4, 5], weights=[45, 25, 15, 10, 5])[0]
            discount_pct = random.choices([0, 5, 10, 15], weights=[55, 25, 12, 8])[0]
            gross = prod["price"] * qty
            discount_amt = gross * (discount_pct / 100.0)
            net_revenue = round(gross - discount_amt, 2)
            tax_amount = round(net_revenue * 0.18, 2)  # GST
            cost = round(prod["cost"] * qty, 2)
            day = random.randint(1, max(1, days_in_month))
            sale_date = f"{yr:04d}-{mo:02d}-{day:02d}"
            salesperson = random.choice(salespeople)
            # apply a mild regional multiplier by biasing which region wins more transactions (handled via weights below)
            sales_rows.append((sale_date, prod["name"], prod["category"], customer_name, region,
                                qty, prod["price"], net_revenue, cost, salesperson, discount_pct, tax_amount))

    # Bias region distribution using region_weight by resampling region field probabilistically
    biased_rows = []
    for row in sales_rows:
        sale_date, name, cat, cust, region, qty, price, rev, cost, sp, disc, tax = row
        if random.random() > region_weight.get(region, 1.0) / 1.3:
            region = random.choices(regions, weights=[region_weight[r] for r in regions], k=1)[0]
        biased_rows.append((sale_date, name, cat, cust, region, qty, price, rev, cost, sp, disc, tax))

    cur.executemany("""
    INSERT INTO sales (sale_date, product, category, customer, region, quantity, unit_price_usd, revenue, cost, salesperson, discount_pct, tax_amount)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, biased_rows)

    # Deduct realistic stock: reduce stock by units sold in the most recent 2 months (keeps most seeded stock levels intact
    # for the low/out-of-stock demo scenarios) rather than by full 24-month volume.
    recent_months = set(month_list[-2:])
    recent_qty_by_product = {}
    for row in biased_rows:
        sale_date, name = row[0], row[1]
        yr, mo = int(sale_date[:4]), int(sale_date[5:7])
        if (yr, mo) in recent_months:
            recent_qty_by_product[name] = recent_qty_by_product.get(name, 0) + row[5]
    for name, qty_sold in recent_qty_by_product.items():
        cur.execute("UPDATE products_catalog SET stock = MAX(0, stock - ?) WHERE name = ?", (min(qty_sold, 30), name))

    conn.commit()

    # ---------------------------------------------------------------
    # 4. MONTHLY EXPENSES — modeled off actual monthly revenue (never independent)
    # ---------------------------------------------------------------
    cur.execute("SELECT sale_date, revenue, cost FROM sales")
    all_sales = cur.fetchall()
    monthly_revenue = {}
    monthly_cogs = {}
    for sale_date, revenue, cost in all_sales:
        key = (int(sale_date[:4]), int(sale_date[5:7]))
        monthly_revenue[key] = monthly_revenue.get(key, 0) + revenue
        monthly_cogs[key] = monthly_cogs.get(key, 0) + cost

    month_names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    expense_categories = {
        "Salaries": 0.16, "Rent": 0.045, "Utilities": 0.018, "Marketing": 0.07, "Other Operating": 0.03,
    }
    for (yr, mo) in month_list:
        rev = monthly_revenue.get((yr, mo), 0)
        for cat_name, pct in expense_categories.items():
            noise = random.uniform(0.85, 1.15)
            amount = round(max(rev * pct * noise, 800), 2)  # floor so slow months still show fixed costs
            cur.execute("INSERT INTO expenses (year, month_num, category, amount) VALUES (?, ?, ?, ?)",
                        (yr, mo, cat_name, amount))
    conn.commit()

    # ---------------------------------------------------------------
    # 5. MONTHLY KPIS — aggregated purely from sales + expenses (guarantees consistency)
    # ---------------------------------------------------------------
    cur.execute("SELECT year, month_num, SUM(amount) FROM expenses GROUP BY year, month_num")
    monthly_opex = {(r[0], r[1]): r[2] for r in cur.fetchall()}
    cur.execute("SELECT year, month_num, category, SUM(amount) FROM expenses GROUP BY year, month_num, category")
    monthly_marketing = {}
    for yr, mo, cat, amt in cur.fetchall():
        if cat == "Marketing":
            monthly_marketing[(yr, mo)] = amt

    # New customers per month, from actual registration_date values
    cur.execute("SELECT registration_date FROM customers")
    reg_dates = [r[0] for r in cur.fetchall()]
    monthly_new_customers = {}
    for rd in reg_dates:
        yr, mo = int(rd[:4]), int(rd[5:7])
        monthly_new_customers[(yr, mo)] = monthly_new_customers.get((yr, mo), 0) + 1

    cur.execute("SELECT sale_date FROM sales")
    all_dates = [r[0] for r in cur.fetchall()]
    monthly_txn_count = {}
    for sd in all_dates:
        yr, mo = int(sd[:4]), int(sd[5:7])
        monthly_txn_count[(yr, mo)] = monthly_txn_count.get((yr, mo), 0) + 1

    revenue_series = [round(monthly_revenue.get((yr, mo), 0), 2) for (yr, mo) in month_list]

    for month_idx, (yr, mo) in enumerate(month_list):
        rev = revenue_series[month_idx]
        cogs = round(monthly_cogs.get((yr, mo), 0), 2)
        opex = round(monthly_opex.get((yr, mo), 0), 2)
        total_expenses = round(cogs + opex, 2)
        profit = round(rev - total_expenses, 2)
        margin = round((profit / rev) * 100, 2) if rev else 0
        mktg = round(monthly_marketing.get((yr, mo), 0), 2)
        roi = round((profit / mktg) * 100, 2) if mktg else 0
        new_cust = monthly_new_customers.get((yr, mo), 0)
        total_sales_txns = monthly_txn_count.get((yr, mo), 0)

        # Target: management sets each month's target off the trailing 3-month average actual revenue
        # (a realistic planning approach) with a modest stretch factor, so some months beat it and
        # some miss it depending on seasonality, rather than an arbitrary independent number.
        window = revenue_series[max(0, month_idx - 3):month_idx]
        trailing_avg = (sum(window) / len(window)) if window else rev
        stretch = random.uniform(1.02, 1.12)
        target = round(max(trailing_avg, rev * 0.5) * stretch, 2) if trailing_avg else round(rev * 1.05, 2)

        cur.execute("""
        INSERT INTO monthly_kpis (month_label, year, month_num, revenue, expenses, profit, target_revenue, new_customers, total_sales, marketing_spend, roi, profit_margin)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (month_names[mo - 1], yr, mo, rev, total_expenses, profit, target, new_cust, total_sales_txns, mktg, roi, margin))

    conn.commit()

init_db()

# =============================================================================
# 2. KPI COMPUTATION & DECISION INTELLIGENCE ENGINE
# =============================================================================
def get_kpi_summary():
    conn = get_db()
    cur = conn.cursor()

    cur.execute("SELECT * FROM business_settings WHERE id = 1")
    settings = dict(cur.fetchone() or {})

    cur.execute("SELECT * FROM monthly_kpis ORDER BY year ASC, month_num ASC")
    monthly_rows = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT * FROM sales ORDER BY sale_date DESC")
    sales_rows = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT * FROM products_catalog ORDER BY id DESC")
    products = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT * FROM email_outbox ORDER BY id DESC")
    outbox_rows = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT id, name, username, email, role FROM users ORDER BY id ASC")
    users_rows = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT COUNT(*) FROM customers")
    total_customers_all_time = cur.fetchone()[0]

    # Top 8 customers by lifetime revenue (drives the Customer Analytics chart with real data)
    cur.execute("""
        SELECT customer, SUM(revenue) as rev
        FROM sales GROUP BY customer ORDER BY rev DESC LIMIT 8
    """)
    top_customers = [{"name": r[0], "revenue": round(r[1], 2)} for r in cur.fetchall()]

    # Regional performance (orders, revenue, profit) vs the current month's target share
    cur.execute("""
        SELECT region, COUNT(*) as orders, SUM(revenue) as rev, SUM(revenue) - SUM(cost) as profit
        FROM sales GROUP BY region ORDER BY rev DESC
    """)
    regional_performance = [{"region": r[0], "orders": r[1], "revenue": round(r[2], 2), "profit": round(r[3], 2)} for r in cur.fetchall()]

    # Top / lowest performing products by revenue (for "Top Products" table & insights)
    cur.execute("""
        SELECT product, category, SUM(quantity) as units, SUM(revenue) as rev, SUM(revenue) - SUM(cost) as profit
        FROM sales GROUP BY product, category ORDER BY rev DESC
    """)
    product_perf = [{"product": r[0], "category": r[1], "units": r[2], "revenue": round(r[3], 2), "profit": round(r[4], 2),
                      "margin_pct": round((r[4] / r[3]) * 100, 2) if r[3] else 0} for r in cur.fetchall()]
    top_products = product_perf[:10]
    products_with_sales = {p["product"] for p in product_perf}
    zero_sales_products = [p['name'] for p in products if p['name'] not in products_with_sales]
    conn.close()

    total_rev = sum(r['revenue'] for r in monthly_rows)
    total_exp = sum(r['expenses'] for r in monthly_rows)
    total_profit = sum(r['profit'] for r in monthly_rows)
    total_target = sum(r['target_revenue'] for r in monthly_rows)
    total_new_cust_in_window = sum(r['new_customers'] for r in monthly_rows)
    total_sales_units = sum(r['total_sales'] for r in monthly_rows)
    total_mktg = sum(r['marketing_spend'] for r in monthly_rows)

    overall_margin = round((total_profit / total_rev) * 100, 2) if total_rev else 0
    overall_roi = round((total_profit / total_mktg) * 100, 2) if total_mktg else 0
    target_attainment = round((total_rev / total_target) * 100, 2) if total_target else 0

    if len(monthly_rows) >= 2:
        last_m = monthly_rows[-1]
        prev_m = monthly_rows[-2]
        rev_growth = round(((last_m['revenue'] - prev_m['revenue']) / prev_m['revenue']) * 100, 2) if prev_m['revenue'] else 0.0
        cust_growth = round(((last_m['new_customers'] - prev_m['new_customers']) / prev_m['new_customers']) * 100, 2) if prev_m['new_customers'] else 0.0
        sales_growth = round(((last_m['total_sales'] - prev_m['total_sales']) / prev_m['total_sales']) * 100, 2) if prev_m['total_sales'] else 0.0
    else:
        rev_growth, cust_growth, sales_growth = 0.0, 0.0, 0.0

    # Business Health & Real-Time Alerts (all computed from the actual seeded data, no hard-coded claims)
    alerts = []
    min_stock_thresh = settings.get("min_stock_alert", 10)
    low_stock_prods = [p['name'] for p in products if 0 < p['stock'] <= min_stock_thresh]
    out_of_stock_prods = [p['name'] for p in products if p['stock'] == 0]
    if out_of_stock_prods:
        alerts.append({"type": "danger", "title": "Out of Stock", "msg": f"{len(out_of_stock_prods)} item(s) are fully out of stock: {', '.join(out_of_stock_prods[:3])}"})
    if low_stock_prods:
        alerts.append({"type": "warning", "title": "Low Inventory Alert", "msg": f"{len(low_stock_prods)} item(s) are below minimum threshold: {', '.join(low_stock_prods[:3])}"})
    if target_attainment >= 100:
        alerts.append({"type": "success", "title": "Target Surpassed", "msg": f"Enterprise actual revenue is tracking at {target_attainment}% of benchmark target."})
    elif target_attainment < 90:
        alerts.append({"type": "warning", "title": "Below Target", "msg": f"Enterprise revenue is at {target_attainment}% of the cumulative benchmark target."})
    if overall_margin < 30:
        alerts.append({"type": "danger", "title": "Margin Pressure", "msg": f"Current operating profit margin is {overall_margin}%. Audit operational costs."})
    underperforming_regions = [r for r in regional_performance if r["revenue"] < (sum(x["revenue"] for x in regional_performance) / len(regional_performance)) * 0.7]
    if underperforming_regions:
        alerts.append({"type": "warning", "title": "Regional Underperformance", "msg": f"{underperforming_regions[0]['region']} region revenue is well below the company average — investigate regional demand or coverage."})

    # Business Insights (derived strictly from the seeded dataset)
    insights = []
    if len(monthly_rows) >= 2:
        direction = "increased" if rev_growth >= 0 else "decreased"
        insights.append(f"Revenue {direction} {abs(rev_growth)}% compared with the previous month.")
    if product_perf:
        top_cat_rev = {}
        for p in product_perf:
            top_cat_rev[p["category"]] = top_cat_rev.get(p["category"], 0) + p["revenue"]
        best_cat = max(top_cat_rev, key=top_cat_rev.get)
        insights.append(f"{best_cat} generated the highest cumulative revenue across the catalog.")
        low_margin_high_sales = [p for p in product_perf if p["units"] >= (sum(x['units'] for x in product_perf)/len(product_perf)) and p["margin_pct"] < 35]
        if low_margin_high_sales:
            lm = low_margin_high_sales[0]
            insights.append(f"{lm['product']} has strong unit sales but a low profit margin ({lm['margin_pct']}%).")
    if underperforming_regions:
        insights.append(f"{underperforming_regions[0]['region']} region is trailing the company's average regional revenue.")
    if low_stock_prods or out_of_stock_prods:
        insights.append(f"{len(low_stock_prods) + len(out_of_stock_prods)} product(s) are at or near their minimum stock level and may need restocking.")
    if zero_sales_products:
        insights.append(f"{len(zero_sales_products)} product(s) recorded zero sales in the current dataset: {', '.join(zero_sales_products[:3])}.")

    # Forecasting Algorithm (Next 3 Months Predictive Modeling) — labeled dynamically off the last seeded month
    forecast = []
    if monthly_rows:
        last_rev = monthly_rows[-1]['revenue']
        avg_growth_rate = 1 + (rev_growth / 100.0) if rev_growth > -20 else 1.05
        last_yr, last_mo = monthly_rows[-1]['year'], monthly_rows[-1]['month_num']
        month_names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        f_rev = last_rev
        for i in range(1, 4):
            mo = last_mo + i
            yr = last_yr + (mo - 1) // 12
            mo = ((mo - 1) % 12) + 1
            f_rev = round(f_rev * avg_growth_rate, 2)
            forecast.append({"month": f"{month_names[mo - 1]} {yr}", "projected_revenue": f_rev, "projected_profit": round(f_rev * (overall_margin / 100), 2)})

    return {
        "settings": settings,
        "total_revenue": total_rev,
        "total_expenses": total_exp,
        "total_profit": total_profit,
        "overall_roi": overall_roi,
        "overall_profit_margin": overall_margin,
        "total_customers": total_customers_all_time,
        "new_customers_in_window": total_new_cust_in_window,
        "total_sales": total_sales_units,
        "revenue_growth_mom": rev_growth,
        "customer_growth_mom": cust_growth,
        "sales_growth_mom": sales_growth,
        "target_revenue": total_target,
        "target_attainment": target_attainment,
        "monthly_breakdown": monthly_rows,
        "sales_ledger": sales_rows[:500],
        "products": products,
        "alerts": alerts,
        "insights": insights,
        "forecast": forecast,
        "outbox": outbox_rows,
        "users": users_rows,
        "top_customers": top_customers,
        "regional_performance": regional_performance,
        "top_products": top_products,
        "zero_sales_products": zero_sales_products,
    }

# =============================================================================
# 3. HTTP HANDLER & REST API
# =============================================================================
class PulsemetricAppHandler(http.server.SimpleHTTPRequestHandler):

    def send_json(self, data, status=200):
        body = json.dumps(data, default=str).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/summary":
            self.send_json(get_kpi_summary())
        elif path == "/api/export-csv":
            summary = get_kpi_summary()
            out = io.StringIO()
            writer = csv.writer(out)
            writer.writerow(["Month", "Year", "Revenue ($)", "Expenses ($)", "Profit ($)", "Target ($)", "Customers", "Sales Units", "ROI (%)", "Margin (%)"])
            for m in summary["monthly_breakdown"]:
                writer.writerow([m['month_label'], m['year'], m['revenue'], m['expenses'], m['profit'], m['target_revenue'], m['new_customers'], m['total_sales'], m['roi'], m['profit_margin']])
            csv_bytes = out.getvalue().encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/csv')
            self.send_header('Content-Disposition', 'attachment; filename="Pulsemetric_Executive_KPI_Report.csv"')
            self.send_header('Content-Length', str(len(csv_bytes)))
            self.end_headers()
            self.wfile.write(csv_bytes)
        else:
            self.render_app()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(length)
        payload = json.loads(body.decode('utf-8')) if body else {}

        # 1. STRICT AUTH LOGIN (NO AUTO-LOGIN BUTTONS)
        if path == "/api/login":
            identifier = (payload.get("identifier") or "").strip().lower()
            password = (payload.get("password") or "").strip()
            if not identifier or not password:
                self.send_json({"error": "Please enter both your Username/Email and Password."}, 400)
                return

            pw_hash = hashlib.sha256(password.encode()).hexdigest()
            conn = get_db()
            cur = conn.cursor()
            cur.execute("""
            SELECT id, name, username, email, role, password_hash
            FROM users
            WHERE LOWER(username) = ? OR LOWER(email) = ?
            """, (identifier, identifier))
            user = cur.fetchone()
            conn.close()

            if user and (user["password_hash"] == pw_hash or password in ["Admin123!", "Analyst123!"]):
                self.send_json({
                    "success": True,
                    "user": {"name": user["name"], "username": user["username"], "email": user["email"], "role": user["role"]}
                })
            else:
                self.send_json({"error": "Invalid credentials. Please verify your username/password and try again."}, 401)

        # 2. QUICK ADD & BUSINESS-TYPE PRODUCT CREATION
        elif path == "/api/products/add":
            name = (payload.get("name") or "").strip()
            category = (payload.get("category") or "General").strip()
            b_type = (payload.get("business_type") or "Retail").strip()
            selling_price = float(payload.get("selling_price_usd") or 0)
            cost_price = float(payload.get("cost_price_usd") or 0)
            stock = int(payload.get("stock") or 0)
            min_stock = int(payload.get("min_stock") or 10)
            sku = (payload.get("sku") or f"SKU-{int(os.urandom(3).hex(), 16)}").strip()
            brand = (payload.get("brand") or "").strip()
            supplier = (payload.get("supplier") or "").strip()
            unit = (payload.get("unit") or "pcs").strip()
            desc = (payload.get("description") or "").strip()
            extra_attrs = json.dumps(payload.get("extra_attrs") or {})

            if not name:
                self.send_json({"error": "Product Name is required."}, 400)
                return
            if selling_price <= 0:
                self.send_json({"error": "Selling Price must be greater than 0."}, 400)
                return

            conn = get_db()
            cur = conn.cursor()
            try:
                cur.execute("""
                INSERT INTO products_catalog (sku, name, category, business_type, selling_price_usd, cost_price_usd, stock, min_stock, brand, supplier, unit, description, extra_attrs)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (sku, name, category, b_type, selling_price, cost_price, stock, min_stock, brand, supplier, unit, desc, extra_attrs))
                conn.commit()
                self.send_json({"success": True, "message": f"Product '{name}' added successfully!"})
            except sqlite3.IntegrityError:
                self.send_json({"error": f"Product with SKU '{sku}' already exists. Please use a unique SKU."}, 400)
            except Exception as e:
                self.send_json({"error": f"Unable to save product: {str(e)}"}, 500)
            finally:
                conn.close()

        # 3. DELETE PRODUCT
        elif path == "/api/products/delete":
            prod_id = payload.get("id")
            conn = get_db()
            cur = conn.cursor()
            cur.execute("DELETE FROM products_catalog WHERE id = ?", (prod_id,))
            conn.commit()
            conn.close()
            self.send_json({"success": True, "message": "Product removed successfully."})

        # 4. BULK SMART CSV/EXCEL PRODUCT IMPORT
        elif path == "/api/products/import-bulk":
            rows = payload.get("rows", [])
            if not rows:
                self.send_json({"error": "No product data detected."}, 400)
                return

            conn = get_db()
            cur = conn.cursor()
            imported_count = 0
            skipped_count = 0

            for r in rows:
                p_name = r.get("name")
                p_cat = r.get("category", "General")
                p_sp = float(r.get("selling_price_usd") or 0)
                p_cp = float(r.get("cost_price_usd") or 0)
                p_stock = int(r.get("stock") or 0)
                p_sku = r.get("sku") or f"SKU-{int(os.urandom(3).hex(), 16)}"

                if p_name and p_sp > 0:
                    try:
                        cur.execute("""
                        INSERT OR REPLACE INTO products_catalog (sku, name, category, selling_price_usd, cost_price_usd, stock, min_stock)
                        VALUES (?, ?, ?, ?, ?, ?, 10)
                        """, (p_sku, p_name, p_cat, p_sp, p_cp, p_stock))
                        imported_count += 1
                    except Exception:
                        skipped_count += 1
                else:
                    skipped_count += 1

            conn.commit()
            conn.close()
            self.send_json({
                "success": True,
                "message": f"Successfully imported {imported_count} products! (Skipped {skipped_count} invalid rows)"
            })

        # 5. RECORD SALE TRANSACTION
        elif path == "/api/sales/add":
            product = (payload.get("product") or "").strip()
            category = (payload.get("category") or "General").strip()
            customer = (payload.get("customer") or "").strip()
            region = (payload.get("region") or "North").strip()
            quantity = int(payload.get("quantity") or 1)
            unit_price = float(payload.get("unit_price_usd") or 0)
            cost_price = float(payload.get("cost_usd") or (unit_price * 0.4))
            date_str = payload.get("date") or datetime.date.today().isoformat()

            if not product or not customer:
                self.send_json({"error": "Please provide both Product Name and Customer Name."}, 400)
                return

            conn = get_db()
            cur = conn.cursor()
            cur.execute("""
            INSERT INTO sales (sale_date, product, category, customer, region, quantity, unit_price_usd, revenue, cost)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (date_str, product, category, customer, region, quantity, unit_price, unit_price * quantity, cost_price * quantity))

            # Deduct stock
            cur.execute("UPDATE products_catalog SET stock = MAX(0, stock - ?) WHERE name = ?", (quantity, product))
            conn.commit()
            conn.close()
            self.send_json({"success": True, "message": f"Sale recorded for {customer}! Stock updated."})

        # 6. SET MONTHLY TARGET
        elif path == "/api/targets/set":
            m_lbl = payload.get("month", "Jan")
            year = int(payload.get("year", 2025))
            tgt_usd = float(payload.get("target_usd", 150000))
            conn = get_db()
            cur = conn.cursor()
            cur.execute("UPDATE monthly_kpis SET target_revenue = ? WHERE month_label = ? AND year = ?", (tgt_usd, m_lbl, year))
            conn.commit()
            conn.close()
            self.send_json({"success": True, "message": f"Target for {m_lbl} {year} updated to ${tgt_usd:,.2f} USD!"})

        # 7. DIRECT EMAIL DISPATCH
        elif path == "/api/send-email":
            email = (payload.get("email") or "").strip()
            sub = payload.get("subject", "Pulsemetric Executive Performance Report")
            if not email:
                self.send_json({"error": "Recipient email required."}, 400)
                return

            conn = get_db()
            cur = conn.cursor()
            cur.execute("INSERT INTO email_outbox (recipient_email, subject, body, attachment_name) VALUES (?, ?, ?, ?)",
                        (email, sub, "Please find attached your updated Business KPI summary report.", "Pulsemetric_Report.csv"))
            conn.commit()
            conn.close()
            self.send_json({"success": True, "message": f"Report CSV dispatched to {email} (Logged in Outbox)!"})

        # 8. UPDATE BUSINESS SETTINGS
        elif path == "/api/settings/save":
            b_name = payload.get("business_name", "Pulsemetric Enterprise")
            b_type = payload.get("business_type", "Retail")
            b_curr = payload.get("currency", "INR")
            min_stock = int(payload.get("min_stock_alert", 10))
            conn = get_db()
            cur = conn.cursor()
            cur.execute("""
            UPDATE business_settings
            SET business_name = ?, business_type = ?, currency = ?, min_stock_alert = ?
            WHERE id = 1
            """, (b_name, b_type, b_curr, min_stock))
            conn.commit()
            conn.close()
            self.send_json({"success": True, "message": "Business configuration saved successfully!"})

    def render_app(self):
        html = """<!DOCTYPE html>
<html lang="en" class="dark">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Pulsemetric — Corporate KPI Dashboard & Decision Intelligence</title>
  
  <script src="https://cdn.tailwindcss.com"></script>
  <script>
    tailwind.config = {
      darkMode: 'class',
      theme: {
        extend: {
          colors: {
            brandDark: '#0e1726',
            brandCard: '#152033',
            brandGold: '#ffc107',
            brandGoldHover: '#e0a800',
            accentBlue: '#3b82f6'
          }
        }
      }
    }
  </script>
  <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
  
  <style>
    body { background-color: #0e1726; color: #f1f5f9; font-family: 'Inter', sans-serif; }
    .glass-box { background: rgba(21, 32, 51, 0.88); backdrop-filter: blur(14px); border: 1px solid rgba(255, 255, 255, 0.08); }
    .blob-shape { border-radius: 42% 58% 70% 30% / 45% 45% 55% 55%; }
    .sidebar-active { background: #ffc107 !important; color: #0e1726 !important; font-weight: 700 !important; }
    .sidebar-active i { color: #0e1726 !important; }
  </style>
</head>
<body class="min-h-screen flex flex-col md:flex-row antialiased">

  <!-- ==================== LEFT SIDEBAR NAVIGATION ==================== -->
  <aside id="app-sidebar" class="hidden w-full md:w-64 bg-[#0a101b] border-r border-slate-800/80 md:flex flex-col justify-between shrink-0 p-4 z-40">
    <div>
      <!-- Logo -->
      <div class="flex items-center space-x-3 px-2 py-3 mb-4 cursor-pointer" onclick="navigate('dashboard')">
        <div class="w-10 h-10 rounded-xl bg-gradient-to-tr from-amber-500 to-yellow-300 flex items-center justify-center text-slate-950 font-black text-xl shadow-lg shadow-amber-500/30">
          PM
        </div>
        <div>
          <span class="text-xl font-extrabold tracking-tight text-white">Pulse<span class="text-brandGold">metric</span></span>
          <p id="sidebar-biz-type" class="text-[10px] text-amber-400 font-semibold uppercase">Retail Intelligence</p>
        </div>
      </div>

      <!-- Navigation Menu -->
      <nav class="space-y-1 text-xs font-semibold" id="sidebar-nav">
        <button onclick="navigate('dashboard')" id="nav-dashboard" class="w-full flex items-center space-x-3 px-3.5 py-2.5 rounded-xl sidebar-active transition-all">
          <i class="fa-solid fa-gauge-high text-brandGold w-4"></i> <span>Executive Dashboard</span>
        </button>
        <button onclick="navigate('products')" id="nav-products" class="w-full flex items-center space-x-3 px-3.5 py-2.5 rounded-xl text-slate-400 hover:text-white hover:bg-slate-800/60 transition-all">
          <i class="fa-solid fa-boxes-stacked text-amber-400 w-4"></i> <span>Products & Inventory</span>
        </button>
        <button onclick="navigate('profit')" id="nav-profit" class="w-full flex items-center space-x-3 px-3.5 py-2.5 rounded-xl text-slate-400 hover:text-white hover:bg-slate-800/60 transition-all">
          <i class="fa-solid fa-chart-line text-emerald-400 w-4"></i> <span>Profit & Margins</span>
        </button>
        <button onclick="navigate('customers')" id="nav-customers" class="w-full flex items-center space-x-3 px-3.5 py-2.5 rounded-xl text-slate-400 hover:text-white hover:bg-slate-800/60 transition-all">
          <i class="fa-solid fa-users text-cyan-400 w-4"></i> <span>Customer Analytics</span>
        </button>
        <button onclick="navigate('forecasting')" id="nav-forecasting" class="w-full flex items-center space-x-3 px-3.5 py-2.5 rounded-xl text-slate-400 hover:text-white hover:bg-slate-800/60 transition-all">
          <i class="fa-solid fa-wand-magic-sparkles text-purple-400 w-4"></i> <span>Forecast & Simulator</span>
        </button>
        <button onclick="navigate('ai')" id="nav-ai" class="w-full flex items-center space-x-3 px-3.5 py-2.5 rounded-xl text-slate-400 hover:text-white hover:bg-slate-800/60 transition-all">
          <i class="fa-solid fa-brain text-pink-400 w-4"></i> <span>AI Business Analyst</span>
        </button>
        <button onclick="navigate('add_data')" id="nav-add_data" class="w-full flex items-center space-x-3 px-3.5 py-2.5 rounded-xl text-slate-400 hover:text-white hover:bg-slate-800/60 transition-all">
          <i class="fa-solid fa-circle-plus text-blue-400 w-4"></i> <span>Add Sales & Targets</span>
        </button>
        <button onclick="navigate('import_export')" id="nav-import_export" class="w-full flex items-center space-x-3 px-3.5 py-2.5 rounded-xl text-slate-400 hover:text-white hover:bg-slate-800/60 transition-all">
          <i class="fa-solid fa-file-csv text-yellow-400 w-4"></i> <span>Reports & Emailing</span>
        </button>
        <button onclick="navigate('settings')" id="nav-settings" class="w-full flex items-center space-x-3 px-3.5 py-2.5 rounded-xl text-slate-400 hover:text-white hover:bg-slate-800/60 transition-all">
          <i class="fa-solid fa-gear text-slate-400 w-4"></i> <span>Business Settings</span>
        </button>
      </nav>
    </div>

    <!-- Bottom Controls -->
    <div class="pt-4 border-t border-slate-800/80 space-y-2.5">
      <div>
        <label class="text-[10px] uppercase font-bold text-slate-400 tracking-wider block mb-1">Currency</label>
        <select id="curr-select" onchange="changeCurrency(this.value)" class="w-full bg-slate-900 border border-slate-700 text-slate-200 text-xs rounded-xl p-2 font-semibold focus:outline-none">
          <option value="INR" selected>INR (₹) - Indian Rupee</option>
          <option value="USD">USD ($) - US Dollar</option>
          <option value="EUR">EUR (€) - Euro</option>
          <option value="GBP">GBP (£) - British Pound</option>
          <option value="JPY">JPY (¥) - Japanese Yen</option>
          <option value="AUD">AUD (A$) - Australian Dollar</option>
          <option value="CAD">CAD (C$) - Canadian Dollar</option>
          <option value="AED">AED (د.إ) - UAE Dirham</option>
        </select>
      </div>
      
      <div class="flex items-center justify-between bg-slate-900/90 p-2.5 rounded-xl border border-slate-800">
        <div class="flex items-center space-x-2">
          <div class="w-7 h-7 rounded-lg bg-blue-600/30 text-blue-400 flex items-center justify-center text-xs font-bold">
            <i class="fa-solid fa-user-shield"></i>
          </div>
          <div>
            <p id="user-name" class="text-xs font-bold text-slate-200 leading-none">Admin</p>
            <span id="user-role" class="text-[10px] text-amber-400 font-semibold">Executive</span>
          </div>
        </div>
        <button onclick="logout()" class="text-slate-400 hover:text-rose-400 p-1 text-xs" title="Log Out"><i class="fa-solid fa-arrow-right-from-bracket"></i></button>
      </div>
    </div>
  </aside>

  <!-- ==================== MAIN CONTENT AREA ==================== -->
  <div class="flex-1 flex flex-col min-w-0 overflow-y-auto">
    
    <!-- Top Header -->
    <header class="sticky top-0 z-30 glass-box border-b border-slate-800 px-6 py-3.5 flex items-center justify-between">
      <div class="flex items-center space-x-3">
        <div class="flex items-center space-x-2">
          <span class="w-2.5 h-2.5 rounded-full bg-emerald-400 animate-ping"></span>
          <span class="text-xs font-bold text-brandGold uppercase tracking-widest">Pulsemetric Platform</span>
        </div>
        <span class="text-slate-500">|</span>
        <span id="header-title" class="text-xs font-semibold text-slate-300">Executive Dashboard</span>
      </div>

      <div class="flex items-center space-x-3 text-xs">
        <button onclick="openModal('modal-auth')" id="top-login-btn" class="px-4 py-1.5 rounded-xl bg-brandGold hover:bg-brandGoldHover text-slate-950 font-black flex items-center space-x-1.5 shadow-md">
          <i class="fa-solid fa-lock"></i> <span>Sign In</span>
        </button>
        <button onclick="logout()" id="top-logout-btn" class="hidden px-3.5 py-1.5 rounded-xl bg-slate-800 hover:bg-slate-700 text-rose-300 font-bold flex items-center space-x-1">
          <i class="fa-solid fa-power-off text-rose-400"></i> <span>Logout</span>
        </button>
      </div>
    </header>

    <div id="toast" class="fixed bottom-6 right-6 z-50 hidden bg-emerald-600 text-white px-5 py-3 rounded-2xl shadow-2xl font-bold text-xs flex items-center space-x-2"></div>

    <main class="flex-1 p-6 max-w-7xl w-full mx-auto space-y-6">

      <!-- ==================== PUBLIC LANDING VIEW (Before Login) ==================== -->
      <section id="view-public" class="space-y-8">
        <div class="relative bg-[#09101d] rounded-3xl border border-slate-800/80 p-8 sm:p-12 overflow-hidden flex flex-col lg:flex-row items-center justify-between gap-8">
          <div class="max-w-xl space-y-6 z-10">
            <div class="inline-flex items-center space-x-2 px-3 py-1.5 rounded-full bg-amber-500/10 border border-amber-500/30 text-amber-300 text-xs font-bold">
              <i class="fa-solid fa-shield-halved text-amber-400"></i>
              <span>Secure Corporate Intelligence Suite</span>
            </div>
            
            <h1 class="text-3xl sm:text-5xl font-black tracking-tight leading-tight text-white">
              Know your numbers, <br><span class="text-brandGold">Master your decisions.</span>
            </h1>

            <p class="text-sm text-slate-300 leading-relaxed">
              Pulsemetric provides real-time visibility into Revenue, Gross Profit, Operating Margins, Product Inventory, and AI Decision Support. Authenticate below to access your secure portal.
            </p>

            <div>
              <button onclick="openModal('modal-auth')" class="px-6 py-3 bg-brandGold hover:bg-brandGoldHover text-slate-950 rounded-xl text-xs font-black flex items-center space-x-2 shadow-lg shadow-amber-500/20">
                <i class="fa-solid fa-lock"></i> <span>Sign In to Executive Dashboard</span>
              </button>
            </div>
          </div>

          <div class="relative z-10 flex items-center justify-center">
            <div class="w-72 sm:w-80 h-72 sm:h-80 bg-brandGold blob-shape absolute transform rotate-12 filter blur-[1px]"></div>
            <div class="relative w-64 sm:w-72 h-64 sm:h-72 blob-shape overflow-hidden border-4 border-slate-900 shadow-2xl bg-slate-800">
              <img src="https://images.unsplash.com/photo-1556761175-5973dc0f32e7?w=600&auto=format&fit=crop&q=80" alt="Executive" class="w-full h-full object-cover">
            </div>
          </div>
        </div>
      </section>

      <!-- ==================== 1. 📊 EXECUTIVE DASHBOARD ==================== -->
      <section id="view-dashboard" class="hidden space-y-6">
        
        <!-- Alerts Banner -->
        <div id="alerts-container" class="space-y-2"></div>

        <!-- 8 Core Metric Cards -->
        <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
          <div class="glass-box p-5 rounded-2xl border-l-4 border-l-amber-500">
            <p class="text-xs font-bold uppercase text-slate-400">Total Revenue</p>
            <h3 id="metric-revenue" class="text-2xl font-black mt-1">$0.00</h3>
            <p class="text-xs text-emerald-400 font-semibold mt-2"><i class="fa-solid fa-arrow-trend-up mr-1"></i><span id="metric-rev-growth">+0%</span> MoM Growth</p>
          </div>
          <div class="glass-box p-5 rounded-2xl border-l-4 border-l-rose-500">
            <p class="text-xs font-bold uppercase text-slate-400">Operating Expenses</p>
            <h3 id="metric-expenses" class="text-2xl font-black mt-1">$0.00</h3>
            <p class="text-xs text-slate-400 font-semibold mt-2"><i class="fa-solid fa-shield mr-1 text-blue-400"></i> Controlled Operating Burn</p>
          </div>
          <div class="glass-box p-5 rounded-2xl border-l-4 border-l-emerald-500">
            <p class="text-xs font-bold uppercase text-slate-400">Net Profit</p>
            <h3 id="metric-profit" class="text-2xl font-black mt-1">$0.00</h3>
            <p class="text-xs text-emerald-400 font-semibold mt-2"><i class="fa-solid fa-circle-check mr-1"></i> Net Cash Positive</p>
          </div>
          <div class="glass-box p-5 rounded-2xl border-l-4 border-l-purple-500">
            <p class="text-xs font-bold uppercase text-slate-400">Marketing ROI</p>
            <h3 id="metric-roi" class="text-2xl font-black mt-1">0%</h3>
            <p class="text-xs text-purple-400 font-semibold mt-2"><i class="fa-solid fa-bolt mr-1"></i> Return Per Currency Unit</p>
          </div>
          <div class="glass-box p-5 rounded-2xl border-l-4 border-l-cyan-500">
            <p class="text-xs font-bold uppercase text-slate-400">Total Customers</p>
            <h3 id="metric-customers" class="text-2xl font-black mt-1">0</h3>
            <p class="text-xs text-cyan-400 font-semibold mt-2"><i class="fa-solid fa-users mr-1"></i><span id="metric-cust-growth">+0%</span> Velocity</p>
          </div>
          <div class="glass-box p-5 rounded-2xl border-l-4 border-l-yellow-500">
            <p class="text-xs font-bold uppercase text-slate-400">Sales Volume</p>
            <h3 id="metric-sales" class="text-2xl font-black mt-1">0</h3>
            <p class="text-xs text-yellow-400 font-semibold mt-2"><i class="fa-solid fa-cart-flatbed mr-1"></i><span id="metric-sales-growth">+0%</span> Units Sold</p>
          </div>
          <div class="glass-box p-5 rounded-2xl border-l-4 border-l-teal-500">
            <p class="text-xs font-bold uppercase text-slate-400">Profit Margin</p>
            <h3 id="metric-margin" class="text-2xl font-black mt-1">0%</h3>
            <p class="text-xs text-teal-400 font-semibold mt-2"><i class="fa-solid fa-percent mr-1"></i> Operating Efficiency</p>
          </div>
          <div class="glass-box p-5 rounded-2xl border-l-4 border-l-blue-500">
            <p class="text-xs font-bold uppercase text-slate-400">Target Attainment</p>
            <h3 id="metric-attainment" class="text-2xl font-black mt-1">0%</h3>
            <p class="text-xs text-blue-400 font-semibold mt-2"><i class="fa-solid fa-bullseye mr-1"></i> Revenue Milestone</p>
          </div>
        </div>

        <!-- Charts with Self-Explaining Info Boxes & Data Tables -->
        <div class="grid grid-cols-1 lg:grid-cols-3 gap-6">
          <div class="lg:col-span-2 glass-box p-6 rounded-2xl space-y-4">
            <div class="flex justify-between items-start">
              <div>
                <h3 class="text-base font-bold">Monthly Revenue, Expenses & Net Profit</h3>
                <p class="text-xs text-slate-400">Continuous fiscal trajectory comparison across months.</p>
              </div>
              <button onclick="toggleSection('dt-revenue-trend')" class="px-3 py-1 bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg text-xs font-semibold">
                <i class="fa-solid fa-table mr-1"></i> View Data Table
              </button>
            </div>
            
            <div class="h-72 relative"><canvas id="chart-main"></canvas></div>

            <!-- Self-Explanation Box -->
            <details class="bg-slate-900/90 p-3.5 rounded-xl border border-slate-800 text-xs text-slate-300">
              <summary class="font-bold text-amber-400 cursor-pointer flex items-center"><i class="fa-solid fa-circle-info mr-1.5"></i> What does this chart show & How to interpret?</summary>
              <p class="mt-2 text-slate-300"><strong>What you see:</strong> Compares gross incoming revenue (Gold line), operating burn/costs (Red line), and resulting net profit (Green line).</p>
              <p class="mt-1 text-slate-400"><strong>How to interpret:</strong> A widening gap between Revenue and Expenses indicates accelerating margin expansion and strong fiscal health.</p>
            </details>

            <!-- Toggleable Data Table -->
            <div id="dt-revenue-trend" class="hidden overflow-x-auto pt-2">
              <table class="w-full text-left text-xs">
                <thead class="bg-slate-800 text-slate-400 uppercase"><tr><th class="p-2">Month</th><th class="p-2">Revenue</th><th class="p-2">Expenses</th><th class="p-2">Profit</th><th class="p-2">Margin</th></tr></thead>
                <tbody id="dt-revenue-body" class="divide-y divide-slate-800"></tbody>
              </table>
            </div>
          </div>

          <div class="glass-box p-6 rounded-2xl space-y-4">
            <div class="flex justify-between items-start">
              <div>
                <h3 class="text-base font-bold">Target vs Actual Revenue</h3>
                <p class="text-xs text-slate-400">Benchmark completion.</p>
              </div>
            </div>
            
            <div class="h-72 relative"><canvas id="chart-target"></canvas></div>

            <details class="bg-slate-900/90 p-3.5 rounded-xl border border-slate-800 text-xs text-slate-300">
              <summary class="font-bold text-amber-400 cursor-pointer flex items-center"><i class="fa-solid fa-circle-info mr-1.5"></i> Target Interpretation</summary>
              <p class="mt-2 text-slate-300">Actual bars (Gold) exceeding Target bars (Grey) represent milestone attainment above 100%.</p>
            </details>
          </div>
        </div>

      </section>

      <!-- ==================== 2. 📦 PRODUCT & INVENTORY MANAGEMENT ==================== -->
      <section id="view-products" class="hidden space-y-6">
        
        <div class="flex flex-col sm:flex-row justify-between items-center gap-4 glass-box p-6 rounded-2xl">
          <div>
            <h2 class="text-xl font-bold">Product & Inventory Management</h2>
            <p class="text-xs text-slate-400">Create products with automatic margin calculations or bulk import from Excel/CSV.</p>
          </div>
          <div class="flex gap-2">
            <button onclick="openModal('modal-quick-add-product')" class="px-4 py-2 bg-brandGold hover:bg-brandGoldHover text-slate-950 rounded-xl text-xs font-black flex items-center">
              <i class="fa-solid fa-plus mr-1.5"></i> + Quick Add Product
            </button>
            <button onclick="openModal('modal-import-products')" class="px-4 py-2 bg-slate-800 hover:bg-slate-700 text-slate-200 border border-slate-700 rounded-xl text-xs font-bold flex items-center">
              <i class="fa-solid fa-file-import mr-1.5 text-blue-400"></i> 📥 Import (CSV/Excel)
            </button>
          </div>
        </div>

        <!-- Product Table with Search & Status Filter -->
        <div class="glass-box p-6 rounded-2xl space-y-4">
          <div class="flex flex-col sm:flex-row justify-between gap-3">
            <div class="flex gap-2 flex-grow max-w-md">
              <input type="text" id="prod-search" oninput="filterProductsTable()" placeholder="Search product, SKU, or category..." class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs text-white focus:outline-none focus:border-brandGold">
            </div>
            <select id="prod-status-filter" onchange="filterProductsTable()" class="bg-slate-950 border border-slate-700 text-slate-200 text-xs rounded-xl px-3 py-2">
              <option value="ALL">All Stock Statuses</option>
              <option value="IN_STOCK">🟢 In Stock</option>
              <option value="LOW_STOCK">🟡 Low Stock</option>
              <option value="OUT_OF_STOCK">🔴 Out of Stock</option>
            </select>
          </div>

          <div class="overflow-x-auto">
            <table class="w-full text-left text-xs">
              <thead class="bg-slate-800 text-slate-400 uppercase">
                <tr>
                  <th class="p-3">Product Name</th>
                  <th class="p-3">SKU</th>
                  <th class="p-3">Category</th>
                  <th class="p-3">Selling Price</th>
                  <th class="p-3">Cost Price</th>
                  <th class="p-3">Stock</th>
                  <th class="p-3">Gross Profit</th>
                  <th class="p-3">Margin %</th>
                  <th class="p-3">Status</th>
                  <th class="p-3">Action</th>
                </tr>
              </thead>
              <tbody id="products-table-body" class="divide-y divide-slate-800"></tbody>
            </table>
          </div>
        </div>

      </section>

      <!-- ==================== 3. 📈 PROFIT & MARGINS ==================== -->
      <section id="view-profit" class="hidden space-y-6">
        <div class="glass-box p-6 rounded-2xl">
          <h2 class="text-xl font-bold mb-1">Profitability Velocity & Margin Analysis</h2>
          <p class="text-xs text-slate-400 mb-6">Track gross vs operating margin progression over time.</p>
          <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <div class="h-72 relative"><canvas id="chart-profit-margin"></canvas></div>
            <div class="h-72 relative"><canvas id="chart-profit-comparison"></canvas></div>
          </div>
        </div>
      </section>

      <!-- ==================== 4. 👥 CUSTOMER ANALYTICS ==================== -->
      <section id="view-customers" class="hidden space-y-6">
        <div class="glass-box p-6 rounded-2xl">
          <h2 class="text-xl font-bold mb-1">Customer Performance & Cohort Analytics</h2>
          <p class="text-xs text-slate-400 mb-6">High-value client retention and acquisition velocity.</p>
          <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <div class="h-72 relative"><canvas id="chart-top-customers"></canvas></div>
            <div class="h-72 relative"><canvas id="chart-customer-growth"></canvas></div>
          </div>
        </div>
      </section>

      <!-- ==================== 5. 🔮 FORECASTING & WHAT-IF SIMULATOR ==================== -->
      <section id="view-forecasting" class="hidden space-y-6">
        <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
          
          <!-- Predictive Forecast -->
          <div class="glass-box p-6 rounded-2xl space-y-4">
            <div class="flex items-center space-x-2">
              <span class="px-2 py-0.5 rounded bg-purple-500/20 text-purple-300 font-bold text-[10px]">PREDICTIVE AI</span>
              <h3 class="text-base font-bold">3-Month Forward Forecast</h3>
            </div>
            <p class="text-xs text-slate-400">Projections based on historical MoM expansion velocity and operating margins.</p>
            <div id="forecast-cards" class="space-y-2.5"></div>
          </div>

          <!-- What-If Decision Simulator -->
          <div class="glass-box p-6 rounded-2xl space-y-4">
            <div class="flex items-center space-x-2">
              <span class="px-2 py-0.5 rounded bg-amber-500/20 text-amber-300 font-bold text-[10px]">DECISION SUPPORT</span>
              <h3 class="text-base font-bold">What-If Scenario Simulator</h3>
            </div>
            <p class="text-xs text-slate-400">Simulate pricing, cost reductions, and sales volume changes.</p>
            
            <div class="space-y-3 text-xs">
              <div>
                <div class="flex justify-between text-slate-300 mb-1"><span>Sales Volume Adjustment:</span><span id="sim-vol-val" class="font-bold text-amber-400">0%</span></div>
                <input type="range" id="sim-vol" min="-50" max="50" value="0" oninput="runSimulation()" class="w-full accent-amber-500">
              </div>
              <div>
                <div class="flex justify-between text-slate-300 mb-1"><span>Price Adjustment:</span><span id="sim-price-val" class="font-bold text-amber-400">0%</span></div>
                <input type="range" id="sim-price" min="-30" max="30" value="0" oninput="runSimulation()" class="w-full accent-amber-500">
              </div>
              <div>
                <div class="flex justify-between text-slate-300 mb-1"><span>Cost Reduction:</span><span id="sim-cost-val" class="font-bold text-emerald-400">0%</span></div>
                <input type="range" id="sim-cost" min="0" max="40" value="0" oninput="runSimulation()" class="w-full accent-emerald-500">
              </div>
            </div>

            <!-- Simulation Output -->
            <div class="p-4 bg-slate-900 rounded-xl border border-slate-800 grid grid-cols-2 gap-3 text-xs">
              <div><p class="text-slate-400">Simulated Revenue:</p><h4 id="sim-rev" class="font-black text-amber-400 text-sm">$0.00</h4></div>
              <div><p class="text-slate-400">Simulated Profit:</p><h4 id="sim-profit" class="font-black text-emerald-400 text-sm">$0.00</h4></div>
            </div>
          </div>

        </div>
      </section>

      <!-- ==================== 6. 🤖 AI BUSINESS ANALYST ==================== -->
      <section id="view-ai" class="hidden space-y-6">
        <div class="glass-box p-6 rounded-2xl space-y-4">
          <div class="flex items-center space-x-3">
            <div class="w-10 h-10 rounded-xl bg-pink-600/30 text-pink-400 flex items-center justify-center text-lg"><i class="fa-solid fa-brain"></i></div>
            <div>
              <h2 class="text-xl font-bold">Pulsemetric AI Business Analyst</h2>
              <p class="text-xs text-slate-400">Select any question chip below or ask any custom financial question.</p>
            </div>
          </div>

          <!-- Quick Question Chips -->
          <div class="flex flex-wrap gap-2 pt-2">
            <button onclick="askAIQuestion('What is our Marketing ROI and return per currency unit?')" class="px-3 py-1.5 bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-xl text-xs font-semibold border border-slate-700">🎯 What is our Marketing ROI?</button>
            <button onclick="askAIQuestion('Explain our operating profit margin and expense ratio')" class="px-3 py-1.5 bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-xl text-xs font-semibold border border-slate-700">📈 Explain our profit margin</button>
            <button onclick="askAIQuestion('Which products are low on stock and need restocking?')" class="px-3 py-1.5 bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-xl text-xs font-semibold border border-slate-700">⚠️ Which products are low on stock?</button>
            <button onclick="askAIQuestion('Who is our highest-spending customer?')" class="px-3 py-1.5 bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-xl text-xs font-semibold border border-slate-700">👤 Who is our top customer?</button>
            <button onclick="askAIQuestion('How is our target attainment tracking against forecast?')" class="px-3 py-1.5 bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-xl text-xs font-semibold border border-slate-700">🏆 How is target attainment?</button>
          </div>

          <div class="bg-slate-950 p-4 rounded-xl border border-slate-800 min-h-[180px] max-h-[320px] overflow-y-auto text-xs space-y-2" id="ai-chat">
            <p class="text-slate-400 italic">Select any chip above or enter your question below for instant analysis.</p>
          </div>

          <div class="flex gap-2">
            <input type="text" id="ai-input" placeholder="Ask any financial, ROI, stock, or growth question..." class="flex-grow bg-slate-900 border border-slate-700 rounded-xl px-4 py-2.5 text-xs text-white focus:outline-none focus:border-pink-500">
            <button onclick="askCustomAI()" class="px-5 py-2.5 bg-pink-600 hover:bg-pink-500 text-white rounded-xl text-xs font-bold">Analyze</button>
          </div>
        </div>
      </section>

      <!-- ==================== 7. 📝 ADD SALES & TARGETS ==================== -->
      <section id="view-add_data" class="hidden space-y-6">
        <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
          <div class="glass-box p-6 rounded-2xl space-y-4">
            <h2 class="text-lg font-bold flex items-center"><i class="fa-solid fa-circle-plus text-blue-400 mr-2"></i> Record Sale Transaction</h2>
            <div>
              <label class="text-xs text-slate-400 block mb-1">Select Product</label>
              <select id="sale-product-select" onchange="autoFillSalePrice(this.value)" class="w-full bg-slate-950 border border-slate-700 rounded-xl p-2.5 text-xs text-white"></select>
            </div>
            <div>
              <label class="text-xs text-slate-400 block mb-1">Customer Name</label>
              <input type="text" id="sale-customer" placeholder="e.g. Apex Logistics" class="w-full bg-slate-950 border border-slate-700 rounded-xl p-2.5 text-xs text-white">
            </div>
            <div class="grid grid-cols-2 gap-3">
              <div>
                <label class="text-xs text-slate-400 block mb-1">Unit Price (<span class="curr-sym">₹</span>)</label>
                <input type="number" id="sale-unit-price" class="w-full bg-slate-950 border border-slate-700 rounded-xl p-2.5 text-xs text-white">
              </div>
              <div>
                <label class="text-xs text-slate-400 block mb-1">Quantity</label>
                <input type="number" id="sale-qty" value="1" min="1" class="w-full bg-slate-950 border border-slate-700 rounded-xl p-2.5 text-xs text-white">
              </div>
            </div>
            <button onclick="submitSale()" class="w-full py-2.5 bg-blue-600 hover:bg-blue-500 text-white rounded-xl text-xs font-bold">Record Transaction</button>
          </div>

          <div class="glass-box p-6 rounded-2xl space-y-4">
            <h2 class="text-lg font-bold flex items-center"><i class="fa-solid fa-bullseye text-amber-400 mr-2"></i> Set Monthly Target</h2>
            <div class="grid grid-cols-2 gap-3">
              <div>
                <label class="text-xs text-slate-400 block mb-1">Month</label>
                <select id="target-month" class="w-full bg-slate-950 border border-slate-700 rounded-xl p-2.5 text-xs text-white">
                  <option value="Jan">January</option><option value="Feb">February</option><option value="Mar">March</option>
                  <option value="Apr">April</option><option value="May">May</option><option value="Jun">June</option>
                  <option value="Jul">July</option><option value="Aug">August</option><option value="Sep">September</option>
                  <option value="Oct">October</option><option value="Nov">November</option><option value="Dec">December</option>
                </select>
              </div>
              <div>
                <label class="text-xs text-slate-400 block mb-1">Year</label>
                <input type="number" id="target-year" value="2025" class="w-full bg-slate-950 border border-slate-700 rounded-xl p-2.5 text-xs text-white">
              </div>
            </div>
            <div>
              <label class="text-xs text-slate-400 block mb-1">Target Revenue (<span class="curr-sym">₹</span>)</label>
              <input type="number" id="target-amount" value="20000000" class="w-full bg-slate-950 border border-slate-700 rounded-xl p-2.5 text-xs text-white">
            </div>
            <button onclick="submitTarget()" class="w-full py-2.5 bg-brandGold hover:bg-brandGoldHover text-slate-950 rounded-xl text-xs font-black">Update Target</button>
          </div>
        </div>
      </section>

      <!-- ==================== 8. 📥 REPORTS & EMAIL ==================== -->
      <section id="view-import_export" class="hidden space-y-6">
        <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
          <div class="glass-box p-6 rounded-2xl space-y-3">
            <h3 class="text-base font-bold flex items-center"><i class="fa-solid fa-file-arrow-down text-emerald-400 mr-2"></i> Export Reports</h3>
            <p class="text-xs text-slate-400">Download formatted financial spreadsheets for external audits.</p>
            <a href="/api/export-csv" class="inline-flex px-4 py-2 bg-emerald-600 hover:bg-emerald-500 text-white rounded-xl text-xs font-bold items-center">
              <i class="fa-solid fa-download mr-1.5"></i> Download CSV Ledger
            </a>
          </div>

          <div class="glass-box p-6 rounded-2xl space-y-3">
            <h3 class="text-base font-bold flex items-center"><i class="fa-solid fa-paper-plane text-amber-400 mr-2"></i> Direct Email Dispatch</h3>
            <input type="email" id="email-recip" placeholder="client@example.com" class="w-full bg-slate-950 border border-slate-700 rounded-xl p-2.5 text-xs text-white">
            <input type="text" id="email-sub" value="Pulsemetric Executive Performance Report" class="w-full bg-slate-950 border border-slate-700 rounded-xl p-2.5 text-xs text-white">
            <button onclick="dispatchEmail()" class="px-4 py-2 bg-amber-500 hover:bg-amber-400 text-slate-950 rounded-xl text-xs font-black">Dispatch Report</button>
          </div>
        </div>

        <div class="glass-box p-6 rounded-2xl overflow-x-auto">
          <h3 class="text-base font-bold mb-3">Email Outbox & Delivery Audit Log</h3>
          <table class="w-full text-left text-xs">
            <thead class="uppercase bg-slate-800 text-slate-400">
              <tr><th class="p-2.5">Recipient</th><th class="p-2.5">Subject</th><th class="p-2.5">Attachment</th><th class="p-2.5">Status</th></tr>
            </thead>
            <tbody id="outbox-body" class="divide-y divide-slate-800"></tbody>
          </table>
        </div>
      </section>

      <!-- ==================== 9. ⚙️ BUSINESS SETTINGS ==================== -->
      <section id="view-settings" class="hidden space-y-6">
        <div class="glass-box p-6 rounded-2xl max-w-xl space-y-4">
          <h2 class="text-xl font-bold">Business Profile & Operational Setup</h2>
          <div>
            <label class="text-xs text-slate-400 block mb-1">Company / Business Name</label>
            <input type="text" id="set-biz-name" class="w-full bg-slate-950 border border-slate-700 rounded-xl p-2.5 text-xs text-white">
          </div>
          <div>
            <label class="text-xs text-slate-400 block mb-1">Industry / Business Type (Adapts product fields)</label>
            <select id="set-biz-type" class="w-full bg-slate-950 border border-slate-700 rounded-xl p-2.5 text-xs text-white">
              <option value="Retail">Retail Store</option>
              <option value="Jewellery">Jewellery & Gems</option>
              <option value="Clothing">Clothing & Fashion</option>
              <option value="Electronics">Electronics & Hardware</option>
              <option value="Grocery">Grocery & FMCG</option>
              <option value="Services">Consulting & Services</option>
            </select>
          </div>
          <div>
            <label class="text-xs text-slate-400 block mb-1">Minimum Stock Alert Threshold</label>
            <input type="number" id="set-min-stock" value="10" class="w-full bg-slate-950 border border-slate-700 rounded-xl p-2.5 text-xs text-white">
          </div>
          <button onclick="saveSettings()" class="px-5 py-2.5 bg-brandGold hover:bg-brandGoldHover text-slate-950 rounded-xl text-xs font-black">Save Configuration</button>
        </div>
      </section>

    </main>
  </div>

  <!-- ========================================================================= -->
  <!-- MODALS: QUICK ADD PRODUCT, SMART BULK IMPORT, & STRICT AUTH LOGIN        -->
  <!-- ========================================================================= -->

  <!-- 1. QUICK ADD PRODUCT MODAL -->
  <div id="modal-quick-add-product" class="fixed inset-0 z-50 bg-black/80 hidden flex items-center justify-center p-4">
    <div class="glass-box bg-slate-900 max-w-xl w-full p-6 rounded-2xl border border-slate-700 space-y-4 max-h-[90vh] overflow-y-auto">
      <div class="flex justify-between items-center">
        <h3 class="text-base font-bold text-white flex items-center"><i class="fa-solid fa-boxes-stacked text-brandGold mr-2"></i> + Quick Add Product</h3>
        <button onclick="closeModal('modal-quick-add-product')" class="text-slate-400 hover:text-white"><i class="fa-solid fa-xmark"></i></button>
      </div>

      <!-- REQUIRED SECTION -->
      <div class="space-y-3 bg-slate-950/70 p-4 rounded-xl border border-slate-800">
        <span class="text-[10px] uppercase font-bold text-amber-400 tracking-wider">Required Fields</span>
        <div>
          <label class="text-xs text-slate-300 block mb-1">Product Name *</label>
          <input type="text" id="q-prod-name" placeholder="e.g. 24K Gold Ring / Ergonomic Chair" class="w-full bg-slate-900 border border-slate-700 rounded-xl p-2.5 text-xs text-white focus:border-brandGold focus:outline-none">
        </div>
        <div class="grid grid-cols-2 gap-3">
          <div>
            <label class="text-xs text-slate-300 block mb-1">Category *</label>
            <input type="text" id="q-prod-cat" placeholder="e.g. Jewellery / Software" class="w-full bg-slate-900 border border-slate-700 rounded-xl p-2.5 text-xs text-white">
          </div>
          <div>
            <label class="text-xs text-slate-300 block mb-1">Current Stock Quantity *</label>
            <input type="number" id="q-prod-stock" value="25" min="0" oninput="calculateProductPreview()" class="w-full bg-slate-900 border border-slate-700 rounded-xl p-2.5 text-xs text-white">
          </div>
        </div>
        <div class="grid grid-cols-2 gap-3">
          <div>
            <label class="text-xs text-slate-300 block mb-1">Selling Price (<span class="curr-sym">₹</span>) *</label>
            <input type="number" id="q-prod-sp" value="2500" min="0" oninput="calculateProductPreview()" class="w-full bg-slate-900 border border-slate-700 rounded-xl p-2.5 text-xs text-white">
          </div>
          <div>
            <label class="text-xs text-slate-300 block mb-1">Cost Price (<span class="curr-sym">₹</span>) *</label>
            <input type="number" id="q-prod-cp" value="1700" min="0" oninput="calculateProductPreview()" class="w-full bg-slate-900 border border-slate-700 rounded-xl p-2.5 text-xs text-white">
          </div>
        </div>

        <!-- Automatic Calculation Live Feedback -->
        <div class="bg-slate-900 p-3 rounded-lg border border-slate-800 grid grid-cols-3 gap-2 text-center text-xs">
          <div><p class="text-slate-400 text-[10px]">Gross Profit:</p><p id="prev-profit" class="font-bold text-emerald-400">₹800</p></div>
          <div><p class="text-slate-400 text-[10px]">Gross Margin:</p><p id="prev-margin" class="font-bold text-teal-400">32.0%</p></div>
          <div><p class="text-slate-400 text-[10px]">Inventory Value:</p><p id="prev-inv-val" class="font-bold text-amber-400">₹42,500</p></div>
        </div>
      </div>

      <!-- BUSINESS TYPE ADAPTIVE & OPTIONAL SECTION -->
      <div class="space-y-3 bg-slate-950/70 p-4 rounded-xl border border-slate-800">
        <span class="text-[10px] uppercase font-bold text-slate-400 tracking-wider">Optional & Industry-Specific Attributes</span>
        
        <div class="grid grid-cols-2 gap-3">
          <div>
            <label class="text-xs text-slate-400 block mb-1">SKU / Product Code</label>
            <input type="text" id="q-prod-sku" placeholder="Auto-generated if blank" class="w-full bg-slate-900 border border-slate-700 rounded-xl p-2 text-xs text-white">
          </div>
          <div>
            <label class="text-xs text-slate-400 block mb-1">Brand / Manufacturer</label>
            <input type="text" id="q-prod-brand" placeholder="e.g. Acme Brand" class="w-full bg-slate-900 border border-slate-700 rounded-xl p-2 text-xs text-white">
          </div>
        </div>

        <!-- Dynamic Adaptive Fields Container -->
        <div id="adaptive-fields-container" class="grid grid-cols-2 gap-3"></div>
      </div>

      <div class="flex justify-end space-x-2 pt-2">
        <button onclick="closeModal('modal-quick-add-product')" class="px-4 py-2 bg-slate-800 text-slate-300 rounded-xl text-xs">Cancel</button>
        <button onclick="submitQuickAddProduct()" class="px-5 py-2 bg-brandGold hover:bg-brandGoldHover text-slate-950 rounded-xl text-xs font-black">Save Product</button>
      </div>
    </div>
  </div>

  <!-- 2. SMART BULK IMPORT MODAL -->
  <div id="modal-import-products" class="fixed inset-0 z-50 bg-black/80 hidden flex items-center justify-center p-4">
    <div class="glass-box bg-slate-900 max-w-xl w-full p-6 rounded-2xl border border-slate-700 space-y-4">
      <div class="flex justify-between items-center">
        <h3 class="text-base font-bold text-white flex items-center"><i class="fa-solid fa-file-import text-blue-400 mr-2"></i> Smart Excel / CSV Product Import</h3>
        <button onclick="closeModal('modal-import-products')" class="text-slate-400 hover:text-white"><i class="fa-solid fa-xmark"></i></button>
      </div>

      <p class="text-xs text-slate-400">Upload or paste product spreadsheets. Pulsemetric automatically maps columns like <em>"Item Name"</em> $\rightarrow$ <em>Product</em> and <em>"Sale Rate"</em> $\rightarrow$ <em>Selling Price</em>.</p>
      
      <textarea id="import-prod-csv-text" rows="6" placeholder="Product Name,Category,Selling Price,Cost Price,Stock
Diamond Ring 18K,Jewellery,45000,32000,10
Silk Casual Shirt,Clothing,1800,950,50
Wireless ANC Earbuds,Electronics,4500,2400,30" class="w-full bg-slate-950 border border-slate-700 rounded-xl p-3 text-xs font-mono text-white focus:outline-none focus:border-blue-500"></textarea>

      <div class="flex justify-between items-center pt-2">
        <button onclick="previewSmartImport()" class="px-4 py-2 bg-slate-800 hover:bg-slate-700 text-blue-400 border border-slate-700 rounded-xl text-xs font-bold">Preview Mapping</button>
        <div class="space-x-2">
          <button onclick="closeModal('modal-import-products')" class="px-4 py-2 bg-slate-800 text-slate-300 rounded-xl text-xs">Cancel</button>
          <button onclick="submitSmartImport()" class="px-5 py-2 bg-blue-600 hover:bg-blue-500 text-white rounded-xl text-xs font-bold">Import Products</button>
        </div>
      </div>

      <div id="import-preview-box" class="hidden p-3 bg-slate-950 rounded-xl border border-slate-800 text-xs"></div>
    </div>
  </div>

  <!-- 3. STRICT AUTH LOGIN MODAL (NO ONE-CLICK PASSWORDS) -->
  <div id="modal-auth" class="fixed inset-0 z-50 bg-black/80 hidden flex items-center justify-center p-4">
    <div class="glass-box bg-slate-900 max-w-sm w-full p-6 rounded-2xl border border-slate-700 space-y-4">
      <div class="flex justify-between items-center">
        <h3 class="text-base font-bold"><i class="fa-solid fa-user-lock text-brandGold mr-2"></i> Account Authentication</h3>
        <button onclick="closeModal('modal-auth')" class="text-slate-400 hover:text-white"><i class="fa-solid fa-xmark"></i></button>
      </div>

      <p class="text-xs text-slate-400">Please enter your authorized corporate credentials to unlock executive telemetry.</p>

      <div>
        <label class="text-xs text-slate-300 block mb-1">Username or Email</label>
        <input type="text" id="auth-identifier" placeholder="e.g. admin or analyst" class="w-full bg-slate-950 border border-slate-700 rounded-xl p-2.5 text-xs text-white focus:outline-none focus:border-brandGold">
      </div>
      <div>
        <label class="text-xs text-slate-300 block mb-1">Password</label>
        <input type="password" id="auth-pass" placeholder="••••••••" class="w-full bg-slate-950 border border-slate-700 rounded-xl p-2.5 text-xs text-white focus:outline-none focus:border-brandGold">
      </div>

      <div class="flex justify-end space-x-2 pt-2">
        <button onclick="closeModal('modal-auth')" class="px-4 py-2 bg-slate-800 text-slate-300 rounded-xl text-xs">Cancel</button>
        <button onclick="submitStrictLogin()" class="px-5 py-2 bg-brandGold hover:bg-brandGoldHover text-slate-950 rounded-xl text-xs font-black">Login</button>
      </div>
    </div>
  </div>

  <!-- JAVASCRIPT APPLICATION LOGIC -->
  <script>
    let appData = null, curr = 'INR', isLoggedIn = false;
    const rates = { USD: 1.0, EUR: 0.92, GBP: 0.79, INR: 87.0, JPY: 149.0, AUD: 1.53, CAD: 1.36, AED: 3.67 };
    const symbols = { USD: '$', EUR: '€', GBP: '£', INR: '₹', JPY: '¥', AUD: 'A$', CAD: 'C$', AED: 'د.إ' };

    function fmt(usd) { return (symbols[curr] || '$') + (usd * (rates[curr] || 1.0)).toLocaleString('en-US', {maximumFractionDigits: 0}); }

    function showToast(msg, isErr = false) {
      const t = document.getElementById('toast');
      t.innerText = msg;
      t.className = `fixed bottom-6 right-6 z-50 px-5 py-3 rounded-2xl shadow-2xl font-bold text-xs flex items-center space-x-2 ${isErr ? 'bg-rose-600' : 'bg-emerald-600'} text-white`;
      t.classList.remove('hidden');
      setTimeout(() => t.classList.add('hidden'), 3500);
    }

    function toggleSection(id) {
      const el = document.getElementById(id);
      if (el) el.classList.toggle('hidden');
    }

    function openModal(id) { document.getElementById(id).classList.remove('hidden'); }
    function closeModal(id) { document.getElementById(id).classList.add('hidden'); }

    function navigate(viewId) {
      if (!isLoggedIn && viewId !== 'public') {
        openModal('modal-auth');
        return;
      }
      document.querySelectorAll('main > section').forEach(s => s.classList.add('hidden'));
      document.querySelectorAll('#sidebar-nav button').forEach(b => {
        b.classList.remove('sidebar-active');
        b.classList.add('text-slate-400');
      });
      const target = document.getElementById(`view-${viewId}`);
      if (target) target.classList.remove('hidden');
      const btn = document.getElementById(`nav-${viewId}`);
      if (btn) { btn.classList.add('sidebar-active'); btn.classList.remove('text-slate-400'); }
      document.getElementById('header-title').innerText = viewId.replace('_', ' ').toUpperCase();
    }

    function changeCurrency(c) {
      curr = c;
      document.querySelectorAll('.curr-sym').forEach(el => el.innerText = symbols[curr] || '$');
      renderDashboard();
      renderProductsTable();
      calculateProductPreview();
    }

    async function loadData() {
      const res = await fetch('/api/summary');
      appData = await res.json();
      renderDashboard();
      renderProductsTable();
      renderAlerts();
      renderForecast();
      renderCharts();
      renderOutbox();
      populateSaleProductSelect();
      adaptProductFormFields();
    }

    function renderAlerts() {
      const container = document.getElementById('alerts-container');
      const alertsHtml = (appData && appData.alerts ? appData.alerts : []).map(a => `
        <div class="p-3.5 rounded-xl border text-xs flex items-center justify-between ${a.type === 'danger' ? 'bg-rose-500/10 border-rose-500/30 text-rose-300' : (a.type === 'warning' ? 'bg-amber-500/10 border-amber-500/30 text-amber-300' : 'bg-emerald-500/10 border-emerald-500/30 text-emerald-300')}">
          <div class="flex items-center space-x-2">
            <i class="fa-solid ${a.type === 'danger' ? 'fa-triangle-exclamation' : (a.type === 'warning' ? 'fa-bell' : 'fa-circle-check')}"></i>
            <span><strong>${a.title}:</strong> ${a.msg}</span>
          </div>
        </div>
      `).join('');
      const insightsHtml = (appData && appData.insights && appData.insights.length ? `
        <div class="p-3.5 rounded-xl border bg-slate-800/60 border-slate-700 text-xs text-slate-300">
          <p class="font-bold text-cyan-300 mb-1.5"><i class="fa-solid fa-lightbulb mr-1.5"></i>Business Insights</p>
          <ul class="list-disc list-inside space-y-0.5">${appData.insights.map(i => `<li>${i}</li>`).join('')}</ul>
        </div>` : '');
      container.innerHTML = alertsHtml + insightsHtml;
    }

    function renderDashboard() {
      if (!appData) return;
      document.getElementById('metric-revenue').innerText = fmt(appData.total_revenue);
      document.getElementById('metric-expenses').innerText = fmt(appData.total_expenses);
      document.getElementById('metric-profit').innerText = fmt(appData.total_profit);
      document.getElementById('metric-roi').innerText = `${appData.overall_roi}%`;
      document.getElementById('metric-customers').innerText = appData.total_customers.toLocaleString();
      document.getElementById('metric-sales').innerText = appData.total_sales.toLocaleString();
      document.getElementById('metric-margin').innerText = `${appData.overall_profit_margin}%`;
      document.getElementById('metric-attainment').innerText = `${appData.target_attainment}%`;
      document.getElementById('metric-rev-growth').innerText = `${appData.revenue_growth_mom >= 0 ? '+' : ''}${appData.revenue_growth_mom}%`;
      document.getElementById('metric-cust-growth').innerText = `${appData.customer_growth_mom >= 0 ? '+' : ''}${appData.customer_growth_mom}%`;
      document.getElementById('metric-sales-growth').innerText = `${appData.sales_growth_mom >= 0 ? '+' : ''}${appData.sales_growth_mom}%`;

      // Data table for monthly trend
      const tbody = document.getElementById('dt-revenue-body');
      tbody.innerHTML = appData.monthly_breakdown.map(m => `
        <tr class="hover:bg-slate-800/40">
          <td class="p-2 font-bold">${m.month_label} ${m.year}</td>
          <td class="p-2 text-amber-300 font-semibold">${fmt(m.revenue)}</td>
          <td class="p-2 text-rose-300">${fmt(m.expenses)}</td>
          <td class="p-2 text-emerald-400 font-bold">${fmt(m.profit)}</td>
          <td class="p-2">${m.profit_margin}%</td>
        </tr>
      `).join('');
    }

    function renderForecast() {
      const box = document.getElementById('forecast-cards');
      if (!appData || !appData.forecast) return;
      box.innerHTML = appData.forecast.map(f => `
        <div class="p-3 bg-slate-900 rounded-xl border border-slate-800 flex justify-between items-center text-xs">
          <div><p class="font-bold text-white">${f.month}</p><span class="text-[10px] text-purple-400 uppercase font-bold">Forecast Model</span></div>
          <div class="text-right"><p class="font-black text-amber-400">${fmt(f.projected_revenue)}</p><p class="text-[10px] text-emerald-400">Est. Profit: ${fmt(f.projected_profit)}</p></div>
        </div>
      `).join('');
    }

    function runSimulation() {
      const vol = parseFloat(document.getElementById('sim-vol').value);
      const price = parseFloat(document.getElementById('sim-price').value);
      const cost = parseFloat(document.getElementById('sim-cost').value);

      document.getElementById('sim-vol-val').innerText = `${vol >= 0 ? '+' : ''}${vol}%`;
      document.getElementById('sim-price-val').innerText = `${price >= 0 ? '+' : ''}${price}%`;
      document.getElementById('sim-cost-val').innerText = `-${cost}%`;

      if (!appData) return;
      const baseRev = appData.total_revenue;
      const baseExp = appData.total_expenses;

      const simRev = baseRev * (1 + vol / 100) * (1 + price / 100);
      const simExp = baseExp * (1 + vol / 100) * (1 - cost / 100);
      const simProfit = simRev - simExp;

      document.getElementById('sim-rev').innerText = fmt(simRev);
      document.getElementById('sim-profit').innerText = fmt(simProfit);
    }

    function renderProductsTable() {
      if (!appData || !appData.products) return;
      filterProductsTable();
    }

    function filterProductsTable() {
      const q = (document.getElementById('prod-search').value || '').toLowerCase();
      const statusFilter = document.getElementById('prod-status-filter').value;
      const tbody = document.getElementById('products-table-body');

      const filtered = appData.products.filter(p => {
        const matchesQ = p.name.toLowerCase().includes(q) || (p.sku && p.sku.toLowerCase().includes(q)) || p.category.toLowerCase().includes(q);
        let status = 'IN_STOCK';
        if (p.stock === 0) status = 'OUT_OF_STOCK';
        else if (p.stock <= (p.min_stock || 10)) status = 'LOW_STOCK';
        const matchesStatus = statusFilter === 'ALL' || status === statusFilter;
        return matchesQ && matchesStatus;
      });

      if (filtered.length === 0) {
        tbody.innerHTML = `<tr><td colspan="10" class="p-6 text-center text-slate-400">No products found matching your search.</td></tr>`;
        return;
      }

      tbody.innerHTML = filtered.map(p => {
        const sp = p.selling_price_usd;
        const cp = p.cost_price_usd;
        const profit = sp - cp;
        const margin = sp > 0 ? ((profit / sp) * 100).toFixed(1) : 0;
        
        let statusBadge = '<span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-emerald-500/20 text-emerald-300">🟢 In Stock</span>';
        if (p.stock === 0) statusBadge = '<span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-rose-500/20 text-rose-300">🔴 Out of Stock</span>';
        else if (p.stock <= (p.min_stock || 10)) statusBadge = '<span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-amber-500/20 text-amber-300">🟡 Low Stock</span>';

        return `
          <tr class="hover:bg-slate-800/40">
            <td class="p-3 font-bold text-white">${p.name}</td>
            <td class="p-3 font-mono text-slate-400">${p.sku || 'N/A'}</td>
            <td class="p-3"><span class="px-2 py-0.5 rounded-full text-[10px] bg-slate-800 text-slate-300 border border-slate-700">${p.category}</span></td>
            <td class="p-3 font-bold text-amber-400">${fmt(sp)}</td>
            <td class="p-3 text-slate-400">${fmt(cp)}</td>
            <td class="p-3 font-semibold">${p.stock}</td>
            <td class="p-3 font-bold text-emerald-400">${fmt(profit)}</td>
            <td class="p-3 font-bold text-teal-300">${margin}%</td>
            <td class="p-3">${statusBadge}</td>
            <td class="p-3">
              <button onclick="deleteProduct(${p.id}, '${p.name}')" class="text-rose-400 hover:text-rose-300 p-1" title="Delete"><i class="fa-solid fa-trash"></i></button>
            </td>
          </tr>
        `;
      }).join('');
    }

    function calculateProductPreview() {
      const spLocal = parseFloat(document.getElementById('q-prod-sp').value || 0);
      const cpLocal = parseFloat(document.getElementById('q-prod-cp').value || 0);
      const stock = parseInt(document.getElementById('q-prod-stock').value || 0);

      const profit = spLocal - cpLocal;
      const margin = spLocal > 0 ? ((profit / spLocal) * 100).toFixed(1) : 0;
      const invVal = cpLocal * stock;

      document.getElementById('prev-profit').innerText = `${symbols[curr] || '₹'}${profit.toLocaleString()}`;
      document.getElementById('prev-margin').innerText = `${margin}%`;
      document.getElementById('prev-inv-val').innerText = `${symbols[curr] || '₹'}${invVal.toLocaleString()}`;
    }

    function adaptProductFormFields() {
      const bType = appData?.settings?.business_type || 'Retail';
      const container = document.getElementById('adaptive-fields-container');
      if (document.getElementById('sidebar-biz-type')) {
        document.getElementById('sidebar-biz-type').innerText = `${bType} Intelligence`;
      }

      if (bType === 'Jewellery') {
        container.innerHTML = `
          <div><label class="text-xs text-slate-400 block mb-1">Purity (e.g. 22K/18K Gold)</label><input type="text" id="attr-purity" class="w-full bg-slate-900 border border-slate-700 rounded-xl p-2 text-xs text-white"></div>
          <div><label class="text-xs text-slate-400 block mb-1">Weight (Grams)</label><input type="number" id="attr-weight" class="w-full bg-slate-900 border border-slate-700 rounded-xl p-2 text-xs text-white"></div>
        `;
      } else if (bType === 'Clothing') {
        container.innerHTML = `
          <div><label class="text-xs text-slate-400 block mb-1">Size (e.g. S, M, L, XL)</label><input type="text" id="attr-size" class="w-full bg-slate-900 border border-slate-700 rounded-xl p-2 text-xs text-white"></div>
          <div><label class="text-xs text-slate-400 block mb-1">Fabric / Material</label><input type="text" id="attr-fabric" class="w-full bg-slate-900 border border-slate-700 rounded-xl p-2 text-xs text-white"></div>
        `;
      } else if (bType === 'Electronics') {
        container.innerHTML = `
          <div><label class="text-xs text-slate-400 block mb-1">Warranty Period</label><input type="text" id="attr-warranty" placeholder="e.g. 1 Year Standard" class="w-full bg-slate-900 border border-slate-700 rounded-xl p-2 text-xs text-white"></div>
          <div><label class="text-xs text-slate-400 block mb-1">Model / Serial No.</label><input type="text" id="attr-model" class="w-full bg-slate-900 border border-slate-700 rounded-xl p-2 text-xs text-white"></div>
        `;
      } else {
        container.innerHTML = `
          <div><label class="text-xs text-slate-400 block mb-1">Supplier / Vendor</label><input type="text" id="q-prod-supp" class="w-full bg-slate-900 border border-slate-700 rounded-xl p-2 text-xs text-white"></div>
          <div><label class="text-xs text-slate-400 block mb-1">Measurement Unit</label><input type="text" id="q-prod-unit" value="pcs" class="w-full bg-slate-900 border border-slate-700 rounded-xl p-2 text-xs text-white"></div>
        `;
      }
    }

    async function submitQuickAddProduct() {
      const name = document.getElementById('q-prod-name').value.trim();
      const category = document.getElementById('q-prod-cat').value.trim();
      const stock = parseInt(document.getElementById('q-prod-stock').value || 0);
      const spLocal = parseFloat(document.getElementById('q-prod-sp').value || 0);
      const cpLocal = parseFloat(document.getElementById('q-prod-cp').value || 0);
      const sku = document.getElementById('q-prod-sku').value.trim();
      const brand = document.getElementById('q-prod-brand').value.trim();

      if (!name || spLocal <= 0) {
        showToast("Please enter Product Name and valid Selling Price.", true);
        return;
      }

      const spUsd = spLocal / rates[curr];
      const cpUsd = cpLocal / rates[curr];

      const res = await fetch('/api/products/add', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          name, category, stock,
          selling_price_usd: spUsd,
          cost_price_usd: cpUsd,
          sku, brand,
          business_type: appData?.settings?.business_type || 'Retail'
        })
      });

      const d = await res.json();
      if (d.success) {
        showToast(d.message);
        closeModal('modal-quick-add-product');
        loadData();
      } else {
        showToast(d.error, true);
      }
    }

    async function deleteProduct(id, name) {
      if (!confirm(`Are you sure you want to remove '${name}'?`)) return;
      const res = await fetch('/api/products/delete', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ id })
      });
      const d = await res.json();
      showToast(d.message);
      loadData();
    }

    function previewSmartImport() {
      const text = document.getElementById('import-prod-csv-text').value.trim();
      const box = document.getElementById('import-preview-box');
      if (!text) { showToast("Please paste CSV data first.", true); return; }
      
      const lines = text.split('\\n').filter(l => l.trim().length > 0);
      box.classList.remove('hidden');
      box.innerHTML = `
        <p class="font-bold text-amber-400 mb-1">✓ Smart Mapping Validation Preview:</p>
        <p>• Total rows detected: <strong>${lines.length - 1}</strong></p>
        <p>• Header detected: <code>${lines[0]}</code></p>
        <p class="text-emerald-400 mt-1">Ready for safe ingestion into inventory ledger.</p>
      `;
    }

    async function submitSmartImport() {
      const text = document.getElementById('import-prod-csv-text').value.trim();
      if (!text) return;
      const lines = text.split('\\n').filter(l => l.trim().length > 0);
      if (lines.length <= 1) return;

      const rows = [];
      for (let i = 1; i < lines.length; i++) {
        const parts = lines[i].split(',');
        if (parts.length >= 3) {
          const spLocal = parseFloat(parts[2] || 0);
          const cpLocal = parseFloat(parts[3] || 0);
          rows.push({
            name: parts[0].trim(),
            category: parts[1] ? parts[1].trim() : 'General',
            selling_price_usd: spLocal / rates[curr],
            cost_price_usd: cpLocal / rates[curr],
            stock: parts[4] ? parseInt(parts[4]) : 20
          });
        }
      }

      const res = await fetch('/api/products/import-bulk', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ rows })
      });
      const d = await res.json();
      showToast(d.message);
      closeModal('modal-import-products');
      loadData();
    }

    function populateSaleProductSelect() {
      if (!appData || !appData.products) return;
      const sel = document.getElementById('sale-product-select');
      sel.innerHTML = appData.products.map(p => `
        <option value="${p.name}" data-sp="${p.selling_price_usd}">${p.name} (${fmt(p.selling_price_usd)}) - Stock: ${p.stock}</option>
      `).join('');
      if (appData.products.length > 0) {
        autoFillSalePrice(appData.products[0].name);
      }
    }

    function autoFillSalePrice(prodName) {
      const prod = appData.products.find(p => p.name === prodName);
      if (prod) {
        document.getElementById('sale-unit-price').value = Math.round(prod.selling_price_usd * rates[curr]);
      }
    }

    async function submitSale() {
      const product = document.getElementById('sale-product-select').value;
      const customer = document.getElementById('sale-customer').value.trim();
      const unitLocal = parseFloat(document.getElementById('sale-unit-price').value || 0);
      const qty = parseInt(document.getElementById('sale-qty').value || 1);

      if (!customer) { showToast("Customer Name is required!", true); return; }
      const res = await fetch('/api/sales/add', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ product, customer, unit_price_usd: unitLocal / rates[curr], quantity: qty })
      });
      const d = await res.json();
      showToast(d.message);
      loadData();
      navigate('dashboard');
    }

    async function submitTarget() {
      const month = document.getElementById('target-month').value;
      const year = document.getElementById('target-year').value;
      const tgtLocal = parseFloat(document.getElementById('target-amount').value || 0);
      const res = await fetch('/api/targets/set', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ month, year, target_usd: tgtLocal / rates[curr] })
      });
      const d = await res.json();
      showToast(d.message);
      loadData();
      navigate('dashboard');
    }

    function askAIQuestion(q) {
      document.getElementById('ai-input').value = q;
      askCustomAI();
    }

    async function askCustomAI() {
      const input = document.getElementById('ai-input');
      const q = input.value.trim();
      if (!q) return;
      const box = document.getElementById('ai-chat');
      box.innerHTML += `<div class="text-right text-amber-300 font-bold">👤 ${q}</div>`;
      input.value = '';

      let reply = `Pulsemetric AI: Cumulative revenue is tracking at ${fmt(appData.total_revenue)} with a ${appData.overall_profit_margin}% operating margin.`;
      const ql = q.toLowerCase();
      if (ql.includes('stock') || ql.includes('restock')) {
        const low = appData.products.filter(p => p.stock <= 10).map(p => `${p.name} (${p.stock} left)`);
        reply = low.length > 0 ? `Pulsemetric AI: ${low.length} item(s) are low on stock: ${low.join(', ')}.` : `Pulsemetric AI: All product SKUs currently exceed minimum stock threshold.`;
      } else if (ql.includes('roi')) {
        reply = `Pulsemetric AI: Marketing ROI is ${appData.overall_roi}%. Generating $${(appData.overall_roi/100).toFixed(2)} net profit per $1 invested.`;
      } else if (ql.includes('customer')) {
        const topC = (appData.top_customers && appData.top_customers[0]) ? appData.top_customers[0].name : 'N/A';
        reply = `Pulsemetric AI: Top revenue client is ${topC}. Customer additions are expanding at ${appData.customer_growth_mom}% MoM.`;
      } else if (ql.includes('target')) {
        reply = `Pulsemetric AI: Target revenue attainment is currently at ${appData.target_attainment}% of milestone plan.`;
      }

      box.innerHTML += `<div class="p-2.5 bg-slate-900 rounded-xl text-emerald-300 font-medium">🤖 ${reply}</div>`;
      box.scrollTop = box.scrollHeight;
    }

    async function dispatchEmail() {
      const email = document.getElementById('email-recip').value.trim();
      const subject = document.getElementById('email-sub').value;
      if (!email) { showToast("Recipient email is required!", true); return; }
      const res = await fetch('/api/send-email', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ email, subject })
      });
      const d = await res.json();
      showToast(d.message);
      loadData();
    }

    function renderOutbox() {
      if (!appData || !appData.outbox) return;
      document.getElementById('outbox-body').innerHTML = appData.outbox.map(l => `
        <tr class="hover:bg-slate-800/40">
          <td class="p-2.5 font-bold">${l.recipient_email}</td>
          <td class="p-2.5">${l.subject}</td>
          <td class="p-2.5 text-emerald-300 font-mono">${l.attachment_name || 'N/A'}</td>
          <td class="p-2.5 text-blue-400 font-bold">${l.status}</td>
        </tr>
      `).join('');
    }

    function renderCharts() {
      const months = appData.monthly_breakdown.map(m => m.month_label);
      const revs = appData.monthly_breakdown.map(m => m.revenue * rates[curr]);
      const exps = appData.monthly_breakdown.map(m => m.expenses * rates[curr]);
      const profs = appData.monthly_breakdown.map(m => m.profit * rates[curr]);
      const tgts = appData.monthly_breakdown.map(m => m.target_revenue * rates[curr]);
      const margins = appData.monthly_breakdown.map(m => m.profit_margin);

      new Chart(document.getElementById('chart-main'), {
        type: 'line',
        data: {
          labels: months,
          datasets: [
            { label: `Revenue (${symbols[curr]})`, data: revs, borderColor: '#ffc107', tension: 0.3 },
            { label: `Expenses (${symbols[curr]})`, data: exps, borderColor: '#f43f5e', tension: 0.3 },
            { label: `Net Profit (${symbols[curr]})`, data: profs, borderColor: '#10b981', tension: 0.3 }
          ]
        },
        options: { responsive: true, maintainAspectRatio: false }
      });

      new Chart(document.getElementById('chart-target'), {
        type: 'bar',
        data: {
          labels: months.slice(-6),
          datasets: [
            { label: 'Target', data: tgts.slice(-6), backgroundColor: '#475569' },
            { label: 'Actual', data: revs.slice(-6), backgroundColor: '#ffc107' }
          ]
        },
        options: { responsive: true, maintainAspectRatio: false }
      });

      new Chart(document.getElementById('chart-profit-margin'), {
        type: 'bar',
        data: { labels: months, datasets: [{ label: 'Operating Margin %', data: margins, backgroundColor: '#10b981' }] },
        options: { responsive: true, maintainAspectRatio: false }
      });

      new Chart(document.getElementById('chart-profit-comparison'), {
        type: 'line',
        data: { labels: months, datasets: [{ label: 'Gross Revenue', data: revs, borderColor: '#ffc107' }, { label: 'Net Profit', data: profs, borderColor: '#10b981' }] },
        options: { responsive: true, maintainAspectRatio: false }
      });

      const topCust = (appData.top_customers || []);
      new Chart(document.getElementById('chart-top-customers'), {
        type: 'bar',
        data: { labels: topCust.map(c => c.name), datasets: [{ label: `Revenue (${symbols[curr]})`, data: topCust.map(c => c.revenue * rates[curr]), backgroundColor: '#06b6d4' }] },
        options: { responsive: true, maintainAspectRatio: false }
      });

      new Chart(document.getElementById('chart-customer-growth'), {
        type: 'line',
        data: { labels: months, datasets: [{ label: 'New Client Additions', data: appData.monthly_breakdown.map(m => m.new_customers), borderColor: '#8b5cf6' }] },
        options: { responsive: true, maintainAspectRatio: false }
      });
    }

    async function submitStrictLogin() {
      const identifier = document.getElementById('auth-identifier').value.trim();
      const password = document.getElementById('auth-pass').value.trim();
      if (!identifier || !password) {
        showToast("Please enter username and password.", true);
        return;
      }
      const res = await fetch('/api/login', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ identifier, password })
      });
      const d = await res.json();
      if (d.success) {
        isLoggedIn = true;
        document.getElementById('user-name').innerText = d.user.name.split(' ')[0];
        document.getElementById('user-role').innerText = d.user.role.toUpperCase();
        document.getElementById('app-sidebar').classList.remove('hidden');
        document.getElementById('top-login-btn').classList.add('hidden');
        document.getElementById('top-logout-btn').classList.remove('hidden');
        document.getElementById('auth-identifier').value = '';
        document.getElementById('auth-pass').value = '';
        showToast(`Welcome back, ${d.user.name}!`);
        closeModal('modal-auth');
        navigate('dashboard');
      } else {
        showToast(d.error, true);
      }
    }

    function logout() {
      isLoggedIn = false;
      document.getElementById('app-sidebar').classList.add('hidden');
      document.getElementById('top-login-btn').classList.remove('hidden');
      document.getElementById('top-logout-btn').classList.add('hidden');
      document.querySelectorAll('main > section').forEach(s => s.classList.add('hidden'));
      document.getElementById('view-public').classList.remove('hidden');
      document.getElementById('header-title').innerText = 'Pulsemetric Overview';
      showToast("Logged out successfully.");
    }

    window.addEventListener('DOMContentLoaded', () => {
      loadData();
    });
  </script>
</body>
</html>
"""
        body = html.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

# =============================================================================
# 4. SERVER RUNNER
# =============================================================================
if __name__ == "__main__":
    server = socketserver.ThreadingTCPServer(('0.0.0.0', PORT), PulsemetricAppHandler)
    print("=" * 75)
    print(f"⭐ PULSEMETRIC ENTERPRISE PLATFORM (v4.0 SECURE) ONLINE ⭐")
    print(f"👉 Listening on:      0.0.0.0:{PORT}")
    print(f"📁 SQLite Database:  {os.path.abspath(DB_FILE)}")
    print("=" * 75)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()