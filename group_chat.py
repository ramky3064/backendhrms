import time
import os
from flask import Blueprint, request, jsonify, current_app, send_file
from flask_socketio import disconnect, join_room, emit
from flask_cors import CORS, cross_origin
import pymysql
from pymysql import Error, OperationalError, ProgrammingError
from flask_jwt_extended import jwt_required, get_jwt_identity
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from datetime import datetime
import pytz
from werkzeug.utils import secure_filename
from cryptography.fernet import Fernet
import io
from functools import wraps
from magic import Magic  # Added for secure file validation
from chat import _safe_close_conn, encrypt_message, decrypt_message, analyze_sentiment, categorize_message, get_initialize_db_connection, get_unread_counts

# Set up logging
log_dir = Path('logs')
log_dir.mkdir(exist_ok=True)
log_file = log_dir / 'hrms_group_chat.log'
handler = RotatingFileHandler(log_file, maxBytes=5*1024*1024, backupCount=3)
handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s: %(message)s'))
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)
logger.addHandler(handler)
console_handler = logging.StreamHandler()
console_handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s: %(message)s'))
logger.addHandler(console_handler)

# Create blueprint
group_chat_bp = Blueprint('group_chat', __name__)

# Initialize CORS at blueprint level (consistent with main.py)
CORS(group_chat_bp, resources={
    r"/*": {
        "origins": ["http://localhost:3000"],
        "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        "allow_headers": ["Content-Type", "Authorization"],
        "supports_credentials": True,
        "expose_headers": ["Authorization"]
    }
})

# Constants
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB
ALLOWED_FILE_TYPES = {'image/jpeg': 'jpg', 'image/png': 'png', 'application/pdf': 'pdf', 'text/plain': 'txt'}  # Updated for python-magic
_unread_cache = {}  # Cache for unread counts per user with TTL
socketio = None
IST = pytz.timezone('Asia/Kolkata')
REQUIRED_TABLES = ['groups', 'group_members', 'group_messages', 'group_message_reads', 'Employee']

# Database connection with retries
def get_group_chat_db_connection(retries=3, delay=2):
    for attempt in range(retries):
        try:
            conn = pymysql.connect(
                host=current_app.config.get('MYSQL_HOST'),
                user=current_app.config.get('MYSQL_USER'),
                password=current_app.config.get('MYSQL_PASSWORD'),
                db=current_app.config.get('MYSQL_DB'),
                port=current_app.config.get('MYSQL_PORT', 3306),
                cursorclass=pymysql.cursors.DictCursor,
                connect_timeout=current_app.config.get('MYSQL_CONNECT_TIMEOUT', 10)
            )
            logger.debug("Group chat database connection established")
            return conn
        except Error as e:
            logger.error(f"Group chat database connection error (attempt {attempt+1}/{retries}): {str(e)}")
            if attempt < retries - 1:
                time.sleep(delay)
    logger.error("Failed to establish group chat database connection after retries")
    return None


# Check required database tables
def check_required_tables():
    conn = get_group_chat_db_connection()
    if not conn:
        logger.error("Failed to connect to database during table check")
        raise RuntimeError("Database connection failed")
    try:
        c = conn.cursor()
        for table in REQUIRED_TABLES:
            c.execute(f"SHOW TABLES LIKE %s", (table,))
            if not c.fetchone():
                logger.error(f"Required table '{table}' does not exist")
                raise RuntimeError(f"Database table '{table}' not found")
    finally:
        _safe_close_conn(conn, "check_required_tables")

# Custom decorator to check group membership
def group_member_required(f):
    @wraps(f)
    def decorated_function(group_id, *args, **kwargs):
        emp_id = get_jwt_identity()
        if not emp_id or not isinstance(emp_id, str):
            logger.warning(f"Invalid or expired JWT identity: {emp_id}")
            return jsonify({'error': 'Invalid or expired token', 'tempId': request.get_json().get('tempId') if request.is_json else request.args.get('tempId')}), 401
        conn = get_group_chat_db_connection()
        if not conn:
            logger.error(f"Database connection failed in {f.__name__}")
            return jsonify({'error': 'Database connection failed', 'tempId': request.get_json().get('tempId') if request.is_json else request.args.get('tempId')}), 500
        try:
            c = conn.cursor(cursor=pymysql.cursors.DictCursor)
            c.execute('SELECT id FROM `groups` WHERE id = %s', (group_id,))
            if not c.fetchone():
                logger.warning(f"Group {group_id} not found")
                return jsonify({'error': 'Group not found', 'tempId': request.get_json().get('tempId') if request.is_json else request.args.get('tempId')}), 404
            c.execute('SELECT emp_id FROM group_members WHERE group_id = %s AND emp_id = %s', (group_id, emp_id))
            if not c.fetchone():
                logger.warning(f"User {emp_id} not a member of group {group_id}")
                return jsonify({'error': 'Not a group member', 'tempId': request.get_json().get('tempId') if request.is_json else request.args.get('tempId')}), 403
            return f(group_id, *args, **kwargs)
        finally:
            _safe_close_conn(conn, f.__name__)
    return decorated_function

# SocketIO emit with retry logic
def emit_with_retry(event, data, room=None, namespace=None, retries=3, initial_delay=1):
    for attempt in range(retries):
        try:
            socketio.emit(event, data, room=room, namespace=namespace)
            return
        except Exception as e:
            logger.warning(f"Retry {attempt + 1}/{retries}: Failed to emit {event}: {str(e)}")
            if attempt == retries - 1:
                logger.error(f"Failed to emit {event} after {retries} attempts")
                raise  # Optionally raise the exception to trigger a 500 error for debugging
            time.sleep(initial_delay * (2 ** attempt))
            
FERNET_KEY = os.getenv('FERNET_KEY')  # No fallback; ensure key exists in .env
cipher_suite = FERNET_KEY.encode() if isinstance(FERNET_KEY, str) else FERNET_KEY

IST = pytz.timezone('Asia/Kolkata')

def fetch_group_messages(c, emp_id, group_id):
    if not isinstance(emp_id, str) or not emp_id.strip():
        logger.warning(f"Invalid emp_id in fetch_group_messages: {emp_id}")
        return []
    if not isinstance(group_id, str) or not group_id.strip():
        logger.warning(f"Invalid group_id in fetch_group_messages: {group_id}")
        return []
    # Verify group membership
    c.execute('SELECT emp_id FROM group_members WHERE group_id = %s AND emp_id = %s', (group_id, emp_id))
    if not c.fetchone():
        logger.warning(f"User {emp_id} not a member of group {group_id}")
        return []
    c.execute('''
        SELECT m.id, m.sender_id, m.group_id, m.message, m.timestamp, m.sentiment, m.sentiment_score, m.category, m.is_read, m.file_type, m.file_name,
               CONCAT(e.first_name, ' ', e.last_name) as sender_name,
               g.name as group_name
        FROM group_messages m
        LEFT JOIN Employee e ON m.sender_id = e.emp_id
        LEFT JOIN groups g ON m.group_id = g.id
        WHERE m.group_id = %s
        ORDER BY m.timestamp
    ''', (group_id,))
    return [{
        'id': row['id'],
        'sender_id': row['sender_id'],
        'sender_name': row['sender_name'],
        'group_id': row['group_id'],
        'group_name': row['group_name'],
        'message': decrypt_message(row['message']),
        'timestamp': row['timestamp'].astimezone(IST).strftime('%Y-%m-%d %H:%M:%S'),
        'sentiment': row['sentiment'],
        'sentiment_score': row['sentiment_score'],
        'category': row['category'],
        'is_read': row['is_read'],
        'file_type': row['file_type'],
        'file_name': row['file_name']
    } for row in c.fetchall()]



def init_group_chat(app, socketio_instance):
    global socketio
    socketio = socketio_instance
    with app.app_context():
        check_required_tables()
    logger.info("Group chat module initialized (/group namespace)")

    # Register SocketIO event handlers for group chat
    register_group_chat_handlers()
