FROM python:3.13-slim

# git é necessário em tempo de execução (clone/commit/push da esteira) e na suíte de testes,
# cujas fixtures criam repositórios git reais; a imagem slim não traz o binário.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p data/runs data/workspaces

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
