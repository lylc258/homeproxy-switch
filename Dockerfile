FROM python:3.12-alpine
RUN apk add --no-cache curl ca-certificates tzdata \
    && pip install --no-cache-dir IP2Location==8.12.0
ENV TZ=Asia/Shanghai PYTHONUNBUFFERED=1
WORKDIR /app
EXPOSE 8666
CMD ["python3", "-u", "/app/app.py"]
