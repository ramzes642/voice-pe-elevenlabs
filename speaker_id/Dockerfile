FROM python:3.12-slim
RUN pip install --no-cache-dir sherpa-onnx numpy
COPY server.py /app/server.py
ENV PYTHONUNBUFFERED=1
CMD ["python3", "/app/server.py"]
