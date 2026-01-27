from flask import Blueprint, current_app, jsonify, request
from flask_mail import Message
from apscheduler.schedulers.background import BackgroundScheduler
from datetime import datetime
import calendar
import logging
from pytz import timezone
import pymysql

birthday_bp = Blueprint('birthday_bp', __name__)

# Configure logging
logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger(__name__)

def get_db_connection():
    try:
        conn = pymysql.connect(
            host=current_app.config['MYSQL_HOST'],
            user=current_app.config['MYSQL_USER'],
            password=current_app.config['MYSQL_PASSWORD'],
            db=current_app.config['MYSQL_DB'],
            port=current_app.config['MYSQL_PORT'],
            cursorclass=current_app.config['MYSQL_CURSORCLASS'],
            connect_timeout=current_app.config['MYSQL_CONNECT_TIMEOUT']
        )
        return conn
    except pymysql.MySQLError as e:
        logger.error(f"Error connecting to the database: {e}")
        return None

def send_event_wishes(event_type=None):
    today = datetime.now(timezone('Asia/Kolkata'))
    current_year = today.year
    is_leap = calendar.isleap(current_year)
    month, day = today.month, today.day
    check_dates = [(2, 28), (2, 29)] if not is_leap and month == 2 and day == 28 else [(month, day)]

    conn = get_db_connection()
    if not conn:
        return {"status": "error", "message": "Database connection failed."}

    sent_emails = []
    failed_emails = []

    try:
        with conn.cursor() as cursor:
            conditions, params = [], []
            for m, d in check_dates:
                conditions += [
                    "(MONTH(date_of_birth) = %s AND DAY(date_of_birth) = %s)",
                    "(MONTH(date_of_joining) = %s AND DAY(date_of_joining) = %s)"
                ]
                params += [m, d, m, d]

            query = f"""
                SELECT CONCAT(first_name, ' ', last_name) AS name, email,
                       date_of_birth, date_of_joining
                FROM Employee
                WHERE ({' OR '.join(conditions)})
            """
            cursor.execute(query, params)
            employees = cursor.fetchall()

            for emp in employees:
                name = emp['name']
                email = emp['email']
                dob = emp['date_of_birth']
                doj = emp['date_of_joining']
                today_date = today.date()

                age = today_date.year - dob.year - (
                    (today_date.month, today_date.day) < (dob.month, dob.day)
                )
                years = today_date.year - doj.year - (
                    (today_date.month, today_date.day) < (doj.month, doj.day)
                )

                greetings = []
                subject_parts = []
                if event_type in (None, 'birthday') and (dob.month, dob.day) in check_dates:
                    greetings.append(
                        f"<p style='font-size:14px;'>🎉 <strong>Happy {age}<sup>th</sup> Birthday, {name}!</strong></p>"
                        f"<p style='font-size:13px;'>May your year ahead be filled with joy, good health, and success.</p>"
                    )
                    subject_parts.append(f"Happy {age}th Birthday")

                if event_type in (None, 'anniversary') and (doj.month, doj.day) in check_dates and years >= 1:
                    greetings.append(
                        f"<p style='font-size:14px;'>🎊 <strong>Congratulations on your {years}-year Work Anniversary!</strong></p>"
                        f"<p style='font-size:13px;'>Your contributions and dedication are truly valued by the team.</p>"
                    )
                    subject_parts.append(f"{years}-Year Work Anniversary")

                if greetings:
                    subject = f"{' & '.join(subject_parts)} – {name}"
                    company_name = current_app.config.get("DEFAULT_COMPANY_NAME", "Cofomo Tech Pvt. Ltd.")

                    html_body = (
                        f"<p style='font-size:14px;'>Dear {name},</p>"
                        f"{''.join(greetings)}"
                        f"<p style='font-size:13px;'>We are proud to have you as a valuable part of {company_name}. "
                        "Thank you for being an important member of our team.</p>"
                        f"<p style='font-size:13px;'>Warm regards,<br>"
                        f"<strong>{company_name} HR Team</strong></p>"
                    )
                    try:
                        msg = Message(
                            subject=subject,
                            sender=(
                                f"{current_app.config.get('DEFAULT_COMPANY_NAME', 'Cofomo Tech Pvt. Ltd.')} HR Team",
                                current_app.config['MAIL_DEFAULT_SENDER']
                            ),
                            recipients=[email],
                            html=html_body
                        )
                        mail = current_app.extensions['mail']
                        mail.send(msg)
                        sent_emails.append(email)
                        logger.info(f"Email sent to {email} with subject: {subject}")
                    except Exception as e:
                        logger.error(f"Failed to send email to {email}: {e}")
                        failed_emails.append(email)
    except Exception as e:
        logger.error(f"Query error: {e}")
        return {"status": "error", "message": "Query failed."}
    finally:
        conn.close()

    return {
        "status": "completed",
        "sent_emails": sent_emails,
        "failed_emails": failed_emails
    }

