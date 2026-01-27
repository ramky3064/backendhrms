from flask import Blueprint, request, jsonify, current_app, Response
from flask_jwt_extended import jwt_required, get_jwt_identity
from datetime import datetime
import pymysql
import logging
import mimetypes
import magic
from flask_mail import Mail, Message

# Initialize Blueprint
todo_bp = Blueprint('todo', __name__)

# Use the logger from main.py
logger = logging.getLogger(__name__)

# File upload configuration
ALLOWED_EXTENSIONS = {'py', 'pdf', 'png', 'jpg', 'jpeg', 'js', 'jsx', 'txt'}
MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB

# Initialize Flask-Mail
mail = Mail()

def has_task_access(emp_id):
    try:
        conn = get_db_connection()
        if not conn:
            logger.error("Database connection failed in has_task_access")
            return False
        cursor = conn.cursor()
        cursor.execute("""
            SELECT ur.user_role, e.task_permissions 
            FROM user u 
            JOIN user_role ur ON u.role_id = ur.role_id 
            JOIN Employee e ON u.emp_id = e.emp_id
            WHERE u.emp_id = %s
        """, (emp_id,))
        result = cursor.fetchone()
        conn.close()
        return result and (result['user_role'] in ['Admin', 'Manager', 'HR'] or result['task_permissions'] == 1)
    except Exception as e:
        logger.error(f"Error in has_task_access for emp_id {emp_id}: {e}")
        return False

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def preprocess_text(text):
    return text.lower()

def calculate_daily_rating(completed_tasks, on_time_tasks, total_tasks):
    if total_tasks == 0:
        return 0
    completion_rate = (completed_tasks / total_tasks) * 5  # Max 5 points
    on_time_rate = (on_time_tasks / completed_tasks if completed_tasks > 0 else 0) * 5  # Max 5 points
    return round(min(max(completion_rate + on_time_rate, 1), 10), 2)

def get_month_year():
    now = datetime.now()
    return now.month, now.year

def get_db_connection():
    try:
        conn = pymysql.connect(
            host=current_app.config['MYSQL_HOST'],
            user=current_app.config['MYSQL_USER'],
            password=current_app.config['MYSQL_PASSWORD'],
            database=current_app.config['MYSQL_DB'],
            port=current_app.config['MYSQL_PORT'],
            cursorclass=pymysql.cursors.DictCursor,
            connect_timeout=current_app.config['MYSQL_CONNECT_TIMEOUT']
        )
        cursor = conn.cursor()
        cursor.execute("SET SESSION time_zone = '+05:30'")
        conn.commit()
        cursor.close()
        return conn
    except pymysql.MySQLError as e:
        logger.error(f"Error connecting to the database in get_db_connection: {e}")
        return None

def send_task_assignment_email(emp_id, task_title, description, deadline):
    """Send email notification to employee about task assignment."""
    try:
        conn = get_db_connection()
        if not conn:
            logger.error("Database connection failed in send_task_assignment_email")
            return False
        cursor = conn.cursor()
        cursor.execute("SELECT email, first_name, last_name FROM Employee WHERE emp_id = %s", (emp_id,))
        employee = cursor.fetchone()
        conn.close()

        if not employee or not employee['email']:
            logger.error(f"No valid email found for emp_id {emp_id}")
            return False

        msg = Message(
            subject="Cofomo Tech Pvt. Ltd. - New Task Assigned",
            sender=("Cofomo Tech Pvt. Ltd.", current_app.config['MAIL_USERNAME']),
            recipients=[employee['email']]
        )

        msg.html = f"""
<!DOCTYPE html>
<html>
<head>
  <meta charset="UTF-8">
  <style>
    body {{
      font-family: Arial, sans-serif;
      color: #333;
      margin: 0;
      padding: 0;
    }}
    .container {{
      border: 2px solid black;
      padding: 10px;
      width: 90%;
      max-width: 600px;
      margin: 20px auto;
      box-sizing: border-box;
    }}
    .task-title {{
      font-size: 20px;
      font-weight: bold;
      color: #1a73e8;
      margin: 10px 0;
    }}
    .task-details {{
      margin: 10px 0;
    }}
    @media screen and (max-width: 768px) {{
      .task-title {{
        font-size: 18px;
      }}
      .container {{
        padding: 8px;
      }}
    }}
    @media screen and (max-width: 480px) {{
      .task-title {{
        font-size: 16px;
      }}
      .container {{
        padding: 6px;
      }}
    }}
  </style>
</head>
<body>
  <div class="container">
    <p>Dear {employee['first_name']} {employee['last_name']},</p>
    <p>A new task has been assigned to you:</p>
    <p class="task-title">{task_title}</p>
    <p class="task-details"><strong>Description:</strong> {description}</p>
    <p class="task-details"><strong>Deadline:</strong> {deadline}</p>
    <p>Please log in to the HRMS portal to view and manage your tasks.</p>
    <p>Best regards,<br>
      <strong>Cofomo Tech Pvt. Ltd. HR Team</strong><br>
      {current_app.config['MAIL_USERNAME']}
    </p>
  </div>
</body>
</html>
"""

        mail.send(msg)
        logger.info(f"Task assignment email sent to {employee['email']} for task '{task_title}'")
        return True
    except Exception as e:
        logger.error(f"Failed to send task assignment email to emp_id {emp_id}: {e}")
        return False

