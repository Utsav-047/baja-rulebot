import os
import sys

# Ensure backend directory is in sys.path so modules like pdf_reader, chatbot, database resolve cleanly
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import io
import time
import random
import string
import smtplib
import requests
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))
load_dotenv()
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import jwt
from datetime import datetime, timedelta, timezone
from pydantic import BaseModel
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Header, Depends, Request
import json
import logging
from logging.handlers import RotatingFileHandler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pdfplumber import open as pdf_open

from pdf_reader import extract_text_from_pdf
from chatbot import get_answer, get_checklist_items
from database import (
    init_db,
    save_feedback,
    get_chat_history,
    register_user,
    login_user,
    get_all_users,
    get_all_chats,
    save_rulebook_record,
    get_global_rulebook,
    get_user_rulebook,
    save_chunks,
    save_chunks_to_chroma,
    get_all_chunks_text,
    save_checklist,
    get_checklist,
    delete_checklist,
    save_otp,
    verify_otp,
    reset_password,
    email_exists,
    save_audit_log,
    get_audit_logs
)

app = FastAPI(
    title="BAJA RuleBot API",
    description="Role-based AI Technical Assistant & Compliance Engine for BAJA SAEINDIA",
    version="2.0.0"
)

# Enable CORS for local and deployed frontend clients
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Ensure uploads directory exists
os.makedirs("uploads", exist_ok=True)
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")

# Resolve and mount frontend static directory (for unified single-domain deployment)
frontend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "frontend"))
if not os.path.exists(frontend_dir):
    frontend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "frontend"))

if os.path.exists(frontend_dir):
    app.mount("/app", StaticFiles(directory=frontend_dir, html=True), name="frontend")

BUNDLED_RULEBOOK = os.path.join(BACKEND_DIR, "BAJA SAEINDIA RULBOOK 2026_Rev01_00_1762695140.pdf")

rulebook_text = ""
rulebook_filename = ""
otp_cooldown = {}



# ==============================================================================
# Security & JWT Token Management
# ==============================================================================

JWT_SECRET = os.getenv("JWT_SECRET", "baja_saeindia_rulebot_jwt_secret_2026")
JWT_ALGORITHM = "HS256"
JWT_EXPIRATION_HOURS = 72

def create_access_token(user_id: int, name: str, email: str, role: str, is_admin: int) -> str:
    """Generate a signed JWT token containing user identity and admin claims."""
    payload = {
        "sub": str(user_id),
        "user_id": user_id,
        "name": name,
        "email": email,
        "role": role,
        "is_admin": int(is_admin),
        "exp": datetime.now(timezone.utc) + timedelta(hours=JWT_EXPIRATION_HOURS)
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> dict:
    """Decode and validate a JWT access token."""
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token has expired. Please log in again.")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid authorization token.")


def get_current_user(authorization: str = Header(None)) -> dict:
    """FastAPI dependency to extract and verify the current authenticated user."""
    if not authorization:
        raise HTTPException(status_code=401, detail="Authentication credentials were not provided.")
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(status_code=401, detail="Invalid token format. Expected 'Bearer <token>'.")
    return decode_access_token(parts[1])


def require_admin(authorization: str = Header(None)) -> dict:
    """FastAPI dependency to enforce administrator privileges."""
    user_payload = get_current_user(authorization)
    if not user_payload.get("is_admin"):
        raise HTTPException(status_code=403, detail="Forbidden: Administrator privileges required.")
    return user_payload


def chunk_text(text: str, chunk_size: int = 500, overlap: int = 75) -> list:
    """
    Split text into chunks with a sliding word window and overlap to preserve
    technical context, rule headings, and table data across chunk boundaries.
    """
    words = text.split()
    if not words:
        return []
    if len(words) <= chunk_size:
        return [" ".join(words)]

    chunks = []
    step = max(1, chunk_size - overlap)
    for i in range(0, len(words), step):
        chunk = " ".join(words[i:i + chunk_size])
        chunks.append(chunk)
        if i + chunk_size >= len(words):
            break
    return chunks

# ==============================================================================
# Pydantic Schemas
# ==============================================================================

