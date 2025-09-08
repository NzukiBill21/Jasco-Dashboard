# app.py — upgraded full
import os
import re
import traceback
import imaplib
import email
from email.header import decode_header
import smtplib
import random
from datetime import datetime, timedelta
import time
import json
from email.mime.text import MIMEText
from smtplib import SMTP, SMTPAuthenticationError, SMTPException

from flask import (
    Flask, render_template, request, redirect, url_for, flash, jsonify, abort, Response, stream_with_context,
    current_app, has_app_context
)
from flask_mail import Mail
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from collections import defaultdict
from sqlalchemy import or_, and_, func
from flask_login import (
    LoginManager, login_user, login_required, logout_user, current_user, UserMixin
)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv

# Optional third-party libs (fall back gracefully)
try:
    from bs4 import BeautifulSoup
except Exception:
    BeautifulSoup = None

try:
    import google.generativeai as genai
except Exception:
    genai = None

# --------------
# Config & init
# --------------
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

DB_PATH = os.path.join(BASE_DIR, "support.db")

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("FLASK_SECRET_KEY", "dev-secret-change-me")
app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv("DATABASE_URL", f"sqlite:///{DB_PATH}")
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# Mail / IMAP optional settings
MAIL_SERVER = os.getenv("MAIL_SERVER", "smtp.gmail.com")
MAIL_PORT = int(os.getenv("MAIL_PORT", 587))
MAIL_USERNAME = os.getenv("MAIL_USERNAME")
MAIL_PASSWORD = os.getenv("MAIL_PASSWORD")
MAIL_USE_TLS = os.getenv("MAIL_USE_TLS", "true").lower() in ("1", "true", "yes")

IMAP_SERVER = os.getenv("IMAP_SERVER")
IMAP_PORT = int(os.getenv("IMAP_PORT", 993))
IMAP_USERNAME = os.getenv("IMAP_USERNAME")
IMAP_PASSWORD = os.getenv("IMAP_PASSWORD")

UPLOAD_FOLDER = os.path.join(app.root_path, "static", "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024  # 2MB upload limit
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif"}

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-1.5-flash")
GENERATION_CONFIG = {
    "temperature": float(os.getenv("GEN_TEMP", "0.7")),
    "max_output_tokens": int(os.getenv("GEN_MAX_TOKENS", "500")),
    "top_p": float(os.getenv("GEN_TOP_P", "0.8")),
}

db = SQLAlchemy(app)
migrate = Migrate(app, db)
login_manager = LoginManager(app)
login_manager.login_view = "login"

sched = None  # scheduler instance (set when starting)


# --------------
# Models
# --------------
class User(db.Model, UserMixin):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    role = db.Column(db.String(20), default="customer")  # customer | agent | admin
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # preferences
    theme = db.Column(db.String(20), default="light")
    language = db.Column(db.String(10), default="en")
    auto_refresh = db.Column(db.Boolean, default=True)

    profile_pic = db.Column(db.String(256), nullable=True)  # store path like uploads/...

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)
    


    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "email": self.email,
            "role": self.role,
            "theme": self.theme,
            "language": self.language,
            "auto_refresh": self.auto_refresh,
            "profile_pic": self.profile_pic
        }


class Ticket(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=False)
    priority = db.Column(db.String(20), default="medium")
    status = db.Column(db.String(20), default="open")  # open | in_progress | resolved | escalated
    channel = db.Column(db.String(30), default="web")
    category = db.Column(db.String(50), default="general")
    customer_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    assigned_to = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    email = db.Column(db.String(120), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    first_response_at = db.Column(db.DateTime, nullable=True)
    resolved_at = db.Column(db.DateTime, nullable=True)

    replies = db.relationship("Reply", backref="ticket", cascade="all, delete-orphan", lazy="dynamic")

    def to_dict(self):
        return dict(
            id=self.id,
            title=self.title,
            description=self.description,
            priority=self.priority,
            status=self.status,
            channel=self.channel,
            category=self.category,
            customer_id=self.customer_id,
            assigned_to=self.assigned_to,
            email=self.email,
            created_at=self.created_at,  # keep as datetime
            updated_at=self.updated_at,
            first_response_at=self.first_response_at,
            resolved_at=self.resolved_at,
        )


class Reply(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    ticket_id = db.Column(db.Integer, db.ForeignKey("ticket.id"), nullable=False)
    sender_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    sender_role = db.Column(db.String(20), nullable=False)  # agent|admin|customer|system
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            "id": self.id,
            "ticket_id": self.ticket_id,
            "sender_id": self.sender_id,
            "sender_role": self.sender_role,
            "content": self.content,
            "created_at": self.created_at.isoformat()
        }


class ChatMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    role = db.Column(db.String(20), nullable=False)  # user | assistant | system
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class Workflow(db.Model):
    __tablename__ = "workflow"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    description = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), default="Inactive")  # Inactive | Active | Running | Completed
    trigger_type = db.Column(db.String(50), default="Manual")  # Manual | Scheduled | Event
    owner_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    last_run = db.Column(db.DateTime, nullable=True)
    next_run = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    tasks = db.relationship("WorkflowTask", backref="workflow", cascade="all, delete-orphan", lazy="dynamic")

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "status": self.status,
            "trigger_type": self.trigger_type,
            "owner_id": self.owner_id,
            "last_run": self.last_run.isoformat() if self.last_run else None,
            "next_run": self.next_run.isoformat() if self.next_run else None,
            "tasks": [task.to_dict() for task in self.tasks],
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None
        }

