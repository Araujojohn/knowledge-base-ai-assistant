FROM python:3.13-slim-bookworm

WORKDIR /app

COPY requirements.txt .

# Nada roda pip depois do build: fora da imagem, junto com as libs que ele carrega dentro (e as falhas delas)
RUN pip install -r requirements.txt && pip uninstall -y pip

COPY . .

CMD uvicorn api:app --host 0.0.0.0 --port 80