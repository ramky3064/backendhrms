from flask import Blueprint, request, jsonify, Response
from datetime import datetime, timedelta, date
import pymysql
import logging
import jwt
from flask import current_app
from apscheduler.schedulers.background import BackgroundScheduler
import re


leave_bp = Blueprint('leave', __name__)
logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger(__name__)
ALLOWED_LEAVE_TYPES = ['sick','compensatory_off']

scheduler = BackgroundScheduler() 
def get_financial_year(dt):
    """Returns the starting year of the financial year for a given date."""
    if dt.month >= 4:
        return dt.year
    else:
        return dt.year - 1

def get_financial_year_start(year):
    """Returns the start date of a financial year (April 1st)."""
    return date(year, 4, 1)

def get_financial_year_end(year):
    """Returns the end date of a financial year (March 31st of next year)."""
    return date(year + 1, 3, 31)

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

def _safe_close_conn(conn, route_path="<unknown_route>"):
    if conn:
        try:
            conn.close()
            logger.debug(f"Database connection closed successfully for {route_path}")
        except pymysql.err.Error as e:
            if "Already closed" in str(e):
                logger.warning(f"Connection was already closed in {route_path}: {e}")
            else:
                logger.error(f"Error closing connection in {route_path}: {e}")
        except Exception as e:
            logger.error(f"Unexpected error during connection close in {route_path}: {e}")

def decode_jwt(token):
    try:
        if not token:
            logger.error("Empty or missing JWT token")
            return None
        logger.debug(f"Decoding raw JWT token")
        payload = jwt.decode(
            token,
            current_app.config['JWT_SECRET'],
            algorithms=[current_app.config['JWT_ALGORITHM']]
        )
        emp_id = payload.get('sub') or payload.get('emp_id')
        logger.debug(f"Token decoded successfully, emp_id: {emp_id}")
        return emp_id
    except jwt.ExpiredSignatureError:
        logger.error("JWT token has expired")
        return None
    except jwt.InvalidTokenError as e:
        logger.error(f"Invalid JWT token: {e}")
        return None
    except Exception as e:
        logger.error(f"Unexpected error decoding JWT: {e}")
        return None

def send_status_email(recipient_email, subject, body):
    from main import mail
    from flask_mail import Message
    try:
        msg = Message(subject, sender='malisettybhargava25@gmail.com', recipients=[recipient_email])
        msg.body = body
        mail.send(msg)
        logger.debug(f"Email sent to {recipient_email}: {subject}")
    except Exception as e:
        logger.error(f"Failed to send email to {recipient_email}: {e}")

def get_working_days(start_date, end_date, cursor):
    working_days = 0
    working_dates = []
    current_date = start_date
    try:
        cursor.execute('SELECT holiday_date FROM company_holidays WHERE holiday_date BETWEEN %s AND %s', (start_date, end_date))
        holidays = {h['holiday_date'] for h in cursor.fetchall()}
        
        while current_date <= end_date:
            if current_date.weekday() < 5 and current_date not in holidays:  # Monday-Friday (0-4) and not a holiday
                working_days += 1
                working_dates.append(current_date)
            current_date += timedelta(days=1)
        logger.debug(f"Calculated {working_days} working days from {start_date} to {end_date}")
        return working_days, working_dates
    except pymysql.MySQLError as e:
        logger.error(f"Database error in get_working_days: {e}")
        raise
    except Exception as e:
        logger.error(f"Unexpected error in get_working_days: {e}")
        raise

def get_used_leave_days_for_month(cursor, emp_id, leave_type, year, month):
    """Calculates the number of approved leave days for a specific month, handling leaves that span months."""
    month_start = date(year, month, 1)
    if month == 12:
        month_end = date(year, month, 31)
    else:
        month_end = date(year, month + 1, 1) - timedelta(days=1)

    cursor.execute("""
        SELECT start_date, end_date, days
        FROM individual_leave_history
        WHERE emp_id = %s AND used_leave_type = %s AND status = 'approved'
        AND start_date <= %s AND end_date >= %s
    """, (emp_id, leave_type, month_end, month_start))
    
    overlapping_leaves = cursor.fetchall()
    used_days_in_month = 0

    for leave in overlapping_leaves:
        overlap_start = max(leave['start_date'], month_start)
        overlap_end = min(leave['end_date'], month_end)
        
        if overlap_end >= overlap_start:
            working_days_in_overlap, _ = get_working_days(overlap_start, overlap_end, cursor)
            used_days_in_month += working_days_in_overlap
            
    return used_days_in_month


def adjust_date_ranges(start_date, days, working_dates):
    if days <= 0:
        # Find the last working day before start_date if possible
        # This case should be handled carefully, returning a sensible default.
        return start_date - timedelta(days=1)
    selected_days = working_dates[:days]
    if not selected_days:
        return start_date # Should not happen if days > 0
    return selected_days[-1]

def split_into_financial_years(start_date, end_date):
    years = []
    current_date = start_date
    while current_date <= end_date:
        fy_start_year = get_financial_year(current_date)
        year_end = get_financial_year_end(fy_start_year)
        segment_end = min(year_end, end_date)
        years.append({
            'start_date': current_date,
            'end_date': segment_end,
            'year': fy_start_year
        })
        current_date = segment_end + timedelta(days=1)
    return years

def renew_annual_leaves(emp_id, leave_type, cursor, financial_year, gender=None):
    cursor.execute(
        'SELECT max_leaves_per_year, max_leaves_per_month, gender_restriction, max_occurrences FROM leave_policy WHERE leave_type = %s',
        (leave_type,)
    )
    policy = cursor.fetchone()
    if not policy:
        logger.error(f"No policy for {leave_type}")
        return False

    # This function should ONLY handle ANNUAL leaves. Monthly leaves are dynamic.
    is_monthly = policy.get('max_leaves_per_month') and policy.get('max_leaves_per_month') > 0
    if is_monthly:
        logger.debug(f"Skipping balance initialization for monthly leave type: {leave_type}")
        return True # Not an error, just skipping.
        
    max_leaves = policy['max_leaves_per_year']
    gender_restriction = policy['gender_restriction']
    max_occurrences = policy['max_occurrences']

    if max_leaves is None:
        logger.debug(f"Skipping balance initialization for leave type with no annual limit: {leave_type}")
        return True

    if gender_restriction and gender != gender_restriction:
        logger.debug(f"Employee {emp_id} ineligible for {leave_type} due to gender restriction")
        return False
    
    if max_occurrences:
        cursor.execute(
            'SELECT COUNT(*) as count FROM individual_leave_history WHERE emp_id = %s AND leave_type = %s AND status = %s',
            (emp_id, leave_type, 'approved')
        )
        occurrence_count = cursor.fetchone()['count']
        if occurrence_count >= max_occurrences:
            logger.error(f"Employee {emp_id} has exceeded {leave_type} occurrences")
            return False

    expiry_date = get_financial_year_end(financial_year)

    cursor.execute(
        'SELECT 1 FROM leave_balance WHERE emp_id = %s AND leave_type = %s AND expiry_date = %s',
        (emp_id, leave_type, expiry_date)
    )
    if cursor.fetchone():
        logger.debug(f"Annual leave balance for {leave_type} already initialized for emp_id {emp_id} in FY {financial_year}")
        return True

    cursor.execute(
        """
        INSERT INTO leave_balance (emp_id, leave_type, remaining_leaves, expiry_date)
        VALUES (%s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE remaining_leaves = VALUES(remaining_leaves), expiry_date = VALUES(expiry_date)
        """,
        (emp_id, leave_type, max_leaves, expiry_date)
    )
    logger.debug(f"Renewed annual {leave_type} leave for emp_id: {emp_id}, {max_leaves} leaves, for FY {financial_year} (expiry: {expiry_date})")
    return True

def core_initialize_leave_balances(cursor, financial_year):
    try:
        cursor.execute("SELECT emp_id, gender FROM Employee WHERE employee_status = 'Active'")
        employees = cursor.fetchall()
        cursor.execute("SELECT leave_type, max_leaves_per_year, max_leaves_per_month, gender_restriction FROM leave_policy")
        leave_policies = cursor.fetchall()

        for employee in employees:
            emp_id = employee['emp_id']
            gender = employee['gender']

            for policy in leave_policies:
                leave_type = policy['leave_type']
                max_leaves_per_year = policy['max_leaves_per_year']
                max_leaves_per_month = policy['max_leaves_per_month']
                gender_restriction = policy['gender_restriction']

                # Skip if gender restriction doesn't match
                if gender_restriction and gender_restriction != gender:
                    continue

                # Initialize annual leave balances
                if max_leaves_per_year:
                    renew_annual_leaves(cursor, emp_id, leave_type, max_leaves_per_year, financial_year)

                # Initialize monthly leave balances
                if max_leaves_per_month:
                    current_year = datetime.now().year
                    current_month = datetime.now().month
                    month_str = f"{current_year}-{current_month:02d}"
                    cursor.execute("""
                        INSERT INTO monthly_leave_balance (emp_id, leave_type, days_remaining, month)
                        VALUES (%s, %s, %s, %s)
                        ON DUPLICATE KEY UPDATE days_remaining = %s
                    """, (emp_id, leave_type, max_leaves_per_month, month_str, max_leaves_per_month))

        return {"message": "Leave balances initialized successfully for all employees."}

    except Exception as e:
        logger.error(f"Error initializing leave balances: {str(e)}")
        return {"error": f"An unexpected error occurred: {str(e)}"}, 500
    


