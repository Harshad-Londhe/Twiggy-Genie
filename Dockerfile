FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -m twiggy && mkdir /state && chown twiggy /state
COPY server.py commerce.py genie.py index.html ./
COPY data/ ./data/
ENV DATABASE=/state/twiggy.db PORT=8000
USER twiggy
EXPOSE 8000
CMD ["sh","-c","exec uvicorn server:app --host 0.0.0.0 --port $PORT"]
