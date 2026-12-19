# 1. Fast offline preflight (0 tokens, ~8-10s)
PYTHONPATH=src python3 test_simhours_preflight.py

# 2. Check .env + ping configured models + read-only relay handshake
PYTHONPATH=src python3 test_simhours_preflight.py --check-llm --check-relay

# 3. Full dry-run using your real LLM models against the local mock SimHours world
PYTHONPATH=src python3 test_simhours_preflight.py --live-llm --with-change

# (Or run everything at once; add --server-url http://127.0.0.1:8080 if a local server is running)
PYTHONPATH=src python3 test_simhours_preflight.py --all --with-change