def core_initialize_monthly_leave_balances(cursor, year, month):
    """Initialize monthly leave balances for all active employees, checking for existing balances."""
    try:
        cursor.execute("SELECT emp_id, gender FROM Employee WHERE employee_status = 'Active'")
        employees = cursor.fetchall()
        cursor.execute("SELECT leave_type, max_leaves_per_month, gender_restriction FROM leave_policy WHERE max_leaves_per_month > 0")
        leave_policies = cursor.fetchall()

        month_str = f"{year}-{month:02d}"
        for employee in employees:
            emp_id = employee['emp_id']
            gender = employee['gender'].lower() if employee['gender'] else None

            for policy in leave_policies:
                leave_type = policy['leave_type']
                max_leaves_per_month = policy['max_leaves_per_month']
                gender_restriction = policy['gender_restriction']

                if gender_restriction and gender_restriction.lower() != gender:
                    logger.debug(f"Skipping leave_type {leave_type} for emp_id {emp_id} due to gender restriction")
                    continue

                # Check if balance already exists for this employee, leave type, and month
                cursor.execute(
                    "SELECT 1 FROM monthly_leave_balance WHERE emp_id = %s AND leave_type = %s AND month = %s",
                    (emp_id, leave_type, month_str)
                )
                if cursor.fetchone():
                    logger.debug(f"Monthly leave balance for {leave_type} already exists for emp_id {emp_id} in {month_str}")
                    continue

                used_days = get_used_leave_days_for_month(cursor, emp_id, leave_type, year, month)
                remaining_days = max(0, max_leaves_per_month - used_days)

                cursor.execute("""
                    INSERT INTO monthly_leave_balance (emp_id, leave_type, days_remaining, month)
                    VALUES (%s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE days_remaining = %s
                """, (emp_id, leave_type, remaining_days, month_str, remaining_days))
                logger.debug(f"Initialized monthly leave balance for {leave_type}: {remaining_days} days for emp_id {emp_id} in {month_str}")

        logger.info(f"Monthly leave balances initialized for all eligible employees for {month_str}")
        return True
    except Exception as e:
        logger.error(f"Error initializing monthly leave balances for {month_str}: {str(e)}")
        return False
    
def initialize_new_employee_leaves(emp_id, cursor):
    """Initializes leave balances for a newly added employee for the current financial year and current month."""
    try:
        cursor.execute("SELECT gender, employee_status FROM Employee WHERE emp_id = %s", (emp_id,))
        employee = cursor.fetchone()
        if not employee:
            logger.error(f"Cannot initialize leaves, employee not found: {emp_id}")
            return False
        if employee.get('employee_status', 'Inactive').lower() != 'active':
            logger.info(f"Skipping leave initialization for inactive employee: {emp_id}")
            return True

        current_fy = get_financial_year(datetime.now().date())
        current_year = datetime.now().year
        current_month = datetime.now().month
        month_str = f"{current_year}-{current_month:02d}"
        gender = employee['gender'].lower() if employee['gender'] else None

        # Fetch all leave policies
        cursor.execute("SELECT leave_type, max_leaves_per_year, max_leaves_per_month, gender_restriction FROM leave_policy")
        policies = cursor.fetchall()

        for policy in policies:
            leave_type = policy['leave_type']
            max_leaves_per_year = policy['max_leaves_per_year']
            max_leaves_per_month = policy['max_leaves_per_month']
            gender_restriction = policy['gender_restriction']

            # Skip if gender restriction doesn't match
            if gender_restriction and gender_restriction.lower() != gender:
                logger.debug(f"Skipping leave_type {leave_type} for emp_id {emp_id} due to gender restriction")
                continue

            # Initialize annual leave balances
            if max_leaves_per_year:
                if not renew_annual_leaves(emp_id, leave_type, cursor, current_fy, gender=gender):
                    logger.error(f"Failed to initialize annual leave {leave_type} for emp_id {emp_id}")
                    return False

            # Initialize monthly leave balances
            if max_leaves_per_month and max_leaves_per_month > 0:
                cursor.execute(
                    """
                    INSERT INTO monthly_leave_balance (emp_id, leave_type, days_remaining, month)
                    VALUES (%s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE days_remaining = %s
                    """,
                    (emp_id, leave_type, max_leaves_per_month, month_str, max_leaves_per_month)
                )
                logger.debug(f"Initialized monthly leave balance for {leave_type}: {max_leaves_per_month} days for emp_id {emp_id} in {month_str}")

        logger.info(f"Leave balances initialized for new employee {emp_id} for FY {current_fy} and month {month_str}")
        return True
    except Exception as e:
        logger.error(f"Error initializing leaves for new employee {emp_id}: {e}")
        return False

def initialize_employee_monthly_leave_balance(cursor, emp_id, leave_type, year, month):
    """Initialize monthly leave balance for a specific employee and leave type if it doesn't exist."""
    try:
        cursor.execute("SELECT gender FROM Employee WHERE emp_id = %s AND employee_status = 'Active'", (emp_id,))
        employee = cursor.fetchone()
        if not employee:
            return {"error": f"Employee {emp_id} not found or inactive"}, 404

        gender = employee['gender'].lower() if employee['gender'] else None
        cursor.execute(
            "SELECT max_leaves_per_month, gender_restriction FROM leave_policy WHERE leave_type = %s",
            (leave_type,)
        )
        policy = cursor.fetchone()
        if not policy or policy['max_leaves_per_month'] <= 0:
            return {"error": f"No monthly leave policy for {leave_type}"}, 400

        if policy['gender_restriction'] and policy['gender_restriction'].lower() != gender:
            return {"error": f"Leave type {leave_type} restricted by gender"}, 403

        month_str = f"{year}-{month:02d}"
        cursor.execute(
            "SELECT 1 FROM monthly_leave_balance WHERE emp_id = %s AND leave_type = %s AND month = %s",
            (emp_id, leave_type, month_str)
        )
        if cursor.fetchone():
            logger.debug(f"Monthly leave balance for {leave_type} already exists for emp_id {emp_id} in {month_str}")
            return {"message": f"Monthly leave balance already exists for {leave_type} in {month_str}"}

        used_days = get_used_leave_days_for_month(cursor, emp_id, leave_type, year, month)
        remaining_days = max(0, policy['max_leaves_per_month'] - used_days)

        cursor.execute("""
            INSERT INTO monthly_leave_balance (emp_id, leave_type, days_remaining, month)
            VALUES (%s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE days_remaining = %s
        """, (emp_id, leave_type, remaining_days, month_str, remaining_days))
        logger.debug(f"Initialized monthly leave balance for {leave_type}: {remaining_days} days for emp_id {emp_id} in {month_str}")
        return {"message": f"Monthly leave balance initialized for {leave_type} in {month_str}"}
    except Exception as e:
        logger.error(f"Error initializing monthly leave balance for emp_id {emp_id}, leave_type {leave_type}: {str(e)}")
        return {"error": f"An unexpected error occurred: {str(e)}"}, 500
    
# --- NEW HELPER FUNCTIONS (Place near the top of the file) ---

def _update_payroll_for_lop(cursor, emp_id, start_date, end_date):
    """
    Updates the lop_days column in the payroll table for existing records matching emp_id and salary_month.
    Does not insert new records if no matching record exists.
    """
    try:
        _, working_dates = get_working_days(start_date, end_date, cursor)
        
        # Group LOP days by month
        lop_by_month = {}
        for day in working_dates:
            salary_month = day.strftime('%Y-%m')
            if salary_month not in lop_by_month:
                lop_by_month[salary_month] = 0
            lop_by_month[salary_month] += 1
            
        # Update payroll table for each affected month only if a record exists
        for month_str, days_count in lop_by_month.items():
            # Check if a payroll record exists for the emp_id and salary_month
            cursor.execute(
                "SELECT 1 FROM payroll WHERE emp_id = %s AND salary_month = %s",
                (emp_id, month_str)
            )
            if cursor.fetchone():
                # Update lop_days for the existing record
                cursor.execute(
                    """
                    UPDATE payroll 
                    SET lop_days = lop_days + %s
                    WHERE emp_id = %s AND salary_month = %s
                    """,
                    (days_count, emp_id, month_str)
                )
                logger.info(f"Updated lop_days by {days_count} for emp_id {emp_id}, salary_month {month_str}.")
            else:
                logger.info(f"No payroll record found for emp_id {emp_id}, salary_month {month_str}. Skipping update.")
        
        logger.info(f"Processed LOP days for emp_id {emp_id}: {lop_by_month}.")
    except pymysql.MySQLError as e:
        logger.error(f"Failed to update payroll for LOP. emp_id: {emp_id}. Error: {e}")
        raise  # Re-raise to ensure transaction is rolled back

