# The service needs the HCI user channel (CAP_NET_ADMIN) and the host's network namespace, which a
# container grants without sudo on the host; see compose.yml.
FROM python:3.13-slim
# make deploy prunes this project's superseded images by it.
LABEL org.opencontainers.image.title=casambi-bridge

ARG BUILD=unknown
ENV PYTHONUNBUFFERED=1 CASAMBI_BUILD=${BUILD}

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --root-user-action=ignore .

CMD ["python", "-m", "casambi_bridge"]
