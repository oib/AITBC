# Service Management Troubleshooting

This guide covers service management issues including service startup, configuration, permissions, and resource monitoring.

## Service Won't Start

**Symptoms:**

- Service fails to start
- Systemd service shows "failed" status
- No logs available

**Diagnosis:**

```bash
# Check service status
systemctl status aitbc-coordinator-api

# Check recent logs
journalctl -u aitbc-coordinator-api -n 50

# Check for errors in logs
journalctl -u aitbc-coordinator-api -f | grep -i error
```

**Solutions:**

1. Check configuration files

```bash
# Check the service is configured correctly (there is no --validate-config
# flag; inspect env files and the journal instead)
journalctl -u aitbc-coordinator-api -n 50 --no-pager
cat /etc/aitbc/aitbc-coordinator-api.env
```

1. Check port conflicts

```bash
# Check if port is in use
netstat -tulpn | grep 8203

# Kill process using the port
kill -9 $(lsof -t -i:8203)
```

1. Check permissions

```bash
# Check file permissions
ls -la /opt/aitbc

# Fix permissions
chown -R aitbc:aitbc /opt/aitbc
```

1. Check dependencies

```bash
# Verify Python dependencies
source venv/bin/activate
pip list

# Install missing dependencies
pip install -r requirements.txt
```

## High CPU Usage

**Symptoms:**

- Service consuming excessive CPU
- System sluggish
- High load averages

**Diagnosis:**

```bash
# Check CPU usage
top -p $(pgrep -f coordinator-api)

# Check process details
ps aux | grep coordinator-api

# Check system load
uptime
```

**Solutions:**

1. Profile the application

```bash
# Profile with cProfile (module lives under the package src dir)
/opt/aitbc/venv/bin/python -m cProfile -o profile.stats -m coordinator_api.main

# Analyze profile
python -m pstats profile.stats
```

1. Check for infinite loops

```bash
# Monitor process strace
strace -p $(pgrep -f coordinator-api)
```

1. Optimize database queries

```bash
# Enable query logging
export SQLALCHEMY_ECHO=true

# Analyze slow queries
psql -d aitbc -c "SELECT * FROM pg_stat_statements ORDER BY total_time DESC LIMIT 10;"
```

## Memory Leaks

**Symptoms:**

- Memory usage increases over time
- Service crashes with OOM killer
- Swap usage high

**Diagnosis:**

```bash
# Check memory usage
free -h

# Check process memory
ps aux | grep coordinator-api

# Monitor memory over time
watch -n 1 'free -h'
```

**Solutions:**

1. Check for memory leaks

```bash
# Use memory profiler
/opt/aitbc/venv/bin/pip install memory-profiler
/opt/aitbc/venv/bin/python -m memory_profiler apps/coordinator-api/src/coordinator_api/main.py
```

1. Check connection pooling

```python
# Reduce pool size
engine = create_engine(
    DATABASE_URL,
    pool_size=5,
    max_overflow=10
)
```

1. Restart service periodically

```bash
# Add to crontab
0 2 * * * systemctl restart aitbc-coordinator-api
```


## Market / RPC POST Returns 405 Behind Reverse Proxy

**Symptoms:**

- `POST /rpc/transactions/market` returns `405 Method Not Allowed`
- Market offers or coin requests submitted over HTTP silently fail

**Cause:** nginx `return 301` on the HTTP→HTTPS redirect makes HTTP clients
downgrade POST to GET (RFC 7231); the GET then hits the endpoint and gets 405.

**Solution:** use `return 308` (preserves the method), then
`sudo nginx -t && sudo systemctl reload nginx`.

Verify: `curl -sv -X POST http://<host>/rpc/transactions/market -H "Content-Type: application/json" -d '{}'` should show `HTTP/1.1 308`.

## See Also

- [Database Issues](database-issues.md) - Database connection and performance issues
- [Performance Issues](performance-issues.md) - High CPU, memory, disk I/O issues
