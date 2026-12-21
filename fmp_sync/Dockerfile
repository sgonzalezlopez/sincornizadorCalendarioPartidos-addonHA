FROM python:3.12-bookworm
ENV PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
WORKDIR /opt/fmp
COPY app/requirements.txt app/requirements-browser.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-browser.txt \
    && python -m playwright install --with-deps chromium \
    && useradd --system --uid 10001 --create-home fmp \
    && chmod -R a+rX /opt/playwright
COPY app/ /opt/fmp/
COPY start.py /opt/fmp/start.py
CMD ["python", "/opt/fmp/start.py"]