class WorkflowTask(db.Model):
    __tablename__ = "workflow_task"

    id = db.Column(db.Integer, primary_key=True)
    workflow_id = db.Column(db.Integer, db.ForeignKey("workflow.id"), nullable=False)
    name = db.Column(db.String(150), nullable=False)
    description = db.Column(db.Text, nullable=True)
    order = db.Column(db.Integer, default=1)  # execution order
    action_type = db.Column(db.String(50), default="script")  # script | email | api | custom
    status = db.Column(db.String(20), default="Pending")  # Pending | Running | Completed | Failed
    run_at = db.Column(db.DateTime, nullable=True)
    result = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def to_dict(self):
        return {
            "id": self.id,
            "workflow_id": self.workflow_id,
            "name": self.name,
            "description": self.description,
            "order": self.order,
            "action_type": self.action_type,
            "status": self.status,
            "run_at": self.run_at.isoformat() if self.run_at else None,
            "result": self.result,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None
        }


# Small demo/UI helper classes (renamed so they don't shadow models)
class UserMember:
    def __init__(self, id, name, email, role="member", is_active=True):
        self.id = id
        self.name = name
        self.email = email
        self.role = role
        self.is_active = is_active


class UITicket:
    def __init__(self, id, title, owner, priority="medium", status="Open"):
        self.id = id
        self.title = title
        self.owner = owner
        self.priority = priority
        self.status = status


# --------------
# Helpers
# --------------
@login_manager.user_loader
def load_user(user_id):
    try:
        return db.session.get(User, int(user_id))
    except Exception:
        return None


def try_parse_int(v, default=None):
    try:
        if v is None:
            return default
        return int(v)
    except Exception:
        return default


def decode_mime_words(s):
    """Decode MIME-encoded header (handles =?UTF-8?B?...?= style)."""
    if not s:
        return ""
    parts = decode_header(s)
    out = []
    for bytes_part, enc in parts:
        if isinstance(bytes_part, bytes):
            try:
                out.append(bytes_part.decode(enc or "utf-8", errors="ignore"))
            except Exception:
                out.append(bytes_part.decode("utf-8", errors="ignore"))
        else:
            out.append(bytes_part)
    return "".join(out)


def clean_email_body(raw_body: str) -> str:
    """Clean raw email body: strip HTML, normalize newlines, collapse tabs/spaces."""
    if not raw_body:
        return ""
    text = raw_body

    # If HTML, try to strip tags with BeautifulSoup
    if (("<html" in text.lower()) or ("<body" in text.lower())) and BeautifulSoup:
        try:
            soup = BeautifulSoup(text, "html.parser")
            text = soup.get_text(separator="\n")
        except Exception:
            text = re.sub(r"<[^>]+>", " ", text)

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = text.strip(" \n\r\t\"'")
    return text


# --------------
# Gemini wrapper (optional)
# --------------
SYSTEM_PROMPT = """You are Jasco Smart Support assistant. Be concise, helpful and professional.
If the user reports a live outage or voice/network failure, inform them that a ticket has been created.
Do NOT ask for or store sensitive personal data (passwords, PINs, credit card numbers)."""


def ask_gemini(conversation_text):
    if not GEMINI_API_KEY or genai is None:
        return {"ok": False, "error": "GEMINI_API_KEY not set or google.generativeai not available."}
    try:
        if hasattr(genai, "GenerativeModel"):
            model = genai.GenerativeModel(MODEL_NAME)
            resp = model.generate_content(conversation_text, generation_config=GENERATION_CONFIG)
            text = getattr(resp, "text", None)
            if text:
                return {"ok": True, "text": text}
        if hasattr(genai, "generate_text"):
            resp = genai.generate_text(model=MODEL_NAME, prompt=conversation_text, **GENERATION_CONFIG)
            text = getattr(resp, "text", None) or getattr(resp, "output", None) or str(resp)
            return {"ok": True, "text": text}
        if hasattr(genai, "chat"):
            messages = [{"author": "system", "content": SYSTEM_PROMPT}, {"author": "user", "content": conversation_text}]
            resp = genai.chat(model=MODEL_NAME, messages=messages, temperature=GENERATION_CONFIG.get("temperature", 0.7))
            if getattr(resp, "candidates", None):
                first = resp.candidates[0]
                return {"ok": True, "text": getattr(first, "content", str(first))}
            if getattr(resp, "content", None):
                return {"ok": True, "text": str(resp.content)}
        return {"ok": False, "error": "No compatible genai method available."}
    except Exception as e:
        app.logger.exception("ask_gemini error: %s", e)
        return {"ok": False, "error": str(e)}


