#!/bin/bash

set -e

BACKEND_DIR="/root/hrms/backend"
FLASK_APP="main.py"
PORT=5000
VENV_DIR="hrms"
LOGFILE="flask.log"
SERVICE_NAME="hrms-backend"

echo "Starting backend deployment from $BACKEND_DIR..."

# Step 1: Confirm required files exist
echo "Validating required files and folders..."

if [ ! -f "$BACKEND_DIR/requirements.txt" ]; then
  echo "requirements.txt not found in $BACKEND_DIR — cannot install Python dependencies."
  exit 1
fi

if [ ! -f "$BACKEND_DIR/$FLASK_APP" ]; then
  echo "$FLASK_APP not found in $BACKEND_DIR — expected Flask app entry point."
  exit 1
fi

# Step 2: Setup Python backend
echo "Setting up Python backend..."
cd "$BACKEND_DIR"
rm -rf "$VENV_DIR"
python3.12 -m venv "$VENV_DIR"
source "$VENV_DIR/bin/activate"

pip install --upgrade pip
pip install -r requirements.txt
python -m spacy download en_core_web_sm
pip install gunicorn

deactivate

# Step 3: Create systemd service if not exists
echo "Creating systemd service..."

cat <<EOF > /etc/systemd/system/$SERVICE_NAME.service
[Unit]
Description=Gunicorn instance to serve HRMS Flask app
After=network.target

[Service]
User=root
Group=www-data
WorkingDirectory=/root/hrms/backend
ExecStart=/root/hrms/backend/hrms/bin/gunicorn -k eventlet -b 127.0.0.1:5000 main:app

[Install]
WantedBy=multi-user.target
EOF

# Step 4: Reload and start the service
sudo systemctl daemon-reload
sudo systemctl enable $SERVICE_NAME
sudo systemctl restart $SERVICE_NAME

echo "Systemd service $SERVICE_NAME created and started."
echo "Check logs with: sudo journalctl -u $SERVICE_NAME -f"

echo "✅ Backend deployment complete!"

