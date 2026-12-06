# Same Docker Official Image, distributed by Docker on AWS ECR Public.
FROM public.ecr.aws/docker/library/alpine:3.23

RUN apk add --no-cache ca-certificates curl python3
COPY server.py /app/server.py
COPY auth.py /app/auth.py
COPY web/ /app/web/

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
EXPOSE 6789
ENTRYPOINT ["python3", "/app/server.py"]
