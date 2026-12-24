The group `"checks"` matches [security-scan](@security-scan) and [style-check](@style-check). Deploy overrides `depends_on()`, and the graph calls it for each match:

```python
def depends_on(self, task):
    return getattr(task, "critical", True)
```

style-check sets `critical = False`, so the graph drops it, and [deploy](@deploy) depends on security-scan only.

`dependencies` works on the classes. `depends_on()` works on the task instances, so it suits a dependency that holds only for some pairs, for example two tasks of the same region.
