from functools import wraps
from flask import Blueprint, request, jsonify, send_file
from datetime import datetime, timedelta
import pytz
import pymysql
import os
import logging
from flask_jwt_extended import jwt_required, get_jwt_identity
import json
from io import BytesIO
from cryptography.fernet import Fernet
from flask_cors import CORS

# Blueprint definition
feed_bp = Blueprint('feed', __name__)

# Enable CORS for the entire Blueprint
CORS(feed_bp, resources={r"/*": {"origins": "*"}})

# Set up logging
logger = logging.getLogger(__name__)

# Generate or load encryption key
encryption_key = os.getenv('ENCRYPTION_KEY')
if not encryption_key:
    logger.warning("ENCRYPTION_KEY not set, generating a new key (this may cause decryption issues on restart)")
    encryption_key = Fernet.generate_key()
cipher = Fernet(encryption_key)

# Utility function to encrypt content
def encrypt_content(content):
    return cipher.encrypt(content.encode('utf-8')).decode('utf-8')

# Utility function to decrypt content
def decrypt_content(encrypted_content):
    try:
        return cipher.decrypt(encrypted_content.encode('utf-8')).decode('utf-8')
    except Exception as e:
        logger.error(f"Decryption failed: {e}")
        return None

# Role-based access decorator
def role_required(role_name):
    def decorator(f):
        @wraps(f)
        @jwt_required()
        def decorated_function(*args, **kwargs):
            emp_id = get_jwt_identity()
            if not emp_id:
                return jsonify({'message': 'Invalid token'}), 401
            conn = get_db_connection()
            if not conn:
                return jsonify({'message': 'Database connection failed'}), 500
            try:
                with conn.cursor(pymysql.cursors.DictCursor) as cursor:
                    cursor.execute('SELECT user_role FROM Employee WHERE emp_id = %s', (emp_id,))
                    employee = cursor.fetchone()
                    if not employee or employee['user_role'] != role_name:
                        return jsonify({'message': 'Access denied'}), 403
                    user = {'role': employee['user_role'], 'emp_id': emp_id}
                    logger.debug(f"Role check passed for emp_id: {emp_id}, role: {role_name}")
            finally:
                conn.close()
            return f(*args, **kwargs, user=user)
        return decorated_function
    return decorator

# IST timezone
IST = pytz.timezone('Asia/Kolkata')

# Database connection function
def get_db_connection():
    try:
        conn = pymysql.connect(
            host=os.getenv('MYSQL_HOST'),
            user=os.getenv('MYSQL_USER'),
            password=os.getenv('MYSQL_PASSWORD'),
            db=os.getenv('MYSQL_DB'),
            port=int(os.getenv('MYSQL_PORT', 3306)),
            cursorclass=pymysql.cursors.DictCursor,
            connect_timeout=int(os.getenv('MYSQL_CONNECT_TIMEOUT', 10))
        )
        with conn.cursor() as cursor:
            cursor.execute("SET SESSION time_zone = '+05:30'")
            conn.commit()
        return conn
    except pymysql.MySQLError as e:
        logger.error(f"Error connecting to the database: {e}")
        return None

# Create a post
@feed_bp.route('/post', methods=['POST', 'OPTIONS'])
@jwt_required()
def create_post():
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in create_post")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Processing post for emp_id: {emp_id}")

    content = request.form.get('content', '')
    photo = request.files.get('photo')
    video = request.files.get('video')

    if not content and not photo and not video:
        return jsonify({'message': 'At least one of content, photo, or video is required'}), 400

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in create_post")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT CONCAT(first_name, " ", last_name) AS employee_name, photo FROM Employee WHERE emp_id = %s', (emp_id,))
            employee = cursor.fetchone()
            if not employee:
                logger.error(f"Employee not found for emp_id: {emp_id}")
                return jsonify({'message': 'Employee not found'}), 404
            employee_name = employee['employee_name']
            employee_photo = employee['photo']

            current_time = datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S')
            photo_data = photo.read() if photo else None
            video_data = video.read() if video else None
            photo_mime = photo.content_type if photo else None
            video_mime = video.content_type if video else None

            cursor.execute(
                'INSERT INTO feed (emp_id, employee_name, type, content, photo, video, photo_mime, video_mime, timestamp) '
                'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)',
                (emp_id, employee_name, 'post', content, photo_data, video_data, photo_mime, video_mime, current_time)
            )
            post_id = cursor.lastrowid
            conn.commit()

            post = {
                'id': post_id,
                'emp_id': emp_id,
                'employee_name': employee_name,
                'content': content,
                'has_photo': bool(photo_data),
                'has_video': bool(video_data),
                'photo_mime': photo_mime,
                'video_mime': video_mime,
                'timestamp': current_time,
                'likes_count': 0,
                'likers': [],
                'comments_count': 0,
                'comments': {},
                'employee_photo': employee_photo.hex() if employee_photo else None
            }
            logger.info(f"Post created for emp_id: {emp_id}, post_id: {post_id}")
            return jsonify({'message': 'Post created', 'post': post}), 201
    finally:
        conn.close()

