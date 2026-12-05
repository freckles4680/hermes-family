# Sign-in page and session check for the family doors (used by Caddy's forward_auth).
FROM python:3.13-alpine
COPY auth.py /auth.py
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "/auth.py"]
