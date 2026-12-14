FROM python:3.13-alpine
# deno lets yt-dlp solve YouTube's JavaScript challenges
RUN apk add --no-cache ffmpeg deno \
 && python -m venv /venv && chown -R 1000:1000 /venv
# The venv belongs to the app user so it can upgrade yt-dlp while running; HOME holds yt-dlp's cache
ENV PATH=/venv/bin:$PATH PYTHONUNBUFFERED=1 HOME=/tmp
USER 1000:1000
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py index.html ./
EXPOSE 8085
CMD ["python", "app.py"]
