FROM python:3.12-slim

RUN useradd -m -u 1000 user

USER user

ENV HOME=/home/user \
    PATH=/home/user/.local/bin:$PATH \
    TZ=Europe/Paris \
    MLFLOW_HOST=0.0.0.0 \
    MLFLOW_PORT=7860 \
    MLFLOW_WORKERS=1 \
    MLFLOW_SERVER_ALLOWED_HOSTS=yoannrobert-access-it-mlflow.hf.space \
    MLFLOW_SERVER_CORS_ALLOWED_ORIGINS=https://yoannrobert-access-it-mlflow.hf.space \
    MLFLOW_SERVER_X_FRAME_OPTIONS=NONE \
    MLFLOW_BOTO_CLIENT_ADDRESSING_STYLE=path \
    MLFLOW_SERVER_ENABLE_JOB_EXECUTION=false \
    MLFLOW_DISABLE_TELEMETRY=true

RUN mkdir $HOME/app

WORKDIR $HOME/app

RUN pip install --no-cache-dir mlflow==3.18.0 "psycopg[binary]>=3.3,<4" "boto3>=1.43,<2"

EXPOSE 7860

ENTRYPOINT ["mlflow", "server"]
