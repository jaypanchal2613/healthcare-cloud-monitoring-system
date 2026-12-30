FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

COPY app/ .
COPY monitoring/ /monitoring/

# Allow the existing Flask API to import the monitoring queue helper.
ENV PYTHONPATH=/monitoring

EXPOSE 5000

CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--threads", "4", "--timeout", "60", "app:app"]
