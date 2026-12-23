FROM python:3.11-slim

WORKDIR /app

# 依赖层（利用构建缓存）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 代码与配置
COPY run.py .
COPY src ./src
COPY web ./web
COPY config ./config

# 运行时数据目录
RUN mkdir -p /app/data

ENV OSINT_DB_BACKEND=sqlite
EXPOSE 8080

CMD ["python", "run.py"]