def _initialize_balances_for_policy(cursor, leave_type):
    """
    Initializes or resets balances for a specific ANNUAL leave policy for all active employees.
    Used when a policy is added or updated.
    """
    cursor.execute("SELECT * FROM leave_policy WHERE leave_type = %s", (leave_type,))
    policy = cursor.fetchone()
    # If it's not an annual policy, do nothing.
    if not policy or not policy.get('max_leaves_per_year'):
        return

    max_leaves = policy['max_leaves_per_year']
    gender_restriction = policy.get('gender_restriction')
    current_fy = get_financial_year(datetime.now().date())
    fy_end = get_financial_year_end(current_fy)
    
    cursor.execute("SELECT emp_id, gender FROM Employee WHERE employee_status = 'Active'")
    employees = cursor.fetchall()

    for emp in employees:
        is_eligible = not gender_restriction or (emp.get('gender') and emp.get('gender').lower() == gender_restriction)
        if is_eligible:
            # Using INSERT...ON DUPLICATE KEY UPDATE to handle both new and existing balances.
            cursor.execute("""
                INSERT INTO leave_balance (emp_id, leave_type, remaining_leaves, expiry_date)
                VALUES (%s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE remaining_leaves = VALUES(remaining_leaves)
            """, (emp['emp_id'], leave_type, max_leaves, fy_end))
    logger.info(f"Initialized/Reset balances for annual leave '{leave_type}' for all eligible employees.")

def award_compensatory_off(emp_id, work_date, cursor):
    """Awards a compensatory off for work >9 hours on a weekend or holiday."""
    try:
        cursor.execute(
            "SELECT holiday_date FROM company_holidays WHERE holiday_date = %s",
            (work_date,)
        )
        is_holiday = cursor.fetchone() is not None
        is_weekend = work_date.weekday() >= 5

        if not (is_holiday or is_weekend):
            return False

        cursor.execute(
            """
            SELECT total_daily_duration 
            FROM attendance 
            WHERE employee_id = %s AND punch_date = %s
            """,
            (emp_id, work_date)
        )
        attendance = cursor.fetchone()
        if not attendance:
            return False

        duration_str = attendance['total_daily_duration']
        try:
            # --- REPLACEMENT LOGIC ---
            # Extracts all numbers from the string: "9hrs 57min 18sec" -> ['9', '57', '18']
            parts = re.findall(r'\d+', duration_str)
            if len(parts) >= 3:
                hours, minutes, seconds = map(int, parts[:3])
            elif len(parts) == 2:
                hours, minutes = map(int, parts)
                seconds = 0
            elif len(parts) == 1:
                hours = int(parts[0])
                minutes, seconds = 0, 0
            else: # If no numbers are found, cannot calculate
                logger.warning(f"Could not parse duration string for emp_id {emp_id} on {work_date}: {duration_str}")
                return False
            
            total_hours = hours + minutes / 60 + seconds / 3600
        except ValueError:
            logger.error(f"Invalid duration format for emp_id {emp_id} on {work_date}: {duration_str}")
            return False

        if total_hours <= 9:
            return False

        last_day_of_month = (work_date.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        is_last_week = work_date >= last_day_of_month - timedelta(days=6)
        if is_last_week:
            next_month = work_date.replace(day=1) + timedelta(days=32)
            expiry_date = (next_month.replace(day=1) - timedelta(days=1))
        else:
            expiry_date = last_day_of_month

        cursor.execute(
            """
            INSERT INTO compensatory_off_log (emp_id, work_date, awarded_date, expiry_date, status)
            VALUES (%s, %s, %s, %s, 'active')
            """,
            (emp_id, work_date, datetime.now().date(), expiry_date)
        )
        logger.info(f"Awarded 1 compensatory off to emp_id {emp_id} for work on {work_date}, expires {expiry_date}")
        return True
    except pymysql.MySQLError as e:
        logger.error(f"Error awarding compensatory off for emp_id {emp_id} on {work_date}: {e}")
        raise

def get_available_comp_offs(emp_id, cursor, as_of_date=None):
    """Returns counts of active comp-offs for the current month and future months."""
    if as_of_date is None:
        as_of_date = datetime.now().date()
    try:
        current_year = as_of_date.year
        current_month = as_of_date.month
        # Calculate the last day of the current month
        next_month = as_of_date.replace(day=1) + timedelta(days=32)
        last_day_current_month = next_month.replace(day=1) - timedelta(days=1)

        # Comp-offs expiring in the current month
        cursor.execute(
            """
            SELECT COUNT(*) as count 
            FROM compensatory_off_log 
            WHERE emp_id = %s AND status = 'active' 
            AND expiry_date >= %s AND expiry_date <= %s
            """,
            (emp_id, as_of_date, last_day_current_month)
        )
        current_month_count = cursor.fetchone()['count']

        # Comp-offs expiring in future months
        cursor.execute(
            """
            SELECT COUNT(*) as count 
            FROM compensatory_off_log 
            WHERE emp_id = %s AND status = 'active' 
            AND expiry_date > %s
            """,
            (emp_id, last_day_current_month)
        )
        future_months_count = cursor.fetchone()['count']

        return {
            'current_month': current_month_count,
            'future_months': future_months_count
        }
    except pymysql.MySQLError as e:
        logger.error(f"Error fetching comp-off balance for emp_id {emp_id}: {e}")
        raise

def consume_comp_off(emp_id, leave_date, cursor):
    """Consumes one comp-off for the given leave date, marking the earliest available as used."""
    try:
        cursor.execute(
            """
            UPDATE compensatory_off_log 
            SET status = 'used', used_date = %s
            WHERE emp_id = %s AND status = 'active' AND expiry_date >= %s
            ORDER BY awarded_date ASC LIMIT 1
            """,
            (leave_date, emp_id, leave_date)
        )
        if cursor.rowcount == 0:
            return False
        logger.info(f"Consumed 1 comp-off for emp_id {emp_id} on {leave_date}")
        return True
    except pymysql.MySQLError as e:
        logger.error(f"Error consuming comp-off for emp_id {emp_id} on {leave_date}: {e}")
        raise

def automated_comp_off_awarding():
    """Scheduled task to award comp-offs daily at 11 PM for the CURRENT day's work."""
    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed for automated comp-off awarding")
        return

    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)
        
        # --- THIS IS THE KEY CHANGE ---
        # Instead of yesterday, we now check the current date.
        today = datetime.now().date()
        
        cursor.execute("SELECT emp_id FROM Employee WHERE employee_status = 'Active'")
        employees = cursor.fetchall()

        for employee in employees:
            emp_id = employee['emp_id']
            try:
                # The function is called with `today` instead of `yesterday`
                if award_compensatory_off(emp_id, today, cursor):
                    cursor.execute(
                        "SELECT email, first_name, last_name FROM Employee WHERE emp_id = %s",
                        (emp_id,)
                    )
                    emp = cursor.fetchone()
                    if emp:
                        email_body = (f"Dear {emp['first_name']} {emp['last_name']},\n"
                                      f"You have been awarded a compensatory off for working on {today}.")
                        send_status_email(emp['email'], "Compensatory Off Awarded", email_body)
            except pymysql.MySQLError as e:
                logger.error(f"Error processing comp-off for emp_id {emp_id} on {today}: {e}")
                continue

        conn.commit()
        # Updated log message for clarity
        logger.info(f"Completed automated comp-off awarding for {today}")
    except pymysql.MySQLError as e:
        logger.error(f"Database error in automated comp-off awarding: {e}")
        conn.rollback()
    except Exception as e:
        logger.error(f"Unexpected error in automated comp-off awarding: {e}")
        conn.rollback()
    finally:
        conn.close()



