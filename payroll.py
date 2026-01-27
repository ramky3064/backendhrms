from flask import Blueprint, jsonify, request, send_from_directory, current_app
from datetime import datetime, timedelta
import pymysql
import fitz  # PyMuPDF
import os
from werkzeug.utils import secure_filename
import re
import logging
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
import pytz
import calendar
import jwt
from flask_cors import cross_origin
from num2words import num2words

# Set up logging
logging.basicConfig(level=logging.DEBUG, filename='app.log', format='%(asctime)s %(name)s %(levelname)s: %(message)s')
logger = logging.getLogger(__name__)

# Create blueprint
payroll_bp = Blueprint('payroll', __name__)

# Timezone Configuration
TIMEZONE = pytz.timezone('Asia/Kolkata')  # Set to IST

def decode_jwt(token):
    """Decode JWT token from Authorization header and return emp_id."""
    try:
        if not token:
            logger.error("Authorization token missing in request")
            return None
        token = token.strip()
        logger.debug(f"Raw token received: {token[:10]}... (length: {len(token)})")
        payload = jwt.decode(
            token,
            current_app.config['JWT_SECRET_KEY'],
            algorithms=['HS256']
        )
        logger.debug(f"JWT payload: {payload}")
        emp_id = payload.get('emp_id') or payload.get('sub')
        if not emp_id:
            logger.error("No emp_id or sub field in JWT payload")
            return None
        logger.debug(f"Successfully decoded Authorization token for emp_id: {emp_id}")
        return emp_id
    except jwt.ExpiredSignatureError:
        logger.error("Authorization token has expired")
        return None
    except jwt.InvalidTokenError as e:
        logger.error(f"Invalid Authorization token: {e}")
        return None
    except KeyError as e:
        logger.error(f"Missing JWT_SECRET_KEY in app configuration: {e}")
        return None
    except Exception as e:
        logger.error(f"Unexpected error decoding Authorization token: {e}")
        return None

def get_db_connection():
    """Establish database connection using app's config."""
    try:
        conn = pymysql.connect(
            host=current_app.config['MYSQL_HOST'],
            port=current_app.config['MYSQL_PORT'],
            user=current_app.config['MYSQL_USER'],
            password=current_app.config['MYSQL_PASSWORD'],
            db=current_app.config['MYSQL_DB'],
            cursorclass=current_app.config['MYSQL_CURSORCLASS'],
            connect_timeout=current_app.config['MYSQL_CONNECT_TIMEOUT']
        )
        logger.debug("Database connection established")
        return conn
    except pymysql.MySQLError as e:
        logger.error(f"Database connection failed: {e}")
        return None
    except KeyError as e:
        logger.error(f"Missing database configuration: {e}")
        return None

def get_attendance_summary(emp_id, year, month):
    """Fetch effective_workdays and lop_days from the attendance and company_holidays tables, considering weekends and public holidays as paid days."""
    try:
        if not (1 <= month <= 12):
            raise ValueError("Month must be between 1 and 12")
        if not (1900 <= year <= 9999):
            raise ValueError("Year must be a valid four-digit number")
    except ValueError as e:
        logger.error(f"Invalid year or month: year={year}, month={month}, error={e}")
        return None, None

    conn = get_db_connection()
    if not conn:
        logger.error(f"Failed to connect to database for attendance summary")
        return None, None

    try:
        cursor = conn.cursor()
        days_in_month = calendar.monthrange(year, month)[1]
        effective_workdays = 0
        lop_days = 0
        holidays = set()

        start_date = f"{year}-{month:02d}-01"
        end_date = f"{year}-{month:02d}-{days_in_month}"
        cursor.execute(
            """
            SELECT holiday_date
            FROM company_holidays
            WHERE holiday_date BETWEEN %s AND %s
            """,
            (start_date, end_date)
        )
        holiday_dates = {row['holiday_date'] for row in cursor.fetchall()}
        logger.debug(f"Found {len(holiday_dates)} public holidays for {year}-{month:02d}")

        for day in range(1, days_in_month + 1):
            current_date = datetime(year, month, day).date()
            if current_date.weekday() >= 5 or current_date in holiday_dates:
                effective_workdays += 1
                logger.debug(f"Paid day for emp_id {emp_id} on {current_date}: Weekend or holiday")
                continue

            cursor.execute(
                """
                SELECT punch_date, punch_in, punch_out, work_duration, duration_adjustment_status, duration_adjustment_reason
                FROM attendance
                WHERE employee_id = %s AND punch_date = %s
                """,
                (emp_id, current_date)
            )
            attendance = cursor.fetchone()
            if not attendance:
                lop_days += 1
                logger.debug(f"LOP day for emp_id {emp_id} on {current_date}: No attendance record")
                continue

            punch_in = attendance['punch_in']
            punch_out = attendance['punch_out']
            work_duration = attendance['work_duration']
            adjustment_status = attendance['duration_adjustment_status']
            adjustment_reason = attendance['duration_adjustment_reason']

            if adjustment_status == 'approved':
                effective_workdays += 1
                logger.debug(f"Effective workday for emp_id {emp_id} on {current_date}: Approved adjustment")
            elif adjustment_status == 'rejected' or (adjustment_status == 'pending' and adjustment_reason):
                lop_days += 1
                logger.debug(f"LOP day for emp_id {emp_id} on {current_date}: Rejected or pending adjustment")
            elif punch_in is not None and punch_out is not None and work_duration is not None:
                effective_workdays += 1
                logger.debug(f"Effective workday for emp_id {emp_id} on {current_date}: Present")
            else:
                lop_days += 1
                logger.debug(f"LOP day for emp_id {emp_id} on {current_date}: Absent or invalid attendance")

        logger.debug(f"Attendance summary for emp_id {emp_id}: effective_workdays={effective_workdays}, lop_days={lop_days}")
        return effective_workdays, lop_days
    except pymysql.MySQLError as e:
        logger.error(f"Database error in get_attendance_summary: {e}")
        return None, None
    except Exception as e:
        logger.error(f"Unexpected error in get_attendance_summary: {e}")
        return None, None
    finally:
        if conn:
            conn.close()
            logger.debug("Database connection closed")

def validate_numeric_fields(data, fields):
    """Validate that numeric fields are non-negative; return errors if any."""
    errors = []
    for field in fields:
        value = data.get(field)
        if value is not None and value < 0:
            errors.append(f"{field} cannot be negative")
    return errors