# --------------
# IMAP -> Tickets ingestion
# --------------
def fetch_support_emails():
    if not IMAP_SERVER or not IMAP_USERNAME or not IMAP_PASSWORD:
        app.logger.info("IMAP not configured; skipping fetch_support_emails.")
        return

    try:
        with app.app_context():
            mail = imaplib.IMAP4_SSL(IMAP_SERVER, IMAP_PORT)
            mail.login(IMAP_USERNAME, IMAP_PASSWORD)
            mail.select("inbox")
            status, msgnums = mail.search(None, 'UNSEEN')
            if status != "OK":
                mail.logout()
                return

            for num in msgnums[0].split():
                status, data = mail.fetch(num, "(RFC822)")
                if status != "OK":
                    continue

                raw = data[0][1]
                msg = email.message_from_bytes(raw)

                raw_subject = msg.get("Subject", "(no subject)")
                subject = decode_mime_words(raw_subject) or "(no subject)"

                from_addr = email.utils.parseaddr(msg.get("From", ""))[1].lower()

                body = ""
                if msg.is_multipart():
                    for part in msg.walk():
                        ctype = part.get_content_type()
                        disp = str(part.get("Content-Disposition") or "").lower()
                        if ctype == "text/plain" and "attachment" not in disp:
                            try:
                                raw_bytes = part.get_payload(decode=True)
                                charset = part.get_content_charset() or "utf-8"
                                body = raw_bytes.decode(charset, errors="ignore") if raw_bytes else ""
                                break
                            except Exception:
                                continue
                    if not body:
                        for part in msg.walk():
                            if part.get_content_type() == "text/html":
                                try:
                                    raw_bytes = part.get_payload(decode=True)
                                    charset = part.get_content_charset() or "utf-8"
                                    body = raw_bytes.decode(charset, errors="ignore") if raw_bytes else ""
                                    break
                                except Exception:
                                    continue
                else:
                    try:
                        raw_bytes = msg.get_payload(decode=True)
                        charset = msg.get_content_charset() or "utf-8"
                        body = raw_bytes.decode(charset, errors="ignore") if raw_bytes else ""
                    except Exception:
                        body = str(msg.get_payload())

                subject = clean_email_body(subject)
                body = clean_email_body(body)

                customer = User.query.filter_by(email=from_addr).first()
                if not customer:
                    customer = User(name=from_addr.split("@")[0], email=from_addr, role="customer")
                    customer.set_password("autogen-temp")
                    db.session.add(customer)
                    db.session.commit()

                t = Ticket(
                    title=subject or "(no subject)",
                    description=body or "--",
                    customer_id=customer.id,
                    status="open",
                    channel="email",
                    email=from_addr
                )
                db.session.add(t)
                db.session.commit()
                app.logger.info("📩 Created ticket from email: %s -> #%s", from_addr, t.id)

            mail.logout()
    except Exception as e:
        app.logger.exception("fetch_support_emails error: %s", e)


# --------------
# Scheduler
# --------------
def auto_escalate_stale_tickets():
    cutoff = datetime.utcnow() - timedelta(days=int(os.getenv("STALE_DAYS", "2")))
    stale = Ticket.query.filter(Ticket.status.in_(["open", "in_progress"]), Ticket.updated_at < cutoff).all()
    changed = 0
    for t in stale:
        t.status = "escalated"
        changed += 1
    if changed:
        db.session.commit()
    return changed


def start_scheduler():
    global sched
    sched = BackgroundScheduler(daemon=True)
    try:
        sched.add_job(auto_escalate_stale_tickets, "interval",
                      minutes=int(os.getenv("ESCALATE_MIN", "30")),
                      id="escalate_job", replace_existing=True)
    except Exception:
        app.logger.exception("Failed to schedule escalation job")

    if IMAP_SERVER and IMAP_USERNAME and IMAP_PASSWORD:
        try:
            poll_minutes = int(os.getenv("IMAP_POLL_MINUTES", "2"))
            sched.add_job(fetch_support_emails, "interval",
                          minutes=poll_minutes, id="email_job", replace_existing=True)
        except Exception:
            app.logger.exception("Failed to schedule IMAP job")
    sched.start()
    return sched


# --------------
# Seed & CLI helpers
# --------------
def ensure_seed_data():
    """
    Seeds the database with initial users and tickets.
    Safe to call from anywhere — it will create an app context if needed.
    """
    if not has_app_context():
        with app.app_context():
            _seed_data()
    else:
        _seed_data()


def _seed_data():
    changed = False

    # Users
    if not User.query.filter_by(email="admin@demo.local").first():
        admin = User(name="Admin", email="admin@demo.local", role="admin")
        admin.set_password("admin123")
        db.session.add(admin)
        changed = True

    if not User.query.filter_by(email="agent@demo.local").first():
        agent = User(name="Agent A", email="agent@demo.local", role="agent")
        agent.set_password("agent123")
        db.session.add(agent)
        changed = True

    if not User.query.filter_by(email="customer@demo.local").first():
        cust = User(name="Customer C", email="customer@demo.local", role="customer")
        cust.set_password("customer123")
        db.session.add(cust)
        changed = True

    # sample tickets if none exist
    if Ticket.query.count() == 0:
        categories = ["network", "billing", "general", "device"]
        statuses = ["open", "in_progress", "resolved", "escalated"]
        for i in range(12):
            t = Ticket(
                title=f"Sample ticket #{i+1}",
                description="Auto-generated sample ticket",
                priority=random.choice(["low", "medium", "high", "urgent"]),
                status=random.choice(statuses),
                channel=random.choice(["web", "email", "chat"]),
                category=random.choice(categories),
                email="customer@demo.local" if i % 3 == 0 else None
            )
            db.session.add(t)
        changed = True

    if changed:
        db.session.commit()


# CLI commands
@app.cli.command("sanitize-tickets")
def sanitize_tickets():
    cleaned = 0
    for t in Ticket.query.all():
        new_title = clean_email_body(t.title)
        new_desc = clean_email_body(t.description)
        if new_title != t.title or new_desc != t.description:
            t.title = new_title
            t.description = new_desc
            cleaned += 1
    if cleaned:
        db.session.commit()
    print(f"Sanitized {cleaned} tickets")


