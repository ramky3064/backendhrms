import os
import random
import secrets
import base64
import threading
import logging
from pathlib import Path
from datetime import datetime, timedelta, date
from logging.handlers import RotatingFileHandler

import pytz
import pymysql
from dotenv import load_dotenv
from flask import Flask, request, jsonify
from flask_mail import Mail, Message
from flask_cors import CORS
from flask_jwt_extended import JWTManager, create_access_token, jwt_required, get_jwt_identity
from flask_socketio import SocketIO
from werkzeug.security import generate_password_hash, check_password_hash
from email_validator import validate_email, EmailNotValidError
from tenacity import retry, stop_after_attempt, wait_fixed
from apscheduler.schedulers.background import BackgroundScheduler
import atexit

# Import your blueprints (adjust paths if needed)
from recruitment import recruitment_bp
from attendance import attendance_bp
from birthday import birthday_bp, init_scheduler as init_birthday_scheduler
from project import projects_bp
from biometric import biometric_bp, set_app_instance
from leave import (
    leave_bp,
    core_initialize_leave_balances,
    get_financial_year,
    initialize_new_employee_leaves,
    core_initialize_monthly_leave_balances,
    automated_comp_off_awarding,
)
from chat import chat_bp, init_chat
from payroll import payroll_bp, init_payslip_scheduler
from daily_attendance_check import calendar_attendance, init_daily_attendance_check_scheduler
from group_chat import group_chat_bp, init_group_chat
from feed import feed_bp
from feedback import feedback_bp
from projecttree import project_tree_bp
from todo import todo_bp

# Load environment variables
load_dotenv()

# ----------------------------- Logging Setup -----------------------------
log_dir = Path('logs')
log_dir.mkdir(exist_ok=True)
log_file = log_dir / 'hrms.log'

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

file_handler = RotatingFileHandler(log_file, maxBytes=5*1024*1024, backupCount=5)
file_handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s: %(message)s'))
logger.addHandler(file_handler)

console_handler = logging.StreamHandler()
console_handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s: %(message)s'))
logger.addHandler(console_handler)

# ----------------------------- Environment Validation -----------------------------
required_env = [
    'MYSQL_HOST', 'MYSQL_USER', 'MYSQL_PASSWORD', 'MYSQL_DB', 'MYSQL_PORT',
    'MAIL_USERNAME', 'MAIL_PASSWORD', 'FROM_EMAIL', 'JWT_SECRET', 'FLASK_SECRET_KEY'
]
missing = [var for var in required_env if not os.getenv(var)]
if missing:
    logger.error(f"Missing env vars: {', '.join(missing)}")
    raise ValueError(f"Missing required environment variables: {', '.join(missing)}")

# ----------------------------- Flask App Setup -----------------------------
app = Flask(__name__)
app.secret_key = os.getenv('FLASK_SECRET_KEY')
set_app_instance(app)

# SocketIO
socketio = SocketIO(
    app,
    async_mode='threading',
    cors_allowed_origins=["http://localhost:3000"],
    ping_timeout=300,
    ping_interval=30,
    logger=True,
    engineio_logger=True
)

# Configs
app.config.update(
    MYSQL_HOST=os.getenv('MYSQL_HOST'),
    MYSQL_USER=os.getenv('MYSQL_USER'),
    MYSQL_PASSWORD=os.getenv('MYSQL_PASSWORD'),
    MYSQL_DB=os.getenv('MYSQL_DB'),
    MYSQL_PORT=int(os.getenv('MYSQL_PORT')),
    MYSQL_CURSORCLASS=pymysql.cursors.DictCursor,
    MYSQL_CONNECT_TIMEOUT=10,

    MAIL_SERVER=os.getenv('MAIL_SERVER', 'smtp.gmail.com'),
    MAIL_PORT=int(os.getenv('MAIL_PORT', 587)),
    MAIL_USERNAME=os.getenv('MAIL_USERNAME'),
    MAIL_PASSWORD=os.getenv('MAIL_PASSWORD'),
    MAIL_USE_TLS=os.getenv('MAIL_USE_TLS', 'True').lower() == 'true',
    MAIL_USE_SSL=os.getenv('MAIL_USE_SSL', 'False').lower() == 'true',
    FROM_EMAIL=os.getenv('FROM_EMAIL'),
    MAIL_DEBUG=False,
)

# JWT
app.config['JWT_SECRET_KEY'] = os.getenv('JWT_SECRET')
app.config['JWT_SECRET'] = os.getenv('JWT_SECRET')  # For manual JWT decoding
app.config['JWT_ALGORITHM'] = 'HS256'
app.config['JWT_TOKEN_LOCATION'] = ['headers']
app.config['JWT_HEADER_NAME'] = 'Authorization'
app.config['JWT_HEADER_TYPE'] = ''
JWTManager(app)

mail = Mail(app)

# Timezone
IST = pytz.timezone('Asia/Kolkata')

# CORS
CORS( app, resources={r"/*": {"origins": "http://localhost:3000"}},
    supports_credentials=True, 
    expose_headers=["Authorization"]) # Optional, if frontend needs to read auth headers )

# Register Blueprints
app.register_blueprint(recruitment_bp, url_prefix='/api')
app.register_blueprint(attendance_bp, url_prefix='/api')
app.register_blueprint(birthday_bp, url_prefix='/api')
app.register_blueprint(projects_bp, url_prefix='/api')
app.register_blueprint(chat_bp, url_prefix='/api')
app.register_blueprint(biometric_bp, url_prefix='/api')
app.register_blueprint(leave_bp, url_prefix='/api')
app.register_blueprint(payroll_bp, url_prefix='/api')
app.register_blueprint(calendar_attendance, url_prefix='/api')
app.register_blueprint(group_chat_bp, url_prefix='/api')
app.register_blueprint(feed_bp, url_prefix='/api')
app.register_blueprint(feedback_bp, url_prefix='/api')
app.register_blueprint(project_tree_bp, url_prefix='/api')
app.register_blueprint(todo_bp, url_prefix='/api')

# Initialize external schedulers and socketio
init_birthday_scheduler(app)
init_payslip_scheduler(app)
init_daily_attendance_check_scheduler(app)
init_chat(app, socketio)
init_group_chat(app, socketio)

