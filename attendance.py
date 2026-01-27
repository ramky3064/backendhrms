from flask import Blueprint, request, jsonify, current_app
from flask_jwt_extended import JWTManager, jwt_required, get_jwt_identity, decode_token
import logging
from datetime import datetime,timedelta,date,timezone
import pytz
import re
import pymysql
from geopy.distance import geodesic
from flask_mail import Mail, Message

# Setup logging
logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger(__name__)

# Initialize Blueprint
attendance_bp = Blueprint('attendance', __name__)

# Initialize JWTManager
jwt = JWTManager()

# Timezone setup
def get_timezone():
    return pytz.timezone(current_app.config.get('TIMEZONE', 'Asia/Kolkata'))

def get_db_connection():
    """Establish database connection using main app's config."""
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
        logger.error(f"DB connection failed: {e}")
        return None

def get_user_role(emp_id, conn):
    """Fetch user role from the user and user_role tables."""
    try:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (emp_id,)
        )
        user = cursor.fetchone()
        return user['user_role'] if user else None
    except pymysql.Error as e:
        logger.error(f"Error fetching user role: {e}")
        return None

def parse_duration(duration_str):
    """Parse duration string (e.g., '2hrs 30min 15sec') to seconds."""
    if not duration_str:
        return 0
    match = re.match(r'(\d+)hrs\s+(\d+)min\s+(\d+)sec', duration_str)
    if not match:
        return 0
    hours, minutes, seconds = map(int, match.groups())
    return hours * 3600 + minutes * 60 + seconds

def format_duration(seconds):
    """Format seconds to duration string (e.g., '2hrs 30min 15sec')."""
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    seconds = int(seconds % 60)
    return f"{hours}hrs {minutes}min {seconds}sec"