@leave_bp.route('/initialize_leave_balances', methods=['POST'])
def initialize_leave_balances():
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'message': 'Token missing'}), 401
    emp_id = decode_jwt(token_header)
    if not emp_id:
        return jsonify({'message': 'Invalid or expired token'}), 401
    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (emp_id,)
        )
        user_role = cursor.fetchone()
        if not user_role or user_role['user_role'].lower() not in ['admin']:
            return jsonify({'message': 'Only Admin can initialize leave balances'}), 403
        
        current_fy = get_financial_year(datetime.now().date())
        success = core_initialize_leave_balances(cursor, current_fy)
        if success:
            conn.commit()
            logger.info(f"Annual leave balances initialized for all employees for financial year {current_fy}")
            return jsonify({'message': f'Annual leave balances initialized for all employees for financial year {current_fy}'}), 200
        else:
            conn.rollback()
            return jsonify({'message': 'Failed to initialize leave balances'}), 500
    except pymysql.MySQLError as e:
        logger.error(f"Database error in /initialize_leave_balances: {e}")
        conn.rollback()
        return jsonify({'message': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /initialize_leave_balances: {e}")
        conn.rollback()
        return jsonify({'message': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

# --- NEW LEAVE POLICY MANAGEMENT ROUTES (Replace the old /update_leave_policy) ---

@leave_bp.route('/leave_policy/add', methods=['POST'])
def add_leave_policy():
    token_header = request.headers.get('Authorization')
    if not token_header: return jsonify({'message': 'Token missing'}), 401
    actor_emp_id = decode_jwt(token_header)
    if not actor_emp_id: return jsonify({'message': 'Invalid token'}), 401

    data = request.get_json()
    if not data or 'leave_type' not in data:
        return jsonify({'message': 'Request body must be a JSON object with at least a "leave_type"'}), 400

    conn = get_db_connection()
    if not conn: return jsonify({'message': 'Database connection failed'}), 500
    
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s', (actor_emp_id,))
        actor_role = cursor.fetchone()
        if not actor_role or actor_role.get('user_role', '').lower() != 'admin':
            return jsonify({'message': 'Only Admin can add policies'}), 403

        cols = data.keys()
        vals = [data.get(c) for c in cols]
        placeholders = ', '.join(['%s'] * len(cols))
        
        cursor.execute(f"INSERT INTO leave_policy ({', '.join(cols)}) VALUES ({placeholders})", vals)
        
        # If the new policy is an annual leave, initialize balances for all employees for it.
        if data.get('max_leaves_per_year') and data.get('max_leaves_per_year') > 0:
            _initialize_balances_for_policy(cursor, data['leave_type'])

        conn.commit()
        return jsonify({'message': f"Leave policy '{data['leave_type']}' added successfully."}), 201

    except pymysql.MySQLError as e:
        conn.rollback()
        if e.args[0] == 1062: # Duplicate entry
            return jsonify({'message': f"A leave policy with type '{data['leave_type']}' already exists."}), 409
        return jsonify({'message': f'Database error: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

@leave_bp.route('/leave_policy/reset', methods=['DELETE'])
def reset_leave_policies():
    token_header = request.headers.get('Authorization')
    if not token_header: return jsonify({'message': 'Token missing'}), 401
    actor_emp_id = decode_jwt(token_header)
    if not actor_emp_id: return jsonify({'message': 'Invalid token'}), 401

    conn = get_db_connection()
    if not conn: return jsonify({'message': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute('SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s', (actor_emp_id,))
        actor_role = cursor.fetchone()
        if not actor_role or actor_role.get('user_role', '').lower() != 'admin':
            return jsonify({'message': 'Only Admin can reset all policies'}), 403
        
        # This order is important to avoid foreign key constraint issues
        cursor.execute("DELETE FROM leave_balance")
        cursor.execute("DELETE FROM leave_policy")
        conn.commit()
        return jsonify({'message': 'All leave policies and associated annual leave balances have been successfully deleted.'}), 200

    except Exception as e:
        conn.rollback()
        logger.error(f"Error in /leave_policy/reset: {e}")
        return jsonify({'message': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

@leave_bp.route('/leave_policy/update/<string:leave_type>', methods=['PUT'])
def update_leave_policy(leave_type):
    token_header = request.headers.get('Authorization')
    if not token_header: return jsonify({'message': 'Token missing'}), 401
    actor_emp_id = decode_jwt(token_header)
    if not actor_emp_id: return jsonify({'message': 'Invalid token'}), 401

    data = request.get_json()
    if not data:
        return jsonify({'message': 'Request body cannot be empty'}), 400

    conn = get_db_connection()
    if not conn: return jsonify({'message': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute('SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s', (actor_emp_id,))
        actor_role = cursor.fetchone()
        if not actor_role or actor_role.get('user_role', '').lower() != 'admin':
            return jsonify({'message': 'Only Admin can update policies'}), 403

        update_fields = [f"{key} = %s" for key in data.keys()]
        params = list(data.values())
        params.append(leave_type)

        cursor.execute(f"UPDATE leave_policy SET {', '.join(update_fields)} WHERE leave_type = %s", params)

        if cursor.rowcount == 0:
            return jsonify({'message': f"No leave policy found with type '{leave_type}'."}), 404

        # If an annual leave value was changed, re-initialize balances for that policy.
        if 'max_leaves_per_year' in data:
            _initialize_balances_for_policy(cursor, leave_type)

        conn.commit()
        return jsonify({'message': f"Leave policy '{leave_type}' updated successfully."}), 200

    except Exception as e:
        conn.rollback()
        logger.error(f"Error in /leave_policy/update: {e}")
        return jsonify({'message': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

# In leave.py

@leave_bp.route('/apply_leave', methods=['POST'])
def apply_leave():
    token_header = request.headers.get('Authorization')
    if not token_header: return jsonify({'message': 'Token missing'}), 401
    emp_id = decode_jwt(token_header)
    if not emp_id: return jsonify({'message': 'Invalid or expired token'}), 401

    if request.is_json:
        data = request.get_json()
        document = None
        document_type = None
    else:
        data = request.form.to_dict()
        document_file = request.files.get('document')
        document = document_file.read() if document_file and document_file.filename else None
        document_type = None
        if document:
            if document_file.filename.lower().endswith(('.jpg', '.jpeg')):
                document_type = 'jpg'
            elif document_file.filename.lower().endswith('.pdf'):
                document_type = 'pdf'
            else:
                return jsonify({'message': 'Document must be a JPG or PDF file'}), 400

    leave_type = data.get('leave_type')
    start_date_str = data.get('start_date')
    end_date_str = data.get('end_date')
    reason = data.get('reason')
   
    if not all([leave_type, start_date_str, end_date_str, reason]):
        return jsonify({'message': 'Missing required fields: leave_type, start_date, end_date, reason'}), 400

    try:
        start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
        if start_date > end_date:
            return jsonify({'message': 'End date must be on or after start date'}), 400
    except ValueError:
        return jsonify({'message': 'Invalid date format. Use YYYY-MM-DD'}), 400

    conn = get_db_connection()
    if not conn: return jsonify({'message': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)
        
        cursor.execute(
            "SELECT 1 FROM individual_leave_history WHERE emp_id = %s AND status = 'approved' AND NOT (end_date < %s OR start_date > %s)",
            (emp_id, start_date, end_date)
        )
        if cursor.fetchone():
            return jsonify({'message': 'Overlapping approved leave exists for this period'}), 409

        total_working_days, working_dates_total = get_working_days(start_date, end_date, cursor)
        if total_working_days == 0:
            return jsonify({'message': 'No working days in the selected period.'}), 400

        cursor.execute('SELECT * FROM leave_policy WHERE leave_type = %s', (leave_type,))
        policy = cursor.fetchone()
        
        leave_records = []
        future_leave_records = []
        current_fy = get_financial_year(datetime.now().date())

        if start_date == end_date:
            used_leave_type = leave_type
            status = 'pending'
            year, month = start_date.year, start_date.month

            if leave_type == 'sick':
                if policy and policy.get('max_leaves_per_month', 0) > 0:
                    result = initialize_employee_monthly_leave_balance(cursor, emp_id, 'sick', year, month)
                    if 'error' in result:
                        conn.rollback()
                        return jsonify(result), result.get('status', 500)
                    cursor.execute(
                        "SELECT days_remaining FROM monthly_leave_balance WHERE emp_id = %s AND leave_type = %s AND month = %s",
                        (emp_id, 'sick', f"{year}-{month:02d}")
                    )
                    balance = cursor.fetchone()
                    available_sick = float(balance['days_remaining']) if balance else policy.get('max_leaves_per_month', 0)
                    if available_sick >= 1:
                        used_leave_type = 'sick'
                    else:
                        # --- FIX STARTS HERE ---
                        available_compoff_counts = get_available_comp_offs(emp_id, cursor, start_date)
                        total_available_compoffs = available_compoff_counts['current_month'] + available_compoff_counts['future_months']
                        if total_available_compoffs >= 1:
                        # --- FIX ENDS HERE ---
                            used_leave_type = 'compensatory_off'
                        else:
                            used_leave_type = 'loss_of_pay'
                else:
                    used_leave_type = 'loss_of_pay'
            elif leave_type == 'compensatory_off':
                # --- FIX STARTS HERE ---
                available_compoff_counts = get_available_comp_offs(emp_id, cursor, start_date)
                total_available_compoffs = available_compoff_counts['current_month'] + available_compoff_counts['future_months']
                if total_available_compoffs >= 1:
                # --- FIX ENDS HERE ---
                    used_leave_type = 'compensatory_off'
                else:
                    used_leave_type = 'loss_of_pay'
            else:
                used_leave_type = 'loss_of_pay'

            record = {
                'leave_type': leave_type,
                'used_leave_type': used_leave_type,
                'days': 1,
                'start_date': start_date,
                'end_date': end_date,
                'status': status,
                'year': get_financial_year(start_date)
            }
            if record['year'] == current_fy:
                leave_records.append(record)
            else:
                future_leave_records.append(record)
        else:
            if not policy:
                record = {
                    'leave_type': leave_type,
                    'used_leave_type': 'loss_of_pay',
                    'days': total_working_days,
                    'start_date': start_date,
                    'end_date': end_date,
                    'status': 'pending',
                    'year': get_financial_year(start_date)
                }
                if record['year'] == current_fy:
                    leave_records.append(record)
                else:
                    future_leave_records.append(record)
            else:
                if leave_type == 'sick':
                    monthly_groups = {}
                    for d in working_dates_total:
                        key = (d.year, d.month)
                        if key not in monthly_groups:
                            monthly_groups[key] = []
                        monthly_groups[key].append(d)

                    for (year, month), dates_in_month in monthly_groups.items():
                        days_needed = len(dates_in_month)
                        result = initialize_employee_monthly_leave_balance(cursor, emp_id, 'sick', year, month)
                        if 'error' in result and result.get('status', 500) != 404:
                         # We check the status code because a 404/inactive user is a valid state.
                            if 'Employee' not in result.get('error', ''):
                                conn.rollback()
                                return jsonify(result), result.get('status', 500)
                        cursor.execute(
                            "SELECT days_remaining FROM monthly_leave_balance WHERE emp_id = %s AND leave_type = %s AND month = %s",
                            (emp_id, 'sick', f"{year}-{month:02d}")
                        )
                        balance = cursor.fetchone()
                        available_sick = float(balance['days_remaining']) if balance else 0
                        sick_days = min(days_needed, int(available_sick))

                        if sick_days > 0:
                            record = {
                                'leave_type': leave_type,
                                'used_leave_type': 'sick',
                                'days': sick_days,
                                'start_date': dates_in_month[0],
                                'end_date': adjust_date_ranges(dates_in_month[0], sick_days, dates_in_month),
                                'status': 'pending',
                                'year': get_financial_year(dates_in_month[0])
                            }
                            if record['year'] == current_fy:
                                leave_records.append(record)
                            else:
                                future_leave_records.append(record)
                            days_needed -= sick_days
                            dates_in_month = dates_in_month[sick_days:]

                        if days_needed > 0:
                            # --- FIX STARTS HERE ---
                            available_compoff_counts = get_available_comp_offs(emp_id, cursor, dates_in_month[0])
                            total_available_compoffs = available_compoff_counts['current_month'] + available_compoff_counts['future_months']
                            compoff_days = min(days_needed, total_available_compoffs)
                            # --- FIX ENDS HERE ---
                            if compoff_days > 0:
                                record = {
                                    'leave_type': leave_type,
                                    'used_leave_type': 'compensatory_off',
                                    'days': compoff_days,
                                    'start_date': dates_in_month[0],
                                    'end_date': adjust_date_ranges(dates_in_month[0], compoff_days, dates_in_month),
                                    'status': 'pending',
                                    'year': get_financial_year(dates_in_month[0])
                                }
                                if record['year'] == current_fy:
                                    leave_records.append(record)
                                else:
                                    future_leave_records.append(record)
                                days_needed -= compoff_days
                                dates_in_month = dates_in_month[compoff_days:]

                        if days_needed > 0:
                            record = {
                                'leave_type': leave_type,
                                'used_leave_type': 'loss_of_pay',
                                'days': days_needed,
                                'start_date': dates_in_month[0],
                                'end_date': dates_in_month[-1],
                                'status': 'pending',
                                'year': get_financial_year(dates_in_month[0])
                            }
                            if record['year'] == current_fy:
                                leave_records.append(record)
                            else:
                                future_leave_records.append(record)
                elif leave_type == 'compensatory_off':
                    for segment in split_into_financial_years(start_date, end_date):
                        segment_days, working_dates_in_segment = get_working_days(segment['start_date'], segment['end_date'], cursor)
                        if segment_days == 0:
                            continue
                        days_needed = segment_days
                        # --- FIX STARTS HERE ---
                        available_compoff_counts = get_available_comp_offs(emp_id, cursor, segment['start_date'])
                        total_available_compoffs = available_compoff_counts['current_month'] + available_compoff_counts['future_months']
                        compoff_days = min(days_needed, total_available_compoffs)
                        # --- FIX ENDS HERE ---
                        if compoff_days > 0:
                            record = {
                                'leave_type': leave_type,
                                'used_leave_type': 'compensatory_off',
                                'days': compoff_days,
                                'start_date': segment['start_date'],
                                'end_date': adjust_date_ranges(segment['start_date'], compoff_days, working_dates_in_segment),
                                'status': 'pending',
                                'year': segment['year']
                            }
                            if record['year'] == current_fy:
                                leave_records.append(record)
                            else:
                                future_leave_records.append(record)
                            days_needed -= compoff_days
                            working_dates_in_segment = working_dates_in_segment[compoff_days:]

                        if days_needed > 0:
                            record = {
                                'leave_type': leave_type,
                                'used_leave_type': 'loss_of_pay',
                                'days': days_needed,
                                'start_date': working_dates_in_segment[0] if working_dates_in_segment else segment['start_date'],
                                'end_date': segment['end_date'],
                                'status': 'pending',
                                'year': segment['year']
                            }
                            if record['year'] == current_fy:
                                leave_records.append(record)
                            else:
                                future_leave_records.append(record)
                else:
                    for segment in split_into_financial_years(start_date, end_date):
                        segment_days, working_dates_in_segment = get_working_days(segment['start_date'], segment['end_date'], cursor)
                        if segment_days == 0:
                            continue
                        record = {
                            'leave_type': leave_type,
                            'used_leave_type': 'loss_of_pay',
                            'days': segment_days,
                            'start_date': segment['start_date'],
                            'end_date': segment['end_date'],
                            'status': 'pending',
                            'year': segment['year']
                        }
                        if record['year'] == current_fy:
                            leave_records.append(record)
                        else:
                            future_leave_records.append(record)

        if not leave_records and not future_leave_records:
            return jsonify({'message': 'Leave application could not be processed.'}), 400

        leave_ids = []
        for record in leave_records:
            cursor.execute(
                """
                INSERT INTO individual_leave_history
                (emp_id, leave_type, start_date, end_date, days, reason, status, applied_date, used_leave_type, document, document_type)
                VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), %s, %s, %s)
                """,
                (emp_id, record['leave_type'], record['start_date'], record['end_date'], record['days'], reason, record['status'], record['used_leave_type'], document, document_type)
            )
            leave_ids.append(cursor.lastrowid)

        for record in future_leave_records:
            cursor.execute(
                """
                INSERT INTO future_leave_log
                (emp_id, leave_type, start_date, end_date, days, reason, used_leave_type, year, status, applied_date, document, document_type)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), %s, %s)
                """,
                (emp_id, record['leave_type'], record['start_date'], record['end_date'], record['days'], reason, record['used_leave_type'], record['year'], record['status'], document, document_type)
            )
            leave_ids.append(cursor.lastrowid)
        
        cursor.execute(
            "SELECT first_name, last_name, email FROM Employee WHERE emp_id = %s",
            (emp_id,)
        )
        employee = cursor.fetchone()
        cursor.execute(
            "SELECT email FROM Employee WHERE emp_id = (SELECT reporting_manager FROM Employee WHERE emp_id = %s)",
            (emp_id,)
        )
        cursor.execute(
            """
            SELECT 
                mgr.first_name, 
                mgr.email 
            FROM 
                Employee AS emp
            JOIN 
                Employee AS mgr ON emp.reporting_manager = mgr.emp_id
            WHERE 
                emp.emp_id = %s
            """,
            (emp_id,)
        )
        manager = cursor.fetchone()
        
        if employee and manager:
            employee_name = f"{employee['first_name']} {employee['last_name']}"
            subject = f"New Leave Application from {employee_name}"
            start_date_formatted = start_date.strftime('%d-%b-%Y')
            end_date_formatted = end_date.strftime('%d-%b-%Y')
            leave_type_formatted = leave_type.replace('_', ' ').title()
            manager_name = manager.get('first_name') or 'Manager'
            leave_ids_str = ', '.join(map(str, leave_ids))


            email_body = f"""
Dear {manager_name},

A new leave request has been submitted for your approval.

Leave Details:
  Employee Name:        {employee_name}
  Employee ID:             {emp_id}
  Leave Type:               {leave_type_formatted}
  Leave Request ID(s):  {leave_ids_str}
  Start Date:                {start_date_formatted}
  End Date:                  {end_date_formatted}
  Total Days:                {total_working_days}
  Reason:                    {reason}

Please log in to the portal to review and take action on this request.

Thank you,
HR System
"""
            send_status_email(manager['email'], subject, email_body)
        conn.commit()
        return jsonify({
            'message': 'Leave application submitted successfully',
            'leave_ids': leave_ids
        }), 201
    except pymysql.MySQLError as e:
        logger.error(f"Database error in /apply_leave: {e}", exc_info=True)
        conn.rollback()
        return jsonify({'message': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /apply_leave: {e}", exc_info=True)
        conn.rollback()
        return jsonify({'message': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        conn.close()

@leave_bp.route('/initialize_monthly_leave_balances', methods=['POST'])
def initialize_monthly_leave_balances():
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'message': 'Token missing'}), 401
    emp_id = decode_jwt(token_header)
    if not emp_id:
        return jsonify({'message': 'Invalid or expired token'}), 401

    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (emp_id,)
        )
        user_role = cursor.fetchone()
        if not user_role or user_role['user_role'].lower() not in ['admin']:
            return jsonify({'message': 'Only Admin can initialize monthly leave balances'}), 403
        
        data = request.get_json() or {}
        year = data.get('year', datetime.now().year)
        month = data.get('month', datetime.now().month)
        
        result = core_initialize_monthly_leave_balances(cursor, year, month)
        if isinstance(result, dict) and 'error' in result:
            conn.rollback()
            return jsonify(result), result.get('status', 500)
        
        conn.commit()
        logger.info(f"Monthly leave balances initialized for {year}-{month:02d} by emp_id {emp_id}")
        return jsonify(result), 200
    except pymysql.MySQLError as e:
        conn.rollback()
        logger.error(f"Database error in /initialize_monthly_leave_balances: {e}")
        return jsonify({'message': f'Database error: {str(e)}'}), 500
    except Exception as e:
        conn.rollback()
        logger.error(f"Unexpected error in /initialize_monthly_leave_balances: {e}")
        return jsonify({'message': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

@leave_bp.route('/upload_leave_document/<int:leave_id>', methods=['POST'])
def upload_leave_document(leave_id):
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'message': 'Token missing'}), 401
    emp_id = decode_jwt(token_header)
    if not emp_id:
        return jsonify({'message': 'Invalid or expired token'}), 401
    if not request.files.get('document'):
        return jsonify({'message': 'Document file is required'}), 400
    document_file = request.files['document']
    document = document_file.read()
    document_type = None
    if document_file.filename:
        if document_file.filename.lower().endswith(('.jpg', '.jpeg')):
            document_type = 'jpg'
        elif document_file.filename.lower().endswith('.pdf'):
            document_type = 'pdf'
        else:
            return jsonify({'message': 'Document must be a JPG or PDF file'}), 400
        if not document:
            logger.warning(f"Empty document file uploaded for leave_id {leave_id}")
            return jsonify({'message': 'Empty document file uploaded'}), 400
    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)
        
        # Check individual_leave_history first
        cursor.execute(
            'SELECT emp_id, status FROM individual_leave_history WHERE id = %s',
            (leave_id,)
        )
        leave = cursor.fetchone()
        is_future_leave = False

        if not leave:
            # Check future_leave_log if not found
            cursor.execute(
                'SELECT emp_id, status FROM future_leave_log WHERE id = %s',
                (leave_id,)
            )
            leave = cursor.fetchone()
            is_future_leave = True

        if not leave:
            return jsonify({'message': 'Leave request not found'}), 404
        if leave['emp_id'] != emp_id:
            return jsonify({'message': 'Unauthorized: You can only upload documents for your own leave requests'}), 403
        if leave['status'] not in ['pending', 'approved']:
            return jsonify({'message': 'Cannot upload document for a rejected or loss_of_pay leave request'}), 403
        
        table_name = "future_leave_log" if is_future_leave else "individual_leave_history"
        cursor.execute(
            f"UPDATE {table_name} SET document = %s, document_type = %s WHERE id = %s AND emp_id = %s",
            (document, document_type, leave_id, emp_id)
        )

        if cursor.rowcount == 0:
            return jsonify({'message': 'No changes made to leave request'}), 404

        cursor.execute(
            'SELECT e.email FROM Employee e WHERE e.emp_id = (SELECT reporting_manager FROM Employee WHERE emp_id = %s)',
            (emp_id,)
        )
        manager = cursor.fetchone()
        if manager:
            email_body = f"Employee {emp_id} has uploaded a document for leave request ID {leave_id}.\n"
            send_status_email(manager['email'], 'Leave Document Uploaded', email_body)
        conn.commit()
        logger.info(f"Document uploaded for leave_id: {leave_id}, emp_id: {emp_id}, document_type: {document_type}")
        return jsonify({'message': 'Document uploaded successfully'}), 200
    except pymysql.MySQLError as e:
        logger.error(f"Database error in /upload_leave_document for leave_id {leave_id}: {e}")
        conn.rollback()
        return jsonify({'message': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /upload_leave_document for leave_id {leave_id}: {e}")
        conn.rollback()
        return jsonify({'message': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

@leave_bp.route('/pending_leave_requests/<string:manager_emp_id>', methods=['GET'])
def get_pending_leave_requests(manager_emp_id):
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'message': 'Token missing'}), 401
    actor_emp_id = decode_jwt(token_header)
    if not actor_emp_id:
        return jsonify({'message': 'Invalid or expired token'}), 401
    if actor_emp_id != manager_emp_id:
        return jsonify({'message': 'Unauthorized: Token does not match manager ID'}), 403
    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (manager_emp_id,)
        )
        user = cursor.fetchone()
        if not user or user['user_role'].lower() not in ['manager', 'hr', 'admin']:
            return jsonify({'message': 'Only Manager, HR, or Admin can view pending leave requests'}), 403
        cursor.execute(
            """
            SELECT ilh.id, ilh.emp_id, ilh.leave_type, ilh.start_date, ilh.end_date, ilh.days, ilh.reason,
                   ilh.status, ilh.applied_date, ilh.used_leave_type, ilh.document_type, 
                   e.first_name, e.last_name
            FROM individual_leave_history ilh
            JOIN Employee e ON ilh.emp_id = e.emp_id
            WHERE e.reporting_manager = %s AND ilh.status = 'pending'
            """,
            (manager_emp_id,)
        )
        requests = cursor.fetchall()
        cursor.execute(
            """
            SELECT fll.id, fll.emp_id, fll.leave_type, fll.start_date, fll.end_date, fll.days, fll.reason,
                   fll.status, fll.applied_date, fll.used_leave_type, fll.year, fll.document_type,
                   e.first_name, e.last_name
            FROM future_leave_log fll
            JOIN Employee e ON fll.emp_id = e.emp_id
            WHERE e.reporting_manager = %s AND fll.status = 'pending'
            """,
            (manager_emp_id,)
        )
        future_requests = cursor.fetchall()
        
        return jsonify({
            'message': 'Pending leave requests retrieved successfully',
            'current_year_requests': requests,
            'future_year_requests': future_requests
        }), 200
    except pymysql.MySQLError as e:
        logger.error(f"Database error in /pending_leave_requests: {e}")
        return jsonify({'message': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /pending_leave_requests: {e}")
        return jsonify({'message': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

@leave_bp.route('/get_leave_document/<int:leave_id>', methods=['GET'])
def get_leave_document(leave_id):
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'message': 'Token missing'}), 401
    actor_emp_id = decode_jwt(token_header)
    if not actor_emp_id:
        return jsonify({'message': 'Invalid or expired token'}), 401
    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (actor_emp_id,)
        )
        actor = cursor.fetchone()
        if not actor:
            return jsonify({'message': 'Requesting user not found'}), 403
        cursor.execute(
            'SELECT emp_id, document, document_type FROM individual_leave_history WHERE id = %s',
            (leave_id,)
        )
        leave = cursor.fetchone()
        if not leave:
            cursor.execute(
                'SELECT emp_id, document, document_type FROM future_leave_log WHERE id = %s',
                (leave_id,)
            )
            leave = cursor.fetchone()
        if not leave:
            return jsonify({'message': 'Leave request not found'}), 404
        if actor_emp_id != leave['emp_id']:
            cursor.execute(
                'SELECT reporting_manager FROM Employee WHERE emp_id = %s',
                (leave['emp_id'],)
            )
            manager = cursor.fetchone()
            if not manager or (manager['reporting_manager'] != actor_emp_id and actor['user_role'].lower() not in ['hr', 'admin']):
                return jsonify({'message': 'Unauthorized to view this leave document'}), 403
        if not leave.get('document'):
            return jsonify({'message': 'No document available for this leave request'}), 404
        mime_type = 'image/jpeg' if leave.get('document_type') == 'jpg' else 'application/pdf'
        return Response(
            leave['document'],
            mimetype=mime_type,
            headers={'Content-Disposition': f'inline; filename=leave_{leave_id}.{leave["document_type"]}'}
        )
    except pymysql.MySQLError as e:
        logger.error(f"Database error in /get_leave_document for leave_id {leave_id}: {e}")
        return jsonify({'message': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /get_leave_document for leave_id {leave_id}: {e}")
        return jsonify({'message': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

# In leave.py

# In leave.py

@leave_bp.route('/update_leave_status/<int:leave_id>', methods=['PUT'])
def update_leave_status(leave_id):
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'message': 'Token missing'}), 401
    actor_emp_id = decode_jwt(token_header)
    if not actor_emp_id:
        return jsonify({'message': 'Invalid or expired token'}), 401

    data = request.get_json()
    new_status = data.get('status', '').lower()
    if new_status not in ['approved', 'rejected']:
        return jsonify({'message': 'Invalid status. Must be "approved" or "rejected"'}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)

        # 1. Authorize the actor (manager/admin)
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (actor_emp_id,)
        )
        user_role = cursor.fetchone()
        if not user_role or user_role['user_role'].lower() not in ['admin', 'manager','hr']:
            return jsonify({'message': 'Only Admin or Manager can update leave status'}), 403

        # 2. Get the leave request details
        cursor.execute(
            'SELECT * FROM individual_leave_history WHERE id = %s',
            (leave_id,)
        )
        leave = cursor.fetchone()
        if not leave:
            return jsonify({'message': f'No leave found with ID {leave_id}'}), 404

        if leave['status'] == new_status:
            return jsonify({'message': f'Leave is already {new_status}'}), 400

        # 3. Handle simple rejection
        # 3. Handle simple rejection
        if new_status == 'rejected':
            cursor.execute('UPDATE individual_leave_history SET status = %s, modified_by = %s WHERE id = %s',
                        (new_status, actor_emp_id, leave_id))
            
            # --- START OF NEW EMAIL CODE ---
            cursor.execute('SELECT e.first_name, e.last_name, e.email FROM Employee e WHERE e.emp_id = %s', (leave['emp_id'],))
            employee_data = cursor.fetchone()
            if employee_data:
                employee_name = f"{employee_data['first_name']} {employee_data['last_name']}"
                subject = f"Update on Your Leave Request (ID: {leave_id})"
                start_date_formatted = leave['start_date'].strftime('%d-%b-%Y')
                end_date_formatted = leave['end_date'].strftime('%d-%b-%Y')
                leave_type_formatted = leave['leave_type'].replace('_', ' ').title()

                email_body = f"""
Dear {employee_name},

This is an update regarding your leave request. Your request has been rejected.

Status: Rejected

Request Details:
 Leave ID:     {leave_id}
 Leave Type:   {leave_type_formatted}
 Start Date:   {start_date_formatted}
 End Date:     {end_date_formatted}

If you have any questions, please contact your manager.

Thank you,
HR System
        """
                send_status_email(employee_data['email'], subject, email_body)
            # --- END OF NEW EMAIL CODE ---
            
            conn.commit()
            return jsonify({'message': f'Leave status updated to {new_status}'}), 200

        # 4. Handle Approval Logic
        employee_id = leave['emp_id']
        leave_type_to_consume = leave['used_leave_type']
        start_date = leave['start_date']
        leave_days = leave['days']

        logger.info(f"Approving leave_id {leave_id}. Attempting to consume '{leave_type_to_consume}'.")

        if leave_type_to_consume == 'loss_of_pay':
            logger.info("Leave is Loss of Pay. No balance deduction needed.")
        
        elif leave_type_to_consume == 'compensatory_off':
            logger.info(f"Handling 'compensatory_off'. Checking balance for emp_id: {employee_id} on date: {start_date}")
            # Use the dedicated helper function to consume the comp-off
            if not consume_comp_off(employee_id, start_date, cursor):
                conn.rollback()
                return jsonify({'message': f'Could not consume a compensatory off. Insufficient balance or none available for use on {start_date}.'}), 400
            logger.info(f"Successfully consumed a compensatory_off for leave_id {leave_id}.")
        
        else: # This block handles all other policy-driven leaves (monthly and annual)
            logger.info(f"Handling policy-based leave: '{leave_type_to_consume}'.")
            cursor.execute('SELECT * FROM leave_policy WHERE leave_type = %s', (leave_type_to_consume,))
            policy = cursor.fetchone()

            if not policy:
                 conn.rollback()
                 return jsonify({'message': f"Cannot approve leave. No policy found for leave type: '{leave_type_to_consume}'."}), 400

            is_monthly = policy.get('max_leaves_per_month', 0) > 0

            if is_monthly:
                # Handle monthly leaves (e.g., Sick Leave)
                year, month = start_date.year, start_date.month
                month_str = f"{year}-{month:02d}"
                cursor.execute("SELECT days_remaining FROM monthly_leave_balance WHERE emp_id = %s AND leave_type = %s AND month = %s", (employee_id, leave_type_to_consume, month_str))
                balance = cursor.fetchone()
                
                if not balance or balance['days_remaining'] < leave_days:
                    available = balance['days_remaining'] if balance else 0
                    conn.rollback()
                    return jsonify({'message': f'Insufficient monthly leave balance for {leave_type_to_consume}. Available: {available}, Required: {leave_days}'}), 400

                cursor.execute("UPDATE monthly_leave_balance SET days_remaining = days_remaining - %s WHERE emp_id = %s AND leave_type = %s AND month = %s", (leave_days, employee_id, leave_type_to_consume, month_str))
                logger.info(f"Deducted {leave_days} from monthly balance for {leave_type_to_consume}.")
            
            else: # Handle annual leaves
                fy_end = get_financial_year_end(get_financial_year(start_date))
                cursor.execute('SELECT remaining_leaves FROM leave_balance WHERE emp_id = %s AND leave_type = %s AND expiry_date = %s', (employee_id, leave_type_to_consume, fy_end))
                balance = cursor.fetchone()

                if not balance or balance['remaining_leaves'] < leave_days:
                    available = balance['remaining_leaves'] if balance else 0
                    conn.rollback()
                    return jsonify({'message': f'Insufficient annual leave balance for {leave_type_to_consume}. Available: {available}, Required: {leave_days}'}), 400
                
                cursor.execute('UPDATE leave_balance SET remaining_leaves = remaining_leaves - %s WHERE emp_id = %s AND leave_type = %s AND expiry_date = %s', (leave_days, employee_id, leave_type_to_consume, fy_end))
                logger.info(f"Deducted {leave_days} from annual balance for {leave_type_to_consume}.")

        # 5. If all consumption logic passes, update the main leave record to 'approved'
        cursor.execute(
            'UPDATE individual_leave_history SET status = %s, modified_by = %s WHERE id = %s',
            (new_status, actor_emp_id, leave_id)
        )
        
        # 6. Send notification
        # 6. Send notification
# --- START OF REPLACEMENT EMAIL CODE ---
        cursor.execute('SELECT first_name, last_name, email FROM Employee WHERE emp_id = %s', (employee_id,))
        employee_data = cursor.fetchone()
        if employee_data:
            employee_name = f"{employee_data['first_name']} {employee_data['last_name']}"
            subject = f"Your Leave Request has been Approved (ID: {leave_id})"
            # Use the `leave` dictionary to get the correct dates and type for the email
            start_date_formatted = leave['start_date'].strftime('%d-%b-%Y')
            end_date_formatted = leave['end_date'].strftime('%d-%b-%Y')
            leave_type_formatted = leave['leave_type'].replace('_', ' ').title()
            
            email_body = f"""
Dear {employee_name},

We are pleased to inform you that your leave request has been approved.

Status: Approved

Request Details:
 Leave ID:     {leave_id}
 Leave Type:   {leave_type_formatted}
 Start Date:   {start_date_formatted}
 End Date:     {end_date_formatted}

Your leave balances have been updated accordingly.

Thank you,
HR System
        """
            send_status_email(employee_data['email'], subject, email_body)
# --- END OF REPLACEMENT EMAIL CODE ---
        # 7. Commit transaction
        conn.commit()
        return jsonify({'message': f'Leave status updated to {new_status}'}), 200

    except pymysql.MySQLError as e:
        conn.rollback()
        logger.error(f"Database error in /update_leave_status/{leave_id}: {e}", exc_info=True)
        return jsonify({'message': f'Database error: {str(e)}'}), 500
    except Exception as e:
        conn.rollback()
        logger.error(f"Unexpected error in /update_leave_status/{leave_id}: {e}", exc_info=True)
        return jsonify({'message': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

@leave_bp.route('/my_leave_requests/<string:emp_id>', methods=['GET'])
def get_my_leave_requests(emp_id):
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'message': 'Token missing'}), 401
    actor_emp_id = decode_jwt(token_header)
    if not actor_emp_id:
        return jsonify({'message': 'Invalid or expired token'}), 401
    if actor_emp_id != emp_id:
        return jsonify({'message': 'Unauthorized: You can only view your own leave requests'}), 403
    status = request.args.get('status')
    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)
        
        # Query for current leave requests
        query_current = """
            SELECT id, emp_id, leave_type, start_date, end_date, days, reason, status, applied_date, 
                   used_leave_type, document_type, 'current' as request_type 
            FROM individual_leave_history 
            WHERE emp_id = %s
        """
        params_current = [emp_id]
        if status:
            query_current += ' AND status = %s'
            params_current.append(status)
        cursor.execute(query_current, params_current)
        current_requests = list(cursor.fetchall())
        
        # Query for future leave requests
        query_future = """
            SELECT id, emp_id, leave_type, start_date, end_date, days, reason, status, applied_date, 
                   used_leave_type, year, document_type, 'future' as request_type 
            FROM future_leave_log 
            WHERE emp_id = %s
        """
        params_future = [emp_id]
        if status:
            query_future += ' AND status = %s'
            params_future.append(status)
        cursor.execute(query_future, params_future)
        future_requests = list(cursor.fetchall())

        all_requests = current_requests + future_requests
        if not all_requests:
            return jsonify({'message': 'No leave requests found'}), 404

        return jsonify({
            'message': 'Leave requests retrieved successfully',
            'leave_requests': all_requests
        }), 200
    except pymysql.MySQLError as e:
        logger.error(f"Database error in /my_leave_requests for emp_id {emp_id}: {e}")
        return jsonify({'message': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /my_leave_requests for emp_id {emp_id}: {e}")
        return jsonify({'message': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

@leave_bp.route('/withdraw_leave/<int:leave_id>', methods=['PUT'])
def withdraw_leave(leave_id):
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'message': 'Token missing'}), 401
    emp_id = decode_jwt(token_header)
    if not emp_id:
        return jsonify({'message': 'Invalid or expired token'}), 401
    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)
        conn.begin()

        cursor.execute('SELECT * FROM individual_leave_history WHERE id = %s FOR UPDATE', (leave_id,))
        leave = cursor.fetchone()
        table_name = "individual_leave_history"
        if not leave:
            cursor.execute('SELECT * FROM future_leave_log WHERE id = %s FOR UPDATE', (leave_id,))
            leave = cursor.fetchone()
            table_name = "future_leave_log"

        if not leave: return jsonify({'message': 'Leave request not found'}), 404
        if leave['emp_id'] != emp_id: return jsonify({'message': 'Unauthorized'}), 403
        if leave['status'].lower() != 'pending': return jsonify({'message': 'Can only withdraw pending leave requests'}), 403

        cursor.execute(f'UPDATE {table_name} SET status = %s, modified_by = %s WHERE id = %s', ('withdrawn', emp_id, leave_id))

        cursor.execute(
            "SELECT first_name, last_name FROM Employee WHERE emp_id = %s",
            (emp_id,)
        )
        employee = cursor.fetchone()
        cursor.execute(
            "SELECT email FROM Employee WHERE emp_id = (SELECT reporting_manager FROM Employee WHERE emp_id = %s)",
            (emp_id,)
        )
        manager = cursor.fetchone()
        if employee and manager:
            email_body = (f"Employee {employee['first_name']} {employee['last_name']} (ID: {emp_id}) "
                          f"has withdrawn their {leave['leave_type']} leave request "
                          f"from {leave['start_date']} to {leave['end_date']} (ID: {leave_id}).")
            send_status_email(manager['email'], 'Leave Request Withdrawn', email_body)
        
        conn.commit()
        return jsonify({'message': 'Leave request withdrawn successfully'}), 200
    except pymysql.MySQLError as e:
        logger.error(f"Database error in /withdraw_leave for leave_id {leave_id}: {e}")
        conn.rollback()
        return jsonify({'message': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /withdraw_leave for leave_id {leave_id}: {e}")
        conn.rollback()
        return jsonify({'message': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)
        
@leave_bp.route('/leave_balance/<string:emp_id>', methods=['GET'])
def get_leave_balance(emp_id):
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'error': 'Token missing'}), 401
    actor_emp_id = decode_jwt(token_header)
    if not actor_emp_id:
        return jsonify({'error': 'Invalid or expired token'}), 401

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)

        cursor.execute("SELECT employee_status, gender FROM Employee WHERE emp_id = %s", (emp_id,))
        employee = cursor.fetchone()
        if not employee:
            return jsonify({"error": "Employee not found."}), 404
        if employee['employee_status'] != 'Active':
            return jsonify({"error": "Employee is not active."}), 400

        cursor.execute("SELECT user_role FROM Employee WHERE emp_id = %s", (actor_emp_id,))
        actor = cursor.fetchone()
        if not actor or (actor['user_role'] not in ['HR', 'Manager', 'Admin'] and actor_emp_id != emp_id):
            return jsonify({"error": "Unauthorized to view leave balance."}), 403

        cursor.execute("""
            SELECT leave_type, remaining_leaves, expiry_date
            FROM leave_balance
            WHERE emp_id = %s AND expiry_date >= CURDATE()
        """, (emp_id,))
        annual_leaves = [
            {
                'leave_type': leave['leave_type'],
                'allowance': leave['remaining_leaves'],
                'remaining': leave['remaining_leaves'],
                'expiry_date': leave['expiry_date'].strftime('%Y-%m-%d')
            }
            for leave in cursor.fetchall()
        ]

        current_year = datetime.now().year
        current_month = datetime.now().month
        month_str = f"{current_year}-{current_month:02d}"
        cursor.execute("SELECT leave_type, max_leaves_per_month, gender_restriction FROM leave_policy WHERE max_leaves_per_month > 0")
        leave_policies = cursor.fetchall()
        monthly_leaves = []

        gender = employee['gender'].lower() if employee['gender'] else None
        for policy in leave_policies:
            leave_type = policy['leave_type']
            max_leaves_per_month = int(policy['max_leaves_per_month'])
            gender_restriction = policy['gender_restriction']

            if gender_restriction and gender_restriction.lower() != gender:
                logger.debug(f"Skipping leave_type {leave_type} for emp_id {emp_id} due to gender restriction")
                continue

            result = initialize_employee_monthly_leave_balance(cursor, emp_id, leave_type, current_year, current_month)
            if 'error' in result:
                conn.rollback()
                return jsonify(result), result.get('status', 500)

            cursor.execute("""
                SELECT days_remaining
                FROM monthly_leave_balance
                WHERE emp_id = %s AND leave_type = %s AND month = %s
            """, (emp_id, leave_type, month_str))
            balance = cursor.fetchone()
            
            used_days = get_used_leave_days_for_month(cursor, emp_id, leave_type, current_year, current_month)
            remaining_days = max(0, max_leaves_per_month - used_days)

            monthly_leaves.append({
                'leave_type': leave_type,
                'allowance': max_leaves_per_month,
                'used': used_days,
                'remaining': remaining_days,
                'month': month_str
            })

        compoff_balances = get_available_comp_offs(emp_id, cursor)
        compoff_leave_current = {
            'leave_type': 'compensatory_off',
            'allowance': compoff_balances['current_month'],
            'used': 0,
            'remaining': compoff_balances['current_month'],
            'month': month_str
        }
        compoff_leave_future = {
            'leave_type': 'compensatory_off_future',
            'allowance': compoff_balances['future_months'],
            'used': 0,
            'remaining': compoff_balances['future_months'],
            'month': 'future'
        }

        conn.commit()
        return jsonify({
            "message": "Leave balances retrieved successfully",
            "balances": {
                "annual_leaves": annual_leaves,
                "monthly_leaves": monthly_leaves + [compoff_leave_current],
                "future_compoffs": [compoff_leave_future]
            }
        }), 200
    except Exception as e:
        logger.error(f"Error retrieving leave balance for emp_id {emp_id}: {str(e)}")
        conn.rollback()
        return jsonify({"error": f"An unexpected error occurred: {str(e)}"}), 500
    finally:
        conn.close()

@leave_bp.route('/loss_of_pay_count/<string:emp_id>', methods=['GET'])
def get_loss_of_pay_count(emp_id):
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'message': 'Token missing'}), 401
    actor_emp_id = decode_jwt(token_header)
    if not actor_emp_id or actor_emp_id != emp_id:
        return jsonify({'message': 'Unauthorized'}), 401

    # Get month from query parameter, default to current month
    month_str = request.args.get('month', default=datetime.now().strftime('%Y-%m'), type=str)
    try:
        # Validate and parse month (YYYY-MM)
        year, month = map(int, month_str.split('-'))
        if not (1 <= month <= 12):
            raise ValueError("Month must be between 1 and 12")
        # Calculate start and end of the month
        start_date = datetime(year, month, 1).date()
        # Last day of the month
        next_month = datetime(year, month + 1, 1) if month < 12 else datetime(year + 1, 1, 1)
        end_date = (next_month - timedelta(days=1)).date()
    except (ValueError, TypeError):
        return jsonify({'message': 'Invalid month format. Use YYYY-MM'}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)
        # Query LOP days for the specified month
        cursor.execute(
            """SELECT SUM(days) as lop_days 
               FROM individual_leave_history 
               WHERE emp_id = %s 
               AND used_leave_type = 'loss_of_pay' 
               AND status IN ('loss_of_pay', 'approved') 
               AND start_date BETWEEN %s AND %s""",
            (emp_id, start_date, end_date)
        )
        result = cursor.fetchone()
        lop_count = result['lop_days'] if result and result['lop_days'] is not None else 0
        return jsonify({
            'message': f'Loss of pay days retrieved for {month_str}',
            'emp_id': emp_id,
            'month': month_str,
            'loss_of_pay_days': lop_count
        }), 200
    except pymysql.MySQLError as e:
        logger.error(f"Database error in /loss_of_pay_count: {e}")
        return jsonify({'message': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /loss_of_pay_count: {e}")
        return jsonify({'message': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)
        
@leave_bp.route('/leave_history/<string:emp_id>', methods=['GET'])
def get_leave_history(emp_id):
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'message': 'Token missing'}), 401
    actor_emp_id = decode_jwt(token_header)
    if not actor_emp_id:
        return jsonify({'message': 'Invalid or expired token'}), 401

    # Get and validate status query parameter
    status = request.args.get('status')
    valid_statuses = {'pending', 'approved', 'rejected', 'withdrawn'}  # Common to both tables
    if status and status.lower() not in valid_statuses:
        return jsonify({'message': f'Invalid status. Must be one of {", ".join(valid_statuses)}'}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)
        # Check actor's role from Employee table
        cursor.execute("SELECT user_role FROM Employee WHERE emp_id = %s", (actor_emp_id,))
        actor = cursor.fetchone()
        if not actor or (actor['user_role'] not in ['HR', 'Manager', 'Admin'] and actor_emp_id != emp_id):
            return jsonify({'message': 'Unauthorized to view leave history'}), 403

        # Query current and past leave history
        query_current = """
            SELECT id, emp_id, leave_type, start_date, end_date, days, reason, status, 
                   applied_date, used_leave_type, modified_by, document_type
            FROM individual_leave_history 
            WHERE emp_id = %s
        """
        params = [emp_id]
        if status:
            query_current += ' AND status = %s'
            params.append(status.lower())  # Ensure lowercase for ENUM
        cursor.execute(query_current, params)
        history = cursor.fetchall()

        # Query future leave history
        query_future = """
            SELECT id, emp_id, leave_type, start_date, end_date, days, reason, status, 
                   applied_date, used_leave_type, year, document_type
            FROM future_leave_log 
            WHERE emp_id = %s
        """
        params = [emp_id]
        if status:
            query_future += ' AND status = %s'
            params.append(status.lower())  # Ensure lowercase for ENUM
        cursor.execute(query_future, params)
        future_history = cursor.fetchall()

        return jsonify({
            'message': 'Leave history retrieved successfully',
            'current_and_past_history': history,
            'future_year_history': future_history
        }), 200
    except pymysql.MySQLError as e:
        logger.error(f"Database error in /leave_history for emp_id {emp_id}: {e}")
        return jsonify({'message': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /leave_history for emp_id {emp_id}: {e}")
        return jsonify({'message': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)