class ChatRequest(BaseModel):
    question: str
    role: str = "Team Member"
    user_id: int = 0

class FeedbackRequest(BaseModel):
    chat_id: int
    feedback: str

class RegisterRequest(BaseModel):
    name: str
    email: str
    password: str
    role: str = "Team Member"
    team: str = "BAJA Racing"

class LoginRequest(BaseModel):
    email: str
    password: str

class SendOTPRequest(BaseModel):
    email: str

class VerifyOTPRequest(BaseModel):
    email: str
    otp: str

class ResetPasswordRequest(BaseModel):
    email: str
    otp: str
    new_password: str

class ChecklistSaveRequest(BaseModel):
    user_id: int
    category: str
    items: list

class ChecklistGenerateRequest(BaseModel):
    category: str
    role: str = "Team Member"



# ==============================================================================
# CERT-In / Indian IT Act Regulatory Security Audit Logging
# ==============================================================================

os.makedirs("logs", exist_ok=True)
audit_logger = logging.getLogger("certin_audit")
audit_logger.setLevel(logging.INFO)
if not audit_logger.handlers:
    file_handler = RotatingFileHandler(
        "logs/certin_audit.log",
        maxBytes=10 * 1024 * 1024,  # 10 MB per log segment
        backupCount=5,
        encoding="utf-8"
    )
    formatter = logging.Formatter('{"timestamp":"%(asctime)s", %(message)s}')
    file_handler.setFormatter(formatter)
    audit_logger.addHandler(file_handler)


def log_audit_event(request: Request, action: str, status_code: int, user_id=None, duration_ms: float = 0.0):
    """
    Record audit event to both persistent file log and relational database
    in strict compliance with Indian CERT-In guidelines.
    """
    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        client_ip = forwarded_for.split(",")[0].strip()
    else:
        client_ip = request.client.host if request.client else "unknown"

    user_agent = request.headers.get("user-agent", "unknown")
    path = request.url.path
    method = request.method

    # 1. Append to rotating audit file
    try:
        log_json = json.dumps({
            "ip": client_ip,
            "user_id": user_id,
            "method": method,
            "endpoint": path,
            "action": action,
            "status_code": status_code,
            "latency_ms": duration_ms,
            "user_agent": user_agent[:200]
        })
        audit_logger.info(f'"event":{log_json}')
    except Exception:
        pass

    # 2. Persist to relational database
    try:
        save_audit_log(user_id, client_ip, user_agent, method, path, action, status_code, duration_ms)
    except Exception:
        pass


@app.middleware("http")
async def audit_log_middleware(request: Request, call_next):
    """
    Global intermediary audit logging middleware enforcing digital trail compliance.
    """
    start_time = time.time()

    # Skip heavy static files
    if request.url.path.startswith("/uploads") or request.url.path == "/favicon.ico":
        return await call_next(request)

    response = await call_next(request)
    duration_ms = round((time.time() - start_time) * 1000, 2)

    path = request.url.path
    method = request.method

    # Derive human-readable compliance action
    action = f"{method}:{path}"
    if path == "/login":
        action = "USER_LOGIN_SUCCESS" if response.status_code == 200 else "USER_LOGIN_FAILED"
    elif path == "/register":
        action = "USER_REGISTRATION"
    elif path == "/chat":
        action = "COMPLIANCE_QUERY"
    elif path == "/checklist/generate":
        action = "CHECKLIST_GENERATE"
    elif path.startswith("/admin/"):
        action = "ADMIN_ACCESS"

    # Attempt to resolve user_id from JWT token
    user_id = None
    auth_header = request.headers.get("authorization")
    if auth_header and auth_header.lower().startswith("bearer "):
        try:
            token_data = decode_access_token(auth_header.split()[1])
            user_id = token_data.get("user_id")
        except Exception:
            pass

    log_audit_event(request, action, response.status_code, user_id=user_id, duration_ms=duration_ms)
    return response

# ==============================================================================
# Startup Event
# ==============================================================================

