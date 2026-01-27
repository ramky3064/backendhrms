import time
import pandas as pd
from flask import Blueprint, request, jsonify, current_app, send_file
from flask_socketio import disconnect, emit, join_room 
from flask_cors import CORS, cross_origin
import pymysql
from pymysql import Error, OperationalError, ProgrammingError
from flask_jwt_extended import jwt_required, get_jwt_identity
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import spacy
import nltk
from datetime import datetime
import pytz
from nltk.sentiment.vader import SentimentIntensityAnalyzer
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
import base64
import io
import os
from werkzeug.utils import secure_filename
import pymysql.cursors


# Set up logging
log_dir = Path('logs')
log_dir.mkdir(exist_ok=True)
log_file = log_dir / 'hrms_chat.log'
handler = RotatingFileHandler(log_file, maxBytes=5*1024*1024, backupCount=3)
handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s: %(message)s'))
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)
logger.addHandler(handler)
console_handler = logging.StreamHandler()
console_handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s: %(message)s'))
logger.addHandler(console_handler)

# Create blueprint
chat_bp = Blueprint('chat', __name__)

# Initialize CORS
CORS(chat_bp, resources={
    r"/.*": {
        "origins": ["http://localhost:3000"],
        "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        "allow_headers": ["Content-Type", "Authorization"],
        "supports_credentials": True,
        "expose_headers": ["Authorization"]
    }
})

# Maximum file size
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB
ALLOWED_FILE_TYPES = {'image/jpeg', 'image/png', 'application/pdf', 'text/plain'}

# Initialize NLTK and Spacy
nltk.download('vader_lexicon', quiet=True)
nlp = spacy.load('en_core_web_sm', disable=['parser', 'ner'])
sid = SentimentIntensityAnalyzer()

# Timezone Configuration
IST = pytz.timezone('Asia/Kolkata')

# Custom Spacy component
@spacy.language.Language.component("custom_categorizer")
def custom_categorizer(doc):
    text = doc.text.lower()
    if any(word in text for word in ['urgent', 'emergency', 'asap']):
        doc._.category = 'urgent'
    elif text.strip().endswith('?'):
        doc._.category = 'question'
    elif any(word in text for word in ['thank', 'thanks', 'hi', 'hello', 'greetings']):
        doc._.category = 'greeting'
    else:
        doc._.category = 'general'
    return doc

spacy.tokens.Doc.set_extension('category', default=None, force=True)
nlp.add_pipe("custom_categorizer", last=True)

def _safe_close_conn(conn, route_path="<unknown_route>"):
    """Safely close the database connection."""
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

# Encryption setup
def generate_key():
    salt = b"noneed@123"
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=100000,
    )
    key = base64.urlsafe_b64encode(kdf.derive(b"namsthey@12345"))
    return Fernet(key)

cipher_suite = generate_key()

def encrypt_message(message):
    if not message:
        logger.debug("No message content to encrypt")
        return None
    try:
        return cipher_suite.encrypt(message.encode()).decode()
    except Exception as e:
        logger.error(f"Encryption failed for message: {message}, error: {str(e)}", exc_info=True)
        return None

def decrypt_message(encrypted_message):
    try:
        return cipher_suite.decrypt(encrypted_message.encode()).decode()
    except Exception as e:
        logger.error(f"Decryption error: {str(e)}")
        return encrypted_message

def analyze_sentiment(message):
    try:
        scores = sid.polarity_scores(message)
        sentiment = 'positive' if scores['compound'] >= 0.05 else 'negative' if scores['compound'] <= -0.05 else 'neutral'
        return sentiment, scores['compound']
    except Exception as e:
        logger.error(f"Sentiment analysis error: {str(e)}")
        return 'neutral', 0.0

def categorize_message(message):
    try:
        doc = nlp(message)
        return doc._.category
    except Exception as e:
        logger.error(f"Message categorization error: {str(e)}")
        return 'general'

# Database connection for chat module
def get_chat_db_connection(retries=3, delay=2):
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
            logger.debug("Chat database connection established")
            return conn
        except Error as e:
            logger.error(f"Chat database connection error (attempt {attempt+1}/{retries}): {str(e)}")
            if attempt < retries - 1:
                time.sleep(delay)
    logger.error("Failed to establish chat database connection after retries")
    return None

def get_initialize_db_connection(retries=3, delay=2):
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
            logger.debug("Chat database connection established")
            return conn
        except Error as e:
            logger.error(f"Chat database connection error (attempt {attempt+1}/{retries}): {str(e)}")
            if attempt < retries - 1:
                time.sleep(delay)
    logger.error("Failed to establish chat database connection after retries")
    return None