# Edit a post
@feed_bp.route('/post/<int:post_id>', methods=['PUT', 'OPTIONS'])
@jwt_required()
def edit_post(post_id):
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in edit_post")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Editing post for emp_id: {emp_id}, post_id: {post_id}")

    content = request.form.get('content')
    photo = request.files.get('photo')
    video = request.files.get('video')

    if not content and not photo and not video:
        return jsonify({'message': 'At least one of content, photo, or video is required'}), 400

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in edit_post")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT emp_id, employee_name, photo, video, photo_mime, video_mime FROM feed WHERE id = %s AND type = %s', (post_id, 'post'))
            post = cursor.fetchone()
            if not post:
                return jsonify({'message': 'Post not found'}), 404
            if post['emp_id'] != emp_id:
                return jsonify({'message': 'Unauthorized: You can only edit your own posts'}), 403

            cursor.execute('SELECT photo FROM Employee WHERE emp_id = %s', (emp_id,))
            employee = cursor.fetchone()
            employee_photo = employee['photo']

            update_fields = []
            update_values = []
            if content:
                update_fields.append('content = %s')
                update_values.append(content)
            if photo:
                update_fields.append('photo = %s')
                update_fields.append('photo_mime = %s')
                update_values.append(photo.read())
                update_values.append(photo.content_type)
            if video:
                update_fields.append('video = %s')
                update_fields.append('video_mime = %s')
                update_values.append(video.read())
                update_values.append(video.content_type)

            if update_fields:
                update_values.extend([post_id, 'post'])
                cursor.execute(
                    f'UPDATE feed SET {", ".join(update_fields)} WHERE id = %s AND type = %s',
                    update_values
                )
                conn.commit()

            cursor.execute('SELECT * FROM feed WHERE id = %s AND type = %s', (post_id, 'post'))
            updated_post = cursor.fetchone()
            post_response = {
                'id': updated_post['id'],
                'emp_id': updated_post['emp_id'],
                'employee_name': updated_post['employee_name'],
                'content': updated_post['content'],
                'has_photo': bool(updated_post['photo']),
                'has_video': bool(updated_post['video']),
                'photo_mime': updated_post['photo_mime'],
                'video_mime': updated_post['video_mime'],
                'timestamp': updated_post['timestamp'].strftime('%Y-%m-%d %H:%M:%S') if updated_post['timestamp'] else None,
                'likes_count': updated_post['likes_count'] or 0,
                'likers': json.loads(updated_post['likers_hash']) if updated_post['likers_hash'] else [],
                'comments_count': updated_post['comments_count'] or 0,
                'comments': json.loads(updated_post['comments_hash']) if updated_post['comments_hash'] else {},
                'employee_photo': employee_photo.hex() if employee_photo else None
            }
            logger.info(f"Post edited for emp_id: {emp_id}, post_id: {post_id}")
            return jsonify({'message': 'Post updated', 'post': post_response}), 200
    finally:
        conn.close()

# Serve photo for a post
@feed_bp.route('/post/<int:post_id>/photo', methods=['GET', 'OPTIONS'])
@jwt_required()
def get_post_photo(post_id):
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in get_post_photo")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Fetching photo for post_id: {post_id}")

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in get_post_photo")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT photo, photo_mime FROM feed WHERE id = %s AND type = %s', (post_id, 'post'))
            post = cursor.fetchone()
            if not post or not post['photo']:
                return jsonify({'message': 'Photo not found'}), 404
            mime_type = post['photo_mime'] or 'image/jpeg'
            response = send_file(BytesIO(post['photo']), mimetype=mime_type)
            response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
            return response
    finally:
        conn.close()

# Serve video for a post
@feed_bp.route('/post/<int:post_id>/video', methods=['GET', 'OPTIONS'])
@jwt_required()
def get_post_video(post_id):
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in get_post_video")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Fetching video for post_id: {post_id}")

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in get_post_video")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT video, video_mime FROM feed WHERE id = %s AND type = %s', (post_id, 'post'))
            post = cursor.fetchone()
            if not post or not post['video']:
                return jsonify({'message': 'Video not found'}), 404
            mime_type = post['video_mime'] or 'video/mp4'
            response = send_file(BytesIO(post['video']), mimetype=mime_type)
            response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
            return response
    finally:
        conn.close()