def _ensure_global_rulebook_loaded():
    """
    Load the global rulebook from DB chunks, uploaded disk file, or bundled repo PDF.
    Guarantees the official BAJA rulebook is available even after ephemeral disk resets.
    """
    global rulebook_text, rulebook_filename
    if rulebook_text:
        return

    # 1. Database global chunks
    try:
        db_text = get_all_chunks_text(user_id=None)
        if db_text:
            rulebook_text = db_text
            res = get_global_rulebook()
            rulebook_filename = res[0] if res else "BAJA_SAEINDIA_RULEBOOK_2026.pdf"
            print(f"✅ Auto-loaded rulebook from database: {rulebook_filename} ({len(rulebook_text.split())} words)")
            return
    except Exception as e:
        print(f"Database chunks check notice: {e}")

    # 2. Uploaded disk file or bundled official PDF fallback
    candidate_paths = []
    try:
        res = get_global_rulebook()
        if res:
            candidate_paths.append((res[0], res[1]))
    except Exception as e:
        print(f"Global rulebook lookup notice: {e}")

    if os.path.exists(BUNDLED_RULEBOOK):
        candidate_paths.append((os.path.basename(BUNDLED_RULEBOOK), BUNDLED_RULEBOOK))

    for fname, fpath in candidate_paths:
        if fpath and os.path.exists(fpath):
            try:
                with open(fpath, "rb") as f:
                    extracted = extract_text_from_pdf(f)
                if extracted and extracted.strip():
                    rulebook_text = extracted
                    rulebook_filename = fname
                    chunks = chunk_text(extracted, chunk_size=500, overlap=75)
                    save_chunks(chunks, user_id=None)
                    save_chunks_to_chroma(chunks)
                    print(f"✅ Restored global rulebook from disk: {fname} ({len(chunks)} chunks)")
                    return
            except Exception as e:
                print(f"Rulebook file load notice ({fpath}): {e}")


@app.on_event("startup")
async def startup_handler():
    print("🚀 Initializing BAJA RuleBot Backend...")
    init_db()
    _ensure_global_rulebook_loaded()


# ==============================================================================
# Health & Status Endpoints
# ==============================================================================

@app.get("/")
def root(request: Request):
    accept = request.headers.get("accept", "")
    if "text/html" in accept and os.path.exists(frontend_dir):
        return RedirectResponse(url="/app/index.html")
    return {
        "name": "BAJA RuleBot API",
        "status": "online",
        "version": "2.0.0",
        "docs": "/docs",
        "web_ui": "/app/index.html" if os.path.exists(frontend_dir) else None,
        "rulebook_loaded": bool(rulebook_text),
        "active_rulebook": rulebook_filename or None
    }

@app.get("/health")
def health():
    return {
        "status": "healthy",
        "rulebook_loaded": bool(rulebook_text),
        "rulebook_name": rulebook_filename
    }


# ==============================================================================
# Authentication & User Management
# ==============================================================================

@app.post("/register")
def register(request: RegisterRequest):
    user_id = register_user(
        request.name, request.email,
        request.password, request.role, request.team
    )
    if user_id:
        token = create_access_token(user_id, request.name, request.email, request.role, 0)
        return {"message": "Registration successful!", "user_id": user_id, "token": token}
    return JSONResponse(status_code=400, content={"error": "Email already exists or invalid data!"})

@app.post("/login")
def login(request: LoginRequest):
    user = login_user(request.email, request.password)
    if user:
        user_id, name, role, team, is_admin = user
        token = create_access_token(user_id, name, request.email, role, is_admin)
        return {
            "message": "Login successful!",
            "token": token,
            "user_id": user_id,
            "name": name,
            "role": role,
            "team": team,
            "is_admin": is_admin
        }
    return JSONResponse(status_code=401, content={"error": "Invalid email or password!"})


# ==============================================================================
# Rulebook Management Endpoints
# ==============================================================================

