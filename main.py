import os
import io
import json
import time
import hashlib
import secrets
import calendar
import subprocess
from datetime import datetime, date, timedelta
from typing import Optional
from urllib.parse import urlparse, unquote

from fastapi import FastAPI, Depends, HTTPException, Header, UploadFile, File
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from fastapi.requests import Request
from pydantic import BaseModel
from sqlalchemy import create_engine, Column, Integer, String, Float, ForeignKey, UniqueConstraint, text, inspect
from sqlalchemy.orm import declarative_base, sessionmaker, Session, relationship
from sqlalchemy.exc import OperationalError
import openpyxl
from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
import holidays

CONFIG_FILE = "/app/config/settings.json"
DEFAULT_DB_URL = os.getenv(
    "DATABASE_URL",
    "mysql+pymysql://workuser:workpassword123@db:3306/worktime_db"
)
DEFAULT_ADMIN_PASS = os.getenv("ADMIN_PASSWORD", "admin123")

def hash_password(password: str, salt: Optional[str] = None) -> str:
    if not salt:
        salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
    return f"{salt}${dk.hex()}"

def verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt, _ = stored_hash.split("$", 1)
        return secrets.compare_digest(hash_password(password, salt), stored_hash)
    except Exception:
        return False

def load_settings() -> dict:
    os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    settings = {
        "database_url": DEFAULT_DB_URL,
        "admin_password_hash": hash_password(DEFAULT_ADMIN_PASS)
    }
    save_settings(settings)
    return settings

def save_settings(settings: dict):
    os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)

app_settings = load_settings()
ACTIVE_SESSIONS = {}

Base = declarative_base()

class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(64), unique=True, index=True, nullable=False)
    full_name = Column(String(120), nullable=False)
    password_hash = Column(String(255), nullable=False)
    hourly_rate = Column(Float, default=160.0, nullable=False)
    is_active = Column(Integer, default=1)
    logs = relationship("WorkLog", back_populates="user", cascade="all, delete-orphan")

class WorkLog(Base):
    __tablename__ = "work_logs"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    date = Column(String(10), index=True, nullable=False)
    entry_type = Column(String(16), default="work", nullable=False)
    start_time = Column(String(5), default="", nullable=False)
    end_time = Column(String(5), default="", nullable=False)
    hours = Column(Float, default=0.0, nullable=False)
    notes = Column(String(255), default="")
    user = relationship("User", back_populates="logs")
    __table_args__ = (UniqueConstraint("user_id", "date", name="uix_user_date"),)

class ShiftPreset(Base):
    __tablename__ = "shift_presets"
    id = Column(Integer, primary_key=True, index=True)
    label = Column(String(64), nullable=False)
    start_time = Column(String(5), nullable=False)
    end_time = Column(String(5), nullable=False)
    sort_order = Column(Integer, default=0)

engine = None
SessionLocal = None

def init_database(db_url: str):
    global engine, SessionLocal
    new_engine = create_engine(db_url, pool_pre_ping=True)
    for attempt in range(15):
        try:
            Base.metadata.create_all(bind=new_engine)
            insp = inspect(new_engine)
            if "work_logs" in insp.get_table_names():
                cols = [c["name"] for c in insp.get_columns("work_logs")]
                if "entry_type" not in cols:
                    with new_engine.begin() as conn:
                        conn.execute(text("ALTER TABLE work_logs ADD COLUMN entry_type VARCHAR(16) NOT NULL DEFAULT 'work'"))
            if "users" in insp.get_table_names():
                ucols = [c["name"] for c in insp.get_columns("users")]
                if "hourly_rate" not in ucols:
                    with new_engine.begin() as conn:
                        conn.execute(text("ALTER TABLE users ADD COLUMN hourly_rate FLOAT NOT NULL DEFAULT 160.0"))
            break
        except OperationalError:
            if attempt == 14:
                raise
            time.sleep(2)
    engine = new_engine
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    db = SessionLocal()
    try:
        if db.query(User).count() == 0:
            default_user = User(
                username="pracownik",
                full_name="Jan Kowalski",
                password_hash=hash_password("pracownik123"),
                hourly_rate=160.0,
                is_active=1
            )
            db.add(default_user)
            db.commit()

        if db.query(ShiftPreset).count() == 0:
            default_presets = [
                ShiftPreset(label="07:00–14:35", start_time="07:00", end_time="14:35", sort_order=1),
                ShiftPreset(label="07:30–14:35", start_time="07:30", end_time="14:35", sort_order=2),
                ShiftPreset(label="08:00–14:35", start_time="08:00", end_time="14:35", sort_order=3),
                ShiftPreset(label="08:00–16:00", start_time="08:00", end_time="16:00", sort_order=4),
                ShiftPreset(label="09:00–17:00", start_time="09:00", end_time="17:00", sort_order=5),
                ShiftPreset(label="07:00–15:00", start_time="07:00", end_time="15:00", sort_order=6),
            ]
            db.add_all(default_presets)
            db.commit()
    finally:
        db.close()

