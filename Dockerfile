FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NARVI_KERN_PATH=/app/kern \
    NARVI_SEAM_PATH=/app/erp-control-seam \
    NARVI_MELLON_CONTRACT_PATH=/app/contracts/event-envelope/envelope.py

WORKDIR /app

COPY requirements-eval.txt /app/requirements-eval.txt
RUN pip install --no-cache-dir --no-compile -r /app/requirements-eval.txt

COPY . /app

EXPOSE 8775

CMD ["python", "narvi-plataforma/servir.py", "--host", "0.0.0.0", "--puerto", "8775", "--no-abrir"]
