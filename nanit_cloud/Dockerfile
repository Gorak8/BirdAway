FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*
ENV TZ=America/New_York PYTHONUNBUFFERED=1
WORKDIR /app
# setup.sh copies nanit_export.py and nanit_report.py in from ../nanit_export before building
COPY main.py nanit_export.py nanit_report.py ./
RUN useradd --uid 10001 app
USER app
CMD ["python", "main.py"]
