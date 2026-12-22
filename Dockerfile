FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# numpy: l'unica dipendenza pip, per la griglia di battiti sul brano intero (wledbridge/grid.py).
# In un layer suo, prima dei sorgenti: cambiare versione non rifà lo strato di apt.
RUN pip install --no-cache-dir numpy==2.5.5

WORKDIR /app
COPY bridge.py .
COPY wledbridge/ ./wledbridge/

# container non root
RUN useradd -r -u 10001 wled
USER wled

CMD ["python3", "-u", "bridge.py"]
