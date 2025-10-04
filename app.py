import os, sys
from datetime import datetime, timedelta
import pytz
from dotenv import load_dotenv

from flask import Flask, render_template, redirect, url_for, request, flash
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, logout_user, \
                        login_required, current_user
from flask_wtf import FlaskForm
from wtforms import StringField, PasswordField, SubmitField, SelectField, DateTimeLocalField
from wtforms.validators import DataRequired, Email, Length, EqualTo
from werkzeug.security import generate_password_hash, check_password_hash
from flask_mail import Mail, Message
from apscheduler.schedulers.background import BackgroundScheduler

# ---------------------------------------------------
# App & Config
# ---------------------------------------------------
load_dotenv()
app = Flask(__name__, instance_relative_config=True,
            static_folder="static", template_folder="templates")
os.makedirs(app.instance_path, exist_ok=True)

DB_PATH = os.path.join(app.instance_path, "clinic.db")
app.config.update(
    SECRET_KEY=os.getenv("SECRET_KEY", "dev-key"),
    SQLALCHEMY_DATABASE_URI=f"sqlite:///{DB_PATH}",
    SQLALCHEMY_TRACK_MODIFICATIONS=False,

    MAIL_SERVER=os.getenv("MAIL_SERVER"),
    MAIL_PORT=int(os.getenv("MAIL_PORT", "0") or 0),
    MAIL_USE_TLS=os.getenv("MAIL_USE_TLS", "False") == "True",
    MAIL_USERNAME=os.getenv("MAIL_USERNAME"),
    MAIL_PASSWORD=os.getenv("MAIL_PASSWORD"),
    MAIL_DEFAULT_SENDER=os.getenv("MAIL_DEFAULT_SENDER"),
)
APP_TZ = os.getenv("APP_TIMEZONE", "Asia/Kolkata")

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = "login"
mail = Mail(app)

# ---------------------------------------------------
# Models
# ---------------------------------------------------
class User(db.Model, UserMixin):
    id = db.Column(db.Integer, primary_key=True)
    role = db.Column(db.String(20), nullable=False, default='patient')  # patient | doctor
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    doctor_profile = db.relationship('DoctorProfile', backref='user', uselist=False)
    appointments = db.relationship('Appointment', backref='patient', foreign_keys='Appointment.patient_id')

