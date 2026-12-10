# Sign-in page and session check for the family doors (used by Caddy's forward_auth).
FROM python:3.13-alpine
COPY auth.py /auth.py
# Each member's Webapp preferences (a volume mounted here takes this owner).
RUN mkdir -p /var/lib/family-prefs && chown 65534:65534 /var/lib/family-prefs && chmod 700 /var/lib/family-prefs
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "/auth.py"]
