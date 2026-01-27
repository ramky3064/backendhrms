from flask import Blueprint, request, jsonify, make_response, current_app
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import fitz  # PyMuPDF
import re
import magic
import pymysql
import jwt
from flask_mail import Message
from tenacity import retry, stop_after_attempt, wait_fixed
from email_validator import validate_email, EmailNotValidError
from datetime import datetime
import spacy
from spacy.matcher import Matcher, PhraseMatcher
import nltk
from nltk.tokenize import sent_tokenize, word_tokenize

# Download NLTK data
nltk.download('punkt', quiet=True)

# Initialize Blueprint
recruitment_bp = Blueprint('recruitment', __name__)

# Logger
log_dir = Path('logs')
log_dir.mkdir(exist_ok=True)
log_file = log_dir / 'hrms.log'
handler = RotatingFileHandler(log_file, maxBytes=5*1024*1024, backupCount=5)
handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s: %(message)s'))
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)
logger.addHandler(handler)
console_handler = logging.StreamHandler()
console_handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s: %(message)s'))
logger.addHandler(console_handler)

# Load spaCy model
nlp = spacy.load("en_core_web_sm")

# Load job titles dynamically
def load_job_titles():
    job_titles = set()
    conn = get_db_connection()
    if conn:
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT title FROM job_titles")
            results = cursor.fetchall()
            job_titles = {row['title'].lower() for row in results}
            logger.debug(f"Loaded {len(job_titles)} job titles from database")
        except pymysql.MySQLError as e:
            logger.error(f"Failed to load job titles from database: {str(e)}")
        finally:
            _safe_close_conn(conn, "load_job_titles")
    if not job_titles:
        job_titles = set(current_app.config.get('JOB_TITLES', []))
        logger.debug(f"Loaded {len(job_titles)} job titles from config")
    return job_titles

def load_skills():
    skills = set()
    conn = get_db_connection()
    if conn:
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT skill_name FROM skills")
            results = cursor.fetchall()
            skills = {row['skill_name'].lower() for row in results}
            logger.debug(f"Loaded {len(skills)} skills from database")
        except pymysql.MySQLError as e:
            logger.error(f"Failed to load skills from database: {str(e)}")
        finally:
            _safe_close_conn(conn, "load_skills")
    if not skills:
        skills = set(current_app.config.get('SKILL_LIST', []))
        logger.debug(f"Loaded {len(skills)} skills from config")
    return skills