# Create a poll
@feed_bp.route('/poll', methods=['POST', 'OPTIONS'])
@jwt_required()
def create_poll():
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in create_poll")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Processing poll for emp_id: {emp_id}")

    data = request.json
    question = data.get('question')
    options = data.get('options')
    duration = data.get('duration', 10)
    if not question or not options or len(options) < 2 or not all(options):
        return jsonify({'message': 'Question and at least two non-empty options are required'}), 400

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in create_poll")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT CONCAT(first_name, " ", last_name) AS employee_name, photo FROM Employee WHERE emp_id = %s', (emp_id,))
            employee = cursor.fetchone()
            if not employee:
                logger.error(f"Employee not found for emp_id: {emp_id}")
                return jsonify({'message': 'Employee not found'}), 404
            employee_name = employee['employee_name']
            employee_photo = employee['photo']

            current_time = datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S')
            end_time = datetime.now(IST) + timedelta(days=duration)
            cursor.execute(
                'INSERT INTO feed (emp_id, employee_name, type, content, timestamp, options_hash, duration) '
                'VALUES (%s, %s, %s, %s, %s, %s, %s)',
                (emp_id, employee_name, 'poll', question, current_time, json.dumps(options), duration)
            )
            poll_id = cursor.lastrowid
            conn.commit()

            poll = {
                'id': poll_id,
                'emp_id': emp_id,
                'employee_name': employee_name,
                'content': question,
                'options': options,
                'timestamp': current_time,
                'end_time': end_time.strftime('%Y-%m-%d %H:%M:%S'),
                'duration': duration,
                'likes_count': 0,
                'likers': [],
                'responses': {},
                'comments_count': 0,
                'comments': {},
                'employee_photo': employee_photo.hex() if employee_photo else None
            }
            logger.info(f"Poll created for emp_id: {emp_id}, poll_id: {poll_id}")
            return jsonify({'message': 'Poll created', 'poll': poll}), 201
    finally:
        conn.close()

# Edit a poll
@feed_bp.route('/poll/<int:poll_id>', methods=['PUT', 'OPTIONS'])
@jwt_required()
def edit_poll(poll_id):
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in edit_poll")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Editing poll for emp_id: {emp_id}, poll_id: {poll_id}")

    data = request.json
    question = data.get('question')
    options = data.get('options')
    duration = data.get('duration')

    if not question and not options and not duration:
        return jsonify({'message': 'At least one of question, options, or duration is required'}), 400
    if options and (len(options) < 2 or not all(options)):
        return jsonify({'message': 'At least two non-empty options are required'}), 400

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in edit_poll")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT emp_id, employee_name, timestamp FROM feed WHERE id = %s AND type = %s', (poll_id, 'poll'))
            poll = cursor.fetchone()
            if not poll:
                return jsonify({'message': 'Poll not found'}), 404
            if poll['emp_id'] != emp_id:
                return jsonify({'message': 'Unauthorized: You can only edit your own polls'}), 403

            cursor.execute('SELECT photo FROM Employee WHERE emp_id = %s', (emp_id,))
            employee = cursor.fetchone()
            employee_photo = employee['photo']

            update_fields = []
            update_values = []
            if question:
                update_fields.append('content = %s')
                update_values.append(question)
            if options:
                update_fields.append('options_hash = %s')
                update_values.append(json.dumps(options))
            if duration:
                update_fields.append('duration = %s')
                update_values.append(duration)

            if update_fields:
                update_values.extend([poll_id, 'poll'])
                cursor.execute(
                    f'UPDATE feed SET {", ".join(update_fields)} WHERE id = %s AND type = %s',
                    update_values
                )
                conn.commit()

            cursor.execute('SELECT * FROM feed WHERE id = %s AND type = %s', (poll_id, 'poll'))
            updated_poll = cursor.fetchone()
            poll_response = {
                'id': updated_poll['id'],
                'emp_id': updated_poll['emp_id'],
                'employee_name': updated_poll['employee_name'],
                'content': updated_poll['content'],
                'options': json.loads(updated_poll['options_hash']) if updated_poll['options_hash'] else [],
                'timestamp': updated_poll['timestamp'].strftime('%Y-%m-%d %H:%M:%S') if updated_poll['timestamp'] else None,
                'end_time': (updated_poll['timestamp'].replace(tzinfo=IST) + timedelta(days=updated_poll['duration'])).strftime('%Y-%m-%d %H:%M:%S') if updated_poll['timestamp'] and updated_poll['duration'] else None,
                'duration': updated_poll['duration'],
                'likes_count': updated_poll['likes_count'] or 0,
                'likers': json.loads(updated_poll['likers_hash']) if updated_poll['likers_hash'] else [],
                'responses': json.loads(updated_poll['responses_hash']) if updated_poll['responses_hash'] else {},
                'comments_count': updated_poll['comments_count'] or 0,
                'comments': json.loads(updated_poll['comments_hash']) if updated_poll['comments_hash'] else {},
                'employee_photo': employee_photo.hex() if employee_photo else None
            }
            logger.info(f"Poll edited for emp_id: {emp_id}, poll_id: {poll_id}")
            return jsonify({'message': 'Poll updated', 'poll': poll_response}), 200
    finally:
        conn.close()

