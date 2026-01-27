from flask import Blueprint, current_app, jsonify, request
import pandas as pd
import pymysql
import re
from datetime import datetime, date, timedelta
from flask_jwt_extended import jwt_required, get_jwt_identity
import logging
from zoneinfo import ZoneInfo
import threading
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

# Set up logging
logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger(__name__)
calendar_attendance = Blueprint('calendar_attendance', __name__)

# Global caches
HOLIDAYS_CACHE = set()
ATTENDANCE_CACHE = {}
CACHE_LOCK = threading.Lock()

# Scheduler initialization
scheduler = None

def init_daily_attendance_check_scheduler(app):
    """Initialize the scheduler with the Flask app context."""
    global scheduler
    if scheduler is None:
        scheduler = BackgroundScheduler(timezone=ZoneInfo('Asia/Kolkata'))
        scheduler.add_job(
            func=refresh_caches,
            trigger=CronTrigger(hour=23, minute=59),  # Run daily at 11:59 PM IST
            id='refresh_caches_job',
            replace_existing=True
        )
        scheduler.start()
        logger.info("Scheduler initialized and started for daily cache refresh at 11:59 PM IST.")

def parse_duration(duration_str, punch_date, employee_id):
    """Parse duration string to minutes, handling various formats and edge cases."""
    if pd.isna(duration_str) or str(duration_str).strip() in ('', '00:00:00', '0hrs 0min 0sec'):
        logger.debug(f"Empty or zero duration '{duration_str}' for {employee_id} on {punch_date}")
        return 0
    try:
        parts = str(duration_str).lower().split("/")
        duration_str = parts[0].strip() if len(parts) > 1 else parts[0].strip()
        if ":" in duration_str:
            h, m, s = map(int, duration_str.split(":"))
            duration = h * 60 + m + s / 60
        else:
            regex = r"(?:(\d+)\s*hrs?)?\s*(?:(\d+)\s*min)?\s*(?:(\d+)\s*sec)?"
            match = re.match(regex, duration_str, re.IGNORECASE)
            if match:
                hours = int(match.group(1)) if match.group(1) else 0
                minutes = int(match.group(2)) if match.group(2) else 0
                seconds = int(match.group(3)) if match.group(3) else 0
                duration = hours * 60 + minutes + seconds / 60
            else:
                logger.warning(f"Unrecognized duration format '{duration_str}' for {employee_id} on {punch_date}")
                return 0
        logger.debug(f"Parsed duration '{duration_str}' to {duration:.2f} minutes for {employee_id} on {punch_date}")
        return duration
    except Exception as e:
        logger.warning(f"Failed to parse duration '{duration_str}' for {employee_id} on {punch_date}: {e}")
        return 0

