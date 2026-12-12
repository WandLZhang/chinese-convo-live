# Gemini Transcribe 1 speech-to-text proxy for chinese-convo-live.
# Stateless thin Flask wrapper: passes browser audio directly to Vertex AI `gemini-transcribe-1`
# (no ffmpeg, no local model weights, scales cleanly to zero when idle).
FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py .

CMD exec gunicorn --bind :$PORT --workers 1 --threads 8 --timeout 120 main:app
