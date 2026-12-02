"""Compatibility for callers importing the Python sandbox tool."""
from avatar.sandbox.tool import AtomicSandbox as AtomicPython, PythonArguments

__all__ = ['AtomicPython', 'PythonArguments']
