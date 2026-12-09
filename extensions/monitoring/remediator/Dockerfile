FROM python:3.12-slim

# ssh is how the remediator reaches the host that reported the alert; the image
# ships nothing else, because every dependency here is one that can be missing
# when the estate is already broken.
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY remediator.py /app/remediator.py
COPY actions.json /etc/remediator/actions.json

ENV PYTHONUNBUFFERED=1
EXPOSE 9099
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:9099/healthz',timeout=4)"
CMD ["python3", "/app/remediator.py"]
