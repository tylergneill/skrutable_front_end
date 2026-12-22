FROM python:3.14-slim-trixie
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN groupadd appgroup && \
    useradd -r -M -G appgroup sanskrit
# Bulk data/media assets first: large and rarely changed, so edits to the
# app's css/js/templates below don't invalidate ~150MB of unchanged layers.
# assets/wsc2022 (WSC talk videos) is not copied: on the server
# it is mounted from the host (see kalpataru-grove scripts/redeploy.sh).
COPY --chown=sanskrit:appgroup assets/meter_analyses /app/assets/meter_analyses
COPY --chown=sanskrit:appgroup assets/melodies /app/assets/melodies
COPY --chown=sanskrit:appgroup assets/ocr_comparison /app/assets/ocr_comparison
COPY --chown=sanskrit:appgroup assets/videos /app/assets/videos

# Everything else: small and frequently changed.
COPY --chown=sanskrit:appgroup assets/css /app/assets/css
COPY --chown=sanskrit:appgroup assets/js /app/assets/js
# The GCP key (assets/uploader.json) is never copied in: images go to public
# Docker Hub. On the server it is mounted at runtime (kalpataru-grove scripts/redeploy.sh).
COPY --chown=sanskrit:appgroup assets/favicon.png assets/ui_screenshot.png assets/ui_screenshot_old.png assets/openapi.yaml /app/assets/
COPY --chown=sanskrit:appgroup templates /app/templates
COPY --chown=sanskrit:appgroup ./*.py /app/
COPY --chown=sanskrit:appgroup ./VERSION /app/
USER sanskrit
ENV PORT=5010
CMD gunicorn 'flask_app:app' \
  --bind 0.0.0.0:$PORT \
  --workers 4 \
  --threads 4 \
  --timeout 1200 \
  --log-level info \
  --error-logfile -
EXPOSE 5010