# Resume Parsing
def parse_resume(file_data):
    try:
        if len(file_data) > current_app.config.get('MAX_FILE_SIZE', 10*1024*1024):
            logger.error("File exceeds size limit")
            return {"error": "File exceeds 10MB limit"}

        file_type = magic.from_buffer(file_data, mime=True)
        if file_type != 'application/pdf':
            logger.error(f"Invalid file type: {file_type}")
            return {"error": f"Invalid file type: {file_type}"}

        try:
            doc = fitz.open(stream=file_data, filetype="pdf")
        except (RuntimeError, ValueError) as e:
            logger.error(f"Failed to open PDF: {str(e)}")
            return {"error": f"Invalid or corrupted PDF: {str(e)}"}

        try:
            if doc.page_count == 0:
                logger.error("PDF is empty")
                return {"error": "PDF is empty"}
            text = ""
            for page in doc[:5]:
                page_text = page.get_text()
                if page_text:
                    text += page_text + "\n"
                logger.debug(f"Extracted text from page {page.number + 1}: {text[:100]}...")
            if not text.strip():
                logger.error("No extractable text found in PDF")
                return {"error": "No extractable text found"}
        finally:
            doc.close()

        # Clean OCR artifacts
        text = re.sub(r'\bthe www\.\s*', '', text, flags=re.IGNORECASE)
        text = re.sub(r'[\$|\|]', '', text)

        # Process text with spaCy
        spacy_doc = nlp(text)

        # Load job titles for filtering
        job_titles = load_job_titles()

        # Extract name
        name = None
        lines = text.split('\n')[:3]
        for line in lines:
            line = line.strip()
            if not line:
                continue
            name_match = re.search(r'^[A-Z][a-z]+(?:\s[A-Z][a-z]+){1,3}$', line, re.IGNORECASE)
            if name_match and name_match.group().lower() not in job_titles:
                name = name_match.group().title()
                logger.debug(f"Extracted name via regex from line: {name}")
                break
        if not name:
            first_lines_text = '\n'.join(lines)
            first_doc = nlp(first_lines_text)
            for ent in first_doc.ents:
                if ent.label_ == "PERSON" and ent.text.lower() not in job_titles:
                    name = ent.text.title()
                    logger.debug(f"Extracted name via spaCy from first lines: {name}")
                    break
        if not name:
            for ent in spacy_doc.ents:
                if ent.label_ == "PERSON" and ent.text.lower() not in job_titles:
                    name = ent.text.title()
                    logger.debug(f"Extracted name via spaCy from full text: {name}")
                    break
        if not name:
            name_match = re.search(r'^[A-Z][A-Za-z\s]{1,50}$', text, re.MULTILINE)
            if name_match and name_match.group().lower() not in job_titles:
                name = name_match.group().title()
                logger.debug(f"Extracted name via regex fallback: {name}")

        # Extract email
        email = None
        email_match = re.search(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}', text)
        if email_match:
            email = email_match.group().lower()
            try:
                validate_email(email, check_deliverability=False)
                logger.debug(f"Extracted email: {email}")
            except EmailNotValidError:
                logger.error(f"Invalid email format: {email}")
                email = None

        # Extract phone number
        phone = None
        matcher = Matcher(nlp.vocab)
        phone_patterns = [
            [{"ORTH": "+", "OP": "?"}, {"TEXT": {"REGEX": r"\(?\d{1,4}\)?[-.\s]?\d{3,4}[-.\s]?\d{4}"}}],
            [{"TEXT": {"REGEX": r"\d{10,12}"}}]
        ]
        matcher.add("PHONE_NUMBER", phone_patterns)
        matches = matcher(spacy_doc)
        for match_id, start, end in matches:
            phone = spacy_doc[start:end].text.replace(' ', '').replace('-', '').replace('(', '').replace(')', '')
            if 10 <= len(phone) <= 15:
                if not phone.startswith('+') and len(phone) == 10:
                    phone = '+91' + phone
                logger.debug(f"Extracted phone: {phone}")
                break
            else:
                phone = None
                logger.error(f"Invalid phone length: {phone}")

        # Extract experience
        total_experience_years = 0
        current_year = datetime.now().year

        # Try summary statement
        matcher = Matcher(nlp.vocab)
        experience_patterns = [
            [{"LIKE_NUM": True}, {"LOWER": {"IN": ["year", "years", "yr", "yrs"]}}, {"LOWER": "of", "OP": "?"}, {"LOWER": "experience", "OP": "?"}]
        ]
        matcher.add("EXPERIENCE", experience_patterns)
        matches = matcher(spacy_doc)
        for match_id, start, end in matches:
            exp_text = spacy_doc[start:end].text.strip()
            years_match = re.search(r'(\d+\.?\d*)\s*(?:year|years|yr|yrs)', exp_text, re.IGNORECASE)
            if years_match:
                total_experience_years = float(years_match.group(1))
                logger.debug(f"Extracted summary experience: {exp_text}")
                break

        # Extract per-company experience
        calculated_years = 0
        experience_section = re.search(r'(?:Professional|Work)\s*Experience\s*([\s\S]*?)(?=\n{2,}|\Z)', text, re.IGNORECASE)
        if experience_section:
            exp_text = experience_section.group(1)
            roles = re.findall(r'([^\n]+),\s*([^\n]+),\s*(\d{4})\s*[-–]\s*(?:(\d{4})|Current)', exp_text, re.IGNORECASE)
            for company, title, start, end in roles:
                start = int(start)
                end = int(end) if end else current_year
                if start > end or start < 1900 or end > current_year + 1:
                    logger.warning(f"Invalid date range for {company}: {start}-{end}, skipping")
                    continue
                duration_years = end - start
                calculated_years += duration_years
                logger.debug(f"Extracted role: {company}, {title}, {duration_years} years")

        # Use summary if it matches calculated total (within 1 year), else use calculated
        if total_experience_years > 0 and abs(total_experience_years - calculated_years) <= 1:
            logger.debug(f"Using summary experience: {total_experience_years} years")
        elif calculated_years > 0:
            total_experience_years = calculated_years
            logger.debug(f"Using calculated experience: {total_experience_years} years")

        # Fallback to NLTK if no summary or roles
        if total_experience_years == 0:
            sentences = sent_tokenize(text)
            for sentence in sentences:
                tokens = word_tokenize(sentence.lower())
                if any(word in ['years', 'months', 'period'] for word in tokens) and any(word in ['experience', 'worked'] for word in tokens):
                    years_match = re.search(r'(\d+\.?\d*)\s*(?:year|years|yr|yrs)', sentence, re.IGNORECASE)
                    if years_match:
                        total_experience_years = float(years_match.group(1))
                        logger.debug(f"Extracted NLTK experience: {sentence[:50]}")
                        break

        # Format experience
        if total_experience_years > 0:
            if total_experience_years.is_integer():
                experience = f"{int(total_experience_years)} years"[:50]
            else:
                experience = f"{total_experience_years:.1f} years"[:50]
        else:
            experience = "No experience specified"[:50]
        logger.debug(f"Final experience: {experience}")

        # Extract skills
        skills = []
        skill_matcher = PhraseMatcher(nlp.vocab, attr="LOWER")
        skill_list = load_skills()
        if skill_list:
            patterns = [nlp(skill) for skill in skill_list]
            skill_matcher.add("SKILLS", patterns)
            matches = skill_matcher(spacy_doc)
            skills = list(set(spacy_doc[start:end].text.lower() for match_id, start, end in matches))
            logger.debug(f"Extracted skills: {skills}")

        if not all([email, phone, name]):
            logger.error("Missing required fields: email, phone, or name")
            return {"error": "Missing required fields: email, phone, or name"}

        return {
            "email": email,
            "phone": phone,
            "name": name,
            "experience": experience,
            "resume_text": text.lower(),
            "skills": skills
        }
    except Exception as e:
        logger.error(f"Unexpected error in resume parsing: {str(e)}", exc_info=True)
        return {"error": f"Resume parsing failed: {str(e)}"}

