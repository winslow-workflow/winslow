Two attributes move a task to an end of the order:

```python
class Authenticate(Task):
    is_premier = True


class NotifyTeam(Task):
    is_terminal = True
```

[authenticate](@authenticate) is a premier task. Each other task depends on it with no declaration, and the dotted arrows show these dependencies. A premier task runs first.

[notify-team](@notify-team) is a terminal task, which runs after every other task. Its generation is 1, and it still runs last, after [test](@test) in generation 2.
