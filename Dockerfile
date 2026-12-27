FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY data ./data
RUN useradd --create-home app && mkdir -p /srv/var && chown app /srv/var
USER app
ENV DATABASE_URL=sqlite:////srv/var/twiggy.db PORT=8000
EXPOSE 8000
# Trust the platform proxy so URLs are https.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'"]