def get_employee_location(emp_id):
    """Retrieve employee location or default office location."""
    conn = get_db_connection()
    if not conn:
        logger.error(f"DB connection failed for emp_id={emp_id}")
        return None
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT latitude, longitude, radius
            FROM location
            WHERE emp_id = %s
            ORDER BY created_at DESC LIMIT 1
            """,
            (emp_id,)
        )
        location = cursor.fetchone()
        if location:
            logger.debug(f"Found specific location for emp_id={emp_id}: lat={location['latitude']}, lon={location['longitude']}")
            return (
                float(location['latitude']),
                float(location['longitude']),
                float(location['radius'])
            )

        cursor.execute("SELECT work_from FROM Employee WHERE emp_id = %s", (emp_id,))
        employee = cursor.fetchone()
        if not employee:
            logger.warning(f"Employee not found: emp_id={emp_id}")
            return None

        if employee['work_from'] == 'home':
            logger.debug(f"Permanent home mode for emp_id={emp_id}, no location check needed")
            return None

        today = datetime.now(get_timezone()).date()
        cursor.execute(
            """
            SELECT request_id FROM wfh_request
            WHERE employee_id = %s
            AND status = 'approved'
            AND start_date <= %s
            AND (end_date IS NULL OR end_date >= %s)
            """,
            (emp_id, today, today)
        )
        if cursor.fetchone():
            logger.debug(f"Active WFH request for emp_id={emp_id}, no location check needed")
            return None

        cursor.execute(
            """
            SELECT latitude, longitude, radius
            FROM location
            WHERE emp_id = 'OFFICE_DEFAULT'
            ORDER BY created_at DESC LIMIT 1
            """
        )
        default_location = cursor.fetchone()
        if default_location:
            logger.debug(f"Using default office location for emp_id={emp_id}: lat={default_location['latitude']}, lon={default_location['longitude']}")
            return (
                float(default_location['latitude']),
                float(default_location['longitude']),
                float(default_location['radius'])
            )
        else:
            logger.error(f"No OFFICE_DEFAULT location set for emp_id={emp_id}")
            return None
    except pymysql.Error as e:
        logger.error(f"Error fetching location for emp_id={emp_id}: {e}")
        return None
    finally:
        conn.close()

@attendance_bp.route('/punch', methods=['POST', 'OPTIONS'])
@jwt_required()
def punch():
    """Handle punch-in and punch-out with location validation."""
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    action = request.form.get('action')
    if not action or action not in ['punchin', 'punchout']:
        logger.warning(f"Invalid or missing action for emp_id={emp_id}: {action}")
        return jsonify({'message': 'Valid action required (punchin or punchout)'}), 400

    try:
        lat = request.form.get('latitude')
        lon = request.form.get('longitude')
        if lat is None or lon is None:
            logger.warning(f"Missing lat/lon for emp_id={emp_id}: lat={lat}, lon={lon}")
            return jsonify({'message': f"Missing {'latitude' if lat is None else 'longitude'}"}), 400

        lat = lat.strip()
        lon = lon.strip()
        if not lat or not lon:
            logger.warning(f"Empty lat/lon for emp_id={emp_id}: lat={lat}, lon={lon}")
            return jsonify({'message': f"Empty {'latitude' if not lat else 'longitude'}"}), 400

        try:
            lat = float(lat)
            lon = float(lon)
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                logger.warning(f"Invalid coords for emp_id={emp_id}: lat={lat}, lon={lon}")
                return jsonify({'message': f"Invalid coords: lat={lat}, lon={lon}"}), 400
        except ValueError as e:
            logger.warning(f"Non-numeric lat/lon for emp_id={emp_id}: lat={lat}, lon={lon}, error={e}")
            return jsonify({'message': f"Non-numeric lat/lon: lat={lat}, lon={lon}"}), 400
    except Exception as e:
        logger.error(f"Coord validation error for emp_id={emp_id}: {e}")
        return jsonify({'message': 'Coordinate validation error'}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'DB connection failed'}), 500
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT work_from FROM Employee WHERE emp_id = %s", (emp_id,))
        employee = cursor.fetchone()
        if not employee:
            logger.warning(f"Employee not found: emp_id={emp_id}")
            return jsonify({'message': 'Employee not found'}), 404

        is_wfh = False
        is_hybrid = False
        today = datetime.now(get_timezone()).date()

        if employee['work_from'] == 'home':
            is_wfh = True
            logger.debug(f"Permanent home mode for emp_id={emp_id}, no location check needed")
        else:
            cursor.execute("""
                SELECT request_id, start_date, end_date FROM wfh_request
                WHERE employee_id = %s
                AND status = 'approved'
                AND start_date <= %s
                AND (end_date IS NULL OR end_date >= %s)
            """, (emp_id, today, today))
            wfh_request = cursor.fetchone()
            if wfh_request:
                is_hybrid = True
                is_wfh = True
                logger.debug(f"Hybrid mode ON for emp_id={emp_id}, request_id={wfh_request['request_id']}, start_date={wfh_request['start_date']}, end_date={wfh_request['end_date']}")
            else:
                logger.debug(f"No active WFH for emp_id={emp_id}, work_from={employee['work_from']}")

        user_location = (lat, lon)
        location_status = 'unknown'

        if is_wfh:
            location_status = 'any'
            logger.info(f"WFH active, allowing punch from any location for emp_id={emp_id}")
        else:
            location_data = get_employee_location(emp_id)
            if not location_data:
                logger.warning(f"No valid location for emp_id={emp_id}, action={action}")
                return jsonify({
                    'message': 'No valid location set for this employee. Contact Admin/HR to set a location.'
                }), 403

            emp_lat, emp_lon, radius = location_data
            employee_location = (emp_lat, emp_lon)
            distance = geodesic(user_location, employee_location).meters
            location_status = 'office'
            if distance > radius:
                logger.warning(f"Punch outside {location_status} for emp_id={emp_id}, action={action}, distance={distance}m, lat={lat}, lon={lon}")
                return jsonify({'message': f"Not at {location_status} location"}), 403

        now = datetime.now(get_timezone())
        logger.info(f"Punch attempt: emp_id={emp_id}, action={action}, lat={lat}, lon={lon}, is_wfh={is_wfh}, is_hybrid={is_hybrid}, location={location_status}")

        cursor.execute("""
            SELECT id, punch_in, punch_out, work_duration, first_punchin
            FROM attendance
            WHERE employee_id = %s AND DATE(punch_date) = %s FOR UPDATE
        """, (emp_id, today))
        existing_record = cursor.fetchone()

        if action == 'punchin':
            if existing_record and existing_record['punch_out'] is None:
                logger.warning(f"Already punched in: emp_id={emp_id}")
                return jsonify({
                    'message': 'Already punched in. Punch out first!',
                    'status': 'punched_in'
                }), 409

            if existing_record:
                punch_in_time = get_timezone().localize(existing_record['punch_in'])
                if (now - punch_in_time).total_seconds() < 5:
                    logger.warning(f"Rapid punch-in for emp_id={emp_id}")
                    return jsonify({
                        'message': 'Chill, too soon to punch in again!',
                        'status': 'rapid_attempt'
                    }), 429

            try:
                # Insert into raw_attendance for punch-in
                cursor.execute("""
                    INSERT INTO raw_attendance (employee_id, punch_timestamp, punch_type, punch_date, is_biometric)
                    VALUES (%s, %s, %s, %s, %s)
                """, (emp_id, now, 1, today, 1))

                # Update or insert into attendance
                if existing_record:
                    cursor.execute("""
                        UPDATE attendance
                        SET punch_in = %s, punch_out = NULL, is_wfh = %s
                        WHERE id = %s
                    """, (now, is_wfh, existing_record['id']))
                else:
                    cursor.execute("""
                        INSERT INTO attendance (employee_id, punch_in, first_punchin, punch_date, is_wfh)
                        VALUES (%s, %s, %s, %s, %s)
                    """, (emp_id, now, now, today, is_wfh))
                conn.commit()
                logger.info(f"Punch-in success: emp_id={emp_id}, is_wfh={is_wfh}, location=({lat}, {lon})")
                return jsonify({
                    'message': 'Punched in like a pro!',
                    'status': 'punched_in',
                    'emp_id': emp_id,
                    'punch_in_time': now.isoformat(),
                    'first_punchin': now.isoformat() if not existing_record else (existing_record['first_punchin'].isoformat() if existing_record['first_punchin'] else None),
                    'is_wfh': is_wfh
                }), 200
            except pymysql.err.IntegrityError as e:
                logger.error(f"Duplicate punch-in for emp_id={emp_id} on {today}: {e}")
                return jsonify({
                    'message': 'Duplicate punch-in attempt!',
                    'status': 'duplicate'
                }), 409

        elif action == 'punchout':
            if not existing_record:
                logger.warning(f"No punch-in record for emp_id={emp_id}")
                return jsonify({
                    'message': 'No punch-in record found today',
                    'status': 'no_punch_in'
                }), 404

            if existing_record['punch_out'] is not None:
                logger.warning(f"No open session for emp_id={emp_id}")
                return jsonify({
                    'message': 'Already punched out today!',
                    'status': 'already_punched_out'
                }), 409

            punch_in_time = get_timezone().localize(existing_record['punch_in'])
            punch_out_time = now
            session_duration = punch_out_time - punch_in_time
            session_seconds = session_duration.total_seconds()

            current_work_seconds = parse_duration(existing_record['work_duration'] or '')
            total_work_seconds = current_work_seconds + session_seconds

            work_duration = format_duration(total_work_seconds)
            total_daily_duration = f"{work_duration} / 9hrs"

            try:
                # Insert into raw_attendance for punch-out
                cursor.execute("""
                    INSERT INTO raw_attendance (employee_id, punch_timestamp, punch_type, punch_date, is_biometric)
                    VALUES (%s, %s, %s, %s, %s)
                """, (emp_id, now, 0, today, 1))

                # Update attendance
                cursor.execute("""
                    UPDATE attendance
                    SET punch_out = %s, work_duration = %s, total_daily_duration = %s, is_wfh = %s
                    WHERE id = %s
                """, (now, work_duration, total_daily_duration, is_wfh, existing_record['id']))
                conn.commit()
                logger.info(f"Punch-out success: emp_id={emp_id}, is_wfh={is_wfh}, work_duration={work_duration}")
                return jsonify({
                    'message': 'Punched out, nice job!',
                    'status': 'punched_out',
                    'emp_id': emp_id,
                    'session_duration': format_duration(session_seconds),
                    'total_daily_duration': total_daily_duration,
                    'punch_out_time': now.isoformat(),
                    'first_punchin': existing_record['first_punchin'].isoformat() if existing_record['first_punchin'] else None,
                    'is_wfh': is_wfh
                }), 200
            except pymysql.err.IntegrityError as e:
                logger.error(f"Duplicate punch-out for emp_id={emp_id} on {today}: {e}")
                return jsonify({
                    'message': 'Duplicate punch-out attempt!',
                    'status': 'duplicate'
                }), 409

    except pymysql.Error as e:
        logger.error(f"DB error during punch for emp_id={emp_id}: {e}")
        return jsonify({'message': 'DB error occurred'}), 500
    finally:
        if conn:
            conn.close()

@attendance_bp.route('/punch-status', methods=['GET', 'OPTIONS'])
@jwt_required()
def punch_status():
    """Check punch status for the current day."""
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    today = datetime.now(get_timezone()).date()

    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'DB connection failed'}), 500

    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)
        cursor.execute("""
            SELECT id, punch_in, punch_out, work_duration
            FROM attendance
            WHERE employee_id = %s AND punch_date = %s
        """, (emp_id, today))

        record = cursor.fetchone()

        if not record:
            return jsonify({
                'status': 'no_punch_in',
                'message': 'No punch-in record found today'
            }), 200

        if record['punch_out'] is None:
            return jsonify({
                'status': 'punched_in',
                'message': 'Currently punched in',
                'punch_in_time': record['punch_in'].isoformat()
            }), 200

        return jsonify({
            'status': 'punched_out',
            'message': 'Already punched out today',
            'punch_out_time': record['punch_out'].isoformat() if record['punch_out'] else None,
            'work_duration': record['work_duration'] or '0hrs 0min 0sec'
        }), 200
    except pymysql.Error as e:
        logger.error(f"DB error during punch-status for emp_id={emp_id}: {e}")
        return jsonify({'message': 'DB error occurred'}), 500
    finally:
        if conn:
            conn.close()

@attendance_bp.route('/work_mode/<emp_id>', methods=['GET', 'OPTIONS'])
@jwt_required()
def get_work_mode(emp_id):
    """Fetch the work mode for a specific employee."""
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    requester_id = get_jwt_identity()
    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'DB connection failed'}), 500

    try:
        # Check requester's role
        user_role = get_user_role(requester_id, conn)
        if user_role not in ['Admin', 'HR'] and requester_id != emp_id:
            logger.warning(f"Unauthorized work mode access: requester_id={requester_id}, emp_id={emp_id}, role={user_role}")
            return jsonify({'message': 'Unauthorized to access this employee\'s work mode'}), 403

        cursor = conn.cursor()
        # Fetch work_from from Employee table
        cursor.execute("SELECT work_from FROM Employee WHERE emp_id = %s", (emp_id,))
        employee = cursor.fetchone()
        if not employee:
            logger.warning(f"Employee not found: emp_id={emp_id}")
            return jsonify({'message': 'Employee not found'}), 404

        work_mode = employee['work_from']
        if work_mode == 'home':
            logger.debug(f"Permanent home mode for emp_id={emp_id}")
            return jsonify({'work_mode': 'home'}), 200

        # Check for active WFH requests to determine hybrid mode
        today = datetime.now(get_timezone()).date()
        cursor.execute(
            """
            SELECT request_id FROM wfh_request
            WHERE employee_id = %s
            AND status = 'approved'
            AND start_date <= %s
            AND (end_date IS NULL OR end_date >= %s)
            """,
            (emp_id, today, today)
        )
        wfh_request = cursor.fetchone()
        if wfh_request:
            logger.debug(f"Active WFH request found for emp_id={emp_id}, setting work_mode to hybrid")
            work_mode = 'hybrid'

        logger.info(f"Work mode retrieved for emp_id={emp_id}: work_mode={work_mode}")
        return jsonify({'work_mode': work_mode}), 200

    except pymysql.Error as e:
        logger.error(f"DB error in get_work_mode for emp_id={emp_id}: {e}")
        return jsonify({'message': 'DB error occurred'}), 500
    finally:
        conn.close()

@attendance_bp.route('/set_default_office', methods=['POST'])
@jwt_required()
def set_default_office():
    """Set default office location for WFO employees."""
    user_id = get_jwt_identity()  # Get emp_id from JWT
    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'DB connection failed'}), 500
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT emp_id FROM user WHERE emp_id = %s', (user_id,))
        user = cursor.fetchone()
        if not user:
            logger.warning(f"User not found: emp_id={user_id}")
            return jsonify({'message': 'User not found'}), 404

        user_role = get_user_role(user_id, conn)
        if user_role not in ['Admin', 'HR']:
            logger.warning(f"Unauthorized default office set by emp_id={user_id}, role={user_role}")
            return jsonify({'message': 'Only Admin/HR can set default office location'}), 403

        data = request.get_json()
        latitude = data.get('latitude')
        longitude = data.get('longitude')
        radius = data.get('radius', 1000)

        if not latitude or not longitude:
            logger.warning("Missing latitude/longitude")
            return jsonify({'message': 'latitude, longitude required'}), 400

        try:
            latitude = float(latitude)
            longitude = float(longitude)
            radius = float(radius)
            if not (-90 <= latitude <= 90) or not (-180 <= longitude <= 180):
                logger.warning(f"Invalid coords: lat={latitude}, lon={longitude}")
                return jsonify({'message': 'Invalid latitude/longitude'}), 400
            if radius <= 0:
                logger.warning(f"Invalid radius: {radius}")
                return jsonify({'message': 'radius must be positive'}), 400
        except (TypeError, ValueError):
            logger.warning("Invalid coord format")
            return jsonify({'message': 'Invalid latitude, longitude, or radius format'}), 400

        cursor.execute("DELETE FROM location WHERE emp_id = 'OFFICE_DEFAULT'")
        cursor.execute(
            """
            INSERT INTO location (emp_id, latitude, longitude, radius, created_by, created_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            ('OFFICE_DEFAULT', latitude, longitude, radius, user_id, datetime.now(get_timezone()))
        )
        conn.commit()
        logger.info(f"Default office location set: lat={latitude}, lon={longitude}, radius={radius}")
        return jsonify({
            'message': 'Default office location set successfully!',
            'emp_id': 'OFFICE_DEFAULT',
            'latitude': latitude,
            'longitude': longitude,
            'radius': radius
        }), 200
    except pymysql.Error as e:
        logger.error(f"DB error in set_default_office: {e}")
        return jsonify({'message': 'DB error occurred'}), 500
    finally:
        conn.close()

