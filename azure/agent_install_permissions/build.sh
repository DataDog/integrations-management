#!/bin/bash
# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2026 Datadog, Inc.

set -e

# Check if rebuild is needed (skip if no source files changed)
if [[ -f agent_install_permissions/dist/azure_agent_install_permissions.pyz ]] && \
   [[ -z $(find shared/src agent_install_permissions/src -newer agent_install_permissions/dist/azure_agent_install_permissions.pyz 2>/dev/null) ]]; then
  echo "No changes detected, skipping build."
  exit 0
fi

echo "Building azure_agent_install_permissions.pyz..."

rm -rf agent_install_permissions/dist/tmp

mkdir -p agent_install_permissions/dist/tmp
cp -r shared/src/. agent_install_permissions/dist/tmp
cp -r agent_install_permissions/src/. agent_install_permissions/dist/tmp

find agent_install_permissions/dist/tmp \( -name __pycache__ -o -name .ruff_cache \) -type d -exec rm -rf {} +
find agent_install_permissions/dist/tmp -name .DS_Store -delete

if python -m zipapp agent_install_permissions/dist/tmp \
  -o agent_install_permissions/dist/azure_agent_install_permissions.pyz \
  -p "/usr/bin/env python3" \
  -m "azure_agent_install_permissions.main:main"; then

  chmod +x agent_install_permissions/dist/azure_agent_install_permissions.pyz
  rm -r agent_install_permissions/dist/tmp

  echo "✅ Build successful: agent_install_permissions/dist/azure_agent_install_permissions.pyz"
else
  rm -rf agent_install_permissions/dist/tmp
  echo "❌ Build failed"
  exit 1
fi
