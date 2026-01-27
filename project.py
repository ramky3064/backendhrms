from flask import Blueprint, jsonify, request
 
from pymysql.err import OperationalError
 
import pymysql
 
import os
 
from dotenv import load_dotenv
 
import logging
 
# Load environment variables
 
load_dotenv()
 
# Set up logging
 
logger = logging.getLogger(__name__)
 
if not logger.handlers:
 
    logging.basicConfig(level=logging.ERROR)
 
# Create Blueprint
 
projects_bp = Blueprint('projects', __name__)
 
# Database connection configuration
 
def get_db_connection():
 
    try:
 
        conn = pymysql.connect(
 
            host=os.getenv('MYSQL_HOST', '13.203.12.208'),
 
            user=os.getenv('MYSQL_USER', 'admin'),
 
            password=os.getenv('MYSQL_PASSWORD', 'falcon@891'),
 
            db=os.getenv('MYSQL_DB', 'hrms2'),
 
            port=int(os.getenv('MYSQL_PORT', 3306)),
 
            cursorclass=pymysql.cursors.DictCursor,
 
            connect_timeout=int(os.getenv('MYSQL_CONNECT_TIMEOUT', 10))
 
        )
 
        return conn
 
    except pymysql.MySQLError as e:
 
        logger.error(f"Error connecting to the database: {e}")
 
        return None
 
# Create projects table
 
def create_projects_table():
 
    connection = None
 
    try:
 
        connection = get_db_connection()
 
        if connection:
 
            cursor = connection.cursor()
 
            create_table_query = """
 
            CREATE TABLE IF NOT EXISTS projects (
 
                project_id INT AUTO_INCREMENT PRIMARY KEY,
 
                project_name VARCHAR(255) NOT NULL,
 
                start_date DATE,
 
                end_date DATE,
 
                is_active BOOLEAN DEFAULT TRUE,
 
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
 
            )
 
            """
 
            cursor.execute(create_table_query)
 
            connection.commit()
 
            logger.info("Projects table created successfully")
 
        else:
 
            logger.error("Failed to create projects table: Database connection is None")
 
    except OperationalError as e:
 
        logger.error(f"Error creating projects table: {e}")
 
    except Exception as e:
 
        logger.error(f"Unexpected error creating projects table: {e}")
 
    finally:
 
        if connection:
 
            cursor.close()
 
            connection.close()
 
# Route to get active projects count
 
@projects_bp.route('/active_projects', methods=['GET'])
 
def get_active_projects():
 
    connection = None
 
    try:
 
        connection = get_db_connection()
 
        if not connection:
 
            return jsonify({'status': 'error', 'message': 'Database connection failed'}), 500
 
        cursor = connection.cursor()
 
        query = "SELECT COUNT(*) as count FROM projects WHERE is_active = TRUE"
 
        cursor.execute(query)
 
        result = cursor.fetchone()
 
        if result:
 
            return jsonify({
 
                'status': 'success',
 
                'active_project_count': result['count']
 
            }), 200
 
        return jsonify({'status': 'error', 'message': 'No projects found'}), 404
 
    except OperationalError as e:
 
        logger.error(f"Error fetching active projects: {e}")
 
        return jsonify({'status': 'error', 'message': f"Error fetching active projects: {e}"}), 500
 
    except Exception as e:
 
        logger.error(f"Unexpected error in /active_projects: {e}")
 
        return jsonify({'status': 'error', 'message': f"An unexpected error occurred: {e}"}), 500
 
    finally:
 
        if connection:
 
            cursor.close()
 
            connection.close()
 
# Route to create a new project
 
@projects_bp.route('/create_project/<project_name>', methods=['POST'])
 
