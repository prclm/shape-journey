FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends potrace libcairo2 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md requirements-docker.txt ./
COPY src ./src
RUN pip install --no-cache-dir -r requirements-docker.txt \
    && pip install --no-cache-dir --no-deps .

ENTRYPOINT ["plotter-svg"]
CMD ["--help"]
