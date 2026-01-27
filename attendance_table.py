from flask import Blueprint, jsonify
from apscheduler.schedulers.background import BackgroundScheduler
from datetime import datetime, timedelta
import calendar
import pymysql
from flask import current_app as app
import logging
import re

# Setup logging
logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger(__name__)

# Initialize Blueprint
attendance_table_blueprint = Blueprint('attendance_table', __name__)

# Scheduler setup
scheduler = BackgroundScheduler()

def get_db_connection():
    try:
        conn = pymysql.connect(
            host=app.config['MYSQL_HOST'],
            user=app.config['MYSQL_USER'],
            password=app.config['MYSQL_PASSWORD'],
            db=app.config['MYSQL_DB'],
            port=app.config['MYSQL_PORT'],
            cursorclass=app.config['MYSQL_CURSORCLASS'],
            connect_timeout=app.config['MYSQL_CONNECT_TIMEOUT']
        )
        logger.info(f"[{datetime.now()}] ✅ Database connection established")
        return conn
    except pymysql.MySQLError as e:
        logger.error(f"[{datetime.now()}] ❌ Error connecting to database: {e}")
        return None

def create_monthly_attendance_table():
    """Create a monthly attendance table with weekends defaulting to 'Holiday' and weekdays to 'Absent'."""
    today = datetime.today()
    year = today.year
    month = today.month
    table_name = f"attendance_{year}_{month:02d}"
    days_in_month = calendar.monthrange(year, month)[1]

    # Generate columns with 'Holiday' for weekends, 'Absent' for weekdays
    column_definitions = []
    for day in range(1, days_in_month + 1):
        date_obj = datetime(year, month, day)
        col_name = f"{year}_{month:02d}_{day:02d}"
        default_value = 'Holiday' if date_obj.weekday() >= 5 else 'Absent'
        # Increased VARCHAR length to accommodate duration strings (e.g., '9hrs 30min')
        column_definitions.append(f"`{col_name}` VARCHAR(20) DEFAULT '{default_value}'")

    date_columns = ",\n  ".join(column_definitions)

    create_table_query = f"""
        CREATE TABLE IF NOT EXISTS `{table_name}` (
          emp_id VARCHAR(20) NOT NULL,
          {date_columns},
          PRIMARY KEY (emp_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
    """

    conn = get_db_connection() #cvfgvfgf
    if not conn:
        logger.error(f"[{datetime.now()}] ❌ Failed to create table {table_name}: Database connection failed")
        return False

    try:
        with conn.cursor() as cursor:
            cursor.execute(create_table_query)
            conn.commit()
            logger.info(f"[{datetime.now()}] ✅ Created table: {table_name}")
            # After creating the table, sync leave data for the current month
            sync_leave_data(year, month)
            return True
    except pymysql.MySQLError as e:
        logger.error(f"[{datetime.now()}] ❌ Error creating table {table_name}: {e}")
        return False
    finally:
        if conn:
            try:
                conn.close()
                logger.info(f"[{datetime.now()}] 🔒 Database connection closed")
            except pymysql.MySQLError as e:
                logger.error(f"[{datetime.now()}] ❌ Error closing connection: {e}")

def parse_duration(duration_str):
    """Parse duration string (e.g., '2hrs 30min 15sec / 9hrs') to seconds."""
    if not duration_str or duration_str == '0hrs 0min 0sec / 9hrs':
        return 0
    try:
        # Match only the duration part before ' / 9hrs'
        match = re.match(r'(\d+)hrs\s+(\d+)min\s+(\d+)sec', duration_str)
        if not match:
            return 0
        hours, minutes, seconds = map(int, match.groups())
        return hours * 3600 + minutes * 60 + seconds
    except Exception as e:
        logger.error(f"[{datetime.now()}] ❌ Error parsing duration {duration_str}: {e}")
        return 0

def format_duration_hrs_min(seconds):
    """Format seconds to duration string in 'Xhrs Ymin' format."""
    if seconds <= 0:
        return 'Absent'
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    return f"{hours}hrs {minutes}min"

