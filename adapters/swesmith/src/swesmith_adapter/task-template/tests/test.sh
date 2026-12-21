#!/bin/bash

set -e

# A failing repository test is input to the grader. Setup errors must stop here.
{run_command} > /logs/test_output.log 2>&1 || test "$?" -eq 1

cd /tests
/root/.local/bin/uv run --isolated --no-project --python /opt/miniconda3/bin/python \
  --with pytest==8.4.1 --with pytest-json-ctrf==0.3.5 --with swebench==4.0.3 \
  --with datasets==2.16.1 --with swesmith==0.0.6 \
  pytest --ctrf /logs/verifier/ctrf.json test_state.py -rA
