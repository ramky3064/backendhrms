from flask import Blueprint, request, jsonify
from flask_cors import CORS
import pymysql
import logging
from logging.handlers import RotatingFileHandler
from datetime import datetime
import pytz
from pathlib import Path
from tenacity import retry, stop_after_attempt, wait_fixed

# Logging setup
log_dir = Path('biometric_logs')
log_dir.mkdir(exist_ok=True)
log_file = log_dir / 'hrms_biometric.log'
handler = RotatingFileHandler(log_file, maxBytes=5*1024*1024, backupCount=5)
handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s: %(message)s [in %(pathname)s:%(lineno)d]'))
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)
logger.addHandler(handler)
console_handler = logging.StreamHandler()
console_handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s: %(message)s'))
logger.addHandler(console_handler)

biometric_bp = Blueprint('biometric', __name__)

# Enable CORS
CORS(biometric_bp, resources={
    r"/biometric/*": {
        "origins": ["http://192.168.0.201"],
        "methods": ["POST", "OPTIONS"],
        "allow_headers": ["Content-Type"],
        "supports_credentials": False
    }
})

app_instance = None

def set_app_instance(app):
    global app_instance
    app_instance = app
    logger.debug("App instance set for biometric module")

def get_timezone():
    return pytz.timezone('Asia/Kolkata')

@retry(stop=stop_after_attempt(5), wait=wait_fixed(3))
def get_db_connection():
    try:
        return pymysql.connect(
            host=app_instance.config.get('MYSQL_HOST'),
            user=app_instance.config.get('MYSQL_USER'),
            password=app_instance.config.get('MYSQL_PASSWORD'),
            db=app_instance.config.get('MYSQL_DB'),
            port=app_instance.config.getint('MYSQL_PORT', 3306),
            cursorclass=app_instance.config.get('MYSQL_CURSORCLASS', pymysql.cursors.DictCursor),
            connect_timeout=app_instance.config.getint('MYSQL_CONNECT_TIMEOUT', 10)
        )
    except pymysql.MySQLError as e:
        logger.error(f"DB connection error: {e}", exc_info=True)
        raise

def _safe_close_conn(conn, route_path="<unknown_route>"):
    if conn:
        try:
            conn.close()
            logger.debug(f"DB connection closed for {route_path}")
        except Exception as e:
            logger.warning(f"Error closing DB connection in {route_path}: {e}")

@biometric_bp.route('/biometric/push', methods=['POST'])
def receive_biometric_push():
    logger.debug("Received biometric push request")
    try:
        data = request.get_json()
        logger.debug(f"Payload: {data}")

        if not data:
            return jsonify({"error": "No JSON data provided"}), 400

        # Map external field names to internal
        emp_id = data.get("user_id")
        punch_timestamp_str = data.get("timestamp")
        punch_type = data.get("punch_type")

        if not emp_id or not punch_timestamp_str or punch_type is None:
            logger.error(f"Missing fields in payload: {data}")
            return jsonify({"error": "Required fields: user_id, timestamp, punch_type"}), 400

        # Normalize emp_id
        if emp_id.isdigit():
            emp_id = f"EMP{emp_id.zfill(3)}"

        # Validate punch_type
        try:
            punch_type = int(punch_type)
            if punch_type not in (0, 1):
                return jsonify({"error": "punch_type must be 0 or 1"}), 400
        except:
            return jsonify({"error": "punch_type must be an integer"}), 400

        # Parse timestamp
        try:
            punch_timestamp_str = punch_timestamp_str.replace("Z", "+00:00") if "Z" in punch_timestamp_str else punch_timestamp_str
            punch_timestamp = datetime.fromisoformat(punch_timestamp_str)
            punch_timestamp = get_timezone().localize(punch_timestamp) if punch_timestamp.tzinfo is None else punch_timestamp.astimezone(get_timezone())
        except ValueError as e:
            logger.error(f"Invalid timestamp: {punch_timestamp_str} - {e}")
            return jsonify({"error": "Invalid timestamp format"}), 400

        # Save to DB
        success = process_attendance_record(emp_id, punch_timestamp, punch_type)
        if success:
            return jsonify({"success": "Attendance recorded"}), 200
        return jsonify({"error": "Failed to record attendance"}), 500

    except Exception as e:
        logger.error(f"Unexpected error: {e}", exc_info=True)
        return jsonify({"error": "Internal server error"}), 500

def format_duration(seconds):
    hours, rem = divmod(seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours}hrs {minutes}min {seconds}sec"

def process_attendance_record(emp_id, timestamp, punch_type):
    db_conn = get_db_connection()
    if not db_conn:
        return False

    try:
        with db_conn.cursor() as cursor:
            # Check employee exists
            cursor.execute("SELECT emp_id, work_from FROM Employee WHERE emp_id = %s", (emp_id,))
            emp = cursor.fetchone()
            if not emp:
                logger.warning(f"Unknown emp_id: {emp_id}")
                return False

            # Insert raw_attendance
            cursor.execute("""
                INSERT INTO raw_attendance (employee_id, punch_timestamp, punch_type, punch_date, is_biometric)
                VALUES (%s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE id = id
            """, (emp_id, timestamp, punch_type, timestamp.date(), True))

            # Attendance logic
            cursor.execute("SELECT id, punch_in, punch_out FROM attendance WHERE employee_id = %s AND punch_date = %s FOR UPDATE", (emp_id, timestamp.date()))
            record = cursor.fetchone()
            is_wfh = emp["work_from"] == "home"

            if punch_type == 0:  # Punch-in
                if record and record["punch_in"] and not record["punch_out"]:
                    return True
                if record:
                    cursor.execute("""
                        UPDATE attendance SET punch_in=%s, punch_out=NULL, work_duration=%s, total_daily_duration=%s,
                        is_wfh=%s, is_biometric=%s WHERE id=%s
                    """, (timestamp, "0hrs 0min 0sec", "0hrs 0min 0sec / 9hrs", is_wfh, True, record["id"]))
                else:
                    cursor.execute("""
                        INSERT INTO attendance (employee_id, punch_date, punch_in, work_duration, total_daily_duration, is_wfh, is_biometric)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """, (emp_id, timestamp.date(), timestamp, "0hrs 0min 0sec", "0hrs 0min 0sec / 9hrs", is_wfh, True))

            elif punch_type == 1:  # Punch-out
                if not record or not record["punch_in"]:
                    return True
                duration = int((timestamp - record["punch_in"]).total_seconds())
                formatted = format_duration(duration)
                total = f"{formatted} / 9hrs"
                cursor.execute("""
                    UPDATE attendance SET punch_out=%s, work_duration=%s, total_daily_duration=%s, is_wfh=%s, is_biometric=%s
                    WHERE id=%s
                """, (timestamp, formatted, total, is_wfh, True, record["id"]))

            db_conn.commit()
            return True

    except Exception as e:
        logger.error(f"DB Error for {emp_id}: {e}", exc_info=True)
        db_conn.rollback()
        return False
    finally:
        _safe_close_conn(db_conn, "process_attendance_record")

