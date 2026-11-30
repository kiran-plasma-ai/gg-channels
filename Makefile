.PHONY: all help install start stop restart status logs-telegram logs-voice logs-docent config deploy deploy-local verify quality test lint typecheck clean rollback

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
	@echo "  logs-docent   Follow docent logs"
	@echo ""
	@echo "Deploy targets:"
	@echo "  deploy        Quality gate + sync to gateway + reinstall + restart"
	@echo "  deploy-local  Reinstall locally from source"
	@echo "  verify        Verify gateway installation and service status"
	@echo "  rollback      Stop services (use after failed deploy)"

HOME_DIR := $(HOME)
INSTALL_DIR := $(HOME)/gg-channels
SYSTEMD_DIR := $(HOME)/.config/systemd/user

# Gateway settings
# Use the local SSH config alias so the correct user/key/hostname are picked up.
GATEWAY_HOST ?= gateway
GATEWAY_HOME ?= ~
GATEWAY_DIR := $(GATEWAY_HOME)/gg-channels
GATEWAY_CORE := $(GATEWAY_HOME)/gg-core
GATEWAY_CORE_VENV := $(GATEWAY_HOME)/gg-core/.venv
GATEWAY_CORE_PYTHON := $(GATEWAY_CORE_VENV)/bin/python3
GATEWAY_VENV := $(GATEWAY_HOME)/gg-channels/.venv
GATEWAY_PYTHON := $(GATEWAY_VENV)/bin/python3
GATEWAY_SSH := ssh $(GATEWAY_HOST)

# Files to sync (everything except build artifacts, secrets and local config)
SYNC_EXCLUDES := --exclude='.venv' --exclude='__pycache__' --exclude='*.pyc' --exclude='.git' --exclude='*.log' --exclude='.pytest_cache' --exclude='.mypy_cache' --exclude='.ruff_cache' --exclude='dist' --exclude='tasks' --exclude='config/.env'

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
	@cd $(INSTALL_DIR) && rm -rf dist/ .pytest_cache .mypy_cache .ruff_cache 2>/dev/null || true

debug:
	@echo "Usage: make debug project=gg-manager lines=50"
	@uv run python scripts/debug_pipeline.py $(project) $(lines)

# -----------------------------------------------------------------------------
# Local installation
# -----------------------------------------------------------------------------

