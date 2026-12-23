FROM python:3.13-alpine
ARG APP_VERSION=1
ARG BEHAVIOUR=fine
ENV APP_VERSION=$APP_VERSION BEHAVIOUR=$BEHAVIOUR
COPY server.py /server.py
CMD ["python", "-u", "/server.py"]
