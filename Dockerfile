# The service needs the HCI user channel (CAP_NET_ADMIN) and the host's network namespace, which a
# container grants without sudo on the host; see compose.yml.
FROM python:3.13-slim
# make deploy prunes this project's superseded images by it.
LABEL org.opencontainers.image.title=casambi-bridge
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app/src

WORKDIR /app
# The dependencies first, pinned: their layer is rebuilt only when the lock changes.
COPY requirements.lock ./
RUN pip install --no-cache-dir --root-user-action=ignore -r requirements.lock
# The source runs from where it is copied; compiled here, since the container's filesystem is
# read-only.
COPY src ./src
RUN python -m compileall -q src

# Last: it changes with every commit, and nothing after it is rebuilt for it.
ARG BUILD=unknown
ENV CASAMBI_BUILD=${BUILD}

CMD ["python", "-m", "casambi_bridge"]
