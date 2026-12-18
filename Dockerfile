FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libopus0 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --create-home minbot && chown minbot /app
COPY bot.py .
COPY src/utils/auction.py src/utils/auction_search.js ./src/utils/
USER minbot
CMD ["python", "-u", "bot.py"]
