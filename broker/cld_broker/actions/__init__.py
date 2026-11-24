"""The broker's action registry. Empty until the action modules are wired in."""

from ..contract import Action

REGISTRY: dict[str, Action] = {}
