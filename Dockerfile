FROM python:3.12-slim-bookworm
# Liga o pacote do GHCR ao repositório do GitHub (o GitHub Actions também preenche isso).
LABEL org.opencontainers.image.title="conector-firebird" \
      org.opencontainers.image.description="Conector Firebird 2.x/3.0 para migração Seven (n8n)" \
      org.opencontainers.image.version="1.2"
RUN apt-get update && apt-get install -y --no-install-recommends libfbclient2 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ ./app/
ENV PASTA_DADOS=/dados PASTA_NO_SERVIDOR=/firebird/data FB_LIB=libfbclient.so.2 \
    APAGAR_BANCOS_APOS_HORAS=72 APAGAR_RESULTADOS_APOS_DIAS=30 LIMPEZA_INTERVALO_MINUTOS=60
EXPOSE 8080
# /saude responde 200 mesmo se um Firebird estiver fora; serve para saber se a API está de pé.
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/saude', timeout=8)" || exit 1
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--timeout-keep-alive", "600"]
