# Render deployment for ClipForge
# Uses Python 3.11 with ffmpeg pre-installed
FROM python:3.11-slim

# Install system dependencies including ffmpeg
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    git \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Set working directory
WORKDIR /app

# Copy requirements first for better caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY clipforge.py webui.py index.html ./
COPY fonts/ ./fonts/

# Create necessary directories
RUN mkdir -p sources history clips downloads tmp_jobs cache

# Render sets PORT environment variable
ENV PORT=8765
ENV PYTHONUNBUFFERED=1

# Expose port
EXPOSE 8765

# Run the web UI
CMD ["python", "webui.py", "--no-browser"]