@app.get("/rulebook/status")
def rulebook_status():
    global rulebook_text, rulebook_filename
    try:
        result = get_global_rulebook()
        if result:
            filename, filepath = result
            if not rulebook_text and os.path.exists(filepath):
                with open(filepath, "rb") as f:
                    rulebook_text = extract_text_from_pdf(f)
                rulebook_filename = filename
            return {
                "filename": filename,
                "is_global": True,
                "loaded": True
            }
    except Exception as e:
        print(f"Status check error: {e}")

    if rulebook_text:
        return {"filename": rulebook_filename, "is_global": False, "loaded": True}

    return {"filename": None, "loaded": False}

@app.get("/global-rulebook")
def get_global():
    result = get_global_rulebook()
    if result:
        return {"filename": result[0], "filepath": result[1], "available": True}
    return {"available": False}

@app.get("/my-rulebook/{user_id}")
def get_my_rulebook(user_id: int):
    result = get_user_rulebook(user_id)
    if result:
        return {"filename": result[0], "filepath": result[1], "available": True}
    return {"available": False}

@app.post("/upload")
async def upload_rulebook(
    file: UploadFile = File(...),
    user_id: int = Form(0),
    is_global: int = Form(0),
    authorization: str = Header(None)
):
    global rulebook_text, rulebook_filename

    owner_id = user_id
    if authorization:
        current_user = get_current_user(authorization)
        owner_id = current_user.get("user_id", user_id)
        if is_global and not current_user.get("is_admin"):
            raise HTTPException(status_code=403, detail="Forbidden: Only administrators can replace the global rulebook.")
    elif is_global:
        raise HTTPException(status_code=401, detail="Unauthorized: Admin login required to upload global rulebook.")
    elif not owner_id or owner_id <= 0:
        raise HTTPException(status_code=401, detail="Please log in to upload a personal rulebook.")

    content = await file.read()
    safe_filename = os.path.basename(file.filename or "rulebook.pdf").replace(" ", "_").replace("(", "").replace(")", "")
    if is_global:
        safe_filename = "global_" + safe_filename
    else:
        safe_filename = f"user_{owner_id}_" + safe_filename
    filepath = os.path.join("uploads", safe_filename)

    with open(filepath, "wb") as f:
        f.write(content)

    text = extract_text_from_pdf(content)
    if not text or not text.strip():
        raise HTTPException(status_code=400, detail="Could not extract readable text from the uploaded PDF.")

    word_count = len(text.split())
    chunks = chunk_text(text, chunk_size=500, overlap=75)

    if is_global:
        rulebook_text = text
        rulebook_filename = safe_filename
        save_chunks(chunks, user_id=None)
        save_chunks_to_chroma(chunks)
        save_rulebook_record(None, safe_filename, filepath, is_global=1)
    else:
        # Store personal upload isolated to owner_id without modifying global BAJA rulebook
        save_chunks(chunks, user_id=owner_id)
        save_rulebook_record(owner_id, safe_filename, filepath, is_global=0)

    return {
        "message": "Rulebook uploaded and indexed successfully!",
        "words_extracted": word_count,
        "chunks_created": len(chunks),
        "filename": safe_filename,
        "is_global": is_global
    }

@app.post("/admin/upload-global")
async def admin_upload_global(
    file: UploadFile = File(...),
    user_id: int = Form(0),
    current_user: dict = Depends(require_admin)
):
    global rulebook_text, rulebook_filename

    content = await file.read()
    safe_filename = "global_" + os.path.basename(file.filename or "rulebook.pdf").replace(" ", "_").replace("(", "").replace(")", "")
    filepath = os.path.join("uploads", safe_filename)

    with open(filepath, "wb") as f:
        f.write(content)

    text = extract_text_from_pdf(content)
    if not text or not text.strip():
        raise HTTPException(status_code=400, detail="Could not extract readable text from the uploaded PDF.")

    rulebook_text = text
    rulebook_filename = safe_filename
    word_count = len(text.split())

    chunks = chunk_text(text, chunk_size=500, overlap=75)
    save_chunks(chunks, user_id=None)
    save_chunks_to_chroma(chunks)
    save_rulebook_record(None, safe_filename, filepath, is_global=1)

    return {
        "message": "Global rulebook uploaded successfully!",
        "words_extracted": word_count,
        "chunks_created": len(chunks),
        "filename": safe_filename
    }