@chat_bp.route('/initialize', methods=['GET', 'OPTIONS'])
@jwt_required()
def initialize():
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

    conn = get_initialize_db_connection()
    if not conn:
        logger.error("Database connection failed in /initialize")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500

    try:
        cursor = conn.cursor(pymysql.cursors.DictCursor)
        # Check required tables
        for table in REQUIRED_TABLES:
            cursor.execute(f"SHOW TABLES LIKE %s", (table,))
            if not cursor.fetchone():
                logger.error(f"Table '{table}' does not exist")
                return jsonify({'error': f'Database table "{table}" not found', 'tempId': temp_id}), 500

        # Fetch current user details
        cursor.execute("""
            SELECT emp_id, first_name, last_name, user_role, designation
            FROM Employee
            WHERE emp_id = %s
        """, (emp_id,))
        current_user = cursor.fetchone()
        if not current_user:
            logger.warning(f"User not found: {emp_id}")
            return jsonify({'error': 'User not found', 'tempId': temp_id}), 404

        # Fetch all users
        cursor.execute("""
            SELECT emp_id, first_name, last_name, designation
            FROM Employee
            WHERE emp_id != %s
        """, (emp_id,))
        users = cursor.fetchall()

        # Fetch groups
        cursor.execute("""
            SELECT g.id, g.name, g.created_by_id, g.created_at
            FROM `groups` g
            JOIN group_members gm ON g.id = gm.group_id
            WHERE gm.emp_id = %s
        """, (emp_id,))
        groups = cursor.fetchall()

        # Fetch unread counts
        unread_counts = get_unread_counts(emp_id)

        # Fetch latest messages (direct, group, and broadcast)
        latest_messages = {
            "direct": {},
            "groups": {}
        }

        # Direct messages
        cursor.execute("""
            SELECT m.id, m.sender_id, m.receiver_id, m.message, m.timestamp, m.file_name, m.file_type,
                   CONCAT(e1.first_name, ' ', e1.last_name) AS sender_name,
                   CONCAT(e2.first_name, ' ', e2.last_name) AS receiver_name
            FROM messages m
            LEFT JOIN Employee e1 ON m.sender_id = e1.emp_id
            LEFT JOIN Employee e2 ON m.receiver_id = e2.emp_id
            WHERE (m.sender_id = %s OR m.receiver_id = %s) AND m.group_id IS NULL
            AND m.id IN (
                SELECT MAX(id)
                FROM messages
                WHERE (sender_id = %s OR receiver_id = %s) AND group_id IS NULL
                GROUP BY LEAST(sender_id, receiver_id), GREATEST(sender_id, receiver_id)
            )
            ORDER BY m.timestamp DESC
        """, (emp_id, emp_id, emp_id, emp_id))
        direct_messages = cursor.fetchall()

        for msg in direct_messages:
            chat_id = msg["receiver_id"] if msg["sender_id"] == emp_id else msg["sender_id"]
            latest_messages["direct"][chat_id] = {
                "message": decrypt_message(msg["message"]) if msg["message"] else None,
                "file_name": msg["file_name"],
                "file_type": msg["file_type"],
                "timestamp": msg["timestamp"].astimezone(pytz.timezone('Asia/Kolkata')).isoformat()
            }

        # Group messages
        cursor.execute("""
            SELECT gm.id, gm.sender_id, gm.group_id, gm.message, gm.timestamp, gm.file_name, gm.file_type,
                   CONCAT(e.first_name, ' ', e.last_name) AS sender_name,
                   g.name AS group_name
            FROM group_messages gm
            LEFT JOIN Employee e ON gm.sender_id = e.emp_id
            LEFT JOIN `groups` g ON gm.group_id = g.id
            WHERE gm.group_id IN (
                SELECT group_id FROM group_members WHERE emp_id = %s
            )
            AND gm.id IN (
                SELECT MAX(id)
                FROM group_messages
                WHERE group_id IN (
                    SELECT group_id FROM group_members WHERE emp_id = %s
                )
                GROUP BY group_id
            )
            ORDER BY gm.timestamp DESC
        """, (emp_id, emp_id))
        group_messages = cursor.fetchall()

        for msg in group_messages:
            latest_messages["groups"][str(msg['group_id'])] = {  # String group_id for consistency
                "message": decrypt_message(msg["message"]) if msg["message"] else None,
                "file_name": msg["file_name"],
                "file_type": msg["file_type"],
                "timestamp": msg["timestamp"].astimezone(pytz.timezone('Asia/Kolkata')).isoformat()
            }

        # Broadcast messages (for admins)
        if current_user.get("user_role", "").lower() == "admin":
            cursor.execute("""
                SELECT m.id, m.sender_id, m.message, m.timestamp, m.file_name, m.file_type,
                       CONCAT(e.first_name, ' ', e.last_name) AS sender_name
                FROM messages m
                LEFT JOIN Employee e ON m.sender_id = e.emp_id
                WHERE m.receiver_id IS NULL AND m.group_id IS NULL
                AND m.id IN (
                    SELECT MAX(id)
                    FROM messages
                    WHERE receiver_id IS NULL AND group_id IS NULL
                )
                ORDER BY m.timestamp DESC
            """)
            broadcast_message = cursor.fetchone()
            if broadcast_message:
                latest_messages["direct"]["broadcast"] = {
                    "message": decrypt_message(broadcast_message["message"]) if broadcast_message["message"] else None,
                    "file_name": broadcast_message["file_name"],
                    "file_type": broadcast_message["file_type"],
                    "timestamp": broadcast_message["timestamp"].astimezone(pytz.timezone('Asia/Kolkata')).isoformat()
                }

        logger.info(f"Initialized data for user {emp_id}")
        return jsonify({
            "current_user": {
                "emp_id": current_user["emp_id"],
                "full_name": f"{current_user['first_name']} {current_user['last_name']}",
                "role": current_user["user_role"],
                "designation": current_user.get("designation", "No designation")
            },
            "users": [
                {
                    "emp_id": user["emp_id"],
                    "first_name": user["first_name"],
                    "last_name": user["last_name"],
                    "designation": user.get("designation", "No designation")
                } for user in users
            ],
            "groups": [
                {
                    "id": str(group["id"]),  # String for frontend consistency
                    "name": group["name"],
                    "created_by_id": group["created_by_id"],
                    "created_at": group["created_at"].astimezone(pytz.timezone('Asia/Kolkata')).isoformat()
                } for group in groups
            ],
            "unread_counts": unread_counts,
            "latest_messages": latest_messages,
            "tempId": temp_id
        }), 200

    except Error as e:
        logger.error(f"Database error in /initialize: {str(e)}")
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, "/initialize")

# Unread count cache
_unread_cache = {}

# Required tables
REQUIRED_TABLES = ['messages', 'message_reads', 'Employee']

def check_required_tables():
    conn = get_chat_db_connection()
    if not conn:
        logger.error("Failed to connect to database during table check")
        raise RuntimeError("Database connection failed")
    try:
        c = conn.cursor()
        for table in REQUIRED_TABLES:
            c.execute("SHOW TABLES LIKE %s", (table,))
            if not c.fetchone():
                logger.error(f"Required table '{table}' does not exist")
                raise RuntimeError(f"Database table '{table}' not found")
    finally:
        _safe_close_conn(conn, "check_required_tables")



def init_chat(app, socketio_instance):
    global socketio
    socketio = socketio_instance
    with app.app_context():
        check_required_tables()
    logger.info("Direct chat module initialized (/ namespace)")

    # Register SocketIO event handlers for direct chat
    register_direct_chat_handlers()

