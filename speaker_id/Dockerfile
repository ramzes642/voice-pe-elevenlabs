FROM python:3.12-slim
RUN pip install --no-cache-dir sherpa-onnx==2.0.4 numpy==2.5.5 onnxruntime==1.32.0 kaldi-native-fbank==1.24.0
COPY server.py hear.py /app/
ENV PYTHONUNBUFFERED=1
CMD ["python3", "/app/server.py"]