@attendance_bp.route('/set_location', methods=['POST'])
@jwt_required()
def set_location():
    """Set specific employee location."""
    user_id = get_jwt_identity()
    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'DB connection failed'}), 500
    try:
        user_role = get_user_role(user_id, conn)
        if not user_role:
            logger.warning(f"User not found: emp_id={user_id}")
            return jsonify({'message': 'User not found'}), 404

        if user_role not in ['Admin', 'HR']:
            logger.warning(f"Unauthorized location set by emp_id={user_id}, role={user_role}")
            return jsonify({'message': 'Only Admin/HR can set locations'}), 403

        data = request.get_json()
        target_emp_id = data.get('emp_id')
        latitude = data.get('latitude')
        longitude = data.get('longitude')
        radius = data.get('radius', 1000)

        if not target_emp_id or not latitude or not longitude:
            logger.warning("Missing required fields")
            return jsonify({'message': 'emp_id, latitude, longitude required'}), 400

        try:
            latitude = float(latitude)
            longitude = float(longitude)
            radius = float(radius)
            if not (-90 <= latitude <= 90) or not (-180 <= longitude <= 180):
                logger.warning(f"Invalid coords: lat={latitude}, lon={longitude}")
                return jsonify({'message': 'Invalid latitude/longitude'}), 400
            if radius <= 0:
                logger.warning(f"Invalid radius: {radius}")
                return jsonify({'message': 'radius must be positive'}), 400
        except (TypeError, ValueError):
            logger.warning("Invalid coord format")
            return jsonify({'message': 'Invalid latitude, longitude, or radius format'}), 400

        cursor = conn.cursor()
        cursor.execute('SELECT emp_id FROM Employee WHERE emp_id = %s', (target_emp_id,))
        if not cursor.fetchone():
            logger.warning(f"Employee not found: emp_id={target_emp_id}")
            return jsonify({'message': 'Employee not found'}), 404

        cursor.execute(
            """
            DELETE FROM location
            WHERE emp_id = %s
            """,
            (target_emp_id,)
        )
        cursor.execute(
            """
            INSERT INTO location (emp_id, latitude, longitude, radius, created_by, created_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (target_emp_id, latitude, longitude, radius, user_id, datetime.now(get_timezone()))
        )
        conn.commit()
        logger.info(f"Location set for emp_id={target_emp_id}: lat={latitude}, lon={longitude}, radius={radius}")
        return jsonify({
            'message': 'Location set successfully!',
            'emp_id': target_emp_id,
            'latitude': latitude,
            'longitude': longitude,
            'radius': radius
        }), 200
    except pymysql.Error as e:
        logger.error(f"DB error in set_location: {e}")
        return jsonify({'message': 'DB error occurred'}), 500
    finally:
        conn.close()

@attendance_bp.route('/wfh_request', methods=['POST'])
@jwt_required()
def submit_wfh_request():
    """Submit a work-from-home request."""
    emp_id = get_jwt_identity()
    data = request.get_json()
    if not data or 'start_date' not in data or 'reason' not in data:
        logger.warning(f"Missing start_date/reason for emp_id={emp_id}")
        return jsonify({'message': 'start_date and reason required'}), 400

    start_date = data.get('start_date')
    end_date = data.get('end_date')
    reason = data.get('reason')

    try:
        start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
        end_date = datetime.strptime(end_date, '%Y-%m-%d').date() if end_date else None
        if end_date and end_date < start_date:
            logger.warning(f"Invalid date range for emp_id={emp_id}: end_date={end_date} < start_date={start_date}")
            return jsonify({'message': 'end_date cannot be before start_date'}), 400
    except (ValueError, TypeError):
        logger.warning(f"Invalid date format for emp_id={emp_id}")
        return jsonify({'message': 'Invalid date format (YYYY-MM-DD)'}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'DB connection failed'}), 500
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT e.emp_id, e.first_name, e.last_name, e.work_from, e.reporting_manager, ur.user_role, u.email
            FROM Employee e
            JOIN user u ON e.emp_id = u.emp_id
            JOIN user_role ur ON u.role_id = ur.role_id
            WHERE e.emp_id = %s
        """, (emp_id,))
        employee = cursor.fetchone()
        if not employee:
            logger.warning(f"Employee not found: emp_id={emp_id}")
            return jsonify({'message': 'Employee not found'}), 404

        employee_name = f"{employee['first_name']} {employee['last_name']}"

        if employee['work_from'] == 'home':
            logger.warning(f"Permanent WFH employee attempted WFH request: emp_id={emp_id}")
            return jsonify({'message': 'Already in permanent home mode'}), 400

        if employee['user_role'] == 'Manager':
            logger.warning(f"Manager WFH request blocked: emp_id={emp_id}")
            return jsonify({'message': 'Managers cannot submit WFH requests'}), 403

        manager_id = employee['reporting_manager']
        if not manager_id:
            logger.warning(f"No manager for emp_id={emp_id}")
            return jsonify({'message': 'No reporting manager assigned'}), 400

        cursor.execute("""
            SELECT email
            FROM user
            WHERE emp_id = %s
        """, (manager_id,))
        manager = cursor.fetchone()
        if not manager or not manager['email']:
            logger.warning(f"Manager email missing: manager_id={manager_id}")
            return jsonify({'message': 'Manager not found or no email'}), 404

        cursor.execute("""
            INSERT INTO wfh_request (employee_id, request_date, start_date, end_date, reason, status)
            VALUES (%s, %s, %s, %s, %s, 'pending')
        """, (emp_id, datetime.now(get_timezone()).date(), start_date, end_date, reason))
        conn.commit()

        request_id = cursor.lastrowid

        # Send email to manager
        try:
            msg = Message(
                subject=f"WFH Request from {employee_name}",
                sender=current_app.config['MAIL_USERNAME'],
                recipients=[manager['email']]
            )
            msg.body = (
                f"New WFH Request\n\n"
                f"Employee: {employee_name} ({emp_id})\n"
                f"Request ID: {request_id}\n"
                f"Start Date: {start_date}\n"
                f"End Date: {end_date if end_date else 'N/A'}\n"
                f"Reason: {reason}\n\n"
            )
            mail = Mail(current_app)
            mail.send(msg)
            logger.info(f"WFH request email sent to manager {manager_id} for emp_id={emp_id}, request_id={request_id}")
        except Exception as e:
            logger.error(f"Failed to send WFH email to manager_id={manager_id}: {e}")
            pass

        # Send confirmation email to employee
        try:
            msg = Message(
                subject=f"WFH Request Submitted (Request ID: {request_id})",
                sender=current_app.config['MAIL_USERNAME'],
                recipients=[employee['email']]
            )
            msg.body = (
                f"Hello {employee_name},\n\n"
                f"Your WFH Request has been submitted successfully.\n\n"
                f"Request ID: {request_id}\n"
                f"Start Date: {start_date}\n"
                f"End Date: {end_date if end_date else 'N/A'}\n"
                f"Reason: {reason}\n"
                f"Status: Pending\n\n"
                f"You will be notified once your request is approved or rejected."
            )
            mail = Mail(current_app)
            mail.send(msg)
            logger.info(f"WFH request confirmation email sent to emp_id={emp_id}, request_id={request_id}")
        except Exception as e:
            logger.error(f"Failed to send WFH confirmation email to emp_id={emp_id}: {e}")
            pass

        logger.info(f"WFH request submitted: emp_id={emp_id}, request_id={request_id}")
        return jsonify({
            'message': 'WFH request submitted!',
            'request_id': request_id,
            'employee_name': employee_name
        }), 200
    except pymysql.Error as e:
        logger.error(f"DB error in submit_wfh_request: emp_id={emp_id}, error={e}")
        return jsonify({'message': 'DB error occurred'}), 500
    finally:
        conn.close()


