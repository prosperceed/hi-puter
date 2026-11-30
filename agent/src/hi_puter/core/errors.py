class HiPuterError(Exception):
    """Base error shown as a clean CLI message."""


class ConfigError(HiPuterError):
    pass


class ModelError(HiPuterError):
    pass


class ModelTimeout(ModelError):
    """Ollama is reachable but didn't answer in time (still loading, or the CPU is busy)."""


class AudioError(HiPuterError):
    pass


class ActionError(HiPuterError):
    pass


class UnsupportedAction(ActionError):
    pass


class LifecycleError(HiPuterError):
    pass
