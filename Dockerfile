FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg aria2 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY app.py fastdl.py ./
RUN pip install --no-cache-dir fastapi==0.115.6 "uvicorn[standard]==0.34.0" "yt-dlp>=2026.1.1"
ENV PORT=7860
EXPOSE 7860
CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT}"]
