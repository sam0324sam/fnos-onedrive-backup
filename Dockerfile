ARG RCLONE_VERSION=1.75.1
FROM rclone/rclone:${RCLONE_VERSION}
RUN apk add --no-cache python3 bash tzdata tar
WORKDIR /app
ENTRYPOINT ["python3", "/app/scripts/sync_manager.py"]
CMD ["--daemon"]
