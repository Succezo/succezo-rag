FROM python:3.12-slim
RUN useradd -m raguser
WORKDIR /app
COPY . /app
RUN chown -R raguser:raguser /app
USER raguser
ENV RAGOS_PORT=8890 RAGOS_DATA=/app/data PYTHONUNBUFFERED=1
EXPOSE 8890
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8890/api/v1/health')"
CMD ["python3", "-m", "api.server"]
