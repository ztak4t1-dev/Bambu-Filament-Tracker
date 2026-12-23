FROM --platform=$BUILDPLATFORM python:3.12-slim AS artwork
WORKDIR /app
COPY tools/install_brand_logos.py tools/
COPY static/brand-catalog.js static/
RUN python tools/install_brand_logos.py

FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt requests

COPY bambu_mqtt.py filament_tracker.py filament_brands.py filament_profiles.py filament_calibrations.py spool_print_usage.py cloud_print_usage.py get_credentials.py ./
COPY templates/ templates/
COPY static/ static/
COPY --from=artwork /app/static/brands/marks/ static/brands/marks/
COPY config.example.py LICENSE ./

RUN useradd -m -u 1000 app

ENV FILAMENT_TRACKER_DATA_DIR=/app/data
RUN mkdir -p /app/data /app/config && chown app:app /app/data /app/config
VOLUME /app/data
VOLUME /app/config

USER app

EXPOSE 5000

CMD ["python3", "filament_tracker.py", "--port", "5000"]