# Respond to a poll
@feed_bp.route('/poll/<int:poll_id>/respond', methods=['POST', 'OPTIONS'])
@jwt_required()
def respond_to_poll(poll_id):
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in respond_to_poll")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Responding to poll for emp_id: {emp_id}, poll_id: {poll_id}")

    response = request.json.get('response')
    if not response:
        return jsonify({'message': 'Response is required'}), 400

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in respond_to_poll")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT options_hash, responses_hash FROM feed WHERE id = %s AND type = %s', (poll_id, 'poll'))
            poll = cursor.fetchone()
            if not poll or not poll['options_hash']:
                return jsonify({'message': 'Poll not found or no options available'}), 404
            options = json.loads(poll['options_hash'])
            if response not in options:
                return jsonify({'message': 'Invalid response option'}), 400

            responses_hash = poll['responses_hash'] if poll['responses_hash'] else {}
            if isinstance(responses_hash, str):
                try:
                    responses_hash = json.loads(responses_hash)
                except json.JSONDecodeError as e:
                    logger.error(f"Failed to parse responses_hash for poll_id {poll_id}: {e}")
                    responses_hash = {}
            if emp_id in responses_hash:
                return jsonify({'message': 'Already responded'}), 400
            responses_hash[emp_id] = response

            cursor.execute(
                'UPDATE feed SET responses_hash = %s WHERE id = %s AND type = %s',
                (json.dumps(responses_hash), poll_id, 'poll')
            )
            conn.commit()
            logger.info(f"Response added by emp_id: {emp_id}, poll_id: {poll_id}")
            return jsonify({'message': 'Response added', 'responses': responses_hash}), 200
    finally:
        conn.close()

# Create a praise
@feed_bp.route('/praise', methods=['POST', 'OPTIONS'])
@jwt_required()
def create_praise():
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in create_praise")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Processing praise for emp_id: {emp_id}")

    data = request.json
    content = data.get('content')
    recipient = data.get('recipient')
    if not content or not recipient:
        return jsonify({'message': 'Content and recipient are required'}), 400

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in create_praise")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT CONCAT(first_name, " ", last_name) AS employee_name, photo FROM Employee WHERE emp_id = %s', (emp_id,))
            employee = cursor.fetchone()
            if not employee:
                logger.error(f"Employee not found for emp_id: {emp_id}")
                return jsonify({'message': 'Employee not found'}), 404
            employee_name = employee['employee_name']
            employee_photo = employee['photo']

            cursor.execute('SELECT photo FROM Employee WHERE emp_id = %s', (recipient,))
            recipient_data = cursor.fetchone()
            if not recipient_data:
                logger.error(f"Recipient not found for emp_id: {recipient}")
                return jsonify({'message': 'Recipient not found'}), 404
            recipient_photo = recipient_data['photo']

            current_time = datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S')
            cursor.execute(
                'INSERT INTO feed (emp_id, employee_name, type, content, recipient, timestamp) '
                'VALUES (%s, %s, %s, %s, %s, %s)',
                (emp_id, employee_name, 'praise', content, recipient, current_time)
            )
            praise_id = cursor.lastrowid
            conn.commit()

            praise = {
                'id': praise_id,
                'emp_id': emp_id,
                'employee_name': employee_name,
                'content': content,
                'recipient': recipient,
                'timestamp': current_time,
                'likes_count': 0,
                'likers': [],
                'comments_count': 0,
                'comments': {},
                'employee_photo': employee_photo.hex() if employee_photo else None,
                'recipient_photo': recipient_photo.hex() if recipient_photo else None
            }
            logger.info(f"Praise created for emp_id: {emp_id}, praise_id: {praise_id}")
            return jsonify({'message': 'Praise created', 'praise': praise}), 201
    finally:
        conn.close()