@app.post("/load-rulebook")
async def load_rulebook():
    global rulebook_text, rulebook_filename
    try:
        rulebook_text = ""
        _ensure_global_rulebook_loaded()
        if rulebook_text:
            return {"message": "Rulebook loaded!", "filename": rulebook_filename, "loaded": True}
        return {"message": "No global rulebook found", "loaded": False}
    except Exception as e:
        return {"message": str(e), "loaded": False}


# ==============================================================================
# Chat & Feedback Endpoints
# ==============================================================================

@app.post("/chat")
async def chat(request: ChatRequest):
    _ensure_global_rulebook_loaded()
    user_context_text = get_all_chunks_text(user_id=request.user_id) or rulebook_text

    if not user_context_text:
        return JSONResponse(
            status_code=400,
            content={"error": "Please upload a rulebook first or contact administrator."}
        )

    answer = get_answer(request.question, user_context_text, request.role, user_id=request.user_id)

    chat_id = 0
    if request.user_id > 0:
        try:
            from database import save_chat_history
            chat_id = save_chat_history(request.user_id, request.question, answer)
        except Exception as err:
            print(f"Save chat history notice: {err}")

    return {"answer": answer, "chat_id": chat_id}

@app.post("/feedback")
def feedback(request: FeedbackRequest):
    save_feedback(request.chat_id, request.feedback)
    return {"message": "Feedback saved successfully!"}

@app.get("/history/{user_id}")
def history(user_id: int, authorization: str = Header(None)):
    if authorization:
        current_user = get_current_user(authorization)
        if current_user.get("user_id") != user_id and not current_user.get("is_admin"):
            raise HTTPException(status_code=403, detail="Forbidden: You cannot access another user's history.")
    chats = get_chat_history(user_id)
    return [
        {
            "id": c[0],
            "question": c[1],
            "answer": c[2],
            "feedback": c[3],
            "created_at": str(c[4])
        }
        for c in chats
    ]


# ==============================================================================
# Checklist Endpoints
# ==============================================================================

@app.post("/checklist/generate")
def checklist_generate(request: ChecklistGenerateRequest):
    _ensure_global_rulebook_loaded()
    user_context_text = get_all_chunks_text(user_id=request.user_id) or rulebook_text

    if not user_context_text:
        return JSONResponse(
            status_code=400,
            content={"error": "Please upload a rulebook first!"}
        )

    items_text = get_checklist_items(request.category, user_context_text, request.role, user_id=request.user_id)
    return {"items": items_text}

@app.post("/checklist/save")
def checklist_save(request: ChecklistSaveRequest):
    save_checklist(request.user_id, request.category, request.items)
    return {"message": "Checklist saved successfully!"}

@app.get("/checklist/{user_id}/{category}")
def checklist_get(user_id: int, category: str, authorization: str = Header(None)):
    if authorization:
        current_user = get_current_user(authorization)
        if current_user.get("user_id") != user_id and not current_user.get("is_admin"):
            raise HTTPException(status_code=403, detail="Forbidden: You cannot access another user's checklist.")
    items, updated_at = get_checklist(user_id, category)
    if items is not None:
        return {"found": True, "items": items, "updated_at": str(updated_at)}
    return {"found": False, "items": []}

@app.delete("/checklist/{user_id}/{category}")
def checklist_delete(user_id: int, category: str, authorization: str = Header(None)):
    if authorization:
        current_user = get_current_user(authorization)
        if current_user.get("user_id") != user_id and not current_user.get("is_admin"):
            raise HTTPException(status_code=403, detail="Forbidden: You cannot delete another user's checklist.")
    deleted = delete_checklist(user_id, category)
    return {"deleted": deleted}


# ==============================================================================
# Admin Endpoints
# ==============================================================================

@app.get("/admin/users")
def admin_users(current_user: dict = Depends(require_admin)):
    users = get_all_users()
    return [
        {
            "id": u[0],
            "name": u[1],
            "email": u[2],
            "role": u[3],
            "team": u[4],
            "created_at": str(u[5])
        }
        for u in users
    ]