init_database(app_settings["database_url"])

app = FastAPI(title="TimeFlow Pro • MariaDB + Panel Admina")
templates = Jinja2Templates(directory="templates")

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def require_admin(x_admin_token: Optional[str] = Header(None)):
    if not x_admin_token or x_admin_token not in ACTIVE_SESSIONS:
        raise HTTPException(status_code=401, detail="Wymagane logowanie administratora")
    if ACTIVE_SESSIONS[x_admin_token]["role"] != "admin":
        raise HTTPException(status_code=403, detail="Brak uprawnień administratora")
    return ACTIVE_SESSIONS[x_admin_token]

class WorkLogCreate(BaseModel):
    user_id: int
    date: str
    entry_type: str = "work"
    start_time: str = ""
    end_time: str = ""
    notes: str = ""

class CopyWeekRequest(BaseModel):
    user_id: int
    target_date: str
    overwrite: bool = True
    skip_holidays: bool = True

class AdminLoginRequest(BaseModel):
    password: str

class AdminPasswordChange(BaseModel):
    current_password: str
    new_password: str

class DatabaseConfigRequest(BaseModel):
    host: str
    port: int = 3306
    database: str
    username: str
    password: str
    test_only: bool = False

class UserCreateRequest(BaseModel):
    username: str
    full_name: str
    password: str
    hourly_rate: float = 160.0

class UserUpdateRateRequest(BaseModel):
    hourly_rate: float

class UserResetPasswordRequest(BaseModel):
    new_password: str

class ShiftPresetRequest(BaseModel):
    label: str = ""
    start_time: str
    end_time: str
    sort_order: int = 0

def calculate_hours(start_str: str, end_str: str) -> float:
    fmt = "%H:%M"
    t1 = datetime.strptime(start_str, fmt)
    t2 = datetime.strptime(end_str, fmt)
    diff = (t2 - t1).total_seconds() / 3600.0
    if diff < 0:
        diff += 24.0
    return round(diff, 2)

def calculate_duration_minutes(start_str: str, end_str: str) -> int:
    fmt = "%H:%M"
    t1 = datetime.strptime(start_str, fmt)
    t2 = datetime.strptime(end_str, fmt)
    mins = int(round((t2 - t1).total_seconds() / 60.0))
    if mins < 0:
        mins += 24 * 60
    return mins

def parse_db_url(url: str) -> dict:
    parsed = urlparse(url)
    return {
        "host": parsed.hostname or "db",
        "port": parsed.port or 3306,
        "database": (parsed.path or "/worktime_db").lstrip("/"),
        "username": unquote(parsed.username or "workuser"),
        "password": unquote(parsed.password or "")
    }

@app.get("/", response_class=HTMLResponse)
def read_root(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})

@app.get("/api/users/public")
def list_public_users(db: Session = Depends(get_db)):
    users = db.query(User).filter(User.is_active == 1).order_by(User.id).all()
    return [
        {
            "id": u.id,
            "username": u.username,
            "full_name": u.full_name,
            "hourly_rate": u.hourly_rate
        }
        for u in users
    ]

@app.get("/api/presets")
def list_presets(db: Session = Depends(get_db)):
    presets = db.query(ShiftPreset).order_by(ShiftPreset.sort_order, ShiftPreset.id).all()
    return [
        {
            "id": p.id,
            "label": p.label or f"{p.start_time}–{p.end_time}",
            "start_time": p.start_time,
            "end_time": p.end_time,
            "sort_order": p.sort_order
        }
        for p in presets
    ]

