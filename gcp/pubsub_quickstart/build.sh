#!/bin/bash
# Unless explicitly stated otherwise all files in this repository are licensed under the Apache-2 License.

# This product includes software developed at Datadog (https://www.datadoghq.com/) Copyright 2025 Datadog, Inc.

set -e

rm -rf pubsub_quickstart/dist/tmp
mkdir -p pubsub_quickstart/dist/tmp
cp -r shared/src/. pubsub_quickstart/dist/tmp
cp -r pubsub_quickstart/src/. pubsub_quickstart/dist/tmp
find pubsub_quickstart/dist/tmp \( -name __pycache__ -o -name .ruff_cache \) -type d -exec rm -rf {} +
find pubsub_quickstart/dist/tmp -name .DS_Store -delete
python -m zipapp pubsub_quickstart/dist/tmp \
  -o pubsub_quickstart/dist/gcp_pubsub_quickstart.pyz \
  -p "/usr/bin/env python3" \
  -m "gcp_pubsub_quickstart.main:main"
chmod +x pubsub_quickstart/dist/gcp_pubsub_quickstart.pyz
rm -r pubsub_quickstart/dist/tmp

