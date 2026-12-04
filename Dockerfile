FROM python:3.11-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -qy --no-install-recommends ca-certificates libasound2t64 libatk1.0-0t64 libatk-bridge2.0-0t64 libatspi2.0-0 libcairo2 libdbus-1-3 libdrm2 libgbm1 libglib2.0-0t64 libgtk-3-0t64 libnss3 libpango-1.0-0 libx11-xcb1 libxcomposite1 libxdamage1 libxext6 libxfixes3 libxkbcommon0 libxrandr2 libxshmfence1 libcups2t64 libatomic1 fonts-liberation && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin app

WORKDIR /app
COPY requirements.txt ./
# Use the Playwright version tested with the pinned Cloak build in this image.
RUN python -m pip install --disable-pip-version-check --no-cache-dir -r requirements.txt playwright==1.65.2

COPY signin.py ./
COPY mbautosign/ ./mbautosign/
RUN install -d -o 10001 -g 10001 /app/.cloak-profile /app/.cloak-bin /app/logs

ARG APP_REVISION=unknown
LABEL org.opencontainers.image.revision=$APP_REVISION

USER 10001:10001
CMD ["python", "-X", "utf8", "signin.py"]
