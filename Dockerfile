FROM python:3.13-alpine AS version
# The commit being built, shown in the page footer; only the hash leaves this stage
RUN apk add --no-cache git
COPY .git /src/.git
RUN git -C /src rev-parse --short HEAD > /version

FROM python:3.13-alpine
# deno lets yt-dlp solve YouTube's JavaScript challenges
RUN apk add --no-cache ffmpeg deno
ENV PATH=/venv/bin:$PATH PYTHONUNBUFFERED=1 HOME=/tmp
WORKDIR /app
COPY requirements.txt .
# Installed as root so the app can't change its own packages; rebuild the image to update yt-dlp
RUN python -m venv /venv && pip install --no-cache-dir -r requirements.txt
COPY --from=version /version .
COPY app.py index.html manifest.webmanifest icon.png ./
USER 1000:1000
EXPOSE 8085
CMD ["python", "app.py"]
