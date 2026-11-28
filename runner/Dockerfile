FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MPLBACKEND=Agg
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && mkdir /app /inputs /outputs
WORKDIR /outputs
USER 65534:65534
CMD ["python", "-B", "/app/run.py"]