def create_project(project_name):
 
    connection = None
 
    try:
 
        connection = get_db_connection()
 
        if not connection:
 
            return jsonify({'status': 'error', 'message': 'Database connection failed'}), 500
 
        cursor = connection.cursor()
 
        insert_query = """
 
        INSERT INTO projects (project_name, is_active)
 
        VALUES (%s, TRUE)
 
        """
 
        cursor.execute(insert_query, (project_name,))
 
        connection.commit()
 
        return jsonify({
 
            'status': 'success',
 
            'message': f"Project {project_name} created successfully"
 
        }), 201
 
    except OperationalError as e:
 
        logger.error(f"Error creating project: {e}")
 
        return jsonify({'status': 'error', 'message': f"Error creating project: {e}"}), 500
 
    except Exception as e:
 
        logger.error(f"Unexpected error in /create_project: {e}")
 
        return jsonify({'status': 'error', 'message': f"An unexpected error occurred: {e}"}), 500
 
    finally:
 
        if connection:
 
            cursor.close()
 
            connection.close()
 
# Route to view all projects
 
@projects_bp.route('/view_projects', methods=['GET'])
 
def view_projects():
 
    connection = None
 
    try:
 
        connection = get_db_connection()
 
        if not connection:
 
            return jsonify({'status': 'error', 'message': 'Database connection failed'}), 500
 
        cursor = connection.cursor()
 
        query = """
 
        SELECT project_id, project_name, start_date, end_date, is_active, created_at
 
        FROM projects
 
        """
 
        cursor.execute(query)
 
        results = cursor.fetchall()
 
        return jsonify({
 
            'status': 'success',
 
            'projects': [
 
                {
 
                    'project_id': row['project_id'],
 
                    'project_name': row['project_name'],
 
                    'start_date': str(row['start_date']) if row['start_date'] else None,
 
                    'end_date': str(row['end_date']) if row['end_date'] else None,
 
                    'is_active': row['is_active'],
 
                    'created_at': str(row['created_at']) if row['created_at'] else None
 
                } for row in results
 
            ]
 
        }), 200
 
    except OperationalError as e:
 
        logger.error(f"Error fetching projects: {e}")
 
        return jsonify({'status': 'error', 'message': f"Error fetching projects: {e}"}), 500
 
    except Exception as e:
 
        logger.error(f"Unexpected error in /view_projects: {e}")
 
        return jsonify({'status': 'error', 'message': f"An unexpected error occurred: {e}"}), 500
 
    finally:
 
        if connection:
 
            cursor.close()
 
            connection.close()
 
# Route to get active employees with count
 
@projects_bp.route('/active_employees_with_count', methods=['GET'])
 
def active_employees_with_count():
 
    connection = None
 
    try:
 
        connection = get_db_connection()
 
        if not connection:
 
            return jsonify({'status': 'error', 'message': 'Database connection failed'}), 500
 
        cursor = connection.cursor()
 
        # Count active employees
 
        cursor.execute(
 
            'SELECT COUNT(*) as count FROM Employee WHERE employee_status = %s',
 
            ('active',)
 
        )
 
        count_result = cursor.fetchone()
 
        active_employee_count = count_result['count'] if count_result else 0
 
        # Get active employees list
 
        cursor.execute(
 
            'SELECT emp_id, first_name, last_name, email, phone, user_role, work_from '
 
            'FROM Employee WHERE employee_status = %s',
 
            ('active',)
 
        )
 
        employees = cursor.fetchall()
 
        # Convert to list of dicts and exclude 'photo' if present
 
        employee_list = [
 
            {
 
                'emp_id': emp['emp_id'],
 
                'first_name': emp['first_name'],
 
                'last_name': emp['last_name'],
 
                'email': emp['email'],
 
                'phone': emp['phone'],
 
                'user_role': emp['user_role'],
 
                'work_from': emp['work_from']
 
            } for emp in employees
 
        ]
 
        return jsonify({
 
            'status': 'success',
 
            'active_employee_count': active_employee_count,
 
            'employees': employee_list
 
        }), 200
 
    except pymysql.MySQLError as e:
 
        logger.error(f"Database error in /active_employees_with_count: {e}")
 
        return jsonify({'status': 'error', 'message': f"Error fetching active employees: {e}"}), 500
 
    except Exception as e:
 
        logger.error(f"Unexpected error in /active_employees_with_count: {e}")
 
        return jsonify({'status': 'error', 'message': f"An unexpected error occurred: {e}"}), 500
 
    finally:
 
        if connection:
 
            cursor.close()
 
            connection.close()