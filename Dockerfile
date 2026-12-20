FROM rust:1.95-bookworm AS test
WORKDIR /app
COPY Cargo.toml Cargo.lock ./
COPY src ./src
RUN cargo test --locked