@attendance_bp.route('/wfh_requests', methods=['GET'])

@jwt_required()

def get_wfh_requests():

    """Fetch pending WFH requests for the manager with employee name."""

    manager_id = get_jwt_identity()

    conn = get_db_connection()

    if not conn:

        return jsonify({'message': 'DB connection failed'}), 500

    try:

        user_role = get_user_role(manager_id, conn)

        if user_role not in ['Admin', 'HR', 'Manager']:

            logger.warning(f"Unauthorized access to wfh_requests: emp_id={manager_id}, role={user_role}")

            return jsonify({'message': 'Only Admin/HR/Managers can view WFH requests'}), 403
 
        cursor = conn.cursor(pymysql.cursors.DictCursor)  # dict cursor for JSON response
 
        if user_role in ['Admin', 'HR']:

            cursor.execute("""

                SELECT w.request_id, w.employee_id, 

                       CONCAT(e.first_name, ' ', e.last_name) AS employee_name,

                       w.start_date, w.end_date, w.reason, w.status

                FROM wfh_request w

                JOIN Employee e ON w.employee_id = e.emp_id

                WHERE w.status = 'pending'

            """)

        else:

            cursor.execute("""

                SELECT w.request_id, w.employee_id, 

                       CONCAT(e.first_name, ' ', e.last_name) AS employee_name,

                       w.start_date, w.end_date, w.reason, w.status

                FROM wfh_request w

                JOIN Employee e ON w.employee_id = e.emp_id

                WHERE w.employee_id IN (

                    SELECT emp_id FROM Employee WHERE reporting_manager = %s

                ) AND w.status = 'pending'

            """, (manager_id,))

        requests = cursor.fetchall()

        return jsonify(requests), 200
 
    except pymysql.Error as e:

        logger.error(f"DB error in get_wfh_requests: {e}")

        return jsonify({'message': 'DB error occurred'}), 500

    finally:

        conn.close()

 

