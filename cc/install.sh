#!/bin/bash

# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Build step: the pinned Claude Code CLI (npm, Node 22 or newer) under /opt/harness/cc and a Python venv for cc/serve.py.
set -euo pipefail
# claude-code 2.1.318: npm installs its platform binary (postinstall) and links it as node_modules/.bin/claude
CLAUDE_CODE_VERSION=2.1.318
node --version
npm install --prefix /opt/harness/cc --no-audit --no-fund --loglevel=error "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}"
/opt/harness/cc/node_modules/.bin/claude --version | grep -q "^${CLAUDE_CODE_VERSION} "
uv venv --python 3.12 /opt/harness/venv
# Pillow only scales the images view_image returns
uv pip install --python /opt/harness/venv/bin/python -r "$(dirname "$0")/../requirements.txt" pillow==12.3.0