@app.get("/api/logs/{user_id}/{year}/{month}")
def get_month_logs(user_id: int, year: int, month: int, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    hourly_rate = user.hourly_rate if user else 160.0

    prefix = f"{year}-{month:02d}-"
    logs = db.query(WorkLog).filter(
        WorkLog.user_id == user_id,
        WorkLog.date.startswith(prefix)
    ).order_by(WorkLog.date).all()

    work_logs = [l for l in logs if (l.entry_type or "work") == "work"]
    leave_logs = [l for l in logs if l.entry_type == "leave"]

    total_hours = round(sum(log.hours for log in work_logs), 2)
    leave_days_count = len(leave_logs)
    leave_hours_equiv = leave_days_count * 8

    pl_holidays = holidays.Poland(years=year)
    num_days = calendar.monthrange(year, month)[1]
    days_info = []
    logs_dict = {log.date: log for log in logs}

    working_days_count = 0
    for day in range(1, num_days + 1):
        d_obj = date(year, month, day)
        date_str = d_obj.strftime("%Y-%m-%d")
        weekday = d_obj.weekday()
        is_weekend = weekday >= 5
        holiday_name = pl_holidays.get(d_obj)
        is_holiday = holiday_name is not None

        if not is_weekend and not is_holiday:
            working_days_count += 1

        log = logs_dict.get(date_str)
        days_info.append({
            "day": day,
            "date": date_str,
            "weekday": weekday,
            "is_weekend": is_weekend,
            "is_holiday": is_holiday,
            "holiday_name": holiday_name,
            "log": {
                "id": log.id,
                "entry_type": log.entry_type or "work",
                "start_time": log.start_time,
                "end_time": log.end_time,
                "hours": log.hours,
                "notes": log.notes
            } if log else None
        })

    return {
        "user_id": user_id,
        "hourly_rate": hourly_rate,
        "year": year,
        "month": month,
        "total_hours": total_hours,
        "leave_days": leave_days_count,
        "leave_hours": leave_hours_equiv,
        "working_days": working_days_count,
        "nominal_hours": working_days_count * 8,
        "logged_days": len(work_logs),
        "days": days_info
    }

@app.post("/api/logs")
def upsert_log(item: WorkLogCreate, db: Session = Depends(get_db)):
    etype = item.entry_type if item.entry_type in ("work", "leave") else "work"
    if etype == "leave":
        start_t = ""
        end_t = ""
        hours = 0.0
    else:
        try:
            hours = calculate_hours(item.start_time, item.end_time)
            start_t = item.start_time
            end_t = item.end_time
        except ValueError:
            raise HTTPException(status_code=400, detail="Nieprawidłowy format godziny (wymagany HH:MM)")

    existing = db.query(WorkLog).filter(WorkLog.user_id == item.user_id, WorkLog.date == item.date).first()
    if existing:
        existing.entry_type = etype
        existing.start_time = start_t
        existing.end_time = end_t
        existing.hours = hours
        existing.notes = item.notes
    else:
        db.add(WorkLog(
            user_id=item.user_id,
            date=item.date,
            entry_type=etype,
            start_time=start_t,
            end_time=end_t,
            hours=hours,
            notes=item.notes
        ))
    db.commit()
    return {"status": "ok", "hours": hours, "entry_type": etype}

@app.post("/api/copy-previous-week")
def copy_previous_week(req: CopyWeekRequest, db: Session = Depends(get_db)):
    try:
        target_d = datetime.strptime(req.target_date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Nieprawidłowa data docelowa")

    target_monday = target_d - timedelta(days=target_d.weekday())
    source_monday = target_monday - timedelta(days=7)

    years_needed = {target_monday.year, (target_monday + timedelta(days=6)).year}
    pl_holidays = holidays.Poland(years=list(years_needed))

    copied_count = 0
    skipped_holidays = 0

    for offset in range(7):
        src_day = source_monday + timedelta(days=offset)
        dst_day = target_monday + timedelta(days=offset)
        src_str = src_day.strftime("%Y-%m-%d")
        dst_str = dst_day.strftime("%Y-%m-%d")

        src_log = db.query(WorkLog).filter(WorkLog.user_id == req.user_id, WorkLog.date == src_str).first()
        if not src_log:
            continue

        if req.skip_holidays and dst_day in pl_holidays:
            skipped_holidays += 1
            continue

        existing_dst = db.query(WorkLog).filter(WorkLog.user_id == req.user_id, WorkLog.date == dst_str).first()
        if existing_dst:
            if not req.overwrite:
                continue
            existing_dst.entry_type = src_log.entry_type or "work"
            existing_dst.start_time = src_log.start_time
            existing_dst.end_time = src_log.end_time
            existing_dst.hours = src_log.hours
            existing_dst.notes = src_log.notes
        else:
            db.add(WorkLog(
                user_id=req.user_id,
                date=dst_str,
                entry_type=src_log.entry_type or "work",
                start_time=src_log.start_time,
                end_time=src_log.end_time,
                hours=src_log.hours,
                notes=src_log.notes
            ))
        copied_count += 1

    db.commit()
    return {"status": "ok", "copied": copied_count, "skipped_holidays": skipped_holidays}

@app.delete("/api/logs/{user_id}/{date_str}")
def delete_log(user_id: int, date_str: str, db: Session = Depends(get_db)):
    existing = db.query(WorkLog).filter(WorkLog.user_id == user_id, WorkLog.date == date_str).first()
    if existing:
        db.delete(existing)
        db.commit()
    return {"status": "deleted"}

@app.get("/api/export/{user_id}/{year}/{month}")
def export_excel(user_id: int, year: int, month: int, rate: Optional[float] = None, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    user_label = user.username if user else f"user_{user_id}"
    hourly_rate = rate if rate is not None else (user.hourly_rate if user else 160.0)

    prefix = f"{year}-{month:02d}-"
    logs = db.query(WorkLog).filter(
        WorkLog.user_id == user_id,
        WorkLog.date.startswith(prefix)
    ).all()
    logs_dict = {log.date: log for log in logs}

    pl_holidays = holidays.Poland(years=year)
    month_names_pl = [
        "Styczeń", "Luty", "Marzec", "Kwiecień", "Maj", "Czerwiec",
        "Lipiec", "Sierpień", "Wrzesień", "Październik", "Listopad", "Grudzień"
    ]
    month_name = month_names_pl[month - 1]
    num_days = calendar.monthrange(year, month)[1]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"{month_name}_{year}"

    font_base = Font(name="Calibri", size=11, color="000000")
    font_leave = Font(name="Calibri", size=11, bold=True, color="0369A1")

    thin_side = Side(style="thin", color="000000")
    medium_side = Side(style="medium", color="000000")

    border_thin_all = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    border_header = Border(left=thin_side, right=thin_side, top=medium_side, bottom=medium_side)
    border_footer_row = Border(left=thin_side, right=thin_side, top=thin_side, bottom=medium_side)

    fill_gray = PatternFill(start_color="D9D9D9", end_color="D9D9D9", fill_type="solid")
    fill_leave = PatternFill(start_color="E0F2FE", end_color="E0F2FE", fill_type="solid")

    ws.column_dimensions["A"].width = 15
    ws.column_dimensions["B"].width = 34
    ws.column_dimensions["C"].width = 18
    ws.column_dimensions["D"].width = 38

    ws.row_dimensions[1].height = 20
    ws["A1"] = "Miesiąc:"
    ws["A1"].font = font_base
    ws["A1"].alignment = Alignment(horizontal="left", vertical="center")

    ws["B1"] = month_name
    ws["B1"].font = font_base
    ws["B1"].alignment = Alignment(horizontal="left", vertical="center")

    ws["C1"] = "Rok:"
    ws["C1"].font = font_base
    ws["C1"].alignment = Alignment(horizontal="center", vertical="center")

    ws["D1"] = year
    ws["D1"].font = font_base
    ws["D1"].alignment = Alignment(horizontal="right", vertical="center")

    ws.row_dimensions[2].height = 48
    headers = [
        "Dzień\nm-ca",
        "Godziny udzielania\nświadczeń zdrowotnych\nw podstaw. ordynacji",
        "Razem\ngodziny",
        "Podpis Przyjmującego Zamówienie"
    ]
    for col_idx, text_val in enumerate(headers, start=1):
        cell = ws.cell(row=2, column=col_idx, value=text_val)
        cell.font = font_base
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border_header

    total_minutes = 0
    for day in range(1, num_days + 1):
        row_idx = 2 + day
        ws.row_dimensions[row_idx].height = 19
        d_obj = date(year, month, day)
        date_str = d_obj.strftime("%Y-%m-%d")
        is_weekend = d_obj.weekday() >= 5
        is_holiday = d_obj in pl_holidays
        is_non_working = is_weekend or is_holiday

        display_date = f"{month}/{day}/{year}"
        log = logs_dict.get(date_str)

        c_date = ws.cell(row=row_idx, column=1, value=display_date)
        c_range = ws.cell(row=row_idx, column=2, value="")
        c_total = ws.cell(row=row_idx, column=3, value="")
        c_sign = ws.cell(row=row_idx, column=4, value="")

        c_date.alignment = Alignment(horizontal="center", vertical="center")
        c_range.alignment = Alignment(horizontal="left", vertical="center")
        c_total.alignment = Alignment(horizontal="center", vertical="center")
        c_sign.alignment = Alignment(horizontal="center", vertical="center")

        for c in (c_date, c_range, c_total, c_sign):
            c.font = font_base
            c.border = border_thin_all
            if is_non_working:
                c.fill = fill_gray

        if log:
            if (log.entry_type or "work") == "leave":
                c_range.value = "urlop"
                c_total.value = "urlop"
                c_range.alignment = Alignment(horizontal="center", vertical="center")
                for c in (c_date, c_range, c_total, c_sign):
                    c.fill = fill_leave
                    c.font = font_leave
            else:
                s_disp = log.start_time.lstrip("0") or "0:00"
                if s_disp.startswith(":"):
                    s_disp = "0" + s_disp
                e_disp = log.end_time.lstrip("0") or "0:00"
                if e_disp.startswith(":"):
                    e_disp = "0" + e_disp

                c_range.value = f"{s_disp}-{e_disp}"
                mins = calculate_duration_minutes(log.start_time, log.end_time)
                total_minutes += mins
                h_part = mins // 60
                m_part = mins % 60
                c_total.value = f"{h_part}:{m_part:02d}"

    closing_row = 3 + num_days
    ws.row_dimensions[closing_row].height = 19
    for col_idx in range(1, 5):
        c = ws.cell(row=closing_row, column=col_idx, value="")
        c.fill = fill_gray
        c.border = border_footer_row

    spacer_row = closing_row + 1
    ws.row_dimensions[spacer_row].height = 16

    total_hours_decimal = round(total_minutes / 60.0, 2)
    r_invoice = spacer_row + 1
    r_hours = spacer_row + 2
    r_rate = spacer_row + 3

    ws.row_dimensions[r_invoice].height = 20
    ws.row_dimensions[r_hours].height = 30
    ws.row_dimensions[r_rate].height = 20

    ws.cell(row=r_invoice, column=1, value="1.").alignment = Alignment(horizontal="center", vertical="center")
    ws.cell(row=r_invoice, column=2, value="Kwota faktury za dany miesiąc").alignment = Alignment(horizontal="left", vertical="center")
    c_inv_val = ws.cell(row=r_invoice, column=3, value=f"=ROUND(C{r_hours}*C{r_rate}, 2)")
    c_inv_val.alignment = Alignment(horizontal="center", vertical="center")
    c_inv_val.number_format = '#,##0.00" zł"'

    ws.cell(row=r_hours, column=1, value="2.").alignment = Alignment(horizontal="center", vertical="center")
    c_lbl_h = ws.cell(row=r_hours, column=2, value="Liczba przepracowanych\nw miesiącu godzin:")
    c_lbl_h.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    c_hrs_val = ws.cell(row=r_hours, column=3, value=total_hours_decimal)
    c_hrs_val.alignment = Alignment(horizontal="center", vertical="center")
    c_hrs_val.number_format = "0.00"

    ws.cell(row=r_rate, column=1, value="3.").alignment = Alignment(horizontal="center", vertical="center")
    ws.cell(row=r_rate, column=2, value="Stawka za godzinę pracy (1/2)").alignment = Alignment(horizontal="left", vertical="center")
    c_rate_val = ws.cell(row=r_rate, column=3, value=round(float(hourly_rate), 2))
    c_rate_val.alignment = Alignment(horizontal="center", vertical="center")
    c_rate_val.number_format = "#,##0"

    for r_idx in (r_invoice, r_hours, r_rate):
        for c_idx in range(1, 4):
            cell = ws.cell(row=r_idx, column=c_idx)
            cell.font = font_base
            cell.border = border_thin_all

    sig_spacer = r_rate + 1
    sig_row = r_rate + 2
    ws.row_dimensions[sig_spacer].height = 24
    ws.row_dimensions[sig_row].height = 20

    c_sig1 = ws.cell(row=sig_row, column=2, value="Przyjmujący zamówienie")
    c_sig1.font = font_base
    c_sig1.alignment = Alignment(horizontal="left", vertical="center")

    c_sig2 = ws.cell(row=sig_row, column=4, value="Akceptuje")
    c_sig2.font = font_base
    c_sig2.alignment = Alignment(horizontal="left", vertical="center")

    ws.page_setup.orientation = ws.ORIENTATION_PORTRAIT
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 1

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    headers_resp = {
        'Content-Disposition': f'attachment; filename="ewidencja_{user_label}_{year}_{month:02d}.xlsx"'
    }
    return StreamingResponse(
        output,
        headers=headers_resp,
        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )

# --- PANEL ADMINISTRATORA (CHRONIONY HASŁEM) ---
@app.post("/api/admin/login")
def admin_login(req: AdminLoginRequest):
    if not verify_password(req.password, app_settings["admin_password_hash"]):
        raise HTTPException(status_code=401, detail="Błędne hasło administratora")
    token = secrets.token_urlsafe(32)
    ACTIVE_SESSIONS[token] = {"role": "admin", "user_id": None, "username": "admin"}
    return {"token": token}

@app.post("/api/admin/logout")
def admin_logout(x_admin_token: Optional[str] = Header(None)):
    if x_admin_token in ACTIVE_SESSIONS:
        del ACTIVE_SESSIONS[x_admin_token]
    return {"status": "logged_out"}

@app.get("/api/admin/verify")
def admin_verify(_=Depends(require_admin)):
    return {"status": "valid"}

@app.post("/api/admin/change-password")
def admin_change_password(req: AdminPasswordChange, _=Depends(require_admin)):
    if not verify_password(req.current_password, app_settings["admin_password_hash"]):
        raise HTTPException(status_code=400, detail="Aktualne hasło administratora jest nieprawidłowe")
    if len(req.new_password) < 4:
        raise HTTPException(status_code=400, detail="Nowe hasło musi mieć minimum 4 znaki")
    app_settings["admin_password_hash"] = hash_password(req.new_password)
    save_settings(app_settings)
    return {"status": "ok"}

@app.post("/api/admin/presets")
def admin_create_preset(req: ShiftPresetRequest, _=Depends(require_admin), db: Session = Depends(get_db)):
    try:
        calculate_hours(req.start_time, req.end_time)
    except ValueError:
        raise HTTPException(status_code=400, detail="Nieprawidłowy format godziny (HH:MM)")
    lbl = req.label.strip() or f"{req.start_time}–{req.end_time}"
    preset = ShiftPreset(
        label=lbl,
        start_time=req.start_time,
        end_time=req.end_time,
        sort_order=req.sort_order
    )
    db.add(preset)
    db.commit()
    return {"status": "ok", "id": preset.id}

@app.put("/api/admin/presets/{preset_id}")
def admin_update_preset(preset_id: int, req: ShiftPresetRequest, _=Depends(require_admin), db: Session = Depends(get_db)):
    preset = db.query(ShiftPreset).filter(ShiftPreset.id == preset_id).first()
    if not preset:
        raise HTTPException(status_code=404, detail="Nie znaleziono presetu")
    try:
        calculate_hours(req.start_time, req.end_time)
    except ValueError:
        raise HTTPException(status_code=400, detail="Nieprawidłowy format godziny (HH:MM)")
    preset.label = req.label.strip() or f"{req.start_time}–{req.end_time}"
    preset.start_time = req.start_time
    preset.end_time = req.end_time
    preset.sort_order = req.sort_order
    db.commit()
    return {"status": "ok"}

@app.delete("/api/admin/presets/{preset_id}")
def admin_delete_preset(preset_id: int, _=Depends(require_admin), db: Session = Depends(get_db)):
    preset = db.query(ShiftPreset).filter(ShiftPreset.id == preset_id).first()
    if preset:
        db.delete(preset)
        db.commit()
    return {"status": "deleted"}

@app.get("/api/admin/db-config")
def get_db_config(_=Depends(require_admin)):
    info = parse_db_url(app_settings["database_url"])
    info["password"] = "********"
    try:
        with engine.connect() as conn:
            ver = conn.execute(text("SELECT VERSION()")).scalar()
        info["connected"] = True
        info["server_version"] = ver
    except Exception as e:
        info["connected"] = False
        info["server_version"] = str(e)
    return info

@app.post("/api/admin/db-config")
def update_db_config(req: DatabaseConfigRequest, _=Depends(require_admin)):
    current_info = parse_db_url(app_settings["database_url"])
    pwd = current_info["password"] if req.password == "********" else req.password
    new_url = f"mysql+pymysql://{req.username}:{pwd}@{req.host}:{req.port}/{req.database}"

    try:
        test_eng = create_engine(new_url, pool_pre_ping=True)
        with test_eng.connect() as conn:
            ver = conn.execute(text("SELECT VERSION()")).scalar()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Błąd połączenia z bazą: {str(e)}")

    if req.test_only:
        return {"status": "ok", "message": f"Połączono pomyślnie! Wersja serwera: {ver}"}

    init_database(new_url)
    app_settings["database_url"] = new_url
    save_settings(app_settings)
    return {"status": "ok", "message": f"Zapisano i przełączono na nową bazę ({ver})"}

@app.get("/api/admin/backup/sql")
def backup_database_sql(_=Depends(require_admin)):
    info = parse_db_url(app_settings["database_url"])
    cmd = [
        "mariadb-dump",
        f"-h{info['host']}",
        f"-P{info['port']}",
        f"-u{info['username']}",
        f"-p{info['password']}",
        "--skip-ssl",
        "--single-transaction",
        info["database"]
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
        sql_bytes = io.BytesIO(proc.stdout.encode("utf-8"))
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        headers = {
            "Content-Disposition": f'attachment; filename="backup_{info["database"]}_{ts}.sql"'
        }
        return StreamingResponse(sql_bytes, headers=headers, media_type="application/sql")
    except subprocess.CalledProcessError as e:
        raise HTTPException(status_code=500, detail=f"Błąd mariadb-dump: {e.stderr}")

@app.get("/api/admin/backup/json")
def backup_database_json(_=Depends(require_admin), db: Session = Depends(get_db)):
    users = db.query(User).all()
    logs = db.query(WorkLog).all()
    presets = db.query(ShiftPreset).all()
    payload = {
        "exported_at": datetime.now().isoformat(),
        "database": parse_db_url(app_settings["database_url"])["database"],
        "users": [
            {
                "id": u.id, "username": u.username, "full_name": u.full_name,
                "password_hash": u.password_hash,
                "hourly_rate": u.hourly_rate, "is_active": u.is_active
            }
            for u in users
        ],
        "shift_presets": [
            {"id": p.id, "label": p.label, "start_time": p.start_time, "end_time": p.end_time, "sort_order": p.sort_order}
            for p in presets
        ],
        "work_logs": [
            {
                "id": l.id, "user_id": l.user_id, "date": l.date,
                "entry_type": l.entry_type or "work",
                "start_time": l.start_time, "end_time": l.end_time,
                "hours": l.hours, "notes": l.notes
            }
            for l in logs
        ]
    }
    buf = io.BytesIO(json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8"))
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    headers = {"Content-Disposition": f'attachment; filename="backup_timeflow_{ts}.json"'}
    return StreamingResponse(buf, headers=headers, media_type="application/json")

@app.post("/api/admin/restore")
async def restore_database(
    file: UploadFile = File(...),
    _=Depends(require_admin),
    db: Session = Depends(get_db)
):
    filename = (file.filename or "").lower()
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Przesłany plik jest pusty")

    if filename.endswith(".sql"):
        info = parse_db_url(app_settings["database_url"])
        sql_text = raw_bytes.decode("utf-8", errors="replace")
        cmd = [
            "mariadb",
            f"-h{info['host']}",
            f"-P{info['port']}",
            f"-u{info['username']}",
            f"-p{info['password']}",
            "--skip-ssl",
            info["database"]
        ]
        try:
            subprocess.run(cmd, input=sql_text, text=True, capture_output=True, check=True)
            # Upewniamy się, że schemat po przywróceniu ma wszystkie aktualne kolumny
            init_database(app_settings["database_url"])
            return {"status": "ok", "message": "Przywrócono pełną bazę danych ze zrzutu SQL."}
        except subprocess.CalledProcessError as e:
            raise HTTPException(status_code=500, detail=f"Błąd przywracania SQL: {e.stderr}")

    elif filename.endswith(".json"):
        try:
            data = json.loads(raw_bytes.decode("utf-8"))
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Nieprawidłowy format pliku JSON: {str(e)}")

        if "users" not in data or "work_logs" not in data:
            raise HTTPException(status_code=400, detail="Plik JSON nie zawiera poprawnej struktury kopii TimeFlow (brak users / work_logs).")

        try:
            db.query(WorkLog).delete()
            db.query(ShiftPreset).delete()
            db.query(User).delete()
            db.flush()

            user_id_map = {}
            for u_item in data.get("users", []):
                old_id = u_item.get("id")
                new_u = User(
                    id=old_id,
                    username=u_item["username"],
                    full_name=u_item.get("full_name", u_item["username"]),
                    password_hash=u_item.get("password_hash") or hash_password("pracownik123"),
                    hourly_rate=float(u_item.get("hourly_rate", 160.0)),
                    is_active=int(u_item.get("is_active", 1))
                )
                db.add(new_u)
                db.flush()
                if old_id is not None:
                    user_id_map[old_id] = new_u.id

            for p_item in data.get("shift_presets", []):
                db.add(ShiftPreset(
                    label=p_item.get("label", ""),
                    start_time=p_item["start_time"],
                    end_time=p_item["end_time"],
                    sort_order=int(p_item.get("sort_order", 0))
                ))

            restored_logs = 0
            for l_item in data.get("work_logs", []):
                mapped_uid = user_id_map.get(l_item.get("user_id"))
                if not mapped_uid:
                    continue
                db.add(WorkLog(
                    user_id=mapped_uid,
                    date=l_item["date"],
                    entry_type=l_item.get("entry_type", "work"),
                    start_time=l_item.get("start_time", ""),
                    end_time=l_item.get("end_time", ""),
                    hours=float(l_item.get("hours", 0.0)),
                    notes=l_item.get("notes", "")
                ))
                restored_logs += 1

            db.commit()
            return {
                "status": "ok",
                "message": f"Przywrócono z kopii JSON: {len(user_id_map)} użytkowników oraz {restored_logs} wpisów."
            }
        except Exception as e:
            db.rollback()
            raise HTTPException(status_code=500, detail=f"Błąd zapisu danych z pliku JSON: {str(e)}")
    else:
        raise HTTPException(status_code=400, detail="Obsługiwane są wyłącznie pliki z rozszerzeniem .sql lub .json")

@app.get("/api/admin/users")
def admin_get_users(_=Depends(require_admin), db: Session = Depends(get_db)):
    users = db.query(User).order_by(User.id).all()
    result = []
    for u in users:
        total_h = sum(l.hours for l in u.logs if (l.entry_type or "work") == "work")
        leave_d = sum(1 for l in u.logs if l.entry_type == "leave")
        result.append({
            "id": u.id,
            "username": u.username,
            "full_name": u.full_name,
            "hourly_rate": u.hourly_rate,
            "is_active": bool(u.is_active),
            "logs_count": len(u.logs),
            "total_hours": round(total_h, 2),
            "leave_days": leave_d
        })
    return result

@app.post("/api/admin/users")
def admin_create_user(req: UserCreateRequest, _=Depends(require_admin), db: Session = Depends(get_db)):
    if db.query(User).filter(User.username == req.username).first():
        raise HTTPException(status_code=400, detail="Użytkownik o takim loginie już istnieje")
    if len(req.password) < 4:
        raise HTTPException(status_code=400, detail="Hasło musi mieć minimum 4 znaki")
    new_u = User(
        username=req.username.strip(),
        full_name=req.full_name.strip(),
        password_hash=hash_password(req.password),
        hourly_rate=req.hourly_rate,
        is_active=1
    )
    db.add(new_u)
    db.commit()
    return {"status": "ok", "id": new_u.id}

@app.patch("/api/admin/users/{user_id}/rate")
def admin_update_user_rate(user_id: int, req: UserUpdateRateRequest, _=Depends(require_admin), db: Session = Depends(get_db)):
    u = db.query(User).filter(User.id == user_id).first()
    if not u:
        raise HTTPException(status_code=404, detail="Nie znaleziono użytkownika")
    u.hourly_rate = req.hourly_rate
    db.commit()
    return {"status": "ok"}

@app.post("/api/admin/users/{user_id}/reset-password")
def admin_reset_user_password(user_id: int, req: UserResetPasswordRequest, _=Depends(require_admin), db: Session = Depends(get_db)):
    u = db.query(User).filter(User.id == user_id).first()
    if not u:
        raise HTTPException(status_code=404, detail="Nie znaleziono użytkownika")
    if len(req.new_password) < 4:
        raise HTTPException(status_code=400, detail="Hasło musi mieć minimum 4 znaki")
    u.password_hash = hash_password(req.new_password)
    db.commit()
    return {"status": "ok"}

@app.delete("/api/admin/users/{user_id}")
def admin_delete_user(user_id: int, _=Depends(require_admin), db: Session = Depends(get_db)):
    if db.query(User).count() <= 1:
        raise HTTPException(status_code=400, detail="Nie można usunąć ostatniego użytkownika w systemie")
    u = db.query(User).filter(User.id == user_id).first()
    if u:
        db.delete(u)
        db.commit()
    return {"status": "deleted"}