def get_todays_events(event_type=None):
    """Fetch today's birthdays and/or anniversaries."""
    today = datetime.now(timezone('Asia/Kolkata'))
    current_year = today.year
    is_leap_year = calendar.isleap(current_year)
    month, day = today.month, today.day
    check_dates = [(2, 28), (2, 29)] if not is_leap_year and month == 2 and day == 28 else [(month, day)]

    conn = get_db_connection()
    if not conn:
        logger.error("No DB connection")
        return {"status": "error", "message": "Database connection failed"}

    try:
        with conn.cursor() as cursor:
            conditions, params = [], []
            for m, d in check_dates:
                if event_type in [None, 'birthday']:
                    conditions.append(f"(MONTH(date_of_birth) = %s AND DAY(date_of_birth) = %s)")
                    params.extend([m, d])
                if event_type in [None, 'anniversary']:
                    conditions.append(f"(MONTH(date_of_joining) = %s AND DAY(date_of_joining) = %s)")
                    params.extend([m, d])

            if not conditions:
                return {"status": "error", "message": "No conditions specified for query"}

            query = f"""
                SELECT CONCAT(first_name, ' ', last_name) AS name, email,
                       date_of_birth, date_of_joining
                FROM Employee
                WHERE ({' OR '.join(conditions)})
            """
            cursor.execute(query, params)
            employees = cursor.fetchall()
            logger.debug(f"Found {len(employees)} employees with events today")

            if not employees:
                return {"status": "success", "message": "No employees found for today's events"}

            events = []
            for emp in employees:
                today_date = today.date()
                dob, doj = emp['date_of_birth'], emp['date_of_joining']
                age = today_date.year - dob.year - ((today_date.month, today_date.day) < (dob.month, dob.day))
                years = today_date.year - doj.year - ((today_date.month, today_date.day) < (doj.month, doj.day))

                if (dob.month, dob.day) in check_dates and event_type in [None, 'birthday']:
                    events.append(f"{emp['name']}")

                if (doj.month, doj.day) in check_dates and years >= 1 and event_type in [None, 'anniversary']:
                    events.append(f"{emp['name']}")

            return {"status": "success", "events": events}
    except Exception as e:
        logger.error(f"Query error: {e}")
        return {"status": "error", "message": f"Query error: {e}"}
    finally:
        conn.close()

@birthday_bp.route('/current_date')
def current_date():
    """Return the current date and leap year status."""
    today = datetime.now(timezone('Asia/Kolkata'))
    return jsonify({"date": today.strftime('%Y-%m-%d'), "leap_year": calendar.isleap(today.year)})

@birthday_bp.route('/todays_birthdays')
def todays_birthdays():
    """Return today's birthdays."""
    result = get_todays_events(event_type='birthday')
    return jsonify({"birthdays": result.get("events", [])})

@birthday_bp.route('/todays_anniversaries')
def todays_anniversaries():
    """Return today's anniversaries."""
    result = get_todays_events(event_type='anniversary')
    return jsonify({"anniversaries": result.get("events", [])})

@birthday_bp.route('/trigger_birthday_wishes', methods=['POST'])
def trigger_birthday_wishes():
    """Manually trigger birthday wishes."""
    result = send_event_wishes(event_type='birthday')
    return jsonify(result)

@birthday_bp.route('/trigger_anniversary_wishes', methods=['POST'])
def trigger_anniversary_wishes():
    """Manually trigger anniversary wishes."""
    result = send_event_wishes(event_type='anniversary')
    return jsonify(result)

def init_scheduler(app):
    """Initialize the background scheduler for daily email tasks."""
    scheduler = BackgroundScheduler(timezone='Asia/Kolkata')
    scheduler.add_job(
        func=lambda: send_event_wishes(),
        trigger='cron',
        hour=9,
        minute=0,
        id='send_event_wishes',
        replace_existing=True
    )
    try:
        scheduler.start()
        logger.info("Scheduler started successfully")
    except Exception as e:
        logger.error(f"Failed to start scheduler: {e}")