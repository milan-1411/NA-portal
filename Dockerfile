FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN DJANGO_DEBUG=0 DJANGO_SECRET_KEY=build DJANGO_BUILD_STEP=1 python manage.py collectstatic --noinput && chmod +x start.sh
EXPOSE 8000
# Railway (and most hosts) pass the port in $PORT; 8000 is the fallback for docker compose.
CMD ["sh", "start.sh"]