# ----------------------------- Helper Functions -----------------------------
def send_async(func, *args):
    """Send email asynchronously with proper Flask app context"""
    def run_with_context():
        with app.app_context():
            try:
                func(*args)
            except Exception as e:
                logger.error(f"Async task failed: {e}")
    
    threading.Thread(target=run_with_context, daemon=True).start()

def get_db_connection():
    try:
        conn = pymysql.connect(
            host=app.config['MYSQL_HOST'],
            user=app.config['MYSQL_USER'],
            password=app.config['MYSQL_PASSWORD'],
            db=app.config['MYSQL_DB'],
            port=app.config['MYSQL_PORT'],
            cursorclass=app.config['MYSQL_CURSORCLASS'],
            connect_timeout=10
        )
        with conn.cursor() as cursor:
            cursor.execute("SET time_zone = '+05:30'")
        return conn
    except Exception as e:
        logger.error(f"DB connection failed: {e}")
        return None

def _safe_close_conn(conn, route="<unknown>"):
    if conn:
        try:
            conn.close()
        except Exception as e:
            logger.error(f"Error closing DB conn ({route}): {e}")

@retry(stop=stop_after_attempt(3), wait=wait_fixed(2))
def get_db_connection_for_scheduler():
    return get_db_connection()

def generate_otp(emp_id, conn):
    otp_code = str(random.randint(100000, 999999))
    expiry = datetime.now(IST) + timedelta(minutes=5)
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1 FROM otp WHERE emp_id = %s", (emp_id,))
            if cursor.fetchone():
                cursor.execute("UPDATE otp SET otp_code = %s, otp_expiry = %s WHERE emp_id = %s",
                               (otp_code, expiry, emp_id))
            else:
                cursor.execute("INSERT INTO otp (emp_id, otp_code, otp_expiry) VALUES (%s, %s, %s)",
                               (emp_id, otp_code, expiry))
        conn.commit()
        return otp_code, None
    except Exception as e:
        conn.rollback()
        logger.error(f"OTP generation error: {e}")
        return None, str(e)

def send_otp_email(email, otp_code):
    try:
        msg = Message(
            subject="Cofomo Tech Pvt. Ltd. - Your Login OTP",
            sender=("Cofomo Tech Pvt. Ltd.", app.config['FROM_EMAIL']),
            recipients=[email]
        )
        msg.html = f"""
        <html>
          <body style="font-family: Arial, sans-serif; color: #333;">
            <div style="max-width: 600px; margin: auto; border: 2px solid #000; padding: 20px;">
              <h2>Cofomo Tech Pvt. Ltd. HRMS</h2>
              <p>Dear User,</p>
              <p>Your One-Time Password (OTP) is:</p>
              <h1 style="font-size: 32px; color: #1a73e8; text-align: center; letter-spacing: 8px;">{otp_code}</h1>
              <p>This OTP is valid for <strong>5 minutes</strong>.</p>
              <p>Do not share it with anyone.</p>
              <hr>
              <p>Best regards,<br><strong>Cofomo Tech Pvt. Ltd. HR Team</strong></p>
            </div>
          </body>
        </html>
        """
        mail.send(msg)
        logger.info(f"OTP email sent successfully to {email}")
    except OSError as e:
        logger.error(f"Network error sending OTP email to {email}: {e}")
        # On Render, SMTP may be restricted. Log but don't fail the request
        logger.warning(f"Note: Email sending may be restricted on your hosting platform. OTP code: {otp_code}")
    except Exception as e:
        logger.error(f"Error sending OTP email to {email}: {e}")
        # Don't raise here - allow OTP flow to continue even if email fails

@retry(stop=stop_after_attempt(3), wait=wait_fixed(2))
def send_welcome_email(email, username, password):
    try:
        validate_email(email, check_deliverability=False)
        msg = Message(
            subject="Welcome to Cofomo Tech Pvt. Ltd. - Your Login Details",
            sender=("Cofomo Tech Pvt. Ltd.", app.config['FROM_EMAIL']),
            recipients=[email]
        )
        msg.body = f"""
Dear {username},

Welcome to Cofomo Tech Pvt. Ltd.!

Your HRMS account has been created.

Login Details:
Username: {username}
Password: {password}

# Login here: https://Qi.in/login

Please change your password after first login.

Regards,
HR Team
Cofomo Tech Pvt. Ltd.
        """
        mail.send(msg)
        logger.info(f"Welcome email sent to {email}")
    except Exception as e:
        logger.error(f"Welcome email failed: {e}")
        raise

def generate_username(first_name, last_name, conn):
    first = first_name.lower().replace(" ", "")
    last = last_name.lower().replace(" ", "")
    base = f"{first}{last[:2]}" if last else first
    try:
        with conn.cursor() as cursor:
            for attempt in [base, f"{base}{random.randint(10, 9999)}"]:
                cursor.execute("SELECT 1 FROM user WHERE username = %s", (attempt,))
                if not cursor.fetchone():
                    return attempt
            # Fallback with more randomness
            while True:
                num = random.randint(1000, 99999)
                candidate = f"{first}{num}"
                cursor.execute("SELECT 1 FROM user WHERE username = %s", (candidate,))
                if not cursor.fetchone():
                    return candidate
    except Exception as e:
        logger.error(f"Username generation failed: {e}")
        return None

# ----------------------------- Scheduler -----------------------------
scheduler = BackgroundScheduler(timezone="Asia/Kolkata")

def monthly_leave_job():
    with app.app_context():
        conn = get_db_connection_for_scheduler()
        if not conn:
            return
        try:
            year, month = datetime.now().year, datetime.now().month
            with conn.cursor() as cursor:
                core_initialize_monthly_leave_balances(cursor, year, month)
            conn.commit()
            logger.info(f"Monthly leave balances initialized: {year}-{month}")
        except Exception as e:
            logger.error(f"Monthly leave job failed: {e}", exc_info=True)
            conn.rollback()
        finally:
            _safe_close_conn(conn, "monthly_leave")

def comp_off_job():
    with app.app_context():
        automated_comp_off_awarding()
        logger.info("Comp-off awarding job completed")

scheduler.add_job(monthly_leave_job, 'cron', day=1, hour=0, minute=0, id='monthly_leave')
scheduler.add_job(comp_off_job, 'cron', hour=23, minute=0, id='comp_off')

