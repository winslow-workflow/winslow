This task checks that a report exists:

```python
REPORT = Path("report.txt")


class CheckReport(Task):
    def check(self):
        return REPORT.exists()
```

The task has no `run()`, so the runner only checks it. It calls [check()](@check), and the result of the check is the status of the task. Here report.txt exists, the check returns True, and the task is [COMPLETED](@completed).