@app.get("/admin/chats")
def admin_chats(current_user: dict = Depends(require_admin)):
    chats = get_all_chats()
    return [
        {
            "id": c[0],
            "user_id": c[1],
            "user_name": c[2],
            "user_email": c[3],
            "user_role": c[4],
            "user_team": c[5],
            "question": c[6],
            "answer": c[7],
            "feedback": c[8],
            "created_at": str(c[9])
        }
        for c in chats
    ]

@app.get("/admin/audit-logs")
def admin_audit_logs(limit: int = 100, current_user: dict = Depends(require_admin)):
    """
    Retrieve CERT-In compliance audit logs (admin only).
    """
    logs = get_audit_logs(limit=limit)
    return [
        {
            "id": l[0],
            "user_id": l[1],
            "user_name": l[2],
            "user_email": l[3],
            "ip_address": l[4],
            "method": l[5],
            "endpoint": l[6],
            "action": l[7],
            "status_code": l[8],
            "execution_time_ms": l[9],
            "created_at": str(l[10])
        }
        for l in logs
    ]


# ==============================================================================
# OTP Password Recovery Flow
# ==============================================================================

def _build_otp_email_html(otp: str) -> str:
    """Build the styled HTML body for the 6-digit password reset OTP email."""
    return f"""
    <html>
    <body style="font-family:Inter,-apple-system,sans-serif; background:#f8fafc; padding:40px;">
      <div style="max-width:480px; margin:0 auto; background:white; 
                  border-radius:16px; padding:40px; box-shadow:0 4px 24px rgba(0,0,0,0.08);">
        <div style="text-align:center; margin-bottom:32px;">
          <div style="background:#f97316; color:white; font-weight:800; 
                      padding:8px 16px; border-radius:8px; display:inline-block; 
                      font-size:18px;">BAJA</div>
          <span style="font-size:20px; font-weight:700; color:#0f172a; margin-left:8px;">
            RuleBot</span>
        </div>
        <h2 style="color:#0f172a; font-size:24px; margin-bottom:8px;">
          Password Reset Request</h2>
        <p style="color:#64748b; margin-bottom:32px;">
          Use the OTP code below to reset your password. Valid for 10 minutes.</p>
        <div style="background:#eff4ff; border:2px dashed #004183; border-radius:12px; 
                    padding:24px; text-align:center; margin-bottom:32px;">
          <p style="color:#64748b; font-size:13px; margin-bottom:8px;">Your Verification Code</p>
          <div style="font-size:40px; font-weight:900; color:#004183; 
                      letter-spacing:8px;">{otp}</div>
        </div>
        <p style="color:#94a3b8; font-size:13px; text-align:center;">
          If you did not request this password reset, you can safely ignore this email.</p>
      </div>
    </body>
    </html>
    """


def _send_via_smtp(sender: str, password: str, recipient: str, subject: str, html: str):
    """Send email over Gmail SMTP (port 465 SSL with port 587 STARTTLS fallback)."""
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    msg.attach(MIMEText(html, "html"))

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=10) as server:
            server.login(sender, password)
            server.sendmail(sender, recipient, msg.as_string())
            return
    except (OSError, TimeoutError) as ssl_err:
        try:
            with smtplib.SMTP("smtp.gmail.com", 587, timeout=10) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(sender, password)
                server.sendmail(sender, recipient, msg.as_string())
                return
        except (OSError, TimeoutError):
            raise RuntimeError(
                "SMTP connection blocked or timed out (cloud free tiers like Render block outbound ports 465/587). "
                "Set BREVO_API_KEY, RESEND_API_KEY, or EMAIL_WEBHOOK_URL in Render Environment Variables to send via HTTPS."
            ) from ssl_err