if not scheduler.running:
    scheduler.start()
    logger.info("Scheduler started")

atexit.register(lambda: scheduler.shutdown() if scheduler.running else None)

# ----------------------------- Routes -----------------------------
@app.route('/', methods=['GET'])
def home():
    return jsonify({"message": "HRMS API is running"}), 200

@app.route('/api/login', methods=['POST'])
def login():
    data = request.get_json()
    username = data.get('username')
    password = data.get('password')
    if not username or not password:
        return jsonify({"message": "Username and password required"}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({"message": "Database error"}), 500

    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT u.*, ur.user_role, e.email AS employee_email
                FROM user u
                JOIN user_role ur ON u.role_id = ur.role_id
                JOIN Employee e ON u.emp_id = e.emp_id
                WHERE u.username = %s
            """, (username,))
            user = cursor.fetchone()

        if user and check_password_hash(user['assigned_password'], password) or user['assigned_password'] == password:
            otp, err = generate_otp(user['emp_id'], conn)
            if err:
                return jsonify({"message": "OTP generation failed"}), 500

            send_async(send_otp_email, user['employee_email'], otp)
            token = create_access_token(identity=user['emp_id'], expires_delta=timedelta(hours=1))

            return jsonify({
                "message": "OTP sent to email",
                "token": token,
                "role": user['user_role']
            }), 200
        else:
            return jsonify({"message": "Invalid credentials"}), 401
    except Exception as e:
        logger.error(f"Login error: {e}")
        return jsonify({"message": "Server error"}), 500
    finally:
        _safe_close_conn(conn, "/api/login")

@app.route('/api/verify_otp', methods=['POST'])
@jwt_required()
def verify_otp():
    """Verify OTP for the authenticated user."""
    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error(f"Invalid or expired token in verify_otp")
        return jsonify({'message': 'Invalid or expired token'}), 401

    user_otp = request.get_json().get('otp')
    if not user_otp:
        return jsonify({'message': 'OTP is required'}), 400

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT u.is_first_login, ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (emp_id,)
        )
        user = cursor.fetchone()

        if not user:
            return jsonify({'message': 'User not found'}), 404

        cursor.execute(
            'SELECT * FROM otp WHERE emp_id = %s',
            (emp_id,)
        )
        otp_record = cursor.fetchone()

        now_ist = datetime.now(IST)
        if otp_record and otp_record['otp_code'] == user_otp:
            otp_expiry = otp_record['otp_expiry']
            if otp_expiry > now_ist.replace(tzinfo=None):
                is_first_login = user['is_first_login']
                role = user['user_role']

                if is_first_login:
                    message = 'OTP verified successfully. Password reset required.'
                    redirect = '/reset_password'
                else:
                    redirect = f'/dashboard/{role.lower()}'
                    if role == 'HR':
                        message = 'HR Dashboard'
                    elif role == 'Manager':
                        message = 'Manager Dashboard'
                    elif role == 'Employee':
                        message = 'Employee Dashboard'
                    elif role == 'Admin':
                        message = 'Admin Dashboard'
                    else:
                        message = 'Unknown Role Dashboard'

                return jsonify({
                    'message': message,
                    'role': role,
                    'require_password_reset': is_first_login,
                    'redirect': redirect
                }), 200

        return jsonify({'message': 'Invalid or expired OTP'}), 401

    except pymysql.Error as e:
        logger.error(f"Database error in verify_otp: {e}")
        return jsonify({'message': 'Database error occurred'}), 500
    finally:
        _safe_close_conn(conn, request.path)

@app.route('/api/login_resend_otp', methods=['POST'])
@jwt_required()
def login_resend_otp():
    """Resend OTP for login."""
    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in login_resend_otp")
        return jsonify({'message': 'Invalid or expired token'}), 401

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in login_resend_otp")
        return jsonify({'message': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT u.emp_id, e.email FROM user u JOIN Employee e ON u.emp_id = e.emp_id WHERE u.emp_id = %s',
            (emp_id,)
        )
        user = cursor.fetchone()
        if not user:
            logger.error(f"User with emp_id {emp_id} not found in login_resend_otp")
            return jsonify({'message': 'User not found'}), 404

        otp_code, error = generate_otp(emp_id, conn)
        if error:
            logger.error(f"OTP generation failed for emp_id {emp_id}: {error}")
            return jsonify({'message': f'Failed to generate OTP: {error}'}), 500

        try:
            send_async(send_otp_email, user['email'], otp_code)
            logger.info(f"OTP resent successfully to {user['email']} for emp_id {emp_id}")
            return jsonify({'message': 'OTP resent successfully to your email'}), 200
        except Exception as e:
            logger.error(f"Failed to resend OTP email to {user['email']}: {e}")
            return jsonify({'message': 'OTP generated but failed to send email'}), 500

    except pymysql.MySQLError as e:
        logger.error(f"Database error in login_resend_otp: {e}")
        return jsonify({'message': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in login_resend_otp: {e}")
        return jsonify({'message': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

@app.route('/api/mail_resend_otp', methods=['POST'])
def mail_resend_otp():
    """Resend OTP for forgot password."""
    data = request.get_json()
    email = data.get('email')
    if not email:
        logger.error("Email is required in mail_resend_otp")
        return jsonify({'message': 'Email is required'}), 400

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in mail_resend_otp")
        return jsonify({'message': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute('SELECT emp_id FROM user WHERE email = %s', (email,))
        user = cursor.fetchone()
        if not user:
            logger.error(f"User with email {email} not found in mail_resend_otp")
            return jsonify({'message': 'Email not found'}), 404

        otp_code, error = generate_otp(user['emp_id'], conn)
        if error:
            logger.error(f"OTP generation failed for email {email}: {error}")
            return jsonify({'message': f'Failed to generate OTP: {error}'}), 500

        try:
            send_async(send_otp_email, email, otp_code)
            logger.info(f"OTP resent successfully to {email}")
            return jsonify({'message': 'OTP resent successfully to your email'}), 200
        except Exception as e:
            logger.error(f"Failed to resend OTP email to {email}: {e}")
            return jsonify({'message': 'OTP generated but failed to send email'}), 500

    except pymysql.MySQLError as e:
        logger.error(f"Database error in mail_resend_otp: {e}")
        return jsonify({'message': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in mail_resend_otp: {e}")
        return jsonify({'message': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

@app.route('/api/forgot_password', methods=['POST'])
def forgot_password():
    data = request.get_json()
    email = data.get('email')

    if not email:
        return jsonify({'message': 'Email is required'}), 400

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM user WHERE email = %s', (email,))
        user = cursor.fetchone()

        if not user:
            return jsonify({'message': 'Email not found'}), 404

        otp_code, error = generate_otp(user['emp_id'], conn)
        if error:
            logger.error(f"OTP generation failed for emp_id {user['emp_id']}: {error}")
            return jsonify({'message': f'Failed to generate OTP: {error}'}), 500

        send_async(send_otp_email, user['email'], otp_code)
        return jsonify({'message': 'OTP sent to your email. Please verify to reset password.'}), 200
    except pymysql.Error as e:
        logger.error(f"Database error in forgot_password: {e}")
        return jsonify({'message': 'Database error occurred'}), 500
    finally:
        _safe_close_conn(conn, request.path)

@app.route('/api/verify_otp_forgot_password', methods=['POST'])
def verify_otp_forgot_password():
    data = request.get_json()
    email = data.get('email')
    user_otp = data.get('otp')

    if not email or not user_otp:
        return jsonify({'message': 'Email and OTP are required'}), 400

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM user WHERE email = %s', (email,))
        user = cursor.fetchone()

        if not user:
            return jsonify({'message': 'User not found'}), 404

        cursor.execute(
            'SELECT * FROM otp WHERE emp_id = %s',
            (user['emp_id'],)
        )
        otp_record = cursor.fetchone()

        now_ist = datetime.now(IST)
        if otp_record and otp_record['otp_code'] == user_otp and otp_record['otp_expiry'] > now_ist.replace(tzinfo=None):
            return jsonify({'message': 'OTP verified successfully', 'redirect': '/reset_password'}), 200
        else:
            return jsonify({'message': 'Invalid or expired OTP'}), 401
    except pymysql.Error as e:
        logger.error(f"Database error in verify_otp_forgot_password: {e}")
        return jsonify({'message': 'Database error occurred'}), 500
    finally:
        _safe_close_conn(conn, request.path)

@app.route('/api/reset_password', methods=['POST'])
def reset_password():
    data = request.get_json()
    email = data.get('email')
    new_password = data.get('new_password')

    if not email or not new_password:
        return jsonify({'message': 'Email and new password are required'}), 400

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT u.emp_id, ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.email = %s',
            (email,)
        )
        user = cursor.fetchone()

        if not user:
            return jsonify({'message': 'User not found'}), 404

        hashed_password = generate_password_hash(new_password)
        cursor.execute(
            'UPDATE user SET assigned_password = %s, is_first_login = FALSE WHERE email = %s',
            (hashed_password, email)
        )
        conn.commit()

        role = user['user_role']
        redirect = f'/dashboard/{role.lower()}'
        if role == 'HR':
            message = 'HR Dashboard'
        elif role == 'Manager':
            message = 'Manager Dashboard'
        elif role == 'Employee':
            message = 'Employee Dashboard'
        elif role == 'Admin':
            message = 'Admin Dashboard'
        else:
            message = 'Unknown Role Dashboard'
        return jsonify({
            'message': message,
            'role': role,
            'redirect': redirect
        }), 200
    except pymysql.Error as e:
        logger.error(f"Database error in reset_password: {e}")
        return jsonify({'error': 'Database error occurred'}), 500
    finally:
        _safe_close_conn(conn, request.path)

def generate_username(first_name, last_name, conn):
    try:
        first_name = first_name.lower().replace(' ', '')
        last_name = last_name.lower().replace(' ', '')

        username = f"{first_name}{last_name[0] if last_name else ''}"
        cursor = conn.cursor()
        cursor.execute("SELECT username FROM user WHERE username = %s", (username,))
        if not cursor.fetchone():
            logger.debug(f"Generated unique username: {username}")
            return username

        if len(last_name) >= 2:
            username = f"{first_name}{last_name[:2]}"
            cursor.execute("SELECT username FROM user WHERE username = %s", (username,))
            if not cursor.fetchone():
                logger.debug(f"Generated unique username: {username}")
                return username

        while True:
            random_num = random.randint(1, 9999)
            username = f"{first_name}{last_name[:2] if last_name else ''}{random_num}"
            cursor.execute("SELECT username FROM user WHERE username = %s", (username,))
            if not cursor.fetchone():
                logger.debug(f"Generated unique username: {username}")
                return username

    except Exception as e:
        logger.error(f"Error generating username: {e}")
        return None

def generate_random_password(length=8):
    return secrets.token_urlsafe(length)[:length]

@app.route('/api/self_employee_details', methods=['GET'])
@jwt_required()
def self_employee_details():
    """Fetch details of the logged-in employee from the Employee table."""
    emp_id = get_jwt_identity()
    if not emp_id:
        return jsonify({'message': 'Invalid or expired token'}), 401
    logger.debug(f"Fetching details for logged-in emp_id: {emp_id}")

    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM Employee WHERE emp_id = %s', (emp_id,))
        employee = cursor.fetchone()
        if not employee:
            return jsonify({'message': f'Employee ID {emp_id} not found'}), 404

        employee_data = dict(employee)
        employee_data.pop('photo', None)
        employee_data.pop('resume', None)

        date_fields = ['date_of_joining', 'date_of_birth', 'date_of_exit']
        datetime_fields = ['added_time', 'modified_time']
        for field in date_fields:
            if employee_data.get(field) and isinstance(employee_data[field], date):
                employee_data[field] = employee_data[field].strftime('%Y-%m-%d')
        for field in datetime_fields:
            if employee_data.get(field) and isinstance(employee_data[field], datetime):
                employee_data[field] = employee_data[field].strftime('%Y-%m-%d %H:%M:%S')

        return jsonify({
            'message': 'Employee details retrieved successfully',
            'employee': employee_data
        }), 200
    except pymysql.MySQLError as e:
        logger.error(f"Database error in /self_employee_details for emp_id {emp_id}: {e}")
        return jsonify({'message': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /self_employee_details for emp_id {emp_id}: {e}", exc_info=True)
        return jsonify({'message': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

@app.route('/api/add_employee', methods=['POST'])
@jwt_required()
def add_employee():
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'error': 'Token missing'}), 401
    actor_emp_id = get_jwt_identity()
    if not actor_emp_id:
        return jsonify({'error': 'Invalid or expired token'}), 401
    logger.debug(f"Actor emp_id: {actor_emp_id}")

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500

    new_employee_id_created = None
    username_generated_for_emp = None
    email_of_new_employee = None
    try:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (actor_emp_id,)
        )
        actor_role_record = cursor.fetchone()
        if not actor_role_record:
            return jsonify({'error': 'Role not found for acting user'}), 403
        if actor_role_record['user_role'].lower() not in ['admin', 'hr', 'manager']:
            return jsonify({'error': 'Access denied: Insufficient privileges'}), 403

        data = request.form
        file = request.files.get('photo')
        first_name = data.get('first_name')
        last_name = data.get('last_name')
        email_of_new_employee = data.get('email')
        new_emp_role_str = data.get('user_role')
        phone = data.get('phone')
        personal_email = data.get('personal_email', data.get('personal_email_id'))
        employee_status = data.get('employee_status', 'Active')

        required_fields = [first_name, last_name, email_of_new_employee, new_emp_role_str, phone]
        if not all(required_fields):
            return jsonify({'error': 'Missing required fields: first_name, last_name, email, user_role, phone'}), 400

        # Validate email address
        try:
            validate_email(email_of_new_employee, check_deliverability=False)
        except EmailNotValidError as e:
            logger.error(f"Invalid email address {email_of_new_employee}: {e}")
            return jsonify({'error': f'Invalid email address: {str(e)}'}), 400

        allowed_roles = ['Admin', 'HR', 'Manager', 'Employee']
        if new_emp_role_str not in allowed_roles:
            return jsonify({'error': f'Invalid user_role: {new_emp_role_str}. Must be one of {allowed_roles}'}), 400

        username_generated_for_emp = generate_username(first_name, last_name, conn)
        if not username_generated_for_emp:
            return jsonify({'error': 'Failed to generate a unique username'}), 500

        raw_password = generate_random_password()
        hashed_password = generate_password_hash(raw_password)
        photo_data = None
        if file and file.filename:
            try:
                photo_data = file.read()
                if not photo_data:
                    logger.warning(f"Empty photo file uploaded for employee")
                    photo_data = None
            except Exception as e:
                logger.error(f"Failed to read photo file: {e}")
                return jsonify({'error': 'Failed to process photo file'}), 400

        doj = data.get('date_of_joining') if data.get('date_of_joining') else None
        dob = data.get('date_of_birth') if data.get('date_of_birth') else None
        doe = data.get('date_of_exit') if data.get('date_of_exit') else None
        age_val = int(data.get('age')) if data.get('age') and data.get('age').isdigit() else None

        cursor.execute('SELECT role_id FROM user_role WHERE user_role = %s', (new_emp_role_str,))
        role_record = cursor.fetchone()
        if not role_record:
            return jsonify({'error': f'Role {new_emp_role_str} not found in user_role table'}), 400
        role_id = role_record['role_id']

        emp_id = data.get('emp_id') or str(random.randint(100000, 999999))
        emp_values = (
            emp_id, first_name, last_name, data.get('nick_name'), email_of_new_employee, photo_data,
            data.get('department'), data.get('designation'), new_emp_role_str, data.get('employment_type'),
            employee_status, data.get('source_of_hire'), doj, data.get('current_experience'),
            data.get('total_experience'), data.get('reporting_manager'), dob, age_val, data.get('gender'),
            data.get('marital_status'), phone, data.get('extension'), data.get('work_from'),
            data.get('office_location'), data.get('tags'), data.get('personal_mobile'), personal_email, doe,
            str(actor_emp_id), str(actor_emp_id), data.get('onboarding_status'), data.get('present_address'),
            data.get('permanent_address'), data.get('aadhaar'), data.get('pan'), data.get('uan'), data.get('pf_number'), data.get('esic_ip_number')
        )
        emp_query = """INSERT INTO Employee (emp_id, first_name, last_name, nick_name, email, photo, department, designation, user_role, employment_type, employee_status, source_of_hire, date_of_joining, current_experience, total_experience, reporting_manager, date_of_birth, age, gender, marital_status, phone, extension, work_from, office_location, tags, personal_mobile, personal_email, date_of_exit, added_by, modified_by, added_time, modified_time, onboarding_status, present_address, permanent_address, aadhaar, pan, uan, pf_number, esic_ip_number)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW(),NOW(),%s,%s,%s,%s,%s,%s,%s,%s)"""
        cursor.execute(emp_query, emp_values)
        new_employee_id_created = emp_id
        logger.info(f"Inserted into Employee table, new_employee_id: {new_employee_id_created}")

        user_values = (new_employee_id_created, username_generated_for_emp, email_of_new_employee, phone, hashed_password, role_id)
        user_query = "INSERT INTO user (emp_id, username, email, phone, assigned_password, is_first_login, role_id) VALUES (%s, %s, %s, %s, %s, TRUE, %s)"
        cursor.execute(user_query, user_values)
        logger.info(f"Inserted into user table for emp_id: {new_employee_id_created}")

        if employee_status.lower() == 'active':
            if not initialize_new_employee_leaves(new_employee_id_created, cursor):
                conn.rollback()
                return jsonify({'error': 'Employee and user created, but failed to initialize leave balances.'}), 500

        otp_code, otp_error = generate_otp(new_employee_id_created, conn)
        if otp_error:
            logger.error(f"OTP generation failed for new emp_id {new_employee_id_created}: {otp_error}")
            conn.rollback()
            return jsonify({'error': f'Core employee data added (ID: {new_employee_id_created}), but OTP generation failed: {otp_error}. Manual check needed.'}), 500

        try:
            send_welcome_email(email_of_new_employee, username_generated_for_emp, raw_password)
        except Exception as mail_e:
            logger.error(f"Failed to send welcome email to {email_of_new_employee}: {mail_e}")
            conn.rollback()
            return jsonify({
                'error': f'Failed to send welcome email: {str(mail_e)}',
                'emp_id': new_employee_id_created,
                'username': username_generated_for_emp,
                'password_communicate_to_user': raw_password,
                'otp_code_communicate_to_user': otp_code
            }), 500

        conn.commit()
        return jsonify({
            'message': 'Employee added successfully. User account created, leave balances initialized, OTP & email sent.',
            'emp_id': new_employee_id_created,
            'username': username_generated_for_emp,
            'password_communicate_to_user': raw_password,
            'otp_code_communicate_to_user': otp_code
        }), 201

    except pymysql.MySQLError as e:
        logger.error(f"Database error in /add_employee: {e}", exc_info=True)
        conn.rollback()
        err_code = e.args[0]
        err_msg = str(e.args[1]) if len(e.args) > 1 else str(e)
        friendly_msg = "Failed to add employee due to a database error."
        if err_code == 1062:
            if email_of_new_employee and f"'{email_of_new_employee}'" in err_msg:
                friendly_msg = f"Email '{email_of_new_employee}' already exists."
            elif username_generated_for_emp and f"'{username_generated_for_emp}'" in err_msg:
                friendly_msg = f"Username '{username_generated_for_emp}' already exists."
            else:
                friendly_msg = "A unique field (like email or username) already exists."
            if new_employee_id_created:
                friendly_msg += f" Employee record (ID: {new_employee_id_created}) might be partially created."
            return jsonify({'error': friendly_msg, 'db_error_code': err_code}), 409
        return jsonify({'error': f"{friendly_msg} Details: {err_msg}", 'db_error_code': err_code}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /add_employee: {e}", exc_info=True)
        conn.rollback()
        return jsonify({'error': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

@app.get('/api/active_employees')
@jwt_required()
def active_employees():
    emp_id = get_jwt_identity()
    if not emp_id:
        return jsonify({'error': 'Invalid or expired token'}), 401
    logger.debug(f"Actor emp_id: {emp_id}")

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (emp_id,)
        )
        actor_role_record = cursor.fetchone()
        if not actor_role_record:
            return jsonify({'error': 'Role not found for acting user'}), 403
        if actor_role_record['user_role'].lower() not in ['admin', 'hr', 'manager']:
            return jsonify({'error': 'Access denied: Insufficient privileges'}), 403

        cursor.execute(
            'SELECT emp_id, first_name, last_name, email, user_role, phone, work_from '
            'FROM Employee WHERE employee_status = %s',
            ('active',)
        )
        employees = cursor.fetchall()
        if not employees:
            return jsonify({'error': 'No active employees found'}), 404

        for employee in employees:
            employee.pop('photo', None)
        return jsonify({
            'error': 'Active employees retrieved successfully',
            'employees': employees
        }), 200
    except pymysql.MySQLError as e:
        logger.error(f"Database error in /active_employees: {e}")
        return jsonify({'error': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /active_employees: {e}", exc_info=True)
        return jsonify({'error': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

@app.get('/api/employee_details/<string:emp_id_to_view>')
@jwt_required()
def employee_details(emp_id_to_view):
    emp_id = get_jwt_identity()
    if not emp_id:
        return jsonify({'error': 'Invalid or expired token'}), 401
    logger.debug(f"Actor emp_id: {emp_id}")

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (emp_id,)
        )
        actor_role_record = cursor.fetchone()
        if not actor_role_record:
            return jsonify({'error': 'Role not found for acting user'}), 403
        if actor_role_record['user_role'].lower() not in ['admin', 'hr', 'manager']:
            return jsonify({'error': 'Access denied: Insufficient privileges'}), 403

        cursor.execute('SELECT * FROM Employee WHERE emp_id = %s', (emp_id_to_view,))
        employee = cursor.fetchone()
        if not employee:
            return jsonify({'error': f'Employee ID {emp_id_to_view} not found'}), 404

        employee_data = dict(employee)
        employee_data.pop('photo', None)
        return jsonify({'error': 'Employee details retrieved successfully', 'employee': employee_data}), 200
    except pymysql.MySQLError as e:
        logger.error(f"Database error in /employee_details for emp_id {emp_id_to_view}: {e}")
        return jsonify({'error': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /employee_details for emp_id {emp_id_to_view}: {e}", exc_info=True)
        return jsonify({'error': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

@app.route('/api/update_employee_field/<string:emp_id_to_update>', methods=['GET', 'PUT'])
@jwt_required()
def update_employee_field(emp_id_to_update):
    emp_id = get_jwt_identity()
    if not emp_id:
        return jsonify({'error': 'Invalid or expired token'}), 401
    logger.debug(f"Actor emp_id: {emp_id}")

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (emp_id,)
        )
        actor_role_record = cursor.fetchone()
        if not actor_role_record:
            return jsonify({'error': 'Role not found for acting user'}), 403
        if actor_role_record['user_role'].lower() not in ['admin', 'hr', 'manager']:
            return jsonify({'error': 'Access denied: Insufficient privileges'}), 403

        if request.method == 'GET':
            cursor.execute('SELECT * FROM Employee WHERE emp_id = %s', (emp_id_to_update,))
            employee = cursor.fetchone()
            if not employee:
                return jsonify({'error': f'Employee ID {emp_id_to_update} not found'}), 404

            employee_data = dict(employee)
            employee_data.pop('photo', None)

            date_fields = ['date_of_joining', 'date_of_birth', 'date_of_exit']
            datetime_fields = ['added_time', 'modified_time']
            for field in date_fields:
                if employee_data.get(field):
                    logger.debug(f"Field {field}: type={type(employee_data.get(field))}, value={employee_data.get(field)}")
                    if isinstance(employee_data[field], date):
                        employee_data[field] = employee_data[field].strftime('%Y-%m-%d')
                    elif isinstance(employee_data[field], str):
                        try:
                            parsed_date = datetime.strptime(employee_data[field], '%a, %d %b %Y %H:%M:%S GMT')
                            employee_data[field] = parsed_date.strftime('%Y-%m-%d')
                        except ValueError:
                            try:
                                parsed_date = datetime.strptime(employee_data[field], '%Y-%m-%d')
                                employee_data[field] = parsed_date.strftime('%Y-%m-%d')
                            except ValueError:
                                logger.warning(f"Invalid date format for {field}: {employee_data[field]}")
                                employee_data[field] = None
            for field in datetime_fields:
                if employee_data.get(field) and isinstance(employee_data[field], datetime):
                    employee_data[field] = employee_data[field].strftime('%Y-%m-%d %H:%M:%S')

            return jsonify({
                'error': 'Employee details retrieved successfully for editing',
                'employee': employee_data
            }), 200

        elif request.method == 'PUT':
            if request.is_json:
                updates = request.get_json()
                file = None
            else:
                updates = request.form.to_dict()
                file = request.files.get('photo') if 'photo' in updates else None

            if not updates:
                return jsonify({'error': 'No fields provided for update'}), 400

            allowed_fields = [
                'first_name', 'last_name', 'nick_name', 'email', 'photo', 'department', 'designation',
                'user_role', 'employment_type', 'employee_status', 'source_of_hire', 'date_of_joining',
                'current_experience', 'total_experience', 'reporting_manager', 'date_of_birth', 'age',
                'gender', 'marital_status', 'phone', 'extension', 'work_from', 'office_location', 'tags',
                'personal_mobile', 'personal_email', 'date_of_exit', 'onboarding_status', 'present_address',
                'permanent_address', 'aadhaar', 'pan', 'uan', 'pf_number', 'esic_ip_number'
            ]

            invalid_fields = [field for field in updates if field not in allowed_fields]
            if invalid_fields:
                return jsonify({'error': f'Invalid fields: {", ".join(invalid_fields)}'}), 400

            for field, value in updates.items():
                if field == 'age' and value is not None:
                    try:
                        value = int(value)
                        updates[field] = value
                        if value < 0 or value > 150:
                            return jsonify({'error': 'Invalid age value. Must be between 0 and 150.'}), 400
                    except ValueError:
                        return jsonify({'error': 'Invalid age value. Must be an integer.'}), 400

                if field == 'work_from' and value:
                    if value not in ['office', 'home']:
                        return jsonify({'error': "work_from must be 'office' or 'home'"}), 400

                if field == 'user_role' and value:
                    if value not in ['Admin', 'HR', 'Manager', 'Employee']:
                        return jsonify({'error': f'Invalid user_role value "{value}". Must be one of Admin, HR, Manager, Employee.'}), 400
                    cursor.execute('SELECT role_id FROM user_role WHERE user_role = %s', (value,))
                    role_record = cursor.fetchone()
                    if not role_record:
                        return jsonify({'error': f'Role {value} not found in user_role table'}), 400
                    updates[field] = {'value': value, 'role_id': role_record['role_id']}

                if field == 'photo':
                    if request.is_json:
                        return jsonify({'error': 'Photo updates must use multipart/form-data'}), 400
                    if not file or not file.filename:
                        updates[field] = None
                    else:
                        try:
                            updates[field] = file.read()
                            if not updates[field]:
                                logger.warning(f"Empty photo file uploaded for employee {emp_id_to_update}")
                                updates[field] = None
                        except Exception as e:
                            logger.error(f"Failed to read photo file for employee {emp_id_to_update}: {e}")
                            return jsonify({'error': 'Failed to process photo file'}), 400

                if field in ['date_of_joining', 'date_of_birth', 'date_of_exit', 'added_time', 'modified_time'] and value:
                    try:
                        datetime.strptime(value, '%Y-%m-%d' if field not in ['added_time', 'modified_time'] else '%Y-%m-%d %H:%M:%S')
                    except ValueError:
                        return jsonify({'error': f'Invalid date format for {field}. Use YYYY-MM-DD' + (' HH:MM:SS' if field in ['added_time', 'modified_time'] else '')}), 400

            updated_fields = []
            for field, value in updates.items():
                if field == 'user_role':
                    value = value['value']
                query_emp = f"UPDATE Employee SET {field} = %s, modified_by = %s, modified_time = NOW() WHERE emp_id = %s"
                cursor.execute(query_emp, (value, str(emp_id), emp_id_to_update))
                if cursor.rowcount > 0:
                    updated_fields.append(field)

            if not updated_fields:
                return jsonify({'error': f'Employee ID {emp_id_to_update} not found or no changes made.'}), 404

            if 'email' in updates:
                cursor.execute("UPDATE user SET email = %s WHERE emp_id = %s", (updates['email'], emp_id_to_update))
                if cursor.rowcount == 0:
                    logger.warning(f"No user record found for emp_id {emp_id_to_update} during email update")
            if 'phone' in updates:
                cursor.execute("UPDATE user SET phone = %s WHERE emp_id = %s", (updates['phone'], emp_id_to_update))
                if cursor.rowcount == 0:
                    logger.warning(f"No user record found for emp_id {emp_id_to_update} during phone update")
            if 'user_role' in updates:
                cursor.execute("UPDATE user SET role_id = %s WHERE emp_id = %s", (updates['user_role']['role_id'], emp_id_to_update))
                if cursor.rowcount == 0:
                    logger.warning(f"No user record found for emp_id {emp_id_to_update} during user_role update")

            conn.commit()
            return jsonify({'error': f'Updated fields {", ".join(updated_fields)} for employee {emp_id_to_update} successfully'}), 200

    except pymysql.MySQLError as e:
        logger.error(f"Database error in /update_employee_field for emp_id {emp_id_to_update}: {e}", exc_info=True)
        if request.method == 'PUT':
            conn.rollback()
        err_code = e.args[0]
        err_msg = str(e.args[1]) if len(e.args) > 1 else str(e)
        if err_code == 1062:
            return jsonify({
                'error': f'Update failed: A provided value (e.g., email) likely already exists (duplicate).',
                'db_error_code': err_code
            }), 409
        return jsonify({'error': f'Database error: {err_msg}', 'db_error_code': err_code}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /update_employee_field for emp_id {emp_id_to_update}: {e}", exc_info=True)
        if request.method == 'PUT':
            conn.rollback()
        return jsonify({'error': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)
        
@app.route('/api/get_employee_photo/<emp_id>', methods=['GET', 'POST', 'OPTIONS'])
@jwt_required()
def get_employee_photo(emp_id):
    if request.method == 'OPTIONS':
        return '', 200, {
            'Access-Control-Allow-Origin': 'http://localhost:3000',
            'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
            'Access-Control-Allow-Headers': 'Authorization, Content-Type'
        }

    actor_emp_id = get_jwt_identity()
    if not actor_emp_id:
        return jsonify({'error': 'Invalid or expired token'}), 401
    logger.debug(f"Actor emp_id: {actor_emp_id}")

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)
        cursor.execute('SELECT emp_id FROM user WHERE emp_id = %s', (actor_emp_id,))
        actor_record = cursor.fetchone()
        if not actor_record:
            return jsonify({'error': 'Requesting user not found'}), 403

        if request.method == 'GET':
            cursor.execute('SELECT first_name, last_name, photo FROM Employee WHERE emp_id = %s', (emp_id,))
            employee = cursor.fetchone()
            if not employee:
                return jsonify({'error': f'Employee with ID {emp_id} not found'}), 404

            response_data = {
                'first_name': employee['first_name'],
                'last_name': employee['last_name'],
                'photo_base64': None
            }

            if employee['photo']:
                response_data['photo_base64'] = base64.b64encode(employee['photo']).decode('utf-8')

            return jsonify(response_data), 200

        elif request.method == 'POST':
            if 'file' not in request.files:
                return jsonify({'error': 'No file part in the request'}), 400
            file = request.files['file']
            if file.filename == '':
                return jsonify({'error': 'No file selected'}), 400

            try:
                photo_data = file.read()
                if not photo_data:
                    return jsonify({'error': 'Uploaded file is empty'}), 400

                cursor = conn.cursor()
                cursor.execute('SELECT emp_id FROM Employee WHERE emp_id = %s', (emp_id,))
                employee = cursor.fetchone()
                if not employee:
                    return jsonify({'error': f'Employee with ID {emp_id} not found'}), 404

                cursor.execute('UPDATE Employee SET photo = %s WHERE emp_id = %s', (photo_data, emp_id))
                conn.commit()
                logger.info(f"Photo uploaded successfully for emp_id {emp_id}")
                return jsonify({'error': 'Photo uploaded successfully'}), 200
            except Exception as e:
                logger.error(f"Failed to read or process photo file for emp_id {emp_id}: {e}")
                return jsonify({'error': 'Failed to process photo file'}), 400

    except pymysql.MySQLError as e:
        logger.error(f"Database error in /get_employee_photo for emp_id {emp_id}: {e}")
        return jsonify({'error': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /get_employee_photo for emp_id {emp_id}: {e}", exc_info=True)
        return jsonify({'error': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)
        
@app.route('/api/add_holiday', methods=['POST'])
@jwt_required()
def add_holiday():
    """Add a new company holiday. Requires HR or Admin role."""

    actor_emp_id = get_jwt_identity()
    if not actor_emp_id:
        return jsonify({'error': 'Invalid or expired token'}), 401
    logger.debug(f"Actor emp_id for adding holiday: {actor_emp_id}")
 
    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500
 
    try:
        cursor = conn.cursor()
        # Check actor's role
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (actor_emp_id,)
        )
        actor_role_record = cursor.fetchone()
        if not actor_role_record or actor_role_record['user_role'].lower() not in ['admin', 'hr']:
            return jsonify({'error': 'Access denied: Only Admin or HR can add holidays.'}), 403
 
        data = request.get_json()
        holiday_date_str = data.get('holiday_date')
        holiday_name = data.get('holiday_name')
        description = data.get('description')
 
        if not holiday_date_str or not holiday_name:
            return jsonify({'error': 'Missing required fields: holiday_date and holiday_name are required.'}), 400
 
        try:
            holiday_date = datetime.strptime(holiday_date_str, '%Y-%m-%d').date()
        except ValueError:
            return jsonify({'error': 'Invalid date format for holiday_date. Use YYYY-MM-DD.'}), 400
 
        # Insert into the database
        cursor.execute(
            'INSERT INTO company_holidays (holiday_date, holiday_name, description) VALUES (%s, %s, %s)',
            (holiday_date, holiday_name, description)
        )
        conn.commit()
 
        return jsonify({'message': 'Holiday added successfully.'}), 201
 
    except pymysql.MySQLError as e:
        conn.rollback()
        logger.error(f"Database error in /add_holiday: {e}")
        # Check for duplicate entry error (1062)
        if e.args[0] == 1062:
            return jsonify({'error': f"Holiday on date '{holiday_date_str}' already exists."}), 409
        return jsonify({'error': f'Database error: {str(e)}'}), 500
    except Exception as e:
        conn.rollback()
        logger.error(f"Unexpected error in /add_holiday: {e}", exc_info=True)
        return jsonify({'error': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        conn.close()
 
 
@app.route('/api/get_holidays', methods=['GET'])
@jwt_required()
def get_holidays():
    """Get all company holidays. Requires authentication."""

    actor_emp_id = get_jwt_identity()
    if not actor_emp_id:
        return jsonify({'error': 'Invalid or expired token'}), 401
    logger.debug(f"User {actor_emp_id} requesting holiday list.")
 
    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500
 
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT holiday_date, holiday_name, description FROM company_holidays ORDER BY holiday_date ASC')
        holidays = cursor.fetchall()
       
        # Format date objects to strings for JSON serialization
        for holiday in holidays:
            if isinstance(holiday.get('holiday_date'), date):
                holiday['holiday_date'] = holiday['holiday_date'].strftime('%Y-%m-%d')
 
        return jsonify({
            'message': 'Holidays retrieved successfully',
            'holidays': holidays
        }), 200
 
    except pymysql.MySQLError as e:
        logger.error(f"Database error in /get_holidays: {e}")
        return jsonify({'error': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /get_holidays: {e}", exc_info=True)
        return jsonify({'error': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        conn.close()

@app.errorhandler(404)
def page_not_found(e):
    return jsonify({
        'error': 'Not Found',
        'message': 'The requested URL was not found on the server. Please check the URL and try again.'
    }), 404

# Shutdown handler for scheduler
def shutdown_scheduler():
    if scheduler.running:
        scheduler.shutdown()
        logger.info("APScheduler shut down gracefully")

# Register shutdown handler
atexit.register(shutdown_scheduler)

if __name__ == '__main__':
    socketio.run(app, host='0.0.0.0', port=5000)