class DoctorProfile(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    specialty = db.Column(db.String(120), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    slots = db.relationship('Slot', backref='doctor', cascade="all, delete-orphan")

class Slot(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    doctor_id = db.Column(db.Integer, db.ForeignKey('doctor_profile.id'), nullable=False)
    start_at = db.Column(db.DateTime, nullable=False, index=True)  # naive UTC
    end_at = db.Column(db.DateTime, nullable=False)
    is_booked = db.Column(db.Boolean, default=False)
    appointment = db.relationship('Appointment', backref='slot', uselist=False)

class Appointment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    slot_id = db.Column(db.Integer, db.ForeignKey('slot.id'), unique=True, nullable=False)
    doctor_id = db.Column(db.Integer, db.ForeignKey('doctor_profile.id'), nullable=False)
    patient_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    status = db.Column(db.String(20), default='booked')  # booked, cancelled, completed
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    doctor = db.relationship('DoctorProfile', backref='appointments')

@login_manager.user_loader
def load_user(uid): return User.query.get(int(uid))

# ---------------------------------------------------
# Forms
# ---------------------------------------------------
class RegisterForm(FlaskForm):
    name = StringField('Full Name', validators=[DataRequired(), Length(min=2, max=120)])
    email = StringField('Email', validators=[DataRequired(), Email()])
    password = PasswordField('Password', validators=[DataRequired(), Length(min=6)])
    confirm = PasswordField('Confirm Password', validators=[DataRequired(), EqualTo('password')])
    role = SelectField('I am a', choices=[('patient','Patient'), ('doctor','Doctor')], validators=[DataRequired()])
    specialty = StringField('Specialty (if Doctor)')
    submit = SubmitField('Create account')

class LoginForm(FlaskForm):
    email = StringField('Email', validators=[DataRequired(), Email()])
    password = PasswordField('Password', validators=[DataRequired()])
    submit = SubmitField('Sign in')

class CreateSlotForm(FlaskForm):
    start_at = DateTimeLocalField('Start (Local)', format='%Y-%m-%dT%H:%M', validators=[DataRequired()])
    end_at = DateTimeLocalField('End (Local)', format='%Y-%m-%dT%H:%M', validators=[DataRequired()])
    submit = SubmitField('Add Slot')

# ---------------------------------------------------
# Email helpers
# ---------------------------------------------------
def can_send_email():
    return bool(app.config.get('MAIL_SERVER') and app.config.get('MAIL_DEFAULT_SENDER') and app.config.get('MAIL_USERNAME'))

def send_email(to, subject, body):
    if not can_send_email():
        app.logger.warning("[EMAIL DISABLED] %s - %s", subject, body[:80])
        return False
    msg = Message(subject=subject, recipients=[to], body=body)
    mail.send(msg)
    return True

# ---------------------------------------------------
# Scheduler (auto reminders)
# ---------------------------------------------------
scheduler = None
def reminder_job():
    tz = pytz.timezone(APP_TZ)
    now = datetime.now(tz)
    windows = [timedelta(hours=24), timedelta(hours=1)]
    from sqlalchemy import and_
    for w in windows:
        target = now + w
        target_utc = target.astimezone(pytz.utc).replace(tzinfo=None)
        start_lower = target_utc - timedelta(minutes=1)
        start_upper = target_utc + timedelta(minutes=1)

        appts = (Appointment.query
                 .join(Slot, Appointment.slot_id == Slot.id)
                 .join(User, Appointment.patient_id == User.id)
                 .filter(Appointment.status=='booked')
                 .filter(and_(Slot.start_at >= start_lower, Slot.start_at <= start_upper))
                 .all())
        for a in appts:
            patient = a.patient
            doctor = a.doctor.user
            start_local = pytz.utc.localize(a.slot.start_at).astimezone(tz).strftime('%Y-%m-%d %H:%M')
            send_email(patient.email,
                       f"Appointment Reminder with Dr. {doctor.name}",
                       f"Hello {patient.name},\n\nReminder for your appointment with Dr. {doctor.name} "
                       f"({a.doctor.specialty}) on {start_local} ({APP_TZ}).\n\n- Clinic App")

def init_scheduler():
    global scheduler
    if scheduler: return
    scheduler = BackgroundScheduler(timezone=APP_TZ)
    scheduler.add_job(reminder_job, 'interval', minutes=1, id='reminders')
    scheduler.start()

# ---------------------------------------------------
# Routes
# ---------------------------------------------------
@app.route("/")
def home():
    doctors = DoctorProfile.query.join(User).all()
    selected = None
    slots = []
    doctor_id = request.args.get("doctor_id", type=int)
    if doctor_id:
        selected = DoctorProfile.query.get_or_404(doctor_id)
        slots = (Slot.query
                 .filter(Slot.doctor_id==selected.id, Slot.is_booked==False, Slot.start_at >= datetime.utcnow())
                 .order_by(Slot.start_at).all())
    return render_template("booking.html", doctors=doctors, selected_doctor=selected, slots=slots)

# Auth (shared)
@app.route("/register", methods=["GET","POST"])
def register():
    if current_user.is_authenticated: return redirect(url_for("home"))
    form = RegisterForm()
    if form.validate_on_submit():
        if User.query.filter_by(email=form.email.data.lower()).first():
            flash("Email already registered", "danger")
        else:
            u = User(name=form.name.data.strip(), email=form.email.data.lower().strip(), role=form.role.data)
            u.password_hash = generate_password_hash(form.password.data)
            db.session.add(u); db.session.flush()
            if form.role.data == "doctor":
                spec = (form.specialty.data or "General").strip()
                db.session.add(DoctorProfile(user_id=u.id, specialty=spec))
            db.session.commit()
            flash("Account created. Please login.", "success")
            return redirect(url_for("login"))
    return render_template("appointments.html", title="Register", form=form, mode="register")

@app.route("/login", methods=["GET","POST"])
def login():
    if current_user.is_authenticated: return redirect(url_for("home"))
    form = LoginForm()
    if form.validate_on_submit():
        user = User.query.filter_by(email=form.email.data.lower()).first()
        if user and check_password_hash(user.password_hash, form.password.data):
            login_user(user); flash("Welcome back!", "success")
            return redirect(url_for("home"))
        flash("Invalid credentials", "danger")
    return render_template("appointments.html", title="Login", form=form, mode="login")

@app.route("/logout")
@login_required
def logout():
    logout_user(); flash("Signed out.", "info")
    return redirect(url_for("home"))

# Patient booking
@app.route("/patient/book/<int:slot_id>", methods=["POST"])
@login_required
def book_slot(slot_id):
    slot = Slot.query.get_or_404(slot_id)
    if slot.is_booked:
        flash("This slot was just booked by someone else.", "danger")
        return redirect(url_for("home", doctor_id=slot.doctor_id))
    appt = Appointment(slot_id=slot.id, doctor_id=slot.doctor_id, patient_id=current_user.id, status='booked')
    slot.is_booked = True
    db.session.add(appt); db.session.commit()
    flash("Appointment booked!", "success")
    tz = pytz.timezone(APP_TZ)
    start_local = pytz.utc.localize(slot.start_at).astimezone(tz).strftime('%Y-%m-%d %H:%M')
    send_email(current_user.email, "Appointment Confirmation",
               f"Hi {current_user.name},\n\nYour appointment with Dr. {slot.doctor.user.name} "
               f"({slot.doctor.specialty}) is booked for {start_local} ({APP_TZ}).\n\n- Clinic App")
    return redirect(url_for("my_appointments"))

@app.route("/patient/appointments")
@login_required
def my_appointments():
    appts = (Appointment.query.filter_by(patient_id=current_user.id)
             .join(Slot).order_by(Slot.start_at.desc()).all())
    return render_template("appointments.html", title="My Appointments", appts=appts, mode="myappts")

@app.route("/patient/cancel/<int:appt_id>", methods=["POST"])
@login_required
def cancel_appt(appt_id):
    a = Appointment.query.get_or_404(appt_id)
    if a.patient_id != current_user.id:
        flash("Not allowed.", "danger"); return redirect(url_for("my_appointments"))
    a.status = "cancelled"; a.slot.is_booked = False; db.session.commit()
    flash("Appointment cancelled.", "info")
    return redirect(url_for("my_appointments"))

@app.route("/patient/remind/<int:appt_id>", methods=["POST"])
@login_required
def remind_now(appt_id):
    a = Appointment.query.get_or_404(appt_id)
    if a.patient_id != current_user.id:
        flash("Not allowed.", "danger"); return redirect(url_for("my_appointments"))
    tz = pytz.timezone(APP_TZ)
    start_local = pytz.utc.localize(a.slot.start_at).astimezone(tz).strftime('%Y-%m-%d %H:%M')
    ok = send_email(current_user.email, f"Reminder: Dr. {a.doctor.user.name}",
                    f"Hi {current_user.name}, this is your requested reminder for your appointment on {start_local} ({APP_TZ}).")
    flash("Reminder email sent!" if ok else "Email not configured. (Reminder logged.)", "success" if ok else "warning")
    return redirect(url_for("my_appointments"))

# Doctor (Admin)
@app.route("/admin/login")
def doctor_login():
    return render_template("doctor_login.html")

@app.route("/admin", methods=["GET","POST"])
@login_required
def doctor_dashboard():
    if current_user.role != 'doctor' or not current_user.doctor_profile:
        flash("Doctor access required.", "danger"); return redirect(url_for("home"))
    form = CreateSlotForm()
    doc = current_user.doctor_profile
    if form.validate_on_submit():
        start, end = form.start_at.data, form.end_at.data
        if end <= start:
            flash("End must be after start.", "danger")
        else:
            tz = pytz.timezone(APP_TZ)
            start_utc = tz.localize(start).astimezone(pytz.utc).replace(tzinfo=None)
            end_utc = tz.localize(end).astimezone(pytz.utc).replace(tzinfo=None)
            db.session.add(Slot(doctor_id=doc.id, start_at=start_utc, end_at=end_utc))
            db.session.commit(); flash("Slot added.", "success")
        return redirect(url_for("doctor_dashboard"))
    slots = Slot.query.filter_by(doctor_id=doc.id).order_by(Slot.start_at.desc()).all()
    appts = (Appointment.query.filter_by(doctor_id=doc.id)
             .join(Slot).order_by(Slot.start_at).all())
    return render_template("doctor_dashboard.html", form=form, slots=slots, appts=appts, tz=APP_TZ, doc=doc)

@app.route("/admin/slot/delete/<int:slot_id>", methods=["POST"])
@login_required
def delete_slot(slot_id):
    if current_user.role != 'doctor' or not current_user.doctor_profile:
        flash("Doctor access required.", "danger"); return redirect(url_for("home"))
    s = Slot.query.get_or_404(slot_id)
    if s.doctor_id != current_user.doctor_profile.id:
        flash("Not allowed.", "danger")
    elif s.is_booked:
        flash("Cannot delete a booked slot.", "danger")
    else:
        db.session.delete(s); db.session.commit(); flash("Slot deleted.", "info")
    return redirect(url_for("doctor_dashboard"))

# ---------------------------------------------------
# Seed demo (doctor + slots)
# ---------------------------------------------------
def seed_demo():
    doc_u = User.query.filter_by(email='dr.demo@clinic.local').first()
    if not doc_u:
        doc_u = User(name='Demo Doctor', email='dr.demo@clinic.local', role='doctor',
                     password_hash=generate_password_hash('password123'))
        db.session.add(doc_u); db.session.flush()
        db.session.add(DoctorProfile(user_id=doc_u.id, specialty='Cardiology'))
        db.session.commit()
    dp = doc_u.doctor_profile
    tz = pytz.timezone(APP_TZ)
    now = datetime.now(tz).replace(minute=0, second=0, microsecond=0)
    for i in range(1, 6):
        start_local = now + timedelta(hours=i*2)
        end_local = start_local + timedelta(minutes=30)
        start_utc = tz.localize(start_local).astimezone(pytz.utc).replace(tzinfo=None)
        end_utc = tz.localize(end_local).astimezone(pytz.utc).replace(tzinfo=None)
        if not Slot.query.filter_by(doctor_id=dp.id, start_at=start_utc).first():
            db.session.add(Slot(doctor_id=dp.id, start_at=start_utc, end_at=end_utc))
    db.session.commit()

# ---------------------------------------------------
# Main
# ---------------------------------------------------
if __name__ == "__main__":
    with app.app_context():
        db.create_all()
        init_scheduler()
        if "--seed" in sys.argv:
            seed_demo(); print("Seeded demo data (doctor + slots).")
    app.run()