# Edit a praise
@feed_bp.route('/praise/<int:praise_id>', methods=['PUT', 'OPTIONS'])
@jwt_required()
def edit_praise(praise_id):
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in edit_praise")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Editing praise for emp_id: {emp_id}, praise_id: {praise_id}")

    data = request.json
    content = data.get('content')
    recipient = data.get('recipient')
    if not content and not recipient:
        return jsonify({'message': 'At least one of content or recipient is required'}), 400

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in edit_praise")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT emp_id, employee_name, recipient FROM feed WHERE id = %s AND type = %s', (praise_id, 'praise'))
            praise = cursor.fetchone()
            if not praise:
                return jsonify({'message': 'Praise not found'}), 404
            if praise['emp_id'] != emp_id:
                return jsonify({'message': 'Unauthorized: You can only edit your own praise'}), 403

            cursor.execute('SELECT photo FROM Employee WHERE emp_id = %s', (emp_id,))
            employee = cursor.fetchone()
            employee_photo = employee['photo']

            recipient_id = recipient if recipient else praise['recipient']
            cursor.execute('SELECT photo FROM Employee WHERE emp_id = %s', (recipient_id,))
            recipient_data = cursor.fetchone()
            if not recipient_data:
                return jsonify({'message': 'Recipient not found'}), 404
            recipient_photo = recipient_data['photo']

            update_fields = []
            update_values = []
            if content:
                update_fields.append('content = %s')
                update_values.append(content)
            if recipient:
                update_fields.append('recipient = %s')
                update_values.append(recipient)

            if update_fields:
                update_values.extend([praise_id, 'praise'])
                cursor.execute(
                    f'UPDATE feed SET {", ".join(update_fields)} WHERE id = %s AND type = %s',
                    update_values
                )
                conn.commit()

            cursor.execute('SELECT * FROM feed WHERE id = %s AND type = %s', (praise_id, 'praise'))
            updated_praise = cursor.fetchone()
            praise_response = {
                'id': updated_praise['id'],
                'emp_id': updated_praise['emp_id'],
                'employee_name': updated_praise['employee_name'],
                'content': updated_praise['content'],
                'recipient': updated_praise['recipient'],
                'timestamp': updated_praise['timestamp'].strftime('%Y-%m-%d %H:%M:%S') if updated_praise['timestamp'] else None,
                'likes_count': updated_praise['likes_count'] or 0,
                'likers': json.loads(updated_praise['likers_hash']) if updated_praise['likers_hash'] else [],
                'comments_count': updated_praise['comments_count'] or 0,
                'comments': json.loads(updated_praise['comments_hash']) if updated_praise['comments_hash'] else {},
                'employee_photo': employee_photo.hex() if employee_photo else None,
                'recipient_photo': recipient_photo.hex() if recipient_photo else None
            }
            logger.info(f"Praise edited for emp_id: {emp_id}, praise_id: {praise_id}")
            return jsonify({'message': 'Praise updated', 'praise': praise_response}), 200
    finally:
        conn.close()

# Delete an item
@feed_bp.route('/item/<int:item_id>', methods=['DELETE', 'OPTIONS'])
@jwt_required()
def delete_item(item_id):
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in delete_item")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Deleting item for emp_id: {emp_id}, item_id: {item_id}")

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in delete_item")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT emp_id, type FROM feed WHERE id = %s AND type IN %s', (item_id, ('post', 'poll', 'praise')))
            item = cursor.fetchone()
            if not item:
                return jsonify({'message': 'Item not found'}), 404
            if item['emp_id'] != emp_id:
                return jsonify({'message': 'Unauthorized: You can only delete your own items'}), 403

            cursor.execute('DELETE FROM feed WHERE id = %s AND type IN %s', (item_id, ('post', 'poll', 'praise')))
            conn.commit()
            logger.info(f"Item deleted by emp_id: {emp_id}, item_id: {item_id}, type: {item['type']}")
            return jsonify({'message': f"{item['type'].capitalize()} deleted"}), 200
    finally:
        conn.close()