def register_direct_chat_handlers():
    """Register SocketIO event handlers for direct chat in the / namespace."""

    @socketio.on('connect', namespace='/')
    def handle_connect(auth):
        logger.debug(f"🔌 CONNECT ATTEMPT TO '/' with SID={request.sid}, auth={auth}")
        from flask_jwt_extended import decode_token

        if not auth or 'token' not in auth:
            logger.warning("Missing JWT token in direct chat connect.")
            emit('error', {'error': 'Authentication required'}, to=request.sid, namespace='/')
            return False

        try:
            token = auth['token']
            decoded_token = decode_token(token)
            emp_id = decoded_token.get('sub')

            if not emp_id or not isinstance(emp_id, str):
                logger.warning("Invalid JWT token or missing emp_id.")
                emit('error', {'error': 'Invalid or expired token'}, to=request.sid, namespace='/')
                return False

            join_room(f"user:{emp_id}", namespace='/')
            logger.info(f"[Direct Chat] User {emp_id} joined room user:{emp_id}")
            emit('connected', {'emp_id': emp_id}, to=request.sid, namespace='/')

        except Exception as e:
            logger.error(f"[Direct Chat] Connection error: {str(e)}")
            emit('error', {'error': 'Connection failed'}, to=request.sid, namespace='/')
            return False


    @socketio.on('join', namespace='/')
    @jwt_required()
    def on_join(data):
        logger.debug(f"Handling join event for / namespace with data: {data}")
        emp_id = get_jwt_identity()
        temp_id = data.get('tempId')
        if not emp_id or not isinstance(emp_id, str):
            logger.warning(f"Invalid or expired JWT identity: {emp_id}")
            socketio.emit('error', {'error': 'Invalid or expired token', 'tempId': temp_id}, namespace='/', room=request.sid)
            return

        conn = get_chat_db_connection()
        if not conn:
            logger.error("Database connection failed in join event")
            socketio.emit('error', {'error': 'Database connection failed', 'tempId': temp_id}, namespace='/', room=request.sid)
            return

        try:
            c = conn.cursor(cursor=pymysql.cursors.DictCursor)
            conn.begin()
            c.execute('SELECT first_name, last_name FROM Employee WHERE emp_id = %s', (emp_id,))
            user = c.fetchone()
            if not user:
                logger.warning(f"User not found for emp_id: {emp_id}")
                socketio.emit('error', {'error': 'User not found', 'tempId': temp_id}, namespace='/', room=request.sid)
                conn.rollback()
                return

            receiver_id = data.get('receiver_id')
            if not receiver_id or not isinstance(receiver_id, str) or not receiver_id.strip():
                logger.warning("Receiver_id not provided or invalid")
                socketio.emit('error', {'error': 'Receiver_id required', 'tempId': temp_id}, namespace='/', room=request.sid)
                conn.rollback()
                return

            if receiver_id != 'broadcast':
                c.execute('SELECT emp_id FROM Employee WHERE emp_id = %s', (receiver_id,))
                if not c.fetchone():
                    logger.warning(f"Receiver {receiver_id} not found")
                    socketio.emit('error', {'error': 'Receiver not found', 'tempId': temp_id}, namespace='/', room=request.sid)
                    conn.rollback()
                    return

            c.execute("SHOW TABLES LIKE %s", ('message_reads',))
            if not c.fetchone():
                logger.error("Table 'message_reads' does not exist")
                socketio.emit('error', {'error': 'Database table "message_reads" not found', 'tempId': temp_id}, namespace='/', room=request.sid)
                conn.rollback()
                return

            room = (f"chat:{min(emp_id, receiver_id)}:{max(emp_id, receiver_id)}"
                    if receiver_id != 'broadcast' else f"user:{emp_id}")
            messages = fetch_messages(c, emp_id, target_id=receiver_id)

            if receiver_id != 'broadcast':
                c.execute('''
                    INSERT INTO message_reads (message_id, emp_id, read_at)
                    SELECT m.id, %s, %s
                    FROM messages m
                    LEFT JOIN message_reads mr ON m.id = mr.message_id AND mr.emp_id = %s
                    WHERE m.receiver_id = %s AND m.sender_id = %s AND m.group_id IS NULL AND mr.message_id IS NULL
                ''', (emp_id, datetime.now(IST), emp_id, emp_id, receiver_id))
                c.execute('''
                    UPDATE messages SET is_read = TRUE
                    WHERE receiver_id = %s AND sender_id = %s AND group_id IS NULL AND is_read = FALSE
                ''', (emp_id, receiver_id))
                updated = c.rowcount
                if updated > 0:
                    unread_counts = get_unread_counts(emp_id)
                    socketio.emit('unread_counts', {'user_id': emp_id, 'counts': unread_counts}, namespace='/', room=f"user:{emp_id}")
                    c.execute('''
                        SELECT id, sender_id, receiver_id, timestamp
                        FROM messages
                        WHERE receiver_id = %s AND sender_id = %s AND group_id IS NULL AND is_read = TRUE
                    ''', (emp_id, receiver_id))
                    read_messages = [
                        {
                            'id': str(row['id']),  # String for frontend consistency
                            'sender_id': row['sender_id'],
                            'receiver_id': row['receiver_id'],
                            'timestamp': row['timestamp'].astimezone(IST).isoformat()
                        } for row in c.fetchall()
                    ]
                    for msg in read_messages:
                        socketio.emit('message_read', msg, namespace='/', room=room)
                    conn.commit()
                else:
                    conn.rollback()

            join_room(room, namespace='/')
            join_room(f"user:{emp_id}", namespace='/')
            logger.debug(f"User {emp_id} joined room {room} in / namespace")
            for msg in messages:
                msg['id'] = str(msg['id'])  # String for frontend consistency
                msg['timestamp'] = datetime.strptime(msg['timestamp'], '%Y-%m-%d %H:%M:%S').astimezone(IST).isoformat()
                msg['tempId'] = temp_id  # Include tempId for deduplication
                socketio.emit('message', msg, namespace='/', room=room)
            logger.debug(f"Sent {len(messages)} messages to room {room}")
            unread_counts = get_unread_counts(emp_id)
            socketio.emit('unread_counts', {'user_id': emp_id, 'counts': unread_counts}, namespace='/', room=f"user:{emp_id}")
        except Error as e:
            logger.error(f"Database error in join event: {str(e)}")
            conn.rollback()
            socketio.emit('error', {'error': f'Database error: {str(e)}', 'tempId': temp_id}, namespace='/', room=request.sid)
        finally:
            _safe_close_conn(conn, "join_event")

    @socketio.on('message', namespace='/')
    @jwt_required()
    def handle_message(data):
        logger.debug(f"Handling message event for / namespace with data: {data}")
        emp_id = get_jwt_identity()
        temp_id = data.get('tempId')
        if not emp_id or not isinstance(emp_id, str):
            logger.warning(f"Invalid or expired JWT identity: {emp_id}")
            socketio.emit('error', {'error': 'Invalid or expired token', 'tempId': temp_id}, namespace='/', room=request.sid)
            return

        conn = get_chat_db_connection()
        if not conn:
            logger.error("Database connection failed in message event")
            socketio.emit('error', {'error': 'Database connection failed', 'tempId': temp_id}, namespace='/', room=request.sid)
            return

        try:
            c = conn.cursor(cursor=pymysql.cursors.DictCursor)
            conn.begin()
            c.execute('SELECT first_name, last_name FROM Employee WHERE emp_id = %s', (emp_id,))
            user = c.fetchone()
            if not user:
                logger.warning(f"User not found for emp_id: {emp_id}")
                socketio.emit('error', {'error': 'User not found', 'tempId': temp_id}, namespace='/', room=request.sid)
                conn.rollback()
                return

            sender_name = f"{user['first_name']} {user['last_name']}".strip() or "Unknown User"
            message = data.get('message')
            receiver_id = data.get('receiver_id')
            if not message or not isinstance(message, str) or not message.strip():
                logger.warning("Invalid or missing message content")
                socketio.emit('error', {'error': 'Message content is required', 'tempId': temp_id}, namespace='/', room=request.sid)
                conn.rollback()
                return

            if not receiver_id or not isinstance(receiver_id, str) or not receiver_id.strip():
                logger.warning("Receiver_id not provided or invalid")
                socketio.emit('error', {'error': 'Receiver_id required', 'tempId': temp_id}, namespace='/', room=request.sid)
                conn.rollback()
                return

            if receiver_id != 'broadcast':
                c.execute('SELECT emp_id, first_name, last_name FROM Employee WHERE emp_id = %s', (receiver_id,))
                receiver = c.fetchone()
                if not receiver:
                    logger.warning(f"Receiver {receiver_id} not found")
                    socketio.emit('error', {'error': 'Receiver not found', 'tempId': temp_id}, namespace='/', room=request.sid)
                    conn.rollback()
                    return
                receiver_name = f"{receiver['first_name']} {receiver['last_name']}".strip() or "Unknown User"
            else:
                receiver_name = 'Broadcast'

            encrypted_message = encrypt_message(message)
            sentiment, sentiment_score = analyze_sentiment(message)
            category = categorize_message(message)
            timestamp = datetime.now(IST)

            c.execute('''
                INSERT INTO messages (sender_id, receiver_id, message, timestamp, sentiment, sentiment_score, category, is_read)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ''', (
                emp_id,
                receiver_id if receiver_id != 'broadcast' else None,
                encrypted_message,
                timestamp,
                sentiment,
                sentiment_score,
                category,
                False
            ))

            message_id = c.lastrowid
            c.execute("INSERT INTO message_reads (message_id, emp_id, read_at) VALUES (%s, %s, %s)",
                      (message_id, emp_id, timestamp))
            conn.commit()

            msg = {
                'id': str(message_id),  # String for frontend consistency
                'sender_id': emp_id,
                'sender_name': sender_name,
                'receiver_id': receiver_id if receiver_id != 'broadcast' else None,
                'receiver_name': receiver_name,
                'message': message,
                'timestamp': timestamp.isoformat(),  # ISO format for frontend
                'sentiment': sentiment,
                'sentiment_score': sentiment_score,
                'category': category,
                'is_read': True,  # True for sender
                'file_type': None,
                'file_name': None,
                'tempId': temp_id
            }

            if receiver_id == 'broadcast':
                c.execute('SELECT emp_id FROM Employee WHERE emp_id != %s', (emp_id,))
                recipients = [row['emp_id'] for row in c.fetchall()]
                for rid in recipients:
                    socketio.emit('message', msg, namespace='/', room=f"user:{rid}")
                    c.execute("""
                        SELECT COUNT(*) as unread_count
                        FROM messages m
                        LEFT JOIN message_reads mr ON m.id = mr.message_id AND mr.emp_id = %s
                        WHERE m.receiver_id IS NULL AND m.group_id IS NULL AND mr.message_id IS NULL
                    """, (rid,))
                    unread_count = c.fetchone()['unread_count']
                    socketio.emit(
                        'unread_counts',
                        {'user_id': rid, 'counts': {'direct': {'broadcast': unread_count}}},
                        namespace='/',
                        room=f"user:{rid}"
                    )
            else:
                room = f"chat:{min(emp_id, receiver_id)}:{max(emp_id, receiver_id)}"
                socketio.emit('message', msg, namespace='/', room=room)
                c.execute("""
                    SELECT COUNT(*) as unread_count
                    FROM messages m
                    LEFT JOIN message_reads mr ON m.id = mr.message_id AND mr.emp_id = %s
                    WHERE (m.sender_id = %s AND m.receiver_id = %s OR m.sender_id = %s AND m.receiver_id = %s)
                    AND mr.message_id IS NULL
                """, (receiver_id, emp_id, receiver_id, receiver_id, emp_id))
                unread_count = c.fetchone()['unread_count']
                socketio.emit(
                    'unread_counts',
                    {'user_id': receiver_id, 'counts': {'direct': {emp_id: unread_count}}},
                    namespace='/',
                    room=f"user:{receiver_id}"
                )

            logger.debug(f"Message {message_id} sent from emp_id {emp_id} to {receiver_id}")
        except Error as e:
            logger.error(f"Database error in message event: {str(e)}")
            conn.rollback()
            socketio.emit('error', {'error': f'Database error: {str(e)}', 'tempId': temp_id}, namespace='/', room=request.sid)
        finally:
            _safe_close_conn(conn, "message_event")
            
    @socketio.on('join_user', namespace='/')
    @jwt_required()
    def handle_join_user(data):
        emp_id = get_jwt_identity()
        if not emp_id or not isinstance(emp_id, str):
            logger.warning(f"Invalid JWT identity in join_user: {emp_id}")
            emit('error', {'error': 'Invalid or expired token'}, to=request.sid, namespace='/')
            return

        join_room(f"user:{emp_id}", namespace='/')
        logger.info(f"[Direct Chat] User {emp_id} joined room user:{emp_id} via join_user")
        emit('joined_user_room', {'user_id': emp_id}, to=request.sid, namespace='/')