def validate_required_fields(data, required_fields):
    """Check for missing required fields; return errors if any."""
    errors = []
    for field in required_fields:
        if data.get(field) is None:
            errors.append(f"Missing required field: {field}")
    return errors

def process_jwt_and_auth(token):
    """Extract and validate JWT token, verify admin or HR role, return emp_id and errors."""
    if not token:
        logger.error("Authorization token missing")
        return None, {'authorization': 'Authorization token missing'}, 401
    emp_id = decode_jwt(token)
    if not emp_id:
        logger.error("Invalid or expired Authorization token")
        return None, {'authorization': 'Invalid or expired Authorization token'}, 401
    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed")
        return None, {'database': 'Database connection failed'}, 500
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT ur.user_role, e.emp_id AS employee_id
            FROM user u
            JOIN user_role ur ON u.role_id = ur.role_id
            JOIN Employee e ON u.emp_id = e.emp_id
            WHERE u.emp_id = %s
            """,
            (emp_id,)
        )
        user = cursor.fetchone()
        if not user:
            logger.error(f"Employee ID {emp_id} not found")
            return None, {'error': f'Employee ID {emp_id} not found'}, 404
        if user['user_role'] not in ['Admin', 'HR']:
            logger.error(f"Unauthorized access attempt by emp_id: {emp_id}")
            return None, {'authorization': 'Unauthorized: Admin or HR access required'}, 403
        return emp_id, None, 200
    except pymysql.Error as e:
        logger.error(f"Database error in process_jwt_and_auth: {e}")
        return None, {'database': 'Database error occurred'}, 500
    finally:
        if conn:
            conn.close()
            logger.debug("Database connection closed")

def calculate_salary_components(monthly_pay, total_days_in_month, effective_workdays, lop_days):
    """Calculate salary components and deductions based on monthly_pay, adjusted for LOP."""
    try:
        # Fixed 30 days for every month
        total_days_in_month = 30
        if total_days_in_month <= 0:
            raise ValueError("total_days_in_month must be positive")
        per_day_salary = monthly_pay / total_days_in_month
        lop_deduction = lop_days * per_day_salary
        # Gross earnings = monthly_pay - LOP deduction (without ESIC, PF, PT, TDS)
        gross_earnings = max(0, monthly_pay - lop_deduction)
        basic_salary = gross_earnings * 0.4
        hra = basic_salary * 0.4
        conveyance_allowance = (1600.0 / total_days_in_month) * effective_workdays
        other_allowance = max(0, gross_earnings - (basic_salary + hra + conveyance_allowance))
        provident_fund = basic_salary * 0.24
        # ESIC calculated as 0.75% of monthly_pay, capped at 21000
        esic = min(monthly_pay, 21000) * 0.0075 if monthly_pay <= 21000 else 0.0
        tds = 0.0
        professional_tax = 150.0 if monthly_pay >= 15000 else 200.0 if monthly_pay > 20000 else 0.0
        total_deductions = provident_fund + esic + tds + professional_tax
        # Net pay = gross - total deductions
        monthly_net_pay = gross_earnings - total_deductions

        return {
            'basic_salary': round(basic_salary, 2),
            'house_rent_allowance': round(hra, 2),
            'conveyance_allowance': round(conveyance_allowance, 2),
            'other_allowance': round(other_allowance, 2),
            'provident_fund': round(provident_fund, 2),
            'esic': round(esic, 2),
            'tds': round(tds, 2),
            'professional_tax': round(professional_tax, 2),
            'monthly_pay': round(monthly_pay, 2),
            'total_deductions': round(total_deductions, 2),
            'monthly_net_pay': round(monthly_net_pay, 2),
            'gross_earnings': round(gross_earnings, 2),
            'per_day_salary': round(per_day_salary, 2),
            'lop_deduction': round(lop_deduction, 2)
        }
    except Exception as e:
        logger.error(f"Error in calculate_salary_components: {e}")
        raise

def upsert_payroll(cursor, employee_id, salary_month, monthly_pay, payment_status, pay_date, generated_by, pay_period, effective_workdays, lop_days, total_days_in_month, bank_name, bank_account_no):
    """Insert or update payroll record with calculated components."""
    components = calculate_salary_components(monthly_pay, total_days_in_month, effective_workdays, lop_days)
    cursor.execute(
        """
        INSERT INTO payroll (
            emp_id, salary_month, basic_salary, house_rent_allowance, conveyance_allowance, other_allowance,
            provident_fund, esic, tds, professional_tax, monthly_pay, total_deductions, monthly_net_pay, gross_earnings,
            lop_deduction, payment_status, pay_date, generated_by, pay_period, effective_workdays, lop_days,
            total_days_in_month, bank_name, bank_account_no
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            basic_salary = %s, house_rent_allowance = %s, conveyance_allowance = %s, other_allowance = %s,
            provident_fund = %s, esic = %s, tds = %s, professional_tax = %s, monthly_pay = %s,
            total_deductions = %s, monthly_net_pay = %s, gross_earnings = %s, lop_deduction = %s,
            payment_status = %s, pay_date = %s, generated_by = %s, pay_period = %s, effective_workdays = %s,
            lop_days = %s, total_days_in_month = %s, bank_name = %s, bank_account_no = %s
        """,
        (
            employee_id, salary_month, components['basic_salary'], components['house_rent_allowance'],
            components['conveyance_allowance'], components['other_allowance'], components['provident_fund'],
            components['esic'], components['tds'], components['professional_tax'], components['monthly_pay'],
            components['total_deductions'], components['monthly_net_pay'], components['gross_earnings'],
            components['lop_deduction'], payment_status, pay_date, generated_by, pay_period, effective_workdays,
            lop_days, total_days_in_month, bank_name, bank_account_no,
            components['basic_salary'], components['house_rent_allowance'], components['conveyance_allowance'],
            components['other_allowance'], components['provident_fund'], components['esic'], components['tds'],
            components['professional_tax'], components['monthly_pay'], components['total_deductions'],
            components['monthly_net_pay'], components['gross_earnings'], components['lop_deduction'],
            payment_status, pay_date, generated_by, pay_period, effective_workdays, lop_days, total_days_in_month,
            bank_name, bank_account_no
        )
    )
    logger.debug(f"Upserted payroll for employee_id {employee_id}, salary_month {salary_month}, "
                 f"lop_deduction: {components['lop_deduction']:.2f}, monthly_pay: {components['monthly_pay']:.2f}, "
                 f"monthly_net_pay: {components['monthly_net_pay']:.2f}, gross_earnings: {components['gross_earnings']:.2f}, "
                 f"bank_name: {bank_name}, bank_account_no: {bank_account_no}")

def generate_payslip_text(emp):
    """Generate text content for payslip PDF with per-day salary, LOP deduction, monthly net pay, bank name, and account number."""
    try:
        current_date = datetime.now(TIMEZONE)
        pay_date = current_date.strftime('%d %b %Y') if emp.get('payment_status') == 'Paid' and emp.get('pay_date') else 'N/A'
        amount_in_words = num2words(emp.get('gross_earnings', 0), lang='en_IN').capitalize() + ' Rupees'
        days_in_month = emp.get('total_days_in_month', 0)
        per_day_salary = emp.get('per_day_salary', 0)
        lop_deduction = emp.get('lop_deduction', 0)
        bank_name = emp.get('bank_name', 'N/A')
        bank_account_no = emp.get('bank_account_no', 'N/A')
        lines = [
            f"Employee ID: {emp.get('employee_id', 'N/A')}",
            f"Employee Name: {emp.get('employee_name', 'N/A')}",
            f"Department: {emp.get('department', 'N/A')}",
            f"Designation: {emp.get('designation', 'N/A')}",
            f"Date of Joining: {emp.get('date_of_joining', 'N/A')}",
            f"PAN: {emp.get('pan', 'N/A')}",
            f"UAN: {emp.get('uan', 'N/A')}",
            f"PF Number: {emp.get('pf_number', 'N/A')}",
            f"ESIC IP: {emp.get('esic_ip', 'N/A')}",
            f"Bank Name: {bank_name}",
            f"Bank Account Number: {bank_account_no}",
            f"LOP Days: {emp.get('lop_days', 0)}",
            f"Effective Workdays: {emp.get('effective_workdays', 0)}",
            f"Days in Month: {days_in_month}",
            f"Per Day Salary: ₹{float(per_day_salary):.2f}",
            f"LOP Deduction: ₹{float(lop_deduction):.2f}",
            "",
            "Pay Summary",
            f"Earnings{' ' * 15}Amount{' ' * 15}Deductions{' ' * 15}Amount",
            f"Basic Salary{' ' * 10}₹{float(emp.get('basic_salary', 0)):.2f}{' ' * 10}Provident Fund{' ' * 5}₹{float(emp.get('provident_fund', 0)):.2f}",
            f"House Rent Allowance{' '}₹{float(emp.get('house_rent_allowance', 0)):.2f}{' ' * 10}ESIC{' ' * 15}₹{float(emp.get('esic', 0)):.2f}",
            f"Conveyance Allowance{' '}₹{float(emp.get('conveyance_allowance', 0)):.2f}{' ' * 5}TDS{' ' * 15}₹{float(emp.get('tds', 0)):.2f}",
            f"Other Allowance{' ' * 5}₹{float(emp.get('other_allowance', 0)):.2f}{' ' * 5}Professional Tax{' '}₹{float(emp.get('professional_tax', 0)):.2f}",
            f"Monthly Pay{' ' * 10}₹{float(emp.get('monthly_pay', 0)):.2f}{' ' * 5}Total Deductions{' '}₹{float(emp.get('total_deductions', 0)):.2f}",
            f"Monthly Net Pay{' ' * 5}₹{float(emp.get('monthly_net_pay', 0)):.2f}",
            "",
            f"Total Gross Earnings: ₹{float(emp.get('gross_earnings', 0)):.2f}",
            f"Payment Status: {emp.get('payment_status', 'N/A')}",
            f"Pay Date: {pay_date}",
            f"Generated By: {emp.get('generated_by', 'N/A')}",
            "",
            f"Amount in words: {amount_in_words}"
        ]
        logger.debug(f"Generated payslip text for employee_id: {emp.get('employee_id')}")
        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Error generating payslip text: {e}")
        raise

@payroll_bp.route('/generate_payslip/<employee_id>/<year>/<month>', methods=['GET'])
def generate_payslip(employee_id, year, month):
    """Generate payslip for a specific employee and month."""
    token = request.headers.get('Authorization')
    if not token:
        logger.error("Authorization token missing")
        return jsonify({'authorization': 'Authorization token missing'}), 401
    decoded_emp_id = decode_jwt(token)
    if not decoded_emp_id or decoded_emp_id != employee_id:
        logger.error(f"Unauthorized access: decoded_emp_id={decoded_emp_id}, requested employee_id={employee_id}")
        return jsonify({'authorization': 'Unauthorized access'}), 401
    try:
        year = int(year)
        month = int(month)
        if not (1 <= month <= 12):
            raise ValueError("Month must be between 1 and 12")
        if year < 1900 or year > 9999:
            raise ValueError("Year must be a valid four-digit number")
        salary_month = f"{year}-{month:02d}"
    except ValueError as e:
        logger.error(f"Invalid year or month: year={year}, month={month}, error={e}")
        return jsonify({'error': f'Invalid year or month: {e}'}), 400
    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed")
        return jsonify({'database': 'Database connection failed'}), 500
    try:
        cursor = conn.cursor()
        logger.debug(f"Fetching payslip for employee_id: {employee_id}, salary_month: {salary_month}")
        cursor.execute(
            """
            SELECT e.emp_id AS employee_id, e.first_name, e.last_name, e.date_of_joining, e.pan, e.uan, e.pf_number,
                   e.esic_ip_number AS esic_ip, e.designation, e.department, p.payment_status, p.salary_month,
                   p.basic_salary, p.house_rent_allowance, p.conveyance_allowance, p.other_allowance, p.provident_fund,
                   p.esic, p.tds, p.professional_tax, p.monthly_pay, p.total_deductions, p.monthly_net_pay, p.gross_earnings,
                   p.pay_date, p.pay_period, p.effective_workdays, p.lop_days, p.total_days_in_month, p.lop_deduction,
                   p.bank_name, p.bank_account_no, p.generated_by
            FROM Employee e
            JOIN payroll p ON e.emp_id = p.emp_id
            WHERE e.emp_id = %s AND p.salary_month = %s
            """,
            (employee_id, salary_month)
        )
        emp = cursor.fetchone()
        if not emp:
            logger.error(f"No payroll data found for employee_id: {employee_id}, salary_month: {salary_month}")
            return jsonify({'error': f'No payroll data found for {salary_month}'}), 404
        total_days_in_month = emp.get('total_days_in_month', 0)
        if total_days_in_month == 0:
            total_days_in_month = 30  # Fixed to 30 days
            logger.warning(f"total_days_in_month was 0 for employee_id {employee_id}, salary_month {salary_month}. Set to {total_days_in_month}")
            cursor.execute(
                """
                UPDATE payroll
                SET total_days_in_month = %s
                WHERE emp_id = %s AND salary_month = %s
                """,
                (total_days_in_month, employee_id, salary_month)
            )
            conn.commit()
        employee_name = f"{emp.get('first_name', '')} {emp.get('last_name', '')}".strip()
        per_day_salary = emp.get('monthly_pay', 0) / total_days_in_month if total_days_in_month > 0 else 0.0
        payslip_data = {
            'employee_id': emp.get('employee_id', 'N/A'),
            'employee_name': employee_name,
            'department': emp.get('department', 'N/A'),
            'designation': emp.get('designation', 'N/A'),
            'date_of_joining': emp.get('date_of_joining').strftime('%d/%m/%Y') if emp.get('date_of_joining') else 'N/A',
            'pan': emp.get('pan', 'N/A'),
            'uan': emp.get('uan', 'N/A'),
            'pf_number': emp.get('pf_number', 'N/A'),
            'esic_ip': emp.get('esic_ip', 'N/A'),
            'lop_days': emp.get('lop_days', 0),
            'effective_workdays': emp.get('effective_workdays', 0),
            'total_days_in_month': total_days_in_month,
            'per_day_salary': float(per_day_salary),
            'lop_deduction': float(emp.get('lop_deduction', 0)),
            'basic_salary': float(emp.get('basic_salary', 0)),
            'house_rent_allowance': float(emp.get('house_rent_allowance', 0)),
            'conveyance_allowance': float(emp.get('conveyance_allowance', 0)),
            'other_allowance': float(emp.get('other_allowance', 0)),
            'provident_fund': float(emp.get('provident_fund', 0)),
            'esic': float(emp.get('esic', 0)),
            'tds': float(emp.get('tds', 0)),
            'professional_tax': float(emp.get('professional_tax', 0)),
            'monthly_pay': float(emp.get('monthly_pay', 0)),
            'total_deductions': float(emp.get('total_deductions', 0)),
            'monthly_net_pay': float(emp.get('monthly_net_pay', 0)),
            'gross_earnings': float(emp.get('gross_earnings', 0)),
            'payment_status': emp.get('payment_status', 'N/A'),
            'pay_date': emp.get('pay_date'),
            'generated_by': emp.get('generated_by', 'N/A'),
            'pay_period': emp.get('pay_period', 'N/A'),
            'bank_name': emp.get('bank_name', 'N/A'),
            'bank_account_no': emp.get('bank_account_no', 'N/A'),
            'amount_in_words': num2words(emp.get('gross_earnings', 0), lang='en_IN').capitalize() + ' Rupees'
        }
        logger.info(f"Payslip data generated for employee_id {employee_id}, salary_month: {salary_month}, "
                    f"total_days_in_month: {total_days_in_month}, per_day_salary: {payslip_data['per_day_salary']:.2f}, "
                    f"lop_deduction: {payslip_data['lop_deduction']:.2f}, monthly_net_pay: {payslip_data['monthly_net_pay']:.2f}, "
                    f"gross_earnings: {payslip_data['gross_earnings']:.2f}, bank_name: {payslip_data['bank_name']}, "
                    f"bank_account_no: {payslip_data['bank_account_no']}")
        return jsonify(payslip_data), 200
    except pymysql.Error as e:
        logger.error(f"Database error in generate_payslip: {e}")
        return jsonify({'database': 'Database error occurred'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in generate_payslip: {e}")
        return jsonify({'error': 'Unexpected error occurred'}), 500
    finally:
        if conn:
            conn.close()
            logger.debug("Database connection closed")

@payroll_bp.route('/employees', methods=['GET'])
@cross_origin()
def get_employees():
    """Fetch a list of all employees for the dropdown in ManagePayslip."""
    token = request.headers.get('Authorization')
    emp_id, error, status = process_jwt_and_auth(token)
    if error:
        logger.error(f"Authorization failed: {error}")
        return jsonify(error), status
    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed")
        return jsonify({'database': 'Database connection failed'}), 500
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT emp_id AS employee_id, first_name, last_name
            FROM Employee
            """
        )
        employees = cursor.fetchall()
        if not employees:
            logger.warning("No employees found in database")
            return jsonify({'employees': []}), 200
        employee_list = [
            {
                'employee_id': emp['employee_id'],
                'employee_name': f"{emp['first_name'] or ''} {emp['last_name'] or ''}".strip()
            }
            for emp in employees
        ]
        logger.info(f"Fetched {len(employee_list)} employees for emp_id {emp_id}")
        return jsonify({'employees': employee_list}), 200
    except pymysql.Error as e:
        logger.error(f"Database error in get_employees: {e}")
        return jsonify({'database': 'Database error occurred'}), 500
    finally:
        if conn:
            conn.close()
            logger.debug("Database connection closed")

