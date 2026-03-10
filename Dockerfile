FROM python:3.14-slim

WORKDIR /app

COPY server.py common.py ./

ENV PYTHONUNBUFFERED=1
ENV HOST=0.0.0.0
ENV PORT=8765

EXPOSE 8765

CMD ["python", "server.py"]