def get_unread_counts(emp_id):
    now = time.time()
    if emp_id in _unread_cache and _unread_cache[emp_id].get('expires', 0) > now:
        current_app.logger.debug(f"Returning cached unread counts for emp_id {emp_id}")
        return _unread_cache[emp_id]['counts']

    conn = get_chat_db_connection()
    if not conn:
        current_app.logger.error(f"Database connection failed in get_unread_counts for emp_id {emp_id}")
        return {'direct': {}, 'groups': {}}

    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        
        # Direct messages unread count
        c.execute("""
            SELECT m.sender_id, COUNT(*) as unread_count,
                   CONCAT(e.first_name, ' ', e.last_name) as name
            FROM messages m
            LEFT JOIN message_reads mr ON m.id = mr.message_id AND mr.emp_id = %s
            LEFT JOIN Employee e ON m.sender_id = e.emp_id
            WHERE m.receiver_id = %s AND m.group_id IS NULL AND mr.message_id IS NULL
            GROUP BY m.sender_id
        """, (emp_id, emp_id))
        direct_counts = {
            str(row['sender_id']): {
                'unread_count': row['unread_count'],
                'name': row['name'] or 'Unknown User'
            } for row in c.fetchall()
        }

        # Broadcast messages unread count
        c.execute("""
            SELECT COUNT(*) as unread_count
            FROM messages m
            LEFT JOIN message_reads mr ON m.id = mr.message_id AND mr.emp_id = %s
            WHERE m.receiver_id IS NULL AND m.group_id IS NULL AND mr.message_id IS NULL
        """, (emp_id,))
        broadcast_count = c.fetchone()['unread_count']
        if broadcast_count > 0:
            direct_counts['broadcast'] = {'unread_count': broadcast_count, 'name': 'Broadcast'}

        # Group messages unread count
        c.execute("""
            SELECT m.group_id, COUNT(*) as unread_count, g.name
            FROM group_messages m
            LEFT JOIN group_message_reads mr ON m.id = mr.message_id AND mr.emp_id = %s
            LEFT JOIN `groups` g ON m.group_id = g.id
            WHERE m.group_id IN (SELECT group_id FROM group_members WHERE emp_id = %s)
            AND mr.message_id IS NULL AND m.sender_id != %s
            GROUP BY m.group_id, g.name
        """, (emp_id, emp_id, emp_id))
        group_counts = {
            str(row['group_id']): {
                'unread_count': row['unread_count'],
                'name': row['name'] or 'Unnamed Group'
            } for row in c.fetchall()
        }

        counts = {'direct': direct_counts, 'groups': group_counts}
        _unread_cache[emp_id] = {'counts': counts, 'expires': now + 300}
        current_app.logger.debug(f"Updated unread counts for emp_id {emp_id}: {counts}")
        return counts
    except pymysql.Error as e:
        current_app.logger.error(f"Database error in get_unread_counts for emp_id {emp_id}: {str(e)}")
        return {'direct': {}, 'groups': {}}
    finally:
        if conn:
            _safe_close_conn(conn, "get_unread_counts")  
        