# Skill Matching
def calculate_rating(required_skills, resume_text, candidate_skills=None):
    if not required_skills or not resume_text.strip():
        logger.warning("No required skills or resume text provided")
        return 0.0, []

    required_skills = [skill.strip().lower() for skill in required_skills.split(',') if skill.strip()]
    if not required_skills:
        logger.warning("Empty required skills list after cleaning")
        return 0.0, []

    matched_skills = []
    if candidate_skills:
        matched_skills = [skill for skill in candidate_skills if skill in required_skills]
        logger.debug(f"Matched skills from candidate_skills: {matched_skills}")
    else:
        spacy_doc = nlp(resume_text)
        matcher = PhraseMatcher(nlp.vocab, attr="LOWER")
        patterns = [nlp(skill) for skill in required_skills]
        matcher.add("SKILLS", patterns)
        matches = matcher(spacy_doc)
        matched_skills = list(set(spacy_doc[start:end].text.lower() for match_id, start, end in matches))
        logger.debug(f"Matched skills from resume_text: {matched_skills}")

    score = (len(matched_skills) / len(required_skills)) * 10 if required_skills else 0.0
    logger.info(f"Calculated rating: {score:.2f} (matched {len(matched_skills)}/{len(required_skills)} skills)")
    return round(score, 2), matched_skills

# Helper: Safe DB Connection Close
def _safe_close_conn(conn, route_path="<unknown_route>"):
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

# Helper: DB Connection
def get_db_connection():
    try:
        conn = pymysql.connect(
            host=current_app.config['MYSQL_HOST'],
            user=current_app.config['MYSQL_USER'],
            password=current_app.config['MYSQL_PASSWORD'],
            db=current_app.config['MYSQL_DB'],
            port=current_app.config['MYSQL_PORT'],
            cursorclass=pymysql.cursors.DictCursor,
            connect_timeout=current_app.config['MYSQL_CONNECT_TIMEOUT']
        )
        return conn
    except pymysql.MySQLError as e:
        logger.error(f"Database connection failed: {e}")
        return None

# Helper: JWT Decode
def decode_jwt(token):
    try:
        if token.startswith('Authorization '):
            token = token[7:]
        payload = jwt.decode(token, current_app.config['JWT_SECRET'], algorithms=[current_app.config['JWT_ALGORITHM']])
        return payload.get('sub')
    except jwt.ExpiredSignatureError:
        logger.error("JWT token expired")
        return None
    except jwt.InvalidTokenError as e:
        logger.error(f"Invalid JWT token: {str(e)}")
        return None

# Retry mechanism for email sending
@retry(stop=stop_after_attempt(3), wait=wait_fixed(2))
def send_email_with_retry(msg):
    try:
        current_app.extensions['mail'].send(msg)
        logger.debug("Email sent successfully")
    except KeyError:
        logger.error("Flask-Mail not initialized")
        raise Exception("Mail extension not initialized")
    except Exception as e:
        logger.error(f"Email send failed: {str(e)}")
        raise