@app.cli.command("init-db")
def init_db():
    db.create_all()
    ensure_seed_data()
    print("Database initialized with seed users and sample tickets.")


@app.cli.command("drop-db")
def drop_db():
    db.drop_all()
    print("Dropped all tables.")


# --------------
# Template context helpers
# --------------
@app.context_processor
def inject_year():
    return {"current_year": datetime.utcnow().year}


# --------------
# Utility: send email (support replies, notifications)
# --------------
def send_support_email(to_addr: str, subject: str, body: str) -> bool:
    """
    Send a simple text email using configured SMTP credentials.
    Returns True on success, False otherwise.
    """
    if not MAIL_USERNAME or not MAIL_PASSWORD:
        app.logger.warning("SMTP credentials missing; skipping send_support_email.")
        return False

    try:
        msg = MIMEText(body)
        msg["From"] = MAIL_USERNAME
        msg["To"] = to_addr
        msg["Subject"] = subject

        server = SMTP(MAIL_SERVER, MAIL_PORT, timeout=30)
        if MAIL_USE_TLS:
            server.starttls()
        server.login(MAIL_USERNAME, MAIL_PASSWORD)
        server.sendmail(MAIL_USERNAME, [to_addr], msg.as_string())
        server.quit()
        return True
    except SMTPAuthenticationError as e:
        app.logger.exception("SMTP auth error: %s", e)
    except SMTPException as e:
        app.logger.exception("SMTP error: %s", e)
    except Exception as e:
        app.logger.exception("send_support_email error: %s", e)
    return False


# --------------
# Routes
# --------------
@app.route("/")
@login_required
def index():
    return redirect(url_for("dashboard"))