@attendance_bp.route('/wfh_request/<int:request_id>/action', methods=['POST'])
@jwt_required()
def manage_wfh_request(request_id):
    """Approve or reject a WFH request."""
    manager_id = get_jwt_identity()
    data = request.get_json()
    if not data or 'action' not in data:
        logger.warning(f"Missing action for request_id={request_id}")
        return jsonify({'message': 'Action required!'}), 400

    action = data.get('action')
    is_permanent = data.get('is_permanent', False)
    reject_reason = data.get('reject_reason')  # NEW FIELD

    if action not in ['approve', 'reject']:
        logger.warning(f"Invalid action for request_id={request_id}: {action}")
        return jsonify({'message': 'Use approve or reject'}), 400

    if action == 'reject' and not reject_reason:
        return jsonify({'message': 'Reject reason is required when rejecting'}), 400

    db_status = 'approved' if action == 'approve' else 'rejected'

    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'DB connection failed'}), 500
    try:
        user_role = get_user_role(manager_id, conn)
        if user_role not in ['Admin', 'HR', 'Manager']:
            logger.warning(f"Unauthorized action by emp_id={manager_id}")
            return jsonify({'message': 'Only Admin/HR/Managers can approve/reject'}), 403

        cursor = conn.cursor()
        cursor.execute("""
            SELECT employee_id, start_date, end_date, reason
            FROM wfh_request
            WHERE request_id = %s AND status = 'pending'
        """, (request_id,))
        wfh_request = cursor.fetchone()
        if not wfh_request:
            logger.warning(f"WFH request not found or processed: request_id={request_id}")
            return jsonify({'message': 'WFH request not found or already processed'}), 404

        emp_id = wfh_request['employee_id']

        # Update status + reject reason if applicable
        cursor.execute("""
            UPDATE wfh_request
            SET status = %s, manager_id = %s, approved_at = %s, reject_reason = %s
            WHERE request_id = %s
        """, (
            db_status,
            manager_id,
            datetime.now(get_timezone()),
            reject_reason if action == 'reject' else None,
            request_id
        ))

        if action == 'approve' and is_permanent:
            cursor.execute("""
                UPDATE Employee
                SET work_from = 'home'
                WHERE emp_id = %s
            """, (emp_id,))

        # Fetch employee email
        cursor.execute("SELECT email FROM user WHERE emp_id = %s", (emp_id,))
        employee_data = cursor.fetchone()
        conn.commit()

        # Send email notification
        if employee_data and employee_data['email']:
            try:
                msg = Message(
                    subject=f"WFH Request {request_id} {db_status.capitalize()}",
                    sender=current_app.config['MAIL_USERNAME'],
                    recipients=[employee_data['email']]
                )
                msg.body = (
                    f"Your WFH Request has been {db_status.upper()}\n\n"
                    f"Request ID: {request_id}\n"
                    f"Start Date: {wfh_request['start_date']}\n"
                    f"End Date: {wfh_request['end_date'] if wfh_request['end_date'] else 'N/A'}\n"
                    f"Reason: {wfh_request['reason']}\n"
                    f"Status: {db_status.capitalize()}\n"
                    f"{'Reject Reason: ' + reject_reason if action == 'reject' else ''}\n"
                    f"{'Note: Your work location has been set to permanent WFH.' if action == 'approve' and is_permanent else ''}"
                )
                mail = Mail(current_app)
                mail.send(msg)
            except Exception as e:
                logger.error(f"Failed to send WFH status email to emp_id={emp_id}: {e}")
                pass

        logger.info(f"WFH request {request_id} {action}d by manager_id={manager_id}, reason={reject_reason}")

        # ✅ Return reject_reason also in API response
        response_data = {
            'message': f'WFH request {action}d successfully!',
            'status': db_status,
            'request_id': request_id,
            'emp_id': emp_id
        }
        if action == 'reject':
            response_data['reject_reason'] = reject_reason

        return jsonify(response_data), 200

    except pymysql.Error as e:
        logger.error(f"DB error in manage_wfh_request: request_id={request_id}, error={e}")
        return jsonify({'message': 'DB error occurred'}), 500
    finally:
        conn.close()

