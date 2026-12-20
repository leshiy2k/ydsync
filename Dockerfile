FROM python:3.12-alpine
RUN apk add --no-cache tzdata
WORKDIR /app
COPY ydsync /app/ydsync
ENV YDSYNC_WEB_HOST=0.0.0.0 PYTHONUNBUFFERED=1 PYTHONPATH=/app YDSYNC_CONFIG=/config/config.toml
ENTRYPOINT ["python", "-m", "ydsync"]
CMD ["daemon"]
EXPOSE 8384
