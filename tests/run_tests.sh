#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

cleanup() {
  echo "=== Tearing down test environment ==="
  docker compose -f docker-compose.test.yml down -v --remove-orphans 2>/dev/null
  docker compose -f docker-compose.routable.yml down -v --remove-orphans 2>/dev/null
  docker compose -f docker-compose.linkloss.yml --profile harness down -v --remove-orphans 2>/dev/null
}
trap cleanup EXIT

echo "=== Generating configs from topology.py ==="
python3 generate_configs.py

echo "=== Building and starting reflector mesh ==="
docker compose -f docker-compose.test.yml up -d --build --wait

echo "=== Running integration tests ==="
python3 test_trunk.py

echo "=== Running local-alias integration tests ==="
python3 test_alias.py -v

echo "=== Running MQTT-deltas integration tests ==="
python3 test_mqtt_deltas.py

echo "=== Running per-satellite-secret tests ==="
python3 test_satellite_secrets.py

echo "=== Logging tests ==="
python3 test_logging.py -v || exit 1

echo ""
echo "=================================="
echo "Running TWIN protocol tests"
echo "=================================="

echo "=== Generating TWIN topology configs ==="
python3 generate_configs.py --topology twin

echo "=== Tearing down default mesh ==="
docker compose -f docker-compose.test.yml down -v --remove-orphans

echo "=== Building and starting TWIN mesh ==="
docker compose -f docker-compose.test.yml up -d --build --wait

echo "=== Running TWIN integration tests ==="
python3 test_twin.py

echo ""
echo "=================================="
echo "Running ROUTABLE prefix tests"
echo "=================================="

echo "=== Generating ROUTABLE topology configs ==="
python3 generate_configs.py --topology routable

echo "=== Tearing down TWIN mesh ==="
docker compose -f docker-compose.test.yml down -v --remove-orphans

echo "=== Building and starting ROUTABLE mesh ==="
docker compose -f docker-compose.routable.yml up -d --build --wait

echo "=== Running ROUTABLE integration tests ==="
python3 test_routable.py

echo "=== Tearing down ROUTABLE mesh ==="
docker compose -f docker-compose.routable.yml down -v --remove-orphans

echo ""
echo "=================================="
echo "Running LINK-LOSS tests"
echo "=================================="

echo "=== Generating LINKLOSS topology configs ==="
python3 generate_configs.py --topology linkloss

echo "=== Building and starting LINKLOSS reflector ==="
docker compose -f docker-compose.linkloss.yml up -d --build --wait

echo "=== Running link-loss tests ==="
docker compose -f docker-compose.linkloss.yml run --rm --use-aliases harness -v

echo "=== Tearing down LINKLOSS reflector ==="
docker compose -f docker-compose.linkloss.yml --profile harness down -v --remove-orphans

echo "=== Restoring default topology ==="
python3 generate_configs.py
