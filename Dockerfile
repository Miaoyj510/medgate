# MedGate 运行镜像（增量 1.15，PRD 13.7.2 开发态 / 13.8.2 院内生产态）
#
# 本机（Win11 / i5-1135G7 / 16GB / Iris Xe）只跑 api + 判定内核：
# 判定链路是纯 Python 规则引擎，不加载模型，内存占用与显卡无关；
# 大模型走云端 API Key（MiniMax），容器内**不做推理**。
FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 只装运行所需，dev 依赖不进生产镜像
COPY medgate/pyproject.toml ./medgate/pyproject.toml
COPY medgate/src ./medgate/src
COPY medgate/seed ./medgate/seed
RUN pip install ./medgate

# 非 root 运行（PRD 13.8.4：最小权限）
RUN useradd --create-home --shell /usr/sbin/nologin medgate \
 && mkdir -p /app/data && chown -R medgate:medgate /app
USER medgate

ENV DATABASE_URL=postgresql+psycopg://medgate:medgate@db:5432/medgate \
    MEDGATE_WORKERS=0 \
    API_HOST=0.0.0.0 \
    API_PORT=8000

EXPOSE 8000

# 健康检查打的是 /ready（数据库不通就 503），不是 /health（degraded 也算活着）
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=4).status == 200 else 1)"

CMD ["sh", "-c", "python -m medgate.serve"]
