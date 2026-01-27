from flask import Blueprint, request, jsonify, current_app
import pymysql
from logging.handlers import RotatingFileHandler



feedback_bp = Blueprint('feedback', __name__)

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
        cursor = conn.cursor()
        cursor.execute("SET SESSION time_zone = '+05:30'")
        conn.commit()
        cursor.close()
        return conn
    except pymysql.MySQLError as e:
        # logger.error(f"Error connecting to the database: {e}")
        return None

def _safe_close_conn(conn, route_path="<unknown_route>"):
    if conn:
        try:
            conn.close()
            # logger.debug(f"DB connection closed for {route_path}")
        except Exception as e:
            # logger.warning(f"Error closing DB connection in {route_path}: {e}")
            pass
# -------- Submit Anonymous Feedback --------
@feedback_bp.route('/feedback', methods=['POST'])
def submit_feedback():
    data = request.get_json()
    message = data.get('message')

    if not message:
        return jsonify({'error': 'Feedback message is required'}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO feedback (emp_id, name, message) VALUES (%s, %s, %s)",
            ("Anonymous", "Anonymous", message)
        )
        conn.commit()
        return jsonify({'message': 'Feedback Submitted'}), 201
    except Exception as e:
        conn.rollback()
        return jsonify({'error': f'Error submitting feedback: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

# -------- View All Feedbacks --------
@feedback_bp.route('/feedbacks', methods=['GET'])
def view_feedbacks():
    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name, message, submitted_at FROM feedback ORDER BY submitted_at DESC")
        feedbacks = cursor.fetchall()
        return jsonify({'feedbacks': feedbacks}), 200
    except Exception as e:
        return jsonify({'error': f'Failed to fetch feedbacks: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)

# -------- Delete Feedback by ID --------
@feedback_bp.route('/delete_feedback/<int:feedback_id>', methods=['DELETE'])
def delete_feedback(feedback_id):
    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM feedback WHERE id = %s", (feedback_id,))
        existing = cursor.fetchone()

        if not existing:
            return jsonify({'error': f'Feedback with ID {feedback_id} not found'}), 404

        cursor.execute("DELETE FROM feedback WHERE id = %s", (feedback_id,))
        conn.commit()
        return jsonify({'message': f'Feedback with ID {feedback_id} deleted successfully'}), 200
    except Exception as e:
        conn.rollback()
        return jsonify({'error': f'Failed to delete feedback: {str(e)}'}), 500
    finally:
        _safe_close_conn(conn, request.path)
