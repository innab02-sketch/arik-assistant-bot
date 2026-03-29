#!/bin/bash
# Start the Personal Assistant Bot
# Usage: ./start.sh

cd "$(dirname "$0")"

# Load environment variables from .env file if it exists
if [ -f .env ]; then
    export $(grep -v '^#' .env | xargs)
    echo "Loaded environment from .env"
fi

echo "Starting Personal Assistant Bot..."
python3 bot.py
