FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

WORKDIR /app
COPY cinema_watcher ./cinema_watcher
COPY config.example.json web.example.json ./

# 零第三方依赖，无需 pip install。
# config.json 与 data/ 通过 volume 挂载（见 docker-compose.yml），
# 这样改配置、保留去重状态都不用重建镜像。
RUN mkdir -p /app/data && useradd -m watcher && chown -R watcher /app
USER watcher

CMD ["python3", "-m", "cinema_watcher", "-c", "config.json", "run"]