def sync_leave_data(year, month):
    """Sync approved leaves from individual_leave_history to the attendance table for the given year and month,
    marking 'leave_paid' or 'leave_unpaid' based on used_leave_type, and set 'holiday' for company holidays."""
    table_name = f"attendance_{year}_{month:02d}"
    conn = get_db_connection()
    if not conn:
        logger.error(f"[{datetime.now()}] ❌ Failed to sync leave data: Database connection failed")
        return False 

    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            # Check if monthly table exists
            cursor.execute(f"SHOW TABLES LIKE '{table_name}'")
            if not cursor.fetchone():
                logger.warning(f"[{datetime.now()}] ❌ Table {table_name} does not exist")
                return False

            # Get all employees to ensure every employee has a row in the attendance table
            cursor.execute("SELECT emp_id FROM Employee")
            employees = cursor.fetchall()
            for employee in employees:
                emp_id = employee['emp_id']
                cursor.execute(f"SELECT emp_id FROM `{table_name}` WHERE emp_id = %s", (emp_id,))
                if not cursor.fetchone():
                    cursor.execute(f"INSERT INTO `{table_name}` (emp_id) VALUES (%s)", (emp_id,))
                    conn.commit()
                    logger.info(f"[{datetime.now()}] ✅ Added emp_id={emp_id} to {table_name}")

            # Get company holidays for the current month
            cursor.execute("""
                SELECT holiday_date
                FROM company_holidays
                WHERE YEAR(holiday_date) = %s AND MONTH(holiday_date) = %s
            """, (year, month))
            holidays = cursor.fetchall()
            for holiday in holidays:
                holiday_date = holiday['holiday_date']
                day = holiday_date.day
                column_name = f"{year}_{month:02d}_{day:02d}"
                date_obj = datetime(year, month, day)
                if date_obj.weekday() < 5:  # Only update weekdays
                    cursor.execute(f"""
                        UPDATE `{table_name}`
                        SET `{column_name}` = %s
                        WHERE 1=1
                    """, ('holiday',))
                    conn.commit()
                    logger.info(f"[{datetime.now()}] ✅ Set {column_name} to 'holiday' for all employees")

            # Get approved leaves that overlap with the current month
            cursor.execute("""
                SELECT emp_id, start_date, end_date, used_leave_type
                FROM individual_leave_history
                WHERE status = 'approved'
                AND (
                    (YEAR(start_date) = %s AND MONTH(start_date) = %s)
                    OR (YEAR(end_date) = %s AND MONTH(end_date) = %s)
                    OR (start_date < %s AND end_date > %s)
                )
            """, (year, month, year, month, datetime(year, month, 1), datetime(year, month, 1)))

            leave_records = cursor.fetchall()

            for record in leave_records:
                emp_id = record['emp_id']
                start_date = record['start_date']
                end_date = record['end_date']
                used_leave_type = record['used_leave_type']
                leave_status = 'leave_unpaid' if used_leave_type == 'loss_of_pay' else 'leave_paid'

                # Ensure dates are within the current month
                month_start = datetime(year, month, 1)
                month_end = datetime(year, month, calendar.monthrange(year, month)[1])
                start = max(start_date, month_start.date())
                end = min(end_date, month_end.date())

                # Update attendance for each leave day
                current_date = start
                while current_date <= end:
                    if current_date.year == year and current_date.month == month:
                        day = current_date.day
                        column_name = f"{year}_{month:02d}_{day:02d}"
                        date_obj = datetime(year, month, day)
                        if date_obj.weekday() < 5:  # Only update weekdays
                            cursor.execute(f"""
                                UPDATE `{table_name}`
                                SET `{column_name}` = %s
                                WHERE emp_id = %s
                            """, (leave_status, emp_id))
                            conn.commit()
                            logger.info(f"[{datetime.now()}] ✅ Updated {column_name} for emp_id={emp_id} to {leave_status}")
                    current_date += timedelta(days=1)

            logger.info(f"[{datetime.now()}] ✅ Synced leave data to {table_name}")
            return True
    except pymysql.MySQLError as e:
        logger.error(f"[{datetime.now()}] ❌ Error syncing leave data to {table_name}: {e}")
        return False
    finally:
        if conn:
            try:
                conn.close()
                logger.info(f"[{datetime.now()}] 🔒 Database connection closed")
            except pymysql.MySQLError as e:
                logger.error(f"[{datetime.now()}] ❌ Error closing connection: {e}")