@payroll_bp.route('/manage_payslip', methods=['GET', 'POST'])
def manage_payslip():
    """Handle payslip operations for Admin or HR users."""
    token = request.headers.get('Authorization')
    emp_id, error, status = process_jwt_and_auth(token)
    if error:
        return jsonify(error), status
    if request.method == 'GET':
        conn = get_db_connection()
        if not conn:
            logger.error("Database connection failed")
            return jsonify({'database': 'Database connection failed'}), 500
        try:
            cursor = conn.cursor()
            data = request.get_json(silent=True) or {}
            employee_id = data.get('employee_id') or request.args.get('employee_id')
            month_param = data.get('month') or request.args.get('month')
            if not employee_id:
                logger.error("Missing employee_id parameter")
                return jsonify({'error': 'employee_id is required'}), 400
            current_date = datetime.now(TIMEZONE)
            if month_param == 'previous':
                prev_month_date = current_date.replace(day=1) - timedelta(days=1)
                salary_month = prev_month_date.strftime('%Y-%m')
            elif month_param:
                try:
                    year, month = map(int, month_param.split('-'))
                    if not (1 <= month <= 12):
                        raise ValueError
                    salary_month = f"{year}-{month:02d}"
                except ValueError:
                    logger.error(f"Invalid month format: {month_param}")
                    return jsonify({'error': 'Invalid month format. Use YYYY-MM or "previous"'}), 400
            else:
                salary_month = current_date.strftime('%Y-%m')
            logger.debug(f"Fetching payslip for employee_id: {employee_id}, salary_month: {salary_month}")
            cursor.execute(
                """
                SELECT e.emp_id AS employee_id, e.first_name, e.last_name, e.date_of_joining, e.pan, e.uan, e.pf_number,
                       e.esic_ip_number AS esic_ip, e.designation, e.department, p.payment_status, p.salary_month,
                       p.basic_salary, p.house_rent_allowance, p.conveyance_allowance, p.other_allowance, p.provident_fund,
                       p.esic, p.tds, p.professional_tax, p.monthly_pay, p.total_deductions, p.monthly_net_pay, p.gross_earnings,
                       p.pay_date, p.pay_period, p.effective_workdays, p.lop_days, p.total_days_in_month, p.lop_deduction,
                       p.bank_name, p.bank_account_no, p.generated_by
                FROM Employee e
                JOIN payroll p ON e.emp_id = p.emp_id
                WHERE e.emp_id = %s AND p.salary_month = %s
                """,
                (employee_id, salary_month)
            )
            emp = cursor.fetchone()
            if not emp:
                logger.error(f"No payroll data found for employee_id: {employee_id}, salary_month: {salary_month}")
                return jsonify({'error': f'No payroll data found for {salary_month}'}), 404
            year, month = map(int, salary_month.split('-'))
            total_days_in_month = emp.get('total_days_in_month', 0)
            if total_days_in_month == 0:
                total_days_in_month = 30  # Fixed to 30 days
                logger.warning(f"total_days_in_month was 0 for employee_id {employee_id}, salary_month {salary_month}. Set to {total_days_in_month}")
                cursor.execute(
                    """
                    UPDATE payroll
                    SET total_days_in_month = %s
                    WHERE emp_id = %s AND salary_month = %s
                    """,
                    (total_days_in_month, employee_id, salary_month)
                )
                conn.commit()
            employee_name = f"{emp.get('first_name', '')} {emp.get('last_name', '')}".strip()
            per_day_salary = emp.get('monthly_pay', 0) / total_days_in_month if total_days_in_month > 0 else 0.0
            payslip_data = {
                'employee_id': emp.get('employee_id', 'N/A'),
                'employee_name': employee_name,
                'department': emp.get('department', 'N/A'),
                'designation': emp.get('designation', 'N/A'),
                'date_of_joining': emp.get('date_of_joining').strftime('%d/%m/%Y') if emp.get('date_of_joining') else 'N/A',
                'pan': emp.get('pan', 'N/A'),
                'uan': emp.get('uan', 'N/A'),
                'pf_number': emp.get('pf_number', 'N/A'),
                'esic_ip': emp.get('esic_ip', 'N/A'),
                'lop_days': emp.get('lop_days', 0),
                'effective_workdays': emp.get('effective_workdays', 0),
                'total_days_in_month': total_days_in_month,
                'per_day_salary': float(per_day_salary),
                'lop_deduction': float(emp.get('lop_deduction', 0)),
                'basic_salary': float(emp.get('basic_salary', 0)),
                'house_rent_allowance': float(emp.get('house_rent_allowance', 0)),
                'conveyance_allowance': float(emp.get('conveyance_allowance', 0)),
                'other_allowance': float(emp.get('other_allowance', 0)),
                'provident_fund': float(emp.get('provident_fund', 0)),
                'esic': float(emp.get('esic', 0)),
                'tds': float(emp.get('tds', 0)),
                'professional_tax': float(emp.get('professional_tax', 0)),
                'monthly_pay': float(emp.get('monthly_pay', 0)),
                'total_deductions': float(emp.get('total_deductions', 0)),
                'monthly_net_pay': float(emp.get('monthly_net_pay', 0)),
                'gross_earnings': float(emp.get('gross_earnings', 0)),
                'payment_status': emp.get('payment_status', 'N/A'),
                'pay_date': emp.get('pay_date'),
                'generated_by': emp.get('generated_by', 'N/A'),
                'pay_period': emp.get('pay_period', 'N/A'),
                'bank_name': emp.get('bank_name', 'N/A'),
                'bank_account_no': emp.get('bank_account_no', 'N/A'),
                'amount_in_words': num2words(emp.get('gross_earnings', 0), lang='en_IN').capitalize() + ' Rupees'
            }
            logger.info(f"Payslip data retrieved for employee_id {employee_id}, salary_month: {salary_month}, "
                        f"total_days_in_month: {total_days_in_month}, per_day_salary: {payslip_data['per_day_salary']:.2f}, "
                        f"lop_deduction: {payslip_data['lop_deduction']:.2f}, monthly_net_pay: {payslip_data['monthly_net_pay']:.2f}, "
                        f"gross_earnings: {payslip_data['gross_earnings']:.2f}, bank_name: {payslip_data['bank_name']}, "
                        f"bank_account_no: {payslip_data['bank_account_no']}")
            return jsonify(payslip_data), 200
        except pymysql.Error as e:
            logger.error(f"Database error in manage_payslip GET: {e}")
            return jsonify({'database': 'Database error occurred'}), 500
        except Exception as e:
            logger.error(f"Unexpected error in manage_payslip GET: {e}")
            return jsonify({'error': 'Unexpected error occurred'}), 500
        finally:
            if conn:
                conn.close()
                logger.debug("Database connection closed")
    elif request.method == 'POST':
        conn = get_db_connection()
        if not conn:
            logger.error("Database connection failed")
            return jsonify({'database': 'Database connection failed'}), 500
        try:
            cursor = conn.cursor()
            data = request.get_json()
            if not data:
                logger.error("JSON payload missing in request")
                return jsonify({'error': 'JSON payload is required'}), 400
            required_fields = ['employee_id', 'salary_month', 'pay_period', 'monthly_pay']
            errors = validate_required_fields(data, required_fields)
            if errors:
                logger.error(f"Validation errors: {', '.join(errors)}")
                return jsonify({'error': errors}), 400
            employee_id = data['employee_id']
            salary_month = data['salary_month']
            pay_period = data['pay_period']
            monthly_pay = float(data['monthly_pay'])
            pay_date = data.get('pay_date')
            bank_name = data.get('bank_name', 'N/A')
            bank_account_no = data.get('bank_account_no', 'N/A')
            payment_status = data.get('payment_status', 'Pending')
            try:
                year, month = map(int, salary_month.split('-'))
                if not (1 <= month <= 12):
                    raise ValueError
            except ValueError:
                logger.error(f"Invalid salary_month format: {salary_month}")
                return jsonify({'error': 'salary_month must be in YYYY-MM format'}), 400
            if monthly_pay < 0:
                logger.error(f"Negative monthly_pay: {monthly_pay}")
                return jsonify({'error': 'monthly_pay cannot be negative'}), 400
            effective_workdays, lop_days = get_attendance_summary(employee_id, year, month)
            total_days_in_month = 30  # Fixed to 30 days
            if effective_workdays is None or lop_days is None:
                cursor.execute(
                    """
                    SELECT holiday_date
                    FROM company_holidays
                    WHERE holiday_date BETWEEN %s AND %s
                    """,
                    (f"{year}-{month:02d}-01", f"{year}-{month:02d}-{total_days_in_month}")
                )
                holiday_dates = {row['holiday_date'] for row in cursor.fetchall()}
                non_working_days = len(holiday_dates) + sum(1 for day in range(1, total_days_in_month + 1) if datetime(year, month, day).weekday() >= 5)
                effective_workdays = non_working_days
                lop_days = total_days_in_month - non_working_days
                logger.warning(f"Set default: effective_workdays={effective_workdays}, lop_days={lop_days}, total_days_in_month={total_days_in_month} for employee_id {employee_id}")
                cursor.execute(
                    """
                    INSERT INTO error_log (employee_id, error_message, error_time)
                    VALUES (%s, %s, %s)
                    """,
                    (employee_id, f"Failed to fetch attendance data for {salary_month}", datetime.now(TIMEZONE))
                )
            parsed_pay_date = None
            if payment_status == 'Paid':
                if pay_date:
                    try:
                        parsed_pay_date = datetime.strptime(pay_date, '%Y-%m-%d').date()
                    except ValueError:
                        logger.error(f"Invalid pay_date format: {pay_date}")
                        return jsonify({'error': 'Invalid pay_date format. Use YYYY-MM-DD'}), 400
                else:
                    parsed_pay_date = datetime.now(TIMEZONE).date()
            cursor.execute('SELECT * FROM Employee WHERE emp_id = %s', (employee_id,))
            if not cursor.fetchone():
                logger.error(f"Employee ID {employee_id} not found")
                return jsonify({'error': f'Employee ID {employee_id} not found'}), 404
            upsert_payroll(cursor, employee_id, salary_month, monthly_pay, payment_status, parsed_pay_date, emp_id,
                           pay_period, effective_workdays, lop_days, total_days_in_month, bank_name, bank_account_no)
            conn.commit()
            components = calculate_salary_components(monthly_pay, total_days_in_month, effective_workdays, lop_days)
            logger.info(f"Payslip data managed (POST) for employee_id {employee_id}, month {salary_month}, "
                        f"gross_earnings: {components['gross_earnings']:.2f}, monthly_net_pay: {components['monthly_net_pay']:.2f}, "
                        f"per_day_salary: {components['per_day_salary']:.2f}, lop_deduction: {components['lop_deduction']:.2f}, "
                        f"effective_workdays: {effective_workdays}, lop_days: {lop_days}, total_days_in_month: {total_days_in_month}, "
                        f"bank_name: {bank_name}, bank_account_no: {bank_account_no}")
            return jsonify({
                'message': 'Payslip data managed successfully',
                'payment_status': payment_status,
                'effective_workdays': effective_workdays,
                'lop_days': lop_days,
                'total_days_in_month': total_days_in_month,
                'per_day_salary': components['per_day_salary'],
                'lop_deduction': components['lop_deduction'],
                'bank_name': bank_name,
                'bank_account_no': bank_account_no,
                **components
            }), 200
        except pymysql.Error as e:
            logger.error(f"Database error in manage_payslip POST: {e}")
            conn.rollback()
            return jsonify({'database': 'Database error occurred'}), 500
        except Exception as e:
            logger.error(f"Unexpected error in manage_payslip POST: {e}")
            conn.rollback()
            return jsonify({'error': 'Unexpected error occurred'}), 500
        finally:
            if conn:
                conn.close()
                logger.debug("Database connection closed")