def register_group_chat_handlers():
    """Register SocketIO event handlers for group chat in the /group namespace."""

    @socketio.on('connect', namespace='/group')
    def handle_group_connect(auth):
        logger.debug(f"[Group Chat] WebSocket connection attempt: {request.sid}")
        from flask_jwt_extended import decode_token

        if not auth or 'token' not in auth:
            logger.warning("Missing JWT token in group chat connect.")
            emit('error', {'error': 'Authentication required'}, to=request.sid, namespace='/group')
            return False

        try:
            token = auth['token']
            decoded_token = decode_token(token)
            emp_id = decoded_token.get('sub')

            if not emp_id or not isinstance(emp_id, str):
                logger.warning("Invalid JWT token or missing emp_id.")
                emit('error', {'error': 'Invalid or expired token'}, to=request.sid, namespace='/group')
                return False

            # Join the user to all groups they are part of
            conn = get_group_chat_db_connection()
            if not conn:
                logger.error("Database connection failed in handle_group_connect")
                emit('error', {'error': 'Connection failed'}, to=request.sid, namespace='/group')
                return False

            try:
                cursor = conn.cursor(cursor=pymysql.cursors.DictCursor)
                cursor.execute("SELECT group_id FROM group_members WHERE emp_id = %s", (emp_id,))
                groups = cursor.fetchall()
                for g in groups:
                    group_id = g['group_id']
                    join_room(f"group:{group_id}", namespace='/group')
                    logger.info(f"[Group Chat] User {emp_id} joined room group:{group_id}")
                join_room(f"group_user:{emp_id}", namespace='/group')
                emit('connected', {'emp_id': emp_id}, to=request.sid, namespace='/group')
            except Error as e:
                logger.error(f"[Group Chat] Database error in handle_group_connect: {str(e)}")
                emit('error', {'error': 'Connection failed'}, to=request.sid, namespace='/group')
                return False
            finally:
                _safe_close_conn(conn, "handle_group_connect")

        except Exception as e:
            logger.error(f"[Group Chat] Connection error: {str(e)}")
            emit('error', {'error': 'Connection failed'}, to=request.sid, namespace='/group')
            return False

    @socketio.on('join_group', namespace='/group')
    @jwt_required()
    def handle_join_group(data):
        logger.debug(f"Handling join_group event for /group namespace with data: {data}")
        emp_id = get_jwt_identity()
        group_id = data.get('group_id')
        temp_id = data.get('tempId')
        if not emp_id or not isinstance(emp_id, str):
            logger.warning(f"Invalid or expired JWT identity: {emp_id}")
            emit_with_retry('error', {'error': 'Invalid or expired token', 'tempId': temp_id}, to=request.sid, namespace='/group')
            return
        if not group_id or not isinstance(group_id, str):
            logger.warning(f"Invalid group_id: {group_id}")
            emit_with_retry('error', {'error': 'Invalid group ID', 'tempId': temp_id}, to=request.sid, namespace='/group')
            return

        conn = get_group_chat_db_connection()
        if not conn:
            logger.error("Database connection failed in join_group event")
            emit_with_retry('error', {'error': 'Database connection failed', 'tempId': temp_id}, to=request.sid, namespace='/group')
            return

        try:
            c = conn.cursor(cursor=pymysql.cursors.DictCursor)
            conn.begin()
            c.execute('SELECT id, name FROM `groups` WHERE id = %s', (group_id,))
            group = c.fetchone()
            if not group:
                logger.warning(f"Group {group_id} not found")
                emit_with_retry('error', {'error': 'Group not found', 'tempId': temp_id}, to=request.sid, namespace='/group')
                conn.rollback()
                return

            c.execute('SELECT emp_id FROM group_members WHERE group_id = %s AND emp_id = %s', (group_id, emp_id))
            if not c.fetchone():
                logger.warning(f"User {emp_id} is not a member of group {group_id}")
                emit_with_retry('error', {'error': 'Not a group member', 'tempId': temp_id}, to=request.sid, namespace='/group')
                conn.rollback()
                return

            c.execute('''
                SELECT gm.id, gm.sender_id, gm.group_id, gm.message, gm.timestamp, gm.sentiment, gm.sentiment_score, gm.category, gm.is_read,
                       gm.file_type, gm.file_name, CONCAT(e.first_name, ' ', e.last_name) as sender_name, g.name as group_name
                FROM group_messages gm
                LEFT JOIN Employee e ON gm.sender_id = e.emp_id
                LEFT JOIN `groups` g ON gm.group_id = g.id
                WHERE gm.group_id = %s
                ORDER BY gm.timestamp
            ''', (group_id,))
            messages = [{
                'id': str(row['id']),
                'sender_id': row['sender_id'],
                'sender_name': row['sender_name'],
                'group_id': str(row['group_id']),
                'group_name': row['group_name'],
                'message': decrypt_message(row['message']),
                'timestamp': row['timestamp'].astimezone(IST).isoformat(),
                'sentiment': row['sentiment'],
                'sentiment_score': row['sentiment_score'],
                'category': row['category'],
                'is_read': row['is_read'] or (row['sender_id'] == emp_id),
                'file_type': row['file_type'],
                'file_name': row['file_name'],
                'tempId': temp_id
            } for row in c.fetchall()]

            c.execute('''
                INSERT INTO group_message_reads (message_id, emp_id, read_at)
                SELECT gm.id, %s, %s
                FROM group_messages gm
                LEFT JOIN group_message_reads gmr ON gm.id = gmr.message_id AND gmr.emp_id = %s
                WHERE gm.group_id = %s AND gmr.message_id IS NULL AND gm.sender_id != %s
            ''', (emp_id, datetime.now(IST), emp_id, group_id, emp_id))
            updated = c.rowcount

            if updated > 0:
                c.execute('''
                    UPDATE group_messages m
                    SET m.is_read = TRUE
                    WHERE m.group_id = %s AND m.sender_id != %s
                    AND NOT EXISTS (
                        SELECT 1 FROM group_members gm
                        WHERE gm.group_id = m.group_id
                        AND gm.emp_id != %s
                        AND NOT EXISTS (
                            SELECT 1 FROM group_message_reads mr
                            WHERE mr.message_id = m.id AND mr.emp_id = gm.emp_id
                        )
                    )
                ''', (group_id, emp_id, emp_id))
                conn.commit()
                unread_counts = get_unread_counts(emp_id)
                emit_with_retry('unread_counts', {'user_id': emp_id, 'counts': unread_counts}, to=f"user:{emp_id}", namespace='/')  # Use / namespace
                c.execute('''
                    SELECT id, sender_id, group_id, timestamp
                    FROM group_messages
                    WHERE group_id = %s AND is_read = TRUE
                ''', (group_id,))
                read_messages = [{
                    'id': str(row['id']),
                    'sender_id': row['sender_id'],
                    'group_id': str(row['group_id']),
                    'timestamp': row['timestamp'].astimezone(IST).isoformat()
                } for row in c.fetchall()]
                for msg in read_messages:
                    emit_with_retry('group_message_read', msg, to=f"group:{group_id}", namespace='/group')
            else:
                conn.rollback()

            join_room(f"group:{group_id}", namespace='/group')
            join_room(f"group_user:{emp_id}", namespace='/group')
            logger.debug(f"User {emp_id} joined group room group:{group_id}")
            for msg in messages:
                emit_with_retry('group_message', msg, to=f"group:{group_id}", namespace='/group')
            logger.debug(f"Sent {len(messages)} group messages to room group:{group_id}")
            unread_counts = get_unread_counts(emp_id)
            emit_with_retry('unread_counts', {'user_id': emp_id, 'counts': unread_counts}, to=f"user:{emp_id}", namespace='/')  # Use / namespace
            conn.commit()
        except Error as e:
            logger.error(f"Database error in join_group event: {str(e)}")
            conn.rollback()
            emit_with_retry('error', {'error': 'An error occurred', 'tempId': temp_id}, to=request.sid, namespace='/group')
        finally:
            _safe_close_conn(conn, "join_group_event")

    @socketio.on('group_message', namespace='/group')
    @jwt_required()
    def handle_group_message(data):
        logger.debug(f"Handling group_message event for /group namespace with data: {data}")
        emp_id = get_jwt_identity()
        temp_id = data.get('tempId')
        group_id = data.get('group_id')
        message = data.get('message')
        if not emp_id or not isinstance(emp_id, str):
            logger.warning(f"Invalid or expired JWT identity: {emp_id}")
            emit_with_retry('error', {'error': 'Invalid or expired token', 'tempId': temp_id}, to=request.sid, namespace='/group')
            return
        if not group_id or not isinstance(group_id, str):
            logger.warning(f"Invalid group_id: {group_id}")
            emit_with_retry('error', {'error': 'Invalid group ID', 'tempId': temp_id}, to=request.sid, namespace='/group')
            return
        if not message or not isinstance(message, str) or not message.strip():
            logger.warning("Invalid or missing message content")
            emit_with_retry('error', {'error': 'Message content is required', 'tempId': temp_id}, to=request.sid, namespace='/group')
            return

        conn = get_group_chat_db_connection()
        if not conn:
            logger.error("Database connection failed in group_message event")
            emit_with_retry('error', {'error': 'Database connection failed', 'tempId': temp_id}, to=request.sid, namespace='/group')
            return

        try:
            c = conn.cursor(cursor=pymysql.cursors.DictCursor)
            conn.begin()
            c.execute('SELECT first_name, last_name FROM Employee WHERE emp_id = %s', (emp_id,))
            user = c.fetchone()
            if not user:
                logger.warning(f"User not found for emp_id: {emp_id}")
                emit_with_retry('error', {'error': 'User not found', 'tempId': temp_id}, to=request.sid, namespace='/group')
                conn.rollback()
                return

            c.execute('SELECT id, name FROM `groups` WHERE id = %s', (group_id,))
            group = c.fetchone()
            if not group:
                logger.warning(f"Group {group_id} not found")
                emit_with_retry('error', {'error': 'Group not found', 'tempId': temp_id}, to=request.sid, namespace='/group')
                conn.rollback()
                return

            c.execute('SELECT emp_id FROM group_members WHERE group_id = %s AND emp_id = %s', (group_id, emp_id))
            if not c.fetchone():
                logger.warning(f"User {emp_id} is not a member of group {group_id}")
                emit_with_retry('error', {'error': 'Not a group member', 'tempId': temp_id}, to=request.sid, namespace='/group')
                conn.rollback()
                return

            sender_name = f"{user['first_name']} {user['last_name']}".strip() or "Unknown User"
            group_name = group['name']
            encrypted_message = encrypt_message(message)
            sentiment, sentiment_score = analyze_sentiment(message)
            category = categorize_message(message)
            timestamp = datetime.now(IST)

            c.execute('''
                INSERT INTO group_messages (sender_id, group_id, message, timestamp, sentiment, sentiment_score, category, is_read)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ''', (emp_id, group_id, encrypted_message, timestamp, sentiment, sentiment_score, category, False))
            message_id = c.lastrowid

            c.execute("INSERT INTO group_message_reads (message_id, emp_id, read_at) VALUES (%s, %s, %s)",
                      (message_id, emp_id, timestamp))
            conn.commit()

            msg = {
                'id': str(message_id),
                'sender_id': emp_id,
                'sender_name': sender_name,
                'group_id': str(group_id),
                'group_name': group_name,
                'message': message,
                'timestamp': timestamp.isoformat(),
                'sentiment': sentiment,
                'sentiment_score': sentiment_score,
                'category': category,
                'is_read': True,
                'file_type': None,
                'file_name': None,
                'tempId': temp_id
            }

            emit_with_retry('group_message', msg, to=f"group:{group_id}", namespace='/group')

            c.execute('SELECT emp_id FROM group_members WHERE group_id = %s AND emp_id != %s', (group_id, emp_id))
            members = [row['emp_id'] for row in c.fetchall()]
            for member_id in members:
                unread_counts = get_unread_counts(member_id)
                emit_with_retry('unread_counts', {
                    'user_id': member_id,
                    'counts': unread_counts
                }, to=f"user:{member_id}", namespace='/')  # Use / namespace

            logger.debug(f"Group message {message_id} sent from emp_id {emp_id} to group {group_id}")
        except Error as e:
            logger.error(f"Database error in group_message event: {str(e)}")
            conn.rollback()
            emit_with_retry('error', {'error': 'An error occurred', 'tempId': temp_id}, to=request.sid, namespace='/group')
        finally:
            _safe_close_conn(conn, "group_message_event")
            