@app.route("/dashboard")
@login_required
def dashboard():
    total = Ticket.query.count()
    open_t = Ticket.query.filter(Ticket.status.in_(["open", "in_progress"])).count()
    resolved = Ticket.query.filter_by(status="resolved").count()
    escalated = Ticket.query.filter_by(status="escalated").count()
    fr_times = [(t.first_response_at - t.created_at).total_seconds() / 60 for t in Ticket.query.all() if t.first_response_at]
    avg_first_response_minutes = sum(fr_times) / len(fr_times) if fr_times else None
    return render_template("dashboard.html",
                           total=total,
                           open_t=open_t,
                           resolved=resolved,
                           escalated=escalated,
                           avg_first_response_minutes=avg_first_response_minutes)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email_addr = request.form.get("email", "").strip().lower()
        pwd = request.form.get("password", "")
        user = User.query.filter_by(email=email_addr).first()
        if user and user.check_password(pwd):
            login_user(user)
            flash("Welcome back!", "success")
            return redirect(url_for("dashboard"))
        flash("Invalid credentials", "danger")
    return render_template("login.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email_addr = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        role = request.form.get("role", "customer")
        if User.query.filter_by(email=email_addr).first():
            flash("Email already registered", "warning")
            return redirect(url_for("register"))
        u = User(name=name, email=email_addr, role=role)
        u.set_password(password)
        db.session.add(u)
        db.session.commit()
        flash("Registration successful. Please log in.", "success")
        return redirect(url_for("login"))
    return render_template("register.html")


@app.route("/logout")
@login_required
def logout():
    logout_user()
    flash("Logged out.", "info")
    return redirect(url_for("login"))


@app.route("/tickets")
@login_required
def tickets_page():
    status_filter = request.args.get("status")  # optional

    if current_user.role == "customer":
        tickets_q = Ticket.query.filter(
            or_(
                Ticket.customer_id == current_user.id,
                and_(Ticket.channel == "email", Ticket.email == current_user.email)
            )
        )
    else:
        tickets_q = Ticket.query

    if status_filter:
        tickets_q = tickets_q.filter_by(status=status_filter)

    tickets = tickets_q.order_by(Ticket.created_at.desc()).all()
    tickets_data = [t.to_dict() for t in tickets]
    users_data = [{"id": u.id, "name": u.name, "role": u.role} for u in User.query.all()]
    return render_template("tickets.html", tickets=tickets_data, users=users_data)


@app.route("/api/tickets", methods=["GET", "POST"])
@login_required
def tickets_api():
    def try_parse_int_inner(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    if request.method == "POST":
        data = request.get_json() or {}
        customer_id = (
            current_user.id
            if current_user.role == "customer"
            else try_parse_int_inner(data.get("customer_id"))
        )
        t = Ticket(
            title=(data.get("title", "").strip() or "Support request"),
            description=(data.get("description", "").strip() or "--"),
            priority=data.get("priority", "medium"),
            channel=data.get("channel", "web"),
            category=data.get("category", "general"),
            status=data.get("status", "open"),
            customer_id=customer_id,
            email=data.get("email") if data.get("channel") == "email" else None,
        )
        db.session.add(t)
        db.session.commit()
        return jsonify({"ok": True, "ticket": t.to_dict()}), 201

    # GET request
    page = try_parse_int(request.args.get("page")) or 1
    per_page = try_parse_int(request.args.get("per_page")) or 10
    status_filter = request.args.get("status")
    search_query = (request.args.get("search") or "").strip()
    ticket_id = try_parse_int(request.args.get("id"))

    if ticket_id:
        ticket = Ticket.query.get(ticket_id)
        if ticket:
            return jsonify(ticket.to_dict())
        return jsonify({"error": "Ticket not found"}), 404

    if current_user.role == "customer":
        q = Ticket.query.filter(
            or_(
                Ticket.customer_id == current_user.id,
                and_(Ticket.channel == "email", Ticket.email == current_user.email),
            )
        )
    else:
        q = Ticket.query

    if status_filter:
        q = q.filter(Ticket.status == status_filter)

    if search_query:
        q = q.filter(
            or_(
                Ticket.title.ilike(f"%{search_query}%"),
                Ticket.description.ilike(f"%{search_query}%"),
            )
        )

    total = q.count()
    tickets = q.order_by(Ticket.created_at.desc()).offset((page - 1) * per_page).limit(per_page).all()
    total_pages = (total + per_page - 1) // per_page

    return jsonify({
        "tickets": [t.to_dict() for t in tickets],
        "pagination": {
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": total_pages
        }
    })


@app.route("/api/tickets/<int:ticket_id>", methods=["PATCH", "DELETE"])
@login_required
def ticket_update(ticket_id):
    t = Ticket.query.get_or_404(ticket_id)
    if current_user.role == "customer" and t.customer_id != current_user.id:
        return jsonify({"ok": False, "error": "Forbidden"}), 403

    if request.method == "DELETE":
        if current_user.role not in ("agent", "admin"):
            return jsonify({"ok": False, "error": "Forbidden"}), 403
        db.session.delete(t)
        db.session.commit()
        return jsonify({"ok": True})

    data = request.get_json() or {}
    if not t.first_response_at and data.get("status") in ("in_progress", "resolved", "escalated"):
        t.first_response_at = datetime.utcnow()
    updatable = ("title", "description", "priority", "status", "channel", "category", "assigned_to", "email")
    for field in updatable:
        if field in data:
            val = data[field]
            if field == "assigned_to":
                val = try_parse_int(val)
            setattr(t, field, val)
    if t.status == "resolved" and not t.resolved_at:
        t.resolved_at = datetime.utcnow()
    db.session.commit()
    return jsonify({"ok": True, "ticket": t.to_dict()})


@app.route("/api/tickets/<int:ticket_id>/reply", methods=["POST"])
@login_required
def reply_ticket(ticket_id):
    t = Ticket.query.get_or_404(ticket_id)
    if current_user.role == "customer" and t.customer_id != current_user.id:
        return jsonify({"ok": False, "error": "Forbidden"}), 403

    data = request.get_json() or {}
    reply_text = (data.get("message") or "").strip()
    if not reply_text:
        return jsonify({"ok": False, "error": "empty reply"}), 400

    r = Reply(
        ticket_id=t.id,
        sender_id=current_user.id,
        sender_role=current_user.role or "user",
        content=reply_text
    )
    db.session.add(r)

    email_sent = False
    if t.email and MAIL_USERNAME and MAIL_PASSWORD:
        subject = f"Re: {t.title} (Ticket #{t.id})"
        try:
            email_sent = send_support_email(t.email, subject, reply_text)
        except Exception as e:
            app.logger.warning("Failed to send reply email for ticket %s: %s", t.id, str(e))

    if t.status == "open":
        t.status = "in_progress"
        if not t.first_response_at:
            t.first_response_at = datetime.utcnow()

    db.session.commit()
    return jsonify({"ok": True, "reply": r.to_dict(), "email_sent": email_sent})


def get_latest_tickets():
    # Ensure app context for any caller
    with app.app_context():
        return Ticket.query.order_by(Ticket.created_at.desc()).limit(25).all()


@app.route("/tickets/stream")
@login_required
def tickets_stream():
    def event_stream():
        last_ids = set()
        while True:
            tickets = get_latest_tickets()
            new_tickets = [t for t in tickets if t.id not in last_ids]
            if new_tickets:
                for t in new_tickets:
                    last_ids.add(t.id)
                data = [{
                    'id': t.id,
                    'title': t.title,
                    'description': t.description,
                    'priority': t.priority,
                    'status': t.status,
                    'channel': t.channel,
                    'category': t.category,
                    'created_at': t.created_at.isoformat(),
                    'assigned_to': t.assigned_to
                } for t in new_tickets]
                yield f"data: {json.dumps(data)}\n\n"
            time.sleep(10)
    return Response(event_stream(), mimetype="text/event-stream")


@app.route("/chatbot")
@login_required
def chatbot():
    return render_template("chatbot_gemini.html")


@app.route("/api/chat", methods=["POST"])
@login_required
def api_chat():
    data = request.get_json() or {}
    message = (data.get("message", "") or "").strip()
    if not message:
        return jsonify({"ok": False, "error": "empty message"}), 400

    user_msg = ChatMessage(user_id=current_user.id, role="user", content=message)
    db.session.add(user_msg)
    db.session.commit()

    outage_keywords = ["down", "outage", "no network", "can't call", "cannot call", "voice quality", "call failed", "no internet"]
    ticket_created = False
    ticket_id = None
    if any(k in message.lower() for k in outage_keywords):
        t = Ticket(title="Auto-detected outage reported via chat", description=message,
                   priority="high", channel="chat", category="network", customer_id=current_user.id)
        db.session.add(t)
        db.session.commit()
        ticket_created = True
        ticket_id = t.id

    history = ChatMessage.query.filter_by(user_id=current_user.id).order_by(ChatMessage.created_at.desc()).limit(10).all()
    conversation_context = f"System: {SYSTEM_PROMPT}\n\n"
    for msg in reversed(history[:-1]):
        conversation_context += f"{msg.role.capitalize()}: {msg.content}\n"
    conversation_context += f"User: {message}\n"
    if ticket_created:
        conversation_context += f"System: A support ticket #{ticket_id} has been automatically created for this outage issue.\n"
    conversation_context += "Assistant:"

    res = ask_gemini(conversation_context)
    if not res.get("ok"):
        fallback = res.get("error", "Assistant unavailable.")
        assistant_msg = ChatMessage(user_id=current_user.id, role="assistant", content=fallback)
        db.session.add(assistant_msg)
        db.session.commit()
        return jsonify({"ok": False, "response": fallback, "ticket_created": ticket_created, "ticket_id": ticket_id, "error": res.get("error")}), 500

    assistant_text = (res.get("text", "") or "").strip() or "I couldn't generate a response. Try again."
    assistant_msg = ChatMessage(user_id=current_user.id, role="assistant", content=assistant_text)
    db.session.add(assistant_msg)
    db.session.commit()
    return jsonify({"ok": True, "response": assistant_text, "ticket_created": ticket_created, "ticket_id": ticket_id})


@app.route("/reports")
@login_required
def reports():
    return render_template("reports.html", auto_refresh=current_user.auto_refresh, theme=current_user.theme, language=current_user.language)


@app.route("/api/reports/data")
@login_required
def api_reports_data():
    days = try_parse_int(request.args.get("days"), default=14)
    if days is None or days <= 0:
        days = 14

    now = datetime.utcnow()
    start_date = (now - timedelta(days=days - 1)).date()

    total = Ticket.query.count()
    status_counts_q = db.session.query(Ticket.status, func.count(Ticket.id)).group_by(Ticket.status).all()
    status_map = {s: c for s, c in status_counts_q}
    open_count = status_map.get("open", 0)
    in_progress = status_map.get("in_progress", 0)
    resolved = status_map.get("resolved", 0)
    escalated = status_map.get("escalated", 0)

    priorities = dict(db.session.query(Ticket.priority, func.count(Ticket.id)).group_by(Ticket.priority).all())
    categories = dict(db.session.query(Ticket.category, func.count(Ticket.id)).group_by(Ticket.category).all())

    status_distribution = {
        "Open": open_count,
        "In Progress": in_progress,
        "Resolved": resolved,
        "Escalated": escalated
    }

    daily = dict(db.session.query(func.date(Ticket.created_at), func.count(Ticket.id))
                 .filter(Ticket.created_at >= start_date)
                 .group_by(func.date(Ticket.created_at)).all())

    trend = []
    for i in range(days - 1, -1, -1):
        d = (now - timedelta(days=i)).date()
        trend.append({"date": d.isoformat(), "count": daily.get(d.isoformat(), daily.get(str(d), 0) or daily.get(d, 0) or 0)})

    top_agents_q = (
        db.session.query(Ticket.assigned_to, func.count(Ticket.id).label("cnt"))
        .filter(Ticket.assigned_to.isnot(None))
        .group_by(Ticket.assigned_to)
        .order_by(func.count(Ticket.id).desc())
        .limit(6)
        .all()
    )
    top_agents = []
    for uid, cnt in top_agents_q:
        u = User.query.get(uid)
        top_agents.append({"id": uid, "name": u.name if u else f"User #{uid}", "tickets": cnt})

    fr_q = db.session.query(func.avg(func.julianday(Ticket.first_response_at) - func.julianday(Ticket.created_at))).filter(Ticket.first_response_at.isnot(None)).scalar()
    avg_first_response_minutes = round(fr_q * 24 * 60, 1) if fr_q else None

    res_q = db.session.query(func.avg(func.julianday(Ticket.resolved_at) - func.julianday(Ticket.created_at))).filter(Ticket.resolved_at.isnot(None)).scalar()
    avg_resolution_hours = round(res_q * 24, 2) if res_q else None

    SLA_HOURS = try_parse_int(os.getenv("SLA_HOURS", 48), default=48)
    sla_breaches = Ticket.query.filter(Ticket.resolved_at.isnot(None)).filter(
        func.julianday(Ticket.resolved_at) - func.julianday(Ticket.created_at) > (SLA_HOURS / 24.0)
    ).count()

    urgent_open = Ticket.query.filter_by(priority="urgent").filter(Ticket.status.in_(["open", "in_progress"])).count()

    payload = {
        "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
        "total": total,
        "counts": {"open": open_count, "in_progress": in_progress, "resolved": resolved, "escalated": escalated},
        "by_priority": priorities,
        "by_category": categories,
        "status_distribution": status_distribution,
        "trend": trend,
        "top_agents": top_agents,
        "avg_first_response_minutes": avg_first_response_minutes,
        "avg_resolution_hours": avg_resolution_hours,
        "sla_breaches": sla_breaches,
        "urgent_open": urgent_open,
    }
    return jsonify(payload)

@app.route("/api/analytics/weekly")
@login_required
def analytics_weekly():
    today = datetime.utcnow().date()
    start_of_week = today - timedelta(days=today.weekday())  # Monday
    end_of_week = start_of_week + timedelta(days=6)

    data_counts = defaultdict(lambda: {"opened": 0, "closed": 0, "pending": 0})

    tickets = Ticket.query.filter(
        Ticket.created_at >= start_of_week,
        Ticket.created_at <= end_of_week
    ).all()

    for t in tickets:
        # Ensure created_at is a datetime object
        if isinstance(t.created_at, str):
            try:
                t.created_at = datetime.strptime(t.created_at, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                # fallback if format is different
                t.created_at = datetime.fromisoformat(t.created_at)

        day_label = t.created_at.strftime("%a")
        data_counts[day_label]["opened"] += 1
        if t.status == "closed":
            data_counts[day_label]["closed"] += 1
        elif t.status == "pending":
            data_counts[day_label]["pending"] += 1

    labels = [(start_of_week + timedelta(days=i)).strftime("%a") for i in range(7)]
    opened = [data_counts[d]["opened"] for d in labels]
    closed = [data_counts[d]["closed"] for d in labels]
    pending = [data_counts[d]["pending"] for d in labels]

    response = {
        "labels": labels,
        "datasets": [
            {"label": "Opened", "data": opened},
            {"label": "Closed", "data": closed},
            {"label": "Pending", "data": pending}
        ]
    }
    return jsonify(response)

@app.route("/api/analytics/kpis")
@login_required
def analytics_kpis():
    total_tickets = Ticket.query.count()
    open_tickets = Ticket.query.filter_by(status="open").count()
    closed_tickets = Ticket.query.filter_by(status="closed").count()
    pending_tickets = Ticket.query.filter_by(status="pending").count()

    response = {
        "total_tickets": total_tickets,
        "open_tickets": open_tickets,
        "closed_tickets": closed_tickets,
        "pending_tickets": pending_tickets
    }
    return jsonify(response)


# --------------
# Settings page (fixed & DB-driven)
# --------------
@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings_page():
    tab = request.args.get("tab", "profile")  # default to profile

    # --- Workflows ---
    workflows = [
        {"id": 1, "name": "Client Onboarding", "status": "Active", "description": "Workflow for new clients"},
        {"id": 2, "name": "Invoice Approval", "status": "Inactive", "description": "Invoice approval process"},
        {"id": 3, "name": "Monthly Reporting", "status": "Active", "description": "Auto-generate monthly reports"}
    ]

    # --- Productivity Goals ---
    productivity_goals = [
        {"title": "Daily Standup", "description": "Complete team standup", "progress": 80, "status": "On Track", "status_color": "success"},
        {"title": "Weekly Report", "description": "Submit weekly report by Friday", "progress": 50, "status": "Delayed", "status_color": "warning"}
    ]

    # --- Team Members ---
    try:
        team_members = User.query.all()
    except Exception:
        team_members = [
            {"id": 1, "name": "Alice", "role": "Manager", "email": "alice@example.com", "is_active": True},
            {"id": 2, "name": "Bob", "role": "Agent", "email": "bob@example.com", "is_active": False}
        ]

    # --- Tickets ---
    try:
        raw_tickets = Ticket.query.order_by(Ticket.created_at.desc()).limit(6).all()
        tickets = [t.to_dict() for t in raw_tickets]
    except Exception:
        tickets = [
            {"id": 101, "title": "Login issue", "status": "Open", "priority": "High", "owner": {"name": "Alice"}},
            {"id": 102, "title": "Bug in workflow", "status": "Closed", "priority": "Medium", "owner": {"name": "Bob"}}
        ]

    # --- Channels ---
    channels = [
        {"id": 1, "name": "Email", "description": "Email integration", "enabled": True},
        {"id": 2, "name": "Slack", "description": "Slack notifications", "enabled": False},
        {"id": 3, "name": "Teams", "description": "Microsoft Teams integration", "enabled": True}
    ]

    # --- SLA Stats + Charts ---
    sla_stats = {
        "total_tickets": len(tickets),
        "breached": 1,
        "compliance_percent": 92,
        "avg_resolution": 5
    }
    sla_chart = {"labels": ["Mon", "Tue", "Wed", "Thu", "Fri"], "data": [1, 0, 2, 1, 0]}
    sla_tickets = [
        {"id": 201, "title": "Payment failure", "priority": "High", "priority_color": "danger",
         "owner": {"name": "Alice"}, "status": "Open", "status_color": "warning", "sla_due": "3h"},
        {"id": 202, "title": "Server downtime", "priority": "Urgent", "priority_color": "danger",
         "owner": {"name": "Bob"}, "status": "In Progress", "status_color": "primary", "sla_due": "1h"}
    ]

    # Ensure tab defaults to valid value if invalid query param is given
    valid_tabs = ['profile','team','channels','workflows','productivity','tickets','sla']
    if tab not in valid_tabs:
        tab = 'profile'

    return render_template(
        "settings.html",
        user=current_user,
        active_tab=tab,
        workflows=workflows,
        productivity_goals=productivity_goals,
        team_members=team_members,
        tickets=tickets,
        channel_list=channels,
        sla_stats=sla_stats,
        sla_chart=sla_chart,
        sla_tickets=sla_tickets
    )




# --------------
# Profile picture upload & serving
# --------------
def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


@app.route("/update_profile", methods=["POST"])
@login_required
def update_profile():
    # Grab form fields
    name = request.form.get("name")
    email = request.form.get("email")
    password = request.form.get("password")

    user = current_user

    # Update fields
    if name:
        user.name = name
    if email:
        user.email = email
    if password:
        # Make sure your User model hashes passwords
        user.set_password(password)

    db.session.commit()
    flash("✅ Profile updated successfully!", "success")
    return redirect(url_for("settings_page", tab="profile"))

@app.route("/upload_profile_pic", methods=["POST"])
@login_required
def upload_profile_pic():
    file = request.files.get("profile_pic")
    if file and allowed_file(file.filename):
        filename = secure_filename(f"user_{current_user.id}_" + file.filename)
        filepath = os.path.join(app.config["UPLOAD_FOLDER"], filename)
        file.save(filepath)
        current_user.profile_pic = f"uploads/{filename}"
        db.session.commit()
        flash("✅ Profile picture updated!", "success")
    else:
        flash("❌ Invalid file type. Upload PNG/JPG/GIF under 2MB.", "danger")
    return redirect(url_for("settings_page", tab="profile"))




@app.route("/profile_pic/<int:user_id>")
@login_required
def get_profile_pic(user_id):
    user = User.query.get_or_404(user_id)
    if user.profile_pic:
        return redirect(url_for("static", filename=user.profile_pic))
    return redirect(url_for("static", filename="images/default_avatar.png"))



@app.route('/settings/preferences', methods=['POST'])
@login_required
def update_preferences():
    data = request.form
    # Update preferences (example; adapt to your form names)
    theme = data.get("theme")
    language = data.get("language")
    auto_refresh = data.get("auto_refresh") == "on"
    current_user.theme = theme or current_user.theme
    current_user.language = language or current_user.language
    current_user.auto_refresh = auto_refresh
    db.session.commit()
    flash("Preferences updated!", "success")
    return redirect(url_for('settings_page', tab='profile'))


@app.route("/settings/invite_member", methods=["POST"])
@login_required
def invite_member():
    email_addr = request.form.get("email")
    if not email_addr:
        flash("Email is required!", "danger")
        return redirect(url_for("settings_page", tab="team"))

    # Create a user placeholder (or send invite email)
    if not User.query.filter_by(email=email_addr).first():
        new_user = User(name=email_addr.split("@")[0], email=email_addr, role="agent")
        new_user.set_password("changeme")
        db.session.add(new_user)
        db.session.commit()
    flash(f"Invitation (placeholder) created for {email_addr}", "success")
    return redirect(url_for("settings_page", tab="team"))

@app.route("/workflows/run/<int:wf_id>", methods=["POST"])
@login_required
def run_workflow(wf_id):
    workflow = Workflow.query.get_or_404(wf_id)
    
    if workflow.status != "Active":
        flash("Workflow is inactive and cannot run.", "warning")
        return redirect(url_for("settings_page", tab="workflows"))
    
    # Simulate running tasks
    for task in workflow.tasks.order_by(WorkflowTask.order):
        task.status = "Completed"  # Replace with real automation logic
        db.session.commit()
    
    workflow.last_run = datetime.utcnow()
    db.session.commit()
    flash(f"Workflow '{workflow.name}' ran successfully!", "success")
    return redirect(url_for("settings_page", tab="workflows"))

@app.route("/add_workflow", methods=["POST"])
@login_required
def add_workflow():
    name = request.form.get("name")
    description = request.form.get("description")
    trigger_type = request.form.get("trigger_type", "Manual")
    wf = Workflow(name=name, description=description, trigger_type=trigger_type)
    db.session.add(wf)
    db.session.commit()
    return redirect(url_for("settings_page", tab="workflows"))

@app.route("/edit_workflow/<int:workflow_id>", methods=["POST"])
@login_required
def edit_workflow(workflow_id):
    wf = Workflow.query.get_or_404(workflow_id)
    wf.name = request.form.get("name")
    wf.description = request.form.get("description")
    wf.trigger_type = request.form.get("trigger_type", wf.trigger_type)
    db.session.commit()
    return redirect(url_for("settings_page", tab="workflows"))

@app.route("/api/workflows/<int:workflow_id>/run", methods=["POST"])
@login_required
def run_workflow_api(workflow_id):
    wf = Workflow.query.get_or_404(workflow_id)
    # Logic to execute tasks sequentially...
    wf.status = "Running"
    db.session.commit()
    return jsonify({"message": f"Workflow '{wf.name}' started."})



@app.route("/delete_account", methods=["POST"])
@login_required
def delete_account():
    if current_user.role != "admin":
        flash("❌ Only admins can delete accounts.", "danger")
        return redirect(url_for("settings_page", tab="profile"))

    user_id = current_user.id
    logout_user()
    user = User.query.get(user_id)
    if user:
        db.session.delete(user)
        db.session.commit()
        flash("✅ Account deleted successfully.", "success")
    return redirect(url_for("login"))


# --------------
# Error handlers
# --------------
@app.errorhandler(404)
def not_found(e):
    return render_template("error.html", code=404, msg="Not Found"), 404


@app.errorhandler(403)
def forbidden(e):
    return render_template("error.html", code=403, msg="Forbidden"), 403


@app.errorhandler(500)
def server_error(e):
    return render_template("error.html", code=500, msg="Server Error"), 500


# --------------
# Run
# --------------
if __name__ == "__main__":
    with app.app_context():
        db.create_all()
        ensure_seed_data()
        start_scheduler()

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", 5000)),
        debug=(os.getenv("FLASK_ENV", "development") == "development"),
    )