@recruitment_bp.route('/send_shortlist_email', methods=['POST'])
def send_shortlist_email():
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'error': 'Token missing'}), 401
    actor_emp_id = decode_jwt(token_header)
    if not actor_emp_id:
        return jsonify({'error': 'Invalid or expired token'}), 401
    logger.debug(f"Actor emp_id: {actor_emp_id} from {request.remote_addr}")

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (actor_emp_id,)
        )
        actor_role_record = cursor.fetchone()
        if not actor_role_record or actor_role_record['user_role'].lower() not in ['admin', 'hr']:
            return jsonify({'error': 'Access denied: Insufficient privileges'}), 403

        try:
            data = request.get_json()
            logger.debug(f"Received request data: {data}")
        except Exception as e:
            logger.error(f"Invalid JSON: {e}")
            return jsonify({"error": "Invalid JSON payload"}), 400

        if not data or 'review_id' not in data:
            return jsonify({"error": "review_id is required in JSON body"}), 400

        try:
            review_id = int(data['review_id'])
            if review_id <= 0:
                return jsonify({"error": "review_id must be a positive integer"}), 400
        except (ValueError, TypeError):
            return jsonify({"error": "review_id must be a valid integer"}), 400

        cursor.execute("""
            SELECT rr.id, rr.email, rr.name, rr.candidate_id, jd.job_name, COALESCE(jd.company_name, %s) AS company_name, rr.notified
            FROM resume_review rr
            LEFT JOIN JD jd ON rr.job_id = jd.job_id
            WHERE rr.id = %s
        """, (current_app.config.get('DEFAULT_COMPANY_NAME', 'Your Company'), review_id))
        result = cursor.fetchone()

        if not result:
            return jsonify({"error": f"Review ID {review_id} not found"}), 404

        review_id, email, name, candidate_id, job_name, company_name, notified = result.values()
        force_resend = data.get('force_resend', False)
        if notified and not force_resend:
            return jsonify({"error": "Candidate already notified. Use force_resend=true to override."}), 400

        subject = f"Application Update – Shortlisted for {job_name} at {company_name}"
        body = f"""
Dear {name},

We are delighted to inform you that your application for the {job_name} position at {company_name} has been shortlisted for the next stage of our recruitment process.

Our Human Resources team will contact you soon to provide details regarding the next steps, which may include interviews, assessments, or additional documentation requests.

We sincerely appreciate the time and effort you have invested in your application and are excited about the opportunity to learn more about your qualifications in the upcoming stages.

Should you have any questions in the interim, please do not hesitate to contact our HR department at {current_app.config['MAIL_USERNAME']}.

Best regards,

{company_name} Human Resources Team
"""
        try:
            msg = Message(
                subject=subject,
                sender=(f"{company_name} HR Team", current_app.config['MAIL_USERNAME']),
                recipients=[email]
            )
            msg.body = body
            logger.debug(f"Attempting to send email to {email}")
            send_email_with_retry(msg)
            logger.info(f"Email sent to {email}")
            cursor.execute("UPDATE resume_review SET notified = TRUE WHERE id = %s", (review_id,))
            conn.commit()
            return jsonify({"message": f"Email sent to {name} ({email})"}), 200
        except Exception as e:
            logger.error(f"Failed to send email to {email}: {str(e)}", exc_info=True)
            return jsonify({"error": f"Failed to send email: {str(e)}"}), 500
    except pymysql.MySQLError as e:
        logger.error(f"Database error: {e}", exc_info=True)
        return jsonify({"error": f"Database error: {str(e)}"}), 500
    finally:
        _safe_close_conn(conn, request.path)

