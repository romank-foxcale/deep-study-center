from dsc.providers import ProviderUnavailable


class FakeRunner:
    """Stands in for the agent CLIs. `responses[role]` is a value or a callable(call) -> value."""

    def __init__(self):
        self.calls = []
        self.responses = {}
        self.unavailable = False

    def __call__(self, route, call, cwd):
        self.calls.append((route["role"], call))
        if self.unavailable:
            raise ProviderUnavailable("offline (test)")
        r = self.responses[route["role"]]
        return (r(call) if callable(r) else r), route["provider"]
