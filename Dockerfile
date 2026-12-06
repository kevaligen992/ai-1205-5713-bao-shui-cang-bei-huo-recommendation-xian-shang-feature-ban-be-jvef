FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    CUSTOMS_BOND_CONFIG=/app/configs/customs_feature_config.json \
    CUSTOMS_BOND_SAMPLE_DIR=/app/sample_data

COPY src ./src
COPY configs ./configs
COPY sample_data ./sample_data
COPY tests ./tests

EXPOSE 8000

CMD ["python3", "-m", "customs_bond_feats.server", "--host", "0.0.0.0", "--port", "8000"]
