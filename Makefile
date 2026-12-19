# Developer entry points. Each directory also works on its own (cargo / uv / pnpm).
.PHONY: all core api web test lint fmt synth demo dev-infra dev-bucket api-dev worker-dev web-dev db-upgrade db-revision

all: lint test

core:
	cd core && cargo build --release

test:
	cd core && cargo test
	cd api && uv run pytest -q
	cd web && pnpm build && pnpm test

lint:
	cd core && cargo fmt --check && cargo clippy --all-targets -- -D warnings
	cd api && uv run ruff check . && uv run ruff format --check . && uv run mypy
	cd web && pnpm lint

fmt:
	cd core && cargo fmt
	cd api && uv run ruff format . && uv run ruff check --fix .

# Generate a faulty synthetic series and run all checks on it.
demo:
	cd core && cargo run -q --bin tabayyun -- synth --out /tmp/tabayyun-demo.csv --n 2880 \
	  --faults gap,flatline,nans,negative,range,duplicates,out_of_order
	cd core && cargo run -q --bin tabayyun -- run --input /tmp/tabayyun-demo.csv \
	  --quality-col quality --unit "m3/h" --physical-max 200 --pretty

dev-infra:
	mkdir -p deploy/keycloak/dev && python3 deploy/keycloak/render.py http://localhost:5173 > deploy/keycloak/dev/tabayyun-realm.json
	docker compose -f deploy/compose.dev.yaml up -d

# Bucket for the dev cache on RustFS (TABAYYUN_CACHE_URL=s3://tabayyun-cache, see api/.env.example).
dev-bucket:
	cd api && uv run python -c "from pyarrow import fs; fs.S3FileSystem(access_key='tabayyun-dev', secret_key='tabayyun-dev-secret', endpoint_override='localhost:9000', scheme='http', allow_bucket_creation=True).create_dir('tabayyun-cache')"

api-dev:
	cd api && uv run uvicorn tabayyun.main:app --reload --port 8000 --no-access-log

# Job worker for the dev database (or set TABAYYUN_INLINE_JOBS=true and skip it).
worker-dev:
	cd api && uv run python -m tabayyun.jobs

# Database schema: apply migrations / autogenerate a new one from the models (m="message").
db-upgrade:
	cd api && uv run alembic upgrade head

db-revision:
	cd api && uv run alembic revision --autogenerate -m "$(m)"

web-dev:
	cd web && pnpm dev
