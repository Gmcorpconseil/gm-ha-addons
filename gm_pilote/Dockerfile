ARG BUILD_FROM
FROM ${BUILD_FROM}
RUN apk add --no-cache python3 py3-aiohttp
COPY routines.py fiches.py atelier.py pilote.py /app/
WORKDIR /app
# with-contenv : charge l'environnement de l'extension (dont SUPERVISOR_TOKEN) fourni par s6-overlay
CMD ["/usr/bin/with-contenv", "python3", "-u", "/app/pilote.py"]
