import os
import sqlite3
import smtplib
import json
from email.mime.text import MIMEText
from datetime import datetime
from functools import wraps

from flask import (
    Flask, request, session, redirect, url_for, render_template,
    g, flash, jsonify, abort
)
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")

DATABASE = os.environ.get("DATABASE_URL", "tariffpilot.db")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")

# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL")
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db


@app.teardown_appcontext
def close_db(exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = sqlite3.connect(DATABASE)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            plan TEXT DEFAULT 'free',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS hts_codes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            description TEXT,
            duty_rate_pct REAL DEFAULT 0,
            special_rates TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            name TEXT NOT NULL,
            hts_code_id INTEGER REFERENCES hts_codes(id),
            fob_usd REAL DEFAULT 0,
            freight_usd REAL DEFAULT 0,
            insurance_usd REAL DEFAULT 0,
            units INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS cost_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL REFERENCES products(id),
            duty_amount REAL,
            mpf REAL,
            hmf REAL,
            total_landed REAL,
            calculated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS tariff_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            hts_code_id INTEGER NOT NULL REFERENCES hts_codes(id),
            old_rate REAL,
            new_rate REAL,
            notified_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    # Seed some common HTS codes for demo purposes
    seed = [
        ("8471.30.0100", "Laptops and portable computers", 0.0, None),
        ("8471.41.0150", "Desktop computers", 0.0, None),
        ("6110.20.2075", "Cotton pullovers and sweatshirts", 16.5, None),
        ("6204.62.4011", "Women's cotton trousers", 16.6, None),
        ("8517.13.0000", "Smartphones", 0.0, None),
        ("9403.20.0080", "Metal furniture", 0.0, None),
        ("8528.72.6400", "LED television receivers", 3.9, None),
        ("6402.91.4060", "Rubber/plastic footwear", 6.0, None),
        ("4202.22.4500", "Leather handbags", 8.0, None),
        ("8473.30.1180", "Computer parts and accessories", 0.0, None),
        ("0901.21.0045", "Roasted coffee, not decaf", 0.0, None),
        ("2204.21.5060", "Wine in containers <= 2L", 6.3, None),
        ("7013.49.2000", "Glassware for table/kitchen", 12.5, None),
        ("9506.62.4040", "Inflatable balls", 0.0, None),
        ("8536.90.4000", "Electrical connectors", 3.9, None),
    ]
    for code, desc, rate, special in seed:
        db.execute(
            "INSERT OR IGNORE INTO hts_codes (code, description, duty_rate_pct, special_rates) VALUES (?,?,?,?)",
            (code, desc, rate, special),
        )
    db.commit()
    db.close()


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in first.", "warning")
            return redirect(url_for("landing"))
        return f(*args, **kwargs)
    return decorated


def current_user():
    if "user_id" not in session:
        return None
    db = get_db()
    return db.execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()


# ---------------------------------------------------------------------------
# Landed cost calculation
# ---------------------------------------------------------------------------

MPF_RATE = 0.003464  # 0.3464%
MPF_MIN = 31.67
MPF_MAX = 614.35
HMF_RATE = 0.00125  # 0.125%

def calc_landed(fob, freight, insurance, duty_rate_pct, units):
    customs_value = fob + freight + insurance
    duty_amount = customs_value * (duty_rate_pct / 100.0)
    mpf = max(MPF_MIN, min(MPF_MAX, customs_value * MPF_RATE))
    hmf = customs_value * HMF_RATE
    total_landed = customs_value + duty_amount + mpf + hmf
    per_unit = total_landed / max(units, 1)
    return {
        "customs_value": round(customs_value, 2),
        "duty_rate_pct": duty_rate_pct,
        "duty_amount": round(duty_amount, 2),
        "mpf": round(mpf, 2),
        "hmf": round(hmf, 2),
        "total_landed": round(total_landed, 2),
        "per_unit": round(per_unit, 2),
    }


# ---------------------------------------------------------------------------
# HTS search helpers
# ---------------------------------------------------------------------------

def search_hts_local(query):
    db = get_db()
    terms = query.lower().split()
    rows = db.execute("SELECT * FROM hts_codes").fetchall()
    scored = []
    for row in rows:
        text = (row["code"] + " " + (row["description"] or "")).lower()
        score = sum(1 for t in terms if t in text)
        if score > 0:
            scored.append((score, row))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [r for _, r in scored[:3]]


def search_hts_ai(query):
    """Call OpenAI API for HTS classification suggestions."""
    if not OPENAI_API_KEY:
        return None
    try:
        import urllib.request
        body = json.dumps({
            "model": "gpt-4o-mini",
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a US customs tariff classification expert. "
                        "Given a product description, return a JSON array of up to 3 objects, "
                        "each with keys: code (HTS 10-digit), description, duty_rate_pct (number). "
                        "Return ONLY the JSON array, no markdown."
                    ),
                },
                {"role": "user", "content": query},
            ],
            "temperature": 0.2,
        }).encode()
        req = urllib.request.Request(
            "https://api.openai.com/v1/chat/completions",
            data=body,
            headers={
                "Authorization": f"Bearer {OPENAI_API_KEY}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
        content = data["choices"][0]["message"]["content"]
        return json.loads(content)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Email helper
# ---------------------------------------------------------------------------

def send_email(to, subject, body_html):
    host = os.environ.get("SMTP_HOST", "")
    user = os.environ.get("SMTP_USER", "")
    pwd = os.environ.get("SMTP_PASS", "")
    from_addr = os.environ.get("FROM_EMAIL", user)
    if not host:
        return False
    msg = MIMEText(body_html, "html")
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to
    try:
        with smtplib.SMTP(host, 587) as s:
            s.starttls()
            s.login(user, pwd)
            s.send_message(msg)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def landing():
    return render_template("index.html", user=current_user())


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "GET":
        return render_template("signup.html")
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    if not email or not password or len(password) < 6:
        flash("Email and password (min 6 chars) required.", "error")
        return render_template("signup.html")
    db = get_db()
    if db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone():
        flash("Email already registered.", "error")
        return render_template("signup.html")
    pw_hash = generate_password_hash(password)
    cur = db.execute("INSERT INTO users (email, password_hash) VALUES (?, ?)", (email, pw_hash))
    db.commit()
    session["user_id"] = cur.lastrowid
    flash("Account created! Welcome to TariffPilot.", "success")
    return redirect(url_for("dashboard"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return render_template("login.html")
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if not user or not check_password_hash(user["password_hash"], password):
        flash("Invalid email or password.", "error")
        return render_template("login.html")
    session["user_id"] = user["id"]
    flash("Logged in!", "success")
    return redirect(url_for("dashboard"))


@app.route("/logout")
def logout():
    session.clear()
    flash("Logged out.", "success")
    return redirect(url_for("landing"))


@app.route("/dashboard")
@login_required
def dashboard():
    db = get_db()
    products = db.execute("""
        SELECT p.*, h.code as hts_code, h.duty_rate_pct, h.description as hts_desc,
               cs.total_landed, cs.duty_amount, cs.mpf, cs.hmf, cs.calculated_at
        FROM products p
        LEFT JOIN hts_codes h ON p.hts_code_id = h.id
        LEFT JOIN cost_snapshots cs ON cs.id = (
            SELECT id FROM cost_snapshots WHERE product_id = p.id ORDER BY calculated_at DESC LIMIT 1
        )
        WHERE p.user_id = ?
        ORDER BY p.updated_at DESC
    """, (session["user_id"],)).fetchall()
    return render_template("dashboard.html", products=products, user=current_user())


@app.route("/hts/search", methods=["POST"])
def hts_search():
    query = request.form.get("query", "").strip()
    if not query:
        return "<p class='text-gray-400'>Type a product description to search.</p>"
    local_results = search_hts_local(query)
    ai_results = search_hts_ai(query)
    # Merge AI results into DB if new
    if ai_results:
        db = get_db()
        for item in ai_results:
            code = item.get("code", "")
            if code:
                db.execute(
                    "INSERT OR IGNORE INTO hts_codes (code, description, duty_rate_pct) VALUES (?,?,?)",
                    (code, item.get("description", ""), item.get("duty_rate_pct", 0)),
                )
        db.commit()
    return render_template("partials/hts_results.html", local_results=local_results, ai_results=ai_results)


@app.route("/calc", methods=["POST"])
def calc_landed_cost():
    try:
        fob = float(request.form.get("fob", 0))
        freight = float(request.form.get("freight", 0))
        insurance = float(request.form.get("insurance", 0))
        units = int(request.form.get("units", 1))
        duty_rate = float(request.form.get("duty_rate", 0))
    except (ValueError, TypeError):
        return "<p class='text-red-400'>Invalid input values.</p>"
    result = calc_landed(fob, freight, insurance, duty_rate, units)
    return render_template("partials/cost_breakdown.html", r=result)


@app.route("/products", methods=["POST"])
@login_required
def save_product():
    db = get_db()
    name = request.form.get("name", "").strip()
    hts_code = request.form.get("hts_code", "").strip()
    try:
        fob = float(request.form.get("fob", 0))
        freight = float(request.form.get("freight", 0))
        insurance = float(request.form.get("insurance", 0))
        units = int(request.form.get("units", 1))
    except (ValueError, TypeError):
        flash("Invalid values.", "error")
        return redirect(url_for("dashboard"))
    if not name or not hts_code:
        flash("Product name and HTS code are required.", "error")
        return redirect(url_for("dashboard"))
    # Find or create HTS code
    row = db.execute("SELECT * FROM hts_codes WHERE code = ?", (hts_code,)).fetchone()
    if not row:
        duty_rate = float(request.form.get("duty_rate", 0))
        cur = db.execute(
            "INSERT INTO hts_codes (code, description, duty_rate_pct) VALUES (?,?,?)",
            (hts_code, "", duty_rate),
        )
        db.commit()
        hts_code_id = cur.lastrowid
        duty_rate_pct = duty_rate
    else:
        hts_code_id = row["id"]
        duty_rate_pct = row["duty_rate_pct"]
    cur = db.execute(
        "INSERT INTO products (user_id, name, hts_code_id, fob_usd, freight_usd, insurance_usd, units) VALUES (?,?,?,?,?,?,?)",
        (session["user_id"], name, hts_code_id, fob, freight, insurance, units),
    )
    db.commit()
    product_id = cur.lastrowid
    # Calculate and save snapshot
    result = calc_landed(fob, freight, insurance, duty_rate_pct, units)
    db.execute(
        "INSERT INTO cost_snapshots (product_id, duty_amount, mpf, hmf, total_landed) VALUES (?,?,?,?,?)",
        (product_id, result["duty_amount"], result["mpf"], result["hmf"], result["total_landed"]),
    )
    db.commit()
    flash(f"Product '{name}' saved!", "success")
    return redirect(url_for("dashboard"))


@app.route("/products/<int:id>")
@login_required
def product_detail(id):
    db = get_db()
    product = db.execute("""
        SELECT p.*, h.code as hts_code, h.duty_rate_pct, h.description as hts_desc
        FROM products p
        LEFT JOIN hts_codes h ON p.hts_code_id = h.id
        WHERE p.id = ? AND p.user_id = ?
    """, (id, session["user_id"])).fetchone()
    if not product:
        abort(404)
    snapshots = db.execute(
        "SELECT * FROM cost_snapshots WHERE product_id = ? ORDER BY calculated_at DESC",
        (id,),
    ).fetchall()
    return render_template("product_detail.html", product=product, snapshots=snapshots, user=current_user())


@app.route("/products/<int:id>", methods=["DELETE"])
@login_required
def delete_product(id):
    db = get_db()
    product = db.execute("SELECT id FROM products WHERE id = ? AND user_id = ?", (id, session["user_id"])).fetchone()
    if not product:
        abort(404)
    db.execute("DELETE FROM cost_snapshots WHERE product_id = ?", (id,))
    db.execute("DELETE FROM products WHERE id = ?", (id,))
    db.commit()
    return ""


@app.route("/products/<int:id>/recalc", methods=["POST"])
@login_required
def recalc_product(id):
    db = get_db()
    product = db.execute("""
        SELECT p.*, h.duty_rate_pct
        FROM products p
        LEFT JOIN hts_codes h ON p.hts_code_id = h.id
        WHERE p.id = ? AND p.user_id = ?
    """, (id, session["user_id"])).fetchone()
    if not product:
        abort(404)
    result = calc_landed(
        product["fob_usd"], product["freight_usd"], product["insurance_usd"],
        product["duty_rate_pct"], product["units"],
    )
    db.execute(
        "INSERT INTO cost_snapshots (product_id, duty_amount, mpf, hmf, total_landed) VALUES (?,?,?,?,?)",
        (id, result["duty_amount"], result["mpf"], result["hmf"], result["total_landed"]),
    )
    db.commit()
    flash("Cost recalculated.", "success")
    return redirect(url_for("product_detail", id=id))


@app.route("/alerts")
@login_required
def list_alerts():
    db = get_db()
    user = current_user()
    if user["plan"] != "pro":
        flash("Tariff alerts are available on the Pro plan.", "warning")
        return render_template("alerts.html", alerts=[], user=user)
    alerts = db.execute("""
        SELECT ta.*, h.code as hts_code, h.description as hts_desc
        FROM tariff_alerts ta
        JOIN hts_codes h ON ta.hts_code_id = h.id
        WHERE ta.user_id = ?
        ORDER BY ta.notified_at DESC
    """, (session["user_id"],)).fetchall()
    return render_template("alerts.html", alerts=alerts, user=user)


# ---------------------------------------------------------------------------
# Cron-callable: check tariff changes (run weekly via cron/scheduler)
# ---------------------------------------------------------------------------

@app.route("/cron/check-tariffs", methods=["POST"])
def cron_check_tariffs():
    auth = request.headers.get("Authorization", "")
    if auth != f"Bearer {app.secret_key}":
        abort(403)
    db = get_db()
    products = db.execute("""
        SELECT DISTINCT p.user_id, p.hts_code_id, h.code, h.duty_rate_pct, u.email
        FROM products p
        JOIN hts_codes h ON p.hts_code_id = h.id
        JOIN users u ON p.user_id = u.id
        WHERE u.plan = 'pro'
    """).fetchall()
    # In a real system, you'd fetch fresh rates from USITC here.
    # For MVP, this endpoint exists and can be extended.
    return jsonify({"checked": len(products)})


# ---------------------------------------------------------------------------
# Boot
# ---------------------------------------------------------------------------

init_db()

if __name__ == "__main__":
    app.run(debug=True, port=5000)
