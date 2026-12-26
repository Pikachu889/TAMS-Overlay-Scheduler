FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app/src

COPY requirements-lock.txt /app/requirements-lock.txt
RUN pip install --no-cache-dir -r /app/requirements-lock.txt

COPY src/ /app/src/

EXPOSE 8790
CMD ["python", "-m", "tams.relay_server", "--host", "0.0.0.0", "--port", "8790", "--trust-proxy-headers"]