def fetch_messages(c, emp_id, target_id=None):
    if not isinstance(emp_id, str) or not emp_id.strip():
        logger.warning(f"Invalid emp_id in fetch_messages: {emp_id}")
        return []
    if not target_id or not isinstance(target_id, str) or not target_id.strip():
        logger.warning("Invalid or missing target_id in fetch_messages")
        return []
    if target_id != 'broadcast':
        c.execute('SELECT emp_id FROM Employee WHERE emp_id = %s', (target_id,))
        if not c.fetchone():
            logger.warning(f"Target user {target_id} not found")
            return []
    if target_id == 'broadcast':
        c.execute('''
            SELECT m.id, m.sender_id, m.receiver_id, m.message, m.timestamp, m.sentiment, m.sentiment_score, m.category, m.is_read, m.file_type, m.file_name,
                   CONCAT(es.first_name, ' ', es.last_name) as sender_name
            FROM messages m
            LEFT JOIN Employee es ON m.sender_id = es.emp_id
            WHERE m.receiver_id IS NULL AND m.group_id IS NULL
            ORDER BY m.timestamp
        ''')
    else:
        c.execute('''
            SELECT m.id, m.sender_id, m.receiver_id, m.message, m.timestamp, m.sentiment, m.sentiment_score, m.category, m.is_read, m.file_type, m.file_name,
                   CONCAT(es.first_name, ' ', es.last_name) as sender_name,
                   CONCAT(er.first_name, ' ', er.last_name) as receiver_name
            FROM messages m
            LEFT JOIN Employee es ON m.sender_id = es.emp_id
            LEFT JOIN Employee er ON m.receiver_id = er.emp_id
            WHERE ((m.sender_id = %s AND m.receiver_id = %s) OR (m.sender_id = %s AND m.receiver_id = %s)) AND m.group_id IS NULL
            ORDER BY m.timestamp
        ''', (emp_id, target_id, target_id, emp_id))
    return [{
        'id': str(row['id']),  # String for frontend consistency
        'sender_id': row['sender_id'],
        'sender_name': row['sender_name'],
        'receiver_id': row.get('receiver_id'),
        'receiver_name': row.get('receiver_name', 'Broadcast' if target_id == 'broadcast' else None),
        'message': decrypt_message(row['message']),
        'timestamp': row['timestamp'].astimezone(IST).isoformat(),
        'sentiment': row['sentiment'],
        'sentiment_score': row['sentiment_score'],
        'category': row['category'],
        'is_read': row['is_read'] or (row['sender_id'] == emp_id),  # Sender sees their messages as read
        'file_type': row['file_type'],
        'file_name': row['file_name']
    } for row in c.fetchall()]

