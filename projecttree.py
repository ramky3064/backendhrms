from flask import Blueprint, request, jsonify, current_app
from flask_jwt_extended import jwt_required, get_jwt_identity
from flask_mail import Mail, Message
import pymysql
from datetime import datetime
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import os
from dotenv import load_dotenv

# Initialize Blueprint
project_tree_bp = Blueprint('projecttree', __name__)

# Initialize Flask-Mail
mail = Mail()

# Load environment variables
load_dotenv()

# Setup logger
logger = logging.getLogger(__name__)
if not logger.handlers:
    log_dir = Path('logs')
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / 'hrms.log'
    handler = RotatingFileHandler(log_file, maxBytes=5*1024*1024, backupCount=3)
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s: %(message)s'))
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s: %(message)s'))
    logger.addHandler(console_handler)

# ---------------- Database Connection ----------------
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
        logger.error(f"Error connecting to the database: {e}")
        return None

# ---------------- Check Role Access ----------------
def has_project_access(emp_id):
    try:
        conn = get_db_connection()
        if not conn:
            logger.error("Database connection failed in has_project_access")
            return False
        try:
            cursor = conn.cursor()
            # Check user_role for Admin or HR
            cursor.execute("""
                SELECT ur.user_role
                FROM user u
                JOIN user_role ur ON u.role_id = ur.role_id
                WHERE u.emp_id = %s
            """, (emp_id,))
            result = cursor.fetchone()
            if result and result['user_role'] in ['Admin', 'HR']:
                return True
            # Check project_employee_roles for Project Manager
            cursor.execute("""
                SELECT role
                FROM project_employee_roles
                WHERE LOWER(emp_id) = LOWER(%s) AND role = 'Project Manager'
            """, (emp_id,))
            result = cursor.fetchone()
            return result is not None
        finally:
            if conn:
                try:
                    conn.close()
                    logger.debug("Database connection closed successfully in has_project_access")
                except pymysql.err.Error as e:
                    logger.error(f"Error closing connection in has_project_access: {e}")
        return False
    except Exception as e:
        logger.error(f"Error in has_project_access for emp_id {emp_id}: {e}")
        return False

# ---------------- Check Multi-Project Allowed Roles ----------------
def can_be_in_multiple_projects(role):
    return role.strip().lower() in ['project manager', 'hr', 'tl', 'team lead']

# ---------------- Validate Role ----------------
def validate_role(role):
    valid_roles = ['Project Manager', 'HR', 'TL', 'Employee']
    normalized_role = role.strip().lower()
    role_map = {
        'project manager': 'Project Manager',
        'hr': 'HR',
        'tl': 'TL',
        'team lead': 'TL',
        'employee': 'Employee'
    }
    if normalized_role not in role_map:
        return None
    return role_map[normalized_role]

# ---------------- Map Role to Task Permissions ----------------
def get_task_permission(role):
    normalized_role = role.strip().lower()
    return 1 if normalized_role in ['tl', 'team lead'] else None

