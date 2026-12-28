FROM golang:1.25.5-bookworm AS build
WORKDIR /app/backend/go
COPY backend/go/go.mod backend/go/go.sum ./
RUN go mod download
COPY backend/go/ ./
RUN CGO_ENABLED=1 go build -trimpath -ldflags='-s -w' -o /out/rag ./cmd/rag

FROM build AS test
COPY backend/tests/fixtures/ocr_rag /app/backend/tests/fixtures/ocr_rag
COPY bench/tables/example_table_v1.json /app/bench/tables/example_table_v1.json
CMD ["go", "test", "./..."]

FROM debian:bookworm-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libreoffice-writer-nogui && rm -rf /var/lib/apt/lists/*
COPY --from=build /out/rag /usr/local/bin/rag
COPY frontend /app/frontend
COPY backend/eval /app/backend/eval
EXPOSE 8000
ENTRYPOINT ["rag"]
CMD ["serve"]