@payroll_bp.route('/payslips/<employee_id>/<salary_month>', methods=['PUT'])
def update_payslip(employee_id, salary_month):
    """Update payslip data for a specific employee and month."""
    token = request.headers.get('Authorization')
    admin_emp_id, error, status = process_jwt_and_auth(token)
    if error:
        return jsonify(error), status
    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed")
        return jsonify({'database': 'Database connection failed'}), 500
    try:
        cursor = conn.cursor()
        data = request.get_json()
        if not data:
            logger.error("JSON payload missing in request")
            return jsonify({'error': 'JSON payload is required'}), 400
        try:
            year, month = map(int, salary_month.split('-'))
            if not (1 <= month <= 12):
                raise ValueError
        except ValueError:
            logger.error(f"Invalid salary_month format: {salary_month}")
            return jsonify({'error': 'salary_month must be in YYYY-MM format'}), 400
        required_fields = ['pay_period', 'monthly_pay']
        errors = validate_required_fields(data, required_fields)
        if errors:
            logger.error(f"Validation errors: {', '.join(errors)}")
            return jsonify({'error': errors}), 400
        monthly_pay = float(data['monthly_pay'])
        pay_period = data['pay_period']
        pay_date = data.get('pay_date')
        bank_name = data.get('bank_name', 'N/A')
        bank_account_no = data.get('bank_account_no', 'N/A')
        payment_status = data.get('payment_status', 'Pending')
        if monthly_pay < 0:
            logger.error(f"Negative monthly_pay: {monthly_pay}")
            return jsonify({'error': 'monthly_pay cannot be negative'}), 400
        cursor.execute(
            "SELECT * FROM payroll WHERE emp_id = %s AND salary_month = %s",
            (employee_id, salary_month)
        )
        if not cursor.fetchone():
            logger.error(f"No payroll record found for employee_id {employee_id}, salary_month {salary_month}")
            return jsonify({'error': f'No payroll record found for {salary_month}'}), 404
        effective_workdays, lop_days = get_attendance_summary(employee_id, year, month)
        total_days_in_month = 30  # Fixed to 30 days
        if effective_workdays is None or lop_days is None:
            cursor.execute(
                """
                SELECT holiday_date
                FROM company_holidays
                WHERE holiday_date BETWEEN %s AND %s
                """,
                (f"{year}-{month:02d}-01", f"{year}-{month:02d}-{total_days_in_month}")
            )
            holiday_dates = {row['holiday_date'] for row in cursor.fetchall()}
            non_working_days = len(holiday_dates) + sum(1 for day in range(1, total_days_in_month + 1) if datetime(year, month, day).weekday() >= 5)
            effective_workdays = non_working_days
            lop_days = total_days_in_month - non_working_days
            logger.warning(f"Set default: effective_workdays={effective_workdays}, lop_days={lop_days}, total_days_in_month={total_days_in_month} for employee_id {employee_id}")
            cursor.execute(
                """
                INSERT INTO error_log (employee_id, error_message, error_time)
                VALUES (%s, %s, %s)
                """,
                (employee_id, f"Failed to fetch attendance data for {salary_month}", datetime.now(TIMEZONE))
            )
        parsed_pay_date = None
        if payment_status == 'Paid':
            if pay_date:
                try:
                    parsed_pay_date = datetime.strptime(pay_date, '%Y-%m-%d').date()
                except ValueError:
                    logger.error(f"Invalid pay_date format: {pay_date}")
                    return jsonify({'error': 'Invalid pay_date format. Use YYYY-MM-DD'}), 400
            else:
                parsed_pay_date = datetime.now(TIMEZONE).date()
        cursor.execute('SELECT * FROM Employee WHERE emp_id = %s', (employee_id,))
        if not cursor.fetchone():
            logger.error(f"Employee ID {employee_id} not found")
            return jsonify({'error': f'Employee ID {employee_id} not found'}), 404
        upsert_payroll(cursor, employee_id, salary_month, monthly_pay, payment_status, parsed_pay_date, admin_emp_id,
                       pay_period, effective_workdays, lop_days, total_days_in_month, bank_name, bank_account_no)
        conn.commit()
        components = calculate_salary_components(monthly_pay, total_days_in_month, effective_workdays, lop_days)
        logger.info(f"Payslip data updated (PUT) for employee_id {employee_id}, month {salary_month}, "
                    f"gross_earnings: {components['gross_earnings']:.2f}, monthly_net_pay: {components['monthly_net_pay']:.2f}, "
                    f"per_day_salary: {components['per_day_salary']:.2f}, lop_deduction: {components['lop_deduction']:.2f}, "
                    f"effective_workdays: {effective_workdays}, lop_days: {lop_days}, total_days_in_month: {total_days_in_month}, "
                    f"bank_name: {bank_name}, bank_account_no: {bank_account_no}")
        return jsonify({
            'message': 'Payslip data updated successfully',
            'payment_status': payment_status,
            'effective_workdays': effective_workdays,
            'lop_days': lop_days,
            'total_days_in_month': total_days_in_month,
            'per_day_salary': components['per_day_salary'],
            'lop_deduction': components['lop_deduction'],
            'bank_name': bank_name,
            'bank_account_no': bank_account_no,
            **components
        }), 200
    except pymysql.Error as e:
        logger.error(f"Database error in update_payslip: {e}")
        conn.rollback()
        return jsonify({'database': 'Database error occurred'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in update_payslip: {e}")
        conn.rollback()
        return jsonify({'error': 'Unexpected error occurred'}), 500
    finally:
        if conn:
            conn.close()
            logger.debug("Database connection closed")

def generate_monthly_payslips(year=None, month=None):
    """Generate payslips for all active employees for the specified or previous month."""
    logger.info("Starting monthly payslip generation")
    conn = get_db_connection()
    if not conn:
        logger.error("Failed to connect to database for payslip generation")
        return

    successful_inserts = 0
    try:
        cursor = conn.cursor()
        current_date = datetime.now(TIMEZONE)
        if year and month:
            prev_month_date = datetime(year, month, 1)
            prev_month_year = year
            prev_month = month
        else:
            prev_month_date = current_date.replace(day=1) - timedelta(days=1)
            prev_month_year = prev_month_date.year
            prev_month = prev_month_date.month
        prev_month_str = prev_month_date.strftime('%Y-%m')
        days_in_month = 30  # Fixed to 30 days
        logger.debug(f"Generating payslips for month: {prev_month_str}")

        cursor.execute(
            """
            SELECT holiday_date
            FROM company_holidays
            WHERE holiday_date BETWEEN %s AND %s
            """,
            (f"{prev_month_year}-{prev_month:02d}-01", f"{prev_month_year}-{prev_month:02d}-{days_in_month}")
        )
        holiday_dates = {row['holiday_date'] for row in cursor.fetchall()}
        non_working_days = len(holiday_dates) + sum(1 for day in range(1, days_in_month + 1) if datetime(prev_month_year, prev_month, day).weekday() >= 5)

        cursor.execute(
            """
            SELECT emp_id AS employee_id, first_name, last_name, date_of_joining, pan, uan, pf_number,
                   esic_ip_number AS esic_ip, designation, department, monthly_pay, bank_name, bank_account_no
            FROM Employee
            WHERE employment_type != 'Terminated'
            """
        )
        employees = cursor.fetchall()
        if not employees:
            logger.warning("No active employees found for payslip generation")
            conn.close()
            return

        upload_folder = current_app.config.get('UPLOAD_FOLDER', os.path.join(os.getcwd(), 'payslips'))
        os.makedirs(upload_folder, exist_ok=True)

        for emp in employees:
            employee_id = emp['employee_id']
            logger.debug(f"Processing payslip for employee_id: {employee_id}")

            joining_date = emp.get('date_of_joining')
            start_day = 1
            total_days_in_month = days_in_month
            if joining_date and joining_date.month == prev_month and joining_date.year == prev_month_year:
                start_day = joining_date.day
                total_days_in_month = max(days_in_month - start_day + 1, 0)
                non_working_days = len([d for d in holiday_dates if d.day >= start_day]) + sum(
                    1 for day in range(start_day, days_in_month + 1) if datetime(prev_month_year, prev_month, day).weekday() >= 5)

            cursor.execute(
                "SELECT * FROM payroll WHERE emp_id = %s AND salary_month = %s",
                (employee_id, prev_month_str)
            )
            if cursor.fetchone():
                logger.debug(f"Payslip already exists for employee_id {employee_id} for {prev_month_str}")
                continue

            effective_workdays, lop_days = get_attendance_summary(employee_id, prev_month_year, prev_month)
            if effective_workdays is None or lop_days is None:
                logger.warning(f"Could not fetch attendance data for employee_id {employee_id}, month {prev_month_str}. Setting defaults.")
                effective_workdays = non_working_days
                lop_days = total_days_in_month - non_working_days
                cursor.execute(
                    """
                    INSERT INTO error_log (employee_id, error_message, error_time)
                    VALUES (%s, %s, %s)
                    """,
                    (employee_id, f"Failed to fetch attendance data for {prev_month_str}", datetime.now(TIMEZONE))
                )

            if effective_workdays + lop_days > total_days_in_month:
                logger.error(f"Invalid attendance data for employee_id {employee_id}: effective_workdays={effective_workdays}, "
                             f"lop_days={lop_days}, total_days_in_month={total_days_in_month}")
                cursor.execute(
                    """
                    INSERT INTO error_log (employee_id, error_message, error_time)
                    VALUES (%s, %s, %s)
                    """,
                    (employee_id, f"Invalid attendance data: effective_workdays={effective_workdays}, lop_days={lop_days}", datetime.now(TIMEZONE))
                )
                continue

            monthly_pay = float(emp.get('monthly_pay', 60000.0))  # Fetch from Employee table
            bank_name = emp.get('bank_name', 'N/A')
            bank_account_no = emp.get('bank_account_no', 'N/A')

            components = calculate_salary_components(monthly_pay, total_days_in_month, effective_workdays, lop_days)
            payment_status = 'Paid' if components['gross_earnings'] > 0 and effective_workdays > 0 else 'Pending'
            pay_date = datetime.now(TIMEZONE).date() if payment_status == 'Paid' else None
            generated_by = 'SYSTEM'  # Default for automated generation

            upsert_payroll(cursor, employee_id, prev_month_str, monthly_pay, payment_status, pay_date, generated_by,
                           prev_month_str, effective_workdays, lop_days, total_days_in_month, bank_name, bank_account_no)

            payslip_data = {
                'employee_id': employee_id,
                'employee_name': f"{emp.get('first_name', '')} {emp.get('last_name', '')}".strip(),
                'department': emp.get('department', 'N/A'),
                'designation': emp.get('designation', 'N/A'),
                'date_of_joining': emp.get('date_of_joining').strftime('%d/%m/%Y') if emp.get('date_of_joining') else 'N/A',
                'pan': emp.get('pan', 'N/A'),
                'uan': emp.get('uan', 'N/A'),
                'pf_number': emp.get('pf_number', 'N/A'),
                'esic_ip': emp.get('esic_ip', 'N/A'),
                'lop_days': lop_days,
                'effective_workdays': effective_workdays,
                'total_days_in_month': total_days_in_month,
                'per_day_salary': components['per_day_salary'],
                'lop_deduction': components['lop_deduction'],
                'basic_salary': components['basic_salary'],
                'house_rent_allowance': components['house_rent_allowance'],
                'conveyance_allowance': components['conveyance_allowance'],
                'other_allowance': components['other_allowance'],
                'provident_fund': components['provident_fund'],
                'esic': components['esic'],
                'tds': components['tds'],
                'professional_tax': components['professional_tax'],
                'monthly_pay': components['monthly_pay'],
                'total_deductions': components['total_deductions'],
                'monthly_net_pay': components['monthly_net_pay'],
                'gross_earnings': components['gross_earnings'],
                'payment_status': payment_status,
                'pay_date': pay_date,
                'generated_by': generated_by,
                'pay_period': prev_month_str,
                'bank_name': bank_name,
                'bank_account_no': bank_account_no,
                'amount_in_words': num2words(components['gross_earnings'], lang='en_IN').capitalize() + ' Rupees',
                'salary_month': prev_month_str
            }

            try:
                text_content = generate_payslip_text(payslip_data)
                doc = fitz.open()
                page = doc.new_page()
                y = 50
                for line in text_content.split('\n'):
                    if line.strip():
                        page.insert_text((50, y), line.strip(), fontsize=11)
                        y += 20
                filename = f"payslip_{employee_id}_{prev_month_str}.pdf"
                pdf_path = os.path.join(upload_folder, secure_filename(filename))
                doc.save(pdf_path)
                doc.close()
                logger.info(f"Payslip PDF generated for employee_id {employee_id} for {prev_month_str} at {pdf_path}")
                successful_inserts += 1
            except Exception as e:
                logger.error(f"Failed to generate PDF payslip for employee_id {employee_id}: {e}")
                cursor.execute(
                    """
                    INSERT INTO error_log (employee_id, error_message, error_time)
                    VALUES (%s, %s, %s)
                    """,
                    (employee_id, f"Failed to generate PDF payslip for {prev_month_str}: {e}", datetime.now(TIMEZONE))
                )
                continue

        conn.commit()
        logger.info(f"Monthly payslip generation completed: processed {len(employees)} employees, inserted {successful_inserts} payroll records")
    except pymysql.Error as e:
        logger.error(f"Database error in generate_monthly_payslips: {e}")
        conn.rollback()
    except Exception as e:
        logger.error(f"Unexpected error in generate_monthly_payslips: {e}")
        conn.rollback()
    finally:
        if conn:
            conn.close()
            logger.debug("Database connection closed")

@payroll_bp.route('/generate_payslips/<year>/<month>', methods=['POST'])
def generate_payslips_manual(year, month):
    """Manually trigger payslip generation for a specific month."""
    token = request.headers.get('Authorization')
    admin_emp_id, error, status = process_jwt_and_auth(token)
    if error:
        return jsonify(error), status
    try:
        year, month = int(year), int(month)
        if not (1 <= month <= 12):
            raise ValueError("Month must be between 1 and 12")
        if not (1900 <= year <= 9999):
            raise ValueError("Year must be a valid four-digit number")
        generate_monthly_payslips(year, month)
        prev_month_str = f"{year}-{month:02d}"
        logger.info(f"Manual payslip generation triggered for {prev_month_str} by admin/HR {admin_emp_id}")
        return jsonify({'message': f'Payslip generation triggered for {prev_month_str}'}), 200
    except ValueError as e:
        logger.error(f"Invalid year or month: year={year}, month={month}, error={e}")
        return jsonify({'error': 'Invalid year or month'}), 400
    except Exception as e:
        logger.error(f"Unexpected error in generate_payslips_manual: {e}")
        return jsonify({'error': 'Unexpected error occurred'}), 500

def init_payslip_scheduler(app):
    """Initialize the payslip generation scheduler."""
    with app.app_context():
        scheduler = BackgroundScheduler(timezone=TIMEZONE)

        if not scheduler.get_job('generate_payslips'):
            scheduler.add_job(
                generate_monthly_payslips,
                trigger=CronTrigger(day=9, hour=23, minute=59, timezone=TIMEZONE),
                id='generate_payslips',
                name='Generate payslips on 9th at 23:59 each month'
            )

        if not scheduler.running:
            scheduler.start()
            logger.info("Payslip scheduler started successfully.")
