FROM python:3.11-slim

# Install system dependencies required for building some Python packages
RUN apt-get update && apt-get install -y \
    gcc g++ make \
    python3-dev \
    libffi-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first so this layer stays cached across
# app-code-only changes (pyproject.toml only exists to give pip a
# dependency list to resolve - the app itself is a flat script layout,
# not an installable package).
COPY ./app/pyproject.toml ./
RUN pip install --upgrade pip && \
    pip install --no-cache-dir .

# Copy the rest of the app
COPY ./app /app

# Expose the port
EXPOSE 8080

# Long timeout: PCA/PaCMAP/KMeans on large uploads can exceed gunicorn's 30s
# default. Needs a reachable Redis (REDIS_HOST/REDIS_PORT, default host `redis`) -
# all session state is server-side; nginx is optional.
# Runtime override: pass a different command, e.g. `docker run <img> gunicorn
# --workers=4 -b 0.0.0.0:8080 app:server`.
CMD ["gunicorn", "--workers=4", "--timeout=360", "-b", "0.0.0.0:8080", "app:server"]
