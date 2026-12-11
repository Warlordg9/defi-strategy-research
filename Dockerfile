FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY review/ review/
COPY examples/review/ examples/review/
COPY docs/v4/ docs/v4/
COPY docs/v4-model.json docs/Strategy_Review.html docs/
USER 10001:10001
RUN python -m review verify
EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=3s CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8090/healthz',timeout=2).read()"]
ENTRYPOINT ["python", "-m", "review"]
CMD ["serve", "--container"]
