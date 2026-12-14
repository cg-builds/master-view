FROM python:3.12-alpine
RUN apk add --no-cache git tzdata
WORKDIR /app
COPY *.py index.html ./
COPY fonts ./fonts
ENV PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
EXPOSE 8770
CMD ["python", "-u", "server.py"]