@todo_bp.route('/set_task_permission', methods=['POST'])
@jwt_required()
def set_task_permission():
    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in set_task_permission")
        return jsonify({'error': 'Invalid or expired token'}), 401

    if not has_task_access(emp_id):
        logger.info(f"Unauthorized task permission attempt by emp_id {emp_id}")
        return jsonify({'error': 'Unauthorized: Only Admin, HR, or Manager can set task permissions.'}), 403

    data = request.get_json()
    target_emp_id = data.get('emp_id')
    permission = data.get('task_permission')  # Should be 1 or None/null to remove permission

    if not target_emp_id or permission not in [1, None, '']:
        logger.error("Missing or invalid fields in set_task_permission")
        return jsonify({'error': 'Missing or invalid fields'}), 400

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in set_task_permission")
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE Employee 
            SET task_permissions = %s 
            WHERE emp_id = %s
        """, (permission, target_emp_id))
        conn.commit()
        logger.info(f"Task permission set to '{permission}' for emp_id {target_emp_id} by emp_id {emp_id}")
        return jsonify({
            'message': f"Task permission updated for emp_id {target_emp_id}",
            'emp_id': target_emp_id
        }), 200
    except Exception as e:
        conn.rollback()
        logger.error(f"Database error in set_task_permission: {e}")
        return jsonify({'error': f"Database error: {str(e)}"}), 500
    finally:
        if conn:
            conn.close()

@todo_bp.route('/todo/employees', methods=['GET'])
@jwt_required()
def get_all_employees():
    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in get_all_employees")
        return jsonify({'error': 'Invalid or expired token'}), 401
    
    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in get_all_employees")
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT ur.user_role 
            FROM user u 
            JOIN user_role ur ON u.role_id = ur.role_id 
            WHERE u.emp_id = %s
        """, (emp_id,))
        role_result = cursor.fetchone()
        user_role = role_result['user_role'] if role_result else None
        logger.info(f"User role for emp_id {emp_id}: {user_role}")

        employees = []
        if user_role in ['Admin', 'HR', 'Manager']:
            cursor.execute("""
                SELECT emp_id, first_name, last_name, designation, department, task_permissions 
                FROM Employee
            """)
            employees = cursor.fetchall()
        else:
            cursor.execute("""
                SELECT task_permissions 
                FROM Employee 
                WHERE emp_id = %s
            """, (emp_id,))
            emp_result = cursor.fetchone()
            logger.info(f"Task permissions for emp_id {emp_id}: {emp_result}")
            if emp_result and emp_result['task_permissions'] == 1:
                cursor.execute("""
                    SELECT DISTINCT e.emp_id, e.first_name, e.last_name, e.designation, e.department, e.task_permissions
                    FROM Employee e
                    JOIN project_employee_roles per ON e.emp_id = per.emp_id
                    WHERE per.project_id IN (
                        SELECT project_id 
                        FROM project_employee_roles 
                        WHERE emp_id = %s AND role = 'TL'
                    )
                    AND per.role = 'Employee'
                """, (emp_id,))
                employees = cursor.fetchall()
            cursor.execute("""
                SELECT emp_id, first_name, last_name, designation, department, task_permissions 
                FROM Employee 
                WHERE emp_id = %s
            """, (emp_id,))
            current_emp = cursor.fetchone()
            if current_emp and not any(emp['emp_id'] == current_emp['emp_id'] for emp in employees):
                employees.append(current_emp)
        
        logger.info(f"Employees fetched for emp_id {emp_id}: {[emp['emp_id'] for emp in employees]}")
        formatted_employees = [{
            'emp_id': row['emp_id'],
            'name': f"{row['first_name']} {row['last_name']}",
            'designation': row['designation'],
            'department': row['department'],
            'task_permissions': row['task_permissions']
        } for row in employees]
        return jsonify({'employees': formatted_employees}), 200
    except Exception as e:
        logger.error(f"Database error in get_all_employees: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        if conn:
            conn.close()

@todo_bp.route('/tasks', methods=['GET'])
@jwt_required()
def get_all_tasks():
    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in get_all_tasks")
        return jsonify({'error': 'Invalid or expired token'}), 401

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in get_all_tasks")
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        has_access = has_task_access(emp_id)
        if has_access:
            cursor.execute("""
                SELECT t.id, t.task_title, t.description, t.deadline, t.status,
                       CONCAT(eb.first_name, ' ', eb.last_name) AS assigned_by,
                       t.assigned_to, t.created_at, t.updated_at,
                       CASE WHEN t.submission_file IS NOT NULL THEN 1 ELSE 0 END AS has_submission,
                       t.submission_filename
                FROM task t
                JOIN Employee eb ON t.assigned_by = eb.emp_id
                ORDER BY t.created_at DESC
            """)
        else:
            cursor.execute("""
                SELECT t.id, t.task_title, t.description, t.deadline, t.status,
                       CONCAT(eb.first_name, ' ', eb.last_name) AS assigned_by,
                       t.assigned_to, t.created_at, t.updated_at,
                       CASE WHEN t.submission_file IS NOT NULL THEN 1 ELSE 0 END AS has_submission,
                       t.submission_filename
                FROM task t
                JOIN Employee eb ON t.assigned_by = eb.emp_id
                WHERE t.assigned_to = %s OR t.assigned_by = %s
                ORDER BY t.created_at DESC
            """, (emp_id, emp_id))
        tasks = cursor.fetchall()
        if not tasks:
            return jsonify([]), 204
        return jsonify({'tasks': tasks}), 200
    except Exception as e:
        logger.error(f"Database error in get_all_tasks: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        if conn:
            conn.close()


@todo_bp.route('/assign_task', methods=['POST'])
@jwt_required()
def assign_task():
    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in assign_task")
        return jsonify({'error': 'Invalid or expired token'}), 401

    if not has_task_access(emp_id):
        logger.info(f"Unauthorized task assignment attempt by emp_id {emp_id}")
        return jsonify({'error': 'Unauthorized: Only Admin, HR, Manager, or TL can assign tasks.'}), 403

    data = request.get_json()
    title = data.get('task_title')
    description = data.get('description')
    deadline = data.get('deadline')
    assigned_to_list = data.get('assigned_to')

    if not (title and description and deadline and assigned_to_list):
        logger.error("Missing required fields in assign_task")
        return jsonify({'error': 'Missing required fields'}), 400

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in assign_task")
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        failed_emails = []
        for assigned_to in assigned_to_list:
            cursor.execute("""
                INSERT INTO task (
                    task_title, description, deadline, status,
                    assigned_by, assigned_to
                )
                VALUES (%s, %s, %s, 'Assigned', %s, %s)
            """, (title, description, deadline, emp_id, assigned_to))
            
            # Get the task_id of the newly inserted task
            task_id = cursor.lastrowid

            cursor.execute("""
                INSERT INTO employee_rating (emp_id, date, total_tasks)
                VALUES (%s, CURDATE(), 1)
                ON DUPLICATE KEY UPDATE total_tasks = total_tasks + 1
            """, (assigned_to,))

            month, year = get_month_year()
            cursor.execute("""
                INSERT INTO monthly_rating (emp_id, month, year, total_tasks)
                VALUES (%s, %s, %s, 1)
                ON DUPLICATE KEY UPDATE total_tasks = total_tasks + 1
            """, (assigned_to, month, year))

            # Send email notification to the assigned employee
            if not send_task_assignment_email(assigned_to, title, description, deadline):
                failed_emails.append(assigned_to)

        conn.commit()
        logger.info(f"Task '{title}' assigned successfully by emp_id {emp_id}")
        response = {'message': 'Task(s) assigned successfully'}
        if failed_emails:
            response['warning'] = f"Failed to send email notifications to emp_id(s): {', '.join(failed_emails)}"
        return jsonify(response), 201
    except Exception as e:
        conn.rollback()
        logger.error(f"Database error in assign_task: {e}")
        return jsonify({'error': f"Database error: {str(e)}"}), 500
    finally:
        if conn:
            conn.close()

@todo_bp.route('/send_task_email/<int:task_id>', methods=['POST'])
@jwt_required()
def send_task_email(task_id):
    """Send or resend task assignment email for a specific task."""
    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in send_task_email")
        return jsonify({'error':'Invalid or expired token'}), 401

    if not has_task_access(emp_id):
        logger.info(f"Unauthorized task email send attempt by emp_id {emp_id} for task_id {task_id}")
        return jsonify({'error': 'Unauthorized: Only Admin, HR, Manager, or TL can send task emails.'}), 403

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in send_task_email")
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT task_title, description, deadline, assigned_to
            FROM task
            WHERE id = %s
        """, (task_id,))
        task = cursor.fetchone()
        
        if not task:
            logger.error(f"Task {task_id} not found in send_task_email")
            return jsonify({'error': 'Task not found'}), 404

        success = send_task_assignment_email(
            task['assigned_to'],
            task['task_title'],
            task['description'],
            task['deadline']
        )

        if success:
            logger.info(f"Task assignment email sent for task_id {task_id} to emp_id {task['assigned_to']}")
            return jsonify({'message': 'Task assignment email sent successfully'}), 200
        else:
            logger.error(f"Failed to send task assignment email for task_id {task_id}")
            return jsonify({'error': 'Failed to send task assignment email'}), 500

    except Exception as e:
        logger.error(f"Error in send_task_email for task_id {task_id}: {e}")
        return jsonify({'error': str(e)}), 500
    finally:
        if conn:
            conn.close()

@todo_bp.route('/update_task_status', methods=['POST'])
@jwt_required()
def update_task_status():
    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in update_task_status")
        return jsonify({'error': 'Invalid or expired token'}), 401

    data = request.get_json()
    task_id = data.get('task_id')
    new_status = data.get('status')

    if not task_id or not new_status:
        logger.error("Missing fields in update_task_status")
        return jsonify({"error": "Missing fields"}), 400

    if new_status not in ['Assigned', 'In Progress', 'Completed']:
        logger.error(f"Invalid status value '{new_status}' in update_task_status")
        return jsonify({"error": "Invalid status value"}), 400

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in update_task_status")
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute("SELECT assigned_to FROM task WHERE id = %s", (task_id,))
        row = cursor.fetchone()
        if not row:
            return jsonify({"error": "Task not found"}), 404
        if row['assigned_to'] != emp_id:
            logger.info(f"Unauthorized task status update attempt by emp_id {emp_id} for task_id {task_id}")
            return jsonify({"error": "You are not authorized to update this task"}), 403

        cursor.execute("UPDATE task SET status = %s WHERE id = %s", (new_status, task_id))
        conn.commit()
        logger.info(f"Task status updated to '{new_status}' for task_id {task_id} by emp_id {emp_id}")
        return jsonify({"message": f"Task status updated to '{new_status}'"}), 200
    except Exception as e:
        conn.rollback()
        logger.error(f"Database error in update_task_status: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        if conn:
            conn.close()

@todo_bp.route('/submit_task', methods=['POST'])
@jwt_required()
def submit_task():
    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in submit_task")
        return jsonify({'error': 'Invalid or expired token'}), 401

    task_id = request.form.get('task_id')
    if 'file' not in request.files:
        logger.error("No file part in submit_task")
        return jsonify({"error": "No file part"}), 400

    file = request.files['file']
    if file.filename == '':
        logger.error("No file selected in submit_task")
        return jsonify({"error": "No file selected"}), 400

    if not allowed_file(file.filename):
        logger.error(f"Invalid file format for file {file.filename} in submit_task")
        return jsonify({"error": "Invalid file format"}), 400

    file_data = file.read()
    if len(file_data) > MAX_FILE_SIZE:
        logger.error(f"File exceeds 10MB limit in submit_task: {file.filename}")
        return jsonify({"error": "File exceeds 10MB limit"}), 400

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in submit_task")
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT assigned_by, assigned_to, deadline, status 
            FROM task 
            WHERE id = %s AND assigned_to = %s
        """, (task_id, emp_id))
        row = cursor.fetchone()
        if not row:
            return jsonify({"error": "Task not found or unauthorized"}), 403
        if row['status'] == 'Completed':
            return jsonify({"error": "Task already completed"}), 400

        deadline = row['deadline']
        now = datetime.now()
        is_on_time = 1 if now <= deadline else 0

        cursor.execute("""
            UPDATE task 
            SET status = 'Completed',
                submission_file = %s,
                submission_filename = %s,
                updated_at = %s
            WHERE id = %s AND assigned_to = %s
        """, (file_data, file.filename, now, task_id, emp_id))

        cursor.execute("""
            INSERT INTO employee_rating (emp_id, date, total_tasks, completed_tasks, on_time_tasks)
            VALUES (%s, CURDATE(), 0, 1, %s)
            ON DUPLICATE KEY UPDATE 
                completed_tasks = completed_tasks + 1,
                on_time_tasks = on_time_tasks + %s,
                daily_rating = %s
        """, (emp_id, is_on_time, is_on_time, calculate_daily_rating(completed_tasks=1, on_time_tasks=is_on_time, total_tasks=1)))

        month, year = get_month_year()
        cursor.execute("""
            INSERT INTO monthly_rating (emp_id, month, year, total_tasks, completed_tasks, on_time_tasks)
            VALUES (%s, %s, %s, 0, 1, %s)
            ON DUPLICATE KEY UPDATE 
                completed_tasks = completed_tasks + 1,
                on_time_tasks = on_time_tasks + %s,
                monthly_rating = %s
        """, (emp_id, month, year, is_on_time, is_on_time, calculate_daily_rating(completed_tasks=1, on_time_tasks=is_on_time, total_tasks=1)))

        financial_year = year if month >= 4 else year - 1
        cursor.execute("""
            INSERT INTO yearly_rating (emp_id, financial_year, yearly_rating)
            VALUES (%s, %s, 0.00)
            ON DUPLICATE KEY UPDATE yearly_rating = 0.00
        """, (emp_id, financial_year))

        cursor.execute("""
            UPDATE yearly_rating yr
            SET yearly_rating = (
                SELECT ROUND(AVG(monthly_rating), 2)
                FROM monthly_rating mr
                WHERE mr.emp_id = yr.emp_id
                AND (
                    (mr.year = %s AND mr.month >= 4) OR 
                    (mr.year = %s AND mr.month < 4)
                )
            )
            WHERE yr.emp_id = %s AND yr.financial_year = %s
        """, (financial_year, financial_year + 1, emp_id, financial_year))

        cursor.execute("SELECT * FROM monthly_rating WHERE emp_id = %s AND month = %s AND year = %s", (emp_id, month, year))
        monthly_result = cursor.fetchone()
        cursor.execute("SELECT * FROM yearly_rating WHERE emp_id = %s AND financial_year = %s", (emp_id, financial_year))
        yearly_result = cursor.fetchone()

        conn.commit()
        logger.info(f"Task ID {task_id} submitted by emp_id {emp_id} with filename {file.filename}")
        return jsonify({
            "message": "Task submitted and marked as completed",
            "emp_id": emp_id,
            "task_id": task_id,
            "is_on_time": is_on_time,
            "monthly_rating_update": monthly_result,
            "yearly_rating_update": yearly_result
        }), 200
    except Exception as e:
        conn.rollback()
        logger.error(f"Database error in submit_task: {e}", exc_info=True)
        return jsonify({"error": f"Database error: {str(e)}"}), 500
    finally:
        if conn:
            conn.close()

@todo_bp.route('/view_submission/<int:task_id>', methods=['GET'])
@jwt_required()
def view_submission(task_id):
    emp_id = get_jwt_identity()
    logger.info(f"Attempting to view submission for task_id {task_id} by emp_id {emp_id}")
    if not emp_id:
        logger.error("Invalid or expired token in view_submission")
        return jsonify({'error': 'Invalid or expired token'}), 401

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in view_submission")
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT assigned_by, assigned_to, submission_file, submission_filename 
            FROM task 
            WHERE id = %s
            """,
            (task_id,)
        )
        task = cursor.fetchone()
        logger.info(f"Task data for task_id {task_id}: {task}")
        if not task:
            logger.error(f"Task {task_id} not found")
            return jsonify({"error": "Task not found"}), 404
        # Allow access if the user is the task's assigned_to, assigned_by, or has Admin/HR/Manager/TL role
        if task['assigned_to'] != emp_id and task['assigned_by'] != emp_id and not has_task_access(emp_id):
            logger.info(f"Unauthorized access attempt by emp_id {emp_id} for task_id {task_id}, assigned_by: {task['assigned_by']}, assigned_to: {task['assigned_to']}")
            return jsonify({"error": "Unauthorized access"}), 403
        if not task['submission_file']:
            logger.info(f"No submission file for task_id {task_id}")
            return jsonify({"error": "No file submitted for this task yet"}), 404

        mime = magic.Magic(mime=True)
        mimetype = mime.from_buffer(task['submission_file'])
        filename = task['submission_filename'] if task['submission_filename'] else f"task_submission_{task_id}.bin"

        return Response(
            task['submission_file'],
            mimetype=mimetype,
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )
    except Exception as e:
        logger.error(f"Error in view_submission for task_id {task_id}: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        if conn:
            conn.close()

@todo_bp.route('/employee_ratings/<string:emp_id>', methods=['GET'])
@jwt_required()
def get_employee_ratings(emp_id):
    actor_emp_id = get_jwt_identity()
    if not actor_emp_id:
        logger.error("Invalid or expired token in get_employee_ratings")
        return jsonify({'error': 'Invalid or expired token'}), 401

    if not has_task_access(actor_emp_id) and actor_emp_id != emp_id:
        logger.info(f"Unauthorized access attempt by emp_id {actor_emp_id} for ratings of emp_id {emp_id}")
        return jsonify({'error': 'Unauthorized: You can only view your own ratings or need Admin/HR/Manager/TL role'}), 403

    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in get_employee_ratings")
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT date, total_tasks, completed_tasks, on_time_tasks, daily_rating
            FROM employee_rating
            WHERE emp_id = %s
            ORDER BY date DESC
        """, (emp_id,))
        daily_ratings = cursor.fetchall()

        cursor.execute("""
            SELECT month, year, total_tasks, completed_tasks, on_time_tasks, monthly_rating
            FROM monthly_rating
            WHERE emp_id = %s
            ORDER BY year DESC, month DESC
        """, (emp_id,))
        monthly_ratings = cursor.fetchall()

        cursor.execute("""
            SELECT financial_year, yearly_rating
            FROM yearly_rating
            WHERE emp_id = %s
            ORDER BY financial_year DESC
        """, (emp_id,))
        yearly_ratings = cursor.fetchall()

        return jsonify({
            'daily_ratings': daily_ratings,
            'monthly_ratings': monthly_ratings,
            'yearly_ratings': yearly_ratings
        }), 200 if any([daily_ratings, monthly_ratings, yearly_ratings]) else 204
    except Exception as e:
        logger.error(f"Database error in get_employee_ratings for emp_id {emp_id}: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        if conn:
            conn.close()