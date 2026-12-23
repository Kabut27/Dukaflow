"""Lets the tests run even where python-telegram-bot / qrcode are not installed (stubs only used if missing)."""
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class _Meta(type):
    def __getattr__(cls, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return cls


class _Dummy(metaclass=_Meta):
    def __init__(self, *a, **k):
        pass

    def __call__(self, *a, **k):
        return self


class _Mod(types.ModuleType):
    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return _Dummy


def _install():
    try:
        import telegram  # noqa: F401
        return
    except ImportError:
        pass
    tg = _Mod("telegram")
    err = _Mod("telegram.error")

    class TelegramError(Exception):
        pass

    class BadRequest(TelegramError):
        pass

    class NetworkError(TelegramError):
        pass

    class TimedOut(NetworkError):
        pass

    class RetryAfter(TelegramError):
        retry_after = 1

    class Forbidden(TelegramError):
        pass

    class ApplicationHandlerStop(Exception):
        pass

    err.TelegramError, err.BadRequest, err.NetworkError, err.TimedOut, err.RetryAfter, err.Forbidden = (
        TelegramError, BadRequest, NetworkError, TimedOut, RetryAfter, Forbidden,
    )
    ext_mod = _Mod("telegram.ext")
    ext_mod.ApplicationHandlerStop = ApplicationHandlerStop
    sys.modules.update(
        {
            "telegram": tg,
            "telegram.error": err,
            "telegram.constants": _Mod("telegram.constants"),
            "telegram.ext": ext_mod,
        }
    )
    tg.error = err
    if "qrcode" not in sys.modules:
        try:
            import qrcode  # noqa: F401
        except ImportError:
            sys.modules["qrcode"] = _Mod("qrcode")


_install()