# Global error handler for the blueprint
@group_chat_bp.errorhandler(Exception)
def handle_error(e):
    logger.error(f"Unexpected error in group_chat blueprint: {str(e)}", exc_info=True)
    temp_id = request.get_json().get('tempId') if request.is_json else request.args.get('tempId')
    return jsonify({'error': str(e), 'tempId': temp_id}), 500

@group_chat_bp.route('/api/groups', methods=['GET'])
@jwt_required()
def get_groups():
    emp_id = get_jwt_identity()
    conn = get_initialize_db_connection()  # Reuse the connection function
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500
    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)
        cursor.execute("""
            SELECT g.id, g.name, g.created_by_id, g.created_at
            FROM `groups` g
            JOIN group_members gm ON g.id = gm.group_id
            WHERE gm.emp_id = %s
        """, (emp_id,))
        groups = cursor.fetchall()
        return jsonify([{
            "id": group["id"],
            "name": group["name"],
            "created_by_id": group["created_by_id"],
            "created_at": group["created_at"].astimezone(pytz.timezone('Asia/Kolkata')).isoformat()
        } for group in groups]), 200
    except Error as e:
        logger.error(f"Database error in /groups: {str(e)}")
        return jsonify({'error': f'Database error: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, "/groups")

# REST endpoints
@group_chat_bp.route('/fetch/groups', methods=['GET'])
@jwt_required()
def fetch_groups():
    emp_id = get_jwt_identity()
    temp_id = request.args.get('tempId')
    if not emp_id or not isinstance(emp_id, str):
        logger.warning(f"Invalid or expired JWT identity: {emp_id}")
        return jsonify({'error': 'Invalid or expired token', 'tempId': temp_id}), 401
    conn = get_group_chat_db_connection()
    if not conn:
        logger.error("Database connection failed in fetch_groups")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500
    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()
        c.execute("SHOW TABLES LIKE %s", ('groups',))
        if not c.fetchone():
            logger.error("Table 'groups' does not exist")
            conn.rollback()
            return jsonify({'error': 'Database table "groups" not found', 'tempId': temp_id}), 500
        c.execute("""
            SELECT g.id, g.name, g.created_by_id, g.created_at,
                   CONCAT(e.first_name, ' ', e.last_name) AS created_by_name
            FROM `groups` g
            INNER JOIN group_members gm ON gm.group_id = g.id
            LEFT JOIN Employee e ON g.created_by_id = e.emp_id
            WHERE gm.emp_id = %s
            ORDER BY g.created_at DESC
        """, (emp_id,))
        groups = c.fetchall()
        if not groups:
            logger.info(f"No groups found for emp_id: {emp_id}")
            conn.commit()
            return jsonify({'message': 'No groups found for user', 'groups': [], 'tempId': temp_id}), 200
        formatted_groups = [{
            'id': group['id'],
            'name': group['name'],
            'created_by_id': group['created_by_id'],
            'created_by_name': group['created_by_name'],
            'created_at': group['created_at'].astimezone(IST).strftime('%Y-%m-%d %H:%M:%S')
        } for group in groups]
        conn.commit()
        logger.debug(f"Retrieved {len(formatted_groups)} groups for emp_id: {emp_id}")
        return jsonify({'message': 'Groups retrieved successfully', 'groups': formatted_groups, 'tempId': temp_id}), 200
    except Error as e:
        logger.error(f"Database error in fetch_groups: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, "/fetch/groups")

@group_chat_bp.route('/create/groups', methods=['POST'])
@jwt_required()
def create_group():
    emp_id = get_jwt_identity()
    temp_id = request.get_json().get('tempId') if request.is_json else None
    if not emp_id or not isinstance(emp_id, str):
        logger.warning(f"Invalid or expired JWT identity: {emp_id}")
        return jsonify({'error': 'Invalid or expired token', 'tempId': temp_id}), 401

    conn = get_group_chat_db_connection()
    if not conn:
        logger.error("Database connection failed in /create/groups")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500

    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()
        data = request.get_json()
        group_name = data.get('name')
        member_ids = data.get('members', [])  # Changed from member_ids to members to match frontend
        if not group_name or not isinstance(group_name, str) or not group_name.strip():
            logger.warning("Invalid or missing group name")
            conn.rollback()
            return jsonify({'error': 'Group name is required and must be a non-empty string', 'tempId': temp_id}), 400
        if not isinstance(member_ids, list) or not member_ids:
            logger.warning("Invalid or empty members list")
            conn.rollback()
            return jsonify({'error': 'Members must be a non-empty list', 'tempId': temp_id}), 400

        c.execute("SHOW TABLES LIKE %s", ('groups',))
        if not c.fetchone():
            logger.error("Table 'groups' does not exist")
            conn.rollback()
            return jsonify({'error': 'Database table "groups" not found', 'tempId': temp_id}), 500

        c.execute("SELECT emp_id FROM Employee WHERE emp_id = %s", (emp_id,))
        user = c.fetchone()
        if not user:
            logger.warning(f"User not found for emp_id {emp_id}")
            conn.rollback()
            return jsonify({'error': 'User not found', 'tempId': temp_id}), 403

        c.execute("SELECT emp_id FROM Employee WHERE emp_id IN %s", (tuple(member_ids + [emp_id]),))
        valid_ids = {row['emp_id'] for row in c.fetchall()}
        if not all(mid in valid_ids for mid in member_ids):
            invalid = list(set(member_ids) - valid_ids)
            logger.warning(f"Invalid employee IDs: {invalid}")
            conn.rollback()
            return jsonify({'error': f'Invalid employee IDs: {invalid}', 'tempId': temp_id}), 400

        timestamp = datetime.now(IST)
        c.execute("INSERT INTO `groups` (name, created_by_id, created_at) VALUES (%s, %s, %s)",
                  (group_name.strip(), emp_id, timestamp))
        group_id = c.lastrowid

        c.execute("INSERT INTO group_members (group_id, emp_id, joined_at) VALUES (%s, %s, %s)",
                  (group_id, emp_id, timestamp))
        for member_id in member_ids:
            try:
                c.execute("INSERT INTO group_members (group_id, emp_id, joined_at) VALUES (%s, %s, %s)",
                          (group_id, member_id, timestamp))
            except Error as e:
                if e.args[0] == 1062:  # Duplicate entry
                    logger.debug(f"Member {member_id} already in group {group_id}, skipping")
                    continue
                logger.error(f"Failed to add member {member_id} to group {group_id}: {e}")
                conn.rollback()
                return jsonify({'error': f'Failed to add member {member_id}: {e}', 'tempId': temp_id}), 500

        conn.commit()

        c.execute("SELECT emp_id, CONCAT(first_name, ' ', last_name) as full_name FROM Employee WHERE emp_id IN %s",
                  (tuple(member_ids + [emp_id]),))
        member_names = {row['emp_id']: row['full_name'] for row in c.fetchall()}

        for member_id in member_ids + [emp_id]:
            socketio.emit('group_created', {
                'group_id': str(group_id),
                'name': group_name.strip(),
                'created_by_id': emp_id,
                'created_by_name': member_names.get(emp_id, 'Unknown'),
                'created_at': timestamp.strftime('%Y-%m-%d %H:%M:%S'),
                'members': [{'emp_id': mid, 'full_name': member_names.get(mid, 'Unknown')} for mid in member_ids + [emp_id]],
                'tempId': temp_id
            }, namespace='/group', room=f"user:{member_id}")

        logger.info(f"Group {group_name} created with ID {group_id} by emp_id {emp_id}")
        return jsonify({
            'group_id': str(group_id),
            'name': group_name.strip(),
            'tempId': temp_id
        }), 201

    except Error as e:
        logger.error(f"Database error in /create/groups: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, "/create/groups")

@group_chat_bp.route('/delete/groups/<int:group_id>', methods=['DELETE'])
@jwt_required()
def delete_group(group_id):
    emp_id = get_jwt_identity()
    temp_id = request.get_json().get('tempId') if request.is_json else None
    if not emp_id or not isinstance(emp_id, str):
        logger.warning(f"Invalid or expired JWT identity: {emp_id}")
        return jsonify({'error': 'Invalid or expired token', 'tempId': temp_id}), 401

    conn = get_group_chat_db_connection()
    if not conn:
        logger.error(f"Database connection failed in /delete/groups/{group_id}")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500

    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()

        c.execute("SHOW TABLES LIKE %s", ('groups',))
        if not c.fetchone():
            logger.error("Table 'groups' does not exist")
            conn.rollback()
            return jsonify({'error': 'Database table "groups" not found', 'tempId': temp_id}), 500

        c.execute("SELECT id, name, created_by_id FROM `groups` WHERE id = %s", (group_id,))
        group = c.fetchone()
        if not group:
            logger.warning(f"Group {group_id} not found")
            conn.rollback()
            return jsonify({'error': 'Group not found', 'tempId': temp_id}), 404

        c.execute("SELECT user_role FROM Employee WHERE emp_id = %s", (emp_id,))
        user = c.fetchone()
        is_admin = user and user['user_role'].lower() == 'admin'
        if group['created_by_id'] != emp_id and not is_admin:
            logger.warning(f"User {emp_id} is not authorized to delete group {group_id}")
            conn.rollback()
            return jsonify({'error': 'Only the group creator or an admin can delete the group', 'tempId': temp_id}), 403

        c.execute("SELECT gm.emp_id, CONCAT(e.first_name, ' ', e.last_name) as full_name FROM group_members gm JOIN Employee e ON gm.emp_id = e.emp_id WHERE gm.group_id = %s",
                  (group_id,))
        members = c.fetchall()
        member_ids = [m['emp_id'] for m in members]
        member_names = {m['emp_id']: m['full_name'] for m in members}

        c.execute("DELETE FROM group_messages WHERE group_id = %s", (group_id,))
        c.execute("DELETE FROM group_members WHERE group_id = %s", (group_id,))
        c.execute("DELETE FROM `groups` WHERE id = %s", (group_id,))

        conn.commit()

        timestamp = datetime.now(IST)
        for member_id in member_ids:
            socketio.emit('group_deleted', {
                'group_id': str(group_id),
                'name': group['name'],
                'deleted_by_id': emp_id,
                'deleted_by_name': member_names.get(emp_id, 'Unknown'),
                'timestamp': timestamp.strftime('%Y-%m-%d %H:%M:%S'),
                'tempId': temp_id
            }, namespace='/group', room=f"user:{member_id}")

        logger.info(f"Group {group['name']} (ID: {group_id}) deleted by emp_id {emp_id}")
        return jsonify({'message': 'Group deleted successfully', 'tempId': temp_id}), 200

    except Error as e:
        logger.error(f"Database error in /delete/groups/{group_id}: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, f"/delete/groups/{group_id}")
@group_chat_bp.route('/groups/<int:group_id>/members', methods=['GET', 'POST', 'DELETE'])
@jwt_required()
@group_member_required
def handle_group_members(group_id):
    emp_id = get_jwt_identity()
    temp_id = request.get_json().get('tempId') if request.is_json else request.args.get('tempId')
    if not emp_id or not isinstance(emp_id, str):
        logger.warning(f"Invalid or expired JWT identity: {emp_id}")
        return jsonify({'error': 'Invalid or expired token', 'tempId': temp_id}), 401
    conn = get_group_chat_db_connection()
    if not conn:
        logger.error(f"Database connection failed in /groups/{group_id}/members")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500
    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()
        c.execute('SELECT id, created_by_id FROM `groups` WHERE id = %s', (group_id,))
        group = c.fetchone()
        if not group:
            logger.warning(f"Group {group_id} not found")
            conn.rollback()
            return jsonify({'error': 'Group not found', 'tempId': temp_id}), 404
        c.execute("SHOW TABLES LIKE %s", ('group_members',))
        if not c.fetchone():
            logger.error("Table 'group_members' does not exist")
            conn.rollback()
            return jsonify({'error': 'Database table "group_members" not found', 'tempId': temp_id}), 500
        c.execute('SELECT user_role FROM Employee WHERE emp_id = %s', (emp_id,))
        user = c.fetchone()
        is_admin = user and user['user_role'].lower() == 'admin'
        is_creator = group['created_by_id'] == emp_id
        if request.method == 'GET':
            limit = request.args.get('limit', 50, type=int)
            offset = request.args.get('offset', 0, type=int)
            c.execute("""
                SELECT gm.emp_id, CONCAT(e.first_name, ' ', e.last_name) as full_name, e.designation
                FROM group_members gm
                JOIN Employee e ON gm.emp_id = e.emp_id
                WHERE gm.group_id = %s
                ORDER BY e.last_name, e.first_name
                LIMIT %s OFFSET %s
            """, (group_id, limit, offset))
            members = [{
                'emp_id': row['emp_id'],
                'full_name': row['full_name'],
                'designation': row['designation']
            } for row in c.fetchall()]
            conn.commit()
            logger.info(f"Retrieved {len(members)} members for group {group_id}")
            return jsonify({'members': members, 'tempId': temp_id}), 200
        elif request.method in ['POST', 'DELETE']:
            if not (is_creator or is_admin):
                logger.warning(f"User {emp_id} is not authorized to modify members of group {group_id}")
                conn.rollback()
                return jsonify({'error': 'Only group creator or admin can modify members', 'tempId': temp_id}), 403
            data = request.get_json()
            member_ids = data.get('member_ids', [])
            if not isinstance(member_ids, list) or not member_ids:
                logger.warning("Invalid or missing member_ids")
                conn.rollback()
                return jsonify({'error': 'Member IDs must be a non-empty list', 'tempId': temp_id}), 400
            c.execute("SELECT emp_id FROM Employee WHERE emp_id IN %s", (tuple(member_ids),))
            valid_ids = {row['emp_id'] for row in c.fetchall()}
            if not all(mid in valid_ids for mid in member_ids):
                invalid = list(set(member_ids) - valid_ids)
                logger.warning(f"Invalid employee IDs: {invalid}")
                conn.rollback()
                return jsonify({'error': f'Invalid employee IDs: {invalid}', 'tempId': temp_id}), 400
            if request.method == 'POST':
                timestamp = datetime.now(IST)
                added_members = []
                for member_id in member_ids:
                    try:
                        c.execute("INSERT INTO group_members (group_id, emp_id, joined_at) VALUES (%s, %s, %s)",
                                  (group_id, member_id, timestamp))
                        added_members.append(member_id)
                    except Error as e:
                        if e.args[0] == 1062:  # Duplicate entry
                            logger.debug(f"Member {member_id} already in group {group_id}, skipping")
                            continue
                        logger.error(f"Failed to add member {member_id} to group {group_id}: {e}")
                        conn.rollback()
                        return jsonify({'error': f'Failed to add member {member_id}: {e}', 'tempId': temp_id}), 500
                conn.commit()
                if added_members:
                    c.execute("SELECT emp_id, CONCAT(first_name, ' ', last_name) as full_name FROM Employee WHERE emp_id IN %s",
                              (tuple(added_members),))
                    member_names = {row['emp_id']: row['full_name'] for row in c.fetchall()}
                    for member_id in added_members:
                        emit_with_retry('group_updated', {
                            'group_id': str(group_id),
                            'action': 'member_added',
                            'member_id': member_id,
                            'member_name': member_names.get(member_id, 'Unknown'),
                            'timestamp': timestamp.strftime('%Y-%m-%d %H:%M:%S')
                        }, to=f"user:{member_id}", namespace='/group')
                    logger.info(f"Notified {len(added_members)} members about addition to group {group_id}")
                logger.info(f"Added {len(added_members)} members to group {group_id} by emp_id {emp_id}")
                return jsonify({'message': 'Members added successfully', 'tempId': temp_id}), 200
            elif request.method == 'DELETE':
                c.execute("SELECT emp_id FROM group_members WHERE group_id = %s AND emp_id IN %s", (group_id, tuple(member_ids)))
                valid_members = {row['emp_id'] for row in c.fetchall()}
                if not all(mid in valid_members for mid in member_ids):
                    invalid = list(set(member_ids) - valid_members)
                    logger.warning(f"Invalid or non-group member IDs: {invalid}")
                    conn.rollback()
                    return jsonify({'error': f'Invalid or non-group member IDs: {invalid}', 'tempId': temp_id}), 400
                if group['created_by_id'] in member_ids:
                    logger.warning(f"Attempt to remove group creator {group['created_by_id']} from group {group_id}")
                    conn.rollback()
                    return jsonify({'error': 'Cannot remove group creator', 'tempId': temp_id}), 403
                c.execute("DELETE FROM group_members WHERE group_id = %s AND emp_id IN %s", (group_id, tuple(member_ids)))
                removed_count = c.rowcount
                conn.commit()
                timestamp = datetime.now(IST)
                for member_id in member_ids:
                    emit_with_retry('group_updated', {
                        'group_id': str(group_id),
                        'action': 'member_removed',
                        'member_id': member_id,
                        'timestamp': timestamp.strftime('%Y-%m-%d %H:%M:%S')
                    }, to=f"user:{member_id}", namespace='/group')
                logger.info(f"Notified {removed_count} members about removal from group {group_id}")
                logger.info(f"Removed {removed_count} members from group {group_id} by emp_id {emp_id}")
                return jsonify({'message': 'Members removed successfully', 'tempId': temp_id}), 200
    except Error as e:
        logger.error(f"Database error in /groups/{group_id}/members: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, f"/groups/{group_id}/members")
        
@group_chat_bp.route('/groups/unread_counts', methods=['GET', 'OPTIONS'])
@jwt_required()
def get_group_unread_counts():
    if request.method == 'OPTIONS':
        response = jsonify({'status': 'ok'})
        response.headers.add('Access-Control-Allow-Origin', 'http://localhost:3000')
        response.headers.add('Access-Control-Allow-Methods', 'GET, OPTIONS')
        response.headers.add('Access-Control-Allow-Headers', 'Content-Type, Authorization')
        response.headers.add('Access-Control-Allow-Credentials', 'true')
        return response, 200

    emp_id = get_jwt_identity()
    temp_id = request.args.get('tempId')
    if not emp_id or not isinstance(emp_id, str):
        logger.warning(f"Invalid or expired JWT identity: {emp_id}")
        return jsonify({'error': 'Invalid or expired token', 'tempId': temp_id}), 401

    conn = get_group_chat_db_connection()
    if not conn:
        logger.error("Database connection failed in /groups/unread_counts")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500

    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()

        # Verify user existence
        c.execute("SELECT CONCAT(first_name, ' ', last_name) AS full_name FROM Employee WHERE emp_id = %s", (emp_id,))
        user = c.fetchone()
        if not user:
            logger.warning(f"User with emp_id {emp_id} not found")
            conn.rollback()
            return jsonify({'error': 'User not found', 'tempId': temp_id}), 403

        # Check table existence
        c.execute("SHOW TABLES LIKE %s", ('group_message_reads',))
        if not c.fetchone():
            logger.error("Table 'group_message_reads' does not exist")
            conn.rollback()
            return jsonify({'error': 'Database table "group_message_reads" not found', 'tempId': temp_id}), 500

        # Fetch group unread counts
        c.execute("""
            SELECT g.id AS group_id, g.name AS group_name, COUNT(*) AS unread_count
            FROM group_messages gm
            LEFT JOIN group_message_reads gmr ON gm.id = gmr.message_id AND gmr.emp_id = %s
            JOIN `groups` g ON gm.group_id = g.id
            WHERE gm.group_id IN (SELECT group_id FROM group_members WHERE emp_id = %s)
            AND gmr.message_id IS NULL AND gm.sender_id != %s
            GROUP BY gm.group_id, g.name
        """, (emp_id, emp_id, emp_id))
        group_counts = c.fetchall()

        unread_counts = {
            str(row['group_id']): {
                'name': row['group_name'],
                'unread_count': row['unread_count']
            } for row in group_counts
        }
        logger.debug(f"Retrieved group unread counts for emp_id {emp_id}: {unread_counts}")

        conn.commit()
        return jsonify({'unread_counts': unread_counts, 'tempId': temp_id}), 200
    except Error as e:
        logger.error(f"Database error in /groups/unread_counts: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, "/groups/unread_counts")

@group_chat_bp.route('/groups/<int:group_id>', methods=['GET', 'PUT'])
@jwt_required()
@group_member_required
def group_details(group_id):
    emp_id = get_jwt_identity()
    temp_id = request.get_json().get('tempId') if request.is_json else request.args.get('tempId')
    if not emp_id or not isinstance(emp_id, str):
        logger.warning(f"Invalid or expired JWT identity: {emp_id}")
        return jsonify({'error': 'Invalid or expired token', 'tempId': temp_id}), 401
    conn = get_group_chat_db_connection()
    if not conn:
        logger.error(f"Database connection failed in /groups/{group_id}")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500
    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()
        c.execute("""
            SELECT g.id, g.name, g.created_by_id, g.created_at,
                   CONCAT(e.first_name, ' ', e.last_name) AS created_by_name,
                   (SELECT COUNT(*) FROM group_members gm WHERE gm.group_id = g.id) AS member_count
            FROM `groups` g
            LEFT JOIN Employee e ON g.created_by_id = e.emp_id
            WHERE g.id = %s
        """, (group_id,))
        group = c.fetchone()
        if not group:
            logger.warning(f"Group {group_id} not found")
            conn.rollback()
            return jsonify({'error': 'Group not found', 'tempId': temp_id}), 404
        c.execute('SELECT user_role FROM Employee WHERE emp_id = %s', (emp_id,))
        user = c.fetchone()
        is_admin = user and user['user_role'].lower() == 'admin'
        is_creator = group['created_by_id'] == emp_id
        if request.method == 'GET':
            conn.commit()
            formatted_group = {
                'id': group['id'],
                'name': group['name'],
                'created_by_id': group['created_by_id'],
                'created_by_name': group['created_by_name'],
                'created_at': group['created_at'].astimezone(IST).strftime('%Y-%m-%d %H:%M:%S'),
                'member_count': group['member_count']
            }
            logger.info(f"Retrieved details for group {group_id} for emp_id {emp_id}")
            return jsonify({'group': formatted_group, 'tempId': temp_id}), 200
        elif request.method == 'PUT':
            if not (is_creator or is_admin):
                logger.warning(f"User {emp_id} is not authorized to update group {group_id}")
                conn.rollback()
                return jsonify({'error': 'Only group creator or admin can update group', 'tempId': temp_id}), 403
            data = request.get_json()
            new_name = data.get('name')
            if not new_name or not isinstance(new_name, str) or not new_name.strip():
                logger.warning("Invalid or missing group name")
                conn.rollback()
                return jsonify({'error': 'Group name is required and must be a non-empty string', 'tempId': temp_id}), 400
            c.execute("UPDATE `groups` SET name = %s WHERE id = %s", (new_name.strip(), group_id))
            conn.commit()
            c.execute("SELECT emp_id FROM group_members WHERE group_id = %s", (group_id,))
            members = [row['emp_id'] for row in c.fetchall()]
            timestamp = datetime.now(IST)
            for member_id in members:
                emit_with_retry('group_updated', {
                    'group_id': str(group_id),
                    'action': 'name_updated',
                    'new_name': new_name.strip(),
                    'timestamp': timestamp.strftime('%Y-%m-%d %H:%M:%S')
                }, to=f"user:{member_id}", namespace='/group')
            logger.info(f"Group {group_id} name updated to {new_name} by emp_id {emp_id}")
            return jsonify({'message': 'Group name updated successfully', 'tempId': temp_id}), 200
    except Error as e:
        logger.error(f"Database error in /groups/{group_id}: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, f"/groups/{group_id}")

@group_chat_bp.route('/groups/<int:group_id>/messages/<int:message_id>', methods=['GET'])
@jwt_required()
@group_member_required
def get_group_message(group_id, message_id):
    emp_id = get_jwt_identity()
    temp_id = request.args.get('tempId')
    if not emp_id or not isinstance(emp_id, str):
        logger.warning(f"Invalid or expired JWT identity: {emp_id}")
        return jsonify({'error': 'Invalid or expired token', 'tempId': temp_id}), 401
    conn = get_group_chat_db_connection()
    if not conn:
        logger.error(f"Database connection failed in /groups/{group_id}/messages/{message_id}")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500
    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()
        c.execute("SHOW TABLES LIKE %s", ('group_messages',))
        if not c.fetchone():
            logger.error("Table 'group_messages' does not exist")
            conn.rollback()
            return jsonify({'error': 'Database table "group_messages" not found', 'tempId': temp_id}), 500
        c.execute("""
            SELECT m.id, m.sender_id, m.message, m.timestamp, m.sentiment, m.sentiment_score, m.category, m.is_read,
                   m.file_type, m.file_name, CONCAT(e.first_name, ' ', e.last_name) as sender_name
            FROM group_messages m
            JOIN Employee e ON m.sender_id = e.emp_id
            WHERE m.group_id = %s AND m.id = %s
        """, (group_id, message_id))
        message = c.fetchone()
        if not message:
            logger.warning(f"Message {message_id} not found in group {group_id}")
            conn.rollback()
            return jsonify({'error': 'Message not found', 'tempId': temp_id}), 404
        conn.commit()
        msg = {
            'id': message['id'],
            'sender_id': message['sender_id'],
            'sender_name': message['sender_name'],
            'message': decrypt_message(message['message']) if message['message'] else None,
            'timestamp': message['timestamp'].astimezone(IST).strftime('%Y-%m-%d %H:%M:%S'),
            'sentiment': message['sentiment'],
            'sentiment_score': message['sentiment_score'],
            'category': message['category'],
            'is_read': message['is_read'],
            'file_type': message['file_type'],
            'file_name': message['file_name']
        }
        logger.debug(f"Retrieved message {message_id} for group {group_id}")
        return jsonify({'message': msg, 'tempId': temp_id}), 200
    except Error as e:
        logger.error(f"Database error in /groups/{group_id}/messages/{message_id}: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, f"/groups/{group_id}/messages/{message_id}")

@group_chat_bp.route('/groups/<int:group_id>/mark_read', methods=['POST', 'OPTIONS'])
@jwt_required()
def mark_group_messages_read(group_id):
    if request.method == 'OPTIONS':
        return jsonify({'status': 'ok'}), 200

    emp_id = str(get_jwt_identity())  # Ensure emp_id is a string
    logger.debug(f"Processing mark_read for group_id={group_id}, emp_id={emp_id}")

    # Handle JSON body safely
    temp_id = None
    if request.is_json:
        data = request.get_json(silent=True)
        temp_id = data.get('tempId') if data else None
    logger.debug(f"temp_id: {temp_id}")

    conn = get_group_chat_db_connection()
    if not conn:
        logger.error(f"Database connection failed in /groups/{group_id}/mark_read")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500

    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()

        # Verify group exists
        c.execute("SELECT id, name FROM `groups` WHERE id = %s", (group_id,))
        group = c.fetchone()
        if not group:
            logger.warning(f"Group {group_id} not found")
            conn.rollback()
            return jsonify({'error': 'Group not found', 'tempId': temp_id}), 404

        # Insert read receipts
        c.execute("""
            INSERT INTO group_message_reads (message_id, emp_id, read_at)
            SELECT m.id, %s, %s
            FROM group_messages m
            LEFT JOIN group_message_reads mr ON m.id = mr.message_id AND mr.emp_id = %s
            WHERE m.group_id = %s AND mr.message_id IS NULL AND m.sender_id != %s
        """, (emp_id, datetime.now(pytz.timezone('Asia/Kolkata')), emp_id, group_id, emp_id))
        updated = c.rowcount
        logger.debug(f"Inserted {updated} read receipts for group {group_id}")

        if updated > 0:
            # Update is_read status
            c.execute("""
                UPDATE group_messages m
                SET m.is_read = TRUE
                WHERE m.group_id = %s AND m.sender_id != %s
                AND NOT EXISTS (
                    SELECT 1 FROM group_members gm
                    WHERE gm.group_id = m.group_id
                    AND gm.emp_id != %s
                    AND NOT EXISTS (
                        SELECT 1 FROM group_message_reads mr
                        WHERE mr.message_id = m.id AND mr.emp_id = gm.emp_id
                    )
                )
            """, (group_id, emp_id, emp_id))
            is_read_updated = c.rowcount
            logger.debug(f"Updated is_read for {is_read_updated} messages")

            # Fetch read messages for Socket.IO
            c.execute('''
                SELECT id, sender_id, group_id, timestamp
                FROM group_messages
                WHERE group_id = %s AND is_read = TRUE
            ''', (group_id,))
            read_messages = [{
                'id': str(row['id']),
                'sender_id': row['sender_id'],
                'group_id': str(row['group_id']),
                'timestamp': row['timestamp'].astimezone(pytz.timezone('Asia/Kolkata')).isoformat()
            } for row in c.fetchall()]

            # Emit Socket.IO events
            for msg in read_messages:
                try:
                    emit_with_retry('group_message_read', msg, to=f"group:{group_id}", namespace='/group')
                except Exception as e:
                    logger.error(f"Socket.IO emit failed: {str(e)}")

            # Update unread counts
            now = time.time()
            unread_counts = get_unread_counts(emp_id)
            _unread_cache[emp_id] = {'counts': unread_counts, 'expires': now + 300}
            try:
                emit_with_retry('unread_counts', {'user_id': emp_id, 'counts': unread_counts}, to=f"user:{emp_id}", namespace='/')
            except Exception as e:
                logger.error(f"Socket.IO emit failed for unread_counts: {str(e)}")

            conn.commit()
        else:
            conn.rollback()
            logger.debug("No messages to mark as read")

        logger.info(f"Marked {updated} messages as read for group {group_id}, emp_id {emp_id}")
        return jsonify({'message': 'Messages marked as read', 'updated_count': updated, 'tempId': temp_id}), 200

    except pymysql.Error as e:
        logger.error(f"Database error in /groups/{group_id}/mark_read: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /groups/{group_id}/mark_read: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Unexpected error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, f"/groups/{group_id}/mark_read")

@group_chat_bp.route('/group_messages/<group_id>', methods=['GET', 'OPTIONS'])
@jwt_required()
def get_group_messages(group_id):
    if request.method == 'OPTIONS':
        response = jsonify({'status': 'ok'})
        response.headers.add('Access-Control-Allow-Origin', 'http://localhost:3000')
        response.headers.add('Access-Control-Allow-Methods', 'GET, OPTIONS')
        response.headers.add('Access-Control-Allow-Headers', 'Content-Type, Authorization')
        response.headers.add('Access-Control-Allow-Credentials', 'true')
        return response, 200

    emp_id = str(get_jwt_identity())
    temp_id = request.args.get('tempId')
    logger.debug(f"Fetching messages for group_id={group_id}, emp_id={emp_id}, temp_id={temp_id}")

    conn = get_group_chat_db_connection()
    if not conn:
        logger.error(f"Database connection failed in /group_messages/{group_id}")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500

    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()

        # Verify group exists
        c.execute("SELECT id, name FROM `groups` WHERE id = %s", (group_id,))
        group = c.fetchone()
        if not group:
            logger.warning(f"Group {group_id} not found")
            conn.rollback()
            return jsonify({'error': 'Group not found', 'tempId': temp_id}), 404

        # Fetch messages
        limit = request.args.get('limit', 50, type=int)
        offset = request.args.get('offset', 0, type=int)
        c.execute("""
            SELECT m.id, m.sender_id, m.message, m.timestamp, m.sentiment, m.sentiment_score,
                   m.category, m.is_read, m.file_type, m.file_name,
                   CONCAT(e.first_name, ' ', e.last_name) AS sender_name
            FROM group_messages m
            JOIN Employee e ON m.sender_id = e.emp_id
            WHERE m.group_id = %s
            ORDER BY m.timestamp DESC
            LIMIT %s OFFSET %s
        """, (group_id, limit, offset))
        messages = []
        for row in c.fetchall():
            try:
                decrypted_message = decrypt_message(row['message']) if row['message'] else None
                messages.append({
                    'id': str(row['id']),
                    'sender_id': row['sender_id'],
                    'sender_name': row['sender_name'],
                    'message': decrypted_message,
                    'timestamp': row['timestamp'].astimezone(pytz.timezone('Asia/Kolkata')).isoformat(),
                    'sentiment': row['sentiment'],
                    'sentiment_score': row['sentiment_score'],
                    'category': row['category'],
                    'is_read': row['is_read'],
                    'file_type': row['file_type'],
                    'file_name': row['file_name']
                })
            except Exception as e:
                logger.error(f"Failed to process message ID {row['id']}: {str(e)}", exc_info=True)
                continue

        # Mark messages as read
        c.execute("""
            INSERT INTO group_message_reads (message_id, emp_id, read_at)
            SELECT m.id, %s, %s
            FROM group_messages m
            LEFT JOIN group_message_reads mr ON m.id = mr.message_id AND mr.emp_id = %s
            WHERE m.group_id = %s AND mr.message_id IS NULL AND m.sender_id != %s
        """, (emp_id, datetime.now(pytz.timezone('Asia/Kolkata')), emp_id, group_id, emp_id))
        updated = c.rowcount
        logger.debug(f"Inserted {updated} read receipts for group {group_id}")

        if updated > 0:
            c.execute("""
                UPDATE group_messages m
                SET m.is_read = TRUE
                WHERE m.group_id = %s AND m.sender_id != %s
                AND NOT EXISTS (
                    SELECT 1 FROM group_members gm
                    WHERE gm.group_id = m.group_id
                    AND gm.emp_id != %s
                    AND NOT EXISTS (
                        SELECT 1 FROM group_message_reads mr
                        WHERE mr.message_id = m.id AND mr.emp_id = gm.emp_id
                    )
                )
            """, (group_id, emp_id, emp_id))
            conn.commit()

            # Update unread counts
            now = time.time()
            unread_counts = get_unread_counts(emp_id)
            _unread_cache[emp_id] = {'counts': unread_counts, 'expires': now + 300}
            try:
                emit_with_retry('unread_counts', {'user_id': emp_id, 'counts': unread_counts}, room=f"user:{emp_id}", namespace='/')
            except Exception as e:
                logger.error(f"Socket.IO emit failed for unread_counts: {str(e)}", exc_info=True)

            # Emit read messages
            c.execute('''
                SELECT id, sender_id, group_id, timestamp
                FROM group_messages
                WHERE group_id = %s AND is_read = TRUE
            ''', (group_id,))
            read_messages = [{
                'id': str(row['id']),
                'sender_id': row['sender_id'],
                'group_id': str(row['group_id']),
                'timestamp': row['timestamp'].astimezone(pytz.timezone('Asia/Kolkata')).isoformat()
            } for row in c.fetchall()]
            for msg in read_messages:
                try:
                    emit_with_retry('group_message_read', msg, room=f"group:{group_id}", namespace='/group')
                except Exception as e:
                    logger.error(f"Socket.IO emit failed for group_message_read: {str(e)}", exc_info=True)
        else:
            conn.rollback()

        logger.debug(f"Retrieved {len(messages)} messages for group {group_id}")
        return jsonify({'messages': messages, 'tempId': temp_id}), 200

    except pymysql.Error as e:
        logger.error(f"Database error in /group_messages/{group_id}: {str(e)}", exc_info=True)
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /group_messages/{group_id}: {str(e)}", exc_info=True)
        conn.rollback()
        return jsonify({'error': f'Unexpected error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, f"/group_messages/{group_id}")
                
@group_chat_bp.route('/groups/<int:group_id>/unread_count', methods=['GET'])
@jwt_required()
@group_member_required
def get_group_unread_count(group_id):
    emp_id = get_jwt_identity()
    temp_id = request.args.get('tempId')
    if not emp_id or not isinstance(emp_id, str):
        logger.warning(f"Invalid or expired JWT identity: {emp_id}")
        return jsonify({'error': 'Invalid or expired token', 'tempId': temp_id}), 401
    conn = get_group_chat_db_connection()
    if not conn:
        logger.error(f"Database connection failed in /groups/{group_id}/unread_count")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500
    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()
        c.execute("SHOW TABLES LIKE %s", ('groups',))
        if not c.fetchone():
            logger.error("Table 'groups' does not exist")
            conn.rollback()
            return jsonify({'error': 'Database table "groups" not found', 'tempId': temp_id}), 500
        c.execute('SELECT id, name FROM `groups` WHERE id = %s', (group_id,))
        group = c.fetchone()
        if not group:
            logger.warning(f"Group {group_id} not found")
            conn.rollback()
            return jsonify({'error': 'Group not found', 'tempId': temp_id}), 404
        c.execute("SHOW TABLES LIKE %s", ('group_message_reads',))
        if not c.fetchone():
            logger.error("Table 'group_message_reads' does not exist")
            conn.rollback()
            return jsonify({'error': 'Database table "group_message_reads" not found', 'tempId': temp_id}), 500
        c.execute("""
            SELECT COUNT(*) as unread_count
            FROM group_messages m
            LEFT JOIN group_message_reads mr ON m.id = mr.message_id AND mr.emp_id = %s
            WHERE m.group_id = %s AND mr.message_id IS NULL AND m.sender_id != %s
        """, (emp_id, group_id, emp_id))
        unread_count = c.fetchone()['unread_count']
        conn.commit()
        logger.debug(f"Unread count for group {group_id}, emp_id {emp_id}: {unread_count}")
        return jsonify({'group_id': group_id, 'group_name': group['name'], 'unread_count': unread_count, 'tempId': temp_id}), 200
    except Error as e:
        logger.error(f"Database error in /groups/{group_id}/unread_count: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, f"/groups/{group_id}/unread_count")

@group_chat_bp.route('/groups/<int:group_id>/fileupload', methods=['POST'])
@jwt_required()
@group_member_required
def upload_group_file(group_id):
    emp_id = get_jwt_identity()
    temp_id = request.form.get('tempId')
    if not emp_id or not isinstance(emp_id, str):
        logger.warning(f"Invalid or expired JWT identity: {emp_id}")
        return jsonify({'error': 'Invalid or expired token', 'tempId': temp_id}), 401
    if 'file' not in request.files or not request.files['file'].filename:
        logger.warning("No file provided in upload")
        return jsonify({'error': 'No file provided', 'tempId': temp_id}), 400
    file = request.files['file']
    file.seek(0, os.SEEK_END)
    file_size = file.tell()
    if file_size > MAX_FILE_SIZE:
        logger.warning(f"File size {file_size} exceeds maximum allowed {MAX_FILE_SIZE}")
        return jsonify({'error': f'File size exceeds maximum allowed ({MAX_FILE_SIZE/1024/1024}MB)', 'tempId': temp_id}), 400
    file.seek(0)
    mime = Magic(mime=True)
    file_data = file.read()
    mime_type = mime.from_buffer(file_data)
    file.seek(0)
    if mime_type not in ALLOWED_FILE_TYPES:
        logger.warning(f"Invalid file type {mime_type} uploaded by emp_id {emp_id} for group {group_id}")
        return jsonify({'error': f'Invalid file type. Allowed types: {", ".join(ALLOWED_FILE_TYPES.values())}', 'tempId': temp_id}), 400
    file_name = secure_filename(file.filename)
    file_type = ALLOWED_FILE_TYPES[mime_type]
    conn = get_group_chat_db_connection()
    if not conn:
        logger.error(f"Database connection failed in /groups/{group_id}/fileupload")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500
    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()
        c.execute('SELECT id, name FROM `groups` WHERE id = %s', (group_id,))
        group = c.fetchone()
        if not group:
            logger.warning(f"Group {group_id} not found")
            conn.rollback()
            return jsonify({'error': 'Group not found', 'tempId': temp_id}), 404
        c.execute('SELECT first_name, last_name FROM Employee WHERE emp_id = %s', (emp_id,))
        user = c.fetchone()
        if not user:
            logger.warning(f"User not found for emp_id {emp_id}")
            conn.rollback()
            return jsonify({'error': 'User not found', 'tempId': temp_id}), 403
        username = f"{user['first_name']} {user['last_name']}".strip() or "Unknown User"
        message = f"File: {file_name}"
        
        # Encrypt message
        try:
            encrypted_message = encrypt_message(message)
            if encrypted_message is None:
                logger.error(f"Encryption failed for message: {message}")
                conn.rollback()
                return jsonify({'error': 'Failed to encrypt message', 'tempId': temp_id}), 500
        except Exception as e:
            logger.error(f"Encryption error: {str(e)}", exc_info=True)
            conn.rollback()
            return jsonify({'error': f'Encryption error: {str(e)}', 'tempId': temp_id}), 500

        # Analyze sentiment and categorize
        try:
            sentiment, sentiment_score = analyze_sentiment(message)
        except Exception as e:
            logger.error(f"Sentiment analysis failed for message: {message}, error: {str(e)}", exc_info=True)
            sentiment, sentiment_score = None, 0.0
        try:
            category = categorize_message(message)
        except Exception as e:
            logger.error(f"Message categorization failed for message: {message}, error: {str(e)}", exc_info=True)
            category = None

        timestamp = datetime.now(IST)
        c.execute("""
            INSERT INTO group_messages (sender_id, group_id, message, timestamp, sentiment, sentiment_score, category, is_read, file_data, file_type, file_name)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (
            emp_id,
            group_id,
            encrypted_message,
            timestamp,
            sentiment,
            sentiment_score,
            category,
            False,
            file_data,
            file_type,
            file_name
        ))
        message_id = c.lastrowid
        c.execute("INSERT INTO group_message_reads (message_id, emp_id, read_at) VALUES (%s, %s, %s)",
                  (message_id, emp_id, timestamp))
        conn.commit()
        msg = {
            'id': str(message_id),
            'sender_id': emp_id,
            'sender_name': username,
            'group_id': str(group_id),
            'group_name': group['name'],
            'message': message,
            'timestamp': timestamp.isoformat(),
            'sentiment': sentiment,
            'sentiment_score': sentiment_score,
            'category': category,
            'is_read': False,
            'file_type': file_type,
            'file_name': file_name,
            'tempId': temp_id
        }
        c.execute('SELECT emp_id FROM group_members WHERE group_id = %s AND emp_id != %s', (group_id, emp_id))
        members = [row['emp_id'] for row in c.fetchall()]
        now = time.time()
        for member_id in members:
            if member_id in _unread_cache and _unread_cache[member_id].get('expires', 0) > now:
                unread_counts = _unread_cache[member_id]['counts']
            else:
                unread_counts = get_unread_counts(member_id)
                _unread_cache[member_id] = {'counts': unread_counts, 'expires': now + 300}
            try:
                emit_with_retry('unread_counts', {'user_id': member_id, 'counts': unread_counts}, room=f"user:{member_id}", namespace='/')
            except Exception as e:
                logger.error(f"Socket.IO emit failed for unread_counts: {str(e)}", exc_info=True)
        try:
            emit_with_retry('group_message', msg, room=f"group:{group_id}", namespace='/group')
            emit_with_retry('group_updated', {
                'group_id': str(group_id),
                'latest_message': msg,
                'timestamp': timestamp.isoformat()
            }, room=f"group:{group_id}", namespace='/group')
        except Exception as e:
            logger.error(f"Socket.IO emit failed: {str(e)}", exc_info=True)
        logger.info(f"File {file_name} (type: {file_type}, size: {file_size} bytes) uploaded by emp_id {emp_id} to group {group_id}, message_id {message_id}")
        return jsonify({'message': 'File uploaded', 'id': str(message_id), 'tempId': temp_id}), 200
    except pymysql.Error as e:
        logger.error(f"Database error in /groups/{group_id}/fileupload: {str(e)}", exc_info=True)
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /groups/{group_id}/fileupload: {str(e)}", exc_info=True)
        conn.rollback()
        return jsonify({'error': f'Unexpected error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, f"/groups/{group_id}/fileupload")
        
@group_chat_bp.route('/groups/file/<int:message_id>', methods=['GET'])
@jwt_required()
def serve_group_file(message_id):
    emp_id = get_jwt_identity()
    temp_id = request.args.get('tempId')
    if not emp_id or not isinstance(emp_id, str):
        logger.warning(f"Invalid or expired JWT identity: {emp_id}")
        return jsonify({'error': 'Invalid or expired token', 'tempId': temp_id}), 401
    conn = get_group_chat_db_connection()
    if not conn:
        logger.error(f"Database connection failed in /groups/file/{message_id}")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500
    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()
        c.execute("SHOW TABLES LIKE %s", ('group_messages',))
        if not c.fetchone():
            logger.error("Table 'group_messages' does not exist")
            conn.rollback()
            return jsonify({'error': 'Database table "group_messages" not found', 'tempId': temp_id}), 500
        c.execute("""
            SELECT m.sender_id, m.group_id, m.file_data, m.file_type, m.file_name
            FROM group_messages m
            WHERE m.id = %s AND m.file_data IS NOT NULL
        """, (message_id,))
        message = c.fetchone()
        if not message:
            logger.warning(f"No file found for message_id: {message_id}")
            conn.rollback()
            return jsonify({'error': 'File not found in database', 'tempId': temp_id}), 404
        c.execute('SELECT emp_id FROM group_members WHERE group_id = %s AND emp_id = %s', (message['group_id'], emp_id))
        if not c.fetchone() and message['sender_id'] != emp_id:
            logger.warning(f"User {emp_id} not authorized for file: {message_id}")
            conn.rollback()
            return jsonify({'error': 'Not authorized to access this file', 'tempId': temp_id}), 403
        file_data = message['file_data']
        file_type = message['file_type'] if message['file_type'] in ALLOWED_FILE_TYPES else 'application/octet-stream'
        file_name = message['file_name'] or 'downloaded_file'
        conn.commit()
        logger.debug(f"Serving file for message_id {message_id} to user {emp_id}")
        return send_file(
            io.BytesIO(file_data),
            mimetype=file_type,
            as_attachment=True,
            download_name=file_name
        )
    except Error as e:
        logger.error(f"Database error in /groups/file/{message_id}: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, f"/groups/file/{message_id}")

@group_chat_bp.route('/groups/<int:group_id>/send_message', methods=['POST', 'OPTIONS'])
@jwt_required()
def send_group_message(group_id):
    if request.method == 'OPTIONS':
        return jsonify({'status': 'ok'}), 200

    emp_id = get_jwt_identity()
    if not emp_id or not isinstance(emp_id, str):
        logger.warning(f"Invalid or expired JWT identity: {emp_id}")
        return jsonify({'error': 'Invalid or expired token', 'tempId': request.get_json().get('tempId')}), 401

    if not request.is_json:
        logger.warning("Request body must be JSON")
        return jsonify({'error': 'Request body must be JSON', 'tempId': request.get_json().get('tempId')}), 400

    data = request.get_json()
    message = data.get('message')
    temp_id = data.get('tempId')
    if not message or not isinstance(message, str) or not message.strip():
        logger.warning("Invalid or missing message content")
        return jsonify({'error': 'Message content is required', 'tempId': temp_id}), 400
    if not temp_id:
        logger.warning("Missing tempId")
        return jsonify({'error': 'tempId is required', 'tempId': temp_id}), 400
    if len(message) > 1000:
        logger.warning("Message exceeds maximum length")
        return jsonify({'error': 'Message exceeds maximum length of 1000 characters', 'tempId': temp_id}), 400

    conn = get_group_chat_db_connection()
    if not conn:
        logger.error(f"Database connection failed in /groups/{group_id}/send_message")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500

    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()

        c.execute('SELECT first_name, last_name FROM Employee WHERE emp_id = %s', (emp_id,))
        user = c.fetchone()
        if not user:
            logger.warning(f"User not found for emp_id {emp_id}")
            conn.rollback()
            return jsonify({'error': 'User not found', 'tempId': temp_id}), 403
        username = f"{user['first_name']} {user['last_name']}".strip() or "Unknown User"

        c.execute('SELECT id, name FROM `groups` WHERE id = %s', (group_id,))
        group = c.fetchone()
        if not group:
            logger.warning(f"Group {group_id} not found")
            conn.rollback()
            return jsonify({'error': 'Group not found', 'tempId': temp_id}), 404

        c.execute('SELECT emp_id FROM group_members WHERE group_id = %s AND emp_id = %s', (group_id, emp_id))
        if not c.fetchone():
            logger.warning(f"User {emp_id} is not a member of group {group_id}")
            conn.rollback()
            return jsonify({'error': 'User is not a member of this group', 'tempId': temp_id}), 403

        c.execute("SHOW TABLES LIKE %s", ('group_messages',))
        if not c.fetchone():
            logger.error("Table 'group_messages' does not exist")
            conn.rollback()
            return jsonify({'error': 'Database table "group_messages" not found', 'tempId': temp_id}), 500

        encrypted_message = encrypt_message(message)
        sentiment, sentiment_score = analyze_sentiment(message)
        category = categorize_message(message)
        timestamp = datetime.now(IST)

        c.execute("""
            INSERT INTO group_messages (sender_id, group_id, message, timestamp, sentiment, sentiment_score, category, is_read)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """, (emp_id, group_id, encrypted_message, timestamp, sentiment, sentiment_score, category, False))
        message_id = c.lastrowid

        c.execute("INSERT INTO group_message_reads (message_id, emp_id, read_at) VALUES (%s, %s, %s)",
                  (message_id, emp_id, timestamp))

        conn.commit()

        msg = {
            'id': str(message_id),
            'sender_id': emp_id,
            'sender_name': username,
            'group_id': str(group_id),
            'group_name': group['name'],
            'message': message,
            'timestamp': timestamp.isoformat(),
            'sentiment': sentiment,
            'sentiment_score': sentiment_score,
            'category': category,
            'is_read': False,
            'file_type': None,
            'file_name': None,
            'tempId': temp_id
        }

        now = time.time()
        c.execute('SELECT emp_id FROM group_members WHERE group_id = %s AND emp_id != %s', (group_id, emp_id))
        members = [row['emp_id'] for row in c.fetchall()]
        for member_id in members:
            unread_counts = get_unread_counts(member_id)
            _unread_cache[member_id] = {'counts': unread_counts, 'expires': now + 300}
            emit_with_retry('unread_counts', {
                'user_id': member_id,
                'counts': unread_counts
            }, room=f"user:{member_id}", namespace='/')

        emit_with_retry('group_message', msg, room=f"group:{group_id}", namespace='/group')

        logger.info(f"Message {message_id} sent by emp_id {emp_id} to group {group_id}")
        return jsonify({'message_id': str(message_id), 'tempId': temp_id}), 201
    except pymysql.Error as e:
        logger.error(f"Database error in /groups/{group_id}/send_message: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, f"/groups/{group_id}/send_message")