def refresh_caches():
    """Daily task to refresh HOLIDAYS_CACHE and update ATTENDANCE_CACHE for all employees."""
    with current_app.app_context():
        try:
            # Connect to MySQL
            conn = pymysql.connect(
                host=current_app.config['MYSQL_HOST'],
                user=current_app.config['MYSQL_USER'],
                password=current_app.config['MYSQL_PASSWORD'],
                db=current_app.config['MYSQL_DB'],
                port=3306,
                cursorclass=pymysql.cursors.Cursor,
                connect_timeout=current_app.config['MYSQL_CONNECT_TIMEOUT']
            )
            cursor = conn.cursor()

            # Refresh HOLIDAYS_CACHE
            cursor.execute("SHOW TABLES LIKE 'company_holidays'")
            if cursor.fetchone():
                cursor.execute("SELECT holiday_date FROM company_holidays")
                holidays = {row[0] for row in cursor.fetchall()}
                with CACHE_LOCK:
                    global HOLIDAYS_CACHE
                    HOLIDAYS_CACHE = holidays
                logger.info(f"HOLIDAYS_CACHE refreshed with {len(holidays)} holidays.")
            else:
                logger.warning("company_holidays table not found; HOLIDAYS_CACHE not updated.")

            # Get all employees
            cursor.execute("SELECT emp_id FROM Employee")
            employees = [row[0] for row in cursor.fetchall()]
            logger.debug(f"Found {len(employees)} employees for cache update.")

            # Cache for current and previous month
            current_date = datetime.now(ZoneInfo('Asia/Kolkata'))
            months_to_cache = [
                (current_date.year, current_date.month),
                (current_date.year, current_date.month - 1 if current_date.month > 1 else 12),
            ]
            if current_date.month == 1:
                months_to_cache[1] = (current_date.year - 1, 12)

            for year, month in months_to_cache:
                for employee_id in employees:
                    cache_key = (employee_id.upper(), year, month)
                    query = """
                        SELECT DATE(a.punch_date) AS punch_date, a.total_daily_duration,
                               a.employee_id, a.duration_adjustment_status, u.username
                        FROM attendance a
                        LEFT JOIN user u ON a.employee_id = u.emp_id
                        WHERE a.employee_id = %s
                        AND YEAR(a.punch_date) = %s
                        AND MONTH(a.punch_date) = %s
                    """
                    df = pd.read_sql(query, conn, params=[employee_id, year, month])
                    with CACHE_LOCK:
                        ATTENDANCE_CACHE[cache_key] = df.copy() if not df.empty else pd.DataFrame()
                        logger.debug(f"Updated ATTENDANCE_CACHE for {cache_key} with {len(df)} records.")

            # Clear outdated ATTENDANCE_CACHE entries (older than 30 days)
            cutoff_date = current_date.date() - timedelta(days=30)
            keys_to_remove = [
                key for key, _ in ATTENDANCE_CACHE.items()
                if datetime(key[1], key[2], 1).date() < cutoff_date
            ]
            with CACHE_LOCK:
                for key in keys_to_remove:
                    del ATTENDANCE_CACHE[key]
                logger.info(f"Cleared {len(keys_to_remove)} outdated ATTENDANCE_CACHE entries.")

            conn.close()
        except pymysql.MySQLError as e:
            logger.error(f"Database error in refresh_caches: {e}")
        except Exception as e:
            logger.error(f"Unexpected error in refresh_caches: {e}", exc_info=True)

@calendar_attendance.record
def record_params(setup_state):
    """Hook to initialize scheduler when Blueprint is registered."""
    app = setup_state.app
    init_daily_attendance_check_scheduler(app)

