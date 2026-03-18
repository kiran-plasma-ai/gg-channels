.PHONY: all install start stop restart status logs-telegram logs-voice config deploy deploy-sync deploy-restart deploy-verify deploy-check quality

SHELL := /bin/bash
.SHELLFLAGS := -euo pipefail -c

HOME_DIR := $(shell echo $$HOME)
INSTALL_DIR := $(HOME_DIR)/gg-channels
SYSTEMD_DIR := $(HOME_DIR)/.config/systemd/user

GATEWAY_HOST := gateway
GATEWAY_USER ?= gateway-user
GATEWAY_DIR := $(GATEWAY_HOME)/gg-channels

SYNC_EXCLUDES := --exclude='.venv' --exclude='__pycache__' --exclude='*.pyc' --exclude='.git' --exclude='*.log' --exclude='tasks' --exclude='docs'

all: install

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

deploy: deploy-check-gateway deploy-sync deploy-restart deploy-verify
	@echo "Deployment complete"

deploy-check-gateway:
	@echo "Checking gateway..."
	@ssh -q $(GATEWAY_USER)@$(GATEWAY_HOST) exit || (echo "Cannot reach gateway"; exit 1)
	@echo "Gateway reachable"

deploy-sync:
	@echo "Syncing to $(GATEWAY_HOST)..."
	@rsync -avz --delete $(SYNC_EXCLUDES) \
		$(INSTALL_DIR)/ $(GATEWAY_USER)@$(GATEWAY_HOST):$(GATEWAY_DIR)/
	@echo "Synced"

deploy-restart:
	@echo "Restarting services..."
	@ssh $(GATEWAY_USER)@$(GATEWAY_HOST) 'systemctl --user daemon-reload'
	@ssh $(GATEWAY_USER)@$(GATEWAY_HOST) \
		'systemctl --user reset-failed gg-telegram gg-voice 2>/dev/null; systemctl --user restart gg-telegram gg-voice' || true
	@sleep 3
	@echo "Restarted"

deploy-verify:
	@echo "Verifying..."
	@ssh $(GATEWAY_USER)@$(GATEWAY_HOST) 'systemctl --user status gg-telegram gg-voice --no-pager 2>/dev/null | grep -E "(Active:|Main PID)"' || true
	@echo ""
	@ssh $(GATEWAY_USER)@$(GATEWAY_HOST) 'journalctl --user -u gg-telegram -u gg-voice --since "1 minute ago" --no-pager 2>/dev/null | tail -5' || true

deploy-check:
	@echo "=== Gateway Status ==="
	@ssh $(GATEWAY_USER)@$(GATEWAY_HOST) 'systemctl --user status gg-telegram gg-voice --no-pager 2>/dev/null | grep -E "(Active:|Main PID)"' || true

quality:
	@echo "Running quality checks..."
	@cd $(INSTALL_DIR) && uv run ruff check src/
	@uv run mypy $(INSTALL_DIR)/src/ggchannels/telegram/ $(INSTALL_DIR)/src/ggchannels/voice/server.py $(INSTALL_DIR)/src/ggchannels/core/__init__.py
	@echo "All clean"
