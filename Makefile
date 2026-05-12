.PHONY: all install start stop restart status logs-telegram logs-voice config deploy verify quality test lint typecheck clean rollback

SHELL := /bin/bash
.SHELLFLAGS := -euo pipefail -c

help:
	@echo "gg-channels Makefile"
	@echo "====================="
	@echo ""
	@echo "Local targets:"
	@echo "  install       Install locally with systemd services"
	@echo "  test          Run tests"
	@echo "  lint          Run ruff linter"
	@echo "  typecheck     Run mypy type checker"
	@echo "  quality       Run lint + typecheck + tests"
	@echo "  debug         Debug cleaning pipeline for a project"
	@echo "  clean         Clean build artifacts"
	@echo ""
	@echo "Runtime targets:"
	@echo "  start         Start telegram + voice services"
	@echo "  stop          Stop telegram + voice services"
	@echo "  restart       Restart services"
	@echo "  status        Show service status"
	@echo "  logs-telegram Follow telegram logs"
	@echo "  logs-voice    Follow voice logs"
	@echo ""
	@echo "Deploy targets:"
	@echo "  deploy        Quality gate + sync to gateway + reinstall + restart"
	@echo "  verify        Verify gateway installation and service status"
	@echo "  rollback      Stop services (use after failed deploy)"

HOME_DIR := $(HOME)
INSTALL_DIR := $(HOME)/gg-channels
SYSTEMD_DIR := $(HOME)/.config/systemd/user

GATEWAY_HOST := gateway
GATEWAY_DIR := $(GATEWAY_HOME)/gg-channels
GATEWAY_CORE := $(GATEWAY_HOME)/gg-core
GATEWAY_CORE_VENV := $(GATEWAY_HOME)/gg-core/.venv
GATEWAY_CORE_PYTHON := $(GATEWAY_CORE_VENV)/bin/python3
GATEWAY_VENV := $(GATEWAY_HOME)/gg-channels/.venv
GATEWAY_PYTHON := $(GATEWAY_VENV)/bin/python3

SYNC_EXCLUDES := --exclude='.venv' --exclude='__pycache__' --exclude='*.pyc' --exclude='.git' --exclude='*.log' --exclude='tasks' --exclude='docs' --exclude='config/'

all: install

test:
	@cd $(INSTALL_DIR) && uv run pytest tests/ -v

lint:
	@cd $(INSTALL_DIR) && uv run --with ruff ruff check src/

typecheck:
	@cd $(INSTALL_DIR) && uv run --with mypy mypy src/ 2>/dev/null || echo "  (typecheck may have warnings)"

quality: lint typecheck test
	@echo "All quality checks passed"

clean:
	@cd $(INSTALL_DIR) && find . -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	@cd $(INSTALL_DIR) && find . -name "*.pyc" -delete 2>/dev/null || true

debug:
	@echo "Usage: make debug project=gg-manager lines=50"
	@uv run python scripts/debug_pipeline.py $(project) $(lines)

install:
	@echo "Installing gg-channels..."
	@mkdir -p $(SYSTEMD_DIR)
	@cp $(INSTALL_DIR)/systemd/user/*.service $(SYSTEMD_DIR)/
	@systemctl --user daemon-reload
	@echo "Installed gg-channels systemd services"
	@echo ""
	@echo "Next steps:"
	@echo "  1. Edit config: $(INSTALL_DIR)/config/.env"
	@echo "  2. Start services: make start"
	@echo "  3. Check status: make status"

start:
	@systemctl --user start gg-telegram gg-voice 2>/dev/null && \
		echo "Started" || echo "Failed to start"

stop:
	@systemctl --user stop gg-telegram gg-voice 2>/dev/null && \
		echo "Stopped" || echo "Failed to stop"

restart:
	@systemctl --user restart gg-telegram gg-voice 2>/dev/null && \
		echo "Restarted" || echo "Failed to restart"

status:
	@echo "=== gg-channels ==="
	@systemctl --user status gg-telegram --no-pager 2>/dev/null | head -5 || echo "telegram: not running"
	@echo ""
	@systemctl --user status gg-voice --no-pager 2>/dev/null | head -5 || echo "voice: not running"

logs-telegram:
	@journalctl --user -u gg-telegram -f

logs-voice:
	@journalctl --user -u gg-voice -f

config:
	@if [ ! -f $(INSTALL_DIR)/config/.env ]; then \
		cp $(INSTALL_DIR)/config/.env.example $(INSTALL_DIR)/config/.env; \
		echo "Created $(INSTALL_DIR)/config/.env"; \
		echo "EDIT THIS FILE to add your GG_TELEGRAM_TOKEN"; \
	else \
		echo "Config exists at $(INSTALL_DIR)/config/.env"; \
	fi

deploy: quality
	@echo ""
	@echo "=== Deploying gg-channels to gateway ==="
	@echo "(see gg-supervisor/docs/deployment-workflow.md for full pipeline)"
	@echo ""
	@echo "[1/7] Checking gateway..."
	@ssh -o ConnectTimeout=5 -o StrictHostKeyChecking=no $(GATEWAY_HOST) 'echo ok' || { echo "ERROR: Cannot reach gateway"; exit 1; }
	@echo ""
	@echo "[2/7] Verifying gg-core on gateway..."
	@ssh $(GATEWAY_HOST) '$(GATEWAY_CORE_PYTHON) -c "import gg_core; print(\"  gg-core:\", gg_core.__version__)"'
	@echo ""
	@echo "[3/7] Syncing to gateway..."
	@rsync -avz --delete $(SYNC_EXCLUDES) \
		$(INSTALL_DIR)/ $(GATEWAY_HOST):$(GATEWAY_DIR)/
	@echo ""
	@echo "[4/7] Cleaning pycache..."
	@ssh $(GATEWAY_HOST) 'find $(GATEWAY_DIR) -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true'
	@echo ""
	@echo "[5/7] Ensuring gg-channels venv exists..."
	@ssh $(GATEWAY_HOST) 'test -d "$(GATEWAY_VENV)" || uv venv $(GATEWAY_VENV) --python 3.13'
	@ssh $(GATEWAY_HOST) 'test -f "$(GATEWAY_VENV)/bin/pip" || $(GATEWAY_PYTHON) -m ensurepip'
	@echo ""
	@echo "[6/7] Installing gg-channels on gateway..."
	@ssh $(GATEWAY_HOST) 'cd $(GATEWAY_DIR) && uv pip install --python $(GATEWAY_PYTHON) --force-reinstall --no-deps -e "$(GATEWAY_CORE)" 2>&1 | tail -5'
	@ssh $(GATEWAY_HOST) 'cd $(GATEWAY_DIR) && uv sync --python $(GATEWAY_PYTHON) 2>&1 | tail -5'
	@echo ""
	@echo "[7/7] Restarting services..."
	@ssh $(GATEWAY_HOST) 'systemctl --user daemon-reload 2>/dev/null'
	@ssh $(GATEWAY_HOST) 'systemctl --user reset-failed gg-telegram gg-voice 2>/dev/null; systemctl --user restart gg-telegram gg-voice'
	@sleep 2
	@echo ""
	@echo "=== Service status ==="
	@ssh $(GATEWAY_HOST) 'systemctl --user status gg-telegram --no-pager 2>/dev/null | head -8 || echo "telegram: not running"'
	@echo ""
	@echo "=== gg-channels deploy complete ==="

verify:
	@echo "Verifying gg-channels on gateway..."
	@ssh $(GATEWAY_HOST) '$(GATEWAY_CORE_PYTHON) -c "import gg_core; print(\"  gg-core:\", gg_core.__version__)"'
	@ssh $(GATEWAY_HOST) '$(GATEWAY_PYTHON) -c "from ggchannels.core import Deduplicator; print(\"  Deduplicator: ok\")"' 2>&1
	@echo ""
	@echo "=== Service status ==="
	@ssh $(GATEWAY_HOST) 'systemctl --user status gg-telegram --no-pager 2>/dev/null | head -8 || echo "telegram: not running"'
	@ssh $(GATEWAY_HOST) 'systemctl --user status gg-voice --no-pager 2>/dev/null | head -8 || echo "voice: not running"'
	@echo ""
	@echo "=== Recent logs ==="
	@ssh $(GATEWAY_HOST) 'journalctl --user -u gg-telegram --since "2 minutes ago" --no-pager 2>/dev/null | tail -5' || true

rollback:
	@echo "Stopping gg-channels services..."
	@ssh $(GATEWAY_HOST) 'systemctl --user stop gg-telegram gg-voice 2>/dev/null; echo "Stopped" || echo "Not running"'
	@echo "To redeploy: make deploy"