# ---------------- Send Assignment Email ----------------
def send_assignment_email(emp_id, project_name, role):
    """Send email notification to employee about project assignment."""
    try:
        conn = get_db_connection()
        if not conn:
            logger.error("Database connection failed in send_assignment_email")
            return False
        cursor = conn.cursor()
        cursor.execute("SELECT email, first_name, last_name FROM Employee WHERE LOWER(emp_id) = LOWER(%s)", (emp_id,))
        employee = cursor.fetchone()
        conn.close()
        if not employee or not employee['email']:
            logger.error(f"No valid email found for emp_id {emp_id}")
            return False
        if not current_app.config.get('MAIL_USERNAME'):
            logger.warning(f"MAIL_USERNAME configuration is missing; skipping email to {employee['email']} for project {project_name}")
            return False
        msg = Message(
            subject="Cofomo Tech Pvt. Ltd. - New Project Assignment",
            sender=("Cofomo Tech Pvt. Ltd. HR Team", current_app.config['MAIL_USERNAME']),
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
    .project-title {{
      font-size: 20px;
      font-weight: bold;
      color: #1a73e8;
      margin: 10px 0;
    }}
    .project-details {{
      margin: 10px 0;
    }}
    @media screen and (max-width: 768px) {{
      .project-title {{
        font-size: 18px;
      }}
      .container {{
        padding: 8px;
      }}
    }}
    @media screen and (max-width: 480px) {{
      .project-title {{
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
    <p>You have been assigned to a new project:</p>
    <p class="project-title">{project_name}</p>
    <p class="project-details"><strong>Role:</strong> {role}</p>
    <p>Your contributions are vital to the success of this project, and we look forward to your valuable input and expertise.</p>
    <p>Please log in to the HRMS portal to view and manage your project assignments.</p>
    <p>Best regards,<br>
      <strong>Cofomo Tech Pvt. Ltd. HR Team</strong><br>
      {current_app.config['MAIL_USERNAME']}
    </p>
  </div>
</body>
</html>
"""
        mail.send(msg)
        logger.info(f"Project assignment email sent to {employee['email']} for project '{project_name}' as {role}")
        return True
    except Exception as e:
        logger.error(f"Failed to send project assignment email to emp_id {emp_id}: {str(e)}", exc_info=True)
        return False

# -------------------- API: Assign Employees to Project --------------------
@project_tree_bp.route('/projects/<int:project_id>/assign', methods=['POST'])
@jwt_required()
def assign_employee_to_project(project_id):
    logger.info("Running project_tree.py version with atomic task_permissions update (2025-08-19 v4)")
    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in assign_employee_to_project")
        return jsonify({'error': 'Invalid or expired token'}), 401
    if not has_project_access(emp_id):
        logger.info(f"Unauthorized access attempt by emp_id {emp_id} in assign_employee_to_project")
        return jsonify({'error': 'Unauthorized: Only Admin, HR, or Project Manager can assign project roles'}), 403
    data = request.get_json()
    employees = data.get('employees')
    assigned_by = data.get('assigned_by')
    if not employees or not isinstance(employees, list) or not assigned_by:
        logger.error("Invalid request data: employees (list) and assigned_by are required")
        return jsonify({"error": "employees (list) and assigned_by are required"}), 400
    if str(assigned_by) != str(emp_id):
        logger.error(f"assigned_by {assigned_by} does not match authenticated user {emp_id}")
        return jsonify({"error": "assigned_by must match the authenticated user"}), 403
    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in assign_employee_to_project")
        return jsonify({'error': 'Database connection failed'}), 500
    try:
        cursor = conn.cursor()
        # Check if project exists and get project name
        cursor.execute("SELECT project_id, project_name FROM projects WHERE project_id = %s", (project_id,))
        project = cursor.fetchone()
        if not project:
            logger.error(f"Project ID {project_id} not found")
            return jsonify({"error": "Project not found"}), 404
        project_name = project['project_name']
        # Validate and assign employees
        valid_assignments = []
        email_assignments = []
        errors = []
        for emp in employees:
            employee_id = emp.get('emp_id')
            role = emp.get('role')
            if not all([employee_id, role]):
                logger.warning(f"Invalid employee data: emp_id={employee_id}, role={role}")
                errors.append({"emp_id": employee_id, "error": "emp_id and role are required"})
                continue
            # Validate role against project_employee_roles enum
            validated_role = validate_role(role)
            if not validated_role:
                logger.warning(f"Invalid role '{role}' for emp_id {employee_id}")
                errors.append({"emp_id": employee_id, "error": f"Invalid role '{role}'. Must be one of: Project Manager, HR, TL, Employee"})
                continue
            # Validate employee existence with case-insensitive check
            cursor.execute("SELECT emp_id, first_name, last_name, email, task_permissions FROM Employee WHERE LOWER(emp_id) = LOWER(%s)", (employee_id,))
            employee = cursor.fetchone()
            if not employee:
                logger.warning(f"Employee ID {employee_id} not found in Employee table")
                errors.append({"emp_id": employee_id, "error": "Employee not found"})
                continue
            # Store the exact emp_id from the database
            employee_id = employee['emp_id']
            logger.debug(f"Employee {employee_id} found with task_permissions={employee['task_permissions']}, input role='{role}', validated role='{validated_role}'")
            # Check if employee can be assigned to multiple projects
            if not can_be_in_multiple_projects(validated_role):
                cursor.execute("""
                    SELECT COUNT(*) as count
                    FROM project_employee_roles
                    WHERE LOWER(emp_id) = LOWER(%s)
                """, (employee_id,))
                project_count = cursor.fetchone()['count']
                if project_count > 0:
                    logger.warning(f"Employee {employee_id} is already assigned to a project")
                    errors.append({"emp_id": employee_id, "error": "Employees can only be assigned to one project"})
                    continue
            # Update task_permissions only for TL role and if not already set
            task_permission = get_task_permission(role)
            if task_permission is not None and employee['task_permissions'] != 1:
                logger.debug(f"Attempting to update task_permissions to '{task_permission}' for emp_id {employee_id} with role '{role}'")
                cursor.execute("""
                    UPDATE Employee
                    SET task_permissions = %s
                    WHERE LOWER(emp_id) = LOWER(%s)
                """, (task_permission, employee_id))
                rows_affected = cursor.rowcount
                if rows_affected == 0:
                    logger.error(f"Failed to update task_permissions for emp_id {employee_id}, task_permissions={task_permission}")
                    cursor.execute("SELECT emp_id, task_permissions FROM Employee WHERE LOWER(emp_id) = LOWER(%s)", (employee_id,))
                    post_update = cursor.fetchone()
                    logger.debug(f"Post-update Employee state: {post_update}")
                    errors.append({"emp_id": employee_id, "error": f"Failed to update task permissions in Employee table (task_permissions={task_permission})"})
                    continue
                # Verify update success
                cursor.execute("SELECT emp_id, task_permissions FROM Employee WHERE LOWER(emp_id) = LOWER(%s)", (employee_id,))
                post_update = cursor.fetchone()
                logger.debug(f"Post-update Employee state: {post_update}")
                if post_update['task_permissions'] != task_permission:
                    logger.error(f"Task permissions mismatch for emp_id {employee_id}: expected {task_permission}, got {post_update['task_permissions']}")
                    errors.append({"emp_id": employee_id, "error": f"Task permissions not set correctly (expected {task_permission}, got {post_update['task_permissions']})"})
                    continue
            elif task_permission is None:
                logger.debug(f"No task_permissions update needed for emp_id {employee_id} with role '{role}'")
            # Only add to valid_assignments if task_permissions update (if needed) succeeds
            valid_assignments.append((project_id, employee_id, validated_role, assigned_by, datetime.now()))
            email_assignments.append({
                'emp_id': employee_id,
                'project_name': project_name,
                'role': validated_role
            })
        if errors:
            conn.rollback()
            logger.info(f"Assignment errors: {errors}")
            return jsonify({"errors": errors, "message": "Some assignments failed"}), 400
        if not valid_assignments:
            logger.error("No valid employees to assign")
            return jsonify({"error": "No valid employees to assign"}), 400
        # Insert valid assignments
        for assignment in valid_assignments:
            cursor.execute("""
                INSERT INTO project_employee_roles (project_id, emp_id, role, assigned_by, assigned_at)
                VALUES (%s, %s, %s, %s, %s)
            """, assignment)
        conn.commit()
        # Send email notifications and track outcomes
        email_results = []
        failed_emails = []
        for assignment in email_assignments:
            success = send_assignment_email(
                emp_id=assignment['emp_id'],
                project_name=assignment['project_name'],
                role=assignment['role']
            )
            email_results.append({
                'emp_id': assignment['emp_id'],
                'success': success,
                'message': 'Email sent successfully' if success else 'Failed to send email'
            })
            if not success:
                failed_emails.append(assignment['emp_id'])
        logger.info(f"Successfully assigned {len(valid_assignments)} employees to project {project_id}")
        response = {
            "message": "Employees assigned to project successfully",
            "assigned_employees": len(valid_assignments),
            "email_results": email_results
        }
        if failed_emails:
            response['warning'] = f"Failed to send email notifications to emp_id(s): {', '.join(failed_emails)}"
        return jsonify(response), 201
    except pymysql.MySQLError as e:
        conn.rollback()
        logger.error(f"Database error in assign_employee_to_project: {e}", exc_info=True)
        if e.args[0] == 1062:
            return jsonify({'error': 'Duplicate assignment detected'}), 409
        return jsonify({'error': f'Database error: {str(e)}'}), 500
    except Exception as e:
        conn.rollback()
        logger.error(f"Unexpected error in assign_employee_to_project: {e}", exc_info=True)
        return jsonify({'error': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        if conn:
            try:
                conn.close()
                logger.debug("Database connection closed successfully in assign_employee_to_project")
            except pymysql.err.Error as e:
                logger.error(f"Error closing connection in assign_employee_to_project: {e}")

# -------------------- API: Edit Project Employees --------------------
@project_tree_bp.route('/projects/<int:project_id>/edit', methods=['PUT'])
@jwt_required()
def edit_project_employees(project_id):
    logger.info("Running edit_project_employees (2025-08-19 v5)")
    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in edit_project_employees")
        return jsonify({'error': 'Invalid or expired token'}), 401
    if not has_project_access(emp_id):
        logger.info(f"Unauthorized access attempt by emp_id {emp_id} in edit_project_employees")
        return jsonify({'error': 'Unauthorized: Only Admin, HR, or Project Manager can edit project roles'}), 403
    data = request.get_json()
    employees = data.get('employees')
    if not employees or not isinstance(employees, list):
        logger.error("Invalid request data: employees (list) is required")
        return jsonify({"error": "employees (list) is required"}), 400
    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in edit_project_employees")
        return jsonify({'error': 'Database connection failed'}), 500
    try:
        cursor = conn.cursor()
        # Check if project exists
        cursor.execute("SELECT * FROM projects WHERE project_id = %s", (project_id,))
        if cursor.fetchone() is None:
            logger.error(f"Project ID {project_id} not found")
            return jsonify({"error": "Project not found"}), 404
        # Process employee edits
        valid_updates = []
        valid_deletions = []
        errors = []
        for emp in employees:
            employee_id = emp.get('emp_id')
            action = emp.get('action')
            new_role = emp.get('new_role') if action == 'update' else None
            if not employee_id or not action or (action == 'update' and not new_role):
                logger.warning(f"Invalid employee data: emp_id={employee_id}, action={action}, new_role={new_role}")
                errors.append({"emp_id": employee_id, "project_id": project_id, "error": "emp_id, action, and new_role (for update) are required"})
                continue
            # Validate role for updates
            if action == 'update':
                validated_role = validate_role(new_role)
                if not validated_role:
                    logger.warning(f"Invalid role '{new_role}' for emp_id {employee_id}")
                    errors.append({"emp_id": employee_id, "project_id": project_id, "error": f"Invalid role '{new_role}'. Must be one of: Project Manager, HR, TL, Employee"})
                    continue
            else:
                validated_role = None
            # Check if employee exists
            cursor.execute("SELECT emp_id, task_permissions FROM Employee WHERE LOWER(emp_id) = LOWER(%s)", (employee_id,))
            employee = cursor.fetchone()
            if not employee:
                logger.warning(f"Employee ID {employee_id} not found")
                errors.append({"emp_id": employee_id, "project_id": project_id, "error": "Employee not found"})
                continue
            employee_id = employee['emp_id']
            # Check if employee is assigned to the project
            cursor.execute("""
                SELECT role FROM project_employee_roles
                WHERE project_id = %s AND LOWER(emp_id) = LOWER(%s)
            """, (project_id, employee_id))
            assignment = cursor.fetchone()
            if not assignment:
                logger.warning(f"Employee {employee_id} not assigned to project {project_id}")
                errors.append({"emp_id": employee_id, "project_id": project_id, "error": "Employee not assigned to this project"})
                continue
            if action == 'update':
                # Check if new role requires single-project validation
                if not can_be_in_multiple_projects(validated_role):
                    cursor.execute("""
                        SELECT COUNT(*) as count
                        FROM project_employee_roles
                        WHERE LOWER(emp_id) = LOWER(%s) AND project_id != %s
                    """, (employee_id, project_id))
                    project_count = cursor.fetchone()['count']
                    if project_count > 0:
                        logger.warning(f"Employee {employee_id} cannot be assigned to new role {validated_role} due to existing project assignment")
                        errors.append({"emp_id": employee_id, "project_id": project_id, "error": f"Cannot assign role {validated_role} as employee is already in another project"})
                        continue
                # Update task_permissions only for TL role and if not already set
                task_permission = get_task_permission(new_role)
                if task_permission is not None and employee['task_permissions'] != 1:
                    logger.debug(f"Attempting to update task_permissions to '{task_permission}' for emp_id {employee_id} with new_role '{new_role}'")
                    cursor.execute("""
                        UPDATE Employee
                        SET task_permissions = %s
                        WHERE LOWER(emp_id) = LOWER(%s)
                    """, (task_permission, employee_id))
                    rows_affected = cursor.rowcount
                    if rows_affected == 0:
                        logger.error(f"No rows updated in Employee table for emp_id {employee_id}, task_permissions={task_permission}")
                        cursor.execute("SELECT emp_id, task_permissions FROM Employee WHERE LOWER(emp_id) = LOWER(%s)", (employee_id,))
                        post_update = cursor.fetchone()
                        logger.debug(f"Post-update Employee state: {post_update}")
                        errors.append({"emp_id": employee_id, "project_id": project_id, "error": f"Failed to update task permissions in Employee table (task_permissions={task_permission})"})
                        continue
                    # Verify update success
                    cursor.execute("SELECT emp_id, task_permissions FROM Employee WHERE LOWER(emp_id) = LOWER(%s)", (employee_id,))
                    post_update = cursor.fetchone()
                    logger.debug(f"Post-update Employee state: {post_update}")
                    if post_update['task_permissions'] != task_permission:
                        logger.error(f"Task permissions mismatch for emp_id {employee_id}: expected {task_permission}, got {post_update['task_permissions']}")
                        errors.append({"emp_id": employee_id, "project_id": project_id, "error": f"Task permissions not set correctly (expected {task_permission}, got {post_update['task_permissions']})"})
                        continue
                elif task_permission is None:
                    # Set task_permissions to 0 for non-TL roles if currently 1
                    if employee['task_permissions'] == 1:
                        logger.debug(f"Attempting to set task_permissions to 0 for emp_id {employee_id} with new_role '{new_role}'")
                        cursor.execute("""
                            UPDATE Employee
                            SET task_permissions = 0
                            WHERE LOWER(emp_id) = LOWER(%s)
                        """, (employee_id,))
                        rows_affected = cursor.rowcount
                        if rows_affected == 0:
                            logger.error(f"No rows updated in Employee table for emp_id {employee_id} when setting task_permissions=0")
                            cursor.execute("SELECT emp_id, task_permissions FROM Employee WHERE LOWER(emp_id) = LOWER(%s)", (employee_id,))
                            post_update = cursor.fetchone()
                            logger.debug(f"Post-update Employee state: {post_update}")
                            errors.append({"emp_id": employee_id, "project_id": project_id, "error": "Failed to set task permissions to 0 in Employee table"})
                            continue
                        # Verify update success
                        cursor.execute("SELECT emp_id, task_permissions FROM Employee WHERE LOWER(emp_id) = LOWER(%s)", (employee_id,))
                        post_update = cursor.fetchone()
                        logger.debug(f"Post-update Employee state: {post_update}")
                        if post_update['task_permissions'] != 0:
                            logger.error(f"Task permissions mismatch for emp_id {employee_id}: expected 0, got {post_update['task_permissions']}")
                            errors.append({"emp_id": employee_id, "project_id": project_id, "error": f"Task permissions not set correctly (expected 0, got {post_update['task_permissions']})"})
                            continue
                valid_updates.append((validated_role, emp_id, datetime.now(), project_id, employee_id))
            elif action == 'delete':
                # Attempt to delete dependent tasks
                try:
                    cursor.execute("""
                        DELETE FROM tasks
                        WHERE project_id = %s AND LOWER(assigned_to) = LOWER(%s)
                    """, (project_id, employee_id))
                except pymysql.MySQLError as e:
                    if e.args[0] in (1146, 1054):  # Table doesn't exist or unknown column
                        logger.debug(f"Skipping dependent tasks deletion (assigned_to) for {employee_id}: {e}")
                    else:
                        raise
                try:
                    cursor.execute("""
                        DELETE FROM tasks
                        WHERE project_id = %s AND LOWER(assigned_by) = LOWER(%s)
                    """, (project_id, employee_id))
                except pymysql.MySQLError as e:
                    if e.args[0] in (1146, 1054):  # Table doesn't exist or unknown column
                        logger.debug(f"Skipping dependent tasks deletion (assigned_by) for {employee_id}: {e}")
                    else:
                        raise
                # Remove task_permissions if the role was Team Lead
                current_role = assignment['role']
                if current_role == 'TL' and employee['task_permissions'] == 1:
                    logger.debug(f"Attempting to set task_permissions to 0 for emp_id {employee_id} during deletion")
                    cursor.execute("""
                        UPDATE Employee
                        SET task_permissions = 0
                        WHERE LOWER(emp_id) = LOWER(%s)
                    """, (employee_id,))
                    rows_affected = cursor.rowcount
                    if rows_affected == 0:
                        logger.warning(f"No rows updated in Employee table for emp_id {employee_id} when setting task_permissions=0")
                        cursor.execute("SELECT emp_id, task_permissions FROM Employee WHERE LOWER(emp_id) = LOWER(%s)", (employee_id,))
                        post_update = cursor.fetchone()
                        logger.debug(f"Post-update Employee state: {post_update}")
                        # Do not block deletion, just log the warning
                    else:
                        # Verify update success
                        cursor.execute("SELECT emp_id, task_permissions FROM Employee WHERE LOWER(emp_id) = LOWER(%s)", (employee_id,))
                        post_update = cursor.fetchone()
                        logger.debug(f"Post-update Employee state: {post_update}")
                        if post_update['task_permissions'] != 0:
                            logger.warning(f"Task permissions not set to 0 for emp_id {employee_id}: got {post_update['task_permissions']}")
                            # Do not block deletion, just log the warning
                valid_deletions.append((project_id, employee_id))
        if errors:
            conn.rollback()
            logger.info(f"Edit errors: {errors}")
            return jsonify({"errors": errors, "message": "Some edits failed"}), 400
        if not valid_updates and not valid_deletions:
            conn.commit()
            logger.info(f"No changes to apply for project {project_id}")
            return jsonify({
                "message": "No changes to apply",
                "updated_employees": 0,
                "deleted_employees": 0
            }), 200
        # Perform updates
        for update in valid_updates:
            cursor.execute("""
                UPDATE project_employee_roles
                SET role = %s, assigned_by = %s, assigned_at = %s
                WHERE project_id = %s AND emp_id = %s
            """, update)
        # Perform deletions
        for deletion in valid_deletions:
            cursor.execute("""
                DELETE FROM project_employee_roles
                WHERE project_id = %s AND emp_id = %s
            """, deletion)
        conn.commit()
        logger.info(f"Successfully edited project {project_id}: {len(valid_updates)} updates, {len(valid_deletions)} deletions")
        return jsonify({
            "message": "Project employees edited successfully",
            "updated_employees": len(valid_updates),
            "deleted_employees": len(valid_deletions)
        }), 200
    except pymysql.MySQLError as e:
        conn.rollback()
        logger.error(f"Database error in edit_project_employees: {e}", exc_info=True)
        return jsonify({'error': f'Database error: {str(e)}'}), 500
    except Exception as e:
        conn.rollback()
        logger.error(f"Unexpected error in edit_project_employees: {e}", exc_info=True)
        return jsonify({'error': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        if conn:
            try:
                conn.close()
                logger.debug("Database connection closed successfully in edit_project_employees")
            except pymysql.err.Error as e:
                logger.error(f"Error closing connection in edit_project_employees: {e}")

# -------------------- API: Get Single Project with Assigned Employees --------------------
@project_tree_bp.route('/projects/<int:project_id>', methods=['GET'])
@jwt_required()
def get_project(project_id):
    logger.info("Running get_project (2025-08-19 v5)")
    emp_id = get_jwt_identity()
    if not emp_id:
        logger.error("Invalid or expired token in get_project")
        return jsonify({'error': 'Invalid or expired token'}), 401
    conn = get_db_connection()
    if not conn:
        logger.error("Database connection failed in get_project")
        return jsonify({'error': 'Database connection failed'}), 500
    try:
        cursor = conn.cursor()
        # Check if user is Admin, HR, or Project Manager
        is_authorized = has_project_access(emp_id)
        # Check if the project exists
        cursor.execute("SELECT project_id, project_name, start_date, end_date, is_active, created_at FROM projects WHERE project_id = %s", (project_id,))
        project = cursor.fetchone()
        if not project:
            logger.error(f"Project ID {project_id} not found")
            return jsonify({"error": "Project not found"}), 404
        # If not Admin/HR/Project Manager, check if the user is assigned to the project
        if not is_authorized:
            cursor.execute("""
                SELECT emp_id FROM project_employee_roles
                WHERE project_id = %s AND LOWER(emp_id) = LOWER(%s)
            """, (project_id, emp_id))
            if not cursor.fetchone():
                logger.info(f"Unauthorized access attempt by emp_id {emp_id} for project {project_id}")
                return jsonify({'error': 'Unauthorized: You are not assigned to this project'}), 403
        # Fetch assigned employees for the project
        cursor.execute("""
            SELECT per.emp_id, per.role, e.first_name, e.last_name, e.email, e.task_permissions
            FROM project_employee_roles per
            JOIN Employee e ON LOWER(per.emp_id) = LOWER(e.emp_id)
            WHERE per.project_id = %s
        """, (project_id,))
        employees = cursor.fetchall()
        project['employees'] = employees
        # Format dates
        if isinstance(project.get('start_date'), datetime):
            project['start_date'] = project['start_date'].strftime('%Y-%m-%d')
        if isinstance(project.get('end_date'), datetime):
            project['end_date'] = project['end_date'].strftime('%Y-%m-%d')
        if isinstance(project.get('created_at'), datetime):
            project['created_at'] = project['created_at'].strftime('%Y-%m-%d %H:%M:%S')
        logger.info(f"Successfully retrieved project {project_id} for emp_id {emp_id}")
        return jsonify({
            "message": "Project retrieved successfully",
            "project": project
        }), 200
    except pymysql.MySQLError as e:
        logger.error(f"Database error in get_project: {e}", exc_info=True)
        return jsonify({'error': f'Database error: {str(e)}'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in get_project: {e}", exc_info=True)
        return jsonify({'error': f'An unexpected error occurred: {str(e)}'}), 500
    finally:
        if conn:
            try:
                conn.close()
                logger.debug("Database connection closed successfully in get_project")
            except pymysql.err.Error as e:
                logger.error(f"Error closing connection in get_project: {e}")