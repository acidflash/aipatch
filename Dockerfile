FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt requirements-dev.txt ./
ARG DEV=false
RUN pip install --no-cache-dir -r requirements.txt \
 && if [ "$DEV" = "true" ]; then pip install --no-cache-dir -r requirements-dev.txt; fi
COPY app ./app
COPY tests ./tests
COPY pytest.ini ./
RUN useradd -u 1000 -m bot && mkdir -p /data && chown bot /data
USER bot
CMD ["python", "-m", "app.main"]
