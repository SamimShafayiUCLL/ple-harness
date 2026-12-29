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

"""Starts the submitted harness, `agy/serve.py`.

The competition's requirements page lists a root `harness.py`; `submission.yaml`
starts the same server directly.
"""

import pathlib
import runpy
import sys

if __name__ == "__main__":
  SERVE = pathlib.Path(__file__).resolve().parent / "agy" / "serve.py"
  sys.path.insert(0, str(SERVE.parent))  # as if serve.py were started itself
  runpy.run_path(str(SERVE), run_name="__main__")