@calendar_attendance.route('/calendar-attendance', methods=['GET'])
@jwt_required()
def get_employee_attendance():
    try:
        # Get authenticated user's employee ID
        employee_id = get_jwt_identity()
        logger.debug(f"Fetching attendance for employee_id: '{employee_id}'")

        # Parse query parameters with validation
        try:
            year = int(request.args.get('year', datetime.now(ZoneInfo('Asia/Kolkata')).year))
            month = int(request.args.get('month', datetime.now(ZoneInfo('Asia/Kolkata')).month))
        except (ValueError, TypeError):
            logger.error(f"Invalid year or month parameter: year={request.args.get('year')}, month={request.args.get('month')}")
            return jsonify({"error": "Year and month must be valid integers"}), 400
        logger.debug(f"Parsed parameters: year={year}, month={month}")

        # Validate year and month
        if not (1 <= month <= 12):
            return jsonify({"error": "Invalid month: Must be between 1 and 12"}), 400
        if not (2000 <= year <= 2100):
            return jsonify({"error": "Invalid year: Must be between 2000 and 2100"}), 400

        # Connect to MySQL
        conn = pymysql.connect(
            host=current_app.config['MYSQL_HOST'],
            user=current_app.config['MYSQL_USER'],
            password=current_app.config['MYSQL_PASSWORD'],
            db=current_app.config['MYSQL_DB'],
            port=3306,
            cursorclass=pymysql.cursors.Cursor,
            connect_timeout=current_app.config['MYSQL_CONNECT_TIMEOUT']
        )
        logger.debug(f"Connected to database: {current_app.config['MYSQL_DB']} on {current_app.config['MYSQL_HOST']}")

        # Check table existence
        cursor = conn.cursor()
        cursor.execute("SHOW TABLES LIKE 'attendance'")
        if not cursor.fetchone():
            conn.close()
            return jsonify({"error": "Table 'attendance' not found in database"}), 500

        cursor.execute("SHOW TABLES LIKE 'company_holidays'")
        holidays_table_exists = cursor.fetchone()
        logger.debug(f"Table 'company_holidays' exists: {bool(holidays_table_exists)}")

        cursor.execute("SHOW TABLES LIKE 'user'")
        if not cursor.fetchone():
            conn.close()
            return jsonify({"error": "Table 'user' not found in database"}), 500

        # Verify employee exists
        cursor.execute('SELECT emp_id FROM Employee WHERE emp_id = %s', (employee_id,))
        employee = cursor.fetchone()
        if not employee:
            conn.close()
            logger.warning(f"Employee ID '{employee_id}' not found in Employee table")
            return jsonify({'error': f'Employee ID {employee_id} not found'}), 404
        db_employee_id = employee[0]
        logger.debug(f"Database emp_id: '{db_employee_id}'")

        # Get username from user table
        cursor.execute('SELECT username FROM user WHERE emp_id = %s', (employee_id,))
        user = cursor.fetchone()
        username = user[0] if user else None
        logger.debug(f"Username: '{username}' for employee_id: '{employee_id}'")

        # Get holidays from cache if table exists
        holidays = set()
        if holidays_table_exists:
            with CACHE_LOCK:
                holidays = HOLIDAYS_CACHE.copy()
            logger.debug(f"Using cached holidays for {year}-{month}: {sorted(h for h in holidays if h.year == year and h.month == month)}")

        # Get attendance from cache or database
        cache_key = (employee_id.upper(), year, month)
        current_date = datetime.now(ZoneInfo('Asia/Kolkata'))
        with CACHE_LOCK:
            df = ATTENDANCE_CACHE.get(cache_key, pd.DataFrame())
        if df.empty or (year != current_date.year or month != current_date.month):
            logger.debug(f"Cache miss or different month for {cache_key}. Fetching from database.")
            query = """
                SELECT DATE(a.punch_date) AS punch_date, a.total_daily_duration,
                       a.employee_id, a.duration_adjustment_status, u.username
                FROM attendance a
                LEFT JOIN user u ON a.employee_id = u.emp_id
                WHERE a.employee_id = %s
                AND YEAR(a.punch_date) = %s
                AND MONTH(a.punch_date) = %s
            """
            logger.debug(f"Executing query with params: {employee_id}, {year}, {month}")
            df = pd.read_sql(query, conn, params=[employee_id, year, month])
            logger.debug(f"Query returned {len(df)} rows: {df.to_dict(orient='records')}")

            # Update cache
            with CACHE_LOCK:
                ATTENDANCE_CACHE[cache_key] = df.copy() if not df.empty else pd.DataFrame()
                logger.debug(f"Updated ATTENDANCE_CACHE for {cache_key} with {len(df)} records.")

        conn.close()

        # Handle empty DataFrame
        if df.empty:
            logger.info(f"No attendance records found for employee '{employee_id}' for {year}-{month}")
            month_start = datetime(year, month, 1)
            current_date = datetime.now(ZoneInfo('Asia/Kolkata')).date()
            end_date = min(current_date, (datetime(year, month + 1, 1) - timedelta(days=1)).date() if month < 12 else (datetime(year + 1, 1, 1) - timedelta(days=1)).date())
            if month_start.date() > current_date:
                response = {
                    "employee_id": employee_id,
                    "username": username,
                    "year": year,
                    "month": month,
                    "attendance": []
                }
                logger.debug(f"Returning response for future month: {response}")
                return jsonify(response)
            month_dates = pd.date_range(start=month_start, end=end_date)
            result = [
                {
                    "date": date.strftime("%Y-%m-%d"),
                    "status": (
                        "N/A" if date.date() > current_date else
                        "H" if date.weekday() >= 5 or date.date() in holidays else
                        "L"
                    ),
                    "duration": None,
                    "duration_adjustment_status": None
                }
                for date in month_dates
            ]
            response = {
                "employee_id": employee_id,
                "username": username,
                "year": year,
                "month": month,
                "attendance": result
            }
            logger.debug(f"Returning response for empty attendance: {response}")
            return jsonify(response)

        # Convert punch_date to datetime
        df['punch_date'] = pd.to_datetime(df['punch_date'], format='%Y-%m-%d', errors='coerce')
        if df['punch_date'].isna().any():
            invalid_dates = df[df['punch_date'].isna()]['punch_date'].index.tolist()
            logger.warning(f"Invalid punch_date values at indices {invalid_dates} for employee '{employee_id}'")
            df = df.dropna(subset=['punch_date'])

        # Aggregate total_daily_duration for duplicate punch_date entries
        duration_dict = {}
        for punch_date, group in df.groupby(df['punch_date'].dt.date):
            max_duration = 0
            adjustment_approved = False
            for _, row in group.iterrows():
                duration = parse_duration(row['total_daily_duration'], punch_date, employee_id)
                duration_adjustment_status = row.get('duration_adjustment_status')
                max_duration = max(max_duration, duration)
                if duration_adjustment_status == 'approved':
                    adjustment_approved = True
            duration_dict[punch_date] = (max_duration, adjustment_approved)
            logger.debug(f"Date {punch_date}: Max duration: {max_duration:.2f} minutes, Adjustment approved: {adjustment_approved}")

        # Get dates up to current date
        month_start = datetime(year, month, 1)
        current_date = datetime.now(ZoneInfo('Asia/Kolkata')).date()
        end_date = min(current_date, (datetime(year, month + 1, 1) - timedelta(days=1)).date() if month < 12 else (datetime(year + 1, 1, 1) - timedelta(days=1)).date())
        if month_start.date() > current_date:
            response = {
                "employee_id": employee_id,
                "username": username,
                "year": year,
                "month": month,
                "attendance": []
            }
            logger.debug(f"Returning response for future month: {response}")
            return jsonify(response)
        month_dates = pd.date_range(start=month_start, end=end_date)

        # Mark presence (P, P*, H, L, or N/A)
        present_dates = set(df['punch_date'].dt.date)
        logger.debug(f"Present dates: {sorted(present_dates)}")
        result = [
            {
                "date": date.strftime("%Y-%m-%d"),
                "status": (
                    "P" if (date.date() in present_dates and (
                        duration_dict.get(date.date(), (0, False))[0] >= 525 or 
                        duration_dict.get(date.date(), (0, False))[1]
                    )) else
                    "P*" if (date.date() in present_dates and 0 < duration_dict.get(date.date(), (0, False))[0] < 525) else
                    "N/A" if date.date() > current_date else
                    "H" if date.weekday() >= 5 or date.date() in holidays else
                    "L"
                ),
                "duration": (
                    f"{duration_dict.get(date.date(), (0, False))[0] / 60:.1f}hrs"
                    if date.date() in present_dates and duration_dict.get(date.date(), (0, False))[0] > 0 else
                    None
                ),
                "duration_adjustment_status": (
                    "approved" if duration_dict.get(date.date(), (0, False))[1] else None
                    if date.date() in present_dates else
                    None
                )
            }
            for date in month_dates
        ]

        response = {
            "employee_id": employee_id,
            "username": username,
            "year": year,
            "month": month,
            "attendance": result
        }
        logger.info(f"Attendance data retrieved successfully for employee '{employee_id}' for {year}-{month}")
        logger.debug(f"Returning response: {response}")
        return jsonify(response)

    except pymysql.MySQLError as e:
        logger.error(f"Database error for employee '{employee_id}': {e}")
        return jsonify({"error": f"Database error: {str(e)}"}), 500
    except Exception as e:
        logger.error(f"Unexpected error for employee '{employee_id}': {e}", exc_info=True)
        return jsonify({"error": f"Unexpected error: {str(e)}"}), 500

@calendar_attendance.route('/refresh-caches', methods=['POST'])
@jwt_required()
def manual_refresh_caches():
    """Manually trigger cache refresh for testing."""
    try:
        refresh_caches()
        return jsonify({"message": "Caches refreshed successfully"}), 200
    except Exception as e:
        logger.error(f"Error in manual cache refresh: {e}", exc_info=True)
        return jsonify({"error": f"Cache refresh failed: {str(e)}"}), 500