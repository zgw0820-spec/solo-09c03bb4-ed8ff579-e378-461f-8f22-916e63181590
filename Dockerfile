FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

EXPOSE 8000
# 演练所需的全部 UDP socket 都绑定在容器内 loopback，不对外暴露
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