@attendance_bp.route('/manage_wfh', methods=['POST'])
@jwt_required()
def manage_wfh():
    """Manage WFH status for an employee."""
    manager_id = get_jwt_identity()
    data = request.get_json()
    emp_id = data.get('emp_id')
    work_from = data.get('work_from')
    latitude = data.get('latitude')
    longitude = data.get('longitude')
    radius = data.get('radius')

    if not emp_id or work_from is None:
        logger.warning(f"Missing emp_id/work_from for manager_id={manager_id}")
        return jsonify({'message': 'emp_id and work_from required'}), 400

    if work_from not in ['office', 'home']:
        logger.warning(f"Invalid work_from for emp_id={emp_id}: {work_from}")
        return jsonify({'message': 'work_from must be "office" or "home"'}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'DB connection failed'}), 500
    try:
        user_role = get_user_role(manager_id, conn)
        if user_role not in ['Admin', 'HR', 'Manager']:
            logger.warning(f"Unauthorized WFH manage by emp_id={manager_id}")
            return jsonify({'message': 'Only Admin/HR/Managers can manage WFH'}), 403

        cursor = conn.cursor()
        cursor.execute('SELECT emp_id FROM Employee WHERE emp_id = %s', (emp_id,))
        if not cursor.fetchone():
            logger.warning(f"Employee not found: emp_id={emp_id}")
            return jsonify({'message': 'Employee not found'}), 404

        if work_from == 'home':
            location_data = get_employee_location(emp_id)
            if not location_data:
                if not latitude or not longitude or not radius:
                    logger.warning(f"Missing location data for emp_id={emp_id}")
                    return jsonify({
                        'message': 'latitude, longitude, radius required for permanent WFH'
                    }), 400

                try:
                    latitude = float(latitude)
                    longitude = float(longitude)
                    radius = float(radius)
                    if not (-90 <= latitude <= 90) or not (-180 <= longitude <= 180):
                        logger.warning(f"Invalid coords for emp_id={emp_id}: lat={latitude}, lon={longitude}")
                        return jsonify({'message': 'Invalid latitude/longitude'}), 400
                    if radius <= 0:
                        logger.warning(f"Invalid radius for emp_id={emp_id}: {radius}")
                        return jsonify({'message': 'radius must be positive'}), 400
                except (TypeError, ValueError):
                    logger.warning(f"Invalid coord format for emp_id={emp_id}")
                    return jsonify({'message': 'Invalid latitude, longitude, or radius format'}), 400

                cursor.execute(
                    """
                    DELETE FROM location
                    WHERE emp_id = %s
                    """,
                    (emp_id,)
                )
                cursor.execute(
                    """
                    INSERT INTO location (emp_id, latitude, longitude, radius, created_by, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (emp_id, latitude, longitude, radius, manager_id, datetime.now(get_timezone()))
                )
                logger.info(f"Permanent WFH location saved for emp_id={emp_id}: lat={latitude}, lon={longitude}")

        cursor.execute(
            'UPDATE Employee SET work_from = %s WHERE emp_id = %s',
            (work_from, emp_id)
        )
        conn.commit()
        status = 'enabled' if work_from == 'home' else 'disabled'
        logger.info(f"WFH {status} for emp_id={emp_id} by manager_id={manager_id}")
        return jsonify({
            'message': f'WFH permission {status} for {emp_id}',
            'emp_id': emp_id,
            'work_from': work_from
        }), 200
    except pymysql.Error as e:
        logger.error(f"DB error in manage_wfh: emp_id={emp_id}, error={e}")
        return jsonify({'message': 'DB error occurred'}), 500
    finally:
        conn.close()



@attendance_bp.route('/request_adjustment', methods=['POST'])
@jwt_required()
def request_adjustment():
    """Submit a request for attendance adjustment (regularization or duration adjustment)."""
    emp_id = get_jwt_identity()
    data = request.get_json()

    if not data or 'date' not in data:
        return jsonify({'message': 'Date required (YYYY-MM-DD)'}), 400

    request_date = data.get('date')
    reason = data.get('reason')
    request_type = data.get('type', 'regularization')  # 'regularization' or 'duration_adjustment'
    work_hours = data.get('work_hours', '9hrs 0min 0sec')

    if request_type not in ['regularization', 'duration_adjustment']:
        return jsonify({'message': 'Type must be "regularization" or "duration_adjustment"'}), 400

    if not reason:
        return jsonify({'message': 'Reason required'}), 400

    try:
        target_date = datetime.strptime(request_date, '%Y-%m-%d').date()
        if target_date > datetime.now(get_timezone()).date():
            return jsonify({'message': 'Cannot request adjustment for future dates'}), 400
    except (ValueError, TypeError):
        return jsonify({'message': 'Invalid date format (YYYY-MM-DD)'}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'DB connection failed'}), 500

    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)

        # Fetch attendance record for the specified date
        cursor.execute("""
            SELECT id, total_daily_duration, regularization_status, duration_adjustment_status
            FROM attendance
            WHERE employee_id = %s AND punch_date = %s
        """, (emp_id, target_date))
        attendance_record = cursor.fetchone()

        # Common validation logic
        if attendance_record and attendance_record['total_daily_duration']:
            total_seconds = parse_duration(attendance_record['total_daily_duration'].split(' / ')[0])
            if total_seconds >= 9 * 3600:
                return jsonify({'message': 'Total daily duration is already 9 hours or more'}), 400

        # Type-specific validation
        if request_type == 'regularization':
            if attendance_record and attendance_record['regularization_status'] == 'pending':
                return jsonify({'message': 'A pending regularization request already exists for this date'}), 409
        else:  # duration_adjustment
            if attendance_record and attendance_record['duration_adjustment_status'] == 'pending':
                return jsonify({'message': 'A pending duration adjustment request already exists for this date'}), 409

        # Create new record if none exists
        if not attendance_record:
            cursor.execute("""
                INSERT INTO attendance (employee_id, punch_date, total_daily_duration)
                VALUES (%s, %s, %s)
            """, (emp_id, target_date, None))
            attendance_id = cursor.lastrowid
        else:
            attendance_id = attendance_record['id']

        # Fetch employee and manager details
        cursor.execute("""
            SELECT e.emp_id, e.first_name, e.last_name, e.reporting_manager, e.user_role, u.email
            FROM Employee e
            JOIN user u ON e.emp_id = u.emp_id
            WHERE e.emp_id = %s
        """, (emp_id,))
        employee = cursor.fetchone()
        if not employee:
            return jsonify({'message': 'Employee not found'}), 404

        if employee['user_role'] == 'Manager':
            return jsonify({'message': 'Managers cannot submit adjustment requests'}), 403

        manager_id = employee['reporting_manager']
        if not manager_id:
            return jsonify({'message': 'No reporting manager assigned'}), 400

        cursor.execute("SELECT email FROM user WHERE emp_id = %s", (manager_id,))
        manager = cursor.fetchone()
        if not manager or not manager['email']:
            return jsonify({'message': 'Manager not found or no email'}), 404

        # Type-specific database updates
        if request_type == 'regularization':
            cursor.execute("""
                INSERT INTO attendance (employee_id, punch_date, regularization_status, regularization_reason)
                VALUES (%s, %s, 'pending', %s)
                ON DUPLICATE KEY UPDATE 
                regularization_status = 'pending',
                regularization_reason = %s
            """, (emp_id, target_date, reason, reason))
            cursor.execute("SELECT id FROM attendance WHERE employee_id = %s AND punch_date = %s", (emp_id, target_date))
            attendance_id = cursor.fetchone()['id']
            email_subject = f"Regularization Request – Employee ID: {emp_id} (Date: {target_date.strftime('%d-%b-%Y')})"
            email_body_type = "regularization request"
        else:  # duration_adjustment
            cursor.execute("""
                UPDATE attendance
                SET duration_adjustment_reason = %s, duration_adjustment_status = 'pending'
                WHERE id = %s
            """, (reason, attendance_id))
            email_subject = f"Duration Adjustment Request – Employee ID: {emp_id} (Date: {target_date.strftime('%d-%b-%Y')})"
            email_body_type = "duration adjustment"

        conn.commit()

        company_name = "Cofomo Tech Pvt. Ltd."
        hr_email = "BhargavRam@cofomotech.com"

        # Send email to manager
        try:
            msg = Message(
                subject=email_subject,
                sender=(f"{company_name} HR System", hr_email),
                recipients=[manager['email']]
            )
            msg.html = f"""
<p>Dear <b>{manager_id}</b>,</p>

<p>Please review the following <b>{email_body_type}</b> submitted by employee <b>{employee['first_name']} {employee['last_name']} ({emp_id})</b>:</p>

<p><b>Request Details:</b></p>
<ul>
    <li><b>Employee ID:</b> {emp_id}</li>
    <li><b>Attendance ID:</b> {attendance_id}</li>
    <li><b>Date:</b> {target_date.strftime('%d-%b-%Y')}</li>
    <li><b>Requested Adjustment:</b> Adjust total daily duration to 9 hours</li>
    <li><b>Reason:</b> {reason}</li>
</ul>

<p>Kindly log in to the HR Management Portal to approve or reject this request.</p>

<p>Best regards,<br>HR Department<br>{company_name}</p>
            """
            mail = Mail(current_app)
            mail.send(msg)
        except Exception as e:
            logger.error(f"Failed to send {request_type} email to manager_id={manager_id}: {e}")
            pass

        # Send confirmation email to employee
        try:
            msg = Message(
                subject=f"{request_type.replace('_', ' ').title()} Request Submitted (ID: {attendance_id})",
                sender=(f"{company_name} HR System", hr_email),
                recipients=[employee['email']]
            )
            msg.html = f"""
<p>Dear <b>{employee['first_name']} {employee['last_name']} ({emp_id})</b>,</p>

<p>Your <b>{request_type.replace('_', ' ').title()}</b> request has been submitted successfully.</p>

<p><b>Request Details:</b></p>
<ul>
    <li><b>Employee ID:</b> {emp_id}</li>
    <li><b>Attendance ID:</b> {attendance_id}</li>
    <li><b>Date:</b> {target_date.strftime('%d-%b-%Y')}</li>
    <li><b>Requested Adjustment:</b> {work_hours}</li>
    <li><b>Reason:</b> {reason}</li>
</ul>

<p>Status: <b>Pending Approval</b></p>

<p>Best regards,<br>HR Department<br>{company_name}</p>
            """
            mail = Mail(current_app)
            mail.send(msg)
        except Exception as e:
            logger.error(f"Failed to send {request_type} confirmation email to emp_id={emp_id}: {e}")
            pass

        return jsonify({
            'message': f'{request_type.replace("_", " ").title()} request submitted successfully!',
            'attendance_id': attendance_id,
            'type': request_type,
            'status': 'pending'
        }), 200

    finally:
        if conn:
            conn.close()
 
@attendance_bp.route('/adjustment_request/<int:attendance_id>/action', methods=['POST'])
@jwt_required()
def manage_adjustment_request(attendance_id):
    """Approve or reject an adjustment request (regularization or duration adjustment)."""
    manager_id = get_jwt_identity()
    data = request.get_json()
    
    if not data or 'action' not in data:
        return jsonify({'message': 'Action (approve/reject) required!'}), 400

    action = data.get('action')
    if action not in ['approve', 'reject']:
        return jsonify({'message': 'Action must be "approve" or "reject"'}), 400

    reject_reason = data.get('reject_reason') if action == 'reject' else None
    db_status = 'approved' if action == 'approve' else 'rejected'
    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'DB connection failed'}), 500

    try:
        user_role = get_user_role(manager_id, conn)
        if user_role not in ['Admin', 'HR', 'Manager']:
            return jsonify({'message': 'Only Admin/HR/Managers can approve/reject adjustment requests'}), 403

        cursor = conn.cursor(pymysql.cursors.DictCursor)
        cursor.execute("""
            SELECT id, employee_id, punch_date, regularization_reason, duration_adjustment_reason,
                   regularization_status, duration_adjustment_status
            FROM attendance
            WHERE id = %s 
            AND (regularization_status = 'pending' OR duration_adjustment_status = 'pending')
        """, (attendance_id,))
        attendance_record = cursor.fetchone()

        if not attendance_record:
            return jsonify({'message': 'Adjustment request not found or already processed'}), 404

        emp_id = attendance_record['employee_id']
        target_date = attendance_record['punch_date']

        # Determine request type and reason
        if attendance_record['regularization_status'] == 'pending':
            request_type = 'regularization'
            reason = attendance_record['regularization_reason']
            status_field = 'regularization_status'
            reject_field = 'regularization_reject_reason'
            manager_field = 'regularization_manager_id'
            processed_field = 'regularization_processed_at'
        else:
            request_type = 'duration_adjustment'
            reason = attendance_record['duration_adjustment_reason']
            status_field = 'duration_adjustment_status'
            reject_field = 'duration_adjustment_reject_reason'
            manager_field = 'duration_adjustment_manager_id'
            processed_field = 'duration_adjustment_processed_at'

        update_query = f"""
            UPDATE attendance
            SET {status_field} = %s,
                {manager_field} = %s,
                {processed_field} = %s
        """
        update_params = [db_status, manager_id, datetime.now(get_timezone())]

        if action == 'reject' and reject_reason:
            update_query += f", {reject_field} = %s"
            update_params.append(reject_reason)

        if action == 'approve':
            update_query += ", total_daily_duration = '9hrs 0min 0sec / 9hrs'"

        update_query += " WHERE id = %s"
        update_params.append(attendance_id)
        cursor.execute(update_query, update_params)
        conn.commit()

        # Fetch employee details
        cursor.execute("""
            SELECT u.email, e.first_name, e.last_name
            FROM user u
            JOIN Employee e ON u.emp_id = e.emp_id
            WHERE u.emp_id = %s
        """, (emp_id,))
        employee = cursor.fetchone()

        company_name = "Cofomo Tech Pvt. Ltd."
        hr_email = "BhargavRam@cofomotech.com"

        # Send confirmation email to employee
        if employee and employee['email']:
            try:
                msg = Message(
                    subject=f"{request_type.replace('_', ' ').title()} Request {action.upper()} – Employee ID: {emp_id} (Date: {target_date.strftime('%d-%b-%Y')})",
                    sender=(f"{company_name} HR System", hr_email),
                    recipients=[employee['email']]
                )
                msg.html = f"""
<p>Dear <b>{employee['first_name']} {employee['last_name']} ({emp_id})</b>,</p>

<p>Your <b>{request_type.replace('_', ' ').title()}</b> request has been <b>{action.upper()}</b> by your manager.</p>

<p><b>Request Details:</b></p>
<ul>
    <li><b>Employee ID:</b> {emp_id}</li>
    <li><b>Attendance ID:</b> {attendance_id}</li>
    <li><b>Date:</b> {target_date.strftime('%d-%b-%Y')}</li>
    <li><b>Requested Adjustment:</b> {'Adjust total daily duration to 9 hours' if action=='approve' else 'Rejected'}</li>
    <li><b>Reason:</b> {reject_reason if action=='reject' else reason}</li>
</ul>

<p>Processed By: <b>{manager_id}</b><br>
Processed At: <b>{datetime.now(get_timezone()).strftime('%Y-%m-%d %H:%M:%S')}</b></p>

<p>Best regards,<br>HR Department<br>{company_name}</p>
                """
                mail = Mail(current_app)
                mail.send(msg)
            except Exception as e:
                logger.error(f"Failed to send {request_type} {action} confirmation email to emp_id={emp_id}: {e}")
                pass

        return jsonify({
            'message': f'{request_type.replace("_", " ").title()} request {action}d successfully!',
            'status': db_status,
            'attendance_id': attendance_id,
            'emp_id': emp_id,
            'type': request_type
        }), 200

    finally:
        if conn:
            conn.close()
 
 

@attendance_bp.route('/employee_first_punchin', methods=['GET', 'OPTIONS'])
@jwt_required()
def get_employee_first_punchin():
    """Fetch first_punchin details for all employees for today only."""
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    requester_id = get_jwt_identity()
    today = datetime.now(get_timezone()).date()  # Get current date in configured timezone

    conn = get_db_connection()
    if not conn:
        logger.error(f"DB connection failed for requester_id={requester_id}")
        return jsonify({'message': 'DB connection failed'}), 500

    try:
        # Check requester's role
        user_role = get_user_role(requester_id, conn)
        if user_role not in ['Admin', 'HR','Employee','Manager']:
            logger.warning(f"Unauthorized access to employee_first_punchin: requester_id={requester_id}, role={user_role}")
            return jsonify({'message': 'Only Admin/HR can view employee punch-in details'}), 403

        cursor = conn.cursor(pymysql.cursors.DictCursor)

        # Query for today's first_punchin details only
        query = """
            SELECT
                a.employee_id,
                a.punch_date,
                a.first_punchin,
                a.is_wfh,
                e.work_from,
                e.first_name,
                e.last_name
            FROM attendance a
            JOIN Employee e ON a.employee_id = e.emp_id
            WHERE a.first_punchin IS NOT NULL
            AND a.punch_date = %s
            ORDER BY a.employee_id
        """
        params = [today]

        cursor.execute(query, params)
        records = cursor.fetchall()

        # Format the response
        result = []
        for record in records:
            result.append({
                'employee_id': record['employee_id'],
                'punch_date': record['punch_date'].isoformat() if record['punch_date'] else None,
                'first_punchin': record['first_punchin'].isoformat() if record['first_punchin'] else None,
                'is_wfh': record['is_wfh'],
                'work_from': record['work_from'],
                'first_name': record['first_name'],
                'last_name': record['last_name']
            })

        logger.info(f"Retrieved first_punchin details for {len(records)} employees for today ({today}) by requester_id={requester_id}")
        return jsonify({
            'message': f"First punch-in details for {today} retrieved successfully",
            'data': result
        }), 200

    except pymysql.Error as e:
        logger.error(f"DB error in get_employee_first_punchin for requester_id={requester_id}: {e}")
        return jsonify({'message': 'DB error occurred'}), 500
    finally:
        conn.close()




@attendance_bp.route('/employee-status/<string:date>', methods=['GET', 'OPTIONS'])
@jwt_required()
def get_employee_status(date):
    if request.method == 'OPTIONS':
        return jsonify({}), 200
 
    try:
        target_date = datetime.strptime(date, '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'error': 'Invalid date format. Use YYYY-MM-DD'}), 400
 
    conn = get_db_connection()
    cursor = conn.cursor(pymysql.cursors.DictCursor)
 
    query = """
        SELECT
            e.emp_id,
            CONCAT(e.first_name, ' ', e.last_name) AS name,
            COALESCE(
                (
                    SELECT l.status
                    FROM individual_leave_history l
                    WHERE l.emp_id = e.emp_id
                    AND %s BETWEEN LEAST(l.start_date, l.end_date) AND GREATEST(l.start_date, l.end_date)
                    ORDER BY l.id DESC   -- latest leave request based on ID
                    LIMIT 1
                ),
                'not yet punch in'
            ) AS status
        FROM Employee e
        WHERE NOT EXISTS (
            SELECT 1 FROM attendance a
            WHERE a.employee_id = e.emp_id
            AND a.punch_date = %s
            AND a.punch_in IS NOT NULL
        )
    """
 
    cursor.execute(query, (date, date))
    results = cursor.fetchall()
 
    employees = [
        {
            "emp_id": row["emp_id"],
            "name": row["name"],
            "status": row["status"]
        }
        for row in results
    ]
 
    cursor.close()
    conn.close()
    return jsonify(employees)
 
@attendance_bp.route('/employee_attendance_all_dates', methods=['GET', 'OPTIONS'])
@jwt_required()
def get_employee_attendance_all_dates():
    """Fetch first_punchin, punchout, total_daily_duration, and employee details for all dates."""
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    requester_id = get_jwt_identity()

    conn = get_db_connection()
    if not conn:
        logger.error(f"DB connection failed for requester_id={requester_id}")
        return jsonify({'message': 'DB connection failed'}), 500

    try:
        # Check requester's role
        user_role = get_user_role(requester_id, conn)
        if user_role not in ['Admin', 'HR', 'Employee', 'Manager']:
            logger.warning(f"Unauthorized access to employee_attendance_all_dates: requester_id={requester_id}, role={user_role}")
            return jsonify({'message': 'Only Admin/HR can view employee attendance details'}), 403

        cursor = conn.cursor(pymysql.cursors.DictCursor)

        # Query for all dates' attendance details
        query = """
            SELECT
                a.employee_id,
                a.punch_date,
                a.first_punchin,
                a.punch_out,
                a.total_daily_duration,
                e.first_name,
                e.last_name
            FROM attendance a
            JOIN Employee e ON a.employee_id = e.emp_id
            WHERE a.first_punchin IS NOT NULL
            ORDER BY a.punch_date DESC, a.employee_id
        """
        cursor.execute(query)
        records = cursor.fetchall()

        # Format the response
        result = []
        for record in records:
            result.append({
                'employee_id': record['employee_id'],
                'punch_date': record['punch_date'].isoformat() if record['punch_date'] else None,
                'first_punchin': record['first_punchin'].isoformat() if record['first_punchin'] else None,
                'punch_out': record['punch_out'].isoformat() if record['punch_out'] else None,
                'total_daily_duration': str(record['total_daily_duration']) if record['total_daily_duration'] else None,
                'first_name': record['first_name'],
                'last_name': record['last_name']
            })

        logger.info(f"Retrieved attendance details for {len(records)} records for requester_id={requester_id}")
        return jsonify({
            'message': 'Attendance details for all dates retrieved successfully',
            'data': result
        }), 200

    except pymysql.Error as e:
        logger.error(f"DB error in get_employee_attendance_all_dates for requester_id={requester_id}: {e}")
        return jsonify({'message': 'DB error occurred'}), 500
    finally:
        conn.close()
@attendance_bp.route('/pending_adjustment_requests', methods=['GET', 'OPTIONS'])
@jwt_required()
def get_pending_adjustment_requests():
    """Fetch pending adjustment requests (regularization or duration adjustment) for the manager."""
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    manager_id = get_jwt_identity()
    conn = get_db_connection()
    if not conn:
        return jsonify({'message': 'DB connection failed'}), 500

    try:
        user_role = get_user_role(manager_id, conn)
        if user_role not in ['Admin', 'HR', 'Manager']:
            logger.warning(f"Unauthorized access to pending_adjustment_requests: emp_id={manager_id}, role={user_role}")
            return jsonify({'message': 'Only Admin/HR/Managers can view adjustment requests'}), 403

        cursor = conn.cursor(pymysql.cursors.DictCursor)

        if user_role in ['Admin', 'HR']:
            cursor.execute("""
                SELECT
                    a.id,
                    a.employee_id,
                    CONCAT(e.first_name, ' ', e.last_name) AS employee_name,
                    a.punch_date,
                    CASE 
                        WHEN a.regularization_status = 'pending' THEN 'Regularization'
                        WHEN a.duration_adjustment_status = 'pending' THEN 'Duration Adjustment'
                        ELSE 'Unknown'
                    END AS request_type,
                    COALESCE(a.regularization_reason, a.duration_adjustment_reason) AS reason,
                    a.total_daily_duration
                FROM attendance a
                JOIN Employee e ON a.employee_id = e.emp_id
                WHERE a.regularization_status = 'pending' OR a.duration_adjustment_status = 'pending'
                ORDER BY a.punch_date DESC
            """)
        else:
            cursor.execute("""
                SELECT
                    a.id,
                    a.employee_id,
                    CONCAT(e.first_name, ' ', e.last_name) AS employee_name,
                    a.punch_date,
                    CASE 
                        WHEN a.regularization_status = 'pending' THEN 'Regularization'
                        WHEN a.duration_adjustment_status = 'pending' THEN 'Duration Adjustment'
                        ELSE 'Unknown'
                    END AS request_type,
                    COALESCE(a.regularization_reason, a.duration_adjustment_reason) AS reason,
                    a.total_daily_duration
                FROM attendance a
                JOIN Employee e ON a.employee_id = e.emp_id
                WHERE (a.regularization_status = 'pending' OR a.duration_adjustment_status = 'pending')
                AND e.reporting_manager = %s
                ORDER BY a.punch_date DESC
            """, (manager_id,))

        requests = cursor.fetchall()
        return jsonify({
            'message': f'Found {len(requests)} pending adjustment requests',
            'data': requests
        }), 200

    except pymysql.Error as e:
        logger.error(f"DB error in get_pending_adjustment_requests: {e}")
        return jsonify({'message': 'Database error occurred'}), 500
    finally:
        if conn:
            conn.close()

@attendance_bp.route('/employee_total_duration', methods=['GET', 'OPTIONS'])

@jwt_required()

def get_employee_total_duration():

    """Fetch total_daily_duration for the authenticated employee for all dates."""

    if request.method == 'OPTIONS':

        return jsonify({}), 200

    emp_id = get_jwt_identity()

    conn = get_db_connection()

    if not conn:

        logger.error(f"DB connection failed for emp_id={emp_id}")

        return jsonify({'message': 'DB connection failed'}), 500

    try:

        # Check requester's role

        user_role = get_user_role(emp_id, conn)

        if user_role not in ['Admin', 'HR', 'Employee', 'Manager']:

            logger.warning(f"Unauthorized access to employee_total_duration: emp_id={emp_id}, role={user_role}")

            return jsonify({'message': 'Unauthorized to view total duration'}), 403

        cursor = conn.cursor(pymysql.cursors.DictCursor)

        # Query for total_daily_duration for the authenticated employee across all dates

        query = """

            SELECT

                a.employee_id,

                a.punch_date,

                a.total_daily_duration,

                e.first_name,

                e.last_name

            FROM attendance a

            JOIN Employee e ON a.employee_id = e.emp_id

            WHERE a.employee_id = %s AND a.total_daily_duration IS NOT NULL

            ORDER BY a.punch_date DESC

        """

        cursor.execute(query, (emp_id,))

        records = cursor.fetchall()

        # Format the response

        result = []

        for record in records:

            result.append({

                'employee_id': record['employee_id'],

                'punch_date': record['punch_date'].isoformat() if record['punch_date'] else None,

                'total_daily_duration': str(record['total_daily_duration']) if record['total_daily_duration'] else None,

                'first_name': record['first_name'],

                'last_name': record['last_name']

            })

        logger.info(f"Retrieved total_daily_duration for {len(records)} records for emp_id={emp_id}")

        return jsonify({

            'message': f'Total daily duration for employee {emp_id} retrieved successfully',

            'data': result

        }), 200

    except pymysql.Error as e:

        logger.error(f"DB error in get_employee_total_duration for emp_id={emp_id}: {e}")

        return jsonify({'message': 'DB error occurred'}), 500

    finally:

        conn.close()