# Add a comment to an item
@feed_bp.route('/item/<int:item_id>/comment', methods=['POST', 'OPTIONS'])
@jwt_required()
def comment_item(item_id):
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in comment_item")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Commenting on item for emp_id: {emp_id}, item_id: {item_id}")

    comment = request.json.get('comment')
    if not comment:
        return jsonify({'message': 'Comment is required'}), 400

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in comment_item")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT comments_hash FROM feed WHERE id = %s AND type IN %s', (item_id, ('post', 'poll', 'praise')))
            item = cursor.fetchone()
            if not item:
                return jsonify({'message': 'Item not found'}), 404

            current_time = datetime.now(IST).strftime('%Y-%m-%d %H:%M:%S')
            comment_id = f"comment_{current_time}_{emp_id}"
            comments_hash = item['comments_hash'] if item['comments_hash'] else {}
            if isinstance(comments_hash, str):
                try:
                    comments_hash = json.loads(comments_hash)
                except json.JSONDecodeError as e:
                    logger.error(f"Failed to parse comments_hash for item_id {item_id}: {e}")
                    comments_hash = {}

            cursor.execute('SELECT CONCAT(first_name, " ", last_name) AS employee_name, photo FROM Employee WHERE emp_id = %s', (emp_id,))
            employee = cursor.fetchone()
            commenter_name = employee['employee_name'] if employee else emp_id
            commenter_photo = employee['photo']

            encrypted_comment = encrypt_content(comment)
            comments_hash[comment_id] = {
                'content': encrypted_comment,
                'commenter': commenter_name,
                'commenter_id': emp_id,
                'commenter_photo': commenter_photo.hex() if commenter_photo else None
            }

            cursor.execute(
                'UPDATE feed SET comments_hash = %s, comments_count = comments_count + 1 WHERE id = %s AND type IN %s',
                (json.dumps(comments_hash), item_id, ('post', 'poll', 'praise'))
            )
            conn.commit()
            cursor.execute('SELECT likes_count, comments_count FROM feed WHERE id = %s AND type IN %s', (item_id, ('post', 'poll', 'praise')))
            counts = cursor.fetchone()
            logger.info(f"Comment added by emp_id: {emp_id}, item_id: {item_id}")
            return jsonify({
                'message': 'Comment added',
                'comment_id': comment_id,
                'likes_count': counts['likes_count'],
                'comments_count': counts['comments_count'],
                'commenters': [{'emp_id': emp_id, 'name': commenter_name, 'commenter_photo': commenter_photo.hex() if commenter_photo else None}]
            }), 200
    finally:
        conn.close()

# Get comments for an item
@feed_bp.route('/item/<int:item_id>/comment', methods=['GET', 'OPTIONS'])
@jwt_required()
def get_comments(item_id):
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in get_comments")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Fetching comments for emp_id: {emp_id}, item_id: {item_id}")

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in get_comments")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT comments_hash FROM feed WHERE id = %s AND type IN %s', (item_id, ('post', 'poll', 'praise')))
            item = cursor.fetchone()
            if not item:
                return jsonify({'message': 'Item not found'}), 404

            comments_hash = item['comments_hash'] if item['comments_hash'] else {}
            if isinstance(comments_hash, str):
                try:
                    comments_hash = json.loads(comments_hash)
                except json.JSONDecodeError as e:
                    logger.error(f"Failed to parse comments_hash for item_id {item_id}: {e}")
                    comments_hash = {}

            comments = {}
            for comment_id, comment_data in comments_hash.items():
                decrypted_content = decrypt_content(comment_data['content']) if comment_data.get('content') else None
                commenter_id = comment_data.get('commenter_id', comment_id.split('_')[-1])
                cursor.execute('SELECT photo FROM Employee WHERE emp_id = %s', (commenter_id,))
                employee = cursor.fetchone()
                commenter_photo = employee['photo']
                comments[comment_id] = {
                    'content': decrypted_content if decrypted_content is not None else '[Decryption Failed]',
                    'commenter': comment_data.get('commenter', 'Unknown'),
                    'commenter_id': commenter_id,
                    'commenter_photo': commenter_photo.hex() if commenter_photo else None
                }

            logger.info(f"Comments fetched for item_id: {item_id}")
            return jsonify(comments), 200
    finally:
        conn.close()

# Remove a comment from an item
@feed_bp.route('/item/<int:item_id>/comment/<string:comment_id>', methods=['DELETE', 'OPTIONS'])
@jwt_required()
def remove_comment(item_id, comment_id):
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in remove_comment")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Removing comment for emp_id: {emp_id}, item_id: {item_id}, comment_id: {comment_id}")

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in remove_comment")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT comments_hash FROM feed WHERE id = %s AND type IN %s', (item_id, ('post', 'poll', 'praise')))
            item = cursor.fetchone()
            if not item:
                return jsonify({'message': 'Item not found'}), 404

            comments_hash = item['comments_hash'] if item['comments_hash'] else {}
            if isinstance(comments_hash, str):
                try:
                    comments_hash = json.loads(comments_hash)
                except json.JSONDecodeError as e:
                    logger.error(f"Failed to parse comments_hash for item_id {item_id}: {e}")
                    comments_hash = {}

            if comment_id not in comments_hash:
                return jsonify({'message': 'Comment not found'}), 404

            if not comment_id.endswith(f"_{emp_id}"):
                return jsonify({'message': 'Unauthorized: You can only delete your own comments'}), 403

            del comments_hash[comment_id]

            cursor.execute(
                'UPDATE feed SET comments_hash = %s, comments_count = comments_count - 1 WHERE id = %s AND type IN %s',
                (json.dumps(comments_hash), item_id, ('post', 'poll', 'praise'))
            )
            conn.commit()
            cursor.execute('SELECT likes_count, comments_count FROM feed WHERE id = %s AND type IN %s', (item_id, ('post', 'poll', 'praise')))
            counts = cursor.fetchone()
            logger.info(f"Comment removed by emp_id: {emp_id}, item_id: {item_id}, comment_id: {comment_id}")
            return jsonify({
                'message': 'Comment removed',
                'likes_count': counts['likes_count'],
                'comments_count': counts['comments_count']
            }), 200
    finally:
        conn.close()