@recruitment_bp.route('/upload_resume', methods=['POST'])
def upload_resume():
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'error': 'Token missing'}), 401
    actor_emp_id = decode_jwt(token_header)
    if not actor_emp_id:
        return jsonify({'error': 'Invalid or expired token'}), 401
    logger.debug(f"Actor emp_id: {actor_emp_id} from {request.remote_addr}")

    if 'resume' not in request.files or not request.files['resume'].filename or not request.form.get('role_id'):
        return jsonify({"error": "Resume and role_id required"}), 400
    file = request.files['resume']
    role_id = request.form['role_id']
    try:
        role_id = int(role_id)
        if role_id <= 0:
            raise ValueError
    except ValueError:
        return jsonify({"error": "Invalid role_id: must be a positive integer"}), 400
    if not file.filename.endswith('.pdf'):
        return jsonify({"error": "Only PDF files allowed"}), 400
    file.seek(0, 2)
    file_size = file.tell()
    if file_size > current_app.config.get('MAX_FILE_SIZE', 10*1024*1024):
        return jsonify({"error": "File exceeds 10MB limit"}), 400
    file.seek(0)
    file_data = file.read()

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (actor_emp_id,)
        )
        actor_role_record = cursor.fetchone()
        if not actor_role_record or actor_role_record['user_role'].lower() not in ['admin', 'hr']:
            return jsonify({'error': 'Access denied: Insufficient privileges'}), 403

        cursor.execute("SELECT required_skills, company_name, experience FROM JD WHERE job_id = %s", (role_id,))
        result = cursor.fetchone()
        if not result:
            return jsonify({"error": "Invalid role_id"}), 404
        required_skills, company_name, required_experience = result.values()

        parsed = parse_resume(file_data)
        if "error" in parsed:
            return jsonify({"error": parsed["error"]}), 400
        email, phone, name, experience, resume_text, skills = parsed.values()

        rating, matched_skills = calculate_rating(required_skills, resume_text, candidate_skills=skills)

        try:
            cursor.execute("""
                INSERT INTO candidates (email, phone, name, resume, experience)
                VALUES (%s, %s, %s, %s, %s)
            """, (email, phone, name, file_data, experience))
            candidate_id = cursor.lastrowid
            cursor.execute("""
                INSERT INTO resume_review (email, name, phone, rating, candidate_id, job_id)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (email, name, phone, rating, candidate_id, role_id))
            conn.commit()
            logger.info(f"Saved candidate {name} (ID: {candidate_id}, email: {email}) with rating {rating} for job_id {role_id} (company: {company_name})")
        except pymysql.err.DataError as e:
            conn.rollback()
            logger.error(f"DataError in database insert: {str(e)}")
            return jsonify({"error": f"Invalid data: {str(e)}"}), 400
        except pymysql.IntegrityError as e:
            conn.rollback()
            logger.error(f"IntegrityError in database insert: {str(e)}")
            if e.args[0] == 1062:
                return jsonify({"error": f"Candidate email '{email}' already exists"}), 409
            return jsonify({"error": "Database constraint violated"}), 400

        return jsonify({
            "email": email,
            "phone": phone,
            "name": name,
            "experience": experience,
            "rating": rating,
            "matched_skills": matched_skills,
            "required_skills": [s.strip() for s in required_skills.split(',')] if required_skills else [],
            "required_experience": required_experience,
            "company_name": company_name,
            "job_id": role_id
        }), 200
    except pymysql.MySQLError as e:
        logger.error(f"Database error: {e}", exc_info=True)
        conn.rollback()
        return jsonify({"error": f"Failed to save candidate data: {str(e)}"}), 500
    finally:
        _safe_close_conn(conn, request.path)

@recruitment_bp.route('/candidates', methods=['GET'])
def get_candidates():
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'error': 'Token missing'}), 401
    actor_emp_id = decode_jwt(token_header)
    if not actor_emp_id:
        return jsonify({'error': 'Invalid or expired token'}), 401
    logger.debug(f"Actor emp_id: {actor_emp_id} from {request.remote_addr}")

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (actor_emp_id,)
        )
        actor_role_record = cursor.fetchone()
        if not actor_role_record or actor_role_record['user_role'].lower() not in ['admin', 'hr']:
            return jsonify({'error': 'Access denied: Insufficient privileges'}), 403

        cursor.execute("SELECT id, email, phone, name, experience FROM candidates")
        results = cursor.fetchall()
        return jsonify([{
            "id": r['id'],
            "email": r['email'],
            "phone": r['phone'],
            "name": r['name'],
            "experience": r['experience']
        } for r in results]), 200
    except pymysql.MySQLError as e:
        logger.error(f"Database error: {e}", exc_info=True)
        return jsonify({"error": f"Failed to fetch candidates: {str(e)}"}), 500
    finally:
        _safe_close_conn(conn, request.path)

@recruitment_bp.route('/candidates/<int:candidate_id>/resume/view', methods=['GET'])
def view_resume(candidate_id):
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'error': 'Token missing'}), 401
    actor_emp_id = decode_jwt(token_header)
    if not actor_emp_id:
        return jsonify({'error': 'Invalid or expired token'}), 401
    logger.debug(f"Actor emp_id: {actor_emp_id} from {request.remote_addr}")

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (actor_emp_id,)
        )
        actor_role_record = cursor.fetchone()
        if not actor_role_record or actor_role_record['user_role'].lower() not in ['admin', 'hr']:
            return jsonify({'error': 'Access denied: Insufficient privileges'}), 403

        cursor.execute("SELECT resume FROM candidates WHERE id = %s", (candidate_id,))
        result = cursor.fetchone()
        if not result or not result['resume']:
            return jsonify({"error": "Resume not found"}), 404
        resume_data = result['resume']
        response = make_response(resume_data)
        response.headers.set('Content-Type', 'application/pdf')
        response.headers.set('Content-Disposition', 'inline', filename=f"resume_{candidate_id}.pdf")
        return response
    except pymysql.MySQLError as e:
        logger.error(f"Failed to display resume: {e}", exc_info=True)
        return jsonify({"error": f"Failed to display resume: {str(e)}"}), 500
    finally:
        _safe_close_conn(conn, request.path)

@recruitment_bp.route('/resume_review', methods=['GET'])
def get_resume_reviews():
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'error': 'Token missing'}), 401
    actor_emp_id = decode_jwt(token_header)
    if not actor_emp_id:
        return jsonify({'error': 'Invalid or expired token'}), 401
    logger.debug(f"Actor emp_id: {actor_emp_id} from {request.remote_addr}")

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (actor_emp_id,)
        )
        actor_role_record = cursor.fetchone()
        if not actor_role_record or actor_role_record['user_role'].lower() not in ['admin', 'hr']:
            return jsonify({'error': 'Access denied: Insufficient privileges'}), 403

        cursor.execute("""
            SELECT rr.id, rr.email, rr.name, rr.phone, rr.rating, rr.job_id, jd.company_name, rr.notified
            FROM resume_review rr
            LEFT JOIN JD jd ON rr.job_id = jd.job_id
        """)
        results = cursor.fetchall()
        return jsonify([{
            "id": r['id'],
            "email": r['email'],
            "phone": r['phone'],
            "name": r['name'],
            "rating": r['rating'],
            "job_id": r['job_id'],
            "company_name": r['company_name'],
            "notified": r['notified']
        } for r in results]), 200
    except pymysql.MySQLError as e:
        logger.error(f"Database error: {e}", exc_info=True)
        return jsonify({"error": f"Failed to fetch reviews: {str(e)}"}), 500
    finally:
        _safe_close_conn(conn, request.path)

@recruitment_bp.route('/job_roles', methods=['GET', 'POST'])
@recruitment_bp.route('/job_roles/<int:job_id>', methods=['PUT', 'DELETE'])
def job_roles(job_id=None):
    token_header = request.headers.get('Authorization')
    if not token_header:
        return jsonify({'error': 'Token missing'}), 401
    actor_emp_id = decode_jwt(token_header)
    if not actor_emp_id:
        return jsonify({'error': 'Invalid or expired token'}), 401
    logger.debug(f"Actor emp_id: {actor_emp_id} from {request.remote_addr}")

    conn = get_db_connection()
    if not conn:
        return jsonify({'error': 'Database connection failed'}), 500

    try:
        cursor = conn.cursor()
        cursor.execute(
            'SELECT ur.user_role FROM user u JOIN user_role ur ON u.role_id = ur.role_id WHERE u.emp_id = %s',
            (actor_emp_id,)
        )
        actor_role_record = cursor.fetchone()
        if not actor_role_record or actor_role_record['user_role'].lower() not in ['admin', 'hr']:
            return jsonify({'error': 'Access denied: Insufficient privileges'}), 403

        if request.method == 'GET':
            cursor.execute("""
                SELECT job_id, role_name, job_name, job_description, required_skills, company_name, 
                    experience, start_date, hiring_manager, created_by, current_status
                FROM JD
            """)
            results = cursor.fetchall()
            return jsonify([{
                "job_id": r['job_id'],
                "role_name": r['role_name'],
                "job_name": r['job_name'],
                "job_description": r['job_description'],
                "required_skills": r['required_skills'],
                "company_name": r['company_name'],
                "experience": r['experience'],
                "start_date": r['start_date'].isoformat() if r['start_date'] else None,
                "hiring_manager": r['hiring_manager'],
                "created_by": r['created_by'],
                "current_status": r['current_status']
            } for r in results]), 200
        
        elif request.method == 'POST':
            data = request.get_json()
            if not data:
                return jsonify({"error": "No data provided"}), 400
            required_fields = ['job_id', 'role_name', 'job_name', 'job_description', 'required_skills', 
                            'company_name', 'start_date', 'hiring_manager', 'current_status']
            if not all(field in data for field in required_fields):
                return jsonify({"error": "Missing required fields"}), 400

            try:
                job_id = int(data['job_id'])
                if job_id <= 0:
                    return jsonify({"error": "Invalid job_id: must be a positive integer"}), 400
            except (ValueError, TypeError):
                return jsonify({"error": "Invalid job_id: must be a valid integer"}), 400

            for field in ['role_name', 'job_name', 'job_description', 'required_skills', 'company_name']:
                if not isinstance(data[field], str) or not data[field].strip() or len(data[field]) > 255:
                    return jsonify({"error": f"Invalid {field}: must be a non-empty string, max 255 characters"}), 400

            if data['required_skills']:
                skills = [s.strip() for s in data['required_skills'].split(',') if s.strip()]
                if not skills:
                    return jsonify({"error": "Invalid required_skills: must be a comma-separated list of non-empty skills"}), 400

            experience = data.get('experience')
            if experience and (not isinstance(experience, str) or len(experience) > 50):
                return jsonify({"error": "Invalid experience: must be a string, max 50 characters"}), 400

            try:
                start_date = datetime.strptime(data['start_date'], '%Y-%m-%d').date()
                if start_date < datetime.now().date():
                    return jsonify({"error": "start_date cannot be in the past"}), 400
            except ValueError:
                return jsonify({"error": "Invalid start_date: must be in YYYY-MM-DD format"}), 400

            # Validate hiring_manager only
            if not isinstance(data['hiring_manager'], str) or len(data['hiring_manager']) > 50:
                return jsonify({"error": "Invalid hiring_manager: must be a string, max 50 characters"}), 400
            cursor.execute("SELECT emp_id FROM user WHERE emp_id = %s", (data['hiring_manager'],))
            if not cursor.fetchone():
                return jsonify({"error": "Invalid hiring_manager: user does not exist"}), 400

            if data['current_status'] not in ['active', 'filled']:
                return jsonify({"error": "Invalid current_status: must be 'active' or 'filled'"}), 400

            created_by = actor_emp_id

            cursor.execute("""
                INSERT INTO JD (job_id, role_name, job_name, job_description, required_skills, company_name, 
                            experience, start_date, hiring_manager, created_by, current_status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (job_id, data['role_name'], data['job_name'], data['job_description'], data['required_skills'], 
                data['company_name'], experience, start_date, data['hiring_manager'], 
                created_by, data['current_status']))
            conn.commit()
            return jsonify({
                "message": "Job role added",
                "job_role": {
                    **data,
                    "experience": experience,
                    "start_date": start_date.isoformat(),
                    "created_by": created_by
                }
            }), 201

        elif request.method == 'PUT':
            data = request.get_json()
            if not data:
                return jsonify({"error": "No data provided"}), 400

            # Fetch existing job role
            cursor.execute("""
                SELECT job_id, role_name, job_name, job_description, required_skills, company_name, 
                    experience, start_date, hiring_manager, created_by, current_status
                FROM JD WHERE job_id = %s
            """, (job_id,))
            existing_job = cursor.fetchone()
            if not existing_job:
                return jsonify({"error": f"Job role with job_id {job_id} not found"}), 404

            # Prepare update fields
            update_fields = {}
            update_values = []

            # Validate and update fields if provided
            if 'role_name' in data:
                if not isinstance(data['role_name'], str) or not data['role_name'].strip() or len(data['role_name']) > 255:
                    return jsonify({"error": "Invalid role_name: must be a non-empty string, max 255 characters"}), 400
                update_fields['role_name'] = data['role_name']
                update_values.append(data['role_name'])

            if 'job_name' in data:
                if not isinstance(data['job_name'], str) or not data['job_name'].strip() or len(data['job_name']) > 255:
                    return jsonify({"error": "Invalid job_name: must be a non-empty string, max 255 characters"}), 400
                update_fields['job_name'] = data['job_name']
                update_values.append(data['job_name'])

            if 'job_description' in data:
                if not isinstance(data['job_description'], str) or not data['job_description'].strip() or len(data['job_description']) > 255:
                    return jsonify({"error": "Invalid job_description: must be a non-empty string, max 255 characters"}), 400
                update_fields['job_description'] = data['job_description']
                update_values.append(data['job_description'])

            if 'required_skills' in data:
                if not isinstance(data['required_skills'], str) or not data['required_skills'].strip() or len(data['required_skills']) > 255:
                    return jsonify({"error": "Invalid required_skills: must be a non-empty string, max 255 characters"}), 400
                skills = [s.strip() for s in data['required_skills'].split(',') if s.strip()]
                if not skills:
                    return jsonify({"error": "Invalid required_skills: must be a comma-separated list of non-empty skills"}), 400
                update_fields['required_skills'] = data['required_skills']
                update_values.append(data['required_skills'])

            if 'company_name' in data:
                if not isinstance(data['company_name'], str) or not data['company_name'].strip() or len(data['company_name']) > 255:
                    return jsonify({"error": "Invalid company_name: must be a non-empty string, max 255 characters"}), 400
                update_fields['company_name'] = data['company_name']
                update_values.append(data['company_name'])

            if 'experience' in data:
                if data['experience'] and (not isinstance(data['experience'], str) or len(data['experience']) > 50):
                    return jsonify({"error": "Invalid experience: must be a string, max 50 characters"}), 400
                update_fields['experience'] = data['experience']
                update_values.append(data['experience'])

            if 'start_date' in data:
                try:
                    start_date = datetime.strptime(data['start_date'], '%Y-%m-%d').date()
                    if start_date < datetime.now().date():
                        return jsonify({"error": "start_date cannot be in the past"}), 400
                    update_fields['start_date'] = start_date
                    update_values.append(start_date)
                except ValueError:
                    return jsonify({"error": "Invalid start_date: must be in YYYY-MM-DD format"}), 400

            if 'hiring_manager' in data:
                if not isinstance(data['hiring_manager'], str) or len(data['hiring_manager']) > 50:
                    return jsonify({"error": "Invalid hiring_manager: must be a string, max 50 characters"}), 400
                cursor.execute("SELECT emp_id FROM user WHERE emp_id = %s", (data['hiring_manager'],))
                if not cursor.fetchone():
                    return jsonify({"error": "Invalid hiring_manager: user does not exist"}), 400
                update_fields['hiring_manager'] = data['hiring_manager']
                update_values.append(data['hiring_manager'])

            if 'current_status' in data:
                if data['current_status'] not in ['active', 'filled']:
                    return jsonify({"error": "Invalid current_status: must be 'active' or 'filled'"}), 400
                update_fields['current_status'] = data['current_status']
                update_values.append(data['current_status'])

            if not update_fields:
                return jsonify({"error": "No valid fields provided for update"}), 400

            # Build and execute update query
            set_clause = ', '.join(f"{field} = %s" for field in update_fields)
            update_values.append(job_id)
            query = f"UPDATE JD SET {set_clause} WHERE job_id = %s"
            cursor.execute(query, update_values)
            conn.commit()

            # Fetch updated job role
            cursor.execute("""
                SELECT job_id, role_name, job_name, job_description, required_skills, company_name, 
                    experience, start_date, hiring_manager, created_by, current_status
                FROM JD WHERE job_id = %s
            """, (job_id,))
            updated_job = cursor.fetchone()

            return jsonify({
                "message": "Job role updated",
                "job_role": {
                    "job_id": updated_job['job_id'],
                    "role_name": updated_job['role_name'],
                    "job_name": updated_job['job_name'],
                    "job_description": updated_job['job_description'],
                    "required_skills": updated_job['required_skills'],
                    "company_name": updated_job['company_name'],
                    "experience": updated_job['experience'],
                    "start_date": updated_job['start_date'].isoformat() if updated_job['start_date'] else None,
                    "hiring_manager": updated_job['hiring_manager'],
                    "created_by": updated_job['created_by'],
                    "current_status": updated_job['current_status']
                }
            }), 200

        elif request.method == 'DELETE':
            # Check if job role exists
            cursor.execute("SELECT job_id FROM JD WHERE job_id = %s", (job_id,))
            existing_job = cursor.fetchone()
            if not existing_job:
                return jsonify({"error": f"Job role with job_id {job_id} not found"}), 404

            # Check for associated resume reviews
            cursor.execute("SELECT COUNT(*) as count FROM resume_review WHERE job_id = %s", (job_id,))
            review_count = cursor.fetchone()['count']
            if review_count > 0:
                return jsonify({"error": f"Cannot delete job role with job_id {job_id}: {review_count} resume reviews are associated with it"}), 400

            # Delete job role
            cursor.execute("DELETE FROM JD WHERE job_id = %s", (job_id,))
            conn.commit()
            logger.info(f"Job role with job_id {job_id} deleted by emp_id {actor_emp_id}")
            return jsonify({"message": f"Job role with job_id {job_id} deleted successfully"}), 200

    except pymysql.IntegrityError as e:
        logger.error(f"Database integrity error: {e}", exc_info=True)
        conn.rollback()
        if e.args[0] == 1062:
            return jsonify({"error": f"Job role with this role_name/job_name already exists"}), 409
        return jsonify({"error": "Database constraint violated"}), 400
    except pymysql.MySQLError as e:
        logger.error(f"Database error: {e}", exc_info=True)
        conn.rollback()
        return jsonify({"error": f"Failed to process job role: {str(e)}"}), 500
    finally:
        _safe_close_conn(conn, request.path)
