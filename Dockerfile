# Hundo API — FastAPI backend image (Render deployment, Step 15).
# The agent/data layer are unchanged; this just packages api.main:app.
#
# Local Streamlit dev UI is unaffected (run it outside Docker with
#   streamlit run app.py
# ). If you ever want a Streamlit container instead, swap the CMD to:
#   CMD ["streamlit", "run", "app.py", "--server.port=8501", "--server.address=0.0.0.0"]
FROM python:3.11-slim

WORKDIR /app

# Install deps first so the layer caches across code changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
# The sandbox child runs as `nobody` (24.8): it must READ the runner + frames
# module (host checkouts can be 0700 and COPY keeps modes) but write nothing.
RUN chmod -R a+rX,go-w /app

# glibc gives each thread its own malloc arena; the 16-thread snapshot fetch then
# fragments RSS. With 2 arenas a 426k-achievement build's fetch phase peaks at
# ~295 MB INCLUDING the 160 MB API process (24.7a, measured in this image).
ENV MALLOC_ARENA_MAX=2

# Render injects $PORT; default to 8000 for local `docker run`.
ENV PORT=8000
EXPOSE 8000

# Shell form so ${PORT} expands at runtime.
CMD ["sh", "-c", "uvicorn api.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