# Like an item
@feed_bp.route('/item/<int:item_id>/like', methods=['POST', 'OPTIONS'])
@jwt_required()
def like_item(item_id):
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in like_item")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Liking item for emp_id: {emp_id}, item_id: {item_id}")

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in like_item")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT likers_hash, likes_count FROM feed WHERE id = %s AND type IN %s', (item_id, ('post', 'poll', 'praise')))
            item = cursor.fetchone()
            if not item:
                return jsonify({'message': 'Item not found'}), 404

            likers_hash = item['likers_hash'] if item['likers_hash'] else []
            if isinstance(likers_hash, str):
                try:
                    likers_hash = json.loads(likers_hash)
                except json.JSONDecodeError as e:
                    logger.error(f"Failed to parse likers_hash for item_id {item_id}: {e}")
                    likers_hash = []

            if emp_id in [liker.get('emp_id') for liker in likers_hash]:
                return jsonify({'message': 'Already liked'}), 400

            cursor.execute('SELECT CONCAT(first_name, " ", last_name) AS employee_name FROM Employee WHERE emp_id = %s', (emp_id,))
            employee = cursor.fetchone()
            liker_name = employee['employee_name'] if employee else emp_id
            likers_hash.append({'emp_id': emp_id, 'name': liker_name})

            cursor.execute(
                'UPDATE feed SET likers_hash = %s, likes_count = likes_count + 1 WHERE id = %s AND type IN %s',
                (json.dumps(likers_hash), item_id, ('post', 'poll', 'praise'))
            )
            conn.commit()
            cursor.execute('SELECT likes_count, comments_count FROM feed WHERE id = %s AND type IN %s', (item_id, ('post', 'poll', 'praise')))
            counts = cursor.fetchone()
            logger.info(f"Item liked by emp_id: {emp_id}, item_id: {item_id}")
            return jsonify({
                'message': 'Item liked',
                'likes_count': counts['likes_count'],
                'comments_count': counts['comments_count'],
                'likers': likers_hash
            }), 200
    finally:
        conn.close()

# Unlike an item
@feed_bp.route('/item/<int:item_id>/unlike', methods=['POST', 'OPTIONS'])
@jwt_required()
def unlike_item(item_id):
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in unlike_item")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Unliking item for emp_id: {emp_id}, item_id: {item_id}")

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in unlike_item")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT likers_hash, likes_count FROM feed WHERE id = %s AND type IN %s', (item_id, ('post', 'poll', 'praise')))
            item = cursor.fetchone()
            if not item:
                return jsonify({'message': 'Item not found'}), 404

            likers_hash = item['likers_hash'] if item['likers_hash'] else []
            if isinstance(likers_hash, str):
                try:
                    likers_hash = json.loads(likers_hash)
                except json.JSONDecodeError as e:
                    logger.error(f"Failed to parse likers_hash for item_id {item_id}: {e}")
                    likers_hash = []

            updated_likers = [liker for liker in likers_hash if liker.get('emp_id') != emp_id]
            if len(updated_likers) == len(likers_hash):
                return jsonify({'message': 'You have not liked this item'}), 400

            cursor.execute(
                'UPDATE feed SET likers_hash = %s, likes_count = likes_count - 1 WHERE id = %s AND type IN %s',
                (json.dumps(updated_likers), item_id, ('post', 'poll', 'praise'))
            )
            conn.commit()
            cursor.execute('SELECT likes_count, comments_count FROM feed WHERE id = %s AND type IN %s', (item_id, ('post', 'poll', 'praise')))
            counts = cursor.fetchone()
            logger.info(f"Item unliked by emp_id: {emp_id}, item_id: {item_id}")
            return jsonify({
                'message': 'Item unliked',
                'likes_count': counts['likes_count'],
                'comments_count': counts['comments_count'],
                'likers': updated_likers
            }), 200
    finally:
        conn.close()

