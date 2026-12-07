FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    GAS_DB_PATH=/app/var/gas_cylinder.db

COPY src ./src
COPY docs ./docs
COPY configs ./configs
COPY sample_data ./sample_data
COPY tests ./tests

RUN mkdir -p /app/var

EXPOSE 8000

CMD ["python3", "-m", "gas_cylinder_recall.server", "--host", "0.0.0.0", "--port", "8000"]
