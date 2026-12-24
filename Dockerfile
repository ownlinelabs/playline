FROM python:3.12-slim

WORKDIR /app
COPY playline.py server.py friends.py ./
COPY static/ ./static/

ENV PLAYLINE_DATA_DIR=/data \
    PLAYLINE_PORT=8790 \
    PLAYLINE_PUBLIC_PORT=8791 \
    PYTHONUNBUFFERED=1

EXPOSE 8790
VOLUME ["/data"]

CMD ["python3", "server.py", "serve"]