# Get all items
@feed_bp.route('/items', methods=['GET', 'OPTIONS'])
@jwt_required()
def get_items():
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in get_items")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Fetching items for emp_id: {emp_id}")

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in get_items")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT f.*, e.photo AS employee_photo, r.photo AS recipient_photo FROM feed f LEFT JOIN Employee e ON f.emp_id = e.emp_id LEFT JOIN Employee r ON f.recipient = r.emp_id WHERE f.type IN %s', (('post', 'poll', 'praise'),))
            items = cursor.fetchall()
            current_time = datetime.now(IST)
            result = {
                'posts': [],
                'polls': [],
                'praise': []
            }

            for i in items:
                comments_hash = i['comments_hash'] if i['comments_hash'] else {}
                if isinstance(comments_hash, str):
                    try:
                        comments_hash = json.loads(comments_hash)
                    except json.JSONDecodeError as e:
                        logger.error(f"Failed to parse comments_hash for item_id {i['id']}: {e}")
                        comments_hash = {}

                comments = {}
                for comment_id, comment_data in comments_hash.items():
                    decrypted_content = decrypt_content(comment_data['content']) if comment_data.get('content') else None
                    commenter_id = comment_data.get('commenter_id', comment_id.split('_')[-1])
                    cursor.execute('SELECT photo FROM Employee WHERE emp_id = %s', (commenter_id,))
                    employee = cursor.fetchone()
                    commenter_photo = employee['photo']
                    comments[comment_id] = {
                        'content': decrypted_content if decrypted_content is not None else '[Decryption Failed]',
                        'commenter': comment_data.get('commenter', 'Unknown'),
                        'commenter_id': commenter_id,
                        'commenter_photo': commenter_photo.hex() if commenter_photo else None
                    }

                item_base = {
                    'id': i['id'],
                    'emp_id': i['emp_id'],
                    'employee_name': i['employee_name'],
                    'content': i['content'],
                    'timestamp': i['timestamp'].strftime('%Y-%m-%d %H:%M:%S') if i['timestamp'] else None,
                    'likes_count': i['likes_count'] or 0,
                    'likers': json.loads(i['likers_hash']) if i['likers_hash'] else [],
                    'comments_count': i['comments_count'] or 0,
                    'comments': comments,
                    'employee_photo': i['employee_photo'].hex() if i['employee_photo'] else None
                }

                if i['type'] == 'post':
                    item_base.update({
                        'has_photo': bool(i['photo']),
                        'has_video': bool(i['video']),
                        'photo_mime': i['photo_mime'],
                        'video_mime': i['video_mime']
                    })
                    result['posts'].append(item_base)
                elif i['type'] == 'poll':
                    options = json.loads(i['options_hash']) if i.get('options_hash') else []
                    responses_hash = i['responses_hash'] if i['responses_hash'] else {}
                    if isinstance(responses_hash, str):
                        try:
                            responses_hash = json.loads(responses_hash)
                        except json.JSONDecodeError as e:
                            logger.error(f"Failed to parse responses_hash for poll_id {i['id']}: {e}")
                            responses_hash = {}
                    item_base.update({
                        'options': options,
                        'end_time': (i['timestamp'].replace(tzinfo=IST) + timedelta(days=i.get('duration', 0))).strftime('%Y-%m-%d %H:%M:%S') if i['timestamp'] and i.get('duration') else None,
                        'remaining_days': max(0, (i['timestamp'].replace(tzinfo=IST) + timedelta(days=i.get('duration', 0)) - current_time).days) if i['timestamp'] and i.get('duration') else 0,
                        'votes': {option: list(responses_hash.values()).count(option) for option in options} if responses_hash else {},
                        'total_votes': len(responses_hash)
                    })
                    result['polls'].append(item_base)
                elif i['type'] == 'praise':
                    item_base.update({
                        'recipient': i['recipient'],
                        'recipient_photo': i['recipient_photo'].hex() if i['recipient_photo'] else None
                    })
                    result['praise'].append(item_base)

            logger.debug("Items fetched successfully")
            return jsonify(result)
    finally:
        conn.close()

# Get all employees for praise
@feed_bp.route('/feed/employees', methods=['GET', 'OPTIONS'])
@jwt_required()
def get_employees():
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in get_employees")
        return jsonify({'message': 'Invalid token'}), 401
    logger.debug(f"Fetching employees for emp_id: {emp_id}")

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in get_employees")
        return jsonify({'message': 'Database connection failed'}), 500
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute('SELECT emp_id, CONCAT(first_name, " ", last_name) AS full_name, photo FROM Employee')
            employees = cursor.fetchall()
            emp_list = [{'emp_id': emp['emp_id'], 'full_name': emp['full_name'], 'photo': emp['photo'].hex() if emp['photo'] else None} for emp in employees]
            logger.debug("Employees fetched successfully")
            return jsonify(emp_list)
    finally:
        conn.close()