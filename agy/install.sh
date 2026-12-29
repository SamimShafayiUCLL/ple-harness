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

# Build step: the pinned agy binary (checksum verified) and a Python venv for agy/serve.py, all under /opt/harness.
# Modified from the kit's agy-gemini sample: the venv gets the repository's requirements (the root serve.py is imported).
# gemini-4-neon needs agy 1.5 or newer. Check a new build with dev/agy_pin_smoke.py before bumping the pin.
set -euo pipefail
# agy 1.6.1 (URL and SHA-512 from the release manifest, manifests/linux_amd64.json)
AGY_URL=https://storage.googleapis.com/antigravity-public/antigravity-cli/1.6.1-5833254750781440/linux-x64/cli_linux_x64.tar.gz
AGY_SHA512=30b9f46b8d3574f6b264ea4599d98ef026e32b46e0bcb1605221d8e2796968adf7ab5e5fafefde73719bca5fc3cc481fdc2716061d0463c76961533e3ebcf2c0
curl -fsSL --retry 5 "$AGY_URL" -o /tmp/agy.tar.gz
echo "$AGY_SHA512  /tmp/agy.tar.gz" | sha512sum -c -
mkdir -p /opt/harness/bin
tar -xzf /tmp/agy.tar.gz -C /opt/harness/bin antigravity
mv /opt/harness/bin/antigravity /opt/harness/bin/agy
rm /tmp/agy.tar.gz
uv venv --python 3.12 /opt/harness/venv
uv pip install --python /opt/harness/venv/bin/python -r "$(dirname "$0")/../requirements.txt"