@chat_bp.route('/fetch/users', methods=['GET', 'OPTIONS'])
@jwt_required()
def get_users():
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

    conn = get_chat_db_connection()
    if not conn:
        logger.error("Database connection failed in /users")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500
    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()
        c.execute('SELECT user_role FROM Employee WHERE emp_id = %s', (emp_id,))
        user = c.fetchone()
        if not user:
            logger.warning(f"User not found for emp_id {emp_id}")
            conn.rollback()
            return jsonify({'error': 'User not found', 'tempId': temp_id}), 403
        is_admin = user['user_role'].lower() == 'admin'

        c.execute('SELECT emp_id, first_name, last_name, designation FROM Employee WHERE emp_id != %s', (emp_id,))
        users = [{
            'emp_id': row['emp_id'],
            'full_name': f"{row['first_name']} {row['last_name']}",
            'designation': row['designation']
        } for row in c.fetchall()]
        if is_admin:
            users.append({'emp_id': 'broadcast', 'full_name': 'Broadcast', 'designation': 'Broadcast'})
        logger.debug(f"Retrieved {len(users)} users for emp_id {emp_id}")
        conn.commit()
        return jsonify(users), 200
    except Error as e:
        logger.error(f"Database error in /users: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, "/users")

@chat_bp.route('/messages/<target_id>/mark_read', methods=['POST'])
@jwt_required()
def mark_messages_as_read(target_id):
    emp_id = get_jwt_identity()
    conn = get_chat_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        c = conn.cursor()
        c.execute("""
            INSERT INTO message_reads (message_id, emp_id, read_at)
            SELECT m.id, %s, %s
            FROM messages m
            LEFT JOIN message_reads mr ON m.id = mr.message_id AND mr.emp_id = %s
            WHERE m.receiver_id = %s AND m.sender_id = %s AND mr.message_id IS NULL
            AND m.group_id IS NULL
        """, (emp_id, datetime.now(IST), emp_id, emp_id, target_id))
        conn.commit()

        unread_counts = get_unread_counts(emp_id)
        emit_with_retry('unread_counts', {
            'user_id': emp_id,
            'counts': unread_counts
        }, room=f"user:{emp_id}", namespace='/')
        return jsonify({'status': 'success'}), 200
    except pymysql.Error as e:
        logger.error(f"Database error in /messages/{target_id}/mark_read: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, f'/messages/{target_id}/mark_read')

@chat_bp.route('/unread_counts', methods=['GET', 'OPTIONS'])
@jwt_required()
@cross_origin(origins=['http://localhost:3000'], supports_credentials=True)
def get_unread_counts_route():
    if request.method == 'OPTIONS':
        return jsonify({'status': 'ok'}), 200

    emp_id = get_jwt_identity()
    temp_id = request.args.get('tempId')
    if not emp_id or not isinstance(emp_id, str):
        current_app.logger.warning(f"Invalid or expired JWT identity: {emp_id}")
        return jsonify({'error': 'Invalid or expired token', 'tempId': temp_id}), 401

    conn = get_chat_db_connection()
    if not conn:
        current_app.logger.error("Database connection failed in /unread_counts")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500

    try:
        unread_counts = get_unread_counts(emp_id)
        response = {
            'unread_counts': {
                'direct': unread_counts.get('direct', {}),
                'groups': unread_counts.get('groups', {})
            },
            'tempId': temp_id
        }
        current_app.logger.debug(f"Retrieved unread counts for emp_id {emp_id}: {response['unread_counts']}")
        return jsonify(response), 200
    except pymysql.Error as e:
        current_app.logger.error(f"Database error in /unread_counts: {str(e)}")
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, "/unread_counts")
            
@chat_bp.route('/messages/<target_id>', methods=['GET', 'OPTIONS'])
@jwt_required()
def get_messages(target_id):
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

    conn = get_chat_db_connection()
    if not conn:
        logger.error(f"Database connection failed in /messages/{target_id}")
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

        if target_id != 'broadcast':
            c.execute('SELECT emp_id FROM Employee WHERE emp_id = %s', (target_id,))
            if not c.fetchone():
                logger.warning(f"Target user {target_id} not found")
                conn.rollback()
                return jsonify({'error': 'Target user not found', 'tempId': temp_id}), 404

        c.execute("SHOW TABLES LIKE %s", ('message_reads',))
        if not c.fetchone():
            logger.error("Table 'message_reads' does not exist")
            conn.rollback()
            return jsonify({'error': 'Database table "message_reads" not found', 'tempId': temp_id}), 500

        messages = fetch_messages(c, emp_id, target_id=target_id)

        if target_id != 'broadcast':
            c.execute('''
                INSERT INTO message_reads (message_id, emp_id, read_at)
                SELECT m.id, %s, %s
                FROM messages m
                LEFT JOIN message_reads mr ON m.id = mr.message_id AND mr.emp_id = %s
                WHERE m.receiver_id = %s AND m.sender_id = %s AND m.group_id IS NULL AND mr.message_id IS NULL
            ''', (emp_id, datetime.now(IST), emp_id, emp_id, target_id))
            c.execute('''
                UPDATE messages SET is_read = TRUE
                WHERE receiver_id = %s AND sender_id = %s AND group_id IS NULL AND is_read = FALSE
            ''', (emp_id, target_id))
            updated = c.rowcount
            if updated > 0:
                unread_counts = get_unread_counts(emp_id)
                socketio.emit('unread_counts', {'user_id': emp_id, 'counts': unread_counts}, namespace='/', room=f"user:{emp_id}")
                c.execute('''
                    SELECT id, sender_id, receiver_id, timestamp
                    FROM messages
                    WHERE receiver_id = %s AND sender_id = %s AND group_id IS NULL AND is_read = TRUE
                ''', (emp_id, target_id))
                read_messages = [{
                    'id': str(row['id']),
                    'sender_id': row['sender_id'],
                    'receiver_id': row['receiver_id'],
                    'timestamp': row['timestamp'].astimezone(IST).isoformat()
                } for row in c.fetchall()]
                for msg in read_messages:
                    room = f"chat:{min(msg['sender_id'], msg['receiver_id'])}:{max(msg['sender_id'], msg['receiver_id'])}"
                    socketio.emit('message_read', {'message_id': msg['id'], 'sender_id': msg['sender_id'], 'receiver_id': msg['receiver_id'], 'timestamp': msg['timestamp']}, namespace='/', room=room)
                conn.commit()
            else:
                conn.rollback()

        logger.debug(f"Retrieved {len(messages)} messages for emp_id {emp_id} with target {target_id}")
        conn.commit()
        return jsonify({'messages': messages, 'tempId': temp_id}), 200
    except Error as e:
        logger.error(f"Database error in /messages/{target_id}: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, f"/messages/{target_id}")

@chat_bp.route('/messages', methods=['POST', 'OPTIONS'])
@jwt_required()
def send_message():
    if request.method == 'OPTIONS':
        response = jsonify({'status': 'ok'})
        response.headers.add('Access-Control-Allow-Origin', 'http://localhost:3000')
        response.headers.add('Access-Control-Allow-Methods', 'POST, OPTIONS')
        response.headers.add('Access-Control-Allow-Headers', 'Content-Type, Authorization')
        response.headers.add('Access-Control-Allow-Credentials', 'true')
        return response, 200

    emp_id = get_jwt_identity()
    temp_id = request.get_json().get('tempId') if request.is_json else None
    if not emp_id or not isinstance(emp_id, str):
        logger.warning(f"Invalid or expired JWT identity: {emp_id}")
        return jsonify({'error': 'Invalid or expired token', 'tempId': temp_id}), 401

    if not request.is_json:
        logger.warning("Request body must be JSON")
        return jsonify({'error': 'Request body must be JSON', 'tempId': temp_id}), 400

    data = request.get_json()
    message = data.get('message')
    receiver_id = data.get('receiver_id')
    if not message or not isinstance(message, str) or not message.strip():
        logger.warning("Invalid or missing message content")
        return jsonify({'error': 'Message content is required', 'tempId': temp_id}), 400
    if not receiver_id or not isinstance(receiver_id, str) or not receiver_id.strip():
        logger.warning("Invalid or missing receiver_id")
        return jsonify({'error': 'Receiver ID is required', 'tempId': temp_id}), 400
    if len(message) > 1000:
        logger.warning("Message exceeds maximum length")
        return jsonify({'error': 'Message exceeds maximum length of 1000 characters', 'tempId': temp_id}), 400

    conn = get_chat_db_connection()
    if not conn:
        logger.error("Database connection failed in /messages")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500

    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()

        # Verify sender
        c.execute('SELECT first_name, last_name FROM Employee WHERE emp_id = %s', (emp_id,))
        sender = c.fetchone()
        if not sender:
            logger.warning(f"Sender not found: {emp_id}")
            conn.rollback()
            return jsonify({'error': 'Sender not found', 'tempId': temp_id}), 403

        # Verify receiver
        c.execute('SELECT first_name, last_name FROM Employee WHERE emp_id = %s', (receiver_id,))
        receiver = c.fetchone()
        if not receiver and receiver_id != 'broadcast':
            logger.warning(f"Receiver not found: {receiver_id}")
            conn.rollback()
            return jsonify({'error': 'Receiver not found', 'tempId': temp_id}), 400

        # Verify table existence
        c.execute("SHOW TABLES LIKE %s", ('messages',))
        if not c.fetchone():
            logger.error("Table 'messages' does not exist")
            conn.rollback()
            return jsonify({'error': 'Database table "messages" not found', 'tempId': temp_id}), 500

        # Insert message
        encrypted_message = encrypt_message(message)
        sentiment, sentiment_score = analyze_sentiment(message)
        category = categorize_message(message)
        timestamp = datetime.now(IST)

        c.execute("""
            INSERT INTO messages (sender_id, receiver_id, message, timestamp, sentiment, sentiment_score, category, is_read)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """, (
            emp_id,
            receiver_id if receiver_id != 'broadcast' else None,
            encrypted_message,
            timestamp,
            sentiment,
            sentiment_score,
            category,
            False
        ))
        message_id = c.lastrowid

        # Mark message as read for sender
        c.execute("INSERT INTO message_reads (message_id, emp_id, read_at) VALUES (%s, %s, %s)",
                  (message_id, emp_id, timestamp))

        conn.commit()

        sender_name = f"{sender['first_name']} {sender['last_name']}".strip() or "Unknown User"
        receiver_name = (f"{receiver['first_name']} {receiver['last_name']}".strip() or "Unknown User") if receiver else "Broadcast"
        msg = {
            'id': str(message_id),
            'sender_id': emp_id,
            'sender_name': sender_name,
            'receiver_id': receiver_id if receiver_id != 'broadcast' else None,
            'receiver_name': receiver_name,
            'message': message,
            'timestamp': timestamp.isoformat(),
            'sentiment': sentiment,
            'sentiment_score': sentiment_score,
            'category': category,
            'is_read': True,  # True for sender
            'file_type': None,
            'file_name': None,
            'tempId': temp_id
        }

        # Emit message and unread counts
        if receiver_id == 'broadcast':
            c.execute('SELECT emp_id FROM Employee WHERE emp_id != %s', (emp_id,))
            recipients = [row['emp_id'] for row in c.fetchall()]
            for rid in recipients:
                socketio.emit('message', msg, namespace='/', room=f"user:{rid}")
                c.execute("""
                    SELECT COUNT(*) as unread_count
                    FROM messages m
                    LEFT JOIN message_reads mr ON m.id = mr.message_id AND mr.emp_id = %s
                    WHERE m.receiver_id IS NULL AND m.group_id IS NULL AND mr.message_id IS NULL
                """, (rid,))
                unread_count = c.fetchone()['unread_count']
                socketio.emit(
                    'unread_counts',
                    {'user_id': rid, 'counts': {'direct': {'broadcast': unread_count}}},
                    namespace='/',
                    room=f"user:{rid}"
                )
        else:
            room = f"chat:{min(emp_id, receiver_id)}:{max(emp_id, receiver_id)}"
            socketio.emit('message', msg, namespace='/', room=room)
            c.execute("""
                SELECT COUNT(*) as unread_count
                FROM messages m
                LEFT JOIN message_reads mr ON m.id = mr.message_id AND mr.emp_id = %s
                WHERE (m.sender_id = %s AND m.receiver_id = %s OR m.sender_id = %s AND m.receiver_id = %s)
                AND mr.message_id IS NULL
            """, (receiver_id, emp_id, receiver_id, receiver_id, emp_id))
            unread_count = c.fetchone()['unread_count']
            socketio.emit(
                'unread_counts',
                {'user_id': receiver_id, 'counts': {'direct': {emp_id: unread_count}}},
                namespace='/',
                room=f"user:{receiver_id}"
            )

        logger.info(f"Message {message_id} sent by {emp_id} to {receiver_id}")
        return jsonify({'message_id': str(message_id), 'tempId': temp_id}), 201
    except pymysql.Error as e:
        logger.error(f"Database error in /messages: {str(e)}, SQL State: {e.args[0]}, Error Message: {e.args[1]}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    except Exception as e:
        logger.error(f"Unexpected error in /messages: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Unexpected error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, "/messages")

@chat_bp.route('/latest_messages', methods=['GET', 'OPTIONS'])
@jwt_required()
def get_latest_messages():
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

    conn = get_chat_db_connection()
    if not conn:
        logger.error("Database connection failed in /latest_messages")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500
    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()
        c.execute('SELECT first_name, last_name, user_role FROM Employee WHERE emp_id = %s', (emp_id,))
        user = c.fetchone()
        if not user:
            logger.warning(f"User not found for emp_id {emp_id}")
            conn.rollback()
            return jsonify({'error': 'User not found', 'tempId': temp_id}), 403
        is_admin = user['user_role'].lower() == 'admin'

        c.execute('SELECT emp_id FROM Employee WHERE emp_id != %s', (emp_id,))
        targets = [row['emp_id'] for row in c.fetchall()]
        if is_admin:
            targets.append('broadcast')

        latest_messages = []
        for target in targets:
            if target == 'broadcast':
                c.execute('''
                    SELECT m.id, m.sender_id, m.receiver_id, m.message, m.timestamp, m.sentiment, m.sentiment_score, m.category, m.is_read, m.file_type, m.file_name,
                           CONCAT(es.first_name, ' ', es.last_name) as sender_name
                    FROM messages m
                    LEFT JOIN Employee es ON m.sender_id = es.emp_id
                    WHERE m.receiver_id IS NULL AND m.group_id IS NULL
                    ORDER BY m.timestamp DESC
                    LIMIT 1
                ''')
            else:
                c.execute('''
                    SELECT m.id, m.sender_id, m.receiver_id, m.message, m.timestamp, m.sentiment, m.sentiment_score, m.category, m.is_read, m.file_type, m.file_name,
                           CONCAT(es.first_name, ' ', es.last_name) as sender_name,
                           CONCAT(er.first_name, ' ', er.last_name) as receiver_name
                    FROM messages m
                    LEFT JOIN Employee es ON m.sender_id = es.emp_id
                    LEFT JOIN Employee er ON m.receiver_id = er.emp_id
                    WHERE ((m.sender_id = %s AND m.receiver_id = %s) OR (m.sender_id = %s AND m.receiver_id = %s)) AND m.group_id IS NULL
                    ORDER BY m.timestamp DESC
                    LIMIT 1
                ''', (emp_id, target, target, emp_id))
            message = c.fetchone()
            if message:
                latest_messages.append({
                    'id': str(message['id']),
                    'sender_id': message['sender_id'],
                    'sender_name': message['sender_name'],
                    'receiver_id': message.get('receiver_id'),
                    'receiver_name': message.get('receiver_name', 'Broadcast' if target == 'broadcast' else None),
                    'message': decrypt_message(message['message']),
                    'timestamp': message['timestamp'].astimezone(IST).isoformat(),
                    'sentiment': message['sentiment'],
                    'sentiment_score': message['sentiment_score'],
                    'category': message['category'],
                    'is_read': message['is_read'] or (message['sender_id'] == emp_id),
                    'file_type': message['file_type'],
                    'file_name': message['file_name']
                })

        logger.debug(f"Retrieved {len(latest_messages)} latest messages for emp_id {emp_id}")
        conn.commit()
        return jsonify({'messages': latest_messages, 'tempId': temp_id}), 200
    except Error as e:
        logger.error(f"Database error in /latest_messages: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, "/latest_messages")

@chat_bp.route('/messages/fileupload', methods=['POST'])
@jwt_required()
def upload_file():
    emp_id = get_jwt_identity()
    temp_id = request.form.get('tempId')
    if not emp_id or not isinstance(emp_id, str):
        logger.warning(f"Invalid or expired JWT identity: {emp_id}")
        return jsonify({'error': 'Invalid or expired token', 'tempId': temp_id}), 401
    if 'file' not in request.files or not request.files['file'].filename:
        logger.warning("No file provided in upload")
        return jsonify({'error': 'No file provided', 'tempId': temp_id}), 400
    receiver_id = request.form.get('receiver_id')
    if not receiver_id or not isinstance(receiver_id, str):
        logger.warning("Invalid or missing receiver_id")
        return jsonify({'error': 'Receiver ID is required', 'tempId': temp_id}), 400

    file = request.files['file']
    file_type = file.mimetype
    if file_type not in ALLOWED_FILE_TYPES:
        logger.warning(f"Invalid file type: {file_type}")
        return jsonify({'error': f'Invalid file type. Allowed: {", ".join(ALLOWED_FILE_TYPES)}', 'tempId': temp_id}), 400

    file.seek(0, os.SEEK_END)
    file_size = file.tell()
    if file_size > MAX_FILE_SIZE:
        logger.warning(f"File size {file_size} exceeds maximum allowed {MAX_FILE_SIZE}")
        return jsonify({'error': f'File size exceeds maximum allowed ({MAX_FILE_SIZE/1024/1024}MB)', 'tempId': temp_id}), 400
    file.seek(0)

    file_data = file.read()
    file_name = secure_filename(file.filename)

    conn = get_chat_db_connection()
    if not conn:
        logger.error("Database connection failed in /messages/fileupload")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500

    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()
        c.execute('SELECT first_name, last_name FROM Employee WHERE emp_id = %s', (emp_id,))
        sender = c.fetchone()
        if not sender:
            logger.warning(f"Sender {emp_id} not found")
            conn.rollback()
            return jsonify({'error': 'Sender not found', 'tempId': temp_id}), 403

        if receiver_id != 'broadcast':
            c.execute('SELECT emp_id, first_name, last_name FROM Employee WHERE emp_id = %s', (receiver_id,))
            receiver = c.fetchone()
            if not receiver:
                logger.warning(f"Receiver {receiver_id} not found")
                conn.rollback()
                return jsonify({'error': 'Receiver not found', 'tempId': temp_id}), 400
            receiver_name = f"{receiver['first_name']} {receiver['last_name']}".strip() or "Unknown User"
        else:
            receiver_name = 'Broadcast'

        message = f"File: {file_name}"
        encrypted_message = encrypt_message(message)
        sentiment, sentiment_score = analyze_sentiment(message)
        category = categorize_message(message)
        timestamp = datetime.now(IST)

        c.execute('''
            INSERT INTO messages (sender_id, receiver_id, message, timestamp, sentiment, sentiment_score, category, is_read, file_data, file_type, file_name)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ''', (
            emp_id,
            receiver_id if receiver_id != 'broadcast' else None,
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
        c.execute("INSERT INTO message_reads (message_id, emp_id, read_at) VALUES (%s, %s, %s)",
                  (message_id, emp_id, timestamp))
        conn.commit()

        sender_name = f"{sender['first_name']} {sender['last_name']}".strip() or "Unknown User"
        msg = {
            'id': str(message_id),
            'sender_id': emp_id,
            'sender_name': sender_name,
            'receiver_id': receiver_id if receiver_id != 'broadcast' else None,
            'receiver_name': receiver_name,
            'message': message,
            'timestamp': timestamp.isoformat(),
            'sentiment': sentiment,
            'sentiment_score': sentiment_score,
            'category': category,
            'is_read': True,
            'file_type': file_type,
            'file_name': file_name,
            'tempId': temp_id
        }

        now = time.time()
        if receiver_id == 'broadcast':
            c.execute('SELECT emp_id FROM Employee WHERE emp_id != %s', (emp_id,))
            recipients = [row['emp_id'] for row in c.fetchall()]
            for rid in recipients:
                socketio.emit('message', msg, namespace='/', room=f"user:{rid}")
                unread_counts = get_unread_counts(rid)
                _unread_cache[rid] = {'counts': unread_counts, 'expires': now + 300}
                socketio.emit(
                    'unread_counts',
                    {'user_id': rid, 'counts': unread_counts},
                    namespace='/',
                    room=f"user:{rid}"
                )
        else:
            room = f"chat:{min(emp_id, receiver_id)}:{max(emp_id, receiver_id)}"
            socketio.emit('message', msg, namespace='/', room=room)
            unread_counts = get_unread_counts(receiver_id)
            _unread_cache[receiver_id] = {'counts': unread_counts, 'expires': now + 300}
            socketio.emit(
                'unread_counts',
                {'user_id': receiver_id, 'counts': unread_counts},
                namespace='/',
                room=f"user:{receiver_id}"
            )

        logger.debug(f"File uploaded by emp_id {emp_id} to {receiver_id}")
        return jsonify({'message': 'File uploaded', 'id': str(message_id), 'tempId': temp_id}), 200
    except pymysql.Error as e:
        logger.error(f"Database error in /messages/fileupload: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, "/messages/fileupload")

@chat_bp.route('/messages/file/<message_id>', methods=['GET', 'OPTIONS'])
@jwt_required()
def serve_file(message_id):
    if request.method == 'OPTIONS':
        response = jsonify({'status': 'ok'})
        response.headers.add('Access-Control-Allow-Origin', 'http://localhost:3000')
        response.headers.add('Access-Control-Allow-Methods', 'GET, OPTIONS')
        response.headers.add('Access-Control-Allow-Headers', 'Authorization, Content-Type')
        response.headers.add('Access-Control-Allow-Credentials', 'true')
        return response, 200

    emp_id = get_jwt_identity()
    temp_id = request.args.get('tempId')
    if not emp_id or not isinstance(emp_id, str):
        logger.warning(f"Invalid or expired JWT identity: {emp_id}")
        return jsonify({'error': 'Invalid or expired token', 'tempId': temp_id}), 401

    conn = get_chat_db_connection()
    if not conn:
        logger.error(f"Database connection failed in /messages/file/{message_id}")
        return jsonify({'error': 'Database connection failed', 'tempId': temp_id}), 500

    try:
        c = conn.cursor(cursor=pymysql.cursors.DictCursor)
        conn.begin()

        # Verify user exists
        c.execute('SELECT first_name, last_name, user_role FROM Employee WHERE emp_id = %s', (emp_id,))
        user = c.fetchone()
        if not user:
            logger.warning(f"User not found for emp_id {emp_id}")
            conn.rollback()
            return jsonify({'error': 'User not found', 'tempId': temp_id}), 403

        is_admin = user['user_role'].lower() == 'admin'

        # Fetch message with file data
        c.execute('''
            SELECT m.file_data, m.file_type, m.file_name, m.sender_id, m.receiver_id
            FROM messages m
            WHERE m.id = %s AND m.file_data IS NOT NULL
        ''', (message_id,))
        message = c.fetchone()

        if not message:
            logger.warning(f"File not found for message_id {message_id}")
            conn.rollback()
            return jsonify({'error': 'File not found', 'tempId': temp_id}), 404

        # Authorization check: User must be sender, receiver, or admin
        if not is_admin and message['sender_id'] != emp_id and message['receiver_id'] != emp_id:
            logger.warning(f"Unauthorized access to file {message_id} by emp_id {emp_id}")
            conn.rollback()
            return jsonify({'error': 'Unauthorized access to file', 'tempId': temp_id}), 403

        # Mark message as read if the user is the receiver
        if message['receiver_id'] == emp_id:
            c.execute('''
                INSERT INTO message_reads (message_id, emp_id, read_at)
                SELECT %s, %s, %s
                FROM messages m
                LEFT JOIN message_reads mr ON m.id = mr.message_id AND mr.emp_id = %s
                WHERE m.id = %s AND mr.message_id IS NULL
            ''', (message_id, emp_id, datetime.now(IST), emp_id, message_id))
            c.execute('''
                UPDATE messages SET is_read = TRUE
                WHERE id = %s AND receiver_id = %s AND is_read = FALSE
            ''', (message_id, emp_id))
            updated = c.rowcount
            if updated > 0:
                unread_counts = get_unread_counts(emp_id)
                socketio.emit('unread_counts', {'user_id': emp_id, 'counts': unread_counts}, namespace='/', room=f"user:{emp_id}")
                c.execute('''
                    SELECT id, sender_id, receiver_id, timestamp
                    FROM messages
                    WHERE id = %s
                ''', (message_id,))
                read_message = c.fetchone()
                if read_message:
                    room = (f"chat:{min(read_message['sender_id'], read_message['receiver_id'])}:{max(read_message['sender_id'], read_message['receiver_id'])}"
                            if read_message['receiver_id'] else f"user:{read_message['sender_id']}")
                    socketio.emit('message_read', {
                        'message_id': str(read_message['id']),
                        'sender_id': read_message['sender_id'],
                        'receiver_id': read_message['receiver_id'],
                        'timestamp': read_message['timestamp'].astimezone(IST).isoformat()
                    }, namespace='/', room=room)
            conn.commit()

        # Prepare file response
        file_data = message['file_data']
        file_type = message['file_type']
        file_name = message['file_name'] or 'download'

        logger.debug(f"Serving file {file_name} (message_id: {message_id}) to emp_id {emp_id}")
        return send_file(
            io.BytesIO(file_data),
            mimetype=file_type,
            as_attachment=True,
            download_name=file_name
        )

    except Error as e:
        logger.error(f"Database error in /messages/file/{message_id}: {str(e)}")
        conn.rollback()
        return jsonify({'error': f'Database error: {str(e)}', 'tempId': temp_id}), 500
    finally:
        _safe_close_conn(conn, f"/messages/file/{message_id}")