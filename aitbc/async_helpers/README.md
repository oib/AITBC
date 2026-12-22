# aitbc.async_helpers

Small async/sync bridge helpers (`run_sync`, bounded `gather`, retries, timeouts) shared by
services that import the root `aitbc` package. Fleet documentation:
[Python packages (`aitbc/*`)](../../docs/README.md).

Async utility functions for AITBC applications.

## Exports

- `run_sync` - Run synchronous code in async context
- `gather_with_concurrency` - Gather with limited concurrency
- `run_with_timeout` - Run coroutine with timeout
- `batch_process` - Process items in batches
- `sync_to_async` / `async_to_sync` - Convert between sync and async
- `retry_async` - Retry async operations
- `wait_for_condition` - Wait until condition is met

## Usage

```python
from aitbc.async_helpers import run_sync, retry_async
```
