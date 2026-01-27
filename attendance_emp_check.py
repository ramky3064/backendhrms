from flask import Blueprint, jsonify, request
from datetime import datetime, timedelta
import pymysql
import logging
from pathlib import Path
import pytz

# Set up logging (matching calendar_attendance and main.py)
logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger(__name__)


# Initialize blueprint
attendance_check_bp = Blueprint('attendance_check_bp', __name__, url_prefix='/api')

# Timezone configuration
IST = pytz.timezone('Asia/Kolkata')

def format_duration(duration_str):
    """Format duration from HH:MM:SS to Xhrs Ymin Zsec."""
    if not duration_str:
        return None
    try:
        hours, minutes, seconds = map(int, duration_str.split(':'))
        if minutes == 0 and seconds == 0:
            return f"{hours}hrs"
        return f"{hours}hrs {minutes}min {seconds}sec"
    except (ValueError, AttributeError):
        return None

def generate_date_range(start_date, end_date):
    """Generate a list of dates from start_date to end_date."""
    date_list = []
    current_date = start_date
    while current_date <= end_date:
        date_list.append(current_date)
        current_date += timedelta(days=1)
    return date_list

def get_day_status(date, attendance_record, holidays):
    """Determine the status of a date: Present, Leave, Weekend, or Holiday."""
    date_str = date.strftime('%Y-%m-%d')
    if date_str in holidays:
        return f"Holiday ({holidays[date_str]})"
    if date.weekday() >= 5:
        return "Weekend"
    if attendance_record and attendance_record.get('first_punchin') and attendance_record.get('punch_out'):
        return "Present"
    return "Leave"

@attendance_check_bp.route('/attendance/<employee_id>', methods=['GET'])
def get_attendance(employee_id):
    """Fetch attendance details for an employee from first punch-in to yesterday."""
    from main import get_db_connection, _safe_close_conn  # Import here to avoid circular imports
    logger.debug(f"Requesting attendance for employee_id: {employee_id}")

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed")
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        # Calculate yesterday's date (July 1, 2025)
        yesterday = datetime.now(IST).date() - timedelta(days=1)

        # Get the first punch-in date for the employee
        first_punch_query = """
        SELECT MIN(punch_date) as first_punch_date
        FROM attendance
        WHERE employee_id = %s
        """
        cursor.execute(first_punch_query, (employee_id,))
        first_punch_result = cursor.fetchone()

        if not first_punch_result or not first_punch_result['first_punch_date']:
            logger.info(f"No attendance records found for employee_id: {employee_id}")
            return jsonify({'message': f'No attendance records found for employee_id {employee_id}'}), 404

        first_punch_date = first_punch_result['first_punch_date']

        # Fetch holidays from company_holidays table between first punch-in and yesterday
        holidays_query = """
        SELECT holiday_date, holiday_name
        FROM company_holidays
        WHERE holiday_date BETWEEN %s AND %s
        """
        cursor.execute(holidays_query, (first_punch_date, yesterday))
        holidays = {row['holiday_date'].strftime('%Y-%m-%d'): row['holiday_name'] for row in cursor.fetchall()}

        # Query to fetch username and attendance details
        query = """
        SELECT u.username, a.punch_date, a.first_punchin, a.punch_out, a.total_daily_duration
        FROM user u
        JOIN Employee e ON u.emp_id = e.emp_id
        LEFT JOIN attendance a ON e.emp_id = a.employee_id
        WHERE e.emp_id = %s 
        AND (a.punch_date IS NULL OR (a.punch_date >= %s AND a.punch_date <= %s))
        ORDER BY a.punch_date
        """
        cursor.execute(query, (employee_id, first_punch_date, yesterday))
        results = cursor.fetchall()

        # Check if user exists
        if not results:
            logger.info(f"No records found for employee_id: {employee_id}")
            return jsonify({'message': f'No records found for employee_id {employee_id}'}), 404

        # Extract username
        username = results[0]['username']

        # Generate all dates from first punch-in to yesterday
        date_range = generate_date_range(first_punch_date, yesterday)

        # Create a dictionary of attendance records by punch_date
        attendance_dict = {
            str(row['punch_date']): {
                'punch_date': str(row['punch_date']),
                'first_punchin': str(row['first_punchin']) if row['first_punchin'] else None,
                'punch_out': str(row['punch_out']) if row['punch_out'] else None,
                'total_daily_duration': format_duration(row['total_daily_duration'])
            }
            for row in results if row['punch_date'] is not None
        }

        # Build attendance records, including all days
        attendance_records = []
        for date in date_range:
            date_str = date.strftime('%Y-%m-%d')
            record = attendance_dict.get(date_str, {
                'punch_date': date_str,
                'first_punchin': None,
                'punch_out': None,
                'total_daily_duration': None
            })
            record['status'] = get_day_status(date, record, holidays)
            attendance_records.append(record)

        # Format the response
        response = {
            'employee_id': employee_id,
            'username': username,
            'attendance_records': attendance_records
        }

        logger.debug(f"Successfully retrieved attendance for employee_id: {employee_id}")
        return jsonify(response), 200

    except pymysql.MySQLError as e:
        logger.error(f"Database error in /attendance/{employee_id}: {e}")
        return jsonify({'error': f'Database error: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)