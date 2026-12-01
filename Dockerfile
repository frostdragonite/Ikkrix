FROM python:3.13-slim

# Show print() output in docker/Railway logs immediately
ENV PYTHONUNBUFFERED=1

# ffmpeg: merges HD video+audio and shrinks videos over Discord's upload limit
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
# yt-dlp is unpinned so every redeploy picks up the latest Facebook fixes
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
CMD ["python", "bot.py"]