def sync_attendance_data():
    """Sync attendance table with attendance_{year}_{month} table, storing total_daily_duration (hrs and min) or 'Absent', and include leave and holiday data."""
    today = datetime.today()
    year = today.year
    month = today.month
    table_name = f"attendance_{year}_{month:02d}"

    conn = get_db_connection()
    if not conn:
        logger.error(f"[{datetime.now()}] ❌ Failed to sync data: Database connection failed")
        return False

    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            # Check if monthly table exists
            cursor.execute(f"SHOW TABLES LIKE '{table_name}'")
            if not cursor.fetchone():
                logger.warning(f"[{datetime.now()}] ❌ Table {table_name} does not exist")
                return False

            # Get records from attendance table for the current month
            cursor.execute("""
                SELECT employee_id, punch_date, punch_out, total_daily_duration
                FROM attendance
                WHERE YEAR(punch_date) = %s AND MONTH(punch_date) = %s
            """, (year, month))
            attendance_records = cursor.fetchall()

            for record in attendance_records:
                emp_id = record['employee_id']
                punch_date = record['punch_date']
                day = punch_date.day
                column_name = f"{year}_{month:02d}_{day:02d}"

                # Determine status: total_daily_duration in 'Xhrs Ymin' if > 0 and punch_out exists, else 'Absent'
                total_seconds = parse_duration(record['total_daily_duration'])
                status = format_duration_hrs_min(total_seconds) if record['punch_out'] is not None and total_seconds > 0 else 'Absent'

                # Check if employee exists in monthly table
                cursor.execute(f"SELECT emp_id FROM `{table_name}` WHERE emp_id = %s", (emp_id,))
                if not cursor.fetchone():
                    cursor.execute(f"INSERT INTO `{table_name}` (emp_id) VALUES (%s)", (emp_id,))
                    conn.commit()
                    logger.info(f"[{datetime.now()}] ✅ Added emp_id={emp_id} to {table_name}")

                # Only update weekdays
                date_obj = datetime(year, month, day)
                if date_obj.weekday() < 5:
                    cursor.execute(f"""
                        UPDATE `{table_name}`
                        SET `{column_name}` = %s
                        WHERE emp_id = %s
                    """, (status, emp_id))
                    conn.commit()
                    logger.info(f"[{datetime.now()}] ✅ Updated {column_name} for emp_id={emp_id} to {status}")

            logger.info(f"[{datetime.now()}] ✅ Synced attendance data to {table_name}")
            
            # Sync leave and holiday data after attendance data
            sync_leave_data(year, month)
            return True
    except pymysql.MySQLError as e:
        logger.error(f"[{datetime.now()}] ❌ Error syncing data to {table_name}: {e}")
        return False
    finally:
        if conn:
            try:
                conn.close()
                logger.info(f"[{datetime.now()}] 🔒 Database connection closed")
            except pymysql.MySQLError as e:
                logger.error(f"[{datetime.now()}] ❌ Error closing connection: {e}")

def start_scheduler():
    """Start APScheduler for monthly table creation and data sync."""
    try:
        scheduler.add_job(create_monthly_attendance_table, 'cron', day=1, hour=0, minute=10)
        scheduler.add_job(sync_attendance_data, 'cron', hour=0, minute=15)
        scheduler.start()
        logger.info(f"[{datetime.now()}] 🗓️ APScheduler started")
    except Exception as e:
        logger.error(f"[{datetime.now()}] ❌ Failed to start scheduler: {e}")