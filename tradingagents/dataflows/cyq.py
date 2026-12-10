"""Compatibility re-export: the CYQ algorithm lives in compute.cyq."""

from tradingagents.compute import cyq as _impl


def __getattr__(name):
    return getattr(_impl, name)
