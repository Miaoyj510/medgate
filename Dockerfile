# MedGate 运行镜像（增量 1.15，PRD 13.7.2 开发态 / 13.8.2 院内生产态）
#
# 本机（Win11 / i5-1135G7 / 16GB / Iris Xe）只跑 api + 判定内核：
# 判定链路是纯 Python 规则引擎，不加载模型，内存占用与显卡无关；
# 大模型走云端 API Key（MiniMax），容器内**不做推理**。
# 基础镜像可参数化：默认 3.12-slim；离线或受限环境可用
# --build-arg PYTHON_BASE=3.11-slim 复用本地已有镜像（pyproject 要求 >=3.11，
# CI 同时跑 3.11/3.12，两个版本都是受支持目标）。
ARG PYTHON_BASE=3.12-slim
FROM python:${PYTHON_BASE} AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 只装运行所需，dev 依赖不进生产镜像
COPY medgate/pyproject.toml ./medgate/pyproject.toml
COPY medgate/src ./medgate/src
COPY medgate/seed ./medgate/seed
# 构建期可通过 --build-arg PIP_INDEX_URL 指向内网镜像源（院内私有化部署场景，PRD 13.8.7）
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --index-url "${PIP_INDEX_URL}" ./medgate

# 非 root 运行（PRD 13.8.4：最小权限）
# /app/data 与 /data 都要归运行用户：SQLite 场景下挂载点常写 /data，
# 只建 /app/data 会让容器以 PermissionError 起不来（真机跑出来的坑）
RUN useradd --create-home --shell /usr/sbin/nologin medgate \
 && mkdir -p /app/data /data \
 && chown -R medgate:medgate /app /data
USER medgate

# **不烤入库口令**（R10-S24①）：此前镜像 ENV 里写死了
# `postgresql+psycopg://medgate:medgate@db:5432/medgate`，
# `docker inspect` 就能看到弱口令，与 PRD 13.8.9 自述的红线相违。
# DATABASE_URL 由编排层通过环境变量注入。
ENV MEDGATE_WORKERS=0 \
    API_HOST=0.0.0.0 \
    API_PORT=8000

EXPOSE 8000

# 健康检查打的是 /ready（数据库不通就 503），不是 /health（degraded 也算活着）
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=4).status == 200 else 1)"

CMD ["sh", "-c", "python -m medgate.serve"]
