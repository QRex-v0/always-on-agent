# always-on-agent

## Setup

1. Install dependencies (requires [uv](https://docs.astral.sh/uv/)):

   ```sh
   uv sync
   ```

2. Create your local env file and fill in the keys you have:

   ```sh
   cp .env.example .env
   ```

   Any key left empty is treated as unset. `DAILY_BUDGET_USD` defaults to `5.0`.

3. Verify your keys. This calls only the free "list models" endpoints, so it costs no tokens:

   ```sh
   uv run python scripts/check_keys.py
   ```

   Each provider with a key set reports OK/FAIL, latency, model count, and model IDs. The script exits with status 1 if any check fails.

   OpenRouter's model list is public and accepts any key, so the script first calls OpenRouter's free `GET /api/v1/key` endpoint to confirm the key is valid. It then prints the tier, usage, and limit. It never prints the key or the key's `label` field, which contains part of the key.

## Run the agent

```sh
uv run python -m agent.cli "create hello.py that prints hello, then run it"
```

- The agent works in `./workspace`. File tools can't leave that folder, but shell commands are not isolated, so the CLI asks `y/N` before each command. Pass `--no-approval` to skip the prompts.
- `--max-steps N` caps the number of model calls (default 20).
- The model comes from `AGENT_MODEL` (default `claude-sonnet-5-5`).
- Each run writes one JSON line per step to `runs/<run_id>.jsonl`.

## Tests

```sh
uv run pytest
```

The tests use a scripted fake model, so they make no API calls.
