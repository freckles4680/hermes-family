# Filtering proxy between the Hermes gateway and the sandbox Docker daemon.
FROM python:3.13-alpine
COPY guard.py /guard.py
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "/guard.py"]