def send_otp_email(email: str, otp: str):
    """
    Deliver OTP via HTTPS Email API (Brevo, Resend, or Webhook — Render Free Tier compatible)
    with automatic fallback to Gmail SMTP (for local or paid cloud environments).
    """
    subject = "BAJA RuleBot - Password Reset OTP"
    html = _build_otp_email_html(otp)
    sender = (os.getenv("SENDER_EMAIL") or os.getenv("EMAIL") or "").strip()

    # 1. Brevo HTTP API (Port 443 HTTPS — works on Render Free Tier)
    brevo_key = (os.getenv("BREVO_API_KEY") or "").strip()
    if brevo_key:
        if not sender:
            raise ValueError("SENDER_EMAIL or EMAIL must be set in environment to send via Brevo.")
        resp = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={"api-key": brevo_key, "Content-Type": "application/json", "Accept": "application/json"},
            json={
                "sender": {"name": "BAJA RuleBot", "email": sender},
                "to": [{"email": email}],
                "subject": subject,
                "htmlContent": html
            },
            timeout=10
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Brevo API error ({resp.status_code}): {resp.text}")
        return

    # 2. Resend HTTP API (Port 443 HTTPS — works on Render Free Tier)
    resend_key = (os.getenv("RESEND_API_KEY") or "").strip()
    if resend_key:
        from_addr = f"BAJA RuleBot <{sender}>" if sender else "BAJA RuleBot <onboarding@resend.dev>"
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
            json={"from": from_addr, "to": [email], "subject": subject, "html": html},
            timeout=10
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Resend API error ({resp.status_code}): {resp.text}")
        return

    # 3. Custom HTTPS Webhook (e.g., Google Apps Script Gmail relay — Port 443 HTTPS)
    webhook_url = (os.getenv("EMAIL_WEBHOOK_URL") or "").strip()
    if webhook_url:
        payload = {"to": email, "subject": subject, "html": html, "otp": otp}
        webhook_secret = (os.getenv("EMAIL_WEBHOOK_SECRET") or "").strip()
        if webhook_secret:
            payload["secret"] = webhook_secret
        resp = requests.post(webhook_url, json=payload, timeout=15)
        if resp.status_code >= 400:
            raise RuntimeError(f"Email webhook error ({resp.status_code}): {resp.text}")
        return

    # 4. Gmail SMTP fallback (for local development or paid servers with open SMTP ports)
    password = (os.getenv("EMAIL_PASSWORD") or "").strip()
    if not sender or not password:
        raise ValueError(
            "Email service not configured on server. Add BREVO_API_KEY (recommended for Render Free Tier) "
            "or EMAIL + EMAIL_PASSWORD in Environment Variables."
        )

    _send_via_smtp(sender, password, email, subject, html)


@app.post("/forgot-password/send-otp")
def send_otp_endpoint(request: SendOTPRequest):
    current_time = time.time()
    if request.email in otp_cooldown:
        time_passed = current_time - otp_cooldown[request.email]
        if time_passed < 60:
            remaining = int(60 - time_passed)
            return JSONResponse(
                status_code=429,
                content={"error": f"Please wait {remaining} seconds before requesting another OTP!"}
            )

    if not email_exists(request.email):
        return JSONResponse(
            status_code=404,
            content={"error": "No account registered with this email address."}
        )

    otp = ''.join(random.choices(string.digits, k=6))
    save_otp(request.email, otp)

    try:
        send_otp_email(request.email, otp)
        otp_cooldown[request.email] = current_time
        return {"message": "OTP sent successfully! Please check your email inbox."}
    except Exception as e:
        print(f"Email delivery error: {e}")
        return JSONResponse(
            status_code=500,
            content={"error": f"Failed to send email: {str(e)}"}
        )


@app.post("/forgot-password/verify-otp")
def verify_otp_endpoint(request: VerifyOTPRequest):
    if verify_otp(request.email, request.otp):
        return {"message": "OTP verified successfully!", "verified": True}
    return JSONResponse(
        status_code=400,
        content={"error": "Invalid or expired OTP code!"}
    )


@app.post("/forgot-password/reset")
def reset_password_endpoint(request: ResetPasswordRequest):
    if not verify_otp(request.email, request.otp):
        return JSONResponse(
            status_code=400,
            content={"error": "Invalid or expired OTP!"}
        )
    success = reset_password(request.email, request.new_password)
    if success:
        return {"message": "Password reset successfully! You can now log in."}
    return JSONResponse(
        status_code=400,
        content={"error": "Failed to update password!"}
    )