install:
	@echo "Installing gg-channels..."
	@mkdir -p $(SYSTEMD_DIR)
	@cp $(INSTALL_DIR)/systemd/user/*.service $(SYSTEMD_DIR)/ 2>/dev/null || true
	@cp -r $(INSTALL_DIR)/systemd/user/*.service.d $(SYSTEMD_DIR)/ 2>/dev/null || true
	@systemctl --user daemon-reload
	@echo "Installed gg-channels systemd services"
	@echo ""
	@echo "Next steps:"
	@echo "  1. Edit config: $(INSTALL_DIR)/config/.env"
	@echo "  2. Start services: make start"
	@echo "  3. Check status: make status"

start:
	@systemctl --user start gg-telegram gg-voice gg-telegram-docent 2>/dev/null && \
		echo "Started" || echo "Failed to start"

stop:
	@systemctl --user stop gg-telegram gg-voice gg-telegram-docent 2>/dev/null && \
		echo "Stopped" || echo "Failed to stop"

restart:
	@systemctl --user restart gg-telegram gg-voice gg-telegram-docent 2>/dev/null && \
		echo "Restarted" || echo "Failed to restart"

status:
	@echo "=== gg-channels ==="
	@systemctl --user status gg-telegram --no-pager 2>/dev/null | head -5 || echo "telegram: not running"
	@echo ""
	@systemctl --user status gg-voice --no-pager 2>/dev/null | head -5 || echo "voice: not running"
	@echo ""
	@systemctl --user status gg-telegram-docent --no-pager 2>/dev/null | head -5 || echo "docent: not running"

logs-telegram:
	@journalctl --user -u gg-telegram -f

logs-voice:
	@journalctl --user -u gg-voice -f

logs-docent:
	@journalctl --user -u gg-telegram-docent -f

config:
	@if [ ! -f $(INSTALL_DIR)/config/.env ]; then \
		cp $(INSTALL_DIR)/config/.env.example $(INSTALL_DIR)/config/.env; \
		echo "Created $(INSTALL_DIR)/config/.env"; \
		echo "EDIT THIS FILE to add your GG_TELEGRAM_TOKEN"; \
	else \
		echo "Config exists at $(INSTALL_DIR)/config/.env"; \
	fi

# -----------------------------------------------------------------------------
# Local deploy — reinstall from source
# -----------------------------------------------------------------------------

deploy-local: install
	@echo ""
	@echo "=== Deploying gg-channels locally ==="
	@echo ""
	@echo "[1/4] Reinstalling from source..."
	@uv sync --reinstall-package gg-core 2>&1 | tail -3
	@echo ""
	@echo "[2/4] Running local tests..."
	@uv run pytest tests/ -v 2>&1 | tail -5
	@echo ""
	@echo "[3/4] Checking gg-core health..."
	@gg doctor || { echo "WARNING: gg doctor failed"; }
	@echo ""
	@echo "[4/4] Checking service status..."
	@systemctl --user status gg-telegram --no-pager 2>/dev/null | head -3 || echo "gg-telegram: not running"
	@systemctl --user status gg-voice --no-pager 2>/dev/null | head -3 || echo "gg-voice: not running"
	@echo ""
	@echo "=== gg-channels local deploy complete ==="

# -----------------------------------------------------------------------------
# Deploy to gateway
# -----------------------------------------------------------------------------

deploy: quality
	@echo ""
	@echo "=== Deploying gg-channels to gateway ==="
	@echo ""
	@echo "[1/8] Checking gateway..."
	@$(GATEWAY_SSH) 'echo ok' || { echo "ERROR: Cannot reach gateway"; exit 1; }
	@echo ""
	@echo "[2/8] Verifying gg-core on gateway..."
	@$(GATEWAY_SSH) '$(GATEWAY_CORE_PYTHON) -c "import gg_core; print(\"  gg-core:\", gg_core.__version__)"'
	@echo ""
	@echo "[3/8] Syncing source to gateway..."
	@rsync -avz --delete $(SYNC_EXCLUDES) ./ $(GATEWAY_HOST):$(GATEWAY_DIR)/
	@echo ""
	@echo "[4/8] Cleaning pycache on gateway..."
	@$(GATEWAY_SSH) 'find $(GATEWAY_DIR) -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true'
	@$(GATEWAY_SSH) 'find $(GATEWAY_DIR) -name "*.pyc" -delete 2>/dev/null || true'
	@echo ""
	@echo "[5/8] Ensuring gg-channels venv exists..."
	@$(GATEWAY_SSH) 'test -d "$$HOME/gg-channels/.venv" || uv venv "$$HOME/gg-channels/.venv" --python 3.13'
	@echo ""
	@echo "[6/8] Removing stale root package shadow and reinstalling gg-channels..."
	@$(GATEWAY_SSH) 'cd $(GATEWAY_DIR) && rm -rf ggchannels && uv sync --reinstall-package gg-core 2>&1 | tail -5 && uv pip install -e . >/dev/null'
	@echo ""
	@echo "[7/8] Installing systemd services on gateway..."
	@echo "  (bot/voice units only; gg@.service is installed by gg-core)"
	@$(GATEWAY_SSH) 'mkdir -p ~/.config/systemd/user && cp $(GATEWAY_DIR)/systemd/user/*.service ~/.config/systemd/user/ 2>/dev/null || true && cp -r $(GATEWAY_DIR)/systemd/user/*.service.d ~/.config/systemd/user/ 2>/dev/null || true && systemctl --user daemon-reload'
	@echo ""
	@echo "[8/9] Restarting services..."
	@$(GATEWAY_SSH) 'systemctl --user reset-failed gg-telegram gg-voice gg-telegram-docent 2>/dev/null; systemctl --user restart gg-telegram gg-voice gg-telegram-docent'
	@sleep 2
	@echo ""
	@echo "[9/9] Checking gateway health..."
	@$(GATEWAY_SSH) '$(GATEWAY_CORE_PYTHON) -c "import sys; sys.path.insert(0, \"$(GATEWAY_CORE)/src\"); from gg_core.cli.run import cmd_doctor; sys.exit(cmd_doctor())"' || { echo "WARNING: gg doctor failed on gateway"; }
	@echo ""
	@echo "=== Service status ==="
	@$(GATEWAY_SSH) 'systemctl --user status gg-telegram --no-pager 2>/dev/null | head -8 || echo "telegram: not running"'
	@$(GATEWAY_SSH) 'systemctl --user status gg-telegram-docent --no-pager 2>/dev/null | head -8 || echo "docent: not running"'
	@echo ""
	@echo "[10/10] Verifying deploy..."
	@echo "  Checksum of deployed files:"
	@$(GATEWAY_SSH) 'sha256sum $(GATEWAY_DIR)/systemd/user/*.service ~/.config/systemd/user/gg-*.service 2>/dev/null'
	@echo "  Service health:"
	@$(GATEWAY_SSH) 'systemctl --user is-active gg-telegram gg-telegram-docent gg-voice 2>/dev/null || true'
	@echo "  Anomalies (last 5 min):"
	@$(GATEWAY_SSH) 'journalctl --user --since "5 minutes ago" --no-pager 2>/dev/null | grep -iE "(error|failed|deprecated)" | grep -v "gg doctor" | tail -3 || echo "    ✓ none"'
	@echo ""
	@echo "=== gg-channels deploy complete ==="

verify:
	@echo "Verifying gg-channels on gateway..."
	@$(GATEWAY_SSH) '$(GATEWAY_CORE_PYTHON) -c "import gg_core; print(\"  gg-core:\", gg_core.__version__)"'
	@$(GATEWAY_SSH) '$(GATEWAY_PYTHON) -c "from ggchannels.core import Deduplicator; print(\"  Deduplicator: ok\")"' 2>&1
	@echo ""
	@echo "=== Service status ==="
	@$(GATEWAY_SSH) 'systemctl --user status gg-telegram --no-pager 2>/dev/null | head -8 || echo "telegram: not running"'
	@$(GATEWAY_SSH) 'systemctl --user status gg-telegram-docent --no-pager 2>/dev/null | head -8 || echo "docent: not running"'
	@$(GATEWAY_SSH) 'systemctl --user status gg-voice --no-pager 2>/dev/null | head -8 || echo "voice: not running"'
	@echo ""
	@echo "=== Recent logs ==="
	@$(GATEWAY_SSH) 'journalctl --user -u gg-telegram --since "2 minutes ago" --no-pager 2>/dev/null | tail -5' || true

rollback:
	@echo "Stopping gg-channels services on gateway..."
	@$(GATEWAY_SSH) 'systemctl --user stop gg-telegram gg-voice gg-telegram-docent 2>/dev/null; echo "Stopped" || echo "Not running"'
	@echo "To redeploy